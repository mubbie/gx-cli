"""Shared git helpers used across gx commands."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from datetime import datetime, timezone
from typing import Callable, NamedTuple


class GitError(Exception):
    """Raised when a git command fails."""


# Commands that change the repository (or talk to a remote) must never be
# killed by a timeout: a SIGKILLed rebase, reset or checkout can leave a
# half-applied operation and a stale index.lock behind.
_NO_TIMEOUT = frozenset({
    "am", "branch", "checkout", "cherry-pick", "clone", "commit", "fetch", "gc", "merge", "pull",
    "push", "read-tree", "rebase", "remote", "reset", "restore", "revert", "stash", "switch",
    "update-ref", "worktree",
})
_QUERY_TIMEOUT = 30


# gx captures git's output and never hands it the terminal, so a credential
# prompt or an editor would wait forever for input nobody can type. With these
# set (and stdin closed) git fails at once and says why instead.
_NON_INTERACTIVE_ENV = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_EDITOR": "true",
    "GIT_SEQUENCE_EDITOR": ":",
}

AUTH_HINT = (
    "gx runs git without a terminal, so git can't ask for a username or password. "
    "Set up a credential helper or an SSH key for this remote, or run the git command yourself once to sign in."
)


def git_env() -> dict[str, str]:
    """The environment for a non-interactive git command."""
    env = dict(os.environ)
    env.update(_NON_INTERACTIVE_ENV)
    return env


def with_auth_hint(message: str) -> str:
    """Explain a failure caused by git needing a password it may not prompt for."""
    if "terminal prompts disabled" in message:
        return f"{message}\n{AUTH_HINT}"
    return message


def run_git_process(
    args: list[str], cwd: str | None = None, timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run git non-interactively and return the completed process (text output)."""
    return subprocess.run(
        ["git"] + args,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        text=True,
        cwd=cwd,
        timeout=timeout,
        encoding="utf-8",
        errors="replace",
        env=git_env(),
    )


def run_git(args: list[str], cwd: str | None = None, check: bool = True) -> str:
    """Run a git command and return stdout. Raises GitError on failure if check=True."""
    timeout = None if args and args[0] in _NO_TIMEOUT else _QUERY_TIMEOUT
    try:
        result = run_git_process(args, cwd=cwd, timeout=timeout)
        if check and result.returncode != 0:
            stderr = result.stderr.strip()
            raise GitError(with_auth_hint(stderr) or f"git {' '.join(args)} failed with code {result.returncode}")
        return result.stdout.strip()
    except FileNotFoundError:
        raise GitError("git is not installed or not in PATH")
    except subprocess.TimeoutExpired:
        raise GitError(f"git {' '.join(args)} timed out after {_QUERY_TIMEOUT} seconds")


def git_succeeds(args: list[str], cwd: str | None = None) -> bool:
    """True if the git command exits 0 (for checks like merge-base --is-ancestor)."""
    return run_git_process(args, cwd=cwd, timeout=_QUERY_TIMEOUT).returncode == 0


def ensure_git_repo(cwd: str | None = None) -> None:
    """Raise GitError if not inside a git repository."""
    try:
        run_git(["rev-parse", "--is-inside-work-tree"], cwd=cwd)
    except GitError:
        raise GitError("Not a git repository. Run this from inside a git project.")


def get_current_branch(cwd: str | None = None) -> str:
    """Return the current branch name. Raises GitError if in detached HEAD."""
    # The full ref: --short returns "heads/<name>" when a tag has the same name.
    ref = run_git(["symbolic-ref", "-q", "HEAD"], cwd=cwd, check=False)
    branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ""
    if not branch:
        raise GitError("HEAD is detached. Not on any branch.")
    return branch


