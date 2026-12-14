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


def test_run_git_fails_fast_when_a_remote_wants_a_password(git_repo, unauthorized_remote, no_credentials):
    import time

    import pytest

    start = time.monotonic()
    with pytest.raises(gitmod.GitError) as exc:
        gitmod.run_git(["ls-remote", unauthorized_remote], cwd=str(git_repo))
    assert time.monotonic() - start < 20
    assert "terminal prompts disabled" in str(exc.value)
    assert gitmod.AUTH_HINT in str(exc.value)


def test_force_push_explains_missing_credentials(git_repo, unauthorized_remote, no_credentials):
    _git(["remote", "add", "origin", unauthorized_remote], git_repo)
    result = gitmod.force_push_branches(["main"], cwd=str(git_repo))
    assert result["main"] is not None and gitmod.AUTH_HINT in result["main"]


def test_git_never_waits_for_an_editor(git_repo, monkeypatch):
    for var in ("GIT_EDITOR", "VISUAL", "EDITOR"):
        monkeypatch.setenv(var, "sh -c 'sleep 60'")
    result = gitmod.run_git_process(["commit", "--amend"], cwd=str(git_repo), timeout=20)
    assert result.returncode == 0, result.stderr


def test_branch_exists_never_glob_matches(git_repo):
    _git(["branch", "feature-x"], git_repo)
    _git(["tag", "v1"], git_repo)
    assert gitmod.branch_exists("feature-x", cwd=str(git_repo))
    assert not gitmod.branch_exists("feature-*", cwd=str(git_repo))
    assert not gitmod.branch_exists("v1", cwd=str(git_repo))
