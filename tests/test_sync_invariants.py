"""Randomized tests of gx sync and gx sync --continue.

Each seed builds a small stack (2-4 branches, linear or with siblings, some
pushed, some with a commit already on main, some editing a file their parent's
top commit adds or recorded on their parent's commit before its top one,
sometimes one branched off after main moved), moves main so
that up to two branches conflict, runs gx sync, and then plays a user between
the stops: resolving the conflict, committing more on the stopped branch or
another one, amending or resetting a branch, aborting the rebase, switching or
deleting a branch, then running gx sync --continue, or gx sync again, until the
sync is done or refused.

After every step it checks that

- no commit the user made is lost from the local branches;
- a plain gx sync keeps, on every branch, all the commits that were above its
  parent's tip. A commit the user took off the parent may come back that way:
  gx can't tell it from one moved to the child on purpose;
- gx sync --continue brings back no commit the user amended or dropped since
  the sync stopped, on a branch it changed or, once it is done, on any;
- a gx sync that git refuses to start a rebase for changes nothing, and keeps
  the state of the sync that stopped before it;
- nothing at or after the branch the sync stopped in is pushed;
- every remote branch gx pushed equals the local branch and contains its
  parent as pushed;
- a refusal changes nothing (refs, remote refs, HEAD, the saved state);
- the Go and Python CLIs end in the same state with the same exit status.

A second test (test_sync_after_rework) covers a stopped sync that is never
continued: the user finishes or abandons it by hand, then splits, renames,
nukes, deletes and recreates branches, moves a commit to a branch's existing
child, retargets or stacks them, lands one on main, merges main into one, and
runs a plain gx sync much later, up to three times over. A gx retarget that
stops on a conflict is resolved and run again, or aborted. There it checks that every branch, local or pushed, keeps
every commit the user made on it or moved to it. Only gx retarget onto another
parent may drop one, when it is at or below the branch's parent_head in
stack.json: that one counts as the old parent's.

Like the parity tests it needs GX_GO_BIN. GX_SYNC_SEEDS sets how many seeds run
(default 25) and GX_SYNC_SEED_START the first one:

    GX_GO_BIN=/tmp/gx-go GX_SYNC_SEEDS=500 python -m pytest tests/test_sync_invariants.py -n 8

With GX_BASE_BIN set to another build of the Go CLI, such as the last release,
each plain gx sync and gx retarget also runs with that build on a copy of the
repo: no branch may lose a commit it had that the other build keeps there,
unless a branch below it has the same change (in an amended commit, say).

A seed that ever fails goes into REGRESSION_SEEDS, so it keeps running.
"""

from __future__ import annotations

import json
import os
import random
import shutil
import subprocess
from dataclasses import dataclass, field

import pytest

from tests.test_parity import GO_BIN, Repo, run_gx

pytestmark = pytest.mark.skipif(not GO_BIN, reason="GX_GO_BIN not set (path to a built Go gx binary)")

BASE_BIN = os.environ.get("GX_BASE_BIN", "")
SEED_START = int(os.environ.get("GX_SYNC_SEED_START", "0"))
SEED_COUNT = int(os.environ.get("GX_SYNC_SEEDS", "25"))
# Seeds that found a bug, kept whatever the range above. They reset the stopped
# branch's parent after an --update-refs stop, and gx sync --continue
# force-pushed its dropped commit again.
REGRESSION_SEEDS = (33, 47, 73)
MAX_CONTINUES = 6

ACTIONS = (
    "resolve", "resolve", "resolve-commit", "resolve-commit-other", "resolve-amend", "resolve-reset",
    "abort", "abort-switch", "resolve-switch", "abort-delete", "resolve-delete", "nothing",
)


@dataclass
class Model:
    """What the user did, to check gx against."""

    chain: list[str]
    parents: dict[str, str]
    alive: set[str] = field(default_factory=set)  # subjects that must stay on some local branch
    may_vanish: set[str] = field(default_factory=set)  # already on main: a rebase drops them
    dropped: set[str] = field(default_factory=set)  # amended or reset away since the last plan gx sync made
    stopped: str = ""  # the branch the sync last stopped in
    counter: int = 0

    def next(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}{self.counter}"