def get_head_branch(cwd: str | None = None) -> str:
    """Detect the repo's HEAD branch (main, master, develop, etc.)."""
    # Strategy 1: local symbolic ref for origin's HEAD. This avoids
    # `git remote show origin`, which contacts the remote on every call.
    ref = run_git(["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], cwd=cwd, check=False)
    if ref.startswith("refs/remotes/origin/"):
        name = ref[len("refs/remotes/origin/"):]
        if name and branch_exists(name, cwd=cwd):
            return name

    # Strategy 2: check common branch names
    for name in ("main", "master", "develop"):
        if branch_exists(name, cwd=cwd):
            return name

    # Strategy 3: git config
    try:
        default = run_git(["config", "--get", "init.defaultBranch"], cwd=cwd, check=False)
        if default and branch_exists(default, cwd=cwd):
            return default
    except GitError:
        pass

    return "main"


def get_repo_root(cwd: str | None = None) -> str:
    return run_git(["rev-parse", "--show-toplevel"], cwd=cwd)


def get_git_dir(cwd: str | None = None) -> str:
    """Absolute path of the current worktree's git dir.

    This is <root>/.git in a normal clone, but in a linked worktree or a
    submodule .git is a file, so per-worktree state (MERGE_HEAD,
    rebase-merge/, ...) must be looked up here instead.
    """
    return run_git(["rev-parse", "--absolute-git-dir"], cwd=cwd)


def get_common_dir(cwd: str | None = None) -> str:
    """Absolute path of the git dir shared by all worktrees of the repo."""
    out = run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd, check=False)
    if out and os.path.isabs(out):
        return out
    # Git < 2.31 has no --path-format; the result may be relative to cwd.
    out = run_git(["rev-parse", "--git-common-dir"], cwd=cwd)
    return os.path.normpath(os.path.join(cwd or os.getcwd(), out))


def get_branch_upstream(branch: str, cwd: str | None = None) -> tuple[str, str] | None:
    """Return (remote, remote_branch) for a local branch, or None.

    Uses the branch's tracking config, falling back to origin/<branch> when
    that remote-tracking ref exists.
    """
    remote = run_git(["config", "--get", f"branch.{branch}.remote"], cwd=cwd, check=False)
    merge = run_git(["config", "--get", f"branch.{branch}.merge"], cwd=cwd, check=False)
    if remote and remote != "." and merge.startswith("refs/heads/"):
        return remote, merge[len("refs/heads/"):]
    ref = run_git(["rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}"], cwd=cwd, check=False)
    if ref:
        return "origin", branch
    return None


def check_upstream(branch: str, fetch: bool = True, cwd: str | None = None) -> dict:
    """Compare a local branch with its remote counterpart.

    Returns {"ref": "origin/main" or "", "behind": int, "fetch_error": str or ""}.
    With fetch=True the remote branch is fetched first so a stale
    remote-tracking ref does not hide new upstream commits.
    """
    status = {"ref": "", "behind": 0, "fetch_error": ""}
    upstream = get_branch_upstream(branch, cwd=cwd)
    if upstream is None:
        return status
    remote, remote_branch = upstream
    ref = f"refs/remotes/{remote}/{remote_branch}"
    if fetch:
        # A full refspec: with a bare name git would fetch a tag of the same
        # name instead, into FETCH_HEAD only, and a name like "-x" would be
        # read as an option.
        try:
            run_git(["fetch", "--quiet", *not_an_option(remote), f"+refs/heads/{remote_branch}:{ref}"], cwd=cwd)
        except GitError as e:
            status["fetch_error"] = str(e)
    if not run_git(["rev-parse", "--verify", "--quiet", ref], cwd=cwd, check=False):
        return status
    status["ref"] = f"{remote}/{remote_branch}"
    out = run_git(["rev-list", "--count", f"refs/heads/{branch}..{ref}"], cwd=cwd, check=False)
    status["behind"] = int(out) if out.isdigit() else 0
    return status


def is_clean_working_tree(cwd: str | None = None) -> bool:
    """True if the working tree has no uncommitted changes.

    Untracked files count whatever status.showUntrackedFiles says: one in the
    way of a checkout would stop a sync half-way.
    """
    output = run_git(["status", "--porcelain", "--untracked-files=normal"], cwd=cwd)
    return len(output) == 0


def get_last_commit(cwd: str | None = None) -> dict:
    fmt = "%H%n%h%n%s%n%an%n%aI"
    try:
        output = run_git(["log", "-1", f"--format={fmt}"], cwd=cwd)
    except GitError:
        return {}
    lines = output.splitlines()
    if len(lines) < 5:
        return {}
    return {
        "hash": lines[0],
        "short_hash": lines[1],
        "message": lines[2],
        "author": lines[3],
        "date": lines[4],
    }


def get_stash_count(cwd: str | None = None) -> int:
    output = run_git(["stash", "list"], cwd=cwd, check=False)
    if not output:
        return 0
    return len(output.splitlines())


def checkout_branch(name: str, cwd: str | None = None) -> None:
    """Switch to a branch.

    The trailing "--" makes git treat name as a revision only: without it, a
    name that is not a branch but matches a file or directory would silently
    overwrite uncommitted changes to that path. A name that is not a local
    branch is refused: git would otherwise detach HEAD at a tag of that name.
    """
    if not local_branch_exists(name, cwd=cwd):
        raise GitError(f"branch '{name}' does not exist")
    run_git(["checkout", *not_an_option(name), "--"], cwd=cwd)


def not_an_option(name: str) -> list[str]:
    """name as git arguments that are never read as an option.

    A branch may be called "-x"; such names get --end-of-options (git 2.24+)
    in front. Any other name is passed as is.
    """
    return ["--end-of-options", name] if name.startswith("-") else [name]


def get_local_branch_heads(cwd: str | None = None) -> dict[str, str]:
    """Every local branch and the SHA it points at, from one for-each-ref call."""
    output = run_git(["for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/"], cwd=cwd, check=False)
    heads: dict[str, str] = {}
    for line in output.splitlines():
        sha, _, ref = line.partition(" ")
        if ref.startswith("refs/heads/"):
            heads[ref[len("refs/heads/"):]] = sha
    return heads


def local_branch_exists(name: str, cwd: str | None = None) -> bool:
    """True if refs/heads/<name> exists (no globbing, tags or remote refs)."""
    return bool(run_git(["rev-parse", "--verify", "--quiet", f"refs/heads/{name}"], cwd=cwd, check=False))


def branch_ref(name: str, cwd: str | None = None) -> str:
    """refs/heads/<name> when name is a local branch, otherwise name unchanged.

    Git resolves a bare name to a tag before a branch, so without this a tag
    named like the branch would be used instead. A name that is not a local
    branch (a tag, a SHA, a remote-tracking ref) is passed through, except
    that a tag or remote-tracking ref starting with "-" is returned as its
    full ref, so git never reads it as an option.
    """
    if local_branch_exists(name, cwd=cwd):
        return f"refs/heads/{name}"
    if name.startswith("-"):
        for prefix in ("refs/tags/", "refs/remotes/"):
            if run_git(["rev-parse", "--verify", "--quiet", prefix + name], cwd=cwd, check=False):
                return prefix + name
    return name


def ref_exists(name: str, cwd: str | None = None) -> bool:
    """True if name resolves to a commit: a branch, a tag, a remote-tracking ref or a SHA."""
    ref = branch_ref(name, cwd=cwd)
    if ref.startswith("-"):
        # Not a branch, tag or remote-tracking ref, and git would read it as an option.
        return False
    return bool(run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=cwd, check=False))


