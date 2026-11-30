"""Seed a private, offline Git checkout with only public problem blobs at the exact assigned parent."""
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


def snapshot(tree: Path) -> Snapshot:
    # Every object comes from the assigned HEAD; never traverse history, submodules, or untracked files.
    base = _git(tree, "rev-parse", "--verify", "HEAD^{commit}").strip().decode("ascii")
    branch = _git(tree, "symbolic-ref", "--short", "HEAD").strip().decode("ascii")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,180}", branch):
        raise ValueError("Unsupported seat branch")
    root = _git(tree, "rev-parse", base + "^{tree}").strip()
    objects = [base.encode(), root]
    hidden = bytearray()
    files = []
    total_size = 0
    for entry in _git(tree, "ls-tree", "-rzlt", base).split(b"\0"):
        if not entry:
            continue
        meta, raw = entry.split(b"\t", 1)
        mode, kind, oid, size = meta.split()
        if kind == b"tree":
            objects.append(oid)
        elif mode in {b"100644", b"100755"} and public_file(raw.decode("utf8", errors="replace")):
            files.append(raw.decode("utf8"))
            objects.append(oid)
            total_size += int(size)
            if int(size) > 8 * 1024 * 1024 or total_size > MAX_PACK_BYTES:
                raise ValueError("Public problem file exceeds seat checkout limit")
        else:
            hidden.extend(raw + b"\0")
    if not files or len(objects) > 20000:
        raise ValueError("Unsupported public problem snapshot")
    pack = _git(tree, "pack-objects", "--stdout", data=b"\n".join(objects) + b"\n")
    if len(pack) > MAX_PACK_BYTES:
        raise ValueError("Public problem snapshot exceeds size limit")
    return Snapshot(base, branch, pack, bytes(hidden), files)
