"""gx sync: Rebase and push a chain of stacked branches."""

from __future__ import annotations

import json
import os
import re
import subprocess
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, List, Optional

import typer
from rich.markup import escape

from gx.utils.config import SYNC_CONFIRM_THRESHOLD
from gx.utils.display import (
    confirm_action,
    console,
    print_dry_run,
    print_error,
    print_info,
    print_success,
    print_warning,
)
from gx.utils.git import (
    CommitGraph,
    GitError,
    check_upstream,
    checkout_branch,
    ensure_git_repo,
    force_push_args,
    force_push_branches,
    fork_point,
    get_current_branch,
    get_git_dir,
    get_git_version,
    get_head_branch,
    get_local_branch_heads,
    integrated_remote_tips,
    is_ancestor,
    is_clean_working_tree,
    local_branch_exists,
    not_an_option,
    read_reflog,
    rebase_args,
    rebase_in_progress,
    reflog_continues,
    reflog_mark,
    run_git,
    run_git_process,
    supports_update_refs,
    worktree_branches,
)
from gx.utils.stack import (
    cycle_from,
    get_descendants,
    get_parent_config,
    get_parent_head_config,
    get_stack_chain,
    load_stack_config,
    save_stack_config,
    topo_sort,
)

RESUME = "gx sync --continue"


@dataclass
class SyncState:
    """Everything needed to finish a sync that stopped on a conflict.

    Saved in the worktree's git dir, next to the stopped rebase, and removed
    once the sync completes. old_heads holds every chain branch as it was
    before the sync; fork_points holds, per branch, the commit after which
    its own commits start (only commits after it are moved onto the parent).
    """

    chain: list[str]
    parents: list[str]
    old_heads: dict[str, str]
    fork_points: dict[str, str] = field(default_factory=dict)
    # Per branch, how many commits it had after its fork point that the root
    # doesn't contain: after the sync it may have no more on top of its parent.
    own_commits: dict[str, int] = field(default_factory=dict)
    leases: dict[str, str] = field(default_factory=dict)
    original_branch: str = ""
    original_sha: str = ""
    stopped_at: str = ""
    pushed: list[str] = field(default_factory=list)
    # Every branch the sync finished before it stopped, with the commit it
    # left the branch on. For a pushed branch that is the commit pushed,
    # which is also its lease.
    finished: dict[str, str] = field(default_factory=dict)
    # What a later gx sync must still find before it plans anything from this
    # state (see _carried_base): the parent_head stack.json had for each branch
    # it stacks on its parent in parents, and the reflog of every chain branch
    # (see reflog_mark).
    parent_heads: dict[str, str] = field(default_factory=dict)
    reflogs: dict[str, str] = field(default_factory=dict)
    # Set for gx sync --continue. Not saved.
    _resumed: bool = field(default=False, repr=False)
    # The branch heads as this run found them; a failed run puts the branches
    # it rewrote back there. Not saved.
    _start: dict[str, str] = field(default_factory=dict, repr=False)
    # Set when a rebase finished but left a branch somewhere unexpected;
    # nothing more may be pushed then. Not saved.
    failed: bool = False
    # The commit each branch was left on by a rebase this process ran. A
    # failed sync only puts back branches still there, so work the user did
    # after the sync started is never thrown away. Not saved.
    _rewritten: dict[str, str] = field(default_factory=dict, repr=False)
    # The branch heads and the commit graph of the chain as they are now;
    # forget() drops them after anything is rebased. Not saved.
    _heads: dict[str, str] | None = field(default=None, repr=False)
    _graph: CommitGraph | None = field(default=None, repr=False)

    def view(self) -> tuple[dict[str, str], CommitGraph]:
        """Current branch heads and the chain's commit graph, loaded once (two git calls) until the next rebase."""
        if self._heads is None or self._graph is None:
            self._heads = get_local_branch_heads()
            tips = [self._heads.get(b, "") for b in self.chain[1:]]
            self._graph = CommitGraph(tips, self._heads.get(self.chain[0], ""))
        return self._heads, self._graph

    def forget(self) -> None:
        self._heads = None
        self._graph = None

    def note_rewritten(self, branches: list[str]) -> None:
        """Record where the rebase just run left the given branches."""
        heads, _ = self.view()
        for branch in branches:
            self._rewritten[branch] = heads.get(branch, "")

    def restore_point(self, branch: str) -> str:
        """The commit a failed run puts branch back on: where this run found it."""
        return self._start.get(branch, self.old_heads.get(branch, ""))

    def validate(self) -> str | None:
        """Why a loaded state can't be used, or None.

        It needs a chain of at least two distinct branches, each with a parent
        earlier in the chain, a full commit ID for every head, fork point and
        lease, a commit count for every branch, and only chain branches
        anywhere else.
        """
        if len(self.chain) < 2 or len(self.parents) != len(self.chain):
            return "the chain is incomplete"
        pos: dict[str, int] = {}
        for i, branch in enumerate(self.chain):
            if not branch:
                return "the chain has an empty branch name"
            if branch in pos:
                return f"{branch} is in the chain twice"
            if not _is_sha(self.old_heads.get(branch, "")):
                return f"no valid old head for {branch}"
            if i == 0:
                if self.parents[0]:
                    return f"the root {branch} has a parent"
            else:
                if self.parents[i] not in pos:
                    return f"the parent of {branch} is not earlier in the chain"
                if not _is_sha(self.fork_points.get(branch, "")):
                    return f"no valid fork point for {branch}"
                if self.own_commits.get(branch, -1) < 0:
                    return f"no valid commit count for {branch}"
            pos[branch] = i

        def synced(b: str) -> bool:
            return pos.get(b, 0) > 0

        for branch, sha in self.leases.items():
            if not synced(branch) or not _is_sha(sha):
                return f"bad lease for {branch}"
        for branch, sha in self.finished.items():
            if not synced(branch) or not _is_sha(sha):
                return f"bad finished commit for {branch}"
        for branch in self.pushed:
            if not synced(branch) or not self.leases.get(branch):
                return f"bad pushed branch {branch}"
        if self.stopped_at and not synced(self.stopped_at):
            return f"stopped at {self.stopped_at}, which is not a synced branch"
        if self.original_sha and not _is_sha(self.original_sha):
            return "bad original commit"
        return None


_SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