class Pair:
    """The same repo built twice, one for each CLI, changed in lockstep."""

    def __init__(self, tmp_path, seed: int) -> None:
        self.repos = {impl: Repo(tmp_path / impl).init() for impl in ("go", "py")}
        self.seed = seed
        self.log: list[str] = []
        self.base = tmp_path / "base"

    @property
    def go(self) -> Repo:
        return self.repos["go"]

    def each(self, fn) -> None:
        for r in self.repos.values():
            fn(r)

    def gx(self, args: list[str], stdin: str = "") -> dict[str, tuple[int, str, dict]]:
        kept = self.base_keeps(args, stdin) if BASE_BIN and "--continue" not in args else {}
        out = {}
        for impl, r in self.repos.items():
            before = r.snapshot()
            res = run_gx(impl, r, args, stdin)
            out[impl] = (res.code, res.out, before, res.snap)
        (gc, gout, _, gsnap), (pc, pout, _, psnap) = out["go"], out["py"]
        self.log.append(f"gx {' '.join(args)} -> go {gc}, py {pc}")
        ctx = self.context(f"--- go ---\n{gout}\n--- py ---\n{pout}")
        assert gc == pc, f"exit status differs: go={gc} py={pc}\n{ctx}"
        for key in sorted(set(gsnap) | set(psnap)):
            assert gsnap.get(key) == psnap.get(key), f"{key} differs\ngo: {gsnap.get(key)}\npy: {psnap.get(key)}\n{ctx}"
        for branch, commits in kept.items():
            have = branch_subjects(self.go, branch)
            lost = [s for s, sha in commits.items() if s not in have and not change_below(self.go, sha, branch)]
            assert not lost, f"{branch} lost {sorted(lost)}, which {BASE_BIN} keeps\n{ctx}"
        return out

    def base_keeps(self, args: list[str], stdin: str) -> dict[str, dict[str, str]]:
        """Per branch, the commits (subject: SHA) it still has after BASE_BIN ran the same command, if that worked.

        A commit the old parent still has doesn't count for gx retarget.
        """
        if args[0] not in ("sync", "retarget"):
            return {}
        shutil.rmtree(self.base, ignore_errors=True)
        shutil.copytree(self.go.base, self.base, symlinks=True)
        r = Repo(self.base)
        r.git("remote", "set-url", "origin", str(r.origin))
        branches = r.git("for-each-ref", "--format=%(refname:lstrip=2)", "refs/heads").splitlines()
        had = {}
        for b in branches:
            log = r.git("log", "--format=%s%x09%H", f"refs/heads/{b}").splitlines()
            had[b] = {ln.split("\t")[0]: ln.split("\t")[1] for ln in log}
        if args[0] == "retarget":
            meta = r.snapshot().get("stack", {}).get(args[1])
            if meta and meta["parent"] != args[2]:
                for subject in had.get(meta["parent"], {}):
                    had[args[1]].pop(subject, None)
        res = subprocess.run([BASE_BIN, *args], cwd=r.work, env=r.env, input=stdin,
                             capture_output=True, text=True, encoding="utf-8")
        if res.returncode != 0 or rebasing(r):
            return {}
        after = {b: branch_subjects(r, b) for b in branches}
        return {b: {s: sha for s, sha in commits.items() if s in after[b]} for b, commits in had.items()}

    def context(self, extra: str = "") -> str:
        return f"seed {self.seed}\n" + "\n".join(self.log) + ("\n" + extra if extra else "")


def git_ok(r: Repo, *args: str) -> bool:
    return subprocess.run(["git", *args], cwd=r.work, env=r.env, capture_output=True).returncode == 0


def branch_subjects(r: Repo, branch: str) -> set[str]:
    return set(r.git("log", "--format=%s", f"refs/heads/{branch}", check=False).splitlines())


def same_files(r: Repo, sha: str, branch: str) -> bool:
    """Whether branch has the files commit sha changes just as sha left them."""
    files = r.git("diff-tree", "-r", "--no-commit-id", "--name-only", sha).splitlines()
    return git_ok(r, "diff", "--quiet", sha, f"refs/heads/{branch}", "--", *files)


def change_below(r: Repo, sha: str, branch: str) -> bool:
    """Whether some branch that branch contains has the change of commit sha."""
    below = r.git("for-each-ref", "--format=%(refname:lstrip=2)", f"--merged=refs/heads/{branch}", "refs/heads")
    return any(same_files(r, sha, b) for b in below.splitlines())


def local_subjects(r: Repo) -> set[str]:
    out = r.git("log", "--format=%s", "--branches")
    return set(out.splitlines())


def rebasing(r: Repo) -> bool:
    return (r.work / ".git" / "rebase-merge").exists() or (r.work / ".git" / "rebase-apply").exists()


def refs(snap: dict, key: str) -> dict[str, str]:
    lines = snap.get(key, "").splitlines()
    return {ln.split()[0]: ln.split()[1] for ln in lines if ln}


# ---------------------------------------------------------------------------
# Building the stack
# ---------------------------------------------------------------------------

def plan_stack(rng: random.Random, more: random.Random | None) -> dict:
    """The stack to build.

    Choices added after the regression seeds were found come from more,
    so rng picks what it always did; without more they are left out.
    """
    names = ["A", "B", "C", "D"][: rng.randint(2, 4)]
    parents = {}
    for i, name in enumerate(names):
        if i == 0:
            parents[name] = "main"
        elif rng.random() < 0.65:
            parents[name] = names[i - 1]
        else:
            parents[name] = rng.choice(["main"] + names[:i])
    n_conflicts = rng.choice([0, 1, 1, 2, 2])
    plan = {
        "names": names,
        "parents": parents,
        "commits": {n: rng.randint(1, 2) for n in names},
        "upstream": {n: rng.random() < 0.25 for n in names},
        "conflicts": set(rng.sample(names, min(n_conflicts, len(names)))),
        "pushed": {n: rng.random() < 0.7 for n in names},
        "start": rng.choice(names + ["main"]),
    }
    # The last branch may be made after main moved. Stacked on main, it then
    # already sits on the root; on another branch, on a parent the sync still
    # has to rebase.
    plan["late"] = ""
    plan["edits_parent"] = set()
    plan["stale"] = set()
    if more is None:
        return plan
    if more.random() < 0.4:
        plan["late"] = names[-1]
        if more.random() < 0.5:
            parents[names[-1]] = "main"
        if parents[names[-1]] == "main":
            # Made from main after it moved, it can't hold a commit main has.
            plan["upstream"][names[-1]] = False
    # A child may edit the file its parent's top commit adds (unless that is
    # the parent's conflict file), so dropping that commit makes it conflict.
    plan["edits_parent"] = {
        n for n in names[1:]
        if parents[n] != "main" and more.random() < 0.5
        and not (plan["commits"][parents[n]] == 1 and parents[n] in plan["conflicts"])
    }
    # A child whose parent_head in stack.json is the parent's commit before
    # its top one, as if the parent got that commit after the child was
    # stacked and the child was rebased onto it by hand.
    plan["stale"] = {
        n for n in names[1:]
        if parents[n] != "main" and n != plan["late"] and plan["commits"][parents[n]] == 2 and more.random() < 0.5
    }
    return plan


