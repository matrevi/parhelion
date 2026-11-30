"""Bounded views of official operator template files in a seat's own isolated worktree."""
from __future__ import annotations

import difflib
import hashlib
import os
import stat
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from ..drivers.brief import resolve_problem_repo
from .peek import agent_row


TEMPLATE_FILES = frozenset({
    "kernel.asc", "main.asc", "reference.py", "sample.py", "PROBLEM.md", "README.md",
})
MAX_SOURCE_BYTES = 512 * 1024
PAGE_BYTES = 2800


def read_seat_source(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Read text only. The authenticated route supplies the seat and the registry supplies its path."""
    if set(args) - {"_caller_agent_id", "file", "offset", "sha256", "edits"}:
        raise ValueError("Unsupported source arguments")
    caller = args.get("_caller_agent_id")
    if not caller:
        raise PermissionError("An authenticated worker seat is required")
    row = agent_row(workspace, caller, isolation=True)
    if not row or row["status"] not in {"working", "idle"} or row["worktree_mode"] != "isolated":
        raise PermissionError("The seat must be active and isolated")
    file = args.get("file", "kernel.asc")
    offset = args.get("offset", 0)
    if not isinstance(file, str) or file not in TEMPLATE_FILES or type(offset) is not int or offset < 0:
        raise ValueError("Expected a template filename and a nonnegative character offset")
    if Path(row["workspace"]) != workspace or not row["problem"]:
        raise PermissionError("Seat workspace or problem mismatch")
    _, repo, problem = resolve_problem_repo(workspace, row["problem"])
    tree = Path(row["worktree"])
    if not problem or not repo.is_relative_to(workspace) or repo == workspace:
        raise PermissionError("The assigned problem must belong to this contest")
    if tree.parent != repo / ".worktrees" or not tree.name or tree.name in {".", ".."}:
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
    if len(data) > MAX_SOURCE_BYTES:
        raise ValueError("Template file exceeds the size limit")
    content = data.decode("utf-8")
    digest = hashlib.sha256(data).hexdigest()
    if "sha256" in args and args["sha256"] != digest:
        raise ValueError("The source changed. Read its current SHA-256 before continuing")
    result = {"problem": row["problem"], "file": file, "sha256": digest}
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