def _is_sha(value: str) -> bool:
    return bool(_SHA.fullmatch(value))


def _state_path() -> Path:
    return Path(get_git_dir()) / "gx" / "sync_state.json"


def _save_state(state: SyncState) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {f.name: getattr(state, f.name) for f in fields(state) if f.name != "failed" and not f.name.startswith("_")}
    # Written the same way as the Go version: these are left out when empty.
    for name in ("stopped_at", "pushed", "finished", "parent_heads", "reflogs"):
        if not data[name]:
            del data[name]
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class _BadState(ValueError):
    pass


# Every field of a saved state, and whether it must be there. Fields left out
# when empty are optional.
_STATE_FIELDS = (
    ("chain", True), ("parents", True), ("old_heads", True), ("fork_points", True),
    ("own_commits", True), ("leases", True), ("original_branch", True), ("original_sha", True),
    ("stopped_at", False), ("pushed", False), ("finished", False),
    ("parent_heads", False), ("reflogs", False),
)


def _check_present(data: Any) -> None:
    """Refuse a state without an object at the top, a required field, or with a null anywhere.

    The same checks, in the same order, as decodeSyncState in the Go version.
    """
    if not isinstance(data, dict):
        raise _BadState("not an object")
    for name, required in _STATE_FIELDS:
        if name not in data:
            if required:
                raise _BadState(f"no {name}")
            continue
        value = data[name]
        if value is None:
            raise _BadState(f"{name} is null")
        items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
        if any(v is None for v in items):
            raise _BadState(f"{name} holds a null")


def _typed(value: Any, kind: type) -> Any:
    """value checked against kind the way Go's encoding/json reads it."""
    if kind is int:
        # JSON numbers with a fraction or exponent, and booleans, are not counts.
        if isinstance(value, bool) or not isinstance(value, int) or not -(2**63) <= value < 2**63:
            raise _BadState("a field has the wrong type")
    elif not isinstance(value, kind):
        raise _BadState("a field has the wrong type")
    return value


def _str_list(value: Any) -> list[str]:
    return [_typed(v, str) for v in _typed(value, list)]


def _map(value: Any, kind: type) -> dict[str, Any]:
    return {k: _typed(v, kind) for k, v in _typed(value, dict).items()}


def _load_state() -> SyncState | None:
    path = _state_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise GitError(f"can't read {path} (not a sync state: not an object); delete it and run gx sync again") from exc
    try:
        _check_present(data)
        state = SyncState(
            chain=_str_list(data.get("chain")),
            parents=_str_list(data.get("parents")),
            old_heads=_map(data.get("old_heads"), str),
            fork_points=_map(data.get("fork_points"), str),
            own_commits=_map(data.get("own_commits"), int),
            leases=_map(data.get("leases"), str),
            original_branch=_typed(data.get("original_branch"), str),
            original_sha=_typed(data.get("original_sha"), str),
            stopped_at=_typed(data.get("stopped_at", ""), str),
            pushed=_str_list(data.get("pushed", [])),
            finished=_map(data.get("finished", {}), str),
            parent_heads=_map(data.get("parent_heads", {}), str),
            reflogs=_map(data.get("reflogs", {}), str),
        )
    except _BadState as exc:
        raise GitError(f"can't read {path} (not a sync state: {exc}); delete it and run gx sync again") from exc
    problem = state.validate()
    if problem:
        raise GitError(f"can't read {path} ({problem}); delete it and run gx sync again")
    return state


def _clear_state(chain: list[str]) -> None:
    """Remove the saved state once chain is synced.

    The state of a stopped sync with unfinished branches outside chain stays:
    it belongs to another stack (or a sibling), which gx sync --continue can
    still finish.
    """
    if _unfinished_outside(_stopped_sync(), chain):
        return
    try:
        _state_path().unlink()
    except (OSError, GitError):
        pass


def _unfinished_outside(prev: SyncState | None, chain: list[str]) -> list[str]:
    """The branches a stopped sync still has to finish that aren't in chain, leaving out deleted ones."""
    if prev is None:
        return []
    return [b for b in prev.chain[1:] if b not in prev.finished and b not in chain and local_branch_exists(b)]


def forget_stopped_branch(branch: str) -> None:
    """Make later syncs plan branch, and the branches stacked on it, without the state of a stopped sync.

    nuke, sweep, retarget and stack call it for each branch they delete, move
    or create. The rest of the state stays for gx sync --continue, which does
    its own checks.
    """
    state = _stopped_sync()
    if state is None or (branch not in state.parent_heads and branch not in state.reflogs):
        return
    state.parent_heads.pop(branch, None)
    state.reflogs.pop(branch, None)
    try:
        _save_state(state)
    except (GitError, OSError):
        pass  # Best effort: _carried_base checks the branch itself as well.


def _note_identity(config: dict, state: SyncState) -> None:
    """Record, for a state about to be saved, what stack.json and the reflogs say about its branches now."""
    state.parent_heads, state.reflogs = {}, {}
    for i, branch in enumerate(state.chain):
        if i > 0 and get_parent_config(config, branch) == state.parents[i]:
            state.parent_heads[branch] = get_parent_head_config(config, branch) or ""
        mark = reflog_mark(read_reflog(branch))
        if mark:
            state.reflogs[branch] = mark


def _rebase(args: list[str]) -> subprocess.CompletedProcess[str]:
    # No timeout: killing a rebase half-way leaves the repo mid-operation.
    return run_git_process(args)


def _verify_synced(state: SyncState, i: int) -> str | None:
    """Check chain[i] sits on its parent's current tip with only its own commits on top.

    A rebase that skipped the branch or dragged in someone else's commits is
    caught before anything is pushed. Returns a description of the problem,
    or None.
    """
    branch, parent = state.chain[i], state.parents[i]
    heads, graph = state.view()
    parent_tip, tip = heads.get(parent, ""), heads.get(branch, "")
    if not parent_tip or not tip:
        return f"{branch} or {parent} no longer exists"
    if not graph.is_ancestor(parent_tip, tip):
        return f"{branch} does not contain the current {parent}"
    # The parent contains the root, so this counts every commit of branch's
    # that the parent lacks.
    own = state.own_commits.get(branch, 0)
    got = graph.count_new(parent_tip, tip)
    if got < 0 or got > own:
        return f"{branch} has {got} commits on top of {parent}, but only {own} of its own"
    return None


