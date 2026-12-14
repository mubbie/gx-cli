"""Tests for gx.utils.git helpers."""

from __future__ import annotations

import subprocess

from gx.utils import git as gitmod


def _git(args, cwd):
    return subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True, check=True)


def test_head_branch_uses_local_origin_head_without_network(git_repo, monkeypatch):
    """get_head_branch must not run `git remote show origin` (a network call)."""
    _git(["checkout", "-b", "develop"], git_repo)
    _git(["remote", "add", "origin", "https://invalid.example/never-contacted.git"], git_repo)
    _git(["update-ref", "refs/remotes/origin/develop", "HEAD"], git_repo)
    _git(["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/develop"], git_repo)

    calls = []
    real = gitmod.run_git

    def spy(args, *a, **kw):
        calls.append(args)
        return real(args, *a, **kw)

    monkeypatch.setattr(gitmod, "run_git", spy)
    assert gitmod.get_head_branch(cwd=str(git_repo)) == "develop"
    assert not any(c[:2] == ["remote", "show"] for c in calls)


def test_head_branch_falls_back_to_common_names(git_repo):
    assert gitmod.get_head_branch(cwd=str(git_repo)) == "main"


def test_check_upstream_without_remote(git_repo):
    status = gitmod.check_upstream("main", fetch=True, cwd=str(git_repo))
    assert status == {"ref": "", "behind": 0, "fetch_error": ""}
