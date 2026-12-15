"""gx retarget: Rebase a branch onto a new base."""

from __future__ import annotations

import shutil
import subprocess
from typing import Optional

import typer
from rich.markup import escape

from gx.commands.sync import _handle_rebase_failure, _trunk_names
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
    count_commits,
    ensure_git_repo,
    force_push_branches,
    get_current_branch,
    get_local_branch_heads,
    integrated,
    integrated_remote_tips,
    is_ancestor,
    is_clean_working_tree,
    rebase_args,
    rebase_in_progress,
    run_git,
    run_git_process,
    worktree_branches,
)
from gx.utils.stack import (
    get_descendants,
    get_parent,
    get_parent_head,
    load_stack_config,
    record_relationship,
)


def retarget(
    branch: Optional[str] = typer.Argument(None, help="Branch to retarget (default: the current branch)."),
    new_target: Optional[str] = typer.Argument(None, help="New base branch."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would happen."),
) -> None:
    """Rebase a branch onto a new base and update stack config."""
    try:
        ensure_git_repo()
    except GitError as e:
        print_error(str(e))
        raise typer.Exit(1)

    if branch is None:
        print_error("New target branch is required. Usage: gx retarget [branch] <new-target>")
        raise typer.Exit(1)
    # One argument is the new target for the current branch.
    if new_target is None:
        new_target = branch
        try:
            branch = get_current_branch()
        except GitError as e:
            print_error(str(e))
            raise typer.Exit(1)

    # Validate: both must be local branches (not tags, remote refs or SHAs).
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

    old_parent = get_parent(branch) or ""
    trunk = new_target in _trunk_names(load_stack_config())
    fork, base, base_name = _plan(branch, new_target, old_parent, get_parent_head(branch) or "", trunk)
    if old_parent == new_target and fork == base:
        print_info(f"{branch} is already based on {new_target}. Nothing to do.")
        raise typer.Exit(0)
    shown_parent = old_parent or fork[:7]

    console.print()
    console.print(f"[bold]Retargeting {escape(branch)} onto {escape(new_target)}...[/bold]")
    console.print()
    console.print(f"  Old parent: {shown_parent}", markup=False)
    console.print(f"  New parent: {new_target}", markup=False)
    console.print()

    if dry_run:
        print_dry_run([
            f"Would retarget {branch}:",
            f"  Current parent: {shown_parent}",
            f"  New parent:     {new_target}",
            "",
            "Steps:",
            "  1. Fetch remote",
            f"  2. Run: git rebase --onto {base_name} {fork} {branch}",
            "  3. Push with --force-with-lease",
            "  4. Update stack config",
            "  5. Attempt PR retarget via gh CLI",
        ])
        return

    if rebase_in_progress():
        print_error("A rebase is in progress. Finish it with git rebase --continue or git rebase --abort first.")
        raise typer.Exit(1)
    if not is_clean_working_tree():
        print_error("You have uncommitted changes. Stash or commit them before retargeting.")
        raise typer.Exit(1)
    locked = worktree_branches()
    if branch in locked:
        print_error(
            f"{branch} is checked out in another worktree ({locked[branch]}). "
            "Switch that worktree to another branch first."
        )
        raise typer.Exit(1)

    if not confirm_action(f"Retarget {branch} onto {new_target}?"):
        print_info("Cancelled.")
        raise typer.Exit(0)

    console.print("  Fetching latest from remote...")
    run_git(["fetch", "origin"], check=False)
    # The fetch may have moved origin/<target>; the fork point is unchanged.
    base_name, base_ref = _retarget_base(new_target)
    base = run_git(["rev-parse", "--verify", "-q", base_ref], check=False)
    old_head = run_git(["rev-parse", "--verify", "-q", f"refs/heads/{branch}"], check=False)
    leases = integrated_remote_tips(get_local_branch_heads(), [branch])

    console.print(f"  Rebasing {branch} onto {base_name} (using --onto)...", markup=False)
    # No timeout: killing a rebase half-way leaves the repo mid-operation.
    result = run_git_process(rebase_args("--onto", base, fork, branch))
    if result.returncode != 0:
        _handle_rebase_failure(result.stdout + result.stderr, f"gx retarget {branch} {new_target}")
        raise typer.Exit(1)
    tip = run_git(["rev-parse", "--verify", "-q", f"refs/heads/{branch}"], check=False)
    own = count_commits(fork, old_head)
    if not is_ancestor(base, tip) or count_commits(base, tip) > own:
        print_error(f"{branch} did not end up on {base_name} with only its own {own} commits. Nothing was pushed.")
        console.print(f"  To put it back: git reset --keep {old_head}", markup=False, highlight=False)
        raise typer.Exit(1)

    push_error = force_push_branches([branch], expect=leases).get(branch)
    if push_error is None:
        print_success(f"Rebased and pushed {branch}")
    else:
        print_error(f"Rebased but failed to push: {push_error}")

    # parent_head is the local target's tip, even when the branch went onto a
    # newer origin/<target>: the local one may lack commits because the user
    # moved them to the branch, and gx retarget would drop them later if they
    # counted as the target's.
    record_relationship(branch, new_target)
    console.print(f"  Stack config updated: {branch} -> {new_target} (was: {shown_parent})", markup=False)

    gh = shutil.which("gh")
    if gh:
        try:
            gh_result = subprocess.run(
                [gh, "pr", "edit", branch, "--base", new_target],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                text=True,
                timeout=15,
            )
            if gh_result.returncode == 0:
                print_success(f"PR for {branch} automatically retargeted to {new_target}")
            else:
                print_warning(f"Could not auto-retarget PR. Retarget it manually to {new_target}.")
        except (subprocess.TimeoutExpired, FileNotFoundError):
            print_warning(f"Could not auto-retarget PR. Retarget it manually to {new_target}.")
    else:
        print_warning(f"gh CLI not found. Remember to retarget the PR for {branch} to {new_target}.")

    if push_error is not None:
        raise typer.Exit(1)


def _plan(branch: str, target: str, old_parent: str, parent_head: str, trunk: bool) -> tuple[str, str, str]:
    """Return (fork point, base SHA, base name) for retargeting branch onto target.

    The branch's own commits are those after its old parent's tip or the
    recorded parent_head, whichever the branch still contains and is newer.
    When the branch no longer contains either but already sits on the target
    (a retarget that stopped on a conflict and was finished by hand), the fork
    point is the target itself, so nothing is replayed twice.

    When the target already is the branch's parent, there is nothing to do
    unless it is a trunk the parent_head has landed in: nuke or sweep moved
    the branch there after its parent was merged, or the trunk moved on. Any
    other parent may have lost commits below parent_head that the branch is to
    keep.
    """
    base_name, base_ref = _retarget_base(target)
    base = run_git(["rev-parse", "--verify", "-q", base_ref], check=False)
    tip = run_git(["rev-parse", "--verify", "-q", f"refs/heads/{branch}"], check=False)
    old_parent_tip = (
        run_git(["rev-parse", "--verify", "-q", f"refs/heads/{old_parent}"], check=False) if old_parent else ""
    )
    tip_ok, head_ok = is_ancestor(old_parent_tip, tip), is_ancestor(parent_head, tip)
    fork = ""
    if old_parent == target:
        fork = parent_head if trunk and head_ok and integrated(base, parent_head) else base
    elif head_ok and not (tip_ok and is_ancestor(parent_head, old_parent_tip)):
        fork = parent_head
    elif tip_ok:
        fork = old_parent_tip
    elif is_ancestor(base, tip):
        fork = base
    elif old_parent_tip:
        fork = run_git(["merge-base", tip, old_parent_tip], check=False)
    if not fork:
        fork = run_git(["merge-base", tip, base], check=False)
        if not fork:
            print_error(f"Cannot determine old parent for {branch}.")
            raise typer.Exit(1)
        print_warning(f"No saved parent for {branch}. Using merge-base.")
    return fork, base, base_name


def _retarget_base(target: str) -> tuple[str, str]:
    """What to rebase onto, as (name to show, full ref): origin/<target> when there is one, else the local branch."""
    if branch_exists(target, remote=True):
        return f"origin/{target}", f"refs/remotes/origin/{target}"
    return target, f"refs/heads/{target}"