def _report_unexpected(state: SyncState, problem: str) -> None:
    """Stop a sync whose rebase finished but left a branch somewhere unexpected.

    Every branch it rewrote and hasn't pushed is put back where it was before
    the sync, and the starting branch is checked out again.
    """
    print_error(f"Sync stopped: {problem}. Nothing more was pushed.")
    state.failed = True
    restored, kept, left = _restore_old_heads(state)
    state.forget()
    # A run that put every branch back where it found them changed nothing,
    # so a saved state is kept: for --continue it still describes the repo,
    # and for a fresh sync it is the earlier stopped sync, untouched.
    keep = not kept and not left
    if not keep:
        _clear_state(state.chain)
    if restored:
        was = "it was" if len(restored) == 1 else "they were"
        when = RESUME if state._resumed else "the sync"
        console.print(
            f"  Put {', '.join(restored)} back where {was} before {when}.", markup=False, highlight=False,
        )
    if kept:
        is_are = "it is" if len(kept) == 1 else "they are"
        console.print(
            f"  Left {', '.join(kept)} as {is_are}: changed outside this run of gx sync.",
            markup=False, highlight=False,
        )
    if left:
        console.print("  These branches could not be put back; to do it by hand:")
        for branch in left:
            console.print(f"    git branch -f {branch} {state.restore_point(branch)}", markup=False, highlight=False)
        console.print("  (use git reset --keep <commit> for the branch you are on)")
    if keep and state._resumed:
        console.print(f"  The stopped sync is kept: run {RESUME} again, or gx sync to start over.", markup=False)
    try:
        _restore_original(state)
    except typer.Exit:
        pass


def _restore_old_heads(state: SyncState) -> tuple[list[str], list[str], list[str]]:
    """Move each chain branch this run of the sync rewrote but didn't push back to where this run found it.

    For a fresh sync that is its pre-sync commit.

    A branch is only moved while it is still where this run's rebase left it,
    so commits made after the sync started (like a resolved conflict) are
    never thrown away; those branches are returned as kept. Each move is a
    compare-and-swap against the commit the branch is on now. Returns the
    branches moved, kept and those that couldn't be moved.
    """
    if rebase_in_progress():
        return [], [], list(state.chain[1:])
    heads = get_local_branch_heads()
    try:
        current = get_current_branch()
    except GitError:
        current = ""
    restored: list[str] = []
    kept: list[str] = []
    left: list[str] = []
    for branch in state.chain[1:]:
        old, now = state.restore_point(branch), heads.get(branch, "")
        if now == old or branch in state.pushed:
            continue
        if now and now != state._rewritten.get(branch):
            kept.append(branch)
            continue
        try:
            if not now:
                raise GitError(f"branch {branch} no longer exists")
            if branch == current:
                run_git(["reset", "--quiet", "--keep", old])
            else:
                run_git(["update-ref", "-m", "gx sync: put back after a failed sync", f"refs/heads/{branch}", old, now])
            restored.append(branch)
        except GitError:
            left.append(branch)
    return restored, kept, left


def _update_refs_blocker(state: SyncState, heads: dict[str, str]) -> str:
    """Why a single `git rebase --update-refs` can't sync this chain correctly, or "".

    It only updates the branches it finds inside the rebased range, so every
    branch must still contain its parent's tip, and no other branch may
    point into that range (it would be moved along).
    """
    chain = state.chain
    if not supports_update_refs():
        return "Git < 2.38"
    if not _is_linear_chain(state):
        return "the stack has siblings"
    for i in range(2, len(chain)):
        if state.fork_points[chain[i]] != heads[chain[i - 1]]:
            return f"{chain[i]} is not based on the current {chain[i - 1]}"
    fork = state.fork_points[chain[1]]
    if not fork:
        return "no common history"
    tip = heads[chain[-1]]
    lines = [line.split() for line in run_git(["rev-list", "--parents", f"{fork}..{tip}"], check=False).splitlines()]
    in_range = {f[0] for f in lines if f}
    # A rebase flattens merges, and a child that merged its parent would have
    # its own commits moved into the parent.
    if any(len(f) > 2 for f in lines):
        return "the stack contains merge commits"
    # --update-refs only moves branches whose tip it replays: a branch with no
    # commits of its own would stay behind.
    for branch in chain[1:-1]:
        if heads[branch] not in in_range:
            return f"{branch} has no commits of its own"
    moving = set(chain[1:])
    for name in sorted(heads):
        if name not in moving and heads[name] in in_range:
            return f"branch {name} points into the stack and would be moved too"
    return ""


_REFS_DONE, _REFS_FAILED, _REFS_CONFLICT = "done", "failed", "conflict"


def _sync_with_update_refs(state: SyncState) -> str:
    """Sync a linear chain with one `git rebase --update-refs`.

    Returns _REFS_DONE when every branch is rebased, _REFS_FAILED when it
    failed (see _sync_stopped), and _REFS_CONFLICT when it hit a conflict and
    was aborted, which puts every branch back: the caller then redoes the
    chain branch by branch and stops in the branch that conflicts. Left
    stopped, the --update-refs rebase would move every branch at once when
    the user finishes it, and gx sync --continue could no longer tell the
    commits that rebase made from ones the user changed afterwards.
    """
    chain = state.chain
    root, tip = chain[0], chain[-1]
    console.print(f"  Rebasing stack onto {root} (using --update-refs)...", markup=False)
    # --update-refs never moves a branch that is checked out, and the branch
    # sync was started from still counts as checked out while git rebases
    # another one. Start from the tip so only the tip is checked out, and
    # the rebase moves it directly.
    try:
        checkout_branch(tip)
    except GitError as e:
        print_error(f"Failed to check out {tip}: {e}")
        return _REFS_FAILED
    state.stopped_at = chain[1]
    heads, _ = state.view()
    fork = state.fork_points[chain[1]]
    result = _rebase(["rebase", "--update-refs", "--onto", heads[root], fork, *not_an_option(tip)])
    state.forget()
    if result.returncode != 0:
        if not rebase_in_progress():
            _handle_rebase_failure(result.stdout + result.stderr, RESUME)
            return _REFS_FAILED
        aborted = _rebase(["rebase", "--abort"])
        if aborted.returncode != 0:
            print_error(
                "Rebase conflict encountered, and git rebase --abort failed: "
                + (aborted.stdout + aborted.stderr).strip()
            )
            console.print("  Finish or abort the rebase by hand, then run gx sync again.")
            # Nothing is saved or pushed, and a saved state of an earlier
            # stopped sync is left as it was.
            state.failed = True
            return _REFS_FAILED
        state.stopped_at = ""
        return _REFS_CONFLICT
    state.stopped_at = ""
    state.note_rewritten(chain[1:])
    for i in range(1, len(chain)):
        problem = _verify_synced(state, i)
        if problem:
            _report_unexpected(state, problem)
            return _REFS_FAILED
        print_success(f"Rebased {chain[i]}")
    return _REFS_DONE