def get_upstream_ref(branch: str, cwd: str | None = None) -> tuple[str, str]:
    """The remote-tracking ref a local branch tracks: (full ref, short name such as "origin/main").

    ("", "") when the branch tracks nothing or that ref doesn't exist. Reads
    the branch's ref instead of <branch>@{upstream}, which git takes for an
    option when the branch is called "-x".
    """
    out = run_git(
        ["for-each-ref", "--format=%(upstream)%09%(upstream:short)", f"refs/heads/{branch}"], cwd=cwd, check=False,
    )
    full, _, short = out.partition("\n")[0].partition("\t")
    if not full.startswith("refs/"):
        return "", ""
    if not run_git(["rev-parse", "--verify", "--quiet", full], cwd=cwd, check=False):
        return "", ""
    return full, short


def force_push_args() -> list[str]:
    """The force-push protection force_push_branches uses, for dry-run output."""
    if get_git_version()[:2] >= (2, 30):
        return ["--force-with-lease", "--force-if-includes"]
    return ["--force-with-lease"]


def integrated_remote_tips(
    heads: dict[str, str], branches: list[str], remote: str = "origin", cwd: str | None = None,
) -> dict[str, str]:
    """Remote tips that each branch's local tip already contains.

    Call before rewriting the branches, with their current heads. Pushing with
    an explicit lease on these SHAs is safe: the remote is only overwritten if
    it still points at a commit the local branch already had.
    """
    prefix = f"refs/remotes/{remote}/"
    output = run_git(["for-each-ref", "--format=%(objectname) %(refname)", prefix], cwd=cwd, check=False)
    remote_tips: dict[str, str] = {}
    for line in output.splitlines():
        sha, _, ref = line.partition(" ")
        if ref.startswith(prefix):
            remote_tips[ref[len(prefix):]] = sha
    tips: dict[str, str] = {}
    for b in branches:
        r, local = remote_tips.get(b), heads.get(b)
        if not r or not local:
            continue
        if r == local:
            tips[b] = r
        else:
            if git_succeeds(["merge-base", "--is-ancestor", r, local], cwd=cwd):
                tips[b] = r
    return tips


