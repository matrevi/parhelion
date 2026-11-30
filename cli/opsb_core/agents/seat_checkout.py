"""Seed a private, offline Git checkout with only public problem blobs and bounded public history."""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

PUBLIC_FILES = {
    ".gitignore", "AGENTS.md", "CMakeLists.txt", "DESIGN.md", "PROBLEM.md", "README.md",
    "SCORE_HISTORY.md", "requirements.txt", "run.sh", "build.sh", "reference.py", "sample.py",
    "bench/cases_correctness.json", "bench/cases_perf.json", "bench/reference.py",
}
SOURCE_EXTENSIONS = {".h", ".hpp", ".hh", ".c", ".cc", ".cpp", ".asc", ".cuh", ".cu"}
SOURCE_DIRS = {"src", "include", "op_host", "op_kernel"}
MAX_PACK_BYTES = 32 * 1024 * 1024
MAX_BLOB_BYTES = 8 * 1024 * 1024
MAX_OBJECTS = 20000
DEFAULT_HISTORY_DEPTH = 20


def public_file(name: str) -> bool:
    path = PurePosixPath(name)
    if name in PUBLIC_FILES:
        return True
    if any(not re.fullmatch(r"[A-Za-z0-9_+-][A-Za-z0-9_.+-]*", p) for p in path.parts):
        return False
    return (len(path.parts) == 1 or path.parts[0] in SOURCE_DIRS) and path.suffix in SOURCE_EXTENSIONS


def _git(tree: Path, *args: str, data: bytes | None = None) -> bytes:
    return subprocess.run(["git", "--no-replace-objects", "-C", str(tree), *args], input=data,
                          capture_output=True, check=True, timeout=35).stdout


@dataclass
class Snapshot:
    base: str
    branch: str
    pack: bytes
    hidden_paths: bytes
    files: list[str]
    shallow_boundary: str = ""


def _history_commits(tree: Path, base: str, depth: int) -> list[str]:
    if depth <= 1:
        return [base]
    raw = _git(tree, "rev-list", "--first-parent", "--parents", "-n", str(depth), base).decode("ascii")
    commits: list[str] = []
    for line in raw.splitlines():
        parts = line.split()
        if not parts:
            continue
        commits.append(parts[0])
        if len(parts) > 2:
            # Stop at a merge commit so it becomes the shallow boundary with no dangling second parent.
            break
    return commits or [base]


def _pack_commits(tree: Path, base: str, branch: str, commits: list[str]) -> Snapshot:
    seen_objects: dict[bytes, None] = {}
    seen_blobs: set[bytes] = set()
    hidden = bytearray()
    files: list[str] = []
    total_size = 0

    for commit in commits:
        seen_objects[commit.encode("ascii")] = None
        root = _git(tree, "rev-parse", commit + "^{tree}").strip()
        seen_objects[root] = None
        is_head = commit == base
        for entry in _git(tree, "ls-tree", "-rzlt", commit).split(b"\0"):
            if not entry:
                continue
            meta, raw = entry.split(b"\t", 1)
            mode, kind, oid, size = meta.split()
            if kind == b"tree":
                seen_objects[oid] = None
            elif mode in {b"100644", b"100755"} and public_file(raw.decode("utf8", errors="replace")):
                if is_head:
                    files.append(raw.decode("utf8"))
                size_int = int(size)
                if size_int > MAX_BLOB_BYTES:
                    raise ValueError("Public problem file exceeds seat checkout limit")
                if oid not in seen_blobs:
                    seen_blobs.add(oid)
                    total_size += size_int
                    if total_size > MAX_PACK_BYTES:
                        raise ValueError("Public problem file exceeds seat checkout limit")
                seen_objects[oid] = None
            elif is_head:
                hidden.extend(raw + b"\0")
            # Non-public blobs in HEAD or ancestor commits are never added to seen_objects.

    objects = list(seen_objects.keys())
    if not files or len(objects) > MAX_OBJECTS:
        raise ValueError("Unsupported public problem snapshot")
    pack = _git(tree, "pack-objects", "--stdout", data=b"\n".join(objects) + b"\n")
    if len(pack) > MAX_PACK_BYTES:
        raise ValueError("Public problem snapshot exceeds size limit")
    return Snapshot(base, branch, pack, bytes(hidden), files, shallow_boundary=commits[-1])


def snapshot(tree: Path, *, history_depth: int = DEFAULT_HISTORY_DEPTH) -> Snapshot:
    # Pack only public problem blobs along first-parent history (up to history_depth); never pack
    # non-public paths, submodules, or untracked files. Fall back to depth=1 if multi-commit exceeds limits.
    depth = max(1, int(history_depth))
    base = _git(tree, "rev-parse", "--verify", "HEAD^{commit}").strip().decode("ascii")
    branch = _git(tree, "symbolic-ref", "--short", "HEAD").strip().decode("ascii")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,180}", branch):
        raise ValueError("Unsupported seat branch")
    commits = _history_commits(tree, base, depth)
    if len(commits) > 1:
        try:
            return _pack_commits(tree, base, branch, commits)
        except ValueError:
            return _pack_commits(tree, base, branch, [base])
    return _pack_commits(tree, base, branch, [base])
