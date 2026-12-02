"""Resolve candidate revisions and compare their committed kernel sources."""
from __future__ import annotations

import pathlib
import re
import subprocess

from . import receipts
from .parhelion_paths import atomic_write_json, device_setting, get_parhelion_home, load_problem_manifest, read_json_safe


def resolve_sha(workspace: pathlib.Path, title: str, sha_prefix: str | None) -> str:
    """Normalize a short or symbolic SHA to its canonical 40-char commit hash."""
    cand = sha_prefix.strip().lower() if sha_prefix else ""
    if re.fullmatch(r"[0-9a-f]{40}", cand):
        return cand

    repo = workspace / next((r["path"] for r in load_problem_manifest(workspace) if r["title"]==title),
                            f"{device_setting('work_prefix')}/{title}")
    if not sha_prefix:
        if (repo / ".git").exists():
            res = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
            )
            if res.returncode == 0 and res.stdout.strip():
                return res.stdout.strip().lower()
        return ""

    # 1. Check results/<Title>/<40-hex> directories first (fast, zero subprocess)
    res_dir = workspace / "results" / title
    if res_dir.is_dir():
        matches = [
            d.name.lower()
            for d in res_dir.iterdir()
            if d.is_dir() and re.fullmatch(r"[0-9a-f]{40}", d.name.lower()) and d.name.lower().startswith(cand)
        ]
        if len(matches) == 1:
            return matches[0]

    # 2. Check outcome / queue JSONL records
    for fname in ("submit-queue-outcome.jsonl", "submit-queue.jsonl"):
        for rec in receipts.read_rows(workspace / "results" / fname):
            rsha = str(rec.get("sha", "")).lower()
            if rec.get("title") == title and len(rsha) == 40 and rsha.startswith(cand):
                return rsha

    # 3. Fallback to git rev-parse in problem repo
    if (repo / ".git").exists():
        res = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify","--end-of-options",sha_prefix.strip()+"^{commit}"],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", res.stdout.strip().lower()):
            return res.stdout.strip().lower()

    return cand


_FP_CACHE: dict[str, str | None] = {}
_FP_CACHE_LOADED: bool = False
_FP_CACHE_CORRUPT: bool = False


def _fp_cache_file() -> pathlib.Path:
    return get_parhelion_home() / "cache" / "code_fp_cache.json"


def _code_fingerprint(repo: pathlib.Path, sha: str) -> str | None:
    """Compute comment-stripped SHA-256 fingerprint of `op_host/` + `op_kernel/` at `sha`."""
    global _FP_CACHE_LOADED, _FP_CACHE_CORRUPT
    if not (repo / ".git").exists() or not sha:
        return None
    fp_file = _fp_cache_file()
    if not _FP_CACHE_LOADED:
        _FP_CACHE_LOADED = True
        data, ok = read_json_safe(fp_file)
        if not ok or (data is not None and not isinstance(data, dict)):
            _FP_CACHE_CORRUPT = True
        elif isinstance(data, dict):
            _FP_CACHE.update(data)
    cache_key = f"{repo.name}:{sha}"
    if cache_key in _FP_CACHE:
        return _FP_CACHE[cache_key]
    ls = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", "--name-only", sha, "op_host", "op_kernel"],
        capture_output=True,
        text=True,
    )
    if ls.returncode != 0 or not ls.stdout.strip():
        _FP_CACHE[cache_key] = None
        return None
    import hashlib

    h = hashlib.sha256()
    for rel in sorted(ls.stdout.splitlines()):
        rel = rel.strip()
        if not rel.endswith((".h", ".cpp", ".cc", ".cxx", ".c")):
            continue
        show = subprocess.run(["git", "-C", str(repo), "show", f"{sha}:{rel}"], capture_output=True, text=True)
        if show.returncode != 0:
            continue
        txt = re.sub(r"/\*.*?\*/", "", show.stdout, flags=re.S)
        txt = re.sub(r"//.*?$", "", txt, flags=re.M)
        txt = re.sub(r"\s+", " ", txt).strip()
        h.update(f"{rel}:{txt}\n".encode("utf-8"))
    digest = h.hexdigest()
    _FP_CACHE[cache_key] = digest
    if not _FP_CACHE_CORRUPT:
        try:
            atomic_write_json(fp_file, _FP_CACHE, indent=None, separators=(",", ":"), trailing_newline=False)
        except Exception:
            pass
    return digest
