"""Bounded views of official operator template files in a seat's own isolated worktree."""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from ..agents.bus_store import AgentBusStore
from ..services.workspace_meta import resolve_problem_repo
from .handlers_board import bound_problem
from .peek import agent_row


TEMPLATE_FILES = frozenset({
    "kernel.asc", "main.asc", "reference.py", "sample.py", "PROBLEM.md", "README.md",
})
MAX_SOURCE_BYTES = 512 * 1024
PAGE_BYTES = 2800
REVIEW_SCOPE_ROLES = frozenset({"orchestrator", "bench_reviewer", "bench_calibrator"})
ACTIVE = frozenset({"working", "idle", "compacting", "spawning", "waiting_input"})


def problem_checkout(workspace: Path, problem: str) -> tuple[str, Path]:
    title, repo, known = resolve_problem_repo(workspace, problem)
    if not known or not repo.is_relative_to(workspace) or repo == workspace:
        raise PermissionError("The assigned problem must belong to this contest")
    return title, repo


def active_problem_worktrees(workspace: Path, title: str, repo: Path, seat: str = "") -> list[dict[str, Any]]:
    parent = repo / ".worktrees"
    if parent.is_symlink():
        raise PermissionError("The worktree directory must belong to the problem checkout")
    rows = []
    for row in AgentBusStore(workspace).list_agents(include_stopped=False, limit=-1):
        if (row["problem"].casefold() != title.casefold() or row["status"] not in ACTIVE
                or Path(row["workspace"]) != workspace or row["worktree_mode"] != "isolated"):
            continue
        tree = Path(row["worktree"])
        if tree.parent != parent or tree.is_symlink() or not tree.is_dir():
            continue
        if seat and seat not in (row["agent_id"], row.get("seat"), row["branch"], tree.name):
            continue
        rows.append(row)
    if seat and len(rows) != 1:
        raise ValueError("Choose one active sibling seat by its agent ID or seat name")
    return rows


def read_seat_source(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Read text only. The authenticated route supplies the seat and the registry supplies its path."""
    if set(args) - {"_caller_agent_id", "_caller_role", "_worker_request", "file", "offset", "sha256",
                    "edits", "problem", "seat", "agent_id"}:
        raise ValueError("Unsupported source arguments")
    caller = args.get("_caller_agent_id")
    workspace = workspace.expanduser().resolve()
    read_only = args.get("_caller_role") in REVIEW_SCOPE_ROLES
    if read_only and "edits" in args:
        raise PermissionError("This role has read-only seat source access")
    seat = args.get("seat") or args.get("agent_id")
    file = args.get("file", "kernel.asc")
    offset = args.get("offset", 0)
    if file not in (*TEMPLATE_FILES, "suite.json") or type(offset) is not int or offset < 0:
        raise ValueError("Expected a template filename and a nonnegative character offset")
    if read_only:
        problem, own = bound_problem(args, workspace, args.get("problem"))
        if not problem and seat and args.get("_caller_role") == "orchestrator":
            problem = (agent_row(workspace, seat) or {}).get("problem", "")
        if not problem:
            raise ValueError("Specify a problem or an active agent ID")
        title, repo = problem_checkout(workspace, problem)
        if file == "suite.json":
            from scheduler.suite import load_suite

            data = json.dumps(load_suite(workspace, title), ensure_ascii=False, indent=2).encode()
            return _source_page(args, title, file, data)
        if seat:
            row, = active_problem_worktrees(workspace, title, repo, str(seat))
            tree = Path(row["worktree"])
        else:
            tree = Path(own["worktree"]) if own else repo
    else:
        if not caller or seat or "problem" in args or file == "suite.json":
            raise PermissionError("An authenticated worker may read its own isolated seat")
        row = agent_row(workspace, caller, isolation=True)
        if not row or row["status"] not in ACTIVE or row["worktree_mode"] != "isolated":
            raise PermissionError("The seat must be active and isolated")
        if Path(row["workspace"]) != workspace or not row["problem"]:
            raise PermissionError("Seat workspace or problem mismatch")
        title, repo = problem_checkout(workspace, row["problem"])
        tree = Path(row["worktree"])
    if not (tree.parent == repo / ".worktrees" or (read_only and tree == repo)):
        raise PermissionError("The assigned worktree must be a direct isolated checkout")

    # Pin each directory before opening the next component. A renamed directory or
    # a replaced symlink cannot redirect this read into another seat or into user state.
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        folder = os.open(workspace, dir_flags)
        stack.callback(os.close, folder)
        for part in tree.relative_to(workspace).parts:
            folder = os.open(part, dir_flags, dir_fd=folder)
            stack.callback(os.close, folder)
        fd = os.open(file, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=folder)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_SOURCE_BYTES:
                raise PermissionError("Expected a bounded, regular template file with one link")
            data = source.read(MAX_SOURCE_BYTES + 1)
    return _source_page(args, title, file, data)


def _source_page(args: dict[str, Any], title: str, file: str, data: bytes) -> dict[str, Any]:
    if len(data) > MAX_SOURCE_BYTES:
        raise ValueError("Template file exceeds the size limit")
    offset = args.get("offset", 0)
    content = data.decode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    if "sha256" in args and args["sha256"] != digest:
        raise ValueError("The source changed. Read its current SHA-256 before continuing")
    result = {"problem": title, "file": file, "sha256": digest}
    if "edits" in args:
        if file != "kernel.asc" or offset or args.get("sha256") != digest:
            raise ValueError("An edit proposal requires kernel.asc and its current full SHA-256")
        edits = args["edits"]
        if not isinstance(edits, list) or not 1 <= len(edits) <= 16:
            raise ValueError("Supply 1 to 16 exact text replacements")
        updated = content
        for edit in edits:
            if not isinstance(edit, dict) or set(edit) != {"before", "after"}:
                raise ValueError("Each replacement requires before and after")
            before, after = edit["before"], edit["after"]
            if not isinstance(before, str) or not before or not isinstance(after, str):
                raise ValueError("Replacement values must be text and before must be nonempty")
            if len(before) + len(after) > 32768 or updated.count(before) != 1:
                raise ValueError("Each replacement must be bounded and match exactly once")
            updated = updated.replace(before, after, 1)
        encoded = updated.encode("utf-8")
        if updated == content or len(encoded) > MAX_SOURCE_BYTES:
            raise ValueError("Expected a changed, bounded kernel")
        # This is proposal data. It does not write the worktree or Git refs.
        result["proposed_sha256"] = hashlib.sha256(encoded).hexdigest()
        delta = difflib.unified_diff(
            content.splitlines(keepends=True), updated.splitlines(keepends=True),
            fromfile="a/kernel.asc", tofile="b/kernel.asc",
        )
        result["diff"] = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n"
                                 for line in delta)
        result["applied"] = False
        return result
    if offset > len(content):
        raise ValueError("Offset past the end of the template file")
    window = content[offset:offset + PAGE_BYTES].encode("utf-8")[:PAGE_BYTES].decode("utf-8", "ignore")
    end = offset + len(window)
    return {**result, "text": window, "next_offset": end if end < len(content) else None}
