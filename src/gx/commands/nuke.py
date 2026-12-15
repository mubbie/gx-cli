"""gx nuke: Delete branches with confidence."""

from __future__ import annotations

import re
from typing import Optional

import typer
from rich.markup import escape

from gx.commands.sync import forget_stopped_branch
from gx.utils.display import (
    confirm_action,
    console,
    print_dry_run,
    print_error,
    print_info,
    print_success,
    print_warning,
)
from gx.utils.git import (
    GitError,
    branch_exists,
    branch_ref,
    ensure_git_repo,
    get_current_branch,
    get_head_branch,
    get_merged_branches,
    run_git,
    time_ago,
)
from gx.utils.stack import get_configured_trunk


def _get_local_branches() -> list[str]:
    # Full ref names: %(refname:short) turns a branch into "heads/<name>"
    # when a tag has the same name.
    output = run_git(["for-each-ref", "--format=%(refname)", "refs/heads/"])
    return [ref[len("refs/heads/"):] for ref in output.splitlines() if ref.startswith("refs/heads/")]


def _get_branch_info(branch: str) -> dict:
    """Get metadata about a branch."""
    info: dict = {"name": branch, "local": False, "remote": False, "merged": False}

    info["local"] = branch_exists(branch)
    info["remote"] = branch_exists(branch, remote=True)

    # Check if merged into HEAD branch
    try:
        head = get_head_branch()
        info["merged"] = branch in get_merged_branches(head)
    except GitError:
        pass

    # Last commit info
    try:
        ref = f"refs/heads/{branch}" if info["local"] else f"refs/remotes/origin/{branch}"
        log_out = run_git(["log", "-1", "--format=%h %s %aI", ref], check=False)
        if log_out:
            parts = log_out.split(" ", 2)
            if len(parts) >= 3:
                # The date is at the end after the message
                # Format: hash message date
                tokens = log_out.rsplit(" ", 1)
                info["last_commit_msg"] = tokens[0].split(" ", 1)[-1] if len(tokens) > 1 else ""
                info["last_commit_date"] = tokens[-1] if len(tokens) > 1 else ""
    except GitError:
        pass

    # Count unmerged commits
    try:
        head = get_head_branch()
        ref = f"refs/heads/{branch}" if info["local"] else f"refs/remotes/origin/{branch}"
        count_output = run_git(["rev-list", "--count", f"{branch_ref(head)}..{ref}"], check=False)
        info["unmerged_commits"] = int(count_output) if count_output else 0
    except (GitError, ValueError):
        info["unmerged_commits"] = 0

    return info


def _glob_regex(pattern: str) -> re.Pattern[str] | None:
    """Translate a glob the way Go's filepath.Match reads it: * and ? never
    match a /, [^...] negates a class, and a backslash escapes. None for a
    malformed pattern, which matches nothing."""
    out: list[str] = []
    i, n = 0, len(pattern)
    while i < n:
        c = pattern[i]
        i += 1
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        elif c == "\\":
            if i >= n:
                return None
            out.append(re.escape(pattern[i]))
            i += 1
        elif c == "[":
            negate = i < n and pattern[i] == "^"
            if negate:
                i += 1
            items: list[str] = []
            while True:
                if i >= n:
                    return None
                if pattern[i] == "]" and items:
                    i += 1
                    break
                lo, i = _class_char(pattern, i)
                if lo is None:
                    return None
                if i < n and pattern[i] == "-":
                    hi, i = _class_char(pattern, i + 1)
                    if hi is None or hi < lo:
                        return None
                    items.append(f"{re.escape(lo)}-{re.escape(hi)}")
                else:
                    items.append(re.escape(lo))
            out.append(("[^" if negate else "[") + "".join(items) + "]")
        else:
            out.append(re.escape(c))
    return re.compile("".join(out), re.DOTALL)