def commit_file(name: str, j: int, plan: dict) -> str:
    return f"cf_{name}.txt" if j == 0 and name in plan["conflicts"] else f"{name}_{j}.txt"


def build_branch(r: Repo, name: str, plan: dict) -> None:
    parent = plan["parents"][name]
    r.branch(name, parent)
    if plan["upstream"][name]:
        r.commit(f"{name} up", f"up_{name}.txt", "same\n")
    for j in range(plan["commits"][name]):
        if j == plan["commits"][name] - 1 and name in plan["edits_parent"]:
            # Edit the file the parent's top commit adds: should the user drop
            # that commit, a rebase of this one conflicts, and a sync that
            # brought it back would show it.
            top = commit_file(parent, plan["commits"][parent] - 1, plan)
            r.write(top, f"{r.git('show', f'HEAD:{top}')}\nedited by {name}\n")
            r.git("add", "--", top)
        r.commit(f"{name}{j}", commit_file(name, j, plan), f"{name} {j}\n")


def build(r: Repo, plan: dict) -> None:
    for name in plan["names"]:
        if name != plan["late"]:
            build_branch(r, name, plan)
    r.stack(plan["parents"])
    if plan["stale"]:
        path = r.work / ".git" / "gx" / "stack.json"
        data = json.loads(path.read_text())
        for name in plan["stale"]:
            data["branches"][name]["parent_head"] = r.git("rev-parse", f"refs/heads/{plan['parents'][name]}~1")
        path.write_text(json.dumps(data))
    pushed = [n for n in plan["names"] if plan["pushed"][n] and n != plan["late"]]
    if pushed:
        r.push(*pushed)
    r.git("checkout", "-q", "main")
    for name in plan["names"]:
        if plan["upstream"][name]:
            r.commit(f"main up {name}", f"up_{name}.txt", "same\n")
        if name in plan["conflicts"]:
            r.commit(f"main cf {name}", f"cf_{name}.txt", "from main\n")
    r.commit("main moved", "main_moved.txt", "moved\n")
    r.push("main")
    if plan["late"]:
        # Branched off its parent after main moved: until the parent is
        # rebased, it already sits on it.
        build_branch(r, plan["late"], plan)
        if plan["pushed"][plan["late"]]:
            r.push(plan["late"])
    r.git("checkout", "-q", plan["start"])


# ---------------------------------------------------------------------------
# What the user does between stops
# ---------------------------------------------------------------------------

def resolve(r: Repo, tag: str) -> None:
    """Resolve every conflict of the rebase in progress until it finishes."""
    for _ in range(20):
        if not rebasing(r):
            return
        files = r.git("diff", "--name-only", "--diff-filter=U").splitlines()
        for f in files:
            r.write(f, f"resolved {tag} {f}\n")
            r.git("add", "--", f)
        if not git_ok(r, "-c", "core.editor=true", "rebase", "--continue"):
            if not r.git("diff", "--name-only", "--diff-filter=U"):
                raise AssertionError("rebase --continue failed without conflicts")
    raise AssertionError("rebase never finished")


def own_top(r: Repo, branch: str, model: Model) -> str | None:
    """The subject of branch's top commit if it is the branch's own (not its parent's), else None."""
    parent = model.parents[branch]
    if not git_ok(r, "rev-parse", "--verify", "-q", f"refs/heads/{parent}"):
        return None
    if r.git("rev-list", "--count", f"refs/heads/{parent}..refs/heads/{branch}") == "0":
        return None
    return r.git("log", "-1", "--format=%s", f"refs/heads/{branch}")


def existing(r: Repo, names: list[str]) -> list[str]:
    return [b for b in names if git_ok(r, "rev-parse", "--verify", "-q", f"refs/heads/{b}")]


