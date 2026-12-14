"""Randomized tests of gx sync and gx sync --continue.

Each seed builds a small stack (2-4 branches, linear or with siblings, some
pushed, some with a commit already on main), moves main so that up to two
branches conflict, runs gx sync, and then plays a user between the stops:
resolving the conflict, committing more on the stopped branch or another one,
amending or resetting a branch, aborting the rebase, switching or deleting a
branch, then running gx sync --continue until the sync is done or refused.

After every step it checks that

- no commit the user made is lost from the local branches;
- no commit the user amended or dropped comes back on a branch gx changed;
- nothing at or after the branch the sync stopped in is pushed;
- every remote branch gx pushed equals the local branch and contains its
  parent as pushed;
- a refusal changes nothing (refs, remote refs, HEAD, the saved state);
- the Go and Python CLIs end in the same state with the same exit status.

Like the parity tests it needs GX_GO_BIN. GX_SYNC_SEEDS sets how many seeds run
(default 25) and GX_SYNC_SEED_START the first one:

    GX_GO_BIN=/tmp/gx-go GX_SYNC_SEEDS=500 python -m pytest tests/test_sync_invariants.py -n 8

A seed that ever fails goes into REGRESSION_SEEDS, so it keeps running.
"""

from __future__ import annotations

import os
import random
import subprocess
from dataclasses import dataclass, field

import pytest

from tests.test_parity import GO_BIN, Repo, run_gx

pytestmark = pytest.mark.skipif(not GO_BIN, reason="GX_GO_BIN not set (path to a built Go gx binary)")

SEED_START = int(os.environ.get("GX_SYNC_SEED_START", "0"))
SEED_COUNT = int(os.environ.get("GX_SYNC_SEEDS", "25"))
# Seeds that found a bug, kept whatever the range above. 33, 47 and 73 reset
# the stopped branch's parent after an --update-refs stop, and its dropped
# commit was force-pushed again. In 36, 114 and 155 the user resolved the
# stopped branch, reset its pushed parent and ran gx sync again, which took the
# parent's dropped commit for one of the branch's own.
REGRESSION_SEEDS: list[int] = [33, 36, 47, 73, 114, 155]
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
    dropped: set[str] = field(default_factory=set)  # amended or reset away by the user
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

    @property
    def go(self) -> Repo:
        return self.repos["go"]

    def each(self, fn) -> None:
        for r in self.repos.values():
            fn(r)

    def gx(self, args: list[str]) -> dict[str, tuple[int, str, dict]]:
        out = {}
        for impl, r in self.repos.items():
            before = r.snapshot()
            res = run_gx(impl, r, args)
            out[impl] = (res.code, res.out, before, res.snap)
        (gc, gout, _, gsnap), (pc, pout, _, psnap) = out["go"], out["py"]
        self.log.append(f"gx {' '.join(args)} -> go {gc}, py {pc}")
        ctx = self.context(f"--- go ---\n{gout}\n--- py ---\n{pout}")
        assert gc == pc, f"exit status differs: go={gc} py={pc}\n{ctx}"
        for key in sorted(set(gsnap) | set(psnap)):
            assert gsnap.get(key) == psnap.get(key), f"{key} differs\ngo: {gsnap.get(key)}\npy: {psnap.get(key)}\n{ctx}"
        return out

    def context(self, extra: str = "") -> str:
        return f"seed {self.seed}\n" + "\n".join(self.log) + ("\n" + extra if extra else "")


def git_ok(r: Repo, *args: str) -> bool:
    return subprocess.run(["git", *args], cwd=r.work, env=r.env, capture_output=True).returncode == 0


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

def plan_stack(rng: random.Random) -> dict:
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
    return {
        "names": names,
        "parents": parents,
        "commits": {n: rng.randint(1, 2) for n in names},
        "upstream": {n: rng.random() < 0.25 for n in names},
        "conflicts": set(rng.sample(names, min(n_conflicts, len(names)))),
        "pushed": {n: rng.random() < 0.7 for n in names},
        "start": rng.choice(names + ["main"]),
    }


def build(r: Repo, plan: dict) -> None:
    for name in plan["names"]:
        r.branch(name, plan["parents"][name])
        if plan["upstream"][name]:
            r.commit(f"{name} up", f"up_{name}.txt", "same\n")
        for j in range(plan["commits"][name]):
            if j == 0 and name in plan["conflicts"]:
                r.commit(f"{name}{j}", f"cf_{name}.txt", f"from {name}\n")
            else:
                r.commit(f"{name}{j}", f"{name}_{j}.txt", f"{name} {j}\n")
    r.stack(plan["parents"])
    pushed = [n for n in plan["names"] if plan["pushed"][n]]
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

def check(pair: Pair, model: Model, out: dict, refused_ok: bool) -> str:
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
            assert remote_after.get(ref) == local_after.get(ref), f"{branch} not pushed after a sync\n{ctx}"
            parent = f"refs/heads/{model.parents[branch]}"
            assert git_ok(r, "merge-base", "--is-ancestor", local_after[parent], local_after[ref]), (
                f"{branch} doesn't contain {model.parents[branch]}\n{ctx}")
    return outcome


def run_episode(tmp_path, seed: int) -> list[str]:
    rng = random.Random(seed)
    plan = plan_stack(rng)
    pair = Pair(tmp_path, seed)
    pair.each(lambda r: build(r, plan))
    pair.log.append(f"plan: {plan}")
    model = Model(chain=["main"] + plan["names"], parents=dict(plan["parents"]))
    model.alive = local_subjects(pair.go)
    model.may_vanish = {f"{n} up" for n in plan["names"] if plan["upstream"][n]}

    sync = ["sync", "--no-fetch", *model.chain]
    outcomes = [check(pair, model, pair.gx(sync), refused_ok=False)]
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
            outcomes.append(check(pair, model, pair.gx(sync), refused_ok=True))
            continue
        act(pair, model, rng)
        outcomes.append(check(pair, model, pair.gx(["sync", "--continue", "--no-fetch"]), refused_ok=True))
    return outcomes


SEEDS = sorted(set(range(SEED_START, SEED_START + SEED_COUNT)) | set(REGRESSION_SEEDS))


@pytest.mark.parametrize("seed", SEEDS)
def test_sync_invariants(tmp_path, seed):
    run_episode(tmp_path, seed)