def _sync_with_onto(state: SyncState) -> bool:
    """Rebase each branch not yet on its parent's tip, moving only the commits after its fork point."""
    console.print("  Rebasing stack (using --onto)...")
    for i in range(1, len(state.chain)):
        branch = state.chain[i]
        if _verify_synced(state, i) is not None:
            heads, _ = state.view()
            state.stopped_at = branch
            result = _rebase(rebase_args("--onto", heads[state.parents[i]], state.fork_points[branch], branch))
            state.forget()
            if result.returncode != 0:
                _handle_rebase_failure(result.stdout + result.stderr, RESUME)
                return False
            state.stopped_at = ""
            state.note_rewritten([branch])
            problem = _verify_synced(state, i)
            if problem:
                _report_unexpected(state, problem)
                return False
        print_success(f"Rebased {branch}")
    return True


def _chain_parents(config: dict, chain: list[str]) -> list[str]:
    """For each branch in a topologically sorted chain, the branch to rebase it onto.

    That is its recorded stack parent when the parent is earlier in the
    chain, otherwise the previous branch (for chains given on the command
    line without stack metadata). The root's entry is "".
    """
    parents = [""] * len(chain)
    pos: dict[str, int] = {}
    for i, branch in enumerate(chain):
        if i > 0:
            parents[i] = chain[i - 1]
            recorded = get_parent_config(config, branch)
            if recorded is not None and pos.get(recorded, i) < i:
                parents[i] = recorded
        pos[branch] = i
    return parents


def _is_linear_chain(state: SyncState) -> bool:
    """True if every branch of the chain is rebased onto the branch just before it.

    So no two branches being synced share a parent. Branches outside the
    chain, like another stack on the same trunk, don't matter: --update-refs
    only moves what it replays, and anything pointing into the rebased range
    is refused separately.
    """
    return all(state.parents[i] == state.chain[i - 1] for i in range(2, len(state.chain)))


def _rebase_in_progress() -> bool:
    return rebase_in_progress()


def _handle_rebase_failure(output: str, next_step: str) -> None:
    """Show conflict info and resolution steps, ending with next_step.

    When git refused to start the rebase at all (a locked index, a failing
    pre-rebase hook, an unknown upstream) there is nothing to continue, so
    git's output is shown instead of conflict instructions.
    """
    if not rebase_in_progress():
        print_error("Rebase failed before it started.")
        if output.strip():
            console.print()
            for line in output.strip().splitlines():
                console.print(f"  {line}", markup=False, highlight=False)
        return
    print_error("Rebase conflict encountered")
    console.print()

    conflicts = run_git(["diff", "--name-only", "--diff-filter=U"], check=False)
    if conflicts:
        console.print("  Conflicting files:")
        for f in conflicts.splitlines():
            console.print(f"    {f}", markup=False, highlight=False)
        console.print()

    console.print("  To resolve:")
    console.print("    1. Fix the conflicts in the listed files")
    console.print("    2. Run: git add <files> && git rebase --continue", markup=False)
    console.print(f"    3. Run: {next_step}", markup=False, highlight=False)
    console.print("  To give up instead: git rebase --abort")


def _root_is_fresh(root: str, fetch: bool) -> bool:
    """Refuse to sync onto a root branch that is behind its remote.

    Rebasing onto a stale local root would "succeed" without picking up
    commits that already landed upstream (e.g. a merged parent PR); see
    issue #4.
    """
    status = check_upstream(root, fetch=fetch)
    if status["fetch_error"]:
        print_warning(f"Could not fetch the latest {root}; using the last-known remote state.")
    behind = int(status["behind"])
    if behind == 0:
        return True
    plural = "s" if behind != 1 else ""
    print_error(
        f"{root} is {behind} commit{plural} behind {status['ref']}. "
        f"Syncing now would rebase onto a stale {root}."
    )
    console.print()
    console.print("  Update it first, then re-run gx sync:")
    console.print(f"    git checkout {root} && git pull --ff-only", markup=False)
    return False


def _push_branches(state: SyncState, branches: list[str]) -> bool:
    """Push branches in one git push, never overwriting commits the stack hasn't seen."""
    if not branches:
        return True
    console.print()
    console.print("  Pushing updated branches...")
    pushed = True
    heads, _ = state.view()
    results = force_push_branches(branches, expect=state.leases)
    for branch in branches:
        error = results.get(branch)
        if error is None:
            print_success(f"Pushed {branch}")
            if branch not in state.pushed:
                state.pushed.append(branch)
            # Any later push of the branch must expect what was just pushed.
            state.leases[branch] = heads[branch]
        else:
            pushed = False
            print_warning(f"Failed to push {branch}: {error}")
    return pushed


def _record_parent_heads(config: dict, state: SyncState, branches: list[str]) -> None:
    heads, _ = state.view()
    for branch in branches:
        parent = state.parents[state.chain.index(branch)]
        if parent not in heads:
            raise GitError(f"branch {parent} disappeared during sync")
        if branch in config["branches"]:
            config["branches"][branch]["parent_head"] = heads[parent]
    save_stack_config(config)


def _restore_original(state: SyncState) -> None:
    if state.original_branch:
        try:
            checkout_branch(state.original_branch)
        except GitError as exc:
            print_error(f"Failed to restore {state.original_branch}: {exc}")
            raise typer.Exit(1) from exc
    elif state.original_sha:
        try:
            run_git(["checkout", "--quiet", "--detach", state.original_sha])
        except GitError as exc:
            print_error(f"Failed to restore the detached HEAD at {state.original_sha[:7]}: {exc}")
            raise typer.Exit(1) from exc


