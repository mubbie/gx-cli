"""Tests for gx sync."""

from __future__ import annotations

import json
import os
import subprocess

import pytest
from typer.testing import CliRunner

from gx.main import app

runner = CliRunner()


def run_git(args, cwd):
    return subprocess.run(["git"] + args, capture_output=True, text=True, cwd=cwd)


@pytest.fixture
def stacked_repo(tmp_path):
    repo = tmp_path / "sync-repo"
    repo.mkdir()

    def git(*args):
        return run_git(list(args), cwd=repo)

    git("init", "-b", "main")
    git("config", "user.name", "Test User")
    git("config", "user.email", "test@example.com")

    (repo / "README.md").write_text("# Test\n")
    git("add", "README.md")
    git("commit", "-m", "Initial commit")

    git("checkout", "-b", "feature/a")
    (repo / "a.py").write_text("# A\n")
    git("add", "a.py")
    git("commit", "-m", "Add A")

    git("checkout", "-b", "feature/b")
    (repo / "b.py").write_text("# B\n")
    git("add", "b.py")
    git("commit", "-m", "Add B")

    gx_dir = repo / ".git" / "gx"
    gx_dir.mkdir(parents=True, exist_ok=True)
    config = {
        "branches": {
            "feature/a": {"parent": "main", "parent_head": "abc"},
            "feature/b": {"parent": "feature/a", "parent_head": "def"},
        },
        "metadata": {"main_branch": "main"},
    }
    (gx_dir / "stack.json").write_text(json.dumps(config))

    git("checkout", "feature/b")
    return repo


def test_sync_dry_run(stacked_repo):
    os.chdir(stacked_repo)
    result = runner.invoke(app, ["sync", "--stack", "--dry-run"])
    assert result.exit_code == 0
    assert "DRY RUN" in result.output


def test_sync_not_git_repo(tmp_path):
    os.chdir(tmp_path)
    result = runner.invoke(app, ["sync", "--stack"])
    assert result.exit_code != 0


def test_sync_no_stack(git_repo):
    os.chdir(git_repo)
    result = runner.invoke(app, ["sync", "--stack"])
    assert result.exit_code == 0
    assert "Need at least" in result.output or "No stack" in result.output


def _clone_pair(tmp_path):
    """Bare origin plus two clones; returns (local, other)."""
    seed = tmp_path / "seed"
    seed.mkdir()
    run_git(["init", "-b", "main"], cwd=seed)
    run_git(["config", "user.name", "Test User"], cwd=seed)
    run_git(["config", "user.email", "test@example.com"], cwd=seed)
    (seed / "README.md").write_text("# Test\n")
    run_git(["add", "README.md"], cwd=seed)
    run_git(["commit", "-m", "Initial commit"], cwd=seed)
    bare = tmp_path / "origin.git"
    run_git(["clone", "--bare", str(seed), str(bare)], cwd=tmp_path)
    clones = []
    for name in ("local", "other"):
        d = tmp_path / name
        run_git(["clone", str(bare), str(d)], cwd=tmp_path)
        run_git(["config", "user.name", "Test User"], cwd=d)
        run_git(["config", "user.email", "test@example.com"], cwd=d)
        clones.append(d)
    return clones[0], clones[1]


def test_sync_aborts_when_root_behind_origin(tmp_path):
    """Regression for issue #4: never rebase onto a stale local root."""
    local, other = _clone_pair(tmp_path)

    run_git(["checkout", "-b", "feature/b"], cwd=local)
    (local / "b.py").write_text("# B\n")
    run_git(["add", "b.py"], cwd=local)
    run_git(["commit", "-m", "Add B"], cwd=local)
    main_head = run_git(["rev-parse", "main"], cwd=local).stdout.strip()
    gx_dir = local / ".git" / "gx"
    gx_dir.mkdir(parents=True, exist_ok=True)
    (gx_dir / "stack.json").write_text(json.dumps({
        "branches": {"feature/b": {"parent": "main", "parent_head": main_head}},
        "metadata": {"main_branch": "main"},
    }))

    # Parent PR merges on origin; local has not fetched.
    (other / "merged.py").write_text("# merged\n")
    run_git(["add", "merged.py"], cwd=other)
    run_git(["commit", "-m", "Merged parent"], cwd=other)
    run_git(["push", "origin", "main"], cwd=other)

    os.chdir(local)
    before = run_git(["rev-parse", "feature/b"], cwd=local).stdout.strip()
    result = runner.invoke(app, ["sync"])
    assert result.exit_code == 1
    assert "behind origin/main" in result.output
    assert run_git(["rev-parse", "feature/b"], cwd=local).stdout.strip() == before
    assert run_git(["ls-remote", "--exit-code", "origin", "feature/b"], cwd=local).returncode != 0

    # Once main is updated, sync includes the merged commit.
    run_git(["fetch", "origin", "main:main"], cwd=local)
    result = runner.invoke(app, ["sync"])
    assert result.exit_code == 0, result.output
    assert run_git(["merge-base", "--is-ancestor", "origin/main", "feature/b"], cwd=local).returncode == 0


