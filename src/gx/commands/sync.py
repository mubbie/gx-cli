"""gx sync: Rebase and push a chain of stacked branches."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import List, Optional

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
    is_clean_working_tree,
    not_an_option,
    rebase_args,
    rebase_in_progress,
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

    def complete(self) -> bool:
        """True if there is a pre-sync head for every chain branch and a fork point for every rebased one."""
        return all(b in self.old_heads for b in self.chain) and all(b in self.fork_points for b in self.chain[1:])


def _state_path() -> Path:
    return Path(get_git_dir()) / "gx" / "sync_state.json"


def _save_state(state: SyncState) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {f.name: getattr(state, f.name) for f in fields(state) if f.name != "failed" and not f.name.startswith("_")}
    # Written the same way as the Go version: these two are left out when empty.
    for name in ("stopped_at", "pushed"):
        if not data[name]:
            del data[name]
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _load_state() -> SyncState | None:
    path = _state_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        state = SyncState(
            chain=list(data["chain"]),
            parents=list(data["parents"]),
            old_heads=dict(data["old_heads"]),
            fork_points=dict(data.get("fork_points") or {}),
            own_commits={k: int(v) for k, v in (data.get("own_commits") or {}).items()},
            leases=dict(data.get("leases") or {}),
            original_branch=data.get("original_branch", ""),
            original_sha=data.get("original_sha", ""),
            stopped_at=data.get("stopped_at", ""),
            pushed=list(data.get("pushed") or []),
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise GitError(f"can't read {path}; delete it and run gx sync again") from exc
    if len(state.chain) < 2 or len(state.parents) != len(state.chain) or not state.complete():
        raise GitError(f"can't read {path}; delete it and run gx sync again")
    return state


def _clear_state() -> None:
    try:
        _state_path().unlink()
    except (OSError, GitError):
        pass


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
    _clear_state()
    state.failed = True
    restored, kept, left = _restore_old_heads(state)
    state.forget()
    if restored:
        was = "it was" if len(restored) == 1 else "they were"
        console.print(f"  Put {', '.join(restored)} back where {was} before the sync.", markup=False, highlight=False)
    if kept:
        is_are = "it is" if len(kept) == 1 else "they are"
        console.print(
            f"  Left {', '.join(kept)} as {is_are}: changed outside this run of gx sync.",
            markup=False, highlight=False,
        )
    if left:
        console.print("  These branches could not be put back; to do it by hand:")
        for branch in left:
            old = state.old_heads.get(branch, "")
            console.print(f"    git branch -f {branch} {old}", markup=False, highlight=False)
        console.print("  (use git reset --keep <commit> for the branch you are on)")
    try:
        _restore_original(state)
    except typer.Exit:
        pass


def _restore_old_heads(state: SyncState) -> tuple[list[str], list[str], list[str]]:
    """Move each chain branch this run of the sync rewrote but didn't push back to its pre-sync commit.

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
        old, now = state.old_heads.get(branch, ""), heads.get(branch, "")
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


def _sync_with_update_refs(state: SyncState) -> bool:
    """Sync a linear chain with one `git rebase --update-refs`. Returns True on success."""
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
        return False
    state.stopped_at = chain[1]
    heads, _ = state.view()
    fork = state.fork_points[chain[1]]
    result = _rebase(["rebase", "--update-refs", "--onto", heads[root], fork, *not_an_option(tip)])
    state.forget()
    if result.returncode != 0:
        _handle_rebase_failure(result.stdout + result.stderr, RESUME)
        return False
    state.stopped_at = ""
    state.note_rewritten(chain[1:])
    for i in range(1, len(chain)):
        problem = _verify_synced(state, i)
        if problem:
            _report_unexpected(state, problem)
            return False
        print_success(f"Rebased {chain[i]}")
    return True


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
    # A branch counts as finished when it sits on its parent and that parent
    # is the root or finished too, so nothing is pushed on top of a stale parent.
    finished = {state.chain[0]}
    for i in range(1, len(state.chain)):
        branch = state.chain[i]
        if branch != state.stopped_at and state.parents[i] in finished and _verify_synced(state, i) is None:
            finished.add(branch)
    done = [b for b in state.chain[1:] if b in finished]
    if not in_progress and not done:
        _clear_state()
        console.print()
        console.print("  Nothing was changed.")
        raise typer.Exit(1)
    if done:
        try:
            _record_parent_heads(config, state, done)
        except (GitError, OSError) as exc:
            print_warning(f"Could not update the stack config: {exc}")
        _push_branches(state, [b for b in done if b not in state.pushed])
    try:
        _save_state(state)
    except (GitError, OSError) as exc:
        print_warning(f"Could not save the sync state ({exc}). Afterwards, run gx sync again.")
    console.print()
    if in_progress:
        console.print(
            f"  Sync stopped at {state.stopped_at}. Branches after it were not updated or pushed.", markup=False,
        )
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
    _clear_state()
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
    """Take the stopped branch chain[i] as the user left it after finishing its rebase.

    It must contain its parent's current tip, and every commit on top of that
    counts as its own, including ones added since. Returns the problem, or None.
    """
    branch, parent = state.chain[i], state.parents[i]
    heads, graph = state.view()
    if not graph.is_ancestor(heads.get(parent, ""), heads.get(branch, "")):
        return f"{branch} changed since the sync stopped and does not contain {parent}. Run gx sync again."
    n = graph.count_new(heads[parent], heads[branch])
    if n > state.own_commits.get(branch, 0):
        state.own_commits[branch] = n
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