def parse_push_porcelain(output: str) -> dict[str, str | None]:
    """Map each remote ref in `git push --porcelain` output to None or an error."""
    results: dict[str, str | None] = {}
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) < 3 or len(parts[0]) != 1:
            continue
        refs = parts[1].split(":", 1)
        if len(refs) != 2:
            continue
        results[refs[1]] = parts[2].strip() if parts[0] == "!" else None
    return results


def force_push_branches(
    branches: list[str],
    remote: str = "origin",
    cwd: str | None = None,
    expect: dict[str, str] | None = None,
) -> dict[str, str | None]:
    """Push local branches to the same names on remote in one git push.

    A branch listed in expect is pushed with --force-with-lease=<ref>:<sha>
    (see integrated_remote_tips). Every other branch uses --force-with-lease
    against its remote-tracking ref plus, on git >= 2.30, --force-if-includes.
    The lease alone is defeated by a background fetch (an IDE's auto-fetch
    moves the remote-tracking ref it checks); --force-if-includes also requires
    that the remote tip appears in the local branch's reflog, so commits pushed
    by someone else are not dropped. The explicit lease avoids depending on the
    reflog, whose old entries git expires after 90 days.

    Returns branch -> None on success or an error message.
    """
    if not branches:
        return {}
    expect = expect or {}
    args = ["push", "--porcelain"]
    if get_git_version()[:2] >= (2, 30):
        args.append("--force-if-includes")
    for b in branches:
        sha = expect.get(b)
        args.append(f"--force-with-lease=refs/heads/{b}:{sha}" if sha else f"--force-with-lease=refs/heads/{b}")
    args.append(remote)
    args += [f"refs/heads/{b}:refs/heads/{b}" for b in branches]
    result = run_git_process(args, cwd=cwd)
    output = (result.stdout + "\n" + result.stderr).strip()
    seen = parse_push_porcelain(output)
    failure = with_auth_hint(result.stderr.strip()) or f"git push exited with code {result.returncode}"
    out: dict[str, str | None] = {}
    for b in branches:
        ref = f"refs/heads/{b}"
        if ref in seen:
            out[b] = seen[ref]
        else:
            out[b] = failure if result.returncode != 0 else None
    return out


def branch_exists(name: str, remote: bool = False, cwd: str | None = None) -> bool:
    """True if refs/heads/<name> (or refs/remotes/origin/<name>) exists. Never a glob match."""
    ref = f"refs/remotes/origin/{name}" if remote else f"refs/heads/{name}"
    return bool(run_git(["rev-parse", "--verify", "--quiet", ref], cwd=cwd, check=False))


def is_ancestor(a: str, b: str, cwd: str | None = None) -> bool:
    """True if commit a is an ancestor of (or equal to) b."""
    if not a or not b:
        return False
    return git_succeeds(["merge-base", "--is-ancestor", a, b], cwd=cwd)


