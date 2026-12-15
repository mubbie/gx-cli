"""Tests for gx view."""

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
    repo = tmp_path / "view-repo"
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

    git("checkout", "feature/a")
    return repo


def test_view_on_stacked_branch(stacked_repo):
    os.chdir(stacked_repo)
    result = runner.invoke(app, ["view"])
    assert result.exit_code == 0
    assert "main" in result.output
    assert "feature/a" in result.output
    assert "feature/b" in result.output


def test_view_on_trunk(stacked_repo):
    os.chdir(stacked_repo)
    run_git(["checkout", "main"], cwd=stacked_repo)
    result = runner.invoke(app, ["view"])
    assert result.exit_code == 0
    assert "trunk" in result.output
    assert "feature/a" in result.output


def test_view_untracked_branch(git_repo):
    os.chdir(git_repo)
    run_git(["checkout", "-b", "experiment/thing"], cwd=git_repo)
    (git_repo / "x.py").write_text("x\n")
    run_git(["add", "x.py"], cwd=git_repo)
    run_git(["commit", "-m", "x"], cwd=git_repo)
    result = runner.invoke(app, ["view"])
    assert result.exit_code == 0
    assert "not part of a stack" in result.output


def test_view_not_git_repo(tmp_path):
    os.chdir(tmp_path)
    result = runner.invoke(app, ["view"])
    assert result.exit_code != 0


@pytest.mark.parametrize("metadata", [{"main_branch": ""}, {}])
def test_view_compares_against_the_head_branch_without_a_trunk(git_repo, metadata):
    # An empty or missing main_branch left out the comparison (Go uses the
    # head branch).
    os.chdir(git_repo)
    run_git(["branch", "-m", "main", "master"], cwd=git_repo)
    run_git(["checkout", "-q", "-b", "feature"], cwd=git_repo)
    gx_dir = git_repo / ".git" / "gx"
    gx_dir.mkdir(parents=True, exist_ok=True)
    (gx_dir / "stack.json").write_text(json.dumps({"branches": {}, "metadata": metadata}))
    result = runner.invoke(app, ["view"])
    assert result.exit_code == 0
    assert "vs master:" in result.output
