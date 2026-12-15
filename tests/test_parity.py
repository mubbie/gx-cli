"""Differential tests: run the Go and Python CLIs on identical repos.

Each scenario builds the same repository twice (commit dates are pinned, so
both copies have identical SHAs), runs one gx command with each
implementation, and compares the resulting state: exit status, every ref in
the work repo and in its origin, HEAD, the stack config, the worktree status
and any rebase/merge left in progress. Some scenarios also assert the correct
end state, so a bug shared by both implementations still fails.

The Go binary is taken from GX_GO_BIN; without it the module is skipped:

    go build -o /tmp/gx-go . && GX_GO_BIN=/tmp/gx-go python -m pytest tests/test_parity.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import pytest

GO_BIN = os.environ.get("GX_GO_BIN", "")
SRC_DIR = Path(__file__).resolve().parent.parent / "src"

pytestmark = pytest.mark.skipif(not GO_BIN, reason="GX_GO_BIN not set (path to a built Go gx binary)")

DATE = "2026-01-01T00:00:00+0000"


def _env(home: Path) -> dict[str, str]:
    # Prompt and editor variables are dropped on purpose: gx itself must keep
    # git from waiting for input (see test_password_prompt_fails_fast).
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("GIT_") and k not in ("SSH_ASKPASS", "EDITOR", "VISUAL")
    }
    gitconfig = home / ".gitconfig"
    if not gitconfig.exists():
        home.mkdir(parents=True, exist_ok=True)
        gitconfig.write_text("[user]\n\tname = Parity\n\temail = parity@example.com\n[init]\n\tdefaultBranch = main\n")
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "GIT_CONFIG_GLOBAL": str(gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_DATE": DATE,
        "GIT_COMMITTER_DATE": DATE,
        "NO_COLOR": "1",
        "TERM": "dumb",
        "PYTHONPATH": str(SRC_DIR),
        "PYTHONIOENCODING": "utf-8",
    })
    return env


class Repo:
    """A scratch work repo with a bare origin, built identically for both CLIs."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.origin = base / "origin.git"
        self.work = base / "work"
        self.env = _env(base / "home")

    def git(self, *args: str, cwd: Path | None = None, check: bool = True, strip: bool = True) -> str:
        r = subprocess.run(
            ["git", *args], cwd=cwd or self.work, env=self.env,
            capture_output=True, text=True, encoding="utf-8",
        )
        if check and r.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {r.stderr}")
        return r.stdout.strip() if strip else r.stdout.rstrip("\n")

    def init(self, with_origin: bool = True) -> "Repo":
        self.base.mkdir(parents=True, exist_ok=True)
        if with_origin:
            self.git("init", "-q", "--bare", "-b", "main", str(self.origin), cwd=self.base)
            self.git("clone", "-q", str(self.origin), str(self.work), cwd=self.base)
        else:
            self.work.mkdir()
            self.git("init", "-q", "-b", "main")
        self.commit("base", "README.md")
        if with_origin:
            self.git("push", "-q", "-u", "origin", "main")
        return self

    def write(self, path: str, content: str) -> None:
        p = self.work / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)

    def commit(self, msg: str, path: str | None = None, content: str | None = None) -> None:
        path = path or f"{msg}.txt"
        self.write(path, content if content is not None else f"{msg}\n")
        self.git("add", "--", path)
        self.git("commit", "-q", "-m", msg)

    def ref(self, name: str) -> str:
        """refs/heads/<name> for a local branch (so a tag of the same name is never used), else name."""
        exists = self.git("rev-parse", "--verify", "-q", f"refs/heads/{name}", check=False)
        return f"refs/heads/{name}" if exists else name

    def branch(self, name: str, parent: str, *commits: str) -> None:
        self.git("checkout", "-q", "-b", name, self.ref(parent))
        for c in commits:
            self.commit(c)

    def stack(self, rel: dict[str, str], trunk: str = "main") -> None:
        """Write stack.json recording child -> parent with the parents' current heads."""
        branches = {
            child: {"parent": parent, "parent_head": self.git("rev-parse", self.ref(parent))}
            for child, parent in rel.items()
        }
        d = self.work / ".git" / "gx"
        d.mkdir(parents=True, exist_ok=True)
        (d / "stack.json").write_text(json.dumps({"branches": branches, "metadata": {"main_branch": trunk}}))

    def push(self, *branches: str) -> None:
        self.git("push", "-q", "origin", *branches)

    def subjects(self, rev: str, base: str = "") -> list[str]:
        rng = f"{base}..{rev}" if base else rev
        out = self.git("log", "--format=%s", rng)
        return out.splitlines() if out else []

    def snapshot(self) -> dict:
        snap: dict = {}
        snap["refs"] = self.git("for-each-ref", "--format=%(refname) %(objectname)")
        snap["head"] = self.git("symbolic-ref", "-q", "HEAD", check=False) or self.git("rev-parse", "HEAD", check=False)
        if self.origin.exists():
            snap["origin_refs"] = self.git("for-each-ref", "--format=%(refname) %(objectname)", cwd=self.origin)
        snap["status"] = self.git("status", "--porcelain=v1", "-uall", strip=False)
        gitdir = self.work / ".git"
        snap["in_progress"] = sorted(
            n for n in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD") if (gitdir / n).exists()
        )
        cfg = gitdir / "gx" / "stack.json"
        if cfg.exists():
            data = json.loads(cfg.read_text())
            snap["stack"] = {
                k: {f: v[f] for f in ("parent", "parent_head", "landed_parent") if f in v}
                for k, v in data.get("branches", {}).items()
            }
        state = gitdir / "gx" / "sync_state.json"
        snap["sync_state"] = json.loads(state.read_text()) if state.exists() else None
        hist = gitdir / "gx" / "undo_history.json"
        if hist.exists():
            entries = json.loads(hist.read_text()).get("entries", [])
            snap["undo"] = [
                (e.get("action_detected"), e.get("pre_state_ref"), e.get("post_state_ref"), e.get("undone"))
                for e in entries
            ]
        return snap


@dataclass
class Result:
    repo: Repo
    code: int
    out: str
    snap: dict = field(default_factory=dict)


def run_gx(impl: str, repo: Repo, args: list[str], stdin: str = "", snapshot: bool = True) -> Result:
    cmd = [GO_BIN] if impl == "go" else [sys.executable, "-m", "gx.main"]
    r = subprocess.run(
        cmd + args, cwd=repo.work, env=repo.env, input=stdin,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
    )
    return Result(repo, r.returncode, r.stdout + r.stderr, repo.snapshot() if snapshot else {})


def both(tmp_path: Path, setup: Callable[[Repo], None], args: list[str], stdin: str = "",
         with_origin: bool = True) -> tuple[Result, Result]:
    results = []
    for impl in ("go", "py"):
        repo = Repo(tmp_path / impl).init(with_origin=with_origin)
        setup(repo)
        results.append(run_gx(impl, repo, args, stdin))
    go, py = results
    assert (go.code == 0) == (py.code == 0), (
        f"exit status differs: go={go.code} py={py.code}\n--- go ---\n{go.out}\n--- py ---\n{py.out}"
    )
    for key in sorted(set(go.snap) | set(py.snap)):
        assert go.snap.get(key) == py.snap.get(key), (
            f"{key} differs after gx {' '.join(args)}\ngo: {go.snap.get(key)}\npy: {py.snap.get(key)}"
            f"\n--- go ---\n{go.out}\n--- py ---\n{py.out}"
        )
    return go, py


def again(go: Result, py: Result, args: list[str], stdin: str = "",
          before: Callable[[Repo], None] | None = None) -> tuple[Result, Result]:
    """Run a follow-up step on both repos of an earlier both() and compare again."""
    out = []
    for res, impl in ((go, "go"), (py, "py")):
        if before is not None:
            before(res.repo)
        out.append(run_gx(impl, res.repo, args, stdin))
    g, p = out
    assert (g.code == 0) == (p.code == 0), (
        f"exit status differs: go={g.code} py={p.code}\n--- go ---\n{g.out}\n--- py ---\n{p.out}"
    )
    for key in sorted(set(g.snap) | set(p.snap)):
        assert g.snap.get(key) == p.snap.get(key), (
            f"{key} differs after gx {' '.join(args)}\ngo: {g.snap.get(key)}\npy: {p.snap.get(key)}"
            f"\n--- go ---\n{g.out}\n--- py ---\n{p.out}"
        )
    return g, p


# ---------------------------------------------------------------------------
# Stack builders
# ---------------------------------------------------------------------------

def linear_stack(r: Repo) -> None:
    r.branch("A", "main", "a1")
    r.branch("B", "A", "b1")
    r.stack({"A": "main", "B": "A"})
    r.push("A", "B")
    r.git("checkout", "-q", "main")
    r.commit("m2")
    r.push("main")
    r.git("checkout", "-q", "B")


def sibling_stack(r: Repo) -> None:
    r.branch("A", "main", "a1")
    r.branch("B", "A", "b1")
    r.branch("C", "A", "c1")
    r.stack({"A": "main", "B": "A", "C": "A"})
    r.push("A", "B", "C")
    r.git("checkout", "-q", "main")
    r.commit("m2")
    r.push("main")
    r.git("checkout", "-q", "A")


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------

def test_sync_linear(tmp_path):
    go, _ = both(tmp_path, linear_stack, ["sync"])
    assert go.code == 0
    r = go.repo
    assert r.subjects("B", "main") == ["b1", "a1"]
    assert r.git("merge-base", "--is-ancestor", "main", "A", check=False) == ""
    assert r.git("rev-parse", "B") == r.git("rev-parse", "refs/remotes/origin/B")
    assert r.snapshot()["head"] == "refs/heads/B"


def test_sync_siblings_rebases_each_branch_onto_its_own_parent(tmp_path):
    go, _ = both(tmp_path, sibling_stack, ["sync"])
    assert go.code == 0
    r = go.repo
    assert r.subjects("A", "main") == ["a1"]
    assert r.subjects("B", "main") == ["b1", "a1"]
    # C is a sibling of B: it must not pick up B's commits.
    assert r.subjects("C", "main") == ["c1", "a1"]
    stack = r.snapshot()["stack"]
    assert stack["C"]["parent_head"] == r.git("rev-parse", "A")
    assert stack["B"]["parent_head"] == r.git("rev-parse", "A")
    assert r.git("rev-parse", "C") == r.git("rev-parse", "C", cwd=r.origin)


