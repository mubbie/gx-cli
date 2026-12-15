"""Regression tests for commands that rewrite history or delete branches."""

from __future__ import annotations

import json
import os
import subprocess

import pytest
from typer.testing import CliRunner

from gx.main import app
from gx.utils import git as gitmod

runner = CliRunner()


def git(cwd, *args):
    # The caller's editor (GIT_EDITOR overrides core.editor) must not run,
    # e.g. for rebase --continue.
    env = {**os.environ, "GIT_EDITOR": "true"}
    r = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    assert r.returncode == 0, f"git {args}: {r.stderr}"
    return r.stdout.strip()


def commit(cwd, name, content=None):
    path = cwd / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if content is not None else f"{name}\n")
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", f"add {name}")


def subjects(cwd, rng):
    return git(cwd, "log", "--format=%s", rng).splitlines()


def write_stack(cwd, rel):
    branches = {c: {"parent": p, "parent_head": git(cwd, "rev-parse", p)} for c, p in rel.items()}
    d = cwd / ".git" / "gx"
    d.mkdir(parents=True, exist_ok=True)
    (d / "stack.json").write_text(json.dumps({"branches": branches, "metadata": {"main_branch": "main"}}))


def read_stack(cwd):
    return json.loads((cwd / ".git" / "gx" / "stack.json").read_text())["branches"]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A clone of a bare origin with one pushed commit on main; cwd is the clone."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git(tmp_path, "clone", "-q", str(origin), str(work))
    git(work, "config", "user.name", "Test User")
    git(work, "config", "user.email", "test@example.com")
    git(work, "checkout", "-q", "-b", "main")
    commit(work, "README.md")
    git(work, "push", "-q", "-u", "origin", "main")
    monkeypatch.chdir(work)
    return work


def test_sync_rebases_siblings_onto_their_own_parent(repo):
    """--update-refs from the tip skipped sibling B; Go's fallback rebased C onto B."""
    git(repo, "checkout", "-q", "-b", "A")
    commit(repo, "a.txt")
    git(repo, "checkout", "-q", "-b", "B")
    commit(repo, "b.txt")
    git(repo, "checkout", "-q", "-b", "C", "A")
    commit(repo, "c.txt")
    write_stack(repo, {"A": "main", "B": "A", "C": "A"})
    git(repo, "push", "-q", "origin", "A", "B", "C")
    git(repo, "checkout", "-q", "main")
    commit(repo, "m2.txt")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "A")

    result = runner.invoke(app, ["sync", "--no-fetch"])
    assert result.exit_code == 0, result.output
    assert subjects(repo, "main..B") == ["add b.txt", "add a.txt"]
    assert subjects(repo, "main..C") == ["add c.txt", "add a.txt"]
    stack = read_stack(repo)
    assert stack["B"]["parent_head"] == stack["C"]["parent_head"] == git(repo, "rev-parse", "A")
    assert git((repo.parent / "origin.git"), "rev-parse", "B") == git(repo, "rev-parse", "B")


def test_sync_refuses_missing_root(repo):
    git(repo, "checkout", "-q", "-b", "A")
    commit(repo, "a.txt")
    git(repo, "checkout", "-q", "-b", "B")
    commit(repo, "b.txt")
    write_stack(repo, {"B": "A"})
    git(repo, "branch", "-q", "-D", "A")
    before = git(repo, "rev-parse", "B")
    result = runner.invoke(app, ["sync", "--no-fetch"])
    assert result.exit_code == 1
    assert "does not exist" in result.output
    assert git(repo, "rev-parse", "B") == before


def test_down_never_checks_out_a_path(repo):
    commit(repo, "docs/guide.md")
    git(repo, "checkout", "-q", "-b", "docs")
    git(repo, "checkout", "-q", "-b", "feature")
    write_stack(repo, {"docs": "main", "feature": "docs"})
    git(repo, "branch", "-q", "-D", "docs")
    (repo / "docs" / "guide.md").write_text("unsaved work\n")

    result = runner.invoke(app, ["down"])
    assert result.exit_code == 1
    assert (repo / "docs" / "guide.md").read_text() == "unsaved work\n"


