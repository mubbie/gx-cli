"""gx sweep: Clean up merged branches and stale refs."""

from __future__ import annotations

import typer

from gx.commands.sync import forget_stopped_branch
from gx.utils.display import (
    confirm_action,
    console,
    print_error,
    print_success,
    print_warning,
)
from gx.utils.git import (
    GitError,
    ensure_git_repo,
    get_current_branch,
    get_head_branch,
    get_merged_branches,
    run_git,
    time_ago,
)
from gx.utils.stack import get_configured_trunk


def _branch_dates() -> dict[str, str]:
    """Last author date of every local branch, from one for-each-ref call."""
    output = run_git(["for-each-ref", "--format=%(refname)%09%(authordate:iso-strict)", "refs/heads/"], check=False)
    dates: dict[str, str] = {}
    for line in output.splitlines():
        ref, _, date = line.partition("\t")
        if ref.startswith("refs/heads/"):
            dates[ref[len("refs/heads/"):]] = time_ago(date) if date else "unknown"
    return dates


def _kept_branches(head_branch: str) -> set[str]:
    """Branches sweep never offers to delete.

    The head branch, the configured trunk (which can look merged into the head
    branch) and the checked-out branch.
    """
    keep = {head_branch}
    trunk = get_configured_trunk()
    if trunk:
        keep.add(trunk)
    try:
        keep.add(get_current_branch())
    except GitError:
        pass
    return keep


def _get_merged_branches(head_branch: str) -> list[dict]:
    """Get branches fully merged into head_branch."""
    merged = sorted(get_merged_branches(head_branch))
    if not merged:
        return []

    keep = _kept_branches(head_branch)
    dates = _branch_dates()
    return [
        {"name": name, "date": dates.get(name, "unknown")}
        for name in merged
        if name not in keep
    ]


def _get_squash_merged_branches(head_branch: str, already_merged: set[str]) -> list[dict]:
    """Detect branches that were squash-merged using git cherry."""
    output = run_git(["for-each-ref", "--format=%(refname)", "refs/heads/"], check=False)
    if not output:
        return []

    keep = _kept_branches(head_branch)
    candidates = []
    for line in output.splitlines():
        name = line.strip()[len("refs/heads/"):]
        if not name or name in keep or name in already_merged:
            continue

        # Use git cherry to check if all commits have equivalents on head
        try:
            cherry_output = run_git(["cherry", f"refs/heads/{head_branch}", f"refs/heads/{name}"], check=False)
        except GitError:
            continue

        if not cherry_output:
            continue

        # If all lines start with "-", all patches are present on head_branch
        lines = cherry_output.splitlines()
        if lines and all(line.strip().startswith("-") for line in lines):
            candidates.append({"name": name})

    if candidates:
        dates = _branch_dates()
        for c in candidates:
            c["date"] = dates.get(c["name"], "unknown")
    return candidates


def _get_stale_remote_refs() -> list[str]:
    """Get remote tracking refs that no longer exist on the remote."""
    try:
        # Dry-run prune to see what would be pruned
        output = run_git(["remote", "prune", "origin", "--dry-run"], check=False)
    except GitError:
        return []

    refs = []
    for line in output.splitlines():
        line = line.strip()
        if line.startswith("[would prune]"):
            ref = line.replace("[would prune]", "").strip()
            refs.append(ref)
        elif "origin/" in line and "prune" in line.lower():
            # Alternative format
            parts = line.split()
            for part in parts:
                if "origin/" in part:
                    refs.append(part)
                    break
    return refs


def sweep(
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would be cleaned."),
    yes: bool = typer.Option(False, "-y", "--yes", help="Skip confirmation prompts."),
) -> None:
    """Clean up merged branches, prune stale refs, and tidy up."""
    try:
        ensure_git_repo()
    except GitError as e:
        print_error(str(e))
        raise typer.Exit(1)

    head_branch = get_head_branch()

    console.print()
    console.print("[bold]Scanning for cleanup opportunities...[/bold]")
    console.print()

    merged = _get_merged_branches(head_branch)
    merged_names = {b["name"] for b in merged}
    squash_merged = _get_squash_merged_branches(head_branch, merged_names)
    stale_refs = _get_stale_remote_refs()

    if not merged and not squash_merged and not stale_refs:
        print_success("Nothing to clean up. Repository is tidy!")
        return

    # Display findings
    if merged:
        console.print("[bold]Merged branches (safe to delete):[/bold]")
        for b in merged:
            console.print(f"  {b['name']:<30} merged {b['date']}", markup=False)
        console.print()

    if squash_merged:
        console.print("[bold]Likely squash-merged branches:[/bold]")
        for b in squash_merged:
            console.print(
                f"  {b['name']:<30} last commit {b['date']} (all patches found on {head_branch})", markup=False,
            )
        console.print()

    if stale_refs:
        console.print("[bold]Stale remote tracking refs:[/bold]")
        for ref in stale_refs:
            console.print(f"  {ref}", markup=False)
        console.print()

    total_branches = len(merged) + len(squash_merged)
    n_merged, n_squash, n_stale = len(merged), len(squash_merged), len(stale_refs)
    console.print(f"Summary: {n_merged} merged, {n_squash} likely squash-merged, {n_stale} stale refs")
    console.print()

    if dry_run:
        console.print("[dry_run]DRY RUN. No changes will be made[/dry_run]")
        console.print()
        console.print(f"Would delete: {total_branches} branches, {len(stale_refs)} stale refs")
        return

    # Confirm and delete
    failed = False
    if merged:
        if yes or confirm_action("Delete merged branches?"):
            for b in merged:
                try:
                    run_git(["branch", "-d", "--", b["name"]])
                    print_success(f"Deleted {b['name']}")
                    forget_stopped_branch(b["name"])
                except GitError as e:
                    print_error(f"Failed to delete {b['name']}: {e}")
                    failed = True

    if squash_merged:
        if yes or confirm_action("Delete likely squash-merged branches?"):
            for b in squash_merged:
                try:
                    run_git(["branch", "-D", "--", b["name"]])
                    print_success(f"Deleted {b['name']}")
                    forget_stopped_branch(b["name"])
                except GitError as e:
                    print_error(f"Failed to delete {b['name']}: {e}")
                    failed = True

    if stale_refs:
        if yes or confirm_action("Prune stale remote tracking refs?"):
            try:
                run_git(["remote", "prune", "origin"])
                print_success(f"Pruned {len(stale_refs)} stale remote tracking refs")
            except GitError as e:
                print_error(f"Failed to prune: {e}")
                failed = True

    # Clean up stack config for deleted branches
    try:
        from gx.utils.stack import clean_deleted_branches
        clean_deleted_branches()
    except ImportError:
        pass

    console.print()
    if failed:
        print_warning("Cleanup finished with errors.")
        raise typer.Exit(1)
    print_success("Cleanup complete.")
