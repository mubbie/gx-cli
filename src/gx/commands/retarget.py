"""gx retarget: Rebase a branch onto a new base."""

from __future__ import annotations

import shutil
import subprocess
from typing import Optional

import typer
from rich.markup import escape

from gx.commands.sync import _handle_rebase_failure, forget_stopped_branch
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
    fork_point,
    get_current_branch,
    get_local_branch_heads,
    integrated_remote_tips,
    is_ancestor,
    is_clean_working_tree,
    read_reflog,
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
    record_relationship,
    update_parent_head,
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
    fork, base, base_name = _plan(branch, new_target, old_parent, get_parent_head(branch) or "")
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
        console.print(f"  To put it back: git branch -f {branch} {old_head}", markup=False, highlight=False)
        raise typer.Exit(1)

    push_error = force_push_branches([branch], expect=leases).get(branch)
    if push_error is None:
        print_success(f"Rebased and pushed {branch}")
    else:
        print_error(f"Rebased but failed to push: {push_error}")

    forget_stopped_branch(branch)
    # The branch now sits on base, which may be origin/<target>.
    record_relationship(branch, new_target)
    update_parent_head(branch, base)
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


def _plan(branch: str, target: str, old_parent: str, parent_head: str) -> tuple[str, str, str]:
    """Return (fork point, base SHA, base name) for retargeting branch onto target.

    The branch's own commits are those after its fork point from old_parent
    (see fork_point). When the branch no longer contains anything of its old
    parent but already sits on the target (a retarget that stopped on a
    conflict and was finished by hand), the fork point is the target itself,
    so nothing is replayed twice.
    """
    base_name, base_ref = _retarget_base(target)
    base = run_git(["rev-parse", "--verify", "-q", base_ref], check=False)
    tip = run_git(["rev-parse", "--verify", "-q", f"refs/heads/{branch}"], check=False)
    old_parent_tip = (
        run_git(["rev-parse", "--verify", "-q", f"refs/heads/{old_parent}"], check=False) if old_parent else ""
    )
    fork, exact = fork_point(tip, old_parent_tip, parent_head)
    if not exact and is_ancestor(base, tip):
        fork = base
    if not fork:
        fork = run_git(["merge-base", tip, base], check=False)
        if not fork:
            print_error(f"Cannot determine old parent for {branch}.")
            raise typer.Exit(1)
        print_warning(f"No saved parent for {branch}. Using merge-base.")
    return fork, base, base_name


def _retarget_base(target: str) -> tuple[str, str]:
    """What to rebase onto when retargeting, as (name to show, full ref).

    origin/<target> when the local branch has nothing the remote lacks (so a
    stale local trunk is not used), otherwise the local branch, so unpushed
    commits of a stacked parent are kept. The local branch is also used when
    the user took commits off it and hasn't pushed that yet: onto
    origin/<target>, a commit moved from target to the branch would count as
    target's, and the next sync or retarget would drop it.
    """
    local, remote = f"refs/heads/{target}", f"refs/remotes/origin/{target}"
    if branch_exists(target, remote=True) and is_ancestor(local, remote) and not _shortened(target, local, remote):
        return f"origin/{target}", remote
    return target, local


def _shortened(target: str, local: str, remote: str) -> bool:
    """True if target, now behind remote, once held a commit that it lacks and remote has: the user reset it.

    A branch that is only out of date never had those.
    """
    ahead = set(run_git(["rev-list", f"{local}..{remote}"], check=False).split())
    return bool(ahead) and any(e.sha in ahead for e in read_reflog(target))
