"""gx undo: Smart undo/redo via reflog walking."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import typer
from rich.markup import escape

from gx.utils.config import UNDO_HISTORY_MAX_ENTRIES
from gx.utils.display import (
    confirm_action,
    console,
    print_dry_run,
    print_error,
    print_info,
    print_success,
    print_table,
)
from gx.utils.git import (
    GitError,
    ensure_git_repo,
    get_current_branch,
    get_git_dir,
    get_last_commit,
    run_git,
    run_git_process,
    time_ago,
)


def _history_path() -> Path:
    # Undo history tracks HEAD movements, which are per-worktree.
    try:
        git_dir = get_git_dir()
    except GitError:
        return Path(".git/gx/undo_history.json")
    return Path(git_dir) / "gx" / "undo_history.json"


def _load_history() -> list[dict]:
    path = _history_path()
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return list(data.get("entries", []))
    except (json.JSONDecodeError, OSError):
        return []


def _save_history(entries: list[dict]) -> None:
    path = _history_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = entries[-UNDO_HISTORY_MAX_ENTRIES:]
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"entries": entries}, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _add_history_entry(
    action_detected: str,
    description: str,
    undo_command: str,
    pre_ref: str,
    post_ref: str,
    index_tree: str = "",
    branch: str = "",
) -> None:
    entries = _load_history()
    entry = {
        "id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "action_detected": action_detected,
        "description": description,
        "undo_command": undo_command,
        "pre_state_ref": pre_ref,
        "post_state_ref": post_ref,
        "undone": False,
        # The ref HEAD pointed at, so redo never moves a different branch
        # that happens to point at the same commit.
        "branch": branch,
    }
    if index_tree:
        entry["index_tree"] = index_tree
    entries.append(entry)
    _save_history(entries)


def _state(type_: str, description: str, action_msg: str, args: list[str], shown: str = "") -> dict:
    return {
        "type": type_,
        "description": description,
        "command": shown or "git " + " ".join(args),
        "args": args,
        "action_msg": action_msg,
    }


UNMERGED_INDEX = (
    "the index has unresolved conflicts (for example from `git stash pop`). "
    "Resolve them with git add, or discard them with git restore, then run gx undo again"
)


class _UnmergedIndex(Exception):
    """The index holds conflicts outside a merge, rebase or cherry-pick.

    Those entries are not staged changes: resetting them would throw away the
    conflict, and the index can't be saved for redo.
    """


def _head_ref() -> str:
    """refs/heads/<branch>, or "HEAD" when detached."""
    return run_git(["symbolic-ref", "-q", "HEAD"], check=False) or "HEAD"


def _describe_ref(ref: str) -> str:
    return "a detached HEAD" if ref == "HEAD" else ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref


def _head_sha() -> str:
    return run_git(["rev-parse", "--verify", "-q", "HEAD"], check=False)


def _detect_state() -> dict | None:
    """Detect the most recent undoable action using priority-based state inspection."""
    try:
        git_dir = get_git_dir()
    except GitError:
        return None

    # Priority 1: Active merge conflict
    if os.path.exists(os.path.join(git_dir, "MERGE_HEAD")):
        return _state("merge_conflict", "merge conflict in progress",
                      "Abort the merge. Returns to pre-merge state.", ["merge", "--abort"])

    # Priority 2: Rebase in progress
    rebase_merge = os.path.join(git_dir, "rebase-merge")
    rebase_apply = os.path.join(git_dir, "rebase-apply")
    if os.path.isdir(rebase_merge) or os.path.isdir(rebase_apply):
        return _state("rebase", "rebase in progress",
                      "Abort the rebase. Returns to pre-rebase state.", ["rebase", "--abort"])

    if os.path.exists(os.path.join(git_dir, "CHERRY_PICK_HEAD")):
        return _state("cherry_pick", "cherry-pick in progress",
                      "Abort the cherry-pick. Returns to pre-cherry-pick state.", ["cherry-pick", "--abort"])

    # Priority 3: Staged files
    if run_git(["ls-files", "--unmerged"], check=False):
        raise _UnmergedIndex(UNMERGED_INDEX)
    staged = run_git(["diff", "--cached", "--name-only"])
    if staged:
        count = len(staged.splitlines())
        # No "HEAD" argument, so this also works before the first commit.
        return _state("stage", f"{count} staged file{'s' if count != 1 else ''}",
                      "Unstage all files. Changes stay in your working tree.", ["reset", "-q"])

    # Priority 4: the newest reflog entry of the current branch (of HEAD when
    # detached). Only that entry describes the commit HEAD points at now:
    # older entries may belong to other branches (checkouts are logged in
    # HEAD's reflog), so resetting to them would move this branch somewhere
    # unrelated.
    try:
        branch = get_current_branch()
        ref, short = f"refs/heads/{branch}", branch
    except GitError:
        ref, short = "HEAD", "HEAD"
    action = run_git(["reflog", "show", "--format=%gs", "-n", "1", ref, "--"], check=False).lower()
    is_commit = action.startswith("commit")
    is_merge = action.startswith("merge ")
    if (not is_commit and not is_merge) or action.startswith("commit (initial)"):
        return None
    commit = get_last_commit()
    if not commit:
        return None
    # Check for an amend first: amending a merge commit leaves a commit with
    # two parents, and undoing that must restore the merge as it was before
    # the amend, not drop the merge.
    if action.startswith("commit (amend)"):
        return _state("amend", "amended commit", "Restore pre-amend state. Your changes will be preserved.",
                      ["reset", "--soft", f"{ref}@{{1}}"], shown=f"git reset --soft {short}@{{1}}")
    parents = run_git(["rev-list", "--parents", "-n", "1", "HEAD"], check=False).split()
    if len(parents) > 2:
        return _state(
            "merge_commit", f'merge commit "{commit["message"]}" ({commit["short_hash"]})',
            "Reset to before the merge commit. Uncommitted changes are kept; git refuses if they would be overwritten.",
            ["reset", "--keep", "HEAD~1"],
        )
    if is_merge or len(parents) < 2:
        # A fast-forward merge or a root commit: there is no single commit to drop.
        return None
    msg = commit["message"]
    short_hash = commit["short_hash"]
    age = time_ago(commit["date"])
    return _state("commit", f'commit "{msg}" ({short_hash}, {age})',
                  "Soft reset to previous commit. Your changes will be preserved in staging.",
                  ["reset", "--soft", "HEAD~1"])


def undo(
    dry_run: bool = typer.Option(False, "--dry-run", help="See what would be undone without doing it."),
    history: bool = typer.Option(False, "--history", help="Show undo/redo history."),
) -> None:
    """Smart undo. Detects the last git action and reverses it."""
    try:
        ensure_git_repo()
    except GitError as e:
        print_error(str(e))
        raise typer.Exit(1)

    if history:
        _show_history()
        return

    try:
        state = _detect_state()
    except _UnmergedIndex as e:
        print_error(f"Can't undo: {e}.")
        raise typer.Exit(1)
    if state is None:
        print_info("Nothing to undo.")
        raise typer.Exit(0)

    console.print()
    console.print(f"[bold]Detected:[/bold] {escape(state['description'])}")
    console.print()
    console.print(f"  Action:  {state['action_msg']}", markup=False)
    console.print(f"  Command: {state['command']}", markup=False)

    if dry_run:
        print_dry_run([
            f"Would run: {state['command']}",
            f"Result:    {state['action_msg']}",
        ])
        return

    if not confirm_action("Proceed with undo?"):
        print_info("Cancelled.")
        raise typer.Exit(0)

    # Capture pre-state
    pre_ref = _head_sha()

    index_tree = ""
    if state["type"] == "stage":
        # Remember the exact index so redo can restore it. Without it a redo
        # could only guess, so don't unstage anything.
        try:
            index_tree = run_git(["write-tree"])
        except GitError as e:
            print_error(f"Can't record the staged files, so nothing was unstaged: {e}")
            raise typer.Exit(1)
    branch_ref = _head_ref()

    # Execute the undo
    try:
        run_git(state["args"])
    except GitError as e:
        print_error(f"Undo failed: {e}")
        raise typer.Exit(1)

    # Capture post-state
    post_ref = _head_sha()

    # Record history
    _add_history_entry(
        action_detected=state["type"],
        description=f"Undo {state['description']}",
        undo_command=state["command"],
        pre_ref=pre_ref,
        post_ref=post_ref,
        index_tree=index_tree,
        branch=branch_ref,
    )

    console.print()
    if state["type"] == "stage":
        print_success("Unstaged files. Your changes are preserved in the working tree.")
    elif state["type"] == "commit":
        print_success("Undone. Your changes from that commit are now staged.")
        print_info("Run `gx redo` to reverse this.")
    elif state["type"] == "merge_conflict":
        print_success("Merge aborted. Working tree restored to pre-merge state.")
    elif state["type"] == "rebase":
        print_success("Rebase aborted. Working tree restored to pre-rebase state.")
    elif state["type"] == "cherry_pick":
        print_success("Cherry-pick aborted.")
    elif state["type"] == "amend":
        print_success("Restored pre-amend state.")
    elif state["type"] == "merge_commit":
        print_success("Merge commit undone.")
    else:
        print_success("Undone.")


def redo() -> None:
    """Redo the last undo."""
    try:
        ensure_git_repo()
    except GitError as e:
        print_error(str(e))
        raise typer.Exit(1)

    entries = _load_history()
    if not entries:
        print_info("Nothing to redo.")
        raise typer.Exit(0)

    # Find the last undo entry that hasn't been redone
    last_undo = None
    for entry in reversed(entries):
        if not entry.get("undone", False):
            last_undo = entry
            break

    if last_undo is None:
        print_info("Nothing to redo.")
        raise typer.Exit(0)

    action_type = last_undo.get("action_detected", "")
    if action_type in ("merge_conflict", "rebase", "cherry_pick"):
        print_info("An aborted merge, rebase or cherry-pick can't be redone. Start it again with git.")
        raise typer.Exit(0)

    recorded_ref = last_undo.get("branch", "")
    if not recorded_ref:
        print_error("Cannot redo. This undo was recorded by an older gx that did not note the branch.")
        print_info("Use `gx undo --history` to review past actions.")
        raise typer.Exit(1)
    current_ref = _head_ref()
    if current_ref != recorded_ref:
        print_error(
            f"Cannot redo. The undo was made on {_describe_ref(recorded_ref)}, "
            f"but you are on {_describe_ref(current_ref)}."
        )
        console.print(f"  Switch back to {_describe_ref(recorded_ref)} first.", markup=False)
        raise typer.Exit(1)

    current_head = _head_sha()
    post_ref = last_undo.get("post_state_ref", "")
    if current_head != post_ref:
        print_error("Cannot redo. Repo state has changed since last undo.")
        console.print(f"  Expected HEAD at {post_ref[:7]}, but found {current_head[:7]}.")
        console.print("  You may have run other git commands since the undo.")
        print_info("Use `gx undo --history` to review past actions.")
        raise typer.Exit(1)

    pre_ref = last_undo.get("pre_state_ref", "")
    if action_type == "stage":
        tree = last_undo.get("index_tree", "")
        if not tree:
            print_error("Cannot redo. The staged files were not recorded.")
            raise typer.Exit(1)
        # read-tree replaces the whole index: refuse if anything was staged
        # since the undo, rather than silently unstage it.
        if run_git_process(["diff", "--cached", "--quiet"]).returncode != 0:
            print_error("Cannot redo. Files have been staged since the undo; redo would replace them.")
            raise typer.Exit(1)
        args = ["read-tree", tree]
    elif not pre_ref:
        print_error("Cannot redo. No pre-state reference found.")
        raise typer.Exit(1)
    elif action_type == "merge_commit":
        args = ["reset", "--keep", pre_ref]
    else:
        args = ["reset", "--soft", pre_ref]

    console.print()
    console.print(f"[bold]Redoing:[/bold] {escape(last_undo['description'])}")

    if not confirm_action("Proceed with redo?"):
        print_info("Cancelled.")
        raise typer.Exit(0)

    # None of these touch uncommitted changes in the working tree: --soft
    # leaves it alone, --keep refuses instead of overwriting local edits, and
    # read-tree only replaces the index (checked above to hold nothing new).
    try:
        run_git(args)
    except GitError as e:
        print_error(f"Redo failed: {e}")
        raise typer.Exit(1)

    # Mark as redone
    last_undo["undone"] = True
    _save_history(entries)

    console.print()
    print_success("Redone.")


def _show_history() -> None:
    entries = _load_history()
    if not entries:
        print_info("No undo/redo history.")
        return

    console.print()
    console.print("[bold]Undo/Redo History (last 10):[/bold]")
    console.print()

    rows = []
    for i, entry in enumerate(reversed(entries[-10:]), 1):
        ts = time_ago(entry.get("timestamp", ""))
        action = entry.get("action_detected", "?")
        desc = entry.get("description", "")
        status = "redone" if entry.get("undone") else "active"
        rows.append([str(i), ts, action, desc, status])

    print_table(
        headers=["#", "Time", "Action", "Description", "Status"],
        rows=rows,
    )
