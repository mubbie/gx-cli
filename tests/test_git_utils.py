"""Tests for gx.utils.git helpers."""

from __future__ import annotations

import subprocess

import pytest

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


@pytest.mark.parametrize("name", ["main", "-root"])
def test_check_upstream_fetches_the_branch_not_a_tag(tmp_path, name):
    """A remote tag named like the root, or a root named like an option, left origin/<root> stale."""
    seed = tmp_path / "seed"
    _git(["init", "-q", "-b", "main", str(seed)], tmp_path)
    _git(["-c", "user.name=T", "-c", "user.email=t@e", "commit", "-q", "--allow-empty", "-m", "base"], seed)
    _git(["update-ref", f"refs/heads/{name}", "HEAD"], seed)
    bare = tmp_path / "origin.git"
    _git(["clone", "-q", "--bare", str(seed), str(bare)], tmp_path)
    local, other = tmp_path / "local", tmp_path / "other"
    for d in (local, other):
        _git(["clone", "-q", str(bare), str(d)], tmp_path)
    _git(["config", f"branch.{name}.remote", "origin"], local)
    _git(["config", f"branch.{name}.merge", f"refs/heads/{name}"], local)
    _git(["update-ref", f"refs/heads/{name}", f"refs/remotes/origin/{name}"], local)
    _git(["push", "-q", "origin", f"refs/remotes/origin/{name}:refs/tags/{name}"], other)
    _git(["-c", "user.name=T", "-c", "user.email=t@e", "commit", "-q", "--allow-empty", "-m", "up"], other)
    _git(["push", "-q", "origin", f"HEAD:refs/heads/{name}"], other)

    status = gitmod.check_upstream(name, fetch=True, cwd=str(local))
    assert status == {"ref": f"origin/{name}", "behind": 1, "fetch_error": ""}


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


def _commit(repo, name, content):
    (repo / name).write_text(content)
    _git(["add", name], repo)
    _git(["commit", "-q", "-m", name], repo)
    return _git(["rev-parse", "HEAD"], repo).stdout.strip()


def test_branch_exists_never_glob_matches(git_repo):
    _git(["branch", "feature-x"], git_repo)
    _git(["tag", "v1"], git_repo)
    assert gitmod.branch_exists("feature-x", cwd=str(git_repo))
    assert not gitmod.branch_exists("feature-*", cwd=str(git_repo))
    assert not gitmod.branch_exists("v1", cwd=str(git_repo))


def test_integrated_recognises_squash_merges(git_repo):
    repo = str(git_repo)
    _git(["checkout", "-q", "-b", "A"], git_repo)
    _commit(git_repo, "a1.txt", "a1\n")
    a_tip = _commit(git_repo, "a2.txt", "a2\n")
    _git(["checkout", "-q", "main"], git_repo)
    assert not gitmod.integrated("main", a_tip, cwd=repo)
    _git(["merge", "-q", "--squash", "A"], git_repo)
    _git(["commit", "-q", "-m", "A squashed"], git_repo)
    assert gitmod.integrated("main", a_tip, cwd=repo)


def test_fork_point_is_the_parent_or_the_merge_base(git_repo, monkeypatch):
    monkeypatch.chdir(git_repo)
    _git(["checkout", "-q", "-b", "A"], git_repo)
    a1 = _commit(git_repo, "a1.txt", "a1\n")
    _git(["checkout", "-q", "-b", "B"], git_repo)
    b1 = _commit(git_repo, "b1.txt", "b1\n")
    assert gitmod.fork_point(b1, a1, gitmod.is_ancestor) == a1
    _git(["checkout", "-q", "A"], git_repo)
    _git(["commit", "-q", "--amend", "-m", "a1 amended"], git_repo)
    amended = _git(["rev-parse", "A"], git_repo).stdout.strip()
    main = _git(["rev-parse", "main"], git_repo).stdout.strip()
    assert gitmod.fork_point(b1, amended, gitmod.is_ancestor) == main


def test_commit_graph_agrees_with_git(git_repo):
    repo = str(git_repo)
    m0 = _git(["rev-parse", "HEAD"], git_repo).stdout.strip()
    _git(["checkout", "-q", "-b", "A"], git_repo)
    a1 = _commit(git_repo, "a1.txt", "a1\n")
    _git(["checkout", "-q", "-b", "B"], git_repo)
    _commit(git_repo, "b1.txt", "b1\n")
    b2 = _commit(git_repo, "b2.txt", "b2\n")
    b1 = _git(["rev-parse", "B~1"], git_repo).stdout.strip()
    _git(["checkout", "-q", "main"], git_repo)
    m1 = _commit(git_repo, "m1.txt", "m1\n")
    _git(["checkout", "-q", "--orphan", "lone"], git_repo)
    lone = _commit(git_repo, "lone.txt", "lone\n")

    graph = gitmod.CommitGraph([a1, b2], m1, cwd=repo)
    commits = [m0, m1, a1, b1, b2, lone]
    for a in commits:
        for b in commits:
            assert graph.is_ancestor(a, b) == gitmod.is_ancestor(a, b, cwd=repo), (a, b)
    for base, tip, want in [(a1, b2, 2), (m0, b2, 3), (m1, b2, 3), (b2, a1, 0), (m0, m1, 0), (lone, b2, 3)]:
        assert graph.count_new(base, tip) == want, (base, tip)


def test_get_current_branch_with_a_tag_of_the_same_name(git_repo):
    # `symbolic-ref --short HEAD` says "heads/main" when a tag main exists.
    import subprocess

    from gx.utils.git import get_current_branch

    subprocess.run(["git", "tag", "main"], cwd=git_repo, check=True)
    assert get_current_branch(cwd=str(git_repo)) == "main"


def test_checkout_branch_named_like_an_option(git_repo):
    # A branch may be named like an option; git read "-weird" as a switch.
    import subprocess

    from gx.utils.git import checkout_branch, get_current_branch

    subprocess.run(["git", "update-ref", "refs/heads/-weird", "HEAD"], cwd=git_repo, check=True)
    checkout_branch("-weird", cwd=str(git_repo))
    assert get_current_branch(cwd=str(git_repo)) == "-weird"


def test_refs_named_like_options(git_repo):
    """rev-parse --verify -root and -feat@{upstream} were read as options."""
    cwd = str(git_repo)
    for ref in ("refs/heads/-root", "refs/tags/-v1", "refs/heads/-feat"):
        _git(["update-ref", ref, "HEAD"], git_repo)
    assert all(gitmod.ref_exists(name, cwd=cwd) for name in ("-root", "-v1", "main"))
    assert not gitmod.ref_exists("-missing", cwd=cwd)
    assert gitmod.branch_ref("-v1", cwd=cwd) == "refs/tags/-v1"
    assert gitmod.get_upstream_ref("-feat", cwd=cwd) == ("", "")
    _git(["remote", "add", "origin", cwd], git_repo)
    _git(["update-ref", "refs/remotes/origin/-feat", "HEAD"], git_repo)
    _git(["config", "branch.-feat.remote", "origin"], git_repo)
    _git(["config", "branch.-feat.merge", "refs/heads/-feat"], git_repo)
    assert gitmod.get_upstream_ref("-feat", cwd=cwd) == ("refs/remotes/origin/-feat", "origin/-feat")
