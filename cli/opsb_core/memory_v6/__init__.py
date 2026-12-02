"""File-backed memory for contest evidence, seat notes and cache-pinned prompt cards."""

from __future__ import annotations

import fcntl
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


def _component(name: str) -> str:
    if not name or name in (".", "..") or "/" in name or "\\" in name or not name.isprintable():
        raise ValueError(f"Invalid memory path component: {name!r}")
    return name


def _problem_location(workspace: Path | str, problem: str) -> tuple[Path, str, Path | None]:
    from ..config import canonical_workspace
    from ..services.workspace_meta import resolve_problem_repo

    ws = canonical_workspace(workspace)
    title, repo, _ = resolve_problem_repo(ws, _component(problem))
    return ws, _component(title), repo / ".parhelion" if repo != ws and repo.is_dir() else None


def _atomic_text(path: Path, text: str, *, create_only: bool = False) -> bool:
    data = text.encode("utf-8")
    if create_only:
        if path.exists():
            return False
    else:
        try:
            if path.read_bytes() == data:
                return False
        except FileNotFoundError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.close()
            if create_only:
                try:
                    os.link(staged, path)
                except FileExistsError:
                    return False
            else:
                staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)
    return True


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _ignore_memory_files(directory: Path) -> None:
    path = directory / ".gitignore"
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = ""
    if text.rstrip().splitlines()[-1:] != ["*"]:
        _atomic_text(path, (text.rstrip() + "\n" if text.strip() else "") + "*\n")


def _line_budget(text: str, limit: int) -> str:
    return "".join(text.splitlines(keepends=True)[:limit])