def act(pair: Pair, model: Model, rng: random.Random) -> str:
    """Pick one user action, apply it to both repos, update the model; returns a description."""
    go = pair.go
    action = rng.choice(ACTIONS)
    branches = existing(go, model.chain[1:])
    stopped_branch = model.stopped
    desc = action

    if action.startswith("resolve"):
        tag = model.next("r")
        pair.each(lambda r: resolve(r, tag))
    elif action.startswith("abort"):
        pair.each(lambda r: git_ok(r, "rebase", "--abort") if rebasing(r) else None)

    if action in ("resolve-commit", "resolve-commit-other") and not rebasing(go):
        if action == "resolve-commit" and stopped_branch in branches:
            target = stopped_branch
        else:
            target = rng.choice(model.chain)
        subject = model.next("follow")
        # Sometimes touch a file another branch adds, so a later rebase conflicts.
        others = [b for b in model.chain[1:] if b != target]
        path = f"{rng.choice(others)}_0.txt" if others and rng.random() < 0.3 else f"{subject}.txt"
        if git_ok(go, "rev-parse", "--verify", "-q", f"refs/heads/{target}"):
            def commit(r: Repo) -> None:
                r.git("checkout", "-q", target)
                r.commit(subject, path, f"{subject}\n")
            pair.each(commit)
            model.alive.add(subject)
            desc += f" {target} ({path})"
    elif action in ("resolve-amend", "resolve-reset") and not rebasing(go) and branches:
        target = stopped_branch if stopped_branch in branches and rng.random() < 0.5 else rng.choice(branches)
        top = own_top(go, target, model)
        if top is not None:
            if action == "resolve-amend":
                subject = model.next("amended")

                def amend(r: Repo) -> None:
                    r.git("checkout", "-q", target)
                    r.write(f"{subject}.txt", f"{subject}\n")
                    r.git("add", f"{subject}.txt")
                    r.git("commit", "-q", "--amend", "-m", subject)
                pair.each(amend)
                model.alive.add(subject)
            else:
                def reset(r: Repo) -> None:
                    r.git("checkout", "-q", target)
                    r.git("reset", "-q", "--hard", "HEAD~1")
                pair.each(reset)
            # A second copy of a commit its parent still has isn't gone.
            if top not in branch_subjects(go, target) | branch_subjects(go, model.parents[target]):
                model.dropped.add(top)
                model.alive.discard(top)
            desc += f" {target} (drops {top})"
    elif action.endswith("switch") and not rebasing(go):
        target = rng.choice(existing(go, model.chain))
        pair.each(lambda r: r.git("checkout", "-q", target))
        desc += f" {target}"
    elif action.endswith("delete") and not rebasing(go) and branches:
        target = rng.choice(branches)
        others = [f"refs/heads/{b}" for b in existing(go, model.chain) if b != target]
        only_there = set(go.git("log", "--format=%s", f"refs/heads/{target}", "--not", *others).splitlines())
        model.alive -= only_there

        def delete(r: Repo) -> None:
            r.git("checkout", "-q", "--detach")
            r.git("branch", "-q", "-D", target)
        pair.each(delete)
        desc += f" {target}"
    pair.log.append(f"user: {desc}")
    return action


# ---------------------------------------------------------------------------
# Invariants
# ---------------------------------------------------------------------------

def above_parent(r: Repo, parents: dict[str, str]) -> dict[str, list[tuple[str, str]]]:
    """Per branch, the commits above its parent's tip, as (SHA, subject): what a plain gx sync must keep."""
    out = {}
    for branch, parent in parents.items():
        log = r.git("log", "--no-merges", "--format=%H %s", f"refs/heads/{branch}", "--not", f"refs/heads/{parent}",
                    "refs/heads/main", check=False)
        out[branch] = [(ln.split(" ", 1)[0], ln.split(" ", 1)[1]) for ln in log.splitlines()]
    return out


def check_kept(r: Repo, above: dict[str, list[tuple[str, str]]], parents: dict[str, str], ctx: str) -> None:
    """Check that every branch, local and on the remote, has the commits of above, or its parent their content."""
    for branch, commits in above.items():
        for where, cwd in (("", r.work), ("origin ", r.origin)):
            tip = r.git("rev-parse", "--verify", "-q", f"refs/heads/{branch}", cwd=cwd, check=False)
            if not tip or (cwd == r.origin and tip != r.git("rev-parse", f"refs/heads/{branch}")):
                continue  # not pushed
            have = set(r.git("log", "--format=%s", tip).splitlines())
            for sha, subject in commits:
                if subject in have:
                    continue
                # git drops a commit that changes nothing on top of the parent.
                assert same_files(r, sha, parents[branch]), (
                    f"{where}{branch} lost {subject}, which was above its parent\n{ctx}")