def _sync_stopped(config: dict, state: SyncState) -> None:
    """Save a sync that hit a conflict, record and push the finished branches, and stop."""
    if state.failed:
        raise typer.Exit(1)
    in_progress = rebase_in_progress()
    if not in_progress and not state._rewritten:
        # Nothing was rebased in this run (a checkout failed, or git refused
        # to start the rebase): nothing is recorded or pushed either.
        console.print()
        console.print("  Nothing was changed.")
        if state._resumed:
            console.print(f"  Fix the problem above, then run: {RESUME}", markup=False)
        else:
            try:
                _restore_original(state)
            except typer.Exit:
                pass
        raise typer.Exit(1)
    # A branch counts as finished when it comes before the one the sync
    # stopped in, sits on its parent and that parent is the root or finished
    # too, so nothing is pushed on top of a stale parent. Branches after the
    # stop are left alone, even one that already sits on its parent.
    finished = {state.chain[0]}
    stop = state.chain.index(state.stopped_at) if state.stopped_at in state.chain else len(state.chain)
    for i in range(1, stop):
        branch = state.chain[i]
        if state.parents[i] in finished and _verify_synced(state, i) is None:
            finished.add(branch)
    done = [b for b in state.chain[1:] if b in finished]
    if done:
        try:
            _record_parent_heads(config, state, done)
        except (GitError, OSError) as exc:
            print_warning(f"Could not update the stack config: {exc}")
        _push_branches(state, [b for b in done if b not in state.pushed])
    heads, _ = state.view()
    state.finished = {b: heads[b] for b in done}
    prev = _stopped_sync()
    if prev is not None and _unfinished_outside(prev, state.chain):
        print_warning(
            f"This replaces the stopped sync of {' -> '.join(prev.chain)}: gx sync --continue can't finish "
            "that one any more. Run gx sync on it again after this one."
        )
    _note_identity(config, state)
    try:
        _save_state(state)
    except (GitError, OSError) as exc:
        print_warning(f"Could not save the sync state ({exc}). Afterwards, run gx sync again.")
    console.print()
    if in_progress:
        after = "No branch was pushed." if not done else "Branches after it were not updated or pushed."
        console.print(f"  Sync stopped at {state.stopped_at}. {after}", markup=False)
    else:
        console.print(f"  Sync stopped at {state.stopped_at}. Fix the problem above, then run: {RESUME}", markup=False)
    raise typer.Exit(1)


def _finish_sync(config: dict, state: SyncState) -> None:
    """Check every branch, record the new parent heads, push, and go back to where the sync started."""
    for i in range(1, len(state.chain)):
        problem = _verify_synced(state, i)
        if problem:
            _report_unexpected(state, problem)
            raise typer.Exit(1)
    _clear_state(state.chain)
    branches = state.chain[1:]
    ok = True
    try:
        _record_parent_heads(config, state, branches)
        ok = _push_branches(state, [b for b in branches if b not in state.pushed])
    except (GitError, OSError) as exc:
        print_error(str(exc))
        ok = False
    _restore_original(state)
    if not ok:
        raise typer.Exit(1)
    console.print()
    print_success(f"Stack sync complete. {len(branches)} branches updated.")


def _accept_resolved(state: SyncState, i: int) -> str | None:
    """Take chain[i], the branch the sync stopped in, as the user left it.

    Its parent is the root or a finished branch, both checked to be where the
    sync left them, so it is the commit the stopped rebase moved the branch
    onto. When the branch contains it, every commit on top counts as the
    branch's own, including the resolution and commits added since. Returns
    the problem, or None.
    """
    branch, parent = state.chain[i], state.parents[i]
    heads, graph = state.view()
    if graph.is_ancestor(heads[parent], heads[branch]):
        state.fork_points[branch] = heads[parent]
        n = graph.count_new(heads[parent], heads[branch])
        if n > state.own_commits.get(branch, 0):
            state.own_commits[branch] = n
        return None
    return f"{branch} changed since the sync stopped and does not contain {parent}. Run gx sync again."


def _check_continuable(state: SyncState) -> str | None:
    """Rules (a) to (c) of _continue_sync; the branch the sync stopped in is taken as the user left it."""
    heads, _ = state.view()
    root = state.chain[0]
    if root not in heads:
        return f"Branch {root} no longer exists. Run gx sync again."
    if heads[root] != state.old_heads[root]:
        # The finished branches sit on the root as it was; a root that moved
        # since would need them all rebased (and pushed) again.
        return f"{root} changed since the sync stopped. Run gx sync again."
    for i in range(1, len(state.chain)):
        branch = state.chain[i]
        if branch not in heads:
            return f"Branch {branch} no longer exists. Run gx sync again."
        sha = heads[branch]
        lease = state.leases.get(branch, "")
        if branch in state.pushed and sha != lease:
            return (
                f"{branch} changed since the sync pushed it. Put it back with git branch -f {branch} {lease} "
                f"(or git reset --keep {lease} on it), or run gx sync again."
            )
        if branch in state.finished:
            if sha != state.finished[branch]:
                return f"{branch} changed since the sync stopped. Run gx sync again."
        elif sha == state.old_heads[branch]:
            # Not reached yet, or its rebase was aborted: it is rebased from
            # its fork point as planned.
            continue
        elif branch == state.stopped_at:
            problem = _accept_resolved(state, i)
            if problem:
                return problem
        else:
            return f"{branch} changed since the sync stopped. Run gx sync again."
    return None


def _continue_plan(state: SyncState) -> list[str]:
    """What gx sync --continue would do, for --dry-run.

    Every branch that isn't on its parent's tip or whose parent is rebased is
    rebased, then every branch not pushed yet is pushed.
    """
    actions = [f"Would continue sync: {' -> '.join(state.chain)}", ""]
    moved: set[str] = set()
    push: list[str] = []
    for i in range(1, len(state.chain)):
        branch, parent = state.chain[i], state.parents[i]
        if parent in moved or _verify_synced(state, i) is not None:
            moved.add(branch)
            actions.append(f"Rebase {branch} onto {parent}")
        if branch not in state.pushed:
            push.append(branch)
    if not moved:
        actions.append("Every branch already sits on its parent")
    if push:
        actions.append(f"Push {', '.join(push)} with {' '.join(force_push_args())}")
    return actions


