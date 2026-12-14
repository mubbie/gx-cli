"""Text from git (commit messages, author names, paths) is printed as is, never as Rich markup."""

from __future__ import annotations

import subprocess

import pytest
from typer.testing import CliRunner

from gx.main import app

runner = CliRunner()

MESSAGE = "fix [/] and [WIP] bug [bold]x"
AUTHOR = "[/]Eve [b]"


def _git(args, cwd):
    return subprocess.run(["git"] + args, capture_output=True, text=True, cwd=cwd, check=True)


@pytest.fixture
def markup_repo(git_repo, monkeypatch):
    _git(["checkout", "-q", "-b", "feat"], git_repo)
    (git_repo / "[red]f.txt").write_text("f\n")
    _git(["add", "--", "[red]f.txt"], git_repo)
    _git(["-c", f"user.name={AUTHOR}", "commit", "-q", "-m", MESSAGE], git_repo)
    (git_repo / "s.txt").write_text("s\n")
    _git(["add", "s.txt"], git_repo)
    _git(["stash", "push", "-q", "-m", "[/] stash [WIP]"], git_repo)
    monkeypatch.chdir(git_repo)
    return git_repo


@pytest.mark.parametrize("args, shown", [
    (["context"], MESSAGE),
    (["drift"], MESSAGE),
    (["oops", "-m", "new [/] msg", "--dry-run"], MESSAGE),
    (["undo"], MESSAGE),
    (["handoff"], MESSAGE),
    (["recap", "--all"], MESSAGE),
    (["who"], AUTHOR),
    (["who", "--", "[red]f.txt"], AUTHOR),
    (["shelf", "list"], "[/] stash [WIP]"),
])
def test_markup_like_text_is_printed_as_is(markup_repo, args, shown):
    result = runner.invoke(app, args, input="n\n")
    assert result.exception is None or isinstance(result.exception, SystemExit), result.exception
    assert result.exit_code == 0, result.output
    assert shown in result.output


def test_nuke_shows_a_markup_like_message(markup_repo):
    _git(["checkout", "-q", "main"], markup_repo)
    result = runner.invoke(app, ["nuke", "feat"], input="n\n")
    assert result.exit_code == 0, result.output
    assert "[WIP]" in result.output