def test_sync_conflict_leaves_recoverable_rebase(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("A", "main")
        r.commit("a1", "shared.txt", "from A\n")
        r.branch("B", "A", "b1")
        r.stack({"A": "main", "B": "A"})
        r.push("A", "B")
        r.git("checkout", "-q", "main")
        r.commit("m2", "shared.txt", "from main\n")
        r.push("main")
        r.git("checkout", "-q", "B")

    go, py = both(tmp_path, setup, ["sync"])
    assert go.code != 0
    assert go.snap["in_progress"] == ["rebase-merge"]
    # Nothing was pushed while the rebase is unresolved.
    assert go.repo.git("rev-parse", "A", cwd=go.repo.origin) == go.repo.git("rev-parse", "refs/remotes/origin/A")
    # gx undo aborts the rebase and restores every branch.
    for res, impl in ((go, "go"), (py, "py")):
        before = res.repo.git("rev-parse", "refs/remotes/origin/B")
        undo = run_gx(impl, res.repo, ["undo"], "y\n")
        assert undo.code == 0, undo.out
        assert undo.snap["in_progress"] == []
        assert res.repo.git("rev-parse", "B") == before
        assert undo.snap["status"] == ""


def test_sync_refuses_stale_root(tmp_path):
    def setup(r: Repo) -> None:
        linear_stack(r)
        # Someone else lands a commit on main.
        other = r.base / "other"
        r.git("clone", "-q", str(r.origin), str(other), cwd=r.base)
        (other / "o.txt").write_text("o\n")
        r.git("add", "o.txt", cwd=other)
        r.git("commit", "-q", "-m", "upstream", cwd=other)
        r.git("push", "-q", "origin", "main", cwd=other)

    go, _ = both(tmp_path, setup, ["sync"])
    assert go.code != 0


def test_sync_refuses_stale_root_with_a_tag_of_the_same_name(tmp_path):
    # `git fetch origin main` fetched the remote's tag "main" instead of the
    # branch, so origin/main stayed stale and sync rebased onto the old main.
    def setup(r: Repo) -> None:
        linear_stack(r)
        other = r.base / "other"
        r.git("clone", "-q", str(r.origin), str(other), cwd=r.base)
        r.git("push", "-q", "origin", "HEAD:refs/tags/main", cwd=other)
        r.git("commit", "-q", "--allow-empty", "-m", "upstream", cwd=other)
        r.git("push", "-q", "origin", "HEAD:refs/heads/main", cwd=other)

    go, py = both(tmp_path, setup, ["sync"])
    for res in (go, py):
        assert res.code != 0, res.out
        assert "behind origin/main" in res.out, res.out


def test_sync_refuses_dirty_tree(tmp_path):
    def setup(r: Repo) -> None:
        linear_stack(r)
        r.write("b1.txt", "edited\n")

    go, _ = both(tmp_path, setup, ["sync"])
    assert go.code != 0
    assert go.snap["status"] == " M b1.txt"


def test_sync_dry_run_changes_nothing(tmp_path):
    go, _ = both(tmp_path, sibling_stack, ["sync", "--dry-run"])
    assert go.code == 0


def test_sync_explicit_branches(tmp_path):
    both(tmp_path, linear_stack, ["sync", "main", "A", "B"])


def untracked_chain(r: Repo) -> None:
    r.branch("feature-a", "main", "fa1")
    r.branch("feature-b", "feature-a", "fb1")
    r.push("feature-a", "feature-b")
    r.git("checkout", "-q", "main")
    r.commit("m2")
    r.push("main")
    r.git("checkout", "-q", "feature-b")


def test_sync_explicit_untracked_branches_keep_their_order(tmp_path):
    # Sorted by name, "main" came after the feature branches: sync rebased
    # main onto feature-b and force-pushed it.
    main_before: dict[str, str] = {}

    def setup(r: Repo) -> None:
        untracked_chain(r)
        main_before[str(r.base)] = r.git("rev-parse", "refs/heads/main")

    go, py = both(tmp_path, setup, ["sync", "--no-fetch", "main", "feature-a", "feature-b"])
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        assert r.git("rev-parse", "refs/heads/main") == main_before[str(r.base)]
        assert r.git("rev-parse", "refs/heads/main", cwd=r.origin) == main_before[str(r.base)]
        assert r.subjects("feature-b", "main") == ["fb1", "fa1"]
        assert "Syncing stack: main -> feature-a -> feature-b" in res.out


def test_sync_explicit_branches_with_the_trunk_listed_later(tmp_path):
    go, py = both(tmp_path, untracked_chain, ["sync", "--no-fetch", "feature-a", "main", "feature-b"])
    for res in (go, py):
        assert res.code == 0, res.out
        assert "Syncing stack: main -> feature-a -> feature-b" in res.out
        assert res.repo.subjects("main") == ["m2", "base"]


def test_sync_explicit_branches_fills_in_a_skipped_parent(tmp_path):
    # gx sync main B used to rebase B straight onto main from A's tip,
    # dropping A's commits from B (or, sorted by name, rebase main onto B).
    go, py = both(tmp_path, linear_stack, ["sync", "--no-fetch", "main", "B"])
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        assert "Including A" in res.out
        assert r.subjects("B", "main") == ["b1", "a1"]
        assert r.subjects("A", "main") == ["a1"]
        assert r.subjects("main") == ["m2", "base"]
        assert r.git("rev-parse", "B", cwd=r.origin) == r.git("rev-parse", "B")


def test_sync_explicit_branches_drops_duplicates(tmp_path):
    go, py = both(tmp_path, linear_stack, ["sync", "--no-fetch", "main", "main"])
    for res in (go, py):
        assert "disappeared" not in res.out, res.out
        assert "Need at least 2 branches" in res.out
    go, py = both(tmp_path / "again", linear_stack, ["sync", "--no-fetch", "main", "A", "A", "B"])
    assert go.code == 0, go.out
    assert go.repo.subjects("B", "main") == ["b1", "a1"]


@pytest.mark.parametrize("args,reason", [
    # the first branch listed is stacked on another listed one
    (["B", "A"], "B is listed first, but it is stacked on A, which is also listed. Put A first"),
    # X sits on a branch outside the sync
    (["main", "X"], "X is stacked on Y, which is not part of this sync"),
])
def test_sync_explicit_branches_refuses_orders_that_move_the_root(tmp_path, args, reason):
    refs_before: dict[str, str] = {}

    def setup(r: Repo) -> None:
        linear_stack(r)
        r.branch("develop", "main", "d1")
        r.branch("Y", "develop", "y1")
        r.branch("X", "Y", "x1")
        r.stack({"A": "main", "B": "A", "Y": "develop", "X": "Y"})
        r.git("checkout", "-q", "B")
        refs_before[str(r.base)] = r.snapshot()["refs"]

    go, py = both(tmp_path, setup, ["sync", "--no-fetch", *args])
    for res in (go, py):
        assert res.code != 0
        assert reason in " ".join(res.out.split())
        assert res.snap["refs"] == refs_before[str(res.repo.base)], res.out


def test_sync_never_rebases_the_trunk(tmp_path):
    # A stack.json that records main under a feature branch must not get main
    # rebased and force-pushed.
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.git("checkout", "-q", "main")
        r.stack({"A": "main"})
        r.write(".git/gx/stack.json", json.dumps({
            "branches": {"main": {"parent": "A", "parent_head": r.git("rev-parse", "A")}},
            "metadata": {"main_branch": "main"},
        }))

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    for res in (go, py):
        r = res.repo
        assert res.code != 0
        assert "trunk" in res.out
        assert r.subjects("main") == ["base"]
        assert r.git("rev-parse", "main", cwd=r.origin) == r.git("rev-parse", "main")


def test_sync_ignores_unrelated_stacks_when_choosing_update_refs(tmp_path):
    # Another stack on main made sync fall back to --onto "because of
    # siblings", though only branches within the chain matter.
    def setup(r: Repo) -> None:
        linear_stack(r)
        r.branch("other", "main", "o1")
        r.stack({"A": "main", "B": "A", "other": "main"})
        r.git("checkout", "-q", "B")

    go, py = both(tmp_path / "dry", setup, ["sync", "--dry-run"])
    for res in (go, py):
        assert "will use --update-refs strategy" in res.out, res.out
    go, py = both(tmp_path / "run", setup, ["sync", "--no-fetch"])
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        assert "using --update-refs" in res.out, res.out
        assert r.subjects("B", "main") == ["b1", "a1"]
        assert r.subjects("other", "main") == ["o1"]


def test_sync_with_an_empty_middle_branch(tmp_path):
    # --update-refs never moves a branch with no commits of its own, so B was
    # rebased, A stayed behind and the sync stopped half-way.
    def setup(r: Repo) -> None:
        r.branch("A", "main")
        r.branch("B", "A", "b1")
        r.stack({"A": "main", "B": "A"})
        r.push("A", "B")
        r.git("checkout", "-q", "main")
        r.commit("m2")
        r.push("main")
        r.git("checkout", "-q", "B")

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        assert "A has no commits of its own" in res.out
        assert r.git("rev-parse", "A") == r.git("rev-parse", "main")
        assert r.subjects("B", "main") == ["b1"]


def test_sync_when_a_child_merged_its_parent(tmp_path):
    # --update-refs flattened B's merge of A and moved B's commit b1 into A.
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.branch("B", "A", "b1")
        r.stack({"A": "main", "B": "A"})
        r.git("checkout", "-q", "A")
        r.commit("a2")
        r.git("checkout", "-q", "B")
        r.git("merge", "-q", "--no-ff", "-m", "merge A into B", "A")
        r.commit("b2")
        r.push("A", "B")
        r.git("checkout", "-q", "main")
        r.commit("m2")
        r.push("main")
        r.git("checkout", "-q", "B")

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        assert "merge commits" in res.out
        assert r.subjects("A", "main") == ["a2", "a1"]
        assert r.subjects("B", "A") == ["b2", "b1"]


def test_sync_puts_branches_back_when_a_rebase_ends_up_wrong(tmp_path):
    # A post-rewrite hook adds a commit, so A ends up with more commits than
    # its own: the sync stops before pushing and restores every branch.
    heads: dict[str, str] = {}

    def setup(r: Repo) -> None:
        linear_stack(r)
        hook = r.work / ".git" / "hooks" / "post-rewrite"
        hook.write_text(
            "#!/bin/sh\n[ -f .git/hooked ] && exit 0\ntouch .git/hooked\ngit commit -q --allow-empty -m extra\n"
        )
        hook.chmod(0o755)
        heads[str(r.base)] = r.git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/")

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    for res in (go, py):
        r = res.repo
        assert res.code != 0, res.out
        assert "back where they were before the sync" in res.out, res.out
        assert r.git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads/") == heads[str(r.base)]
        assert r.git("rev-parse", "A", cwd=r.origin) == r.git("rev-parse", "refs/remotes/origin/A")
        assert res.snap["head"] == "refs/heads/B"
        assert res.snap["status"] == ""


# ---------------------------------------------------------------------------
# stack / navigation / parent
# ---------------------------------------------------------------------------

def test_stack_creates_branch(tmp_path):
    go, _ = both(tmp_path, lambda r: None, ["stack", "feat/one", "main"])
    assert go.code == 0
    assert go.snap["stack"]["feat/one"]["parent"] == "main"


@pytest.mark.parametrize("args", [["stack", "main", "main"], ["stack", "x", "nope"]])
def test_stack_errors(tmp_path, args):
    go, _ = both(tmp_path, lambda r: None, args)
    assert go.code != 0


@pytest.mark.parametrize("cmd", ["up", "down", "top", "bottom"])
def test_navigation(tmp_path, cmd):
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.branch("B", "A", "b1")
        r.branch("C", "B", "c1")
        r.stack({"A": "main", "B": "A", "C": "B"})
        r.git("checkout", "-q", "B")

    both(tmp_path, setup, [cmd])


def test_down_never_checks_out_a_path(tmp_path):
    """A deleted parent named like a directory must not clobber uncommitted work."""
    def setup(r: Repo) -> None:
        r.commit("guide", "docs/guide.md", "v1\n")
        r.branch("docs", "main")
        r.branch("feature", "docs", "f1")
        r.stack({"docs": "main", "feature": "docs"})
        r.git("branch", "-q", "-D", "docs")
        r.write("docs/guide.md", "unsaved work\n")

    go, py = both(tmp_path, setup, ["down"])
    assert go.code != 0
    for res in (go, py):
        assert (res.repo.work / "docs" / "guide.md").read_text() == "unsaved work\n"


def test_parent(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.stack({"A": "main"})

    go, py = both(tmp_path, setup, ["parent"])
    assert go.out.strip() == py.out.strip() == "main"


def test_parent_on_trunk_fails(tmp_path):
    go, _ = both(tmp_path, lambda r: None, ["parent"])
    assert go.code != 0


# ---------------------------------------------------------------------------
# nuke / sweep
# ---------------------------------------------------------------------------

def test_nuke_merged_branch(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("done", "main", "d1")
        r.push("done")
        r.git("checkout", "-q", "main")
        r.git("merge", "-q", "--ff-only", "done")

    go, _ = both(tmp_path, setup, ["nuke", "done", "--yes"])
    assert go.code == 0
    assert "refs/heads/done" not in go.snap["refs"]
    assert "refs/heads/done" not in go.snap["origin_refs"]


def test_nuke_unmerged_needs_confirmation(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("wip", "main", "w1")
        r.git("checkout", "-q", "main")

    go, _ = both(tmp_path, setup, ["nuke", "wip", "--yes"], stdin="n\n")
    assert "refs/heads/wip" in go.snap["refs"]


def test_nuke_local_only(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("wip", "main", "w1")
        r.push("wip")
        r.git("checkout", "-q", "main")

    go, _ = both(tmp_path, setup, ["nuke", "wip", "--local"], stdin="y\n")
    assert "refs/heads/wip" in go.snap["origin_refs"]


def test_nuke_reparents_children(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.branch("B", "A", "b1")
        r.stack({"A": "main", "B": "A"})
        r.git("checkout", "-q", "main")

    both(tmp_path, setup, ["nuke", "A", "--local"], stdin="y\n")


@pytest.mark.parametrize("target", ["main", "cur", "missing"])
def test_nuke_refusals(tmp_path, target):
    def setup(r: Repo) -> None:
        r.branch("cur", "main", "c1")

    go, _ = both(tmp_path, setup, ["nuke", target, "--yes"])
    assert go.code != 0


def test_sweep_deletes_merged(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("merged", "main", "x1")
        r.branch("open", "main", "y1")
        r.git("checkout", "-q", "main")
        r.git("merge", "-q", "--ff-only", "merged")

    go, _ = both(tmp_path, setup, ["sweep", "--yes"])
    assert "refs/heads/merged" not in go.snap["refs"]
    assert "refs/heads/open" in go.snap["refs"]


def _dash_branches(r: Repo, merged: bool = True) -> None:
    """Branches named like options: -merged (merged into main) and -feat (a stack on main)."""
    r.commit("m1")
    if merged:
        r.git("update-ref", "refs/heads/-merged", "HEAD")
    r.git("update-ref", "refs/heads/-feat", "HEAD")
    r.git("checkout", "-q", "--end-of-options", "-feat", "--")
    r.commit("f1")
    r.stack({"-feat": "main"})
    r.git("checkout", "-q", "main")
    r.commit("m2")
    r.push("main")


@pytest.mark.parametrize("args", [
    ["sweep", "--yes"],
    ["nuke", "--yes", "--", "-merged"],
    ["nuke", "--yes", "--", "-feat"],
    ["switch"],
    ["up"],
    ["sync", "--no-fetch", "--", "main", "-feat"],
])
def test_branches_named_like_options(tmp_path, args):
    # git branch -d / switch / checkout / rebase read "-merged" as an option.
    def setup(r: Repo) -> None:
        _dash_branches(r, merged=args[0] in ("sweep", "nuke"))

    go, py = both(tmp_path, setup, args, stdin="y\n")
    for res in (go, py):
        assert res.code == 0, res.out
        assert "unknown switch" not in res.out and "unknown option" not in res.out, res.out
    if args[0] in ("sweep", "nuke"):
        gone = args[-1] if args[0] == "nuke" else "-merged"
        assert f"refs/heads/{gone} " not in go.snap["refs"], go.out
    if args[0] in ("switch", "up"):
        assert go.snap["head"] == "refs/heads/-feat", go.out
    if args[0] == "sync":
        assert go.repo.subjects("-feat", "main") == ["f1"]


def _release_trunk(r: Repo) -> None:
    """The trunk is "release": no main, master or develop and no origin/HEAD; feat is checked out.

    release moved on after feat branched off. Go used to take the checked-out
    branch for the head branch here instead of init.defaultBranch.
    """
    r.git("branch", "-m", "main", "release")
    r.git("push", "-q", "-u", "origin", "release")
    r.git("symbolic-ref", "HEAD", "refs/heads/release", cwd=r.origin)
    r.git("push", "-q", "origin", "--delete", "main")
    r.git("remote", "set-head", "origin", "-d", check=False)
    r.git("config", "init.defaultBranch", "release")
    r.branch("feat", "release", "f1")
    r.git("push", "-q", "-u", "origin", "feat")
    r.git("checkout", "-q", "release")
    r.commit("r1")
    r.push("release")
    r.git("checkout", "-q", "feat")


@pytest.mark.parametrize("args", [
    ["sync", "--no-fetch"],
    ["sync", "--no-fetch", "feat", "release"],
    ["nuke", "release", "--yes"],
])
def test_checked_out_branch_is_never_the_trunk(tmp_path, args):
    def setup(r: Repo) -> None:
        _release_trunk(r)
        if args == ["sync", "--no-fetch"]:
            r.stack({"feat": "release"}, trunk="release")

    go, py = both(tmp_path, setup, args, stdin="y\n")
    for res in (go, py):
        r = res.repo
        release = r.git("rev-parse", "refs/heads/release")
        # release is never rebased, pushed or deleted.
        assert r.git("rev-parse", "refs/heads/release", cwd=r.origin) == release, res.out
        assert r.subjects("release")[0] == "r1"
        if args[0] == "sync":
            assert res.code == 0, res.out
            assert r.subjects("feat", "release") == ["f1"], res.out
            assert r.git("rev-parse", "feat") == r.git("rev-parse", "feat", cwd=r.origin)
        else:
            assert res.code != 0, res.out
            assert "HEAD branch" in res.out, res.out


@pytest.mark.parametrize("args", [["nuke", "stable", "--yes"], ["sweep", "--yes"]])
def test_configured_trunk_is_never_deleted(tmp_path, args):
    # gx init --trunk stable: stable is the trunk even though main exists and
    # contains it, so it looks merged.
    def setup(r: Repo) -> None:
        r.git("branch", "stable")
        r.push("stable")
        r.commit("m1")
        r.push("main")
        r.branch("feat", "stable", "f1")
        r.stack({"feat": "stable"}, trunk="stable")
        r.git("checkout", "-q", "main")

    go, py = both(tmp_path, setup, args, stdin="y\n")
    for res in (go, py):
        assert "refs/heads/stable " in res.snap["refs"], res.out
        assert "refs/heads/stable " in res.snap["origin_refs"], res.out
        if args[0] == "nuke":
            assert res.code != 0, res.out
            assert "trunk" in res.out, res.out


@pytest.mark.parametrize("case", ["conflicts", "context", "context-tracking", "oops", "oops-file", "who"])
def test_branch_named_like_an_option_as_an_argument(tmp_path, case):
    # rev-parse --verify -merged and -feat@{upstream} were read as options:
    # conflicts said the branch didn't exist, and the bogus upstream made
    # context print "Tracking: -feat@{upstream}" and oops call an unpushed
    # commit pushed. Paths named like options broke oops --add and who.
    args = {
        "conflicts": ["conflicts", "--", "-merged"],
        "context": ["context"],
        "context-tracking": ["context"],
        "oops": ["oops", "-m", "amended"],
        "oops-file": ["oops", "--add", "-x.txt"],
        "who": ["who", "--", "-x.txt"],
    }[case]

    def setup(r: Repo) -> None:
        _dash_branches(r)
        r.git("checkout", "-q", "--end-of-options", "-feat", "--")
        r.git("reset", "-q", "--hard", "main")  # -feat's commit is also on origin/main
        if case == "context-tracking":
            r.git("push", "-q", "origin", "refs/heads/-feat:refs/heads/-feat")
            r.git("config", "branch.-feat.remote", "origin")
            r.git("config", "branch.-feat.merge", "refs/heads/-feat")
        if case in ("oops-file", "who"):
            r.commit("x", "-x.txt", "one\n")
        if case == "oops-file":
            r.write("-x.txt", "two\n")

    go, py = both(tmp_path, setup, args, stdin="y\n")
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        assert "@{upstream}" not in res.out and "does not exist" not in res.out, res.out
        assert "unknown switch" not in res.out and "unknown option" not in res.out, res.out
        if case == "conflicts":
            assert "Checking -feat against -merged" in res.out, res.out
        if case == "context":
            assert "Tracking" not in res.out, res.out
        if case == "context-tracking":
            assert "origin/-feat (up to date)" in res.out, res.out
        if case == "oops":
            assert r.subjects("HEAD")[0] == "amended", res.out
        if case == "oops-file":
            assert res.snap["status"] == "", res.out
        if case == "who":
            assert "Parity" in res.out, res.out


MARKUP_MSG = "fix [/] and [WIP] bug [bold]x"


@pytest.mark.parametrize("args", [
    ["context"],
    ["drift"],
    ["oops", "-m", "new [/] msg", "--dry-run"],
    ["who"],
    ["who", "--", "[red]f.txt"],
    ["handoff"],
    ["recap", "--all", "--days", "3650"],
    ["nuke", "feat"],
    ["undo"],
    ["shelf", "list"],
])
def test_text_that_looks_like_markup_is_printed_as_is(tmp_path, args):
    # The Python version passed commit messages, author names and paths to
    # Rich as markup: "[/]" crashed it with a MarkupError and "[WIP]" vanished.
    def setup(r: Repo) -> None:
        r.branch("feat", "main")
        r.write("[red]f.txt", "f\n")
        r.git("add", "--", "[red]f.txt")
        r.git("-c", "user.name=[/]Eve [b]", "commit", "-q", "-m", MARKUP_MSG)
        r.write("s.txt", "s\n")
        r.git("add", "s.txt")
        r.git("stash", "push", "-q", "-m", "[/] stash [WIP]")
        if args[0] == "nuke":
            r.git("checkout", "-q", "main")

    go, py = both(tmp_path, setup, args, stdin="n\n")
    for res in (go, py):
        assert res.code == 0, res.out
        assert "MarkupError" not in res.out and "Traceback" not in res.out, res.out
    if args[0] in ("context", "drift", "oops", "handoff", "recap", "undo"):
        assert MARKUP_MSG in py.out, py.out
    if args[0] in ("who", "recap"):
        assert "[/]Eve [b]" in py.out, py.out
    if args[0] == "shelf":
        assert "[/] stash [WIP]" in py.out, py.out


def _locked_and_protected(r: Repo) -> None:
    """A merged branch checked out in another worktree, and a remote that refuses deletions."""
    r.branch("locked", "main")
    r.branch("kept", "main")
    r.push("kept")
    r.git("checkout", "-q", "main")
    r.git("worktree", "add", "-q", str(r.base / "wt"), "locked")
    r.git("config", "receive.denyDeletes", "true", cwd=r.origin)


@pytest.mark.parametrize("args", [["nuke", "locked", "--yes"], ["nuke", "kept", "--yes"], ["sweep", "--yes"]])
def test_failed_deletions_exit_nonzero(tmp_path, args):
    go, py = both(tmp_path, _locked_and_protected, args)
    for res in (go, py):
        assert res.code == 1, res.out
        assert "Failed to delete" in res.out
        assert "refs/heads/locked" in res.snap["refs"]
        assert "refs/heads/kept" in res.snap["origin_refs"]


def test_nuke_warns_about_children_before_asking(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.branch("B", "A", "b1")
        r.stack({"A": "main", "B": "A"})
        r.git("checkout", "-q", "main")

    go, py = both(tmp_path, setup, ["nuke", "A"], stdin="n\n")
    for res in (go, py):
        assert res.code == 0, res.out
        assert -1 < res.out.index("dependent branch") < res.out.index("Proceed with deletion?"), res.out
        assert "refs/heads/A" in res.snap["refs"]


# ---------------------------------------------------------------------------
# undo / redo / oops
# ---------------------------------------------------------------------------

def test_undo_commit_and_redo(tmp_path):
    def setup(r: Repo) -> None:
        r.commit("c2")

    go, py = both(tmp_path, setup, ["undo"], stdin="y\n")
    assert go.code == 0
    assert go.snap["status"] == "A  c2.txt"
    for res, impl in ((go, "go"), (py, "py")):
        redo = run_gx(impl, res.repo, ["redo"], stdin="y\ny\n")
        assert redo.code == 0, redo.out
        assert res.repo.subjects("HEAD")[0] == "c2"
        assert redo.snap["status"] == ""
    assert go.repo.snapshot()["refs"] == py.repo.snapshot()["refs"]


def test_undo_stage_and_redo_restores_exact_index(tmp_path):
    def setup(r: Repo) -> None:
        r.write("staged.txt", "s\n")
        r.write("untracked.txt", "u\n")
        r.git("add", "staged.txt")

    go, py = both(tmp_path, setup, ["undo"], stdin="y\n")
    for res, impl in ((go, "go"), (py, "py")):
        redo = run_gx(impl, res.repo, ["redo"], stdin="y\ny\n")
        assert redo.code == 0, redo.out
        assert redo.snap["status"].splitlines() == ["A  staged.txt", "?? untracked.txt"]


def test_undo_after_checkout_uses_current_branch_reflog(tmp_path):
    """An amend on main followed by a checkout must not reset feat to main's commits."""
    def setup(r: Repo) -> None:
        r.branch("feat", "main", "on-feat")
        r.git("checkout", "-q", "main")
        r.commit("two")
        r.git("commit", "-q", "--amend", "-m", "two-amended")
        r.git("checkout", "-q", "feat")

    go, _ = both(tmp_path, setup, ["undo"], stdin="y\n")
    r = go.repo
    # The newest action on feat is its own commit, so that is what gets undone.
    assert r.subjects("feat") == ["base"]
    assert go.snap["status"] == "A  on-feat.txt"
    assert r.subjects("main") == ["two-amended", "base"]


def test_undo_amend(tmp_path):
    def setup(r: Repo) -> None:
        r.commit("two")
        r.git("commit", "-q", "--amend", "-m", "two-amended")

    go, _ = both(tmp_path, setup, ["undo"], stdin="y\n")
    assert go.repo.subjects("HEAD") == ["two", "base"]


def test_undo_merge_commit_keeps_uncommitted_work(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("side", "main", "s1")
        r.git("checkout", "-q", "main")
        r.commit("m1")
        r.git("merge", "-q", "--no-ff", "-m", "merge side", "side")
        r.write("README.md", "local edit\n")

    go, py = both(tmp_path, setup, ["undo"], stdin="y\n")
    for res in (go, py):
        assert (res.repo.work / "README.md").read_text() == "local edit\n"
    assert go.repo.subjects("HEAD")[0] == "m1"


def test_undo_amended_merge_restores_the_merge(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("side", "main", "s1")
        r.git("checkout", "-q", "main")
        r.commit("m1")
        r.git("merge", "-q", "--no-ff", "-m", "merge side", "side")
        r.git("commit", "-q", "--amend", "-m", "merge side (amended)")

    go, _ = both(tmp_path, setup, ["undo"], stdin="y\n")
    assert go.code == 0, go.out
    r = go.repo
    assert r.subjects("HEAD")[:2] == ["merge side", "m1"]
    # The merge itself is back, with both parents.
    assert r.git("rev-parse", "HEAD") == r.git("rev-parse", "main@{2}")
    assert len(r.git("rev-list", "--parents", "-n", "1", "HEAD").split()) == 3


def test_redo_refuses_a_different_branch(tmp_path):
    """Two branches at the same commit: redo must not move the other one."""
    def setup(r: Repo) -> None:
        r.commit("c2")

    go, py = both(tmp_path, setup, ["undo"], stdin="y\n")
    for res, impl in ((go, "go"), (py, "py")):
        res.repo.git("stash", "-q")
        res.repo.git("checkout", "-q", "-b", "other")
        before = res.repo.git("rev-parse", "other")
        redo = run_gx(impl, res.repo, ["redo"], stdin="y\n")
        assert redo.code != 0, redo.out
        assert "you are on other" in redo.out
        assert res.repo.git("rev-parse", "other") == before
    assert go.repo.snapshot() == py.repo.snapshot()


def test_redo_without_recorded_index_refuses(tmp_path):
    """Redo used to fall back to `git add -A`, staging files never staged."""
    def setup(r: Repo) -> None:
        r.write("staged.txt", "s\n")
        r.git("add", "staged.txt")

    go, py = both(tmp_path, setup, ["undo"], stdin="y\n")
    for res, impl in ((go, "go"), (py, "py")):
        hist = res.repo.work / ".git" / "gx" / "undo_history.json"
        data = json.loads(hist.read_text())
        assert data["entries"][-1].pop("index_tree")
        hist.write_text(json.dumps(data))
        res.repo.write("untracked.txt", "u\n")
        redo = run_gx(impl, res.repo, ["redo"], stdin="y\n")
        assert redo.code != 0, redo.out
        assert redo.snap["status"].splitlines() == ["?? staged.txt", "?? untracked.txt"]


def test_redo_refuses_to_replace_newly_staged_files(tmp_path):
    def setup(r: Repo) -> None:
        r.write("staged.txt", "s\n")
        r.git("add", "staged.txt")

    go, py = both(tmp_path, setup, ["undo"], stdin="y\n")
    for res, impl in ((go, "go"), (py, "py")):
        res.repo.write("later.txt", "l\n")
        res.repo.git("add", "later.txt")
        redo = run_gx(impl, res.repo, ["redo"], stdin="y\n")
        assert redo.code != 0, redo.out
        assert redo.snap["status"].splitlines() == ["A  later.txt", "?? staged.txt"]


def test_undo_refuses_unmerged_index(tmp_path):
    """A conflicted stash pop is not "staged files": unstaging would drop the conflict."""
    def setup(r: Repo) -> None:
        r.write("README.md", "stashed\n")
        r.git("stash", "-q")
        r.commit("change", "README.md", "committed\n")
        r.git("stash", "pop", check=False)

    go, _ = both(tmp_path, setup, ["undo"], stdin="y\n")
    assert go.code != 0
    assert go.snap["status"] == "UU README.md"


def test_undo_and_redo_on_unborn_branch(tmp_path):
    def setup(r: Repo) -> None:
        r.git("checkout", "-q", "--orphan", "fresh")

    go, py = both(tmp_path, setup, ["undo"], stdin="y\n")
    assert go.code == 0, go.out
    assert go.snap["status"] == "?? README.md"
    for res, impl in ((go, "go"), (py, "py")):
        redo = run_gx(impl, res.repo, ["redo"], stdin="y\n")
        assert redo.code == 0, redo.out
        assert redo.snap["status"] == "A  README.md"


def test_undo_merge_conflict(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("side", "main")
        r.commit("s", "f.txt", "side\n")
        r.git("checkout", "-q", "main")
        r.commit("m", "f.txt", "main\n")
        r.git("merge", "side", check=False)

    go, _ = both(tmp_path, setup, ["undo"], stdin="y\n")
    assert go.snap["in_progress"] == []
    assert go.snap["status"] == ""


def test_undo_initial_commit_is_refused(tmp_path):
    go, _ = both(tmp_path, lambda r: None, ["undo"], stdin="y\n", with_origin=False)
    assert go.repo.subjects("HEAD") == ["base"]


def test_redo_without_history(tmp_path):
    both(tmp_path, lambda r: None, ["redo"], stdin="y\n")


def test_oops_message(tmp_path):
    def setup(r: Repo) -> None:
        r.commit("typo")

    go, _ = both(tmp_path, setup, ["oops", "-m", "fixed"], stdin="y\n", with_origin=False)
    assert go.repo.subjects("HEAD")[0] == "fixed"


def test_oops_refuses_pushed_commit(tmp_path):
    go, _ = both(tmp_path, lambda r: None, ["oops", "-m", "rewrite"], stdin="y\n")
    assert go.code != 0
    assert go.repo.subjects("HEAD") == ["base"]


# ---------------------------------------------------------------------------
# retarget / init / errors
# ---------------------------------------------------------------------------

def test_retarget(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.branch("B", "A", "b1")
        r.stack({"A": "main", "B": "A"})
        r.push("A", "B")
        r.git("checkout", "-q", "B")

    go, _ = both(tmp_path, setup, ["retarget", "B", "main"], stdin="y\n")
    assert go.repo.subjects("B", "main") == ["b1"]


def test_init(tmp_path):
    go, _ = both(tmp_path, lambda r: None, ["init"])
    assert go.code == 0


def _release_by_default(r: Repo) -> None:
    r.git("branch", "-m", "main", "release")
    r.git("config", "init.defaultBranch", "release")


def _origin_head_unreachable(r: Repo) -> None:
    r.git("branch", "release")
    r.push("release")
    r.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/release")
    r.git("remote", "set-url", "origin", str(r.base / "gone.git"))


def _remote_head_without_origin_head(r: Repo) -> None:
    r.git("branch", "release")
    r.push("release")
    r.git("symbolic-ref", "HEAD", "refs/heads/release", cwd=r.origin)
    r.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD", check=False)


@pytest.mark.parametrize("setup, origin, trunk", [
    (_release_by_default, False, "release"),
    (_origin_head_unreachable, True, "release"),
    (_remote_head_without_origin_head, True, "main"),
])
def test_init_finds_the_trunk_like_every_other_command(tmp_path, setup, origin, trunk):
    # Python's gx init asked the remote (`git remote show origin`, with no
    # timeout) and only knew main, master and develop.
    go, py = both(tmp_path, setup, ["init"], with_origin=origin)
    for res in (go, py):
        assert res.code == 0, res.out
        assert f"Trunk: {trunk}" in res.out, res.out
        data = json.loads((res.repo.work / ".git" / "gx" / "stack.json").read_text())
        assert data["metadata"]["main_branch"] == trunk


@pytest.mark.parametrize("args", [
    ["sync"], ["stack", "a", "main"], ["undo"], ["nuke", "x", "--yes"], ["up"], ["graph"], ["init"],
    ["retarget", "a", "b"], ["sweep", "--yes"], ["parent"],
])
def test_outside_a_repo_fails(tmp_path, args):
    for impl in ("go", "py"):
        repo = Repo(tmp_path / impl)
        repo.work.mkdir(parents=True)
        res = run_gx(impl, repo, args, "y\n", snapshot=False)
        assert res.code != 0, f"{impl} gx {' '.join(args)} exited 0 outside a repo:\n{res.out}"


@pytest.mark.parametrize("args", [["up"], ["down"], ["stack", "x", "main"], ["sync"]])
def test_detached_head(tmp_path, args):
    def setup(r: Repo) -> None:
        r.git("checkout", "-q", "--detach")

    both(tmp_path, setup, args)


# ---------------------------------------------------------------------------
# unusual branch names
# ---------------------------------------------------------------------------

def test_sync_unicode_and_slash_names(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("feat/ünïcødé", "main", "u1")
        r.branch("fix/a.b-c_d", "feat/ünïcødé", "d1")
        r.stack({"feat/ünïcødé": "main", "fix/a.b-c_d": "feat/ünïcødé"})
        r.push("feat/ünïcødé", "fix/a.b-c_d")
        r.git("checkout", "-q", "main")
        r.commit("m2")
        r.push("main")
        r.git("checkout", "-q", "fix/a.b-c_d")

    go, _ = both(tmp_path, setup, ["sync"])
    assert go.code == 0
    assert go.repo.subjects("fix/a.b-c_d", "main") == ["d1", "u1"]


def test_stack_unicode_name(tmp_path):
    go, _ = both(tmp_path, lambda r: None, ["stack", "feat/日本語", "main"])
    assert go.snap["stack"]["feat/日本語"]["parent"] == "main"


def test_nuke_glob(tmp_path):
    def setup(r: Repo) -> None:
        for name in ("tmp/one", "tmp/two"):
            r.branch(name, "main")
        r.branch("keep", "main", "k1")
        r.git("checkout", "-q", "main")

    go, _ = both(tmp_path, setup, ["nuke", "tmp/*", "--yes"])
    assert "refs/heads/tmp/one" not in go.snap["refs"]
    assert "refs/heads/keep" in go.snap["refs"]


def test_nuke_glob_matches_like_go(tmp_path):
    # Go added remote-only branches to a glob that already matched local ones,
    # and Python's * also matched across a /.
    def setup(r: Repo) -> None:
        r.branch("tmp/one", "main", "t1")
        r.branch("tmp/deep/two", "main", "t2")
        r.branch("tmp/remote", "main", "t3")
        r.git("push", "-q", "origin", "refs/heads/tmp/remote:refs/heads/tmp/remote")
        r.git("checkout", "-q", "main")
        r.git("branch", "-D", "tmp/remote")

    go, py = both(tmp_path, setup, ["nuke", "tmp/*", "--yes"], stdin="y\n")
    for res in (go, py):
        refs = res.snap["refs"]
        assert "refs/heads/tmp/one" not in refs, res.out
        assert "refs/heads/tmp/deep/two" in refs, res.out
        assert "refs/remotes/origin/tmp/remote" in refs, res.out

    # With nothing local left to match, the glob falls back to origin/.
    go, py = again(go, py, ["nuke", "tmp/r*", "--yes"], stdin="y\n")
    for res in (go, py):
        assert "refs/remotes/origin/tmp/remote" not in res.snap["refs"], res.out


def test_nuke_option_like_name_is_not_passed_to_git(tmp_path):
    go, _ = both(tmp_path, lambda r: None, ["nuke", "--yes", "--", "--all"])
    assert go.code != 0


def test_nuke_refuses_the_trunk_when_a_tag_is_named_main(tmp_path):
    # Go detected the head branch as "main" from the tag, so in a master-trunk
    # repo it no longer protected master and deleted it.
    def setup(r: Repo) -> None:
        r.git("branch", "-m", "main", "master")
        r.git("tag", "main", "refs/heads/master")
        r.branch("feat", "master", "f1")
        r.stack({"feat": "master"})

    go, py = both(tmp_path, setup, ["nuke", "master", "--yes"], stdin="y\n", with_origin=False)
    for res in (go, py):
        assert res.code != 0
        assert res.repo.git("rev-parse", "--verify", "-q", "refs/heads/master", check=False)
    go, py = both(tmp_path / "dry", setup, ["nuke", "main", "--dry-run"], with_origin=False)
    assert "No branches matching" in go.out


def test_nuke_never_deletes_a_remote_tag(tmp_path):
    # `git push origin --delete v1.0` deletes refs/tags/v1.0 when the remote
    # branch is gone, so nuke deleted the release tag on origin.
    def setup(r: Repo) -> None:
        r.branch("v1.0", "main", "c1")
        r.git("push", "-q", "origin", "refs/heads/v1.0:refs/heads/v1.0")
        r.git("tag", "v1.0", "refs/heads/main")
        r.git("push", "-q", "origin", "refs/tags/v1.0")
        r.git("update-ref", "-d", "refs/heads/v1.0", cwd=r.origin)
        r.git("checkout", "-q", "main")

    go, py = both(tmp_path, setup, ["nuke", "v1.0"], stdin="y\n")
    for res in (go, py):
        r = res.repo
        assert r.git("rev-parse", "--verify", "-q", "refs/tags/v1.0", cwd=r.origin, check=False), res.out
        assert r.git("rev-parse", "--verify", "-q", "refs/heads/v1.0", check=False) == ""
        assert r.git("rev-parse", "--verify", "-q", "refs/remotes/origin/v1.0", check=False) == ""


def test_nuke_deletes_a_remote_branch_named_like_a_tag(tmp_path):
    # With both refs/heads/v2.0 and refs/tags/v2.0 on origin, the bare name
    # was ambiguous and the push failed.
    def setup(r: Repo) -> None:
        r.branch("v2.0", "main", "c1")
        r.git("push", "-q", "origin", "refs/heads/v2.0:refs/heads/v2.0")
        r.git("tag", "v2.0", "refs/heads/main")
        r.git("push", "-q", "origin", "refs/tags/v2.0")
        r.git("checkout", "-q", "main")

    go, py = both(tmp_path, setup, ["nuke", "v2.0"], stdin="y\n")
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        assert r.git("rev-parse", "--verify", "-q", "refs/heads/v2.0", cwd=r.origin, check=False) == ""
        assert r.git("rev-parse", "--verify", "-q", "refs/tags/v2.0", cwd=r.origin, check=False)


def test_view_and_drift_compare_against_the_branch_not_a_tag(tmp_path):
    # A tag named like the trunk was used instead of the branch: git resolves
    # a bare name to a tag first.
    def setup(r: Repo) -> None:
        r.git("tag", "main", "HEAD")
        r.commit("m2")
        r.commit("m3")
        r.branch("A", "main", "a1")
        r.stack({"A": "main"})

    for args in (["drift"], ["context"]):
        go, py = both(tmp_path / args[0], setup, args)
        for res in (go, py):
            assert "0 behind" in res.out or "No divergence" in res.out, res.out
            assert "2 behind" not in res.out and "3 ahead" not in res.out, res.out


@pytest.mark.parametrize("metadata", [{"main_branch": ""}, {}, {"main_branch": None}], ids=["empty", "missing", "null"])
@pytest.mark.parametrize("args, shown", [(["view"], "vs master:"), (["init"], "Trunk: master")])
def test_a_trunk_left_out_of_stack_json_is_the_head_branch(tmp_path, metadata, args, shown):
    # Go took the head branch for an empty or missing main_branch; Python
    # took "" (no comparison in gx view, an empty trunk in gx init) or "main".
    def setup(r: Repo) -> None:
        r.git("branch", "-m", "main", "master")
        r.branch("feature", "master", "f1")
        d = r.work / ".git" / "gx"
        d.mkdir(parents=True, exist_ok=True)
        (d / "stack.json").write_text(json.dumps({"branches": {}, "metadata": metadata}))

    go, py = both(tmp_path, setup, args, with_origin=False)
    for res in (go, py):
        assert res.code == 0 and shown in res.out, res.out


def _trunk_without_main(r: Repo) -> None:
    r.git("branch", "-m", "main", "trunk")
    r.git("checkout", "-q", "-b", "feature")
    r.commit("f1")


@pytest.mark.parametrize("args, code, shown", [
    (["context"], 0, "Branch:"),
    (["view"], 0, "is not part of a stack"),
    (["parent"], 1, None),
    (["drift"], 1, "Branch 'main' does not exist."),
    (["handoff"], 1, "Branch 'main' does not exist."),
    (["conflicts"], 1, "Branch 'main' does not exist."),
])
def test_commands_when_the_fallback_trunk_does_not_exist(tmp_path, args, code, shown):
    # With no main, master, develop or origin/HEAD the trunk falls back to
    # "main". Go's context printed "vs main: 0 ahead, 0 behind", and so did
    # view in both; drift said there was no common ancestor, handoff that
    # there were no changes, and parent printed "main".
    go, py = both(tmp_path, _trunk_without_main, args, with_origin=False)
    for res in (go, py):
        assert "vs main" not in res.out and "No changes" not in res.out, res.out
        assert "No common ancestor" not in res.out, res.out
        assert res.code == code, res.out
        if shown:
            assert shown in res.out, res.out
        else:
            assert res.out == "", res.out


def test_sync_with_locked_index_changes_nothing(tmp_path):
    """Another git process holds the index: sync stops without touching anything."""
    def setup(r: Repo) -> None:
        linear_stack(r)
        (r.work / ".git" / "index.lock").write_text("")

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    assert go.code != 0
    for res in (go, py):
        assert "rebase --continue" not in res.out
        assert res.repo.subjects("B", "main~1") == ["b1", "a1"]


def test_sync_when_pre_rebase_hook_refuses(tmp_path):
    """git refuses to start the rebase; gx must not print conflict-resolution steps."""
    def setup(r: Repo) -> None:
        linear_stack(r)
        hook = r.work / ".git" / "hooks" / "pre-rebase"
        hook.write_text("#!/bin/sh\necho 'rebasing is blocked here' >&2\nexit 1\n")
        hook.chmod(0o755)

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    assert go.code != 0
    for res in (go, py):
        assert "rebase --continue" not in res.out
        assert "Nothing was changed" in res.out
        assert "rebasing is blocked here" in res.out
        assert res.repo.subjects("B", "main~1") == ["b1", "a1"]


@pytest.mark.parametrize("args", [["nuke", "--orphans", "--dry-run"], ["nuke"], ["sweep", "--dry-run"]])
def test_argument_handling(tmp_path, args):
    def setup(r: Repo) -> None:
        r.branch("merged", "main")
        r.git("checkout", "-q", "main")

    both(tmp_path, setup, args)


# ---------------------------------------------------------------------------
# stacks whose history no longer matches the metadata
# ---------------------------------------------------------------------------

def _squash_merge_parent(r: Repo) -> None:
    """main -> A (a1, a2) -> B (b1); A then lands on main as one squashed commit."""
    r.branch("A", "main", "a1", "a2")
    r.branch("B", "A", "b1")
    r.stack({"A": "main", "B": "A"})
    r.push("A", "B")
    r.git("checkout", "-q", "main")
    r.git("merge", "-q", "--squash", "A")
    r.git("commit", "-q", "-m", "A (squashed)")
    r.push("main")


def test_sync_after_nuking_a_squash_merged_parent(tmp_path):
    """nuke re-parents B onto main; sync must drop A's commits, which already landed."""
    def setup(r: Repo) -> None:
        _squash_merge_parent(r)
        r.a_tip = r.git("rev-parse", "A")  # type: ignore[attr-defined]

    go, py = both(tmp_path, setup, ["nuke", "A", "--yes"], stdin="y\n")
    assert go.code == 0, go.out
    assert go.snap["stack"]["B"] == {
        "parent": "main", "parent_head": go.repo.a_tip, "landed_parent": "A"}  # type: ignore[attr-defined]
    go, py = again(go, py, ["sync"], before=lambda r: r.git("checkout", "-q", "B"))
    assert go.code == 0, go.out
    for res in (go, py):
        assert res.repo.subjects("B", "main") == ["b1"]
        assert res.repo.subjects("main") == ["A (squashed)", "base"]


def _nuke_a(go: Result, py: Result) -> tuple[Result, Result]:
    go, py = again(go, py, ["nuke", "A", "--yes"], "y\n", before=lambda r: r.git("checkout", "-q", "main"))
    assert go.code == 0, go.out
    return go, py


@pytest.mark.parametrize("pulled", [True, False], ids=["pulled", "not-pulled"])
def test_retarget_after_nuking_a_squash_merged_parent(tmp_path, pulled):
    """nuke moved B onto main already; retarget must still drop A's commits."""
    def setup(r: Repo) -> None:
        _squash_merge_parent(r)
        if not pulled:
            r.git("reset", "-q", "--hard", "HEAD~1")

    go, py = _nuke_a(*both(tmp_path, setup, ["parent"]))
    assert go.snap["stack"]["B"]["landed_parent"] == "A"
    go, py = again(go, py, ["retarget", "B", "main"], "y\n")
    for res in (go, py):
        assert res.code == 0 and "Nothing to do" not in res.out, res.out
        assert res.repo.subjects("B", "origin/main") == ["b1"]
        assert res.repo.git("rev-parse", "B") == res.repo.git("rev-parse", "B", cwd=res.repo.origin)
        assert "landed_parent" not in res.snap["stack"]["B"]
    go, py = again(go, py, ["retarget", "B", "main"], "y\n")
    assert "Nothing to do" in go.out and "Nothing to do" in py.out


def test_retarget_after_nuking_a_merged_parent_finishes_after_a_conflict(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.branch("B", "A")
        r.commit("b1", "shared.txt", "from B\n")
        r.stack({"A": "main", "B": "A"})
        r.push("A", "B")
        r.git("checkout", "-q", "main")
        r.git("merge", "-q", "--squash", "A")
        r.git("commit", "-q", "-m", "A (squashed)")
        r.commit("m2", "shared.txt", "from main\n")
        r.push("main")

    go, py = _nuke_a(*both(tmp_path, setup, ["parent"]))
    go, py = again(go, py, ["retarget", "B", "main"], "y\n")
    for res in (go, py):
        sha = res.repo.git("rev-parse", "--short=7", "REBASE_HEAD")
        assert res.code == 1 and f"Stopped at commit: {sha} b1" in res.out, res.out
    go, py = again(go, py, ["retarget", "B", "main"], "y\n", before=_resolve)
    for res in (go, py):
        assert "Nothing to do" not in res.out, res.out
        assert "landed_parent" not in res.snap["stack"]["B"]
    _has_commits(go, py, "B", ["b1"])


def _keeps_a(go: Result, py: Result, target: str) -> None:
    for res in (go, py):
        r = res.repo
        assert res.code == 0 and "Nothing to do" in res.out, res.out
        assert f"origin/{target} doesn't have the commits of A, so B keeps them" in " ".join(res.out.split()), res.out
        assert r.git("show", "B:a1.txt") and r.git("show", "B:a1.txt", cwd=r.origin)


def test_retarget_keeps_the_commits_of_a_parent_merged_into_an_unpushed_main(tmp_path):
    # A is only in the local main. origin/main is the base, so B lost A's work.
    def setup(r: Repo) -> None:
        _squash_merge_parent(r)
        r.git("push", "-q", "--force", "origin", "main~1:refs/heads/main")

    go, py = _nuke_a(*both(tmp_path, setup, ["parent"]))
    go, py = again(go, py, ["retarget", "B", "main"], "y\n")
    _keeps_a(go, py, "main")
    go, py = again(go, py, ["retarget", "B", "main"], "y\n", before=lambda r: r.git("push", "-q", "origin", "main"))
    _has_commits(go, py, "B", ["b1"])


def test_retarget_checks_for_the_merged_parent_after_fetching(tmp_path):
    # A was merged into P on the remote, and P was then reset there. Only the
    # fetch in gx retarget shows that, and B is the last branch with a1.
    def setup(r: Repo) -> None:
        r.branch("P", "main", "p1")
        r.branch("A", "P", "a1")
        r.branch("B", "A", "b1")
        r.stack({"P": "main", "A": "P", "B": "A"})
        r.push("P", "A", "B")
        r.git("checkout", "-q", "--detach", "P")
        r.git("merge", "-q", "--squash", "A")
        r.git("commit", "-q", "-m", "A (squashed)")
        r.git("push", "-q", "origin", "HEAD:refs/heads/P")
        r.git("fetch", "-q", "origin")

    go, py = _nuke_a(*both(tmp_path, setup, ["parent"]))
    assert go.snap["stack"]["B"]["landed_parent"] == "A"

    def reset_remote(r: Repo) -> None:
        r.git("update-ref", "refs/heads/P", "refs/heads/P~1", cwd=r.origin)

    go, py = again(go, py, ["retarget", "B", "P"], "y\n", before=reset_remote)
    _keeps_a(go, py, "P")


def test_nuking_a_merged_stack_by_pattern_removes_parents_first(tmp_path):
    # feat/a sorts before its parent feat/z, so a1 counted as not merged.
    def setup(r: Repo) -> None:
        r.branch("feat/z", "main", "z1")
        r.branch("feat/a", "feat/z", "a1")
        r.branch("B", "feat/a", "b1")
        r.stack({"feat/z": "main", "feat/a": "feat/z", "B": "feat/a"})
        r.push("feat/z", "feat/a", "B")
        r.git("checkout", "-q", "main")
        for b in ("feat/z", "feat/a"):
            r.git("merge", "-q", "--squash", b)
            r.git("commit", "-q", "-m", f"{b} (squashed)")
        r.commit("later", "a1.txt", "changed later\n")
        r.push("main")

    go, py = both(tmp_path, setup, ["nuke", "feat/*", "--yes"], "y\n")
    assert go.code == 0 and go.snap["stack"]["B"]["landed_parent"] == "feat/a", go.out
    go, py = again(go, py, ["retarget", "B", "main"], "y\n")
    _has_commits(go, py, "B", ["b1"])


@pytest.mark.parametrize("value", [123, True, False, [], ["A"]])
def test_landed_parent_of_a_wrong_type_is_refused(tmp_path, value):
    def setup(r: Repo) -> None:
        _retarget_stack(r)
        path = r.work / ".git" / "gx" / "stack.json"
        data = json.loads(path.read_text())
        data["branches"]["B"]["landed_parent"] = value
        path.write_text(json.dumps(data))

    go, py = both(tmp_path, setup, ["retarget", "B", "main"], "y\n")
    assert go.code == 1 and py.code == 1


def test_sync_clears_the_landed_parent(tmp_path):
    go, py = _nuke_a(*both(tmp_path, _squash_merge_parent, ["parent"]))
    go, py = again(go, py, ["sync"], before=lambda r: r.git("checkout", "-q", "B"))
    assert go.code == 0 and "landed_parent" not in go.snap["stack"]["B"], go.out
    go, py = again(go, py, ["retarget", "B", "main"], "y\n")
    assert "Nothing to do" in go.out and "Nothing to do" in py.out


def test_retarget_after_a_whole_merged_stack_was_deleted(tmp_path):
    # Z is below A. Cleaning up A first compared its commits with the missing Z.
    def setup(r: Repo) -> None:
        r.branch("Z", "main", "z1")
        r.branch("A", "Z", "a1")
        r.branch("B", "A", "b1")
        r.stack({"Z": "main", "A": "Z", "B": "A"})
        r.push("Z", "A", "B")
        r.git("checkout", "-q", "main")
        for b in ("Z", "A"):
            r.git("merge", "-q", "--squash", b)
            r.git("commit", "-q", "-m", f"{b} (squashed)")
        r.push("main")

    go, py = both(tmp_path, setup, ["sweep", "--yes"], "y\ny\ny\n")
    assert go.code == 0, go.out
    assert go.snap["stack"]["B"]["parent"] == "main" and go.snap["stack"]["B"]["landed_parent"] == "A"
    go, py = again(go, py, ["retarget", "B", "main"], "y\n")
    _has_commits(go, py, "B", ["b1"])


@pytest.mark.parametrize("merge", [True, False], ids=["merge", "linear"])
def test_retarget_onto_the_trunk_it_is_stacked_on_changes_nothing(tmp_path, merge):
    # main moved on. Retarget rebased B, which flattened its merge and lost
    # what only the merge commit had, and force-pushed that.
    def setup(r: Repo) -> None:
        r.branch("B", "main", "b1")
        r.stack({"B": "main"})
        r.git("checkout", "-q", "main")
        r.commit("m2")
        r.push("main")
        r.git("checkout", "-q", "B")
        if merge:
            r.git("merge", "-q", "--no-ff", "--no-commit", "main")
            r.write("glue.txt", "glue\n")
            r.git("add", "glue.txt")
            r.git("commit", "-q", "-m", "merge main")
        r.push("B")
        r.git("checkout", "-q", "main")
        r.commit("m3")
        r.push("main")
        r.b_tip = r.git("rev-parse", "B")  # type: ignore[attr-defined]

    go, py = both(tmp_path, setup, ["retarget", "B", "main"], "y\n")
    for res in (go, py):
        assert "Nothing to do" in res.out, res.out
        assert res.repo.git("rev-parse", "B") == res.repo.b_tip  # type: ignore[attr-defined]


def test_retarget_keeps_merges_when_the_branch_is_on_the_target_already(tmp_path):
    # A is merged and B has merged main since: there is nothing to rebase.
    def setup(r: Repo) -> None:
        _retarget_stack(r)
        r.git("checkout", "-q", "main")
        r.git("merge", "-q", "--no-ff", "-m", "merge A", "A")
        r.push("main")
        r.git("checkout", "-q", "B")
        r.git("merge", "-q", "--no-ff", "--no-commit", "main")
        r.write("glue.txt", "glue\n")
        r.git("add", "glue.txt")
        r.git("commit", "-q", "-m", "merge main")

    go, py = both(tmp_path, setup, ["retarget", "B", "main"], "y\n")
    assert go.snap["stack"]["B"]["parent"] == "main"
    _has_commits(go, py, "B", ["merge main", "b1"])
    for res in (go, py):
        assert res.repo.git("show", "B:glue.txt") == "glue"


def test_nuking_an_unmerged_parent_keeps_its_commits_in_the_child(tmp_path):
    """Deleting A without merging it must not make the next sync drop A's work from B."""
    def setup(r: Repo) -> None:
        linear_stack(r)
        r.git("checkout", "-q", "main")

    go, py = both(tmp_path, setup, ["nuke", "A", "--yes"], stdin="y\n")
    assert go.code == 0, go.out
    go, py = again(go, py, ["sync"], before=lambda r: r.git("checkout", "-q", "B"))
    assert go.code == 0, go.out
    for res in (go, py):
        assert res.repo.subjects("B", "main") == ["b1", "a1"]


def _split_by_reset(r: Repo) -> None:
    r.branch("X", "A")
    r.git("checkout", "-q", "A")
    r.git("reset", "-q", "--hard", "HEAD~1")


def _split_by_rename(r: Repo) -> None:
    r.git("checkout", "-q", "--detach")
    r.git("branch", "-m", "A", "X")
    r.git("branch", "A", "X~1")


def _split_by_recreating(r: Repo) -> None:
    r.branch("X", "A")
    r.git("branch", "-q", "-D", "A")
    r.git("branch", "A", "X~1")


def _split_without_a_reflog(r: Repo) -> None:
    r.git("config", "core.logAllRefUpdates", "false")
    _split_by_reset(r)


def _split_and_expire_the_reflog(r: Repo) -> None:
    _split_by_reset(r)
    r.git("reflog", "expire", "--expire=now", "--all")


@pytest.mark.parametrize("extra", [["x1"], []], ids=["more", "only-a2"])
@pytest.mark.parametrize("then", ["sync", "retarget"])
@pytest.mark.parametrize("split", [
    _split_by_reset, _split_by_rename, _split_by_recreating, _split_without_a_reflog, _split_and_expire_the_reflog,
], ids=["reset", "rename", "recreate", "no-reflog", "expired-reflog"])
def test_retarget_onto_a_parent_shortened_but_not_pushed(tmp_path, split, then, extra):
    # a2 was moved from A to X. origin/A still had it, gx recorded that as X's
    # parent_head, and the next sync or retarget dropped a2 from X.
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1", "a2")
        r.stack({"A": "main"})
        r.push("A")
        split(r)
        r.git("checkout", "-q", "X")
        for c in extra:
            r.commit(c)

    go, py = both(tmp_path, setup, ["retarget", "X", "A"], "y\n")
    for res in (go, py):
        assert res.code == 0, res.out
        assert res.snap["stack"]["X"]["parent_head"] == res.repo.git("rev-parse", "A"), res.out
        assert res.repo.subjects("X", "main") == [*extra, "a2", "a1"], res.out

    if then == "sync":
        def move_main(r: Repo) -> None:
            r.git("push", "-q", "--force", "origin", "A")
            r.git("checkout", "-q", "main")
            r.commit("m2")
            r.push("main")
        go, py = again(go, py, ["sync", "--no-fetch", "main", "A", "X"], before=move_main)
        _has_commits(go, py, "X", [*extra, "a2", "a1"])
    go, py = again(go, py, ["retarget", "X", "main"], "y\n")
    _has_commits(go, py, "X", [*extra, "a2"])


@pytest.mark.parametrize("reset", [False, True], ids=["behind", "once-reset"])
def test_retarget_onto_a_stale_parent_uses_the_remote(tmp_path, reset):
    # With main reset once, its reflog had commits only the remote has now, and
    # X never got the newer ones of origin/main.
    def behind(r: Repo) -> None:
        if reset:
            r.commit("m2")
            r.push("main")
            r.git("reset", "-q", "--hard", "HEAD~1")
        r.branch("X", "main", "x1")
        other = r.base / "other"
        r.git("clone", "-q", str(r.origin), str(other), cwd=r.base)
        r.git("commit", "-q", "--allow-empty", "-m", "upstream", cwd=other)
        r.git("push", "-q", "origin", "main", cwd=other)

    go, py = both(tmp_path, behind, ["retarget", "X", "main"], "y\n")
    for res in (go, py):
        assert res.code == 0 and "origin/main" in res.out, res.out
        assert res.repo.subjects("X", "main") == ["x1", "upstream", *(["m2"] if reset else [])], res.out


def test_retarget_onto_a_parent_with_unpushed_commits(tmp_path):
    # The branch goes onto origin/<target>; the next sync puts it on the local
    # one, and neither branch loses a commit.
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.push("A")
        r.commit("a2")
        r.stack({"A": "main"})
        r.branch("X", "main", "x1")

    go, py = both(tmp_path, setup, ["retarget", "X", "A"], "y\n")
    _has_commits(go, py, "X", ["x1", "a1"])
    go, py = again(go, py, ["sync", "--no-fetch", "main", "A", "X"])
    _has_commits(go, py, "X", ["x1", "a2", "a1"])


def test_retarget_with_nothing_to_do(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.stack({"A": "main"})

    go, _ = both(tmp_path, setup, ["retarget", "A", "main"], stdin="y\n")
    assert go.code == 0
    assert "Nothing to do" in go.out


def test_sync_dry_run_reports_the_strategy_it_will_use(tmp_path):
    go, py = both(tmp_path, sibling_stack, ["sync", "--dry-run"])
    for res in (go, py):
        assert "will use --onto strategy (the stack has siblings)" in res.out
        assert "will use --update-refs" not in res.out
    go, py = both(tmp_path / "linear", linear_stack, ["sync", "--dry-run"])
    for res in (go, py):
        assert "will use --update-refs strategy" in res.out


@pytest.mark.parametrize("strategy", ["update-refs", "onto"])
def test_sync_from_a_middle_branch_moves_every_branch(tmp_path, strategy):
    """git rebase --update-refs never moves a checked-out branch, so starting from B left B behind."""
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.branch("B", "A", "b1")
        r.branch("C", "B", "c1")
        r.stack({"A": "main", "B": "A", "C": "B"})
        r.push("A", "B", "C")
        r.git("checkout", "-q", "main")
        r.commit("m2")
        r.push("main")
        if strategy == "onto":
            r.git("branch", "other", "B")
        r.git("checkout", "-q", "B")

    go, _ = both(tmp_path, setup, ["sync"])
    assert go.code == 0, go.out
    assert f"using --{strategy}" in go.out
    r = go.repo
    assert r.subjects("C", "main") == ["c1", "b1", "a1"]
    assert go.snap["head"] == "refs/heads/B"
    for b in ("A", "B", "C"):
        assert r.git("rev-parse", b) == r.git("rev-parse", b, cwd=r.origin)

def test_sync_after_new_commit_on_parent_keeps_it(tmp_path):
    """A gained a commit after B was stacked: --update-refs would reset A to the old one."""
    def setup(r: Repo) -> None:
        linear_stack(r)
        r.git("checkout", "-q", "A")
        r.commit("a2")
        r.git("checkout", "-q", "B")

    go, _ = both(tmp_path, setup, ["sync"])
    assert go.code == 0, go.out
    r = go.repo
    assert r.subjects("A", "main") == ["a2", "a1"]
    assert r.subjects("B", "main") == ["b1", "a2", "a1"]


def test_sync_after_amending_the_parent(tmp_path):
    """B must end up on the amended A, without the pre-amend commit."""
    def setup(r: Repo) -> None:
        linear_stack(r)
        r.git("checkout", "-q", "A")
        r.git("commit", "-q", "--amend", "-m", "a1 (amended)")
        r.git("checkout", "-q", "B")

    go, _ = both(tmp_path, setup, ["sync"])
    assert go.code == 0, go.out
    assert go.repo.subjects("B", "main") == ["b1", "a1 (amended)"]


def test_sync_after_retargeting_the_parent(tmp_path):
    """A moved to another base by hand; B follows it with only its own commit."""
    def setup(r: Repo) -> None:
        r.branch("X", "main", "x1")
        r.branch("A", "main", "a1")
        r.branch("B", "A", "b1")
        r.stack({"X": "main", "A": "X", "B": "A"})
        r.git("checkout", "-q", "A")
        r.git("rebase", "-q", "X")
        r.push("X", "A", "B")
        r.git("checkout", "-q", "B")

    go, _ = both(tmp_path, setup, ["sync"])
    assert go.code == 0, go.out
    assert go.repo.subjects("B", "main") == ["b1", "a1", "x1"]


def test_sync_refuses_branch_checked_out_in_another_worktree(tmp_path):
    def setup(r: Repo) -> None:
        linear_stack(r)
        r.git("checkout", "-q", "A")
        r.git("worktree", "add", "-q", str(r.base / "wt"), "B")

    go, py = both(tmp_path, setup, ["sync"])
    for res in (go, py):
        assert res.code == 1, res.out
        assert "checked out in another worktree" in res.out
        assert res.repo.subjects("B", "main~1") == ["b1", "a1"]


def test_sync_leaves_other_branches_pointing_into_the_stack_alone(tmp_path):
    def setup(r: Repo) -> None:
        linear_stack(r)
        r.git("branch", "backup", "A")

    go, _ = both(tmp_path, setup, ["sync"])
    assert go.code == 0, go.out
    r = go.repo
    assert r.git("rev-parse", "backup") == r.git("rev-parse", "A@{1}")
    assert "points into the stack" in go.out


def test_sync_ignores_rebase_update_refs_config(tmp_path):
    def setup(r: Repo) -> None:
        sibling_stack(r)
        r.git("branch", "backup", "B")
        r.git("config", "rebase.updateRefs", "true")

    go, _ = both(tmp_path, setup, ["sync"])
    assert go.code == 0, go.out
    assert go.repo.git("rev-parse", "backup") == go.repo.git("rev-parse", "B@{1}")


# ---------------------------------------------------------------------------
# sync conflicts and --continue
# ---------------------------------------------------------------------------

def _conflicting_sibling_stack(r: Repo) -> None:
    """main -> A -> {B, C}; B conflicts with a new commit on main."""
    r.branch("A", "main", "a1")
    r.branch("B", "A")
    r.commit("b1", "shared.txt", "from B\n")
    r.branch("C", "A", "c1")
    r.stack({"A": "main", "B": "A", "C": "A"})
    r.push("A", "B", "C")
    r.git("checkout", "-q", "main")
    r.commit("m2", "shared.txt", "from main\n")
    r.push("main")
    r.git("checkout", "-q", "C")


def _resolve(r: Repo) -> None:
    r.write("shared.txt", "resolved\n")
    r.git("add", "shared.txt")
    r.git("-c", "core.editor=true", "rebase", "--continue")


def test_sync_continue_after_conflict_keeps_siblings_apart(tmp_path):
    go, py = both(tmp_path, _conflicting_sibling_stack, ["sync", "main", "A", "B", "C"])
    for res in (go, py):
        assert res.code == 1, res.out
        assert "gx sync --continue" in res.out
        assert "gx sync B C" not in res.out
        r = res.repo
        assert res.snap["in_progress"] == ["rebase-merge"]
        # A was finished before the conflict: recorded and pushed.
        assert r.git("rev-parse", "A") == r.git("rev-parse", "A", cwd=r.origin)
        assert res.snap["stack"]["B"]["parent_head"] != r.git("rev-parse", "A")
    go, py = again(go, py, ["sync", "--continue"], before=_resolve)
    for res in (go, py):
        assert res.code == 0, res.out
        r = res.repo
        assert r.subjects("B", "main") == ["b1", "a1"]
        assert r.subjects("C", "main") == ["c1", "a1"]
        for b in ("A", "B", "C"):
            assert r.git("rev-parse", b) == r.git("rev-parse", b, cwd=r.origin)
        assert res.snap["head"] == "refs/heads/C"
        assert res.snap["sync_state"] is None


def _two_conflict_stack(r: Repo) -> None:
    r.branch("A", "main", "a1")
    # A branch pointing into the stack makes sync rebase branch by branch, so
    # it stops once per conflicting branch.
    r.git("branch", "marker")
    r.branch("B", "A")
    r.commit("b1", "cf1.txt", "from B\n")
    r.branch("C", "B")
    r.commit("c1", "cf2.txt", "from C\n")
    r.branch("other", "main", "o1")
    r.stack({"A": "main", "B": "A", "C": "B", "other": "main"})
    r.push("A", "B", "C", "other")
    r.git("checkout", "-q", "main")
    r.commit("m2", "cf1.txt", "from main 1\n")
    r.commit("m3", "cf2.txt", "from main 2\n")
    r.push("main")
    r.git("checkout", "-q", "A")


def test_sync_continue_does_not_push_a_finished_branch_again(tmp_path):
    # A was pushed when the sync first stopped. Stopping again pushed it a
    # second time with the pre-sync lease, which fails (or overwrites) once
    # someone else has pushed to A in between.
    def resolve_and_collaborate(r: Repo) -> None:
        r.write("cf1.txt", "resolved B\n")
        r.git("add", "cf1.txt")
        r.git("-c", "core.editor=true", "rebase", "--continue")
        other = r.base / "other"
        r.git("clone", "-q", str(r.origin), str(other), cwd=r.base)
        r.git("checkout", "-q", "A", cwd=other)
        (other / "collab.txt").write_text("collab\n")
        r.git("add", "collab.txt", cwd=other)
        r.git("commit", "-q", "-m", "collab", cwd=other)
        r.git("push", "-q", "origin", "A", cwd=other)

    go, py = both(tmp_path, _two_conflict_stack, ["sync", "--no-fetch"])
    for res in (go, py):
        assert res.code != 0
        assert res.repo.git("rev-parse", "A") == res.repo.git("rev-parse", "A", cwd=res.repo.origin)
    go, py = again(go, py, ["sync", "--continue"], before=resolve_and_collaborate)
    for res in (go, py):
        r = res.repo
        assert res.code != 0
        assert "Pushed B" in res.out, res.out
        assert "Pushed A" not in res.out and "push A" not in res.out, res.out
        assert r.subjects("A", "main") == ["a1"]
        assert "collab" in r.git("log", "--format=%s", "A", cwd=r.origin)


def test_sync_continue_refuses_when_the_root_moved(tmp_path):
    # The finished branches sit on the root as it was when the sync stopped.
    def setup(r: Repo) -> None:
        r.branch("A", "main")
        r.commit("a1", "cf.txt", "from A\n")
        r.branch("B", "A", "b1")
        r.stack({"A": "main", "B": "A"})
        r.push("A", "B")
        r.git("checkout", "-q", "main")
        r.commit("m2", "cf.txt", "from main\n")
        r.push("main")
        r.git("checkout", "-q", "A")

    def resolve_and_amend_main(r: Repo) -> None:
        r.write("cf.txt", "resolved\n")
        r.git("add", "cf.txt")
        r.git("-c", "core.editor=true", "rebase", "--continue")
        r.git("checkout", "-q", "main")
        r.write("extra.txt", "extra\n")
        r.git("add", "extra.txt")
        r.git("commit", "-q", "--amend", "-m", "m2-amended")
        r.git("checkout", "-q", "A")

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    go, py = again(go, py, ["sync", "--continue"], before=resolve_and_amend_main)
    for res in (go, py):
        r = res.repo
        assert res.code != 0
        assert "main changed since the sync stopped" in res.out, res.out
        assert r.git("rev-parse", "B", cwd=r.origin) == r.git("rev-parse", "refs/remotes/origin/B")


def _stopped_on_a(r: Repo) -> None:
    """main -> A -> B, synced branch by branch (marker points into A); A conflicts with main."""
    r.branch("A", "main")
    r.commit("a1", "cf.txt", "from A\n")
    r.git("branch", "marker")
    r.branch("B", "A", "b1")
    r.stack({"A": "main", "B": "A"})
    r.push("A", "B")
    r.git("checkout", "-q", "main")
    r.commit("m2", "cf.txt", "from main\n")
    r.push("main")
    r.git("checkout", "-q", "A")


def _resolve_and_commit_more(r: Repo) -> None:
    r.write("cf.txt", "resolved\n")
    r.git("add", "cf.txt")
    r.git("-c", "core.editor=true", "rebase", "--continue")
    r.commit("a2-after-stop")


def test_sync_continue_keeps_the_resolution_and_later_commits(tmp_path):
    # The resolved A had one more commit than before the sync, so --continue
    # rebased it again, failed its check and reset A to its pre-sync commit:
    # the resolution and the new commit were gone.
    go, py = both(tmp_path, _stopped_on_a, ["sync", "--no-fetch"])
    go, py = again(go, py, ["sync", "--continue"], before=_resolve_and_commit_more)
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        assert r.subjects("A", "main") == ["a2-after-stop", "a1"], res.out
        assert r.git("show", "A:cf.txt") == "resolved"
        assert r.subjects("B", "main") == ["b1", "a2-after-stop", "a1"], res.out
        for b in ("A", "B"):
            assert r.git("rev-parse", b) == r.git("rev-parse", b, cwd=r.origin)
        assert res.snap["sync_state"] is None


def test_sync_continue_refuses_a_stopped_branch_changed_another_way(tmp_path):
    # The rebase was aborted and A got a new commit: the saved plan no longer
    # describes A, and nothing may be rebased, reset or pushed.
    def abort_and_commit(r: Repo) -> None:
        r.git("rebase", "--abort")
        r.commit("a2-after-abort")

    go, py = both(tmp_path, _stopped_on_a, ["sync", "--no-fetch"])
    go, py = again(go, py, ["sync", "--continue"], before=abort_and_commit)
    for res in (go, py):
        r = res.repo
        assert res.code != 0, res.out
        assert "A changed since the sync stopped" in res.out, res.out
        assert r.subjects("A", "main~1") == ["a2-after-abort", "a1"]
        assert r.git("rev-parse", "A", cwd=r.origin) == r.git("rev-parse", "A~1")
        assert res.snap["sync_state"] is not None


def test_sync_continue_dry_run_changes_nothing(tmp_path):
    def resolve(r: Repo) -> None:
        r.write("cf.txt", "resolved\n")
        r.git("add", "cf.txt")
        r.git("-c", "core.editor=true", "rebase", "--continue")

    go, py = both(tmp_path, _stopped_on_a, ["sync", "--no-fetch"])
    for res in (go, py):
        resolve(res.repo)
    snaps = {res.repo.work: res.repo.snapshot() for res in (go, py)}
    go, py = again(go, py, ["sync", "--continue", "--dry-run"])
    for res in (go, py):
        assert res.code == 0, res.out
        assert "DRY RUN" in res.out and "Rebase B onto A" in res.out, res.out
        assert "Push A, B with" in res.out, res.out
        assert res.snap == snaps[res.repo.work], res.out
    # The real --continue still works afterwards.
    go, py = again(go, py, ["sync", "--continue"])
    for res in (go, py):
        assert res.code == 0, res.out
        assert res.snap["sync_state"] is None


@pytest.mark.parametrize("drop", ["old_heads", "fork_points"])
def test_sync_continue_refuses_incomplete_state(tmp_path, drop):
    # Python crashed with a KeyError when old_heads lacked a branch.
    def damage(r: Repo) -> None:
        r.git("rebase", "--abort")
        path = r.work / ".git" / "gx" / "sync_state.json"
        data = json.loads(path.read_text())
        del data[drop]["B"]
        path.write_text(json.dumps(data))

    go, py = both(tmp_path, _stopped_on_a, ["sync", "--no-fetch"])
    go, py = again(go, py, ["sync", "--continue"], before=damage)
    for res in (go, py):
        assert res.code == 1, res.out
        assert "can't read" in res.out and "Traceback" not in res.out, res.out
        assert res.snap["in_progress"] == []


def test_sync_rerun_after_conflict_also_works(tmp_path):
    go, py = both(tmp_path, _conflicting_sibling_stack, ["sync", "main", "A", "B", "C"])
    go, py = again(go, py, ["sync", "--no-fetch", "main", "A", "B", "C"],
                    before=lambda r: (_resolve(r), r.git("checkout", "-q", "C")))
    for res in (go, py):
        assert res.code == 0, res.out
        assert res.repo.subjects("C", "main") == ["c1", "a1"]
        assert res.repo.subjects("B", "main") == ["b1", "a1"]


def test_sync_continue_while_rebase_is_unfinished_or_after_abort(tmp_path):
    go, py = both(tmp_path, _conflicting_sibling_stack, ["sync", "main", "A", "B", "C"])
    go, py = again(go, py, ["sync", "--continue"])
    assert go.code == 1 and "still in progress" in go.out
    go, py = again(go, py, ["sync", "--continue"], before=lambda r: r.git("rebase", "--abort"))
    for res in (go, py):
        assert res.code == 1, res.out
        assert res.snap["in_progress"] == ["rebase-merge"]


def test_sync_continue_without_a_stopped_sync(tmp_path):
    go, _ = both(tmp_path, linear_stack, ["sync", "--continue"])
    assert go.code == 1


# ---------------------------------------------------------------------------
# what sync --continue accepts (see continueSync / _continue_sync)
# ---------------------------------------------------------------------------

def _pushed_parent_then_conflict(r: Repo) -> None:
    """main -> A -> {B, C}: A is rebased and pushed, then B conflicts with main."""
    r.branch("A", "main", "a")
    r.branch("B", "A")
    r.commit("b", "b.txt", "from B\n")
    r.branch("C", "A", "c")
    r.stack({"A": "main", "B": "A", "C": "A"})
    r.push("A", "B", "C")
    r.git("checkout", "-q", "main")
    r.commit("m2", "b.txt", "from main\n")
    r.push("main")
    r.git("checkout", "-q", "B")


def _amend_pushed_parent(r: Repo) -> None:
    # B's rebase now applies cleanly onto the amended A.
    r.git("rebase", "--abort")
    r.git("checkout", "-q", "A")
    r.write("b.txt", "from B\n")
    r.git("add", "b.txt")
    r.git("commit", "-q", "--amend", "-m", "a amended")


def _resolve_and_reset_pushed_parent(r: Repo) -> None:
    r.write("b.txt", "resolved\n")
    r.git("add", "b.txt")
    r.git("-c", "core.editor=true", "rebase", "--continue")
    r.git("branch", "-f", "A", "main")


@pytest.mark.parametrize("change", [_amend_pushed_parent, _resolve_and_reset_pushed_parent])
def test_sync_continue_refuses_a_pushed_branch_that_changed(tmp_path, change):
    # A was pushed when the sync stopped; amending A or resetting it to main
    # afterwards still passed the checks, so --continue force-pushed B and C
    # onto a commit that was never pushed and left origin/A behind.
    go, py = both(tmp_path, _pushed_parent_then_conflict, ["sync", "main", "A", "B", "C"])
    for res in (go, py):
        assert "Pushed A" in res.out and res.snap["sync_state"]["pushed"] == ["A"], res.out
    go, py = again(go, py, ["sync", "--continue"], before=change)
    for res in (go, py):
        r = res.repo
        assert res.code == 1, res.out
        out = " ".join(res.out.split())
        assert "A changed since the sync pushed it" in out, res.out
        pushed = res.snap["sync_state"]["leases"]["A"]
        assert f"git branch -f -- A {pushed}" in out, res.out
        assert r.git("rev-parse", "A", cwd=r.origin) == pushed
        for b in ("B", "C"):
            assert r.git("rev-parse", b, cwd=r.origin) == r.git("rev-parse", f"refs/remotes/origin/{b}")
        assert res.snap["sync_state"] is not None
    # Putting A back lets the sync finish.
    go, py = again(go, py, ["sync", "--continue"],
                   before=lambda r: r.git("branch", "-f", "A", r.snapshot()["sync_state"]["leases"]["A"])
                   if r.git("symbolic-ref", "--short", "HEAD") != "A"
                   else r.git("reset", "-q", "--keep", r.snapshot()["sync_state"]["leases"]["A"]))
    for res in (go, py):
        assert "changed since" not in res.out, res.out
        if change is _resolve_and_reset_pushed_parent:
            assert res.code == 0, res.out
            assert res.snap["sync_state"] is None
        else:
            # B was aborted, so it conflicts with main again.
            assert "Rebase conflict" in res.out, res.out


def _unpushed_parent_already_synced(r: Repo) -> None:
    """main -> A -> B already in place; A has a commit that was never pushed."""
    r.branch("A", "main", "a1")
    r.push("A")
    r.commit("a2")
    r.branch("B", "A", "b1")
    r.git("push", "-q", "origin", "B")
    r.stack({"A": "main", "B": "A"})
    r.git("checkout", "-q", "main")


def _locked_index(r: Repo) -> None:
    _unpushed_parent_already_synced(r)
    (r.work / ".git" / "index.lock").write_text("")


def _refusing_hook(r: Repo) -> None:
    # A already sits on main (with an unpushed commit); B needs rebasing onto
    # A's new commit, and git refuses to start that rebase.
    r.branch("A", "main", "a1")
    r.push("A")
    r.branch("B", "A", "b1")
    r.git("push", "-q", "origin", "B")
    r.git("checkout", "-q", "A")
    r.commit("a2")
    r.stack({"A": "main", "B": "A"})
    r.git("checkout", "-q", "main")
    hook = r.work / ".git" / "hooks" / "pre-rebase"
    hook.write_text("#!/bin/sh\necho 'rebasing is blocked here' >&2\nexit 1\n")
    hook.chmod(0o755)


def _hidden_untracked_file(r: Repo) -> None:
    _unpushed_parent_already_synced(r)
    r.git("checkout", "-q", "B")
    r.commit("collide", "collide.txt", "from B\n")
    r.git("push", "-q", "origin", "B")
    r.git("checkout", "-q", "main")
    r.git("config", "status.showUntrackedFiles", "no")
    r.write("collide.txt", "local\n")


@pytest.mark.parametrize("setup", [_locked_index, _refusing_hook, _hidden_untracked_file])
def test_sync_pushes_nothing_when_it_fails_before_rebasing(tmp_path, setup):
    # When the checkout of the tip failed (or git refused to start the
    # rebase), A and B already sat on their parents, so sync counted them as
    # finished: it force-pushed A's unpushed commit and saved a state file
    # that "stopped at" nothing.
    go, py = both(tmp_path, setup, ["sync", "--no-fetch", "main", "A", "B"])
    for res in (go, py):
        r = res.repo
        assert res.code == 1, res.out
        assert "Pushed" not in res.out and "Sync stopped at ." not in res.out, res.out
        assert r.git("rev-parse", "A", cwd=r.origin) == r.git("rev-parse", "A~1")
        assert r.git("rev-parse", "B", cwd=r.origin) == r.git("rev-parse", "refs/remotes/origin/B")
        assert res.snap["sync_state"] is None
        assert res.snap["head"] == "refs/heads/main"
        assert ("uncommitted changes" if setup is _hidden_untracked_file else "Nothing was changed") in res.out


def _linear_conflict(at: str, names: tuple[str, ...] = ("A", "B", "C")) -> Callable[[Repo], None]:
    """main -> A -> B -> C (synced with --update-refs) where branch `at` conflicts with main."""
    def setup(r: Repo) -> None:
        parent = "main"
        for name in names:
            r.branch(name, parent)
            r.commit(f"{name.lower()}1", "cf.txt" if name == at else f"{name}.txt", f"from {name}\n")
            parent = name
        r.stack(dict(zip(names, ("main",) + names[:-1])))
        r.push(*names)
        r.git("checkout", "-q", "main")
        r.commit("m2", "cf.txt", "from main\n")
        r.push("main")
        r.git("checkout", "-q", names[-1])
    return setup


def _resolve_then_commit_on(branch: str) -> Callable[[Repo], None]:
    def change(r: Repo) -> None:
        _resolve_cf(r)
        r.git("checkout", "-q", branch)
        r.commit("follow-up")
    return change


def _resolve_cf(r: Repo) -> None:
    r.write("cf.txt", "resolved\n")
    r.git("add", "cf.txt")
    r.git("-c", "core.editor=true", "rebase", "--continue")


@pytest.mark.parametrize("at, commit_on", [("A", "A"), ("B", "B"), ("C", "C"), ("A", None), ("B", None)])
def test_sync_continue_after_an_update_refs_conflict(tmp_path, at, commit_on):
    # A stopped --update-refs rebase moves every branch when it finishes, so
    # --continue had to guess which commits were the rebase's and which the
    # user's. Now the conflicting --update-refs rebase is aborted and the
    # stack is redone branch by branch: the sync stops in the branch whose
    # commit conflicts, after pushing the branches below it.
    go, py = both(tmp_path, _linear_conflict(at), ["sync"])
    below = ["A", "B", "C"][:["A", "B", "C"].index(at)]
    for res in (go, py):
        r = res.repo
        assert res.code == 1, res.out
        assert "--update-refs" in res.out and "Rebasing branch by branch (--onto)" in " ".join(res.out.split())
        assert f"Sync stopped at {at}." in res.out, res.out
        assert res.snap["sync_state"]["stopped_at"] == at
        assert "update_refs" not in res.snap["sync_state"]
        assert res.snap["in_progress"] == ["rebase-merge"]
        # Only the branches below the stop are pushed.
        for b in ("A", "B", "C"):
            on_main = subprocess.run(
                ["git", "merge-base", "--is-ancestor", "main", b], cwd=r.origin, env=r.env,
            ).returncode == 0
            assert (b in below) == on_main, (b, res.out)
    change = _resolve_then_commit_on(commit_on) if commit_on else _resolve_cf
    go, py = again(go, py, ["sync", "--continue"], before=change)
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        expected = ["a1", "b1", "c1"]
        if commit_on:
            expected.insert(expected.index(f"{commit_on.lower()}1") + 1, "follow-up")
        assert r.subjects("C", "main") == list(reversed(expected)), res.out
        assert r.git("show", "C:cf.txt") == "resolved"
        for b in ("A", "B", "C"):
            assert r.git("rev-parse", b) == r.git("rev-parse", b, cwd=r.origin)
        assert res.snap["sync_state"] is None


@pytest.mark.parametrize("change, refused", [
    # A was finished and pushed before the sync stopped in B.
    ("commit-on-A", "A changed since the sync pushed it"),
    ("amend-A", "A changed since the sync pushed it"),
    # C is above the stop and hasn't been rebased yet.
    ("commit-on-C", "C changed since the sync stopped"),
    ("reset-C", "C changed since the sync stopped"),
])
def test_sync_continue_after_an_update_refs_conflict_refuses_other_changes(tmp_path, change, refused):
    def act(r: Repo) -> None:
        _resolve_cf(r)
        branch = change[-1]
        r.git("checkout", "-q", branch)
        if change.startswith("commit"):
            r.commit("follow-up")
        elif change.startswith("amend"):
            r.git("commit", "-q", "--amend", "--allow-empty", "-m", "a1 amended")
        else:
            r.git("reset", "-q", "--hard", "HEAD~1")

    go, py = both(tmp_path, _linear_conflict("B"), ["sync"])
    snaps = {}
    for res in (go, py):
        act(res.repo)
        snaps[res.repo.work] = res.repo.snapshot()
    go, py = again(go, py, ["sync", "--continue"])
    for res in (go, py):
        assert res.code == 1, res.out
        assert refused in " ".join(res.out.split()), res.out
        assert res.snap == snaps[res.repo.work]


def test_sync_continue_takes_the_stopped_branch_amended(tmp_path):
    # The branch the sync stopped in may be amended after the conflict is
    # resolved: the branches above it are rebased onto the amended commit
    # without the commit it replaced.
    def amend_a(r: Repo) -> None:
        _resolve_cf(r)
        r.git("checkout", "-q", "A")
        r.git("commit", "-q", "--amend", "--allow-empty", "-m", "a1 amended")

    go, py = both(tmp_path, _linear_conflict("A"), ["sync"])
    go, py = again(go, py, ["sync", "--continue"], before=amend_a)
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        assert r.subjects("C", "main") == ["c1", "b1", "a1 amended"], res.out
        for b in ("A", "B", "C"):
            assert r.git("rev-parse", b) == r.git("rev-parse", b, cwd=r.origin)


def _amended_parent_with_an_upstream_commit(r: Repo) -> None:
    """main -> A -> B, where one of B's commits is already on main and A conflicts with main."""
    r.branch("A", "main")
    r.write("cf.txt", "from A\n")
    r.write("a_bad.txt", "typo\n")
    r.git("add", "cf.txt", "a_bad.txt")
    r.git("commit", "-q", "-m", "a1 with typo")
    r.branch("B", "A")
    r.commit("b0 already", "already.txt", "same\n")
    r.commit("b real", "b_real.txt", "b\n")
    r.stack({"A": "main", "B": "A"})
    r.push("A", "B")
    r.git("checkout", "-q", "main")
    r.commit("m already", "already.txt", "same\n")
    r.commit("m2", "cf.txt", "from main\n")
    r.push("main")
    r.git("checkout", "-q", "B")


def test_sync_continue_never_brings_back_an_amended_commit(tmp_path):
    # Review round 6, finding 1: after an --update-refs stop, amending A was
    # accepted because B (which lost a commit already on main) let the
    # merge-base slide below A's old tip: A's pre-amend commit was replayed
    # into B and a_bad.txt was force-pushed back to origin/B.
    def resolve_and_amend_a(r: Repo) -> None:
        _resolve_cf(r)
        r.git("checkout", "-q", "A")
        r.git("rm", "-q", "a_bad.txt")
        r.write("a_good.txt", "fixed\n")
        r.git("add", "a_good.txt")
        r.git("commit", "-q", "--amend", "-m", "a1 fixed")

    go, py = both(tmp_path, _amended_parent_with_an_upstream_commit, ["sync", "--no-fetch"])
    for res in (go, py):
        assert res.code == 1 and "Sync stopped at A." in res.out, res.out
    go, py = again(go, py, ["sync", "--continue"], before=resolve_and_amend_a)
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        assert r.subjects("B", "main") == ["b real", "a1 fixed"], res.out
        for b in ("A", "B"):
            assert r.git("rev-parse", b) == r.git("rev-parse", b, cwd=r.origin)
            assert "a_bad.txt" not in r.git("ls-tree", "--name-only", b, cwd=r.origin)
            assert "a1 with typo" not in r.subjects(b), b


def _three_conflicts(r: Repo) -> None:
    """main -> A (cf1) -> B (cf2) -> C, all pushed; main changes cf1."""
    r.branch("A", "main")
    r.commit("a1", "cf1.txt", "from A\n")
    r.branch("B", "A")
    r.commit("b1", "cf2.txt", "from B\n")
    r.branch("C", "B", "c1")
    r.stack({"A": "main", "B": "A", "C": "B"})
    r.push("A", "B", "C")
    r.git("checkout", "-q", "main")
    r.commit("m2", "cf1.txt", "from main\n")
    r.push("main")
    r.git("checkout", "-q", "C")


def _resolve_a_and_commit_on_cf2(r: Repo) -> None:
    r.write("cf1.txt", "resolved\n")
    r.git("add", "cf1.txt")
    r.git("-c", "core.editor=true", "rebase", "--continue")
    r.git("checkout", "-q", "A")
    r.commit("a2", "cf2.txt", "from A2\n")


@pytest.mark.parametrize("then", ["resolve", "abort"])
def test_sync_continue_stops_twice(tmp_path, then):
    # Review round 6, finding 2: after an --update-refs stop and a follow-up
    # commit, --continue stopped again in B but saved the heads from before
    # the first rebase. Resolving B then refused the untouched C, and
    # aborting refused B.
    go, py = both(tmp_path, _three_conflicts, ["sync", "--no-fetch"])
    go, py = again(go, py, ["sync", "--continue"], before=_resolve_a_and_commit_on_cf2)
    for res in (go, py):
        r = res.repo
        assert res.code == 1 and "Sync stopped at B." in res.out, res.out
        assert "Pushed A" in res.out and "Pushed B" not in res.out, res.out
        assert r.git("rev-parse", "A") == r.git("rev-parse", "A", cwd=r.origin)

    def resolve_b(r: Repo) -> None:
        r.write("cf2.txt", "resolved B\n")
        r.git("add", "cf2.txt")
        r.git("-c", "core.editor=true", "rebase", "--continue")

    if then == "resolve":
        go, py = again(go, py, ["sync", "--continue"], before=resolve_b)
        for res in (go, py):
            r = res.repo
            assert res.code == 0, res.out
            assert r.subjects("C", "main") == ["c1", "b1", "a2", "a1"], res.out
            for b in ("A", "B", "C"):
                assert r.git("rev-parse", b) == r.git("rev-parse", b, cwd=r.origin)
    else:
        go, py = again(go, py, ["sync", "--continue"], before=lambda r: r.git("rebase", "--abort"))
        for res in (go, py):
            # B is rebased onto A again and hits the same conflict.
            assert res.code == 1 and "Sync stopped at B." in res.out, res.out
            assert "changed since" not in res.out and "does not contain" not in res.out, res.out
            assert res.snap["in_progress"] == ["rebase-merge"]
        go, py = again(go, py, ["sync", "--continue"], before=resolve_b)
        for res in (go, py):
            assert res.code == 0, res.out
            assert res.repo.subjects("C", "main") == ["c1", "b1", "a2", "a1"], res.out


def test_sync_stopped_pushes_nothing_after_the_stop(tmp_path):
    # Review round 6, finding 3: with B and D both on A, B conflicting and D
    # already on A but unpushed, the stop pushed D while saying branches after
    # B were not pushed.
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.branch("B", "A")
        r.commit("b1", "cf.txt", "from B\n")
        r.git("checkout", "-q", "A")
        r.commit("a2", "cf.txt", "from A\n")
        r.push("A", "B")
        r.branch("D", "A", "d1")
        r.stack({"A": "main", "B": "A", "D": "A"})
        r.git("checkout", "-q", "main")

    go, py = both(tmp_path, setup, ["sync", "--no-fetch", "main", "A", "B", "D"])
    for res in (go, py):
        r = res.repo
        assert res.code == 1 and "Sync stopped at B." in res.out, res.out
        assert "Pushed D" not in res.out, res.out
        assert r.git("rev-parse", "--verify", "-q", "refs/heads/D", cwd=r.origin, check=False) == "", res.out
    go, py = again(go, py, ["sync", "--continue"], before=_resolve_cf)
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        for b in ("A", "B", "D"):
            assert r.git("rev-parse", b) == r.git("rev-parse", b, cwd=r.origin)


def test_sync_continue_example_from_the_docs(tmp_path):
    # commands/sync.mdx: commit more on the stopped branch, then continue.
    setup = _linear_conflict("feature/auth", ("feature/auth", "feature/tests"))
    go, py = both(tmp_path, setup, ["sync"])
    old = go.repo.git("rev-parse", "feature/auth")[:7]
    go, py = again(go, py, ["sync", "--continue", "--dry-run"], before=_resolve_then_commit_on("feature/auth"))
    for res in (go, py):
        assert res.code == 0, res.out
        plan = [ln.strip() for ln in res.out.splitlines() if ln.strip()]
        assert plan[1:] == [
            "Would continue sync: main -> feature/auth -> feature/tests",
            "Rebase feature/tests onto feature/auth",
            "Leave out of feature/tests 1 commit that feature/auth changed or dropped:",
            f"{old} feature/auth1",
            "Push feature/auth, feature/tests with --force-with-lease --force-if-includes",
        ], res.out
    tip = go.repo.git("rev-parse", "feature/tests")
    go, py = again(go, py, ["sync", "--continue"])
    for res in (go, py):
        assert res.code == 0, res.out
        lines = [ln.strip() for ln in res.out.splitlines() if ln.strip()]
        assert lines == [
            "Continuing sync: main -> feature/auth -> feature/tests",
            "WARN Leaving out of feature/tests 1 commit that feature/auth changed or dropped:",
            f"{old} feature/auth1",
            f"feature/tests was on {tip}. To get that back: git branch <name> {tip}",
            "Rebasing stack (using --onto)...",
            "OK Rebased feature/auth",
            "OK Rebased feature/tests",
            "Pushing updated branches...",
            "OK Pushed feature/auth",
            "OK Pushed feature/tests",
            "OK Stack sync complete. 2 branches updated.",
        ], res.out


def _damage(edit: Callable[[dict], object]) -> Callable[[Repo], None]:
    def damage(r: Repo) -> None:
        r.git("rebase", "--abort")
        path = r.work / ".git" / "gx" / "sync_state.json"
        data = json.loads(path.read_text())
        new = edit(data)
        path.write_text(json.dumps(data if new is None else new))
    return damage


@pytest.mark.parametrize("edit", [
    lambda d: d["fork_points"].update(B=None),
    lambda d: d["fork_points"].update(B=""),
    lambda d: d["fork_points"].update(B="--output=x"),
    lambda d: d["old_heads"].update(A="abc123"),
    lambda d: d["parents"].__setitem__(2, "ghost"),
    lambda d: d["parents"].__setitem__(1, "B"),
    lambda d: d["own_commits"].update(B="1"),
    lambda d: d["own_commits"].update(B=1.5),
    lambda d: d["own_commits"].update(B=-1),
    lambda d: d["own_commits"].update(B=True),
    lambda d: d.update(stopped_at="ghost"),
    lambda d: d.update(pushed=["ghost"]),
    lambda d: d.update(leases={"A": None}),
    lambda d: d.update(chain=["main", "A", "A"], parents=["", "main", "A"]),
    lambda d: d["own_commits"].update(B=None),
    lambda d: d.pop("own_commits"),
    lambda d: d.pop("leases"),
    lambda d: d.update(leases=None),
    lambda d: d.update(original_branch=None),
    lambda d: d.update(pushed=[None]),
    lambda d: d.update(finished=None),
    lambda d: d.update(stopped_at=None),
    lambda d: d.update(chain="main"),
    lambda d: ["not", "a", "state"],
    lambda d: None if d.clear() else {},
], ids=[
    "fork-null", "fork-empty", "fork-option", "short-head", "parent-ghost", "parent-later", "count-string",
    "count-float", "count-negative", "count-bool", "stopped-ghost", "pushed-ghost", "lease-null",
    "duplicate", "count-null", "no-counts", "no-leases", "leases-null", "original-null", "pushed-null-item",
    "finished-null", "stopped-null", "chain-string", "list", "empty",
])
def test_sync_continue_refuses_a_damaged_state(tmp_path, edit):
    # Python crashed (TypeError, KeyError) and Go ran `git rebase ''` on
    # these; a string count was read by Python and refused by Go.
    go, py = both(tmp_path, _stopped_on_a, ["sync", "--no-fetch"])
    for res in (go, py):
        _damage(edit)(res.repo)
    snaps = {res.repo.work: res.repo.snapshot() for res in (go, py)}
    go, py = again(go, py, ["sync", "--continue"])
    for res in (go, py):
        assert res.code == 1, res.out
        out = " ".join(res.out.split())
        assert "can't read" in out and "delete it and run gx sync again" in out, res.out
        assert "Traceback" not in res.out and "Rebasing" not in res.out, res.out
        assert res.snap == snaps[res.repo.work]


def test_sync_continue_that_fails_keeps_the_state(tmp_path):
    # A well-formed state can still be wrong (here B's commit count is too
    # low). --continue rebased B, failed its check, put B back and deleted the
    # state file, though the repo was left exactly as the state described it.
    def resolve_and_undercount(r: Repo) -> None:
        _resolve_cf(r)
        path = r.work / ".git" / "gx" / "sync_state.json"
        data = json.loads(path.read_text())
        data["own_commits"]["B"] = 0
        path.write_text(json.dumps(data))

    go, py = both(tmp_path, _stopped_on_a, ["sync", "--no-fetch"])
    snaps = {}
    for res in (go, py):
        resolve_and_undercount(res.repo)
        snaps[res.repo.work] = res.repo.snapshot()
    go, py = again(go, py, ["sync", "--continue"])
    for res in (go, py):
        assert res.code == 1, res.out
        out = " ".join(res.out.split())
        assert "Nothing more was pushed" in out and "Put B back" in out, res.out
        assert "The stopped sync is kept" in out, res.out
        assert res.snap == snaps[res.repo.work]


def _stopped_in_b_of_three(r: Repo) -> None:
    """main -> A -> B -> C: the sync pushes A and stops in B, which conflicts with main."""
    r.branch("A", "main", "a1")
    r.branch("B", "A")
    r.commit("b1", "cf.txt", "from B\n")
    r.branch("C", "B", "c1")
    r.stack({"A": "main", "B": "A", "C": "B"})
    r.push("A", "B", "C")
    r.git("checkout", "-q", "main")
    r.commit("m2", "cf.txt", "from main\n")
    r.push("main")
    r.git("checkout", "-q", "C")


def _resolve_then_refuse_rebases(r: Repo) -> None:
    _resolve_cf(r)
    hook = r.work / ".git" / "hooks" / "pre-rebase"
    hook.write_text("#!/bin/sh\necho 'rebasing is blocked here' >&2\nexit 1\n")
    hook.chmod(0o755)


def _resolve_then_lock_the_index(r: Repo) -> None:
    _resolve_cf(r)
    r.git("checkout", "-q", "C")
    (r.work / ".git" / "index.lock").write_text("")


@pytest.mark.parametrize("block, unblock", [
    (_resolve_then_refuse_rebases, lambda r: (r.work / ".git" / "hooks" / "pre-rebase").unlink()),
    (_resolve_then_lock_the_index, lambda r: (r.work / ".git" / "index.lock").unlink()),
], ids=["hook", "index-lock"])
def test_sync_that_changes_nothing_keeps_a_stopped_sync(tmp_path, block, unblock):
    # A fresh gx sync deleted the saved state of the stopped one before it
    # started, then failed with "Nothing was changed.": gx sync --continue
    # said there was no stopped sync.
    go, py = both(tmp_path, _stopped_in_b_of_three, ["sync", "--no-fetch"])
    saved = {}
    for res in (go, py):
        saved[res.repo.work] = res.snap["sync_state"]
        assert saved[res.repo.work]["stopped_at"] == "B", res.out
    go, py = again(go, py, ["sync", "--no-fetch"], before=block)
    for res in (go, py):
        assert res.code == 1 and "Nothing was changed." in res.out, res.out
        assert res.snap["sync_state"] == saved[res.repo.work]
    go, py = again(go, py, ["sync", "--continue", "--no-fetch"], before=unblock)
    for res in (go, py):
        r = res.repo
        assert res.code == 0 and "Stack sync complete." in res.out, res.out
        assert r.subjects("C", "main") == ["c1", "b1", "a1"]
        assert res.snap["sync_state"] is None


# ---------------------------------------------------------------------------
# Commits taken off a parent: a plain gx sync keeps them on the child
# ---------------------------------------------------------------------------

def _stop_at(at: str, stale_b: bool = False) -> Callable[[Repo], None]:
    """main -> A (a1, a2) -> B (b1), all pushed; the sync conflicts in branch at.

    With stale_b, stack.json has B on a1, as if A got a2 later.
    """
    def setup(r: Repo) -> None:
        r.branch("A", "main")
        r.commit("a1", "cf.txt" if at == "A" else "a1.txt", "a1\n")
        r.commit("a2")
        r.branch("B", "A")
        r.commit("b1", "cf.txt" if at == "B" else "b1.txt", "b1\n")
        r.stack({"A": "main", "B": "A"})
        if stale_b:
            path = r.work / ".git" / "gx" / "stack.json"
            data = json.loads(path.read_text())
            data["branches"]["B"]["parent_head"] = r.git("rev-parse", "A~1")
            path.write_text(json.dumps(data))
        r.push("A", "B")
        r.git("checkout", "-q", "main")
        r.commit("m2", "cf.txt", "from main\n")
        r.push("main")
        r.git("checkout", "-q", "B")
    return setup


def _shorten_a(r: Repo) -> None:
    r.git("checkout", "-q", "A")
    r.git("reset", "-q", "--hard", "HEAD~1")
    r.git("push", "-q", "--force", "origin", "A")


def _each(go: Result, py: Result, step: Callable[[Repo], None]) -> None:
    for res in (go, py):
        step(res.repo)


def _has_commits(go: Result, py: Result, branch: str, expected: list[str]) -> None:
    """branch holds exactly expected on top of main, locally and on the remote."""
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        assert r.subjects(branch, "main") == expected, res.out
        assert r.git("rev-parse", branch) == r.git("rev-parse", branch, cwd=r.origin), res.out
        assert "Leaving out" not in res.out, res.out


def _stopped_and_finished(r: Repo, impl: str) -> None:
    _stop_at("B")(r)
    assert run_gx(impl, r, ["sync", "--no-fetch"]).code != 0
    _resolve_cf(r)
    r.git("push", "-q", "--force", "origin", "B")


def _synced(r: Repo, impl: str) -> None:
    _stop_at("none")(r)
    res = run_gx(impl, r, ["sync", "--no-fetch"])
    assert res.code == 0, res.out


@pytest.mark.parametrize("more", [[], ["a3"]], ids=["shorter", "replaced"])
@pytest.mark.parametrize("earlier", [_stopped_and_finished, _synced], ids=["stopped", "synced"])
def test_sync_keeps_a_commit_moved_from_the_parent_to_the_child(tmp_path, earlier, more):
    # a2 was on A and B. The user took it off A to keep it on B, and gx sync
    # took it for a commit dropped from A: it went from B too, and was
    # force-pushed away. What a stopped sync saved said a2 was A's, and so did
    # the parent_head of a finished one.
    results = []
    for impl in ("go", "py"):
        r = Repo(tmp_path / impl).init()
        earlier(r, impl)
        _shorten_a(r)
        for c in more:
            r.commit(c)
            r.push("A")
        results.append(run_gx(impl, r, ["sync", "--no-fetch", "main", "A", "B"]))
    go, py = results
    assert go.snap == py.snap
    _has_commits(go, py, "B", ["b1", "a2", *more, "a1"])
    assert go.repo.subjects("A", "main") == [*more, "a1"]
    # gx retarget onto the same parent doesn't drop it either.
    go, py = again(go, py, ["retarget", "B", "A"], "y\n")
    for res in (go, py):
        assert res.code == 0 and "Nothing to do" in res.out, res.out


def test_retarget_onto_the_same_parent_keeps_a_commit_moved_to_the_child(tmp_path):
    # Before any sync, B's parent_head is still the a2 that A no longer has.
    def setup(r: Repo) -> None:
        _stop_at("none")(r)
        _shorten_a(r)
    go, py = both(tmp_path, setup, ["retarget", "B", "A"], "y\n")
    assert "Nothing to do" in go.out and "Nothing to do" in py.out
    go, py = again(go, py, ["sync", "--no-fetch", "main", "A", "B"])
    _has_commits(go, py, "B", ["b1", "a2", "a1"])


def test_retarget_onto_the_same_parent_after_its_squash_was_reverted(tmp_path):
    # B's parent_head has landed in A as one commit, but A doesn't have the
    # change any more, so B must keep it.
    def setup(r: Repo) -> None:
        _stop_at("none")(r)
        r.git("checkout", "-q", "A")
        r.git("reset", "-q", "--soft", "main~1")
        r.git("commit", "-q", "-m", "squashed")
        r.git("revert", "--no-edit", "HEAD")
        r.git("push", "-q", "--force", "origin", "A")
        r.git("checkout", "-q", "B")

    go, py = both(tmp_path, setup, ["retarget", "B", "A"], "y\n")
    assert "Nothing to do" in go.out and "Nothing to do" in py.out
    _has_commits(go, py, "B", ["b1", "a2", "a1"])


def test_sync_after_amending_the_parent_stops_on_the_old_commit(tmp_path):
    # gx can't tell whether the old a1 is still wanted on B, so B's rebase
    # replays it. Skipping it leaves B with its own commit only.
    def setup(r: Repo) -> None:
        linear_stack(r)
        r.git("checkout", "-q", "A")
        r.write("a1.txt", "a1 fixed\n")
        r.git("commit", "-q", "-a", "--amend", "-m", "a1 fixed")
        r.git("checkout", "-q", "B")

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    for res in (go, py):
        assert res.code != 0 and "Sync stopped at B." in res.out, res.out
        assert res.repo.git("diff", "--name-only", "--diff-filter=U") == "a1.txt"
    go, py = again(go, py, ["sync", "--continue", "--no-fetch"], before=lambda r: r.git("rebase", "--skip"))
    _has_commits(go, py, "B", ["b1", "a1 fixed"])


def test_sync_names_the_commit_it_stopped_at(tmp_path):
    # Here the old a1 is gone from A's new version without a conflict, and the
    # rebase stops on B's own commit: git rebase --skip would drop that.
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.branch("B", "A")
        r.commit("b1", "shared.txt", "from B\n")
        r.stack({"A": "main", "B": "A"})
        r.push("A", "B")
        r.git("checkout", "-q", "A")
        r.write("shared.txt", "from A\n")
        r.git("add", "shared.txt")
        r.git("commit", "-q", "--amend", "-m", "a1 and more")
        r.git("checkout", "-q", "B")

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    for res in (go, py):
        sha = res.repo.git("rev-parse", "--short=7", "refs/heads/B")
        assert res.code != 0 and f"  Stopped at commit: {sha} b1\n" in res.out, res.out


def test_removing_a_dropped_commit_from_the_branches_above(tmp_path):
    # As sync.mdx advises for a stack of more than two levels.
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1", "a2")
        r.branch("B", "A", "b1")
        r.branch("C", "B", "c1")
        r.stack({"A": "main", "B": "A", "C": "B"})
        r.push("A", "B", "C")
        a2 = r.git("rev-parse", "A")
        r.git("checkout", "-q", "A")
        r.git("reset", "-q", "--hard", "HEAD~1")
        r.git("rebase", "-q", "--update-refs", "--onto", "A", a2, "C")

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    _has_commits(go, py, "B", ["b1", "a1"])
    _has_commits(go, py, "C", ["c1", "b1", "a1"])


def test_sync_continue_lists_what_it_leaves_out_of_a_branch_that_merged_main(tmp_path):
    # B has merged a newer main than A was on, so the merge base of B and the
    # new A isn't below the saved fork point, and nothing was listed.
    def setup(r: Repo) -> None:
        r.branch("A", "main")
        r.commit("a1", "cf.txt", "from A\n")
        r.commit("a2")
        r.branch("B", "A", "b1")
        r.stack({"A": "main", "B": "A"})
        r.push("A", "B")
        r.git("checkout", "-q", "main")
        r.commit("m2")
        r.push("main")
        r.git("checkout", "-q", "B")
        r.git("merge", "-q", "--no-ff", "-m", "merge main", "main")
        r.push("B")
        r.git("checkout", "-q", "main")
        r.commit("m3", "cf.txt", "from main\n")
        r.push("main")
        r.git("checkout", "-q", "B")

    def drop_a2(r: Repo) -> None:
        _resolve_cf(r)
        r.git("checkout", "-q", "A")
        r.git("reset", "-q", "--hard", "HEAD~1")

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    assert "Sync stopped at A." in go.out, go.out
    go, py = again(go, py, ["sync", "--continue", "--no-fetch"], before=drop_a2)
    for res in (go, py):
        assert res.code == 0, res.out
        assert "Leaving out of B 2 commits that A changed or dropped:" in res.out and " a2\n" in res.out, res.out
        assert "a2" not in res.repo.subjects("B", "main")


@pytest.mark.parametrize("extra", [["a3"], []], ids=["more", "only-a2"])
@pytest.mark.parametrize("ending", ["finish", "nuke"])
def test_sync_keeps_a_commit_split_off_after_a_stopped_sync(tmp_path, ending, extra):
    # The stopped sync's saved state said A ended at a2, so a later gx sync
    # took a2 for A's and force-pushed A2, a branch it never saw, without it.
    go, py = both(tmp_path, _stop_at("B"), ["sync", "--no-fetch"])
    if ending == "finish":
        def finish(r: Repo) -> None:
            _resolve_cf(r)
            r.git("push", "-q", "--force", "origin", "B")
        _each(go, py, finish)
    else:
        def abandon(r: Repo) -> None:
            r.git("rebase", "--abort")
            r.git("checkout", "-q", "A")
        go, py = again(go, py, ["nuke", "B", "-y"], "y\n", before=abandon)
        assert go.code == 0, go.out

    def split(r: Repo) -> None:
        r.git("checkout", "-q", "-b", "A2", "A")
        for c in extra:
            r.commit(c)
        _shorten_a(r)
    go, py = again(go, py, ["retarget", "A2", "A"], "y\n", before=split)
    go, py = again(go, py, ["sync", "--no-fetch"], before=lambda r: r.git("checkout", "-q", "A2"))
    _has_commits(go, py, "A2", [*extra, "a2", "a1"])


def test_sync_keeps_a_commit_moved_into_a_recreated_branch(tmp_path):
    # The same through the fork point saved for B, which was nuked since and
    # made again with a2 as its own commit.
    go, py = both(tmp_path, _stop_at("A"), ["sync", "--no-fetch"])
    assert go.snap["sync_state"]["fork_points"]["B"] and "finished" not in go.snap["sync_state"]

    def abandon(r: Repo) -> None:
        r.git("rebase", "--abort")
        r.git("checkout", "-q", "A")
    go, py = again(go, py, ["nuke", "B", "-y"], "y\n", before=abandon)

    def recreate(r: Repo) -> None:
        r.branch("B", "A", "b_new")
        _shorten_a(r)
    go, py = again(go, py, ["retarget", "B", "A"], "y\n", before=recreate)
    go, py = again(go, py, ["sync", "--no-fetch", "A", "B"])
    for res in (go, py):
        r = res.repo
        assert res.code == 0, res.out
        assert r.subjects("B", "A") == ["b_new", "a2"], res.out
        assert r.git("rev-parse", "B") == r.git("rev-parse", "B", cwd=r.origin)


def test_sync_keeps_a_commit_on_a_renamed_parent(tmp_path):
    # A was renamed to A_full and a shorter A made: A_full, stacked on the new
    # A, lost a2.
    go, py = both(tmp_path, _stop_at("B"), ["sync", "--no-fetch"])

    def rename(r: Repo) -> None:
        _resolve_cf(r)
        r.git("checkout", "-q", "--detach")
        r.git("branch", "-m", "A", "A_full")
        r.git("branch", "A", "A_full~1")
        r.git("push", "-q", "--force", "origin", "A")
    go, py = again(go, py, ["retarget", "A_full", "A"], "y\n", before=rename)
    go, py = again(go, py, ["sync", "--no-fetch", "main", "A", "A_full"])
    _has_commits(go, py, "A_full", ["a2", "a1"])
    # B was finished on the old A, which the new one isn't: a2 stays there too.
    go, py = again(go, py, ["sync", "--no-fetch", "main", "A", "B"])
    _has_commits(go, py, "B", ["b1", "a2", "a1"])


def _drop_a2(r: Repo) -> None:
    r.git("reset", "-q", "--hard", "HEAD~1")


def _replace_a2_with_the_same_stamp(r: Repo) -> None:
    # Same author, time and subject, but not the same change.
    _drop_a2(r)
    r.commit("a2", "other.txt")


@pytest.mark.parametrize("change", [_drop_a2, _replace_a2_with_the_same_stamp], ids=["dropped", "same-stamp"])
def test_continue_says_which_commits_it_leaves_out(tmp_path, change):
    # The sync stopped in A, and the user took a2 off it. B is rebased from
    # where it left A, without a2, and gx says so. a1 is listed too: resolving
    # the conflict changed it.
    go, py = both(tmp_path, _stop_at("A"), ["sync", "--no-fetch"])
    tip = go.repo.git("rev-parse", "B")
    a1, a2 = (go.repo.git("rev-parse", f"B~{n}")[:7] for n in (2, 1))

    def finish(r: Repo) -> None:
        _resolve_cf(r)
        r.git("checkout", "-q", "A")
        change(r)
    go, py = again(go, py, ["sync", "--continue", "--dry-run"], before=finish)
    for res in (go, py):
        plan = [ln.strip() for ln in res.out.splitlines() if ln.strip()]
        assert plan[2:] == [
            "Rebase B onto A",
            "Leave out of B 2 commits that A changed or dropped:",
            f"{a2} a2",
            f"{a1} a1",
            "Push A, B with --force-with-lease --force-if-includes",
        ], res.out
    go, py = again(go, py, ["sync", "--continue", "--no-fetch"])
    for res in (go, py):
        assert res.code == 0, res.out
        assert f"Leaving out of B 2 commits that A changed or dropped:\n    {a2} a2\n    {a1} a1\n" in res.out, res.out
        assert f"B was on {tip}. To get that back: git branch <name> {tip}" in res.out, res.out
        assert res.repo.subjects("B", "main") == ["b1", *res.repo.subjects("A", "main")], res.out
        assert not (res.repo.git("ls-tree", "B", "a2.txt")), res.out


def test_continue_lists_a_merge_it_leaves_out(tmp_path):
    # A change made in a merge commit itself is in no patch git can compare.
    def setup(r: Repo) -> None:
        r.branch("side", "main", "s1")
        r.git("checkout", "-q", "main")
        r.commit("s1 on main", "s1.txt", "s1\n")
        r.branch("A", "main")
        r.commit("a1", "cf.txt", "from A\n")
        r.git("merge", "-q", "--no-ff", "--no-commit", "side")
        r.write("evil.txt", "only in the merge\n")
        r.git("add", "evil.txt")
        r.git("commit", "-q", "-m", "merge side")
        r.branch("B", "A", "b1")
        r.stack({"A": "main", "B": "A"})
        r.git("checkout", "-q", "main")
        r.commit("m2", "cf.txt", "from main\n")
        r.push("main")
        r.git("checkout", "-q", "B")

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    merge = go.repo.git("rev-parse", "B~1")[:7]
    go, py = again(go, py, ["sync", "--continue", "--dry-run"], before=_resolve_cf)
    for res in (go, py):
        assert f"{merge} merge side" in res.out, res.out


def _with_sibling(conflict: bool) -> Callable[[Repo], None]:
    def setup(r: Repo) -> None:
        _stop_at("B")(r)
        r.branch("D", "main~1")
        r.commit("d1", "cf.txt" if conflict else "d1.txt", "d1\n")
        r.stack({"A": "main", "B": "A", "D": "main"})
        r.git("checkout", "-q", "B")
    return setup


def test_syncing_another_stack_keeps_a_stopped_sync(tmp_path):
    # A finished sync of any other branch deleted the one saved state.
    go, py = both(tmp_path, _with_sibling(False), ["sync", "--no-fetch"])
    saved = {res.repo.work: res.snap["sync_state"] for res in (go, py)}
    go, py = again(go, py, ["sync", "--no-fetch", "main", "D"], before=_resolve_cf)
    for res in (go, py):
        assert res.code == 0, res.out
        assert res.snap["sync_state"] == saved[res.repo.work]
    go, py = again(go, py, ["sync", "--continue", "--no-fetch"])
    for res in (go, py):
        assert res.code == 0 and "Pushed B" in res.out, res.out
        assert res.snap["sync_state"] is None


def test_a_second_stopped_sync_says_it_replaces_the_first(tmp_path):
    go, py = both(tmp_path, _with_sibling(True), ["sync", "--no-fetch"])
    go, py = again(go, py, ["sync", "--no-fetch", "main", "D"], before=_resolve_cf)
    for res in (go, py):
        assert res.code == 1, res.out
        assert "This replaces the stopped sync of main -> A -> B:" in " ".join(res.out.split()), res.out
        assert res.snap["sync_state"]["chain"] == ["main", "D"]


@pytest.mark.skipif(sys.platform == "win32", reason="replaces git with a shell script")
def test_sync_says_only_that_the_abort_failed(tmp_path):
    # Go also printed "sync stopped: a branch did not end up where expected"
    # when git rebase --abort failed after an --update-refs conflict.
    real_git = shutil.which("git")

    def setup(r: Repo) -> None:
        _linear_conflict("A", ("A", "B"))(r)
        shim = r.base / "shim"
        shim.mkdir()
        (shim / "git").write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "rebase" ] && [ "$2" = "--abort" ]; then echo "abort refused" >&2; exit 1; fi\n'
            f'exec "{real_git}" "$@"\n'
        )
        (shim / "git").chmod(0o755)
        r.env["PATH"] = f"{shim}{os.pathsep}{r.env['PATH']}"

    go, py = both(tmp_path, setup, ["sync", "--no-fetch"])
    for res in (go, py):
        assert res.code == 1, res.out
        assert "git rebase --abort failed: abort refused" in res.out, res.out
        assert "Finish or abort the rebase by hand, then run gx sync again." in res.out, res.out
        assert "did not end up where expected" not in res.out, res.out
        assert "Pushed" not in res.out and res.snap["sync_state"] is None, res.out


@pytest.mark.parametrize("key", ["STOPPED_AT", "OWN_COMMITS", "Finished"])
def test_sync_continue_reads_only_the_exact_keys(tmp_path, key):
    # encoding/json matches keys ignoring case, so Go read "STOPPED_AT" as
    # stopped_at and a second "OWN_COMMITS" with a null count as own_commits,
    # where Python ignored them. Both ignore keys they don't know now.
    def add_key(r: Repo) -> None:
        _resolve_cf(r)
        path = r.work / ".git" / "gx" / "sync_state.json"
        data = json.loads(path.read_text())
        data[key] = {"STOPPED_AT": "ghost", "OWN_COMMITS": {"B": None}, "Finished": {"A": "0" * 40}}[key]
        path.write_text(json.dumps(data))

    go, py = both(tmp_path, _stopped_on_a, ["sync", "--no-fetch"])
    go, py = again(go, py, ["sync", "--continue", "--no-fetch"], before=add_key)
    for res in (go, py):
        assert res.code == 0 and "Stack sync complete." in res.out, res.out


def test_sync_continue_checks_worktrees_like_a_fresh_sync(tmp_path):
    def abort_and_lock_b(r: Repo) -> None:
        r.git("rebase", "--abort")
        r.git("checkout", "-q", "main")
        r.git("worktree", "add", "-q", str(r.base / "wt"), "B")

    go, py = both(tmp_path, _conflicting_sibling_stack, ["sync", "main", "A", "B", "C"])
    for res in (go, py):
        abort_and_lock_b(res.repo)
    snaps = {res.repo.work: res.repo.snapshot() for res in (go, py)}
    go, py = again(go, py, ["sync", "--continue", "--dry-run"])
    for res in (go, py):
        assert res.code == 0, res.out
        assert "Would abort: B is checked out in another worktree" in " ".join(res.out.split()), res.out
        assert res.snap == snaps[res.repo.work]
    go, py = again(go, py, ["sync", "--continue"])
    for res in (go, py):
        assert res.code == 1, res.out
        assert "Can't sync: B is checked out in another worktree" in " ".join(res.out.split()), res.out
        assert res.snap == snaps[res.repo.work]


def test_sync_continue_refuses_a_root_behind_its_remote(tmp_path):
    def resolve_and_land_on_main(r: Repo) -> None:
        _resolve(r)
        other = r.base / "other"
        r.git("clone", "-q", str(r.origin), str(other), cwd=r.base)
        (other / "landed.txt").write_text("landed\n")
        r.git("add", "landed.txt", cwd=other)
        r.git("commit", "-q", "-m", "landed", cwd=other)
        r.git("push", "-q", "origin", "main", cwd=other)

    go, py = both(tmp_path, _conflicting_sibling_stack, ["sync", "main", "A", "B", "C"])
    go, py = again(go, py, ["sync", "--continue"], before=resolve_and_land_on_main)
    for res in (go, py):
        r = res.repo
        assert res.code == 1, res.out
        assert "main is 1 commit behind origin/main" in " ".join(res.out.split()), res.out
        assert r.git("rev-parse", "B", cwd=r.origin) != r.git("rev-parse", "B")
        assert res.snap["sync_state"] is not None


# ---------------------------------------------------------------------------
# more sync guards
# ---------------------------------------------------------------------------

def test_sync_checks_the_tree_before_asking_to_sync_many_branches(tmp_path):
    def setup(r: Repo) -> None:
        names = ["A", "B", "C", "D", "E"]
        parent = "main"
        for n in names:
            r.branch(n, parent, n.lower() + "1")
            parent = n
        r.stack({n: p for n, p in zip(names, ["main"] + names[:-1])})
        r.write("dirty.txt", "x\n")
        r.git("add", "dirty.txt")

    go, py = both(tmp_path, setup, ["sync"], stdin="y\n")
    for res in (go, py):
        assert res.code == 1, res.out
        assert "uncommitted changes" in res.out
        assert "Sync 5 branches?" not in res.out


def test_sync_refuses_a_cyclic_stack(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.branch("B", "A", "b1")
        d = r.work / ".git" / "gx"
        d.mkdir(parents=True, exist_ok=True)
        (d / "stack.json").write_text(json.dumps({
            "branches": {"A": {"parent": "B", "parent_head": ""}, "B": {"parent": "A", "parent_head": ""}},
            "metadata": {"main_branch": "main"},
        }))

    go, py = both(tmp_path, setup, ["sync", "A", "B"])
    for res in (go, py):
        assert res.code == 1, res.out
        assert "cycle" in res.out


def test_sync_from_detached_head_returns_there(tmp_path):
    def setup(r: Repo) -> None:
        linear_stack(r)
        r.git("checkout", "-q", "--detach", "main")

    go, _ = both(tmp_path, setup, ["sync", "main", "A", "B"])
    assert go.code == 0, go.out
    assert go.snap["head"] == go.repo.git("rev-parse", "main")


# ---------------------------------------------------------------------------
# retarget
# ---------------------------------------------------------------------------

def _retarget_stack(r: Repo) -> None:
    r.branch("A", "main", "a1")
    r.branch("B", "A", "b1")
    r.stack({"A": "main", "B": "A"})
    r.push("A", "B")
    r.git("checkout", "-q", "B")


def test_retarget_one_argument_uses_current_branch(tmp_path):
    go, _ = both(tmp_path, _retarget_stack, ["retarget", "main"], stdin="y\n")
    assert go.code == 0, go.out
    assert go.repo.subjects("B", "main") == ["b1"]
    assert go.snap["stack"]["B"]["parent"] == "main"


def test_retarget_refuses_dirty_tree_before_asking(tmp_path):
    def setup(r: Repo) -> None:
        _retarget_stack(r)
        r.write("b1.txt", "edited\n")

    go, py = both(tmp_path, setup, ["retarget", "B", "main"], stdin="y\n")
    for res in (go, py):
        assert res.code == 1, res.out
        assert "Retarget B onto main?" not in res.out


def test_retarget_refuses_tag_target(tmp_path):
    def setup(r: Repo) -> None:
        _retarget_stack(r)
        r.git("tag", "v1", "main")

    go, _ = both(tmp_path, setup, ["retarget", "B", "v1"], stdin="y\n")
    assert go.code == 1


def test_retarget_exits_1_when_push_is_rejected(tmp_path):
    def setup(r: Repo) -> None:
        _retarget_stack(r)
        r.git("config", "receive.denyNonFastForwards", "true", cwd=r.origin)

    go, py = both(tmp_path, setup, ["retarget", "B", "main"], stdin="y\n")
    for res in (go, py):
        assert res.code == 1, res.out
        assert "failed to push" in res.out


def test_retarget_rerun_after_finishing_a_conflicted_rebase(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.branch("B", "A")
        r.commit("b1", "shared.txt", "from B\n")
        r.stack({"A": "main", "B": "A"})
        r.push("A", "B")
        r.git("checkout", "-q", "main")
        r.commit("m2", "shared.txt", "from main\n")
        r.push("main")
        r.git("checkout", "-q", "B")

    go, py = both(tmp_path, setup, ["retarget", "B", "main"], stdin="y\n")
    assert go.code == 1 and "gx retarget B main" in go.out
    go, py = again(go, py, ["retarget", "B", "main"], stdin="y\n", before=_resolve)
    for res in (go, py):
        assert res.code == 0, res.out
        assert res.repo.subjects("B", "main") == ["b1"]
        assert res.snap["stack"]["B"]["parent"] == "main"


# ---------------------------------------------------------------------------
# branch names that are also tags
# ---------------------------------------------------------------------------

def test_down_never_detaches_onto_a_tag(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.branch("B", "A", "b1")
        r.stack({"A": "main", "B": "A"})
        r.git("tag", "A", "main")
        r.git("branch", "-q", "-D", "A")

    go, _ = both(tmp_path, setup, ["down"])
    assert go.code == 1
    assert go.snap["head"] == "refs/heads/B"


def test_graph_shows_branches_named_like_tags(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.stack({"A": "main"})
        r.git("tag", "A", "main")

    go, py = both(tmp_path, setup, ["graph"])
    for res in (go, py):
        assert res.code == 0
        assert "A" in res.out.split("main", 1)[1]


def tag_named_like_branches(r: Repo) -> None:
    r.branch("v1", "main", "v1-c1")
    r.git("tag", "v1", "refs/heads/v1")
    r.commit("v1-c2")
    r.branch("B", "v1", "b1")
    r.stack({"B": "v1"})
    r.git("tag", "B", "refs/heads/main")


def test_stack_records_the_parent_branch_not_a_tag(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("v1", "main", "v1-c1")
        r.git("tag", "v1", "refs/heads/v1")
        r.commit("v1-c2")

    go, py = both(tmp_path, setup, ["stack", "B", "v1"])
    for res in (go, py):
        assert res.code == 0, res.out
        assert res.snap["stack"]["B"]["parent_head"] == res.repo.git("rev-parse", "refs/heads/v1")


def test_graph_counts_against_the_branch_not_a_tag(tmp_path):
    # A tag B at main made B look merged ("+ merged") and 0 ahead.
    go, py = both(tmp_path, tag_named_like_branches, ["graph"])
    for res in (go, py):
        assert res.code == 0, res.out
        assert "(+1/-0)" in res.out and "merged" not in res.out.split("Legend")[0], res.out


@pytest.mark.parametrize("args", [["down"], ["parent"], ["undo", "--dry-run"], ["retarget", "main", "--dry-run"]])
def test_current_branch_named_like_a_tag(tmp_path, args):
    # symbolic-ref --short HEAD says "heads/B" when a tag B exists, so these
    # commands looked up a branch that doesn't exist.
    go, py = both(tmp_path, tag_named_like_branches, args, stdin="n\n")
    for res in (go, py):
        assert "heads/B" not in res.out, res.out
        assert "Nothing to undo" not in res.out, res.out
        assert res.code == 0, res.out


def test_nuke_refuses_the_current_branch_named_like_a_tag(tmp_path):
    go, py = both(tmp_path, tag_named_like_branches, ["nuke", "B", "--dry-run"])
    for res in (go, py):
        assert res.code != 0, res.out
        assert "current branch" in res.out, res.out


def test_stack_starts_from_the_branch_not_a_tag(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("A", "main", "a1")
        r.git("tag", "A", "main")
        r.git("checkout", "-q", "A")

    go, _ = both(tmp_path, setup, ["stack", "B", "A"])
    assert go.code == 0, go.out
    assert go.repo.git("rev-parse", "B") == go.repo.git("rev-parse", "refs/heads/A")


def test_sweep_deletes_merged_branch_named_like_a_tag(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("done", "main")
        r.git("tag", "done", "main")
        r.git("checkout", "-q", "main")

    go, _ = both(tmp_path, setup, ["sweep", "--yes"])
    assert go.code == 0, go.out
    assert "refs/heads/done" not in go.snap["refs"]


def test_bottom_on_a_stack_with_an_untracked_root(tmp_path):
    def setup(r: Repo) -> None:
        r.branch("X", "main", "x1")
        r.branch("A", "X", "a1")
        r.branch("B", "A", "b1")
        r.stack({"A": "X", "B": "A"})

    go, _ = both(tmp_path, setup, ["bottom"])
    assert go.code == 0, go.out
    assert go.snap["head"] == "refs/heads/A"


# ---------------------------------------------------------------------------
# non-interactive git
# ---------------------------------------------------------------------------

def run_gx_in_terminal(impl: str, repo: Repo, args: list[str], timeout: float = 30) -> tuple[int | None, str]:
    """Run gx with a pseudo-terminal as its controlling terminal.

    git prompts for a password on /dev/tty, not on stdin, so only a real
    terminal shows whether gx lets git wait for input. Returns (None, output)
    if gx was still running after timeout seconds.
    """
    import pty
    import select
    import signal
    import time

    cmd = [GO_BIN] if impl == "go" else [sys.executable, "-m", "gx.main"]
    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - child
        os.chdir(repo.work)
        os.execvpe(cmd[0], cmd + args, repo.env)
    out = b""
    deadline = time.monotonic() + timeout
    code: int | None = None
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                os.killpg(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                return None, out.decode("utf-8", "replace")
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                chunk = b""
            if not chunk:
                break
            out += chunk
        _, status = os.waitpid(pid, 0)
        code = os.waitstatus_to_exitcode(status)
    finally:
        os.close(fd)
    return code, out.decode("utf-8", "replace")


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")
# The child execs gx straight after forking, so the remote's server thread is harmless.
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_password_prompt_fails_fast(tmp_path, unauthorized_remote):
    """A remote that wants a password makes gx fail with a hint instead of hanging."""
    for impl in ("go", "py"):
        r = Repo(tmp_path / impl).init()
        linear_stack(r)
        r.git("remote", "set-url", "origin", unauthorized_remote)
        before = r.git("for-each-ref", "--format=%(refname) %(objectname)", cwd=r.origin)
        code, out = run_gx_in_terminal(impl, r, ["sync"])
        assert code is not None, f"{impl} gx sync waited for a password:\n{out}"
        assert code != 0, out
        assert "terminal prompts disabled" in out, out
        assert "credential helper" in out, out
        assert r.git("for-each-ref", "--format=%(refname) %(objectname)", cwd=r.origin) == before