def check(pair: Pair, model: Model, out: dict, refused_ok: bool, resumed: bool = False) -> str:
    """Check every invariant after one gx run; returns "done", "stopped" or "refused"."""
    code, text, before, after = out["go"]
    ctx = pair.context(text)
    r = pair.go
    assert "Traceback" not in out["py"][1], pair.context(out["py"][1])
    assert "did not end up where expected" not in text and "Nothing more was pushed" not in text, ctx

    # A refusal changes nothing; every stop leaves a rebase or a saved state.
    acted = "Rebasing stack" in text or "Pushing" in text
    if code != 0 and (after == before or not acted):
        assert refused_ok, f"gx sync refused to start\n{ctx}"
        assert after == before, f"a refusal changed something\n{ctx}"
        outcome = "refused"
    elif code == 0:
        outcome = "done"
    else:
        outcome = "stopped"

    # No commit the user made is lost from the local branches.
    have = local_subjects(r)
    lost = model.alive - model.may_vanish - have
    assert not lost, f"lost {sorted(lost)}\n{ctx}"

    # A plain sync plans every branch afresh: what it finds above the parent is the branch's own.
    if not resumed and outcome != "refused":
        model.dropped.clear()

    # No dropped commit comes back on a branch gx changed, locally or remotely.
    local_before, local_after = refs(before, "refs"), refs(after, "refs")
    remote_before, remote_after = refs(before, "origin_refs"), refs(after, "origin_refs")
    changed_local = [ref for ref, sha in local_after.items()
                     if ref.startswith("refs/heads/") and local_before.get(ref) != sha]
    changed_remote = [ref for ref, sha in remote_after.items() if remote_before.get(ref) != sha]
    for ref in changed_local:
        subjects = set(r.git("log", "--format=%s", ref).splitlines())
        assert not subjects & model.dropped, f"{ref} has dropped {sorted(subjects & model.dropped)}\n{ctx}"
    for ref in changed_remote:
        subjects = set(r.git("log", "--format=%s", ref, cwd=r.origin).splitlines())
        assert not subjects & model.dropped, f"origin {ref} has dropped {sorted(subjects & model.dropped)}\n{ctx}"

    # Every branch pushed now equals the local branch and contains its parent as pushed.
    for ref in changed_remote:
        branch = ref.removeprefix("refs/heads/")
        assert branch in model.chain[1:], f"pushed {ref}, not part of the sync\n{ctx}"
        assert remote_after[ref] == local_after.get(ref), f"origin {branch} != local {branch}\n{ctx}"
        parent_ref = f"refs/heads/{model.parents[branch]}"
        parent_tip = remote_after.get(parent_ref)
        assert parent_tip, f"pushed {branch} but its parent isn't on the remote\n{ctx}"
        assert git_ok(r, "merge-base", "--is-ancestor", parent_tip, local_after[ref]), (
            f"pushed {branch} doesn't contain the pushed {model.parents[branch]}\n{ctx}")

    if outcome == "stopped":
        state = after["sync_state"]
        assert state and state.get("stopped_at"), f"stopped without a saved state\n{ctx}"
        chain = state["chain"]
        stop = chain.index(state["stopped_at"])
        model.stopped = state["stopped_at"]
        for branch in chain[stop:]:
            ref = f"refs/heads/{branch}"
            assert remote_after.get(ref) == remote_before.get(ref), f"pushed {branch}, at or after the stop\n{ctx}"
    elif outcome == "done":
        assert after["sync_state"] is None, ctx
        assert not after["in_progress"], ctx
        for branch in model.chain[1:]:
            ref = f"refs/heads/{branch}"
            for where in (r.work, r.origin):
                subjects = set(r.git("log", "--format=%s", ref, cwd=where).splitlines())
                assert not subjects & model.dropped, (
                    f"{'origin ' if where == r.origin else ''}{branch} has dropped "
                    f"{sorted(subjects & model.dropped)}\n{ctx}")
            assert remote_after.get(ref) == local_after.get(ref), f"{branch} not pushed after a sync\n{ctx}"
            parent = f"refs/heads/{model.parents[branch]}"
            assert git_ok(r, "merge-base", "--is-ancestor", local_after[parent], local_after[ref]), (
                f"{branch} doesn't contain {model.parents[branch]}\n{ctx}")
    return outcome


def set_hook(r: Repo, on: bool) -> None:
    hook = r.work / ".git" / "hooks" / "pre-rebase"
    if on:
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
    else:
        hook.unlink()


def plain_sync(pair: Pair, model: Model, args: list[str], refused_ok: bool) -> str:
    parents = {b: model.parents[b] for b in existing(pair.go, model.chain[1:])
               if git_ok(pair.go, "rev-parse", "--verify", "-q", f"refs/heads/{model.parents[b]}")}
    above = above_parent(pair.go, parents)
    out = pair.gx(args)
    check_kept(pair.go, above, parents, pair.context(out["go"][1]))
    return check(pair, model, out, refused_ok)


def sync_again(pair: Pair, model: Model, more: random.Random | None, sync: list[str]) -> str:
    """Run gx sync after a stop; sometimes git first refuses every rebase, which must change nothing."""
    if more is not None and more.random() < 0.3:
        pair.each(lambda r: set_hook(r, True))
        pair.log.append("user: runs gx sync, git refuses to rebase")
        outcome = plain_sync(pair, model, sync, refused_ok=True)
        pair.each(lambda r: set_hook(r, False))
        assert outcome in ("refused", "done"), pair.context()
        if outcome == "done":
            return outcome
        pair.log.append("user: runs gx sync again")
    return plain_sync(pair, model, sync, refused_ok=True)


def run_episode(tmp_path, seed: int) -> list[str]:
    rng = random.Random(seed)
    # The regression seeds replay exactly what found their bug.
    more = None if seed in REGRESSION_SEEDS else random.Random(f"more {seed}")
    plan = plan_stack(rng, more)
    pair = Pair(tmp_path, seed)
    pair.each(lambda r: build(r, plan))
    pair.log.append(f"plan: {plan}")
    model = Model(chain=["main"] + plan["names"], parents=dict(plan["parents"]))
    model.alive = local_subjects(pair.go)
    model.may_vanish = {f"{n} up" for n in plan["names"] if plan["upstream"][n]}

    sync = ["sync", "--no-fetch", *model.chain]
    outcomes = [plain_sync(pair, model, sync, refused_ok=False)]
    for _ in range(MAX_CONTINUES):
        if outcomes[-1] == "done":
            break
        if outcomes[-1] == "refused":
            # The user may give up on --continue and plan the sync afresh.
            if rng.random() < 0.5:
                break
            if rng.random() < 0.7:
                pair.each(lambda r: git_ok(r, "rebase", "--abort") if rebasing(r) else None)
            pair.log.append("user: runs gx sync again")
            outcomes.append(plain_sync(pair, model, sync, refused_ok=True))
            continue
        roll = more.random() if more is not None else 1.0
        if roll < 0.25:
            # Give up on the stopped branch and plan the sync afresh.
            pair.each(lambda r: git_ok(r, "rebase", "--abort") if rebasing(r) else None)
            pair.log.append("user: aborts, runs gx sync again")
            outcomes.append(sync_again(pair, model, more, sync))
            continue
        act(pair, model, rng)
        if roll < 0.55:
            pair.log.append("user: runs gx sync again")
            outcomes.append(sync_again(pair, model, more, sync))
        else:
            out = pair.gx(["sync", "--continue", "--no-fetch"])
            outcomes.append(check(pair, model, out, refused_ok=True, resumed=True))
    return outcomes


