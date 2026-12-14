"""Tests for gx nuke."""

from __future__ import annotations

import os
import subprocess

import pytest
from typer.testing import CliRunner

from gx.commands.nuke import _match
from gx.main import app

runner = CliRunner()


def run_git(args, cwd):
    return subprocess.run(["git"] + args, capture_output=True, text=True, cwd=cwd)


def test_nuke_branch(git_repo_with_branches):
    repo = git_repo_with_branches
    os.chdir(repo)
    result = runner.invoke(app, ["nuke", "feature/auth"], input="y\n")
    assert result.exit_code == 0
    assert "Deleted" in result.output

    # Verify branch is gone
    branches = run_git(["branch", "--list", "feature/auth"], cwd=repo)
    assert "feature/auth" not in branches.stdout


def test_nuke_current_branch(git_repo_with_branches):
    repo = git_repo_with_branches
    os.chdir(repo)
    # Switch to feature/auth first
    run_git(["checkout", "feature/auth"], cwd=repo)
    result = runner.invoke(app, ["nuke", "feature/auth"])
    assert result.exit_code != 0 or "current branch" in result.output.lower()


def test_nuke_head_branch(git_repo_with_branches):
    repo = git_repo_with_branches
    os.chdir(repo)
    result = runner.invoke(app, ["nuke", "main"])
    assert result.exit_code != 0 or "HEAD branch" in result.output


def test_nuke_nonexistent(git_repo):
    os.chdir(git_repo)
    result = runner.invoke(app, ["nuke", "does-not-exist"])
    assert result.exit_code != 0


def test_nuke_dry_run(git_repo_with_branches):
    repo = git_repo_with_branches
    os.chdir(repo)
    result = runner.invoke(app, ["nuke", "feature/auth", "--dry-run"])
    assert result.exit_code == 0
    assert "DRY RUN" in result.output

    # Branch should still exist
    branches = run_git(["branch", "--list", "feature/auth"], cwd=repo)
    assert "feature/auth" in branches.stdout


def test_nuke_local_only(git_repo_with_branches):
    repo = git_repo_with_branches
    os.chdir(repo)
    result = runner.invoke(app, ["nuke", "feature/auth", "--local"], input="y\n")
    assert result.exit_code == 0
    assert "Deleted" in result.output



def test_nuke_orphans_exits_1_when_a_delete_fails(git_repo, monkeypatch):
    """--orphans must report a failed delete like the Go CLI does."""
    from gx.utils import stack as stack_mod

    run_git(["branch", "stray"], git_repo)
    run_git(["worktree", "add", "-q", str(git_repo.parent / "wt"), "stray"], git_repo)
    monkeypatch.chdir(git_repo)
    orphan = stack_mod.BranchNode(name="stray", is_orphan=True)
    monkeypatch.setattr(stack_mod, "build_branch_stack", lambda: stack_mod.BranchStack(orphans=[orphan]))
    result = runner.invoke(app, ["nuke", "--orphans", "--yes"])
    assert result.exit_code == 1, result.output
    assert "Failed to delete stray" in result.output


# Results of Go's filepath.Match for the same pattern and name.
@pytest.mark.parametrize("pattern,name,expected", [
    ("tmp/*", "tmp/one", True),
    ("tmp/*", "tmp/deep/two", False),
    ("feat*", "feature/x", False),
    ("feat*", "feature", True),
    ("v?", "v1", True),
    ("v?", "v/", False),
    ("[ab]x", "ax", True),
    ("[^ab]x", "cx", True),
    ("[^ab]x", "ax", False),
    ("[a-c]1", "b1", True),
    ("[a-c]1", "d1", False),
    ("\\*", "*", True),
    ("\\*", "a", False),
    ("[", "[x", False),
    ("[]a]", "a", False),
    ("a[", "a[x", False),
    ("[!a]", "!", True),
    ("[!a]", "b", False),
    ("x.y", "xzy", False),
    ("a+b", "a+b", True),
    ("[/]", "/", True),
    ("[^a]", "/", True),
    ("[c-a]", "b", False),
])
def test_globs_match_like_go(pattern, name, expected):
    assert bool(_match(pattern, [name])) is expected