def _continue_sync(dry_run: bool = False) -> None:
    """Resume a sync that stopped on a conflict, once that rebase is finished (or aborted).

    With dry_run it only shows what it would do.
    """
    try:
        state = _load_state()
    except GitError as exc:
        print_error(str(exc))
        raise typer.Exit(1)
    if state is None:
        print_error("There is no stopped gx sync to continue.")
        raise typer.Exit(1)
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
    heads = get_local_branch_heads()
    # The branches finished so far sit on the root as it was; a root that
    # moved since would need them all rebased (and pushed) again.
    root = state.chain[0]
    if heads.get(root) != state.old_heads.get(root):
        if root not in heads:
            print_error(f"Branch {root} no longer exists. Run gx sync again.")
        else:
            print_error(f"{root} changed since the sync stopped. Run gx sync again.")
        raise typer.Exit(1)
    for i, branch in enumerate(state.chain):
        if branch not in heads:
            print_error(f"Branch {branch} no longer exists. Run gx sync again.")
            raise typer.Exit(1)
        if i == 0 or heads[branch] == state.old_heads.get(branch):
            continue
        if branch == state.stopped_at:
            # The user finished the stopped rebase, maybe adding commits of
            # their own: that is the branch's new content. One that doesn't
            # contain its parent was changed some other way.
            problem = _accept_resolved(state, i)
            if problem:
                print_error(problem)
                raise typer.Exit(1)
            continue
        # A branch that is neither finished nor where the sync left it was
        # changed since; the saved plan no longer describes it.
        if _verify_synced(state, i) is not None:
            print_error(f"{branch} changed since the sync stopped. Run gx sync again.")
            raise typer.Exit(1)
    if dry_run:
        print_dry_run(_continue_plan(state))
        return
    console.print()
    console.print(f"[bold]Continuing sync:[/bold] {escape(' -> '.join(state.chain))}")
    console.print()
    if not _sync_with_onto(state):
        _sync_stopped(config, state)
    _finish_sync(config, state)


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
        _continue_sync(dry_run=dry_run)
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
    problems: list[str] = []
    _, before = state.view()
    for i, branch in enumerate(sync_branches, 1):
        fork, _ = fork_point(
            heads[branch], heads[parents[i]], get_parent_head_config(config, branch) or "", ancestor=before.is_ancestor,
        )
        if not fork:
            problems.append(f"{branch} and {parents[i]} have no common history")
        state.fork_points[branch] = fork
        state.own_commits[branch] = before.count_new(fork, heads[branch])
    locked = worktree_branches()
    for branch in sync_branches:
        if branch in locked:
            problems.append(
                f"{branch} is checked out in another worktree ({locked[branch]}); "
                "switch that worktree to another branch first"
            )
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
    if problems:
        for problem in problems:
            print_error(f"Can't sync: {problem}.")
        raise typer.Exit(1)
    # Make sure we are not about to rebase onto a stale root (issue #4)
    if not _root_is_fresh(root, fetch=not no_fetch):
        raise typer.Exit(1)
    if len(sync_branches) >= SYNC_CONFIRM_THRESHOLD:
        if not confirm_action(f"Sync {len(sync_branches)} branches?"):
            print_info("Cancelled.")
            raise typer.Exit(0)

    # Before rewriting anything, note which remote tips each branch already contains.
    state.leases = integrated_remote_tips(heads, sync_branches)
    _clear_state()

    if not blocker:
        success = _sync_with_update_refs(state)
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
