"""Shared test fixtures for gx tests."""

from __future__ import annotations

import subprocess

import pytest


@pytest.fixture
def git_repo(tmp_path):
    """Create a temporary git repo with an initial commit."""
    repo = tmp_path / "test-repo"
    repo.mkdir()

    def run(args, cwd=repo):
        result = subprocess.run(
            ["git"] + args,
            capture_output=True,
            text=True,
            cwd=cwd,
        )
        return result

    run(["init", "-b", "main"])
    run(["config", "user.name", "Test User"])
    run(["config", "user.email", "test@example.com"])

    # Initial commit
    readme = repo / "README.md"
    readme.write_text("# Test\n")
    run(["add", "README.md"])
    run(["commit", "-m", "Initial commit"])

    return repo


@pytest.fixture
def git_repo_with_branches(git_repo):
    """Create a repo with multiple branches."""
    repo = git_repo

    def run(args):
        return subprocess.run(
            ["git"] + args,
            capture_output=True,
            text=True,
            cwd=repo,
        )

    # Create feature branch
    run(["checkout", "-b", "feature/auth"])
    (repo / "auth.py").write_text("# Auth module\n")
    run(["add", "auth.py"])
    run(["commit", "-m", "Add auth module"])

    # Create another branch
    run(["checkout", "main"])
    run(["checkout", "-b", "feature/search"])
    (repo / "search.py").write_text("# Search module\n")
    run(["add", "search.py"])
    run(["commit", "-m", "Add search module"])

    # Go back to main
    run(["checkout", "main"])

    return repo


@pytest.fixture
def unauthorized_remote():
    """URL of a local HTTP git remote that answers every request with 401."""
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def _deny(self):
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="test"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_POST = _deny

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/repo.git"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def no_credentials(monkeypatch, tmp_path):
    """Keep credential helpers and askpass programs out of the test."""
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "empty-gitconfig"))
    for var in ("GIT_ASKPASS", "SSH_ASKPASS", "GIT_TERMINAL_PROMPT"):
        monkeypatch.delenv(var, raising=False)