def test_undo_after_checkout_only_touches_current_branch(repo):
    git(repo, "checkout", "-q", "-b", "feat")
    commit(repo, "feat.txt")
    git(repo, "checkout", "-q", "main")
    commit(repo, "two.txt")
    git(repo, "commit", "-q", "--amend", "-m", "two amended")
    git(repo, "checkout", "-q", "feat")

    result = runner.invoke(app, ["undo"], input="y\n")
    assert result.exit_code == 0, result.output
    assert subjects(repo, "feat") == ["add README.md"]
    assert git(repo, "status", "--porcelain") == "A  feat.txt"
    assert subjects(repo, "main") == ["two amended", "add README.md"]


def test_undo_merge_commit_keeps_uncommitted_work(repo):
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "side.txt")
    git(repo, "checkout", "-q", "main")
    commit(repo, "m1.txt")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    (repo / "README.md").write_text("local edit\n")

    result = runner.invoke(app, ["undo"], input="y\n")
    assert result.exit_code == 0, result.output
    assert (repo / "README.md").read_text() == "local edit\n"
    assert subjects(repo, "-1") == ["add m1.txt"]


def test_undo_initial_commit_is_not_offered(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.name", "T")
    git(tmp_path, "config", "user.email", "t@example.com")
    commit(tmp_path, "first.txt")
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["undo"], input="y\n")
    assert "Nothing to undo" in result.output
    assert subjects(tmp_path, "HEAD") == ["add first.txt"]


def test_redo_is_non_destructive(repo):
    commit(repo, "c2.txt")
    assert runner.invoke(app, ["undo"], input="y\n").exit_code == 0
    (repo / "README.md").write_text("edited after undo\n")
    result = runner.invoke(app, ["redo"], input="y\n")
    assert result.exit_code == 0, result.output
    assert subjects(repo, "-1") == ["add c2.txt"]
    assert (repo / "README.md").read_text() == "edited after undo\n"

    git(repo, "checkout", "-q", "--", "README.md")
    (repo / "staged.txt").write_text("s\n")
    (repo / "untracked.txt").write_text("u\n")
    git(repo, "add", "staged.txt")
    assert runner.invoke(app, ["undo"], input="y\n").exit_code == 0
    assert runner.invoke(app, ["redo"], input="y\n").exit_code == 0
    assert git(repo, "status", "--porcelain").splitlines() == ["A  staged.txt", "?? untracked.txt"]


def test_redo_of_aborted_rebase_is_refused(repo):
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "f.txt", "side\n")
    git(repo, "checkout", "-q", "main")
    commit(repo, "f.txt", "main\n")
    subprocess.run(["git", "rebase", "side"], cwd=repo, capture_output=True)
    assert runner.invoke(app, ["undo"], input="y\n").exit_code == 0
    (repo / "README.md").write_text("keep me\n")
    result = runner.invoke(app, ["redo"], input="y\n")
    assert "can't be redone" in result.output
    assert (repo / "README.md").read_text() == "keep me\n"


def test_undo_history_shows_latest_entries(repo):
    hist = repo / ".git" / "gx" / "undo_history.json"
    hist.parent.mkdir(parents=True, exist_ok=True)
    entries = [{"action_detected": "commit", "description": f"entry {i}", "undone": False} for i in range(15)]
    hist.write_text(json.dumps({"entries": entries}))
    result = runner.invoke(app, ["undo", "--history"])
    assert "entry 14" in result.output
    assert "entry 0" not in result.output