def count_commits(base: str, tip: str, cwd: str | None = None) -> int:
    """Number of commits in base..tip, or -1 if git can't tell."""
    out = run_git(["rev-list", "--count", f"{base}..{tip}"], cwd=cwd, check=False)
    return int(out) if out.isdigit() else -1


def integrated(upstream: str, tip: str, cwd: str | None = None) -> bool:
    """True if tip's work has landed in upstream.

    That is: tip is an ancestor of upstream, every commit of tip is in
    upstream as an equivalent patch (a rebase merge or cherry-picks, as `git
    cherry` sees them), or the whole range is there as one commit (a squash
    merge).
    """
    if is_ancestor(tip, upstream, cwd=cwd):
        return True
    result = run_git_process(["cherry", upstream, tip], cwd=cwd, timeout=_QUERY_TIMEOUT)
    if result.returncode == 0 and not any(line.startswith("+") for line in result.stdout.splitlines()):
        return True
    mb = run_git(["merge-base", upstream, tip], cwd=cwd, check=False)
    if not mb:
        return False
    # Squash the range into a throwaway commit and look for its patch.
    squash = run_git_process(
        ["-c", "user.name=gx", "-c", "user.email=gx@localhost",
         "commit-tree", f"{tip}^{{tree}}", "-p", mb, "-m", "squash"],
        cwd=cwd, timeout=_QUERY_TIMEOUT,
    )
    if squash.returncode != 0:
        return False
    out = run_git(["cherry", upstream, squash.stdout.strip()], cwd=cwd, check=False)
    return out.startswith("-")


class CommitGraph:
    """The commits reachable from some tips but not from one excluded commit (a stack's root).

    Answers the ancestry and commit-count questions sync asks about every
    branch of a stack from one `git rev-list` instead of a git call per
    branch, asking git only about commits outside the graph.
    """

    def __init__(self, tips: list[str], exclude: str, cwd: str | None = None) -> None:
        self.exclude = exclude
        self.cwd = cwd
        self.parents: dict[str, list[str]] = {}
        self._reach: dict[str, tuple[set[str], set[str]]] = {}
        tips = [t for t in tips if t]
        if not tips:
            return
        args = ["rev-list", "--parents", *tips] + ([f"^{exclude}"] if exclude else [])
        result = run_git_process(args, cwd=cwd, timeout=_QUERY_TIMEOUT)
        if result.returncode != 0:
            return
        for line in result.stdout.splitlines():
            fields = line.split()
            if fields:
                self.parents[fields[0]] = fields[1:]

    def _reach_from(self, commit: str) -> tuple[set[str], set[str]]:
        """Everything reachable from commit inside the graph, and the parents just outside it."""
        if commit in self._reach:
            return self._reach[commit]
        inside: set[str] = set()
        edge: set[str] = set()
        stack = [commit]
        while stack:
            cur = stack.pop()
            if cur in inside:
                continue
            inside.add(cur)
            for parent in self.parents.get(cur, []):
                if parent in self.parents:
                    stack.append(parent)
                else:
                    edge.add(parent)
        self._reach[commit] = (inside, edge)
        return inside, edge

    def is_ancestor(self, a: str, b: str) -> bool:
        """True if a is an ancestor of (or equal to) b."""
        if not a or not b:
            return False
        if a == b:
            return True
        if b not in self.parents:
            return is_ancestor(a, b, cwd=self.cwd)
        inside, edge = self._reach_from(b)
        if a in inside or a in edge:
            return True
        # Every path from b down to a commit inside the graph stays inside
        # it, so the walk has seen it if it is there.
        if a in self.parents:
            return False
        return is_ancestor(a, b, cwd=self.cwd)

    def count_new(self, base: str, tip: str) -> int:
        """Number of commits in base..tip that the excluded commit doesn't contain.

        That is the full count when base contains the excluded commit, and
        never more than it otherwise.
        """
        if tip not in self.parents:
            if tip and self.exclude and (tip == self.exclude or is_ancestor(tip, self.exclude, cwd=self.cwd)):
                return 0
            return count_commits(base, tip, cwd=self.cwd)
        inside, _ = self._reach_from(tip)
        drop = self._reach_from(base)[0] if base in self.parents else set()
        n = len(inside - drop)
        if base not in self.parents and base and base != self.exclude:
            # base is outside the graph. If the excluded commit contains it,
            # none of the graph's commits are in base and n is right; if base
            # is somewhere else entirely it may contain some, so ask git.
            return min(n, count_commits(base, tip, cwd=self.cwd))
        return n