def _stopped_sync() -> SyncState | None:
    """The saved state of a sync that stopped and is now planned afresh, or None without a readable one."""
    try:
        return _load_state()
    except GitError:
        return None


def _carried_base(prev: SyncState | None, config: dict, branch: str, parent: str, tip: str) -> str:
    """The last commit of parent's below branch's own commits that the stopped sync prev knew, or "".

    It is "" unless prev provably still describes branch, now on tip. gx sync
    then plans branch from stack.json and the parent's tip alone: a commit
    dropped from the parent that comes back on branch is seen and dropped
    again, a commit of branch's left out by mistake may be lost.

    All of this must hold:

    - prev synced branch onto the same parent and hadn't finished it (a
      finished branch has an up-to-date parent_head);
    - stack.json has the parent and parent_head for branch that it had then;
    - the reflogs of branch and parent start with what they held then. Git
      deletes the reflog with the branch and moves it on a rename, so a branch
      that was deleted and made again, or took over the name, has another one;
    - branch still contains its own commits as the sync knew them: the commit
      it was on, with commits on top of the fork point planned for it, or the
      result of its rebase onto the commit the sync left parent on, as git
      recorded it in the reflog when the user finished that rebase. A branch
      reset and built anew contains neither. One that contains both (merged by
      hand) is ambiguous.
    """
    if prev is None or branch not in prev.chain[1:] or branch in prev.finished:
        return ""
    if prev.parents[prev.chain.index(branch)] != parent:
        return ""
    if branch not in prev.parent_heads or get_parent_config(config, branch) != parent:
        return ""
    if (get_parent_head_config(config, branch) or "") != prev.parent_heads[branch]:
        return ""
    log = read_reflog(branch)
    n = reflog_continues(log, prev.reflogs.get(branch, ""))
    old, fork = prev.old_heads[branch], prev.fork_points[branch]
    if n == 0 or log[n - 1].sha != old or not reflog_continues(read_reflog(parent), prev.reflogs.get(parent, "")):
        return ""
    on_old = old != fork and is_ancestor(fork, old) and is_ancestor(old, tip)
    onto = prev.finished.get(parent, "")
    rebased = bool(onto) and any(
        log[j].finished_rebase(branch, onto) and log[j].sha != onto
        and is_ancestor(old, log[j - 1].sha) and is_ancestor(log[j].sha, tip)
        for j in range(n, len(log))
    )
    if on_old and not rebased:
        return fork
    if rebased and not on_old:
        return onto
    return ""


def _is_later(graph: CommitGraph, fork: str, base: str) -> bool:
    """True if base is a later commit than fork on the same line.

    When neither contains the other, fork stands: base then never leaves out
    anything but the commits between the two.
    """
    return bool(fork) and bool(base) and base != fork and graph.is_ancestor(fork, base)


@dataclass
class LeftOut:
    """Commits a sync leaves out of a branch only because of what a stopped sync saved.

    A plan without it would keep them. commits holds "<short SHA> <subject>",
    newest first.
    """

    branch: str
    parent: str
    tip: str
    commits: list[str]

    def summary(self) -> str:
        n = len(self.commits)
        return f"{n} commit{'s' if n != 1 else ''} that {self.parent} no longer has"


def _find_left_out(branch: str, parent: str, heads: dict[str, str], fork: str, base: str) -> list[LeftOut]:
    """The commits in fork..base that parent doesn't have; empty when there are none.

    Not even rebased or amended: the same patch, or the same author, time and
    subject.
    """
    log = ["log", "--no-show-signature", "--format=%H%x09%an%x09%ae%x09%at%x09%s"]
    tip = heads[parent]
    cherry = run_git(["cherry", tip, base, fork], check=False).split("\n")
    kept = {line[2:] for line in cherry if line.startswith("- ")}
    in_parent = {line.partition("\t")[2] for line in run_git([*log, f"{base}..{tip}"], check=False).split("\n")}
    commits = []
    for line in run_git([*log, "--no-merges", f"{fork}..{base}", f"^{tip}"], check=False).split("\n"):
        sha, tab, stamp = line.partition("\t")
        if not tab or sha in kept or stamp in in_parent:
            continue
        commits.append(f"{sha[:7]} {stamp.split(chr(9), 3)[-1]}")
    return [LeftOut(branch, parent, heads[branch], commits)] if commits else []


def _left_out_plan(left_out: list[LeftOut]) -> list[str]:
    lines = []
    for item in left_out:
        lines.append(f"Leave out of {item.branch} {item.summary()}:")
        lines += [f"  {c}" for c in item.commits]
    return lines


def _print_left_out(left_out: list[LeftOut]) -> None:
    """Say which commits the sync is about to leave out of a branch and how to get them back."""
    for item in left_out:
        print_warning(f"Leaving out of {item.branch} {item.summary()}:")
        for c in item.commits:
            console.print(f"    {c}", markup=False, highlight=False, soft_wrap=True)
        console.print(
            f"  {item.branch} was on {item.tip}. To get that back: git branch <name> {item.tip}",
            markup=False, highlight=False, soft_wrap=True,
        )


def _continue_left_out(config: dict, state: SyncState) -> list[LeftOut]:
    """What --continue leaves out of the branches the sync hasn't reached because of the fork points it saved."""
    heads, graph = state.view()
    out: list[LeftOut] = []
    for branch, parent in zip(state.chain[1:], state.parents[1:]):
        if heads[branch] != state.old_heads[branch] or branch in state.finished:
            continue
        parent_head = get_parent_head_config(config, branch) or ""
        fork, _ = fork_point(heads[branch], heads[parent], parent_head, ancestor=graph.is_ancestor)
        base = state.fork_points[branch]
        if _is_later(graph, fork, base):
            out += _find_left_out(branch, parent, heads, fork, base)
    return out


