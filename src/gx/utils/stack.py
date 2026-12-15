"""Stack config I/O, data model, and branch tree builder."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import typer

from gx.utils.git import (
    GitError,
    get_common_dir,
    get_current_branch,
    get_head_branch,
    run_git,
)

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class BranchMeta:
    parent: str
    parent_head: str
    pr_number: int | None = None


@dataclass
class BranchNode:
    name: str
    commit_sha: str = ""
    is_head: bool = False
    is_orphan: bool = False
    is_merged: bool = False
    children: list["BranchNode"] = field(default_factory=list)
    ahead: int = 0
    behind: int = 0


@dataclass
class BranchStack:
    roots: list[BranchNode] = field(default_factory=list)
    all_nodes: dict[str, BranchNode] = field(default_factory=dict)
    main_branch: str = "main"
    orphans: list[BranchNode] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Config I/O
# ---------------------------------------------------------------------------

def _config_path() -> Path:
    # The common git dir is shared by all linked worktrees (and is a real
    # directory even when <worktree>/.git is a file).
    try:
        git_dir = get_common_dir()
    except GitError:
        return Path(".git/gx/stack.json")
    return Path(git_dir) / "gx" / "stack.json"


def _migrate_config(data: dict) -> dict:
    """Migrate old 'relationships' format to new 'branches' format."""
    if "relationships" in data and "branches" not in data:
        branches: dict[str, dict] = {}
        for child, parent in data["relationships"].items():
            try:
                parent_head = run_git(["merge-base", f"refs/heads/{child}", f"refs/heads/{parent}"])
            except GitError:
                parent_head = ""
            branches[child] = {"parent": parent, "parent_head": parent_head}
        data["branches"] = branches
        del data["relationships"]
    return data


def load_stack_config() -> dict:
    """Load .git/gx/stack.json. Returns empty config if missing."""
    path = _config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("metadata", {}), dict):
            raise ValueError("expected an object with optional metadata")
        for key in ("branches", "relationships"):
            entries = data.get(key, {})
            if not isinstance(entries, dict):
                raise ValueError(f"invalid {key}")
            for child, entry in entries.items():
                parent = entry.get("parent") if key == "branches" and isinstance(entry, dict) else entry
                if not isinstance(parent, str) or not parent or (key == "branches" and not isinstance(entry, dict)):
                    raise ValueError(f"invalid parent for {child}")
                if key == "branches" and not isinstance(entry.get("landed_parent"), (str, type(None))):
                    raise ValueError(f"invalid landed_parent for {child}")
        data = _migrate_config(data)
        if "branches" not in data:
            data["branches"] = {}
        metadata = data.setdefault("metadata", {})
        # As in the Go version, a missing or empty trunk is the head branch.
        if not metadata.get("main_branch"):
            metadata["main_branch"] = get_head_branch()
        return dict(data)
    except FileNotFoundError:
        return {"branches": {}, "metadata": {"main_branch": get_head_branch()}}
    except (ValueError, OSError) as exc:
        typer.echo(f"Cannot read {path}: {exc}. Repair stack.json before continuing.", err=True)
        raise typer.Exit(1) from exc


def get_configured_trunk() -> str:
    """The trunk recorded by gx init (--trunk), or "" when there is no readable stack config."""
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    metadata = data.get("metadata") if isinstance(data, dict) else None
    trunk = metadata.get("main_branch") if isinstance(metadata, dict) else None
    return trunk if isinstance(trunk, str) else ""


def save_stack_config(config: dict) -> None:
    """Write config to .git/gx/stack.json."""
    path = _config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    config.setdefault("metadata", {})
    config["metadata"]["last_updated"] = datetime.now(timezone.utc).isoformat()
    # Atomic write: a crash mid-write must not leave a truncated config.
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(config, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def record_relationship(child: str, parent: str) -> None:
    """Add or update a parent-child relationship with parent_head."""
    config = load_stack_config()
    try:
        parent_head = run_git(["rev-parse", "--verify", "-q", f"refs/heads/{parent}"])
    except GitError:
        parent_head = ""
    config["branches"][child] = {"parent": parent, "parent_head": parent_head}
    save_stack_config(config)


def _get_branches(config: dict) -> dict:
    """Get the branches dict from a loaded config."""
    return dict(config.get("branches", {}))


def get_parent(branch: str) -> str | None:
    """Return the parent branch name, or None."""
    return get_parent_config(load_stack_config(), branch)


def get_parent_config(config: dict, branch: str) -> str | None:
    """Return the parent branch name from a loaded config, or None."""
    entry = _get_branches(config).get(branch)
    if entry is None:
        return None
    return str(entry["parent"])


def get_parent_head(branch: str) -> str | None:
    """Return the stored parent_head SHA for a branch, or None."""
    return get_parent_head_config(load_stack_config(), branch)


def get_parent_head_config(config: dict, branch: str) -> str | None:
    """Return the stored parent_head SHA from a loaded config, or None."""
    entry = _get_branches(config).get(branch)
    if entry is None:
        return None
    head = entry.get("parent_head", "")
    return str(head) if head else None


def get_landed_parent(branch: str) -> str:
    """The deleted parent whose commits the branch may still carry, or "".

    landed_parent is set when gx moved the branch to its parent because the old
    parent, named here, was deleted after landing there. The branch may still
    carry that parent's commits, up to parent_head; retarget leaves them out.
    Syncing or retargeting the branch clears it.
    """
    entry = _get_branches(load_stack_config()).get(branch) or {}
    return str(entry.get("landed_parent") or "")


def get_children(branch: str) -> list[str]:
    """Return all branches that have this branch as their parent."""
    return get_children_config(load_stack_config(), branch)


def get_children_config(config: dict, branch: str) -> list[str]:
    """Return all branches that have this branch as their parent, from a loaded config."""
    return [
        child for child, meta in _get_branches(config).items()
        if meta.get("parent") == branch
    ]


def get_stack_chain(branch: str) -> list[str]:
    """Walk up from branch to root, return the full chain ordered root-first."""
    return _chain(load_stack_config()["branches"], branch)


def _chain(branches: dict, branch: str) -> list[str]:
    chain = [branch]
    visited: set[str] = {branch}
    current = branch
    while current in branches:
        parent = branches[current]["parent"]
        if parent in visited:
            break
        visited.add(parent)
        chain.append(parent)
        current = parent
    chain.reverse()
    return chain


def get_descendants(branch: str) -> list[str]:
    """Walk down from branch, return all descendants in topological order."""
    config = load_stack_config()
    branches = config["branches"]
    child_map: dict[str, list[str]] = {}
    for child, meta in branches.items():
        child_map.setdefault(meta["parent"], []).append(child)

    result: list[str] = []
    visited: set[str] = {branch}

    def _walk(node: str) -> None:
        for child in sorted(child_map.get(node, [])):
            if child in visited:
                continue
            visited.add(child)
            result.append(child)
            _walk(child)

    _walk(branch)
    return result


def topo_sort(branches_list: list[str], config: dict | None = None) -> list[str]:
    """Sort branches so parents always come before children (Kahn's algorithm).

    Branches that don't depend on each other keep the order they were given
    in, so a chain like "main feature-a feature-b" without stack metadata
    stays as written instead of being sorted by name.
    """
    if config is None:
        config = load_stack_config()
    branches = config["branches"]
    branch_set = set(branches_list)

    children_of: dict[str, list[str]] = {}
    in_degree: dict[str, int] = {b: 0 for b in branches_list}
    for branch in branches_list:
        parent = branches.get(branch, {}).get("parent")
        if parent in branch_set and parent != branch:
            children_of.setdefault(parent, []).append(branch)
            in_degree[branch] += 1

    # Always take the earliest ready branch in input order.
    result: list[str] = []
    done: set[str] = set()
    while len(result) < len(branches_list):
        ready = next((b for b in branches_list if b not in done and in_degree[b] == 0), None)
        if ready is None:
            # A cycle: append the rest as given.
            result.extend(b for b in branches_list if b not in done)
            break
        done.add(ready)
        result.append(ready)
        for child in children_of.get(ready, []):
            in_degree[child] -= 1
    return result


def _landed_in(branch: str, sha: str) -> bool:
    """True if the commits up to sha are in branch or in origin/<branch>.

    The remote has them first when a PR was merged and the local branch isn't
    updated yet. Unknown counts as not landed.
    """
    from gx.utils.git import integrated

    for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"):
        tip = run_git(["rev-parse", "--verify", "-q", ref], check=False)
        if tip and integrated(tip, sha):
            return True
    return False


def _remove_from_config(config: dict, branch: str, landed: Callable[[str, str], bool] | None = None) -> None:
    """Drop branch from config and move its children onto its parent.

    A child's parent_head marks where the child's own commits start, and
    retarget leaves out everything before it. It still points at the removed
    branch, which is right when that branch's work has landed in the new
    parent: landed_parent then tells retarget there is something to leave out.
    Otherwise parent_head is moved back to where the removed branch started,
    so the child keeps those commits instead of losing them.
    landed may be None to skip that check (the child keeps its parent_head).
    """
    branches = config["branches"]
    entry = branches.pop(branch, None)
    new_parent = entry["parent"] if entry else config.get("metadata", {}).get("main_branch", "")
    removed_head = entry.get("parent_head", "") if entry else ""
    removed_landed = entry.get("landed_parent", "") if entry else ""
    for child in sorted(branches):
        meta = branches[child]
        if meta.get("parent") != branch:
            continue
        if not new_parent or new_parent in (child, branch):
            del branches[child]
            continue
        meta["parent"] = new_parent
        if landed is None or not meta.get("parent_head"):
            continue
        if landed(new_parent, meta["parent_head"]):
            meta["landed_parent"] = branch
            continue
        meta["parent_head"] = removed_head
        meta.pop("landed_parent", None)
        if removed_landed:
            meta["landed_parent"] = removed_landed


def cycle_from(config: dict, branch: str) -> list[str] | None:
    """Follow parents up from branch; return the loop it runs into, e.g. [A, B, A]."""
    branches = config.get("branches", {})
    seen: dict[str, int] = {}
    path: list[str] = []
    cur = branch
    while True:
        if cur in seen:
            return path[seen[cur]:] + [cur]
        seen[cur] = len(path)
        path.append(cur)
        if cur not in branches:
            return None
        cur = branches[cur]["parent"]


def remove_branch(branch: str) -> None:
    """Remove a branch from the config.

    Branches stacked on it are re-parented onto its parent, so deleting a
    branch never drops the rest of its stack from the config.
    """
    config = load_stack_config()
    _remove_from_config(config, branch, _landed_in)
    save_stack_config(config)


def parents_first(config: dict, names: list[str]) -> list[str]:
    """Sort names so that a branch comes after the ones it is stacked on.

    Removed in that order, a child is always moved onto a branch that is
    still there, where the check for landed commits can look.
    """
    return sorted(names, key=lambda b: (len(_chain(config["branches"], b)), b))


def clean_deleted_branches() -> None:
    """Remove entries for branches that no longer exist locally (re-parenting children)."""
    config = load_stack_config()
    output = run_git(["for-each-ref", "--format=%(refname)", "refs/heads/"], check=False)
    existing = {ref[len("refs/heads/"):] for ref in output.splitlines() if ref.startswith("refs/heads/")}
    gone = parents_first(config, [b for b in config["branches"] if b not in existing])
    for branch in gone:
        _remove_from_config(config, branch, _landed_in)
    if gone:
        save_stack_config(config)


# ---------------------------------------------------------------------------
# Tree builder
# ---------------------------------------------------------------------------

def build_branch_stack() -> BranchStack:
    """Construct the branch hierarchy for display.

    Read-only: only branches recorded in stack.json (plus trunk and their
    parents) are shown, and nothing is written back.
    """
    main = get_head_branch()
    config = load_stack_config()
    branches = {k: dict(v) for k, v in config["branches"].items()}

    # All local branches with SHAs, in one call
    fmt = "%(refname)\t%(objectname)"
    output = run_git(["for-each-ref", "--format=" + fmt, "refs/heads/"])
    branch_shas: dict[str, str] = {}
    for line in output.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[0].startswith("refs/heads/"):
            branch_shas[parts[0][len("refs/heads/"):]] = parts[1]

    if not branch_shas:
        return BranchStack(main_branch=main)

    # Ignore entries for deleted branches; show children of a deleted parent under trunk.
    for child in list(branches):
        if child not in branch_shas:
            del branches[child]
    for child, meta in branches.items():
        if meta["parent"] not in branch_shas and meta["parent"] != main:
            meta["parent"] = main

    try:
        current = get_current_branch()
    except GitError:
        current = ""

    nodes: dict[str, BranchNode] = {}
    if main in branch_shas:
        nodes[main] = BranchNode(name=main, commit_sha=branch_shas[main], is_head=(main == current))
    for child, meta in branches.items():
        for name in (child, meta["parent"]):
            if name not in nodes and name in branch_shas:
                nodes[name] = BranchNode(name=name, commit_sha=branch_shas[name], is_head=(name == current))

    for child, meta in branches.items():
        if child in nodes and meta["parent"] in nodes:
            nodes[meta["parent"]].children.append(nodes[child])

    # Ahead/behind per branch. A branch is merged into its parent exactly when
    # it has no commits the parent lacks, so ahead == 0 gives the merged status
    # without a separate `git branch --merged` call per parent.
    for child, meta in branches.items():
        parent = meta["parent"]
        if child not in nodes or parent not in nodes:
            continue
        try:
            # SHAs, not names: a tag named like the branch would win.
            ahead, behind = run_git(
                ["rev-list", "--left-right", "--count", f"{nodes[child].commit_sha}...{nodes[parent].commit_sha}"]
            ).split()
            nodes[child].ahead = int(ahead)
            nodes[child].behind = int(behind)
            nodes[child].is_merged = nodes[child].ahead == 0
        except (GitError, ValueError):
            pass

    roots: list[BranchNode] = []
    orphans: list[BranchNode] = []
    for name, node in nodes.items():
        if name not in branches:
            if node.children or name == main:
                roots.append(node)
            else:
                node.is_orphan = True
                orphans.append(node)

    roots.sort(key=lambda n: (n.name != main, n.name))

    def _sort_children(node: BranchNode, seen: set[str]) -> None:
        if node.name in seen:
            return
        seen.add(node.name)
        node.children.sort(key=lambda n: n.name)
        for child in node.children:
            _sort_children(child, seen)

    seen: set[str] = set()
    for root in roots:
        _sort_children(root, seen)

    return BranchStack(roots=roots, all_nodes=nodes, main_branch=main, orphans=orphans)
