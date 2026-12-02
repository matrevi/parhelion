"""Append-only, free-form seat notes."""

from __future__ import annotations

import fcntl
from pathlib import Path
from typing import Any

from ..config import utc_now, workspace_state_dir
from . import _component, _ignore_memory_files, _problem_location


def _note_dirs(workspace: Path | str, problem: str) -> tuple[Path | None, Path]:
    ws, title, directory = _problem_location(workspace, problem)
    return directory, workspace_state_dir(ws) / "notes" / title


def _append(path: Path, body: str, tag: str, *, once: bool = False) -> bool:
    label = " ".join(tag.split())
    heading = utc_now().isoformat(timespec="seconds") + (f" [{label}]" if label else "")
    body = body.rstrip("\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8", errors="replace") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        if once:
            stream.seek(0)
            if any(line.rstrip("\n") == body for line in stream):
                return False
        stream.write(f"\n## {heading}\n\n{body}\n")
    return True


def append_note(workspace: Path | str, problem: str, seat: str, body: str, *, tag: str = "") -> Path:
    filename = f"{_component(seat)}.md"
    directory, fallback = _note_dirs(workspace, problem)
    if directory is not None:
        _ignore_memory_files(directory)
    path = (directory / "notes" if directory is not None else fallback) / filename
    _append(path, body, tag)
    return path


def read_notes(workspace: Path | str, problem: str, *, max_bytes: int = 12000) -> list[dict[str, Any]]:
    directory, fallback = _note_dirs(workspace, problem)
    folders = [fallback] if directory is None else [fallback, directory / "notes"]
    files = []
    for folder in folders:
        for path in folder.glob("*.md"):
            try:
                files.append((path.stat().st_mtime_ns, path))
            except OSError:
                continue
    out = []
    for mtime, path in sorted(files, reverse=True):
        if max_bytes <= 0:
            break
        try:
            with path.open("rb") as stream:
                size = stream.seek(0, 2)
                stream.seek(max(0, size - max_bytes))
                tail = stream.read(max_bytes)
        except OSError:
            continue
        if tail:
            out.append({"seat": path.stem, "path": str(path), "mtime_ns": mtime,
                        "text": tail.decode("utf-8", errors="ignore")})
            max_bytes -= len(tail)
    return out