# ---------------------------------------------------------------------------
# Plain gx sync long after a stop, with the branches reworked since
# ---------------------------------------------------------------------------

class Reworked:
    """The stack after the user's rework: each branch's parent, and the commits it must keep."""

    def __init__(self, pair: Pair, plan: dict, rng: random.Random) -> None:
        self.pair = pair
        self.rng = rng
        self.parents: dict[str, str] = dict(plan["parents"])
        self.wants = {n: {f"{n}{j}" for j in range(plan["commits"][n])} for n in plan["names"]}
        self.gone: list[str] = []  # names of deleted branches
        self.counter = 0

    def next(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}{self.counter}"

    def note(self, text: str) -> None:
        self.pair.log.append(f"user: {text}")

    def children(self, branch: str) -> list[str]:
        return [b for b, p in self.parents.items() if p == branch]

    def ordered(self) -> list[str]:
        """Every branch, parents first."""
        out = ["main"]
        while len(out) <= len(self.parents):
            out += [b for b, p in self.parents.items() if p in out and b not in out]
        return out

    def top(self, branch: str) -> str | None:
        """branch's top commit, when it is one of its own."""
        subject = self.pair.go.git("log", "-1", "--format=%s", f"refs/heads/{branch}")
        return subject if subject in self.wants[branch] else None

    def commit(self, branch: str) -> None:
        subject = self.next("more")

        def do(r: Repo) -> None:
            r.git("checkout", "-q", branch)
            r.commit(subject)
        self.pair.each(do)
        self.wants[branch].add(subject)
        self.note(f"commits {subject} on {branch}")

    def shorten(self, branch: str) -> None:
        """Take the top commit off branch and maybe push that."""
        push = self.rng.random() < 0.6

        def do(r: Repo) -> None:
            r.git("checkout", "-q", branch)
            r.git("reset", "-q", "--hard", "HEAD~1")
            if push:
                r.git("push", "-q", "--force", "origin", branch)
        self.pair.each(do)
        self.note(f"takes the top commit off {branch}{' and pushes it' if push else ''}")

    def gx(self, *args: str) -> bool:
        """Run a gx command other than sync; a rebase it stops in is aborted. Returns whether it worked.

        A retarget whose push was rejected did: the branch is rebased and stacked.
        """
        code, text, _, _ = self.pair.gx(list(args), "y\n")["go"]
        if rebasing(self.pair.go):
            self.pair.each(lambda r: r.git("rebase", "--abort"))
            return False
        return code == 0 or "Rebased but failed to push" in text

    def check_wants(self, branch: str, may_go: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        have = set(self.pair.go.git("log", "--format=%s", f"refs/heads/{branch}").splitlines())
        lost = self.wants[branch] - have
        assert lost <= may_go, self.pair.context(f"{branch} lost {sorted(lost - may_go)}")
        self.wants[branch] -= lost

    # Each step returns False when it can't be done in this stack.

    def split(self) -> bool:
        """Move the top commit of a branch into another one on top of it."""
        sources = [b for b in self.parents if self.top(b)]
        if not sources:
            return False
        source = self.rng.choice(sources)
        top = self.top(source)
        assert top
        leaves = [b for b in self.children(source) if not self.children(b)]
        how = self.rng.choice(["retarget", "retarget", "stack", "rename", "recreate", "rebuild"])
        if how in ("recreate", "rebuild"):
            # The new branch takes the name of one that was stacked there.
            if not leaves:
                return False
            new = self.rng.choice(leaves)
        elif self.gone and self.rng.random() < 0.6:
            new = self.gone.pop()
        else:
            new = self.next(f"{source}x")
        self.note(f"splits {top} off {source} into {new} ({how})")
        olds = {r.work: r.git("rev-parse", f"refs/heads/{source}") for r in self.pair.repos.values()}
        attach = True
        if how == "rename":
            push = self.rng.random() < 0.6

            def rename(r: Repo) -> None:
                r.git("checkout", "-q", "--detach")
                r.git("branch", "-m", source, new)
                r.git("branch", source, f"{new}~1")
                if push:
                    r.git("push", "-q", "--force", "origin", source)
            self.pair.each(rename)
        elif how == "stack":
            self.shorten(source)
            if not self.gx("stack", new, source):
                raise AssertionError(self.pair.context(f"gx stack {new} {source} failed"))
            self.pair.each(lambda r: r.git("merge", "-q", "--ff-only", olds[r.work]))
            attach = False
        else:
            def create(r: Repo) -> None:
                r.git("checkout", "-q", source)
                if how == "recreate":
                    r.git("branch", "-q", "-D", new)
                r.git("checkout", "-q", "-B", new, source)
            self.pair.each(create)
            # Plain git leaves stack.json as it was: it has new on source already.
            attach = how == "retarget" or self.rng.random() < 0.5
        self.parents[new] = source
        self.wants[new] = {top}
        self.wants[source].discard(top)
        if self.rng.random() < 0.6 or how in ("recreate", "rebuild"):
            self.commit(new)
        if how not in ("rename", "stack"):
            self.shorten(source)
        if attach and not self.gx("retarget", new, source):
            # Not stacked then: leave it out of what is synced.
            del self.parents[new], self.wants[new]
            for b in self.children(new):
                self.parents[b] = source
            return True
        if how not in ("recreate", "rebuild"):
            # Nothing in stack.json can say the commit is still the source's.
            assert top not in self.parents_commits().get(new, set()), self.pair.context(f"{top} counts as {source}'s")
        self.check_wants(new)
        return True

    def move(self) -> bool:
        """Move the top commit of a branch to a child that has it already."""
        moves = [(b, c) for b in self.parents if self.top(b) for c in self.children(b)
                 if git_ok(self.pair.go, "merge-base", "--is-ancestor", f"refs/heads/{b}", f"refs/heads/{c}")]
        if not moves:
            return False
        source, child = self.rng.choice(moves)
        top = self.top(source)
        assert top
        self.note(f"moves {top} from {source} to {child}")
        self.wants[child].add(top)
        self.wants[source].discard(top)
        self.shorten(source)
        if self.rng.random() < 0.3:
            self.gx("retarget", child, source)
            self.check_wants(child)
        return True

    def nuke(self, branch: str = "") -> bool:
        names = list(self.parents)
        if len(names) < 2:
            return False
        branch = branch or self.rng.choice(names)
        self.note(f"nukes {branch}")
        self.pair.each(lambda r: r.git("checkout", "-q", "main"))
        if not self.gx("nuke", branch, "-y"):
            raise AssertionError(self.pair.context(f"gx nuke {branch} failed"))
        for child in self.children(branch):
            self.parents[child] = self.parents[branch]
        del self.parents[branch], self.wants[branch]
        self.gone.append(branch)
        return True

    def retarget(self) -> bool:
        branch = self.rng.choice(list(self.parents))
        below = {branch}
        while True:
            more = {b for b, p in self.parents.items() if p in below} - below
            if not more:
                break
            below |= more
        target = self.rng.choice([b for b in self.ordered() if b not in below])
        self.note(f"retargets {branch} onto {target}")
        # Nuke moves a child onto target itself once its old parent landed there.
        landed = self.pair.go.snapshot()["stack"].get(branch, {}).get("landed_parent")
        may_go = self.parents_commits().get(branch, set()) if target != self.parents[branch] or landed else set()
        before = self.pair.go.git("rev-parse", f"refs/heads/{branch}")
        args = ["retarget", branch, target]
        code, text, _, _ = self.pair.gx(args, "y\n")["go"]
        ctx = self.pair.context(text)
        if target == self.parents[branch] and not landed:
            assert "Nothing to do" in text, ctx
            assert self.pair.go.git("rev-parse", f"refs/heads/{branch}") == before, ctx
            return True
        if rebasing(self.pair.go):
            if self.rng.random() < 0.3:
                self.pair.each(lambda r: r.git("rebase", "--abort"))
                return True
            tag = self.next("r")
            self.pair.each(lambda r: resolve(r, tag))
            self.note(f"resolves {branch} and runs gx retarget again")
            code, text, _, after = self.pair.gx(args, "y\n")["go"]
            ctx = self.pair.context(text)
            assert code == 0 and not rebasing(self.pair.go) and "Nothing to do" not in text, ctx
            assert after["stack"][branch]["parent"] == target and "landed_parent" not in after["stack"][branch], ctx
            tips = [self.pair.go.git("rev-parse", f"refs/heads/{branch}", cwd=d)
                    for d in (self.pair.go.work, self.pair.go.origin)]
            assert tips[0] == tips[1], f"{branch} isn't pushed\n{ctx}"
        if code == 0 or "Rebased but failed to push" in text:
            self.parents[branch] = target
            self.check_wants(branch, may_go)
        return True

    def land(self) -> bool:
        """Merge or squash the lowest branch of the stack into main, then nuke it."""
        branches = [b for b, p in self.parents.items() if p == "main"]
        if len(self.parents) < 2 or not branches:
            return False
        branch = self.rng.choice(branches)
        squash = self.rng.random() < 0.6
        subject = self.next("landed")

        def merge(r: Repo) -> bool:
            r.git("checkout", "-q", "main")
            how = ["--squash"] if squash else ["--no-ff", "-m", subject]
            if not git_ok(r, "merge", "-q", *how, f"refs/heads/{branch}"):
                r.git("reset", "-q", "--merge")
                return False
            if squash and not git_ok(r, "diff", "--cached", "--quiet"):
                r.git("commit", "-q", "-m", subject)
            r.push("main")
            return True
        if not all([merge(r) for r in self.pair.repos.values()]):
            return False
        self.note(f"{'squash-' if squash else ''}merges {branch} into main")
        self.nuke(branch)
        return True

    def merge_main(self) -> bool:
        """Merge main into a branch, as GitHub's "Update branch" does."""
        branch = self.rng.choice(list(self.parents))
        subject = self.next("merge")

        def merge(r: Repo) -> bool:
            r.git("checkout", "-q", branch)
            if git_ok(r, "merge", "-q", "--no-ff", "-m", subject, "refs/heads/main"):
                return True
            r.git("merge", "--abort")
            return False
        if not all([merge(r) for r in self.pair.repos.values()]):
            return False
        self.note(f"merges main into {branch}")
        return True

    def stack(self) -> bool:
        parent = self.rng.choice(self.ordered())
        new = self.gone.pop() if self.gone and self.rng.random() < 0.6 else self.next("S")
        self.note(f"stacks {new} on {parent}")
        if not self.gx("stack", new, parent):
            raise AssertionError(self.pair.context(f"gx stack {new} {parent} failed"))
        self.parents[new] = parent
        self.wants[new] = set()
        self.commit(new)
        return True

    def drop(self) -> bool:
        branches = [b for b in self.parents if self.top(b)]
        if not branches:
            return False
        branch = self.rng.choice(branches)
        self.wants[branch].discard(self.top(branch) or "")
        self.shorten(branch)
        return True

    def step(self) -> None:
        steps = [self.split, self.split, self.split, self.move, self.move, self.nuke, self.retarget,
                 self.retarget, self.stack, self.drop, self.land, self.merge_main]
        while not self.rng.choice(steps)():
            pass

    def end_stopped_sync(self) -> None:
        """Finish the stopped rebase by hand or give up on it."""
        if self.rng.random() < 0.5:
            tag = self.next("r")
            push = self.rng.random() < 0.5
            branch = self.pair.go.snapshot()["sync_state"]["stopped_at"]

            def finish(r: Repo) -> None:
                resolve(r, tag)
                if push:
                    r.git("push", "-q", "--force", "origin", branch)
            self.pair.each(finish)
            self.note(f"finishes {branch} by hand{' and pushes it' if push else ''}")
        else:
            self.pair.each(lambda r: r.git("rebase", "--abort"))
            self.note("aborts the rebase")

    def parents_commits(self) -> dict[str, set[str]]:
        """Per branch, what is at or below the parent_head recorded for it, if it still contains that."""
        r = self.pair.go
        out = {}
        for branch, meta in r.snapshot().get("stack", {}).items():
            head = meta["parent_head"]
            if branch in self.parents and head and git_ok(
                    r, "merge-base", "--is-ancestor", head, f"refs/heads/{branch}"):
                out[branch] = set(r.git("log", "--format=%s", head).splitlines())
        return out

    def sync(self) -> None:
        if self.rng.random() < 0.5:
            args = ["sync", "--no-fetch", *self.ordered()]
        else:
            start = self.rng.choice(list(self.parents))
            self.pair.each(lambda r: r.git("checkout", "-q", start))
            self.note(f"switches to {start}")
            args = ["sync", "--no-fetch"]
        r = self.pair.go
        above = above_parent(r, self.parents)
        shas = {b: {subject: sha for sha, subject in commits} for b, commits in above.items()}
        _, text, before, after = self.pair.gx(args, "y\n")["go"]
        ctx = self.pair.context(text)
        assert "did not end up where expected" not in text, ctx
        check_kept(r, above, self.parents, ctx)
        remote_before, remote_after = refs(before, "origin_refs"), refs(after, "origin_refs")
        for branch, wants in self.wants.items():
            ref = f"refs/heads/{branch}"
            places = [("", r.work)]
            if remote_after.get(ref) != remote_before.get(ref):
                places.append(("origin ", r.origin))
            for where, cwd in places:
                have = set(r.git("log", "--format=%s", ref, cwd=cwd).splitlines())
                # git drops a commit whose change its parent has, when B was squash-merged with it in, say.
                lost = [s for s in wants - have
                        if s not in shas[branch] or not same_files(r, shas[branch][s], self.parents[branch])]
                assert not lost, f"{where}{branch} lost {sorted(lost)}\n{ctx}"
            # Those are the parent's from now on.
            wants &= branch_subjects(r, branch)


def run_rework_episode(tmp_path, seed: int) -> None:
    rng = random.Random(f"rework {seed}")
    plan = plan_stack(rng, rng)
    # A split takes two commits, and the sync must stop somewhere.
    plan["commits"] = {n: rng.choice([1, 2, 2, 3]) for n in plan["names"]}
    plan["stale"] = {n for n in plan["stale"] if plan["commits"][plan["parents"][n]] > 1}
    plan["edits_parent"] = set()
    if not plan["conflicts"]:
        plan["conflicts"] = {rng.choice(plan["names"])}
    pair = Pair(tmp_path, seed)
    pair.each(lambda r: build(r, plan))
    pair.log.append(f"plan: {plan}")
    work = Reworked(pair, plan, rng)
    work.sync()
    for _ in range(3):
        if rebasing(pair.go):
            work.end_stopped_sync()
        for _ in range(rng.choice([1, 1, 2])):
            work.step()
        if not work.parents:
            return
        if rng.random() < 0.4:
            subject = work.next("upstream")

            def upstream(r: Repo) -> None:
                r.git("checkout", "-q", "main")
                r.commit(subject)
                r.push("main")
            pair.each(upstream)
            work.note("main moves")
        work.sync()


SEEDS = sorted(set(range(SEED_START, SEED_START + SEED_COUNT)) | set(REGRESSION_SEEDS))


@pytest.mark.parametrize("seed", SEEDS)
def test_sync_invariants(tmp_path, seed):
    run_episode(tmp_path, seed)


@pytest.mark.parametrize("seed", range(SEED_START, SEED_START + SEED_COUNT))
def test_sync_after_rework(tmp_path, seed):
    run_rework_episode(tmp_path, seed)
