"""gx retarget: Rebase a branch onto a new base."""

from __future__ import annotations

import shutil
import subprocess
from typing import Optional

import typer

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
    ensure_git_repo,
    force_push_branches,
    get_current_branch,
    is_clean_working_tree,
    run_git,
)
from gx.utils.stack import (
    get_descendants,
    get_parent,
    get_parent_head,
    record_relationship,
    update_parent_head,
)


def retarget(
    branch: Optional[str] = typer.Argument(None, help="Branch to retarget."),
    new_target: Optional[str] = typer.Argument(None, help="New base branch."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would happen."),
) -> None:
    """Rebase a branch onto a new base and update stack config."""
    try:
        ensure_git_repo()
    except GitError as e:
        print_error(str(e))
        raise typer.Exit(1)

    # Default branch to current if not specified
    if branch is None:
        try:
            branch = get_current_branch()
        except GitError as e:
            print_error(str(e))
            raise typer.Exit(1)

    if new_target is None:
        print_error("New target branch is required. Usage: gx retarget <branch> <new-target>")
        raise typer.Exit(1)

    # Validate
    if not branch_exists(branch):
        print_error(f"Branch '{branch}' does not exist.")
        raise typer.Exit(1)

    if not branch_exists(new_target):
        print_error(f"Target branch '{new_target}' does not exist.")
        raise typer.Exit(1)

    if new_target == branch:
        print_error("A branch can't be retargeted onto itself.")
        raise typer.Exit(1)
    if new_target in get_descendants(branch):
        print_error(f"{new_target} is stacked on {branch}. Retargeting onto it would create a cycle.")
        raise typer.Exit(1)

    # Find old parent: prefer stored parent_head (exact SHA) for --onto
    old_parent = get_parent(branch)
    old_parent_ref = get_parent_head(branch) or old_parent
    if old_parent_ref is None:
        try:
            old_parent_ref = run_git(["merge-base", branch, new_target])
            old_parent = old_parent_ref
            print_warning(
                f"No saved parent for {branch}. Using merge-base as old parent."
            )
        except GitError:
            print_error(f"Cannot determine old parent for {branch}.")
            raise typer.Exit(1)

    if old_parent == new_target:
        print_info(f"{branch} is already based on {new_target}. Nothing to do.")
        raise typer.Exit(0)

    console.print()
    console.print(f"[bold]Retargeting {branch} onto {new_target}...[/bold]")
    console.print()
    console.print(f"  Old parent: {old_parent}")
    console.print(f"  New parent: {new_target}")
    console.print()

    if dry_run:
        remote_target = _retarget_base(new_target)
        print_dry_run([
            f"Would retarget {branch}:",
            f"  Current parent: {old_parent}",
            f"  New parent:     {new_target}",
            "",
            "Steps:",
            "  1. Fetch remote",
            f"  2. Run: git rebase --onto {remote_target} {old_parent_ref} {branch}",
            "  3. Push with --force-with-lease",
            "  4. Update stack config",
            "  5. Attempt PR retarget via gh CLI",
        ])
        return

    if not is_clean_working_tree():
        print_warning("You have uncommitted changes. Stash or commit them before retargeting.")
        raise typer.Exit(1)

    if not confirm_action(f"Retarget {branch} onto {new_target}?"):
        print_info("Cancelled.")
        raise typer.Exit(0)

    # Fetch remote
    console.print("  Fetching latest from remote...")
    try:
        run_git(["fetch", "origin"], check=False)
    except GitError:
        pass

    remote_target = _retarget_base(new_target)

    # Rebase with --onto
    console.print(f"  Rebasing {branch} onto {remote_target} (using --onto)...")
    # No timeout: killing a rebase half-way leaves the repo mid-operation.
    result = subprocess.run(
        ["git", "rebase", "--onto", remote_target, old_parent_ref, branch],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        print_error("Rebase conflict encountered")
        console.print()
        try:
            conflicts = run_git(["diff", "--name-only", "--diff-filter=U"], check=False)
            if conflicts:
                console.print("  Conflicting files:")
                for f in conflicts.splitlines():
                    console.print(f"    {f}")
                console.print()
        except GitError:
            pass
        console.print("  To resolve:")
        console.print("    1. Fix the conflicts")
        console.print("    2. Run: git add . && git rebase --continue")
        console.print(f"    3. Run: gx retarget {branch} {new_target}")
        raise typer.Exit(1)

    # Push
    push_error = force_push_branches([branch]).get(branch)
    if push_error is None:
        print_success(f"Rebased and pushed {branch}")
    else:
        print_warning(f"Rebased but failed to push: {push_error}")

    # Update stack config. The branch now sits on remote_target, which may be origin/<target>.
    record_relationship(branch, new_target)
    try:
        update_parent_head(branch, run_git(["rev-parse", remote_target]))
    except GitError:
        pass
    console.print(f"  Stack config updated: {branch} -> {new_target} (was: {old_parent})")

    # Attempt auto-retarget via gh CLI
    gh = shutil.which("gh")
    if gh:
        try:
            result = subprocess.run(
                [gh, "pr", "edit", branch, "--base", new_target],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if result.returncode == 0:
                print_success(f"PR for {branch} automatically retargeted to {new_target}")
            else:
                print_warning(f"Could not auto-retarget PR. Retarget it manually to {new_target}.")
        except (subprocess.TimeoutExpired, FileNotFoundError):
            print_warning(f"Could not auto-retarget PR. Retarget it manually to {new_target}.")
    else:
        print_warning(f"gh CLI not found. Remember to retarget the PR for {branch} to {new_target}.")


def _retarget_base(target: str) -> str:
    """What to rebase onto when retargeting.

    origin/<target> when the local branch has nothing the remote lacks (so a
    stale local trunk is not used), otherwise the local branch, so unpushed
    commits of a stacked parent are kept.
    """
    if not branch_exists(target, remote=True):
        return target
    is_behind = subprocess.run(
        ["git", "merge-base", "--is-ancestor", f"refs/heads/{target}", f"refs/remotes/origin/{target}"],
        capture_output=True,
    ).returncode == 0
    return f"origin/{target}" if is_behind else target