def test_sync_dry_run_reports_stale_root(tmp_path):
    local, other = _clone_pair(tmp_path)
    run_git(["checkout", "-b", "feature/b"], cwd=local)
    gx_dir = local / ".git" / "gx"
    gx_dir.mkdir(parents=True, exist_ok=True)
    (gx_dir / "stack.json").write_text(json.dumps({
        "branches": {"feature/b": {"parent": "main", "parent_head": ""}},
        "metadata": {"main_branch": "main"},
    }))
    (other / "x.py").write_text("x\n")
    run_git(["add", "x.py"], cwd=other)
    run_git(["commit", "-m", "x"], cwd=other)
    run_git(["push", "origin", "main"], cwd=other)
    run_git(["fetch", "origin"], cwd=local)  # origin/main known, local main stale

    os.chdir(local)
    result = runner.invoke(app, ["sync", "--dry-run"])
    assert result.exit_code == 0
    assert "Would abort" in result.output


def test_sync_without_push_remote_fails(stacked_repo, monkeypatch):
    monkeypatch.chdir(stacked_repo)
    result = runner.invoke(app, ["sync", "--stack"])
    assert result.exit_code == 1
    assert "Failed to push" in result.output
    assert "Stack sync complete" not in result.output


def test_verify_synced_rejects_an_unknown_commit_count():
    # count_new returns -1 when git can't count. That must fail the check
    # (as in Go), not pass because the branch's own count is non-negative.
    from gx.commands.sync import SyncState, _verify_synced

    class Graph:
        def is_ancestor(self, a: str, b: str) -> bool:
            return True

        def count_new(self, base: str, tip: str) -> int:
            return -1

    state = SyncState(chain=["main", "A"], parents=["", "main"], old_heads={}, own_commits={"A": 1})
    state._heads = {"main": "m", "A": "a"}
    state._graph = Graph()  # type: ignore[assignment]
    assert _verify_synced(state, 1) is not None


def test_restore_old_heads_keeps_work_made_after_the_sync_started(tmp_path, monkeypatch):
    """A failed sync only puts back branches still where this run's rebase left them.

    It used to reset every rewritten branch, including one the user had
    changed since (a resolved conflict plus a new commit), losing that work.
    """
    from gx.commands.sync import SyncState, _restore_old_heads

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return run_git(list(args), cwd=repo).stdout.strip()

    def commit(name):
        (repo / name).write_text(name)
        git("add", name)
        git("commit", "-q", "-m", name)

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Test User")
    git("config", "user.email", "test@example.com")
    commit("base.txt")
    git("checkout", "-q", "-b", "A")
    commit("a.txt")
    git("checkout", "-q", "-b", "B")
    commit("b.txt")
    old_a, old_b = git("rev-parse", "A"), git("rev-parse", "B")
    commit("b2.txt")  # as if this run of sync had rewritten B
    git("checkout", "-q", "A")
    commit("a2.txt")  # the user's own work on A
    new_a = git("rev-parse", "A")
    git("checkout", "-q", "main")

    monkeypatch.chdir(repo)
    state = SyncState(
        chain=["main", "A", "B"], parents=["", "main", "A"],
        old_heads={"main": git("rev-parse", "main"), "A": old_a, "B": old_b},
    )
    state.note_rewritten(["B"])
    assert _restore_old_heads(state) == (["B"], ["A"], [])
    assert git("rev-parse", "A") == new_a
    assert git("rev-parse", "B") == old_b


@pytest.mark.parametrize("edit", [
    lambda d: d["fork_points"].update(A=None),
    lambda d: d["fork_points"].update(A=""),
    lambda d: d["parents"].__setitem__(1, "ghost"),
    lambda d: d["own_commits"].update(A="1"),
    lambda d: d["own_commits"].update(A=True),
    lambda d: d.update(stopped_at="ghost"),
    lambda d: d.update(chain=None),
], ids=["fork-null", "fork-empty", "parent-ghost", "count-string", "count-bool", "stopped-ghost", "chain-null"])
def test_damaged_sync_state_is_refused_cleanly(git_repo, edit):
    # Python crashed with a TypeError or KeyError on these, or read them.
    from gx.commands.sync import _load_state
    from gx.utils.git import GitError

    sha = "a" * 40
    data = {
        "chain": ["main", "A"], "parents": ["", "main"],
        "old_heads": {"main": sha, "A": sha}, "fork_points": {"A": sha}, "own_commits": {"A": 1},
        "leases": {}, "original_branch": "A", "original_sha": sha, "stopped_at": "A",
    }
    path = git_repo / ".git" / "gx" / "sync_state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chdir(git_repo)
    path.write_text(json.dumps(data))
    assert _load_state() is not None
    edit(data)
    path.write_text(json.dumps(data))
    with pytest.raises(GitError, match="can't read"):
        _load_state()
