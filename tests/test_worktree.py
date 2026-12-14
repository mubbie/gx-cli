"""Regression tests: gx must work inside linked git worktrees (.git is a file)."""

from __future__ import annotations

import os
import subprocess

from typer.testing import CliRunner

from gx.main import app
from gx.utils.git import get_common_dir, get_git_dir
from gx.utils.stack import get_parent

runner = CliRunner()


def _worktree(git_repo, tmp_path):
    wt = tmp_path / "wt"
    subprocess.run(
        ["git", "worktree", "add", "-b", "feat", str(wt)],
        cwd=git_repo, capture_output=True, text=True, check=True,
    )
    return wt


def test_git_dirs_in_worktree(git_repo, tmp_path):
    wt = _worktree(git_repo, tmp_path)
    common = os.path.realpath(get_common_dir(cwd=str(wt)))
    assert common == os.path.realpath(git_repo / ".git")
    assert os.path.realpath(get_git_dir(cwd=str(wt))) != common


def test_stack_in_worktree_shares_config(git_repo, tmp_path):
    wt = _worktree(git_repo, tmp_path)
    os.chdir(wt)
    result = runner.invoke(app, ["stack", "feat2", "feat"])
    assert result.exit_code == 0, result.output
    assert get_parent("feat2") == "feat"
    assert (git_repo / ".git" / "gx" / "stack.json").exists()

    os.chdir(git_repo)
    assert get_parent("feat2") == "feat"


def test_undo_detects_merge_in_worktree(git_repo, tmp_path):
    wt = _worktree(git_repo, tmp_path)
    # Simulate a merge in progress in the worktree's own git dir.
    gd = get_git_dir(cwd=str(wt))
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=wt, capture_output=True, text=True).stdout.strip()
    with open(os.path.join(gd, "MERGE_HEAD"), "w") as f:
        f.write(head + "\n")
    os.chdir(wt)
    result = runner.invoke(app, ["undo", "--dry-run"])
    assert result.exit_code == 0
    assert "merge conflict in progress" in result.output


def test_merged_branches_strip_worktree_marker(git_repo, tmp_path):
    """`git branch --merged` prefixes worktree-checked-out branches with '+ '."""
    from gx.utils.git import get_merged_branches

    _worktree(git_repo, tmp_path)  # checks out new branch "feat" (merged into main)
    merged = get_merged_branches("main", cwd=str(git_repo))
    assert "feat" in merged
    assert not any(name.startswith(("+", "*")) for name in merged)