def fork_point(
    branch_tip: str,
    old_parent_tip: str,
    parent_head: str,
    cwd: str | None = None,
    ancestor: Callable[[str, str], bool] | None = None,
) -> tuple[str, bool]:
    """The commit after which a branch's own commits start.

    Takes the tip its parent had before anything was rebased and the
    parent_head gx recorded when the branch was last stacked, synced or
    retargeted. Both candidates count only if the branch still contains them,
    and the newer one wins: parent_head is newer when the parent was reset or
    when nuke or sweep re-parented the branch after its parent's work landed,
    the parent's tip is newer once the branch has picked up later parent
    commits. Returns (commit, exact); exact is False when the branch contains
    neither (the parent was amended or rebased and nothing was recorded), and
    the commit is then the merge base with the parent, or "" if that is
    unknown too. ancestor replaces the ancestry check, e.g. with a
    CommitGraph's is_ancestor.
    """
    def anc(a: str, b: str) -> bool:
        return ancestor(a, b) if ancestor is not None else is_ancestor(a, b, cwd=cwd)

    tip_ok = anc(old_parent_tip, branch_tip)
    head_ok = bool(parent_head) and parent_head != old_parent_tip and anc(parent_head, branch_tip)
    if tip_ok and head_ok:
        return (old_parent_tip if anc(parent_head, old_parent_tip) else parent_head), True
    if tip_ok:
        return old_parent_tip, True
    if head_ok:
        return parent_head, True
    if not old_parent_tip:
        return "", False
    return run_git(["merge-base", branch_tip, old_parent_tip], cwd=cwd, check=False), False


class ReflogEntry(NamedTuple):
    """One move of a branch: the commit it was put on, and the time and message git recorded for it."""

    sha: str
    time: str
    message: str

    def finished_rebase(self, branch: str, onto: str) -> bool:
        """True if the entry is git finishing a rebase of branch onto the commit onto.

        Git words it "rebase (finish): refs/heads/B onto <commit>", older
        versions "rebase finished: ...".
        """
        return "finish" in self.message and self.message.endswith(f": refs/heads/{branch} onto {onto}")


def read_reflog(branch: str, cwd: str | None = None) -> list[ReflogEntry]:
    """The recorded moves of a local branch, oldest first; empty when git keeps no reflog for it."""
    # %gd with a date format holds the time instead of a number that changes
    # with every move.
    out = run_git(
        ["log", "-g", "--no-show-signature", "--date=raw", "--format=%H%x09%gd%x09%gs", f"refs/heads/{branch}", "--"],
        cwd=cwd, check=False,
    )
    log = []
    for line in reversed(out.split("\n") if out else []):
        parts = line.split("\t", 2)
        if len(parts) < 2:
            return []
        when = parts[1][parts[1].rfind("@{") + 1:]
        log.append(ReflogEntry(parts[0], when, parts[2] if len(parts) == 3 else ""))
    return log


def reflog_mark(log: list[ReflogEntry]) -> str:
    """Identify a reflog as it is now by its number of entries and a hash of them, or "" for an empty one."""
    if not log:
        return ""
    data = "".join(f"{e.sha}\t{e.time}\t{e.message}\n" for e in log)
    return f"{len(log)}:{hashlib.sha256(data.encode('utf-8')).hexdigest()}"


def reflog_continues(log: list[ReflogEntry], mark: str) -> int:
    """How many entries log had when mark was taken, if it still starts with exactly those, else 0.

    It is 0 when the branch was deleted and made again, another one was
    renamed to its name, or git expired old entries.
    """
    count = mark.partition(":")[0]
    n = int(count) if re.fullmatch(r"[0-9]{1,9}", count) else 0
    return n if 0 < n <= len(log) and reflog_mark(log[:n]) == mark else 0