def test_retarget_refuses_own_descendant(repo):
    git(repo, "checkout", "-q", "-b", "A")
    commit(repo, "a.txt")
    git(repo, "checkout", "-q", "-b", "B")
    commit(repo, "b.txt")
    write_stack(repo, {"A": "main", "B": "A"})
    before = git(repo, "rev-parse", "A")
    result = runner.invoke(app, ["retarget", "A", "B"], input="y\n")
    assert result.exit_code == 1
    assert git(repo, "rev-parse", "A") == before
    assert read_stack(repo)["A"]["parent"] == "main"


def test_nuke_keeps_remote_when_local_delete_fails(repo, tmp_path):
    git(repo, "branch", "wip")
    git(repo, "push", "-q", "origin", "wip")
    git(repo, "worktree", "add", "-q", str(tmp_path / "wt"), "wip")
    runner.invoke(app, ["nuke", "wip", "--yes"], input="y\n")
    assert git((repo.parent / "origin.git"), "branch", "--list", "wip") != ""


def test_nuke_reparents_children(repo):
    git(repo, "checkout", "-q", "-b", "A")
    commit(repo, "a.txt")
    git(repo, "checkout", "-q", "-b", "B")
    commit(repo, "b.txt")
    write_stack(repo, {"A": "main", "B": "A"})
    git(repo, "checkout", "-q", "main")
    result = runner.invoke(app, ["nuke", "A", "--local"], input="y\n")
    assert result.exit_code == 0, result.output
    assert read_stack(repo) == {"B": {"parent": "main", "parent_head": read_stack(repo)["B"]["parent_head"]}}


def test_clean_deleted_reparents_children(repo):
    from gx.utils.stack import clean_deleted_branches

    for name, parent in (("A", "main"), ("B", "A"), ("C", "B")):
        git(repo, "checkout", "-q", "-b", name, parent)
        commit(repo, f"{name}.txt")
    write_stack(repo, {"A": "main", "B": "A", "C": "B"})
    git(repo, "checkout", "-q", "main")
    git(repo, "branch", "-q", "-D", "A", "B")
    clean_deleted_branches()
    assert {k: v["parent"] for k, v in read_stack(repo).items()} == {"C": "main"}


def test_graph_is_read_only(repo):
    """graph used to auto-detect parents for every branch (O(n^2) git calls) and save them."""
    git(repo, "branch", "untracked-1")
    git(repo, "branch", "untracked-2")
    git(repo, "checkout", "-q", "-b", "A")
    commit(repo, "a.txt")
    write_stack(repo, {"A": "main"})
    before = (repo / ".git" / "gx" / "stack.json").read_text()
    result = runner.invoke(app, ["graph"])
    assert result.exit_code == 0, result.output
    assert (repo / ".git" / "gx" / "stack.json").read_text() == before


def test_mutating_git_commands_are_never_killed_by_timeout(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen[cmd[1]] = kwargs.get("timeout")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(gitmod.subprocess, "run", fake_run)
    for sub in ("rebase", "push", "checkout", "reset", "commit", "fetch", "rev-parse"):
        gitmod.run_git([sub])
    assert all(seen[s] is None for s in ("rebase", "push", "checkout", "reset", "commit", "fetch"))
    assert seen["rev-parse"] == 30


def test_parse_push_porcelain():
    out = (
        "To ../origin.git\n"
        "+\trefs/heads/a:refs/heads/a\tabc...def (forced update)\n"
        "=\trefs/heads/b:refs/heads/b\t[up to date]\n"
        "!\trefs/heads/c:refs/heads/c\t[rejected] (stale info)\n"
        "Done\n"
    )
    assert gitmod.parse_push_porcelain(out) == {
        "refs/heads/a": None,
        "refs/heads/b": None,
        "refs/heads/c": "[rejected] (stale info)",
    }


def test_force_push_does_not_overwrite_unseen_remote_commits(repo, tmp_path):
    """A background fetch must not let sync clobber a commit someone else pushed."""
    git(repo, "checkout", "-q", "-b", "B")
    commit(repo, "b.txt")
    git(repo, "push", "-q", "-u", "origin", "B")
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str((repo.parent / "origin.git")), str(other))
    git(other, "config", "user.name", "Other")
    git(other, "config", "user.email", "o@example.com")
    git(other, "checkout", "-q", "B")
    commit(other, "theirs.txt")
    git(other, "push", "-q", "origin", "B")
    theirs = git(other, "rev-parse", "B")
    git(repo, "fetch", "-q", "origin")  # e.g. an IDE's auto-fetch
    leases = gitmod.integrated_remote_tips(gitmod.get_local_branch_heads(), ["B"])
    assert leases == {}
    git(repo, "commit", "-q", "--amend", "-m", "rewritten")

    result = gitmod.force_push_branches(["B"], expect=leases)
    if gitmod.get_git_version()[:2] >= (2, 30):
        assert result["B"] is not None
        assert git((repo.parent / "origin.git"), "rev-parse", "B") == theirs


