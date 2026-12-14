"""gx sync: Rebase and push a chain of stacked branches."""

from __future__ import annotations

import os
import subprocess
from typing import List, Optional

import typer

from gx.utils.config import SYNC_CONFIRM_THRESHOLD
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
    check_upstream,
    checkout_branch,
    ensure_git_repo,
    force_push_args,
    force_push_branches,
    get_current_branch,
    get_git_dir,
    get_git_version,
    get_local_branch_heads,
    integrated_remote_tips,
    is_clean_working_tree,
    run_git,
    supports_update_refs,
)
from gx.utils.stack import (
    get_children_config,
    get_descendants,
    get_parent_config,
    get_stack_chain,
    load_stack_config,
    save_stack_config,
    topo_sort,
)


def _rebase(args: list[str]) -> subprocess.CompletedProcess:
    # No timeout: killing a rebase half-way leaves the repo mid-operation.
    return subprocess.run(
        ["git", "rebase", *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
    )


def _sync_with_update_refs(chain: list[str]) -> bool:
    """Sync a linear chain using --update-refs (Git 2.38+). Returns True on success."""
    root = chain[0]
    tip = chain[-1]

    console.print(f"  Rebasing stack onto {root} (using --update-refs)...")

    try:
        checkout_branch(tip)
    except GitError as e:
        print_error(f"Failed to checkout {tip}: {e}")
        return False

    result = _rebase(["--update-refs", root])
    if result.returncode != 0:
        _handle_rebase_failure(result.stderr, chain)
        return False

    for branch in chain[1:]:
        print_success(f"Rebased {branch}")

    return True


def _sync_with_onto(chain: list[str], parents: list[str], pre_rebase_sha: dict[str, str]) -> bool:
    """Rebase each branch onto its own parent (parents[i] for chain[i]). Returns True on success.

    pre_rebase_sha holds every branch's SHA from before any rebasing began.
    """
    console.print("  Rebasing stack (using --onto fallback)...")

    for i in range(1, len(chain)):
        parent = parents[i]
        branch = chain[i]

        if parent == chain[0]:
            result = _rebase([parent, branch])
        else:
            # Use --onto with the parent's pre-rebase SHA as the old base
            try:
                new_parent_sha = run_git(["rev-parse", parent])
            except GitError as e:
                print_error(f"Failed to get SHA for {parent}: {e}")
                return False
            result = _rebase(["--onto", new_parent_sha, pre_rebase_sha[parent], branch])

        if result.returncode != 0:
            _handle_rebase_failure(result.stderr, chain[i:])
            return False

        print_success(f"Rebased {branch}")

    return True


def _chain_parents(config: dict, chain: list[str]) -> list[str]:
    """For each branch in a topologically sorted chain, the branch to rebase it onto.

    That is its recorded stack parent when the parent is earlier in the
    chain, otherwise the previous branch (for chains given on the command
    line without stack metadata). The root's entry is "".
    """
    parents = [""] * len(chain)
    pos: dict[str, int] = {}
    for i, branch in enumerate(chain):
        if i > 0:
            parents[i] = chain[i - 1]
            recorded = get_parent_config(config, branch)
            if recorded is not None and pos.get(recorded, i) < i:
                parents[i] = recorded
        pos[branch] = i
    return parents


def _is_linear_chain(config: dict, chain: list[str]) -> bool:
    """True if every branch but the tip has exactly one child: the next branch."""
    for i in range(len(chain) - 1):
        if get_children_config(config, chain[i]) != [chain[i + 1]]:
            return False
    return True


def _rebase_in_progress() -> bool:
    try:
        git_dir = get_git_dir()
    except GitError:
        return False
    return os.path.isdir(os.path.join(git_dir, "rebase-merge")) or os.path.isdir(os.path.join(git_dir, "rebase-apply"))


def _handle_rebase_failure(stderr: str, remaining: list[str]) -> None:
    """Show conflict info and resolution steps.

    When git refused to start the rebase at all (a locked index, a failing
    pre-rebase hook, an unknown upstream) there is nothing to continue, so
    git's output is shown instead of conflict instructions.
    """
    if not _rebase_in_progress():
        print_error("Rebase failed before it started. Nothing was changed.")
        if stderr.strip():
            console.print()
            for line in stderr.strip().splitlines():
                console.print(f"  {line}", markup=False, highlight=False)
        return
    print_error("Rebase conflict encountered")
    console.print()

    # Try to find conflicting files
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
    console.print("    1. Fix the conflicts in the listed files")
    console.print("    2. Run: git add . && git rebase --continue")
    if len(remaining) > 1:
        rest = " ".join(remaining)
        console.print(f"    3. Run: gx sync {rest}")
        console.print("       (to continue syncing the rest of the stack)")
        console.print()
        console.print("  Sync stopped. Downstream branches were not updated.")


def _root_is_fresh(root: str, fetch: bool) -> bool:
    """Refuse to sync onto a root branch that is behind its remote.

    Rebasing onto a stale local root would "succeed" without picking up
    commits that already landed upstream (e.g. a merged parent PR); see
    issue #4.
    """
    status = check_upstream(root, fetch=fetch)
    if status["fetch_error"]:
        print_warning(f"Could not fetch the latest {root}; using the last-known remote state.")
    behind = int(status["behind"])
    if behind == 0:
        return True
    plural = "s" if behind != 1 else ""
    print_error(
        f"{root} is {behind} commit{plural} behind {status['ref']}. "
        f"Syncing now would rebase onto a stale {root}."
    )
    console.print()
    console.print("  Update it first, then re-run gx sync:")
    console.print(f"    git checkout {root} && git pull --ff-only")
    return False


def _push_branches(branches: list[str], leases: dict[str, str]) -> bool:
    """Push all branches in one git push, never overwriting commits the stack hasn't seen."""
    console.print()
    console.print("  Pushing updated branches...")
    pushed = True
    results = force_push_branches(branches, expect=leases)
    for branch in branches:
        error = results.get(branch)
        if error is None:
            print_success(f"Pushed {branch}")
        else:
            pushed = False
            print_warning(f"Failed to push {branch}: {error}")
    return pushed


def sync(
    branches: Optional[List[str]] = typer.Argument(None, help="Branches to sync in order."),
    stack_flag: bool = typer.Option(
        False, "--stack", help="Auto-detect and sync the current branch's full stack."
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show what would happen."),
    no_fetch: bool = typer.Option(
        False, "--no-fetch", help="Don't fetch the root branch's remote before checking it is up to date."
    ),
) -> None:
    """Rebase and push a chain of stacked branches in sequence."""
    try:
        ensure_git_repo()
    except GitError as e:
        print_error(str(e))
        raise typer.Exit(1)

    try:
        original_branch = get_current_branch()
    except GitError:
        original_branch = ""

    # Determine the chain
    if stack_flag:
        chain = _auto_detect_chain()
        if not chain:
            print_info("No stack detected for the current branch.")
            raise typer.Exit(0)
    elif branches:
        chain = topo_sort(list(branches))
    else:
        # Interactive: show the stack and let user confirm
        chain = _auto_detect_chain()
        if not chain:
            print_error("No branches specified. Use --stack or provide branch names.")
            raise typer.Exit(1)

    if len(chain) < 2:
        print_info("Need at least 2 branches (root + 1 child) to sync.")
        raise typer.Exit(0)

    root = chain[0]
    sync_branches = chain[1:]
    config = load_stack_config()
    parents = _chain_parents(config, chain)

    heads = get_local_branch_heads()
    for branch in chain:
        if branch not in heads:
            print_error(f"Branch '{branch}' does not exist.")
            if branch == root:
                console.print("  Its stacked branches need a new parent. Run: gx retarget <branch> <new-parent>")
            raise typer.Exit(1)

    console.print()
    console.print(f"[bold]Syncing stack:[/bold] {' -> '.join(chain)}")
    console.print()

    use_update_refs = supports_update_refs()

    if dry_run:
        strategy = "--update-refs" if use_update_refs else "--onto (fallback)"
        major, minor, _ = get_git_version()
        actions = [
            f"Would sync stack: {' -> '.join(chain)}",
            "",
            f"Git {major}.{minor} detected, will use {strategy} strategy",
        ]
        for i, branch in enumerate(sync_branches, 1):
            actions.append(f"Rebase {branch} onto {parents[i]}")
        actions.append(
            f"Push {', '.join(sync_branches)} with {' '.join(force_push_args())}"
        )
        # Dry run never touches the network: compare against the last-known remote ref.
        status = check_upstream(root, fetch=False)
        if status["behind"]:
            behind = int(status["behind"])
            actions.append("")
            actions.append(
                f"Would abort: {root} is {behind} commit{'s' if behind != 1 else ''} behind {status['ref']}"
            )
        print_dry_run(actions)
        return

    # Check for uncommitted changes
    if not is_clean_working_tree():
        print_warning("You have uncommitted changes. Stash or commit them before syncing.")
        raise typer.Exit(1)

    # Make sure we are not about to rebase onto a stale root (issue #4)
    if not _root_is_fresh(root, fetch=not no_fetch):
        raise typer.Exit(1)
    # Before rewriting anything, note which remote tips each branch already contains.
    leases = integrated_remote_tips(heads, sync_branches)

    # Confirm for long chains
    if len(sync_branches) >= SYNC_CONFIRM_THRESHOLD:
        if not confirm_action(f"Sync {len(sync_branches)} branches?"):
            print_info("Cancelled.")
            raise typer.Exit(0)

    # --update-refs only handles a linear chain; siblings each need their own rebase.
    if use_update_refs and not _is_linear_chain(config, chain):
        print_info("Stack has siblings. Falling back to --onto iteration.")
        use_update_refs = False
    elif not use_update_refs:
        print_info("Git < 2.38 detected. Using --onto fallback.")

    # Execute sync
    if use_update_refs:
        success = _sync_with_update_refs(chain)
    else:
        success = _sync_with_onto(chain, parents, heads)

    if not success:
        raise typer.Exit(1)

    try:
        # Update parent_head for each synced branch (one load, one save)
        config = load_stack_config()
        heads = get_local_branch_heads()
        for i, branch in enumerate(sync_branches, 1):
            if branch in config["branches"]:
                config["branches"][branch]["parent_head"] = heads[parents[i]]
        save_stack_config(config)
        if not _push_branches(sync_branches, leases):
            raise typer.Exit(1)
    except (GitError, OSError) as exc:
        print_error(str(exc))
        raise typer.Exit(1) from exc
    finally:
        if original_branch:
            try:
                checkout_branch(original_branch)
            except GitError as exc:
                print_error(f"Failed to restore {original_branch}: {exc}")
                raise typer.Exit(1) from exc
    console.print()
    print_success(f"Stack sync complete. {len(sync_branches)} branches updated.")


def _auto_detect_chain() -> list[str]:
    """Auto-detect the full stack chain from the current branch."""
    try:
        current = get_current_branch()
    except GitError:
        return []

    # Walk up to find the root (chain includes current), then down to descendants.
    # A cycle in the metadata could list an ancestor again as a descendant.
    chain = get_stack_chain(current)
    seen = set(chain)
    for branch in get_descendants(current):
        if branch not in seen:
            seen.add(branch)
            chain.append(branch)
    return chain