def _continue_sync(dry_run: bool = False, no_fetch: bool = False) -> None:
    """Resume a sync that stopped on a conflict, once that rebase is finished (or aborted).

    With dry_run it only shows what it would do.

    Before it changes anything, it checks that the stopped sync can still be
    finished as planned, and refuses with nothing changed otherwise:

    (a) every branch the sync finished is still on the commit it left it on;
        for a pushed branch that is the commit pushed (its lease);
    (b) the branch the sync stopped in is either back on its pre-sync commit
        (the rebase was aborted) or contains its parent: the commits on top,
        including the resolution and any added since, are the branch's own;
    (c) the root and every branch the sync hasn't reached are still on their
        pre-sync commits;
    (d) the checks a fresh gx sync makes first still pass: no rebase in
        progress, a clean tree, no trunk to rebase, no branch checked out in
        another worktree, and a root that isn't behind its remote;
    (e) the saved state is complete and well formed (see SyncState.validate).
    """
    try:
        state = _load_state()
    except GitError as exc:
        print_error(str(exc))
        raise typer.Exit(1)
    if state is None:
        print_error("There is no stopped gx sync to continue.")
        raise typer.Exit(1)
    state._resumed = True
    if rebase_in_progress():
        print_error("A rebase is still in progress.")
        console.print("  Fix the conflicts, then run: git add <files> && git rebase --continue", markup=False)
        console.print("  Or give up on this branch for now: git rebase --abort")
        console.print("  Then run gx sync --continue again.")
        raise typer.Exit(1)
    if not is_clean_working_tree():
        print_error("You have uncommitted changes. Stash or commit them before continuing the sync.")
        raise typer.Exit(1)
    config = load_stack_config()
    problem = _trunk_rebased(config, state.chain) or _check_continuable(state)
    if problem:
        print_error(problem)
        raise typer.Exit(1)
    root = state.chain[0]
    problems = _locked_branches(state.chain[1:])
    left_out = _continue_left_out(config, state)
    if dry_run:
        status = check_upstream(root, fetch=False)
        if status["behind"]:
            behind = int(status["behind"])
            problems.append(f"{root} is {behind} commit{'s' if behind != 1 else ''} behind {status['ref']}")
        actions = [*_continue_plan(state), *_left_out_plan(left_out)]
        if problems:
            actions.append("")
            actions += [f"Would abort: {p}" for p in problems]
        print_dry_run(actions)
        return
    _refuse_problems(problems, root, no_fetch)
    heads, _ = state.view()
    state._start = dict(heads)
    console.print()
    console.print(f"[bold]Continuing sync:[/bold] {escape(' -> '.join(state.chain))}")
    console.print()
    _print_left_out(left_out)
    if not _sync_with_onto(state):
        _sync_stopped(config, state)
    _finish_sync(config, state)


def _locked_branches(branches: list[str]) -> list[str]:
    """A description of each of branches checked out in another worktree: git can't rebase it there."""
    locked = worktree_branches()
    return [
        f"{b} is checked out in another worktree ({locked[b]}); switch that worktree to another branch first"
        for b in branches if b in locked
    ]


def _refuse_problems(problems: list[str], root: str, no_fetch: bool) -> None:
    """Stop a sync before it changes anything when the checks found a problem or the root is behind its remote."""
    if problems:
        for problem in problems:
            print_error(f"Can't sync: {problem}.")
        raise typer.Exit(1)
    # Make sure we are not about to rebase onto a stale root (issue #4)
    if not _root_is_fresh(root, fetch=not no_fetch):
        raise typer.Exit(1)