def test_force_push_works_after_reflog_expiry(repo):
    """git expires reflog entries after 90 days; old branches must still sync."""
    git(repo, "checkout", "-q", "-b", "B")
    commit(repo, "b.txt")
    git(repo, "push", "-q", "-u", "origin", "B")
    git(repo, "reflog", "expire", "--expire=now", "--all")
    leases = gitmod.integrated_remote_tips(gitmod.get_local_branch_heads(), ["B"])
    git(repo, "commit", "-q", "--amend", "-m", "rewritten")

    assert gitmod.force_push_branches(["B"], expect=leases) == {"B": None}
    assert git(repo.parent / "origin.git", "rev-parse", "B") == git(repo, "rev-parse", "B")


def test_undo_amended_merge_restores_the_merge(repo):
    git(repo, "checkout", "-q", "-b", "side")
    commit(repo, "side.txt")
    git(repo, "checkout", "-q", "main")
    commit(repo, "m1.txt")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    merge = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-q", "--amend", "-m", "merge side (amended)")
    result = runner.invoke(app, ["undo"], input="y\n")
    assert result.exit_code == 0, result.output
    assert git(repo, "rev-parse", "HEAD") == merge


def test_redo_refuses_a_different_branch(repo):
    commit(repo, "c2.txt")
    assert runner.invoke(app, ["undo"], input="y\n").exit_code == 0
    git(repo, "stash", "-q")
    git(repo, "checkout", "-q", "-b", "other")
    before = git(repo, "rev-parse", "other")
    result = runner.invoke(app, ["redo"], input="y\n")
    assert result.exit_code == 1, result.output
    assert git(repo, "rev-parse", "other") == before


def test_redo_without_recorded_index_refuses(repo):
    (repo / "staged.txt").write_text("s\n")
    git(repo, "add", "staged.txt")
    assert runner.invoke(app, ["undo"], input="y\n").exit_code == 0
    hist = repo / ".git" / "gx" / "undo_history.json"
    data = json.loads(hist.read_text())
    del data["entries"][-1]["index_tree"]
    hist.write_text(json.dumps(data))
    (repo / "untracked.txt").write_text("u\n")
    result = runner.invoke(app, ["redo"], input="y\n")
    assert result.exit_code == 1, result.output
    assert git(repo, "status", "--porcelain").splitlines() == ["?? staged.txt", "?? untracked.txt"]


def test_undo_refuses_unmerged_index(repo):
    (repo / "README.md").write_text("stashed\n")
    git(repo, "stash", "-q")
    commit(repo, "README.md", "committed\n")
    assert subprocess.run(["git", "stash", "pop"], cwd=repo, capture_output=True).returncode != 0
    result = runner.invoke(app, ["undo"], input="y\n")
    assert result.exit_code == 1, result.output
    assert "unresolved conflicts" in result.output
    assert git(repo, "status", "--porcelain") == "UU README.md"