def _class_char(pattern: str, i: int) -> tuple[str | None, int]:
    if i >= len(pattern) or pattern[i] in "-]":
        return None, i
    if pattern[i] == "\\":
        i += 1
        if i >= len(pattern):
            return None, i
    return pattern[i], i + 1


def _match(pattern: str, names: list[str]) -> list[str]:
    if pattern in names:
        return [pattern]
    rx = _glob_regex(pattern)
    if rx is None:
        return []
    return [name for name in names if rx.fullmatch(name)]


def _resolve_branches(pattern: str) -> list[str]:
    """Resolve a branch name or glob pattern to branch names: local branches
    first, branches that exist only on origin when nothing local matches."""
    matches = _match(pattern, _get_local_branches())
    if not matches:
        try:
            remote_output = run_git(["for-each-ref", "--format=%(refname)", "refs/remotes/origin/"])
            prefix = "refs/remotes/origin/"
            remote_branches = [
                ref[len(prefix):]
                for ref in remote_output.splitlines()
                if ref.startswith(prefix) and ref != prefix + "HEAD"
            ]
            matches = _match(pattern, remote_branches)
        except GitError:
            pass

    return matches


def nuke(
    pattern: Optional[str] = typer.Argument(None, help="Branch name or glob pattern to delete."),
    local: bool = typer.Option(False, "--local", help="Only delete local branch."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be deleted."),
    yes: bool = typer.Option(False, "-y", "--yes", help="Skip confirmation."),
    orphans: bool = typer.Option(False, "--orphans", help="Delete all orphaned branches from the stack."),
) -> None:
    """Delete branches with confidence. Removes local, remote, and tracking refs."""
    try:
        ensure_git_repo()
    except GitError as e:
        print_error(str(e))
        raise typer.Exit(1)

    # Handle --orphans mode
    if orphans:
        _nuke_orphans(dry_run, yes)
        return

    if not pattern:
        print_error("Branch name or pattern required. Usage: gx nuke <branch>")
        raise typer.Exit(1)

    branches = _resolve_branches(pattern)
    if not branches:
        print_error(f"No branches matching '{pattern}' found.")
        raise typer.Exit(1)

    try:
        current = get_current_branch()
    except GitError:
        current = ""

    head_branch = get_head_branch()
    trunk = get_configured_trunk()

    # Safety checks
    for branch in branches:
        if branch == current:
            print_error(f"Cannot nuke '{branch}': it's the current branch. Switch to another branch first.")
            raise typer.Exit(1)
        if branch == head_branch:
            print_error(f"Cannot nuke '{head_branch}': it's the HEAD branch. This is blocked for safety.")
            raise typer.Exit(1)
        if branch == trunk:
            print_error(
                f"Cannot nuke '{branch}': it's the stack's trunk (gx init --trunk). This is blocked for safety."
            )
            raise typer.Exit(1)

    # Gather info
    infos = [_get_branch_info(b) for b in branches]

    if dry_run:
        actions = []
        if len(infos) > 1:
            actions.append(f"Matching branches ({len(infos)}):")
            actions.append("")
        for info in infos:
            name = info["name"]
            local_str = "yes" if info["local"] else "no"
            remote_str = "yes" if info["remote"] else "no"
            merged_str = "yes" if info["merged"] else "no"
            date = time_ago(info.get("last_commit_date", "")) if info.get("last_commit_date") else "unknown"
            actions.append(f"  {name}")
            actions.append(f"    Local: {local_str}  Remote: {remote_str}  Merged: {merged_str}  Last commit: {date}")

        total_local = sum(1 for i in infos if i["local"])
        total_remote = sum(1 for i in infos if i["remote"])
        actions.append("")
        actions.append(f"Would delete: {total_local} local, {total_remote} remote branches")
        print_dry_run(actions)
        return

    # Show what will be deleted
    for info in infos:
        console.print()
        console.print(f"[bold]Branch: {escape(info['name'])}[/bold]")
        console.print()

        if info["local"]:
            date = time_ago(info.get("last_commit_date", "")) if info.get("last_commit_date") else ""
            msg = info.get("last_commit_msg", "")
            detail = f'(last commit: {date}, "{msg}")' if date else ""
            console.print(f"  [red]\u2717[/red] Local branch          {escape(detail)}")
        if not local:
            if info["remote"]:
                console.print(f"  [red]\u2717[/red] Remote tracking ref   (origin/{escape(info['name'])})")
                console.print("  [red]\u2717[/red] Remote branch         (origin)")
            elif info.get("remote"):
                console.print("  - Remote              (not found)")

        if not info["merged"]:
            console.print()
            console.print(f"  This branch is [bold red]NOT[/bold red] merged into {escape(head_branch)}.")
            if info.get("unmerged_commits", 0) > 0:
                print_warning(f"You may lose {info['unmerged_commits']} commits.")

    # Warn about stack children before asking, so the answer can take them into account.
    from gx.utils.stack import get_children, get_parent, remove_branch

    for info in infos:
        children = get_children(info["name"])
        if children:
            child_list = ", ".join(sorted(children))
            new_parent = get_parent(info["name"]) or head_branch
            print_warning(
                f"{info['name']} has {len(children)} dependent branch(es) "
                f"in your stack ({child_list}). They will be re-parented onto {new_parent}."
            )

    has_unmerged = any(not i["merged"] for i in infos)

    if not yes or has_unmerged:
        if not confirm_action("Proceed with deletion?"):
            print_info("Cancelled.")
            raise typer.Exit(0)

    # Delete
    failed = False
    for info in infos:
        name = info["name"]
        if info["local"]:
            try:
                flag = "-d" if info["merged"] else "-D"
                run_git(["branch", flag, "--", name])
                print_success(f"Deleted local branch {name}")
                forget_stopped_branch(name)
            except GitError as e:
                # Keep the remote copy and the stack entry: the branch still exists.
                print_error(f"Failed to delete local branch {name}: {e}")
                failed = True
                continue

        if not local and info["remote"]:
            # A successful push --delete also removes the tracking ref. Only drop
            # the tracking ref by hand when the remote branch is already gone, so
            # a failed push (offline, no permission) leaves it in place.
            try:
                run_git(["push", "origin", "--delete", f"refs/heads/{name}"])
                print_success(f"Deleted remote branch origin/{name}")
            except GitError as e:
                if "remote ref does not exist" in str(e):
                    run_git(["branch", "-dr", "--", f"origin/{name}"], check=False)
                    print_success(f"Deleted stale remote tracking ref origin/{name}")
                else:
                    print_error(f"Failed to delete remote branch {name}: {e}")
                    failed = True

        # Clean up stack config
        remove_branch(name)

    if failed:
        raise typer.Exit(1)


def _nuke_orphans(dry_run: bool, yes: bool) -> None:
    """Delete all orphaned branches from the stack."""
    from gx.utils.stack import build_branch_stack

    stack = build_branch_stack()
    if not stack.orphans:
        print_info("No orphaned branches found.")
        return

    console.print()
    console.print("[bold]Orphaned branches:[/bold]")
    for orphan in stack.orphans:
        console.print(f"  {orphan.name}", markup=False)
    console.print()

    if dry_run:
        console.print(f"[yellow]DRY RUN[/yellow]: would delete {len(stack.orphans)} orphaned branches.")
        return

    if not yes:
        if not confirm_action(f"Delete {len(stack.orphans)} orphaned branches?"):
            print_info("Cancelled.")
            return

    from gx.utils.stack import remove_branch

    failed = False
    for orphan in stack.orphans:
        try:
            run_git(["branch", "-D", "--", orphan.name])
        except GitError as e:
            print_error(f"Failed to delete {orphan.name}: {e}")
            failed = True
            continue
        print_success(f"Deleted {orphan.name}")
        forget_stopped_branch(orphan.name)
        remove_branch(orphan.name)
    if failed:
        raise typer.Exit(1)