def sync(
    branches: Optional[List[str]] = typer.Argument(None, help="Branches to sync in order."),
    stack_flag: bool = typer.Option(
        False, "--stack", help="Auto-detect and sync the current branch's full stack."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would happen."),
    no_fetch: bool = typer.Option(
        False, "--no-fetch", help="Don't fetch the root branch's remote before checking it is up to date."
    ),
    resume: bool = typer.Option(False, "--continue", help="Resume a sync that stopped on a rebase conflict."),
) -> None:
    """Rebase and push a chain of stacked branches in sequence."""
    try:
        ensure_git_repo()
    except GitError as e:
        print_error(str(e))
        raise typer.Exit(1)

    if resume:
        _continue_sync(dry_run=dry_run, no_fetch=no_fetch)
        return

    try:
        original_branch = get_current_branch()
    except GitError:
        original_branch = ""
    original_sha = run_git(["rev-parse", "--verify", "-q", "HEAD"], check=False)

    config = load_stack_config()

    # Determine the chain
    if stack_flag:
        chain = _auto_detect_chain()
        if not chain:
            print_info("No stack detected for the current branch.")
            raise typer.Exit(0)
    elif branches:
        try:
            chain, added = _explicit_chain(config, list(branches))
        except GitError as exc:
            print_error(str(exc))
            raise typer.Exit(1) from exc
        for branch in added:
            print_info(f"Including {branch}: a branch in this sync is stacked on it.")
    else:
        chain = _auto_detect_chain()
        if not chain:
            print_error("No branches specified. Use --stack or provide branch names.")
            raise typer.Exit(1)

    for branch in chain:
        cycle = cycle_from(config, branch)
        if cycle:
            print_error(
                f"stack.json has a cycle: {' -> '.join(cycle)}. "
                "Fix the parents in .git/gx/stack.json, then run gx sync again."
            )
            raise typer.Exit(1)

    if len(chain) < 2:
        print_info("Need at least 2 branches (root + 1 child) to sync.")
        raise typer.Exit(0)
    problem = _trunk_rebased(config, chain)
    if problem:
        print_error(problem)
        raise typer.Exit(1)

    root = chain[0]
    sync_branches = chain[1:]
    parents = _chain_parents(config, chain)

    heads = get_local_branch_heads()
    for branch in chain:
        if branch not in heads:
            print_error(f"Branch '{branch}' does not exist.")
            if branch == root:
                console.print("  Its stacked branches need a new parent. Run: gx retarget <branch> <new-parent>")
            raise typer.Exit(1)

    console.print()
    console.print(f"[bold]Syncing stack:[/bold] {escape(' -> '.join(chain))}")
    console.print()

    state = SyncState(
        chain=chain,
        parents=parents,
        old_heads={b: heads[b] for b in chain},
        original_branch=original_branch,
        original_sha=original_sha,
    )
    state._start = dict(state.old_heads)
    problems: list[str] = []
    _, before = state.view()
    prev = _stopped_sync()
    left_out: list[LeftOut] = []
    for i, branch in enumerate(sync_branches, 1):
        parent = parents[i]
        parent_head = get_parent_head_config(config, branch) or ""
        fork, _ = fork_point(heads[branch], heads[parent], parent_head, ancestor=before.is_ancestor)
        if not fork:
            problems.append(f"{branch} and {parent} have no common history")
        # A stopped sync may know of later commits that were the parent's.
        base = _carried_base(prev, config, branch, parent, heads[branch])
        if _is_later(before, fork, base):
            left_out += _find_left_out(branch, parent, heads, fork, base)
            fork = base
        state.fork_points[branch] = fork
        state.own_commits[branch] = before.count_new(fork, heads[branch])
    problems += _locked_branches(sync_branches)
    blocker = _update_refs_blocker(state, heads)

    if dry_run:
        strategy = "--update-refs strategy" if not blocker else f"--onto strategy ({blocker})"
        major, minor, _ = get_git_version()
        actions = [
            f"Would sync stack: {' -> '.join(chain)}",
            "",
            f"Git {major}.{minor} detected, will use {strategy}",
        ]
        for i, branch in enumerate(sync_branches, 1):
            actions.append(f"Rebase {branch} onto {parents[i]}")
        actions += _left_out_plan(left_out)
        actions.append(f"Push {', '.join(sync_branches)} with {' '.join(force_push_args())}")
        # Dry run never touches the network: compare against the last-known remote ref.
        status = check_upstream(root, fetch=False)
        if status["behind"]:
            behind = int(status["behind"])
            problems.append(f"{root} is {behind} commit{'s' if behind != 1 else ''} behind {status['ref']}")
        if problems:
            actions.append("")
            actions += [f"Would abort: {p}" for p in problems]
        print_dry_run(actions)
        return

    if rebase_in_progress():
        print_error(
            "A rebase is in progress. Finish it with git rebase --continue "
            "(then gx sync --continue to resume a stopped sync) or git rebase --abort."
        )
        raise typer.Exit(1)
    if not is_clean_working_tree():
        print_warning("You have uncommitted changes. Stash or commit them before syncing.")
        raise typer.Exit(1)
    _refuse_problems(problems, root, no_fetch)
    if len(sync_branches) >= SYNC_CONFIRM_THRESHOLD:
        if not confirm_action(f"Sync {len(sync_branches)} branches?"):
            print_info("Cancelled.")
            raise typer.Exit(0)

    _print_left_out(left_out)
    # Before rewriting anything, note which remote tips each branch already contains.
    state.leases = integrated_remote_tips(heads, sync_branches)
    # A saved state of an earlier stopped sync stays until this run has
    # changed something: then it saves its own state (stopped) or clears it
    # (done). A run that fails with nothing changed leaves it as it was, so
    # that sync can still be continued.

    if not blocker:
        outcome = _sync_with_update_refs(state)
        success = outcome == _REFS_DONE
        if outcome == _REFS_CONFLICT:
            print_info("A commit conflicts. Rebasing branch by branch (--onto) to stop in the branch it belongs to.")
            success = _sync_with_onto(state)
    else:
        print_info(f"Rebasing branch by branch (--onto): {blocker}.")
        success = _sync_with_onto(state)
    if not success:
        _sync_stopped(config, state)
    _finish_sync(config, state)


def _trunk_names(config: dict) -> set[str]:
    """Branches sync must never rebase or force-push.

    That is the configured trunk, the detected head branch, main and master.
    """
    names = {"main", "master", get_head_branch()}
    configured = config.get("metadata", {}).get("main_branch")
    if configured:
        names.add(configured)
    return names


def _trunk_rebased(config: dict, chain: list[str]) -> str:
    """Why this plan would rebase and force-push a trunk branch, or "". Only chain[0] stays where it is."""
    trunks = _trunk_names(config)
    for i in range(1, len(chain)):
        if chain[i] in trunks:
            return (
                f"Refusing to sync: {chain[i]} is a trunk branch and would be rebased onto {chain[i - 1]}. "
                "A trunk can only be the first branch of a sync."
            )
    return ""


def _explicit_chain(config: dict, args: list[str]) -> tuple[list[str], list[str]]:
    """Turn the branches given on the command line into the chain to sync, plus the branches it added.

    The first branch is the root (or the trunk, when it is listed), and it is
    never rebased. Duplicates are dropped, and a tracked branch whose stack
    parent was left out is preceded by that parent, so its commits aren't
    dropped. A branch stacked on something outside the sync entirely is
    refused (GitError), as is an order that would rebase the root.
    """
    listed = list(dict.fromkeys(args))
    member = set(listed)
    trunks = _trunk_names(config)
    root = next((b for b in listed if b in trunks), listed[0])
    # The root can't be stacked on another branch of the sync: it would have
    # to be rebased onto it. A cycle back to the root is reported later.
    above: list[str] = []
    seen = {root}
    parent = get_parent_config(config, root)
    while parent and parent not in seen:
        seen.add(parent)
        above.append(parent)
        parent = get_parent_config(config, parent)
    if parent != root:
        for name in above:
            if name in member:
                raise GitError(
                    f"{root} is listed first, but it is stacked on {name}, which is also listed. Put {name} first"
                )
    ordered = [root]
    added: list[str] = []
    for branch in listed:
        if branch == root:
            continue
        # Walk up the recorded parents until one is part of the sync.
        missing: list[str] = []
        seen = {branch}
        parent = get_parent_config(config, branch)
        while parent and parent not in member and parent not in seen:
            seen.add(parent)
            missing.append(parent)
            parent = get_parent_config(config, parent)
        if missing and parent not in member:
            raise GitError(
                f"{branch} is stacked on {missing[0]}, which is not part of this sync and not stacked on {root}. "
                f"Sync {branch} with its own stack, or move it onto {root} first with gx retarget {branch} {root}"
            )
        for name in reversed(missing):
            if name not in member:
                member.add(name)
                added.append(name)
                ordered.append(name)
        ordered.append(branch)
    chain = topo_sort(ordered, config)
    if chain[0] != root:
        raise GitError(
            f"{root} is listed first, but it is stacked on {get_parent_config(config, root)}, "
            f"which is also listed. Put {chain[0]} first"
        )
    return chain, added


def _auto_detect_chain() -> list[str]:
    """Auto-detect the full stack chain from the current branch."""
    try:
        current = get_current_branch()
    except GitError:
        return []

    # Walk up to find the root (chain includes current), then down to descendants.
    # A cycle in the metadata could list an ancestor again as a descendant.
    chain = get_stack_chain(current)
    seen = set(chain)
    for branch in get_descendants(current):
        if branch not in seen:
            seen.add(branch)
            chain.append(branch)
    return chain