def test_undo_and_redo_staged_files_before_first_commit(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("a\n")
    git(tmp_path, "add", "a.txt")
    monkeypatch.chdir(tmp_path)
    assert runner.invoke(app, ["undo"], input="y\n").exit_code == 0
    assert git(tmp_path, "status", "--porcelain") == "?? a.txt"
    result = runner.invoke(app, ["redo"], input="y\n")
    assert result.exit_code == 0, result.output
    assert git(tmp_path, "status", "--porcelain") == "A  a.txt"


def test_messages_keep_square_brackets(capsys):
    # Rich took git's "[rejected]" (and usage text like "[branch]") for markup
    # and dropped it from warnings and errors.
    from gx.utils.display import print_dry_run, print_error, print_warning

    print_warning("Failed to push main: ! [rejected] main -> main (fetch first)")
    print_error("Usage: gx retarget [branch] <new-target>")
    print_dry_run(["Would run: git log [x]"])
    out = capsys.readouterr().out
    assert "[rejected]" in out
    assert "[branch]" in out
    assert "[x]" in out


def _stop_in_b_after_pushing_a(repo):
    """main -> A (a1, a2) -> B (b1): b1 edits the file a2 adds; the sync pushes A and stops in B."""
    git(repo, "checkout", "-q", "-b", "A")
    commit(repo, "a1.txt")
    commit(repo, "a2.txt")
    git(repo, "checkout", "-q", "-b", "B")
    (repo / "a2.txt").write_text("a2.txt\nedited by b1\n")
    commit(repo, "cf.txt", "from B\n")
    git(repo, "add", "a2.txt")
    git(repo, "commit", "-q", "--amend", "--no-edit")
    write_stack(repo, {"A": "main", "B": "A"})
    git(repo, "push", "-q", "origin", "A", "B")
    git(repo, "checkout", "-q", "main")
    commit(repo, "cf.txt", "from main\n")
    git(repo, "push", "-q", "origin", "main")
    git(repo, "checkout", "-q", "B")
    result = runner.invoke(app, ["sync", "--no-fetch"])
    assert result.exit_code == 1 and "Sync stopped at B." in result.output, result.output
    (repo / "cf.txt").write_text("resolved\n")
    git(repo, "add", "cf.txt")
    git(repo, "rebase", "--continue")


def test_sync_again_after_two_stops_keeps_a_dropped_parent_commit(repo):
    # After a second stop in B, which saved only A's new tip, an aborted
    # rebase and a third gx sync put a2, dropped from A, back into B and
    # force-pushed it.
    _stop_in_b_after_pushing_a(repo)
    git(repo, "checkout", "-q", "A")
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    pushed_b = git(repo, "ls-remote", "origin", "refs/heads/B")
    for _ in range(2):
        result = runner.invoke(app, ["sync", "--no-fetch"])
        assert result.exit_code == 1 and "Sync stopped at B." in result.output, result.output
        assert git(repo, "diff", "--name-only", "--diff-filter=U") == "a2.txt"
        git(repo, "rebase", "--abort")
    assert git(repo, "ls-remote", "origin", "refs/heads/B") == pushed_b


def test_sync_that_changes_nothing_keeps_a_stopped_sync(repo):
    # A fresh gx sync deleted the stopped sync's state before it started, then
    # failed with "Nothing was changed."; the next sync then planned B from
    # the parent_head recorded before the first one and pushed a2 again.
    _stop_in_b_after_pushing_a(repo)
    git(repo, "checkout", "-q", "A")
    git(repo, "reset", "-q", "--hard", "HEAD~1")
    state = repo / ".git" / "gx" / "sync_state.json"
    saved = state.read_text()
    (repo / ".git" / "index.lock").write_text("")
    result = runner.invoke(app, ["sync", "--no-fetch"])
    (repo / ".git" / "index.lock").unlink()
    assert result.exit_code == 1 and "Nothing was changed." in result.output, result.output
    assert state.read_text() == saved
    result = runner.invoke(app, ["sync", "--no-fetch"])
    assert result.exit_code == 1 and "Sync stopped at B." in result.output, result.output
    assert git(repo, "diff", "--name-only", "--diff-filter=U") == "a2.txt"