def worktree_branches(cwd: str | None = None) -> dict[str, str]:
    """Each branch checked out in a worktree other than the current one, with its path."""
    current = run_git(["symbolic-ref", "-q", "HEAD"], cwd=cwd, check=False)
    result: dict[str, str] = {}
    path = ""
    for line in run_git(["worktree", "list", "--porcelain"], cwd=cwd, check=False).splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line.startswith("branch ") and line[len("branch "):] != current:
            result[line[len("branch refs/heads/"):]] = path
    return result


def rebase_args(*args: str) -> list[str]:
    """`rebase` plus --no-update-refs where git supports it.

    A user's rebase.updateRefs setting must not make a single-branch rebase
    move other branches as well.
    """
    # The branch to rebase comes last; keep a "-x" branch from being read as an option.
    tail = [*args[:-1], *not_an_option(args[-1])] if args else []
    return ["rebase", *(["--no-update-refs"] if supports_update_refs() else []), *tail]


def rebase_in_progress(cwd: str | None = None) -> bool:
    """True if a rebase is stopped in this worktree."""
    try:
        git_dir = get_git_dir(cwd=cwd)
    except GitError:
        return False
    return os.path.isdir(os.path.join(git_dir, "rebase-merge")) or os.path.isdir(os.path.join(git_dir, "rebase-apply"))


def get_merged_branches(into: str, cwd: str | None = None) -> set[str]:
    """Return local branches merged into `into`.

    Uses --format so the "* " (current) and "+ " (checked out in another
    worktree) markers of the default output never leak into branch names.
    """
    output = run_git(
        ["for-each-ref", "--merged", f"refs/heads/{into}", "--format=%(refname)", "refs/heads/"],
        cwd=cwd, check=False,
    )
    return {ref.strip()[len("refs/heads/"):] for ref in output.splitlines() if ref.strip().startswith("refs/heads/")}


def get_merge_base(branch_a: str, branch_b: str, cwd: str | None = None) -> str:
    return run_git(["merge-base", branch_a, branch_b], cwd=cwd)


def is_commit_pushed(ref: str = "HEAD", cwd: str | None = None) -> bool:
    """Check if a commit exists on the remote tracking branch."""
    try:
        branch = get_current_branch(cwd=cwd)
        if not get_upstream_ref(branch, cwd=cwd)[0]:
            return False
        result = run_git(
            ["branch", "-r", "--contains", ref],
            cwd=cwd,
            check=False,
        )
        return len(result.strip()) > 0
    except GitError:
        return False


def time_ago(date_str: str) -> str:
    """Convert an ISO date string to a human-readable relative time."""
    try:
        dt = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
        now = datetime.now(timezone.utc)
        diff = now - dt
        seconds = int(diff.total_seconds())
        if seconds < 60:
            return "just now"
        minutes = seconds // 60
        if minutes < 60:
            return f"{minutes} min ago"
        hours = minutes // 60
        if hours < 24:
            return f"{hours} hour{'s' if hours != 1 else ''} ago"
        days = hours // 24
        if days < 30:
            return f"{days} day{'s' if days != 1 else ''} ago"
        months = days // 30
        return f"{months} month{'s' if months != 1 else ''} ago"
    except (ValueError, TypeError):
        return date_str


def get_git_version() -> tuple[int, int, int]:
    """Returns (major, minor, patch) from `git --version`."""
    output = run_git(["--version"])
    # "git version 2.41.0" or "git version 2.41.0.windows.1"
    parts = output.split()
    for part in parts:
        if part[0].isdigit():
            nums = part.split(".")
            try:
                return (int(nums[0]), int(nums[1]), int(nums[2]) if len(nums) > 2 else 0)
            except (ValueError, IndexError):
                pass
    return (0, 0, 0)


def supports_update_refs() -> bool:
    """Returns True if Git >= 2.38 (supports rebase --update-refs)."""
    major, minor, _ = get_git_version()
    return (major, minor) >= (2, 38)
