"""X-Ray physical & history inspection services for Parhelion 5.0 Glass Lab.

All 4 inspectors are strictly read-only, public-file scoped, and bounded to ``MAX_BYTES`` (3800 B):
- ``inspect_elf``: ELF/.o symbol heat, 16 KB AIV L1I redline, and compile-time guard metrics.
- ``inspect_sdk``: read-only search & paged read over the SDK/docs mirror and hardware/snippet templates.
- ``inspect_history_diff``: public-file-only git log, diff --stat, and bounded patch against board/best/base.
- ``inspect_stage_breakdown``: single-screen bottleneck view merging PMU card, cold3 probe, and report.json.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

from .. import config as _cfg
from ..agents.seat_checkout import public_file
from ..agents.seat_environment import _resolve_sdk_mirror_dir
from ..drivers.brief import resolve_problem_repo
from ..fast_feedback.cold3_probe import evaluate_cold3_probe
from ..fast_feedback.common import _load_run_artifacts, _resolve_problem_info
from ..fast_feedback.elf_guard import evaluate_elf_guard
from ..fast_feedback.pmu_torch_card import build_pmu_torch_card

MAX_BYTES = 3800
SDK_FILE_READ_LIMIT = 3000
DIFF_PATCH_LIMIT = 3500
AIV_L1I_REDLINE_BYTES = 16384
_MAX_SCAN_FILE_BYTES = 2 * 1024 * 1024
_NM_LINE_RE = re.compile(r"^[0-9a-fA-F]+\s+([0-9a-fA-F]+)\s+([A-Za-z?])\s+(.+)$")


# ---------------------------------------------------------------- byte budget helpers

def _json_bytes(doc: Any) -> int:
    return len(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _clip_utf8(text: str, max_bytes: int, suffix: str = "\n...[truncated]") -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    if max_bytes <= len(suffix.encode("utf-8")):
        return raw[:max(0, max_bytes)].decode("utf-8", errors="ignore")
    keep = max_bytes - len(suffix.encode("utf-8"))
    return raw[:keep].decode("utf-8", errors="ignore") + suffix


def _enforce_budget(
    doc: dict[str, Any],
    *,
    list_keys: tuple[str, ...] = (),
    str_keys: tuple[str, ...] = (),
    budget: int = MAX_BYTES,
) -> dict[str, Any]:
    """Shrink long string fields and trailing list rows until JSON size fits ``budget`` bytes."""
    if _json_bytes(doc) <= budget:
        return doc
    for key in str_keys:
        val = doc.get(key)
        if not isinstance(val, str) or not val:
            continue
        suffix = "\n...[truncated]"
        lo, hi = 0, len(val)
        best = ""
        while lo <= hi:
            mid = (lo + hi) // 2
            cand = val[:mid] + suffix
            doc[key] = cand
            if _json_bytes(doc) <= budget:
                best = cand
                lo = mid + 1
            else:
                hi = mid - 1
        doc[key] = best
        doc["truncated"] = True
        if _json_bytes(doc) <= budget:
            return doc
    for key in list_keys:
        rows = doc.get(key)
        if not isinstance(rows, list):
            continue
        while rows and _json_bytes(doc) > budget:
            rows.pop()
            doc["truncated"] = True
        if _json_bytes(doc) <= budget:
            return doc
    return doc


def _num(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


# ---------------------------------------------------------------- 1. inspect_elf

def _nm_symbols_from_objects(obj_files: list[Path], limit: int) -> list[dict[str, Any]]:
    nm_bin = shutil.which("llvm-nm") or shutil.which("nm")
    if not nm_bin or not obj_files:
        return []
    is_llvm = Path(nm_bin).name.startswith("llvm-nm")
    cmd_variants = (
        ([nm_bin, "--print-size", "--size-sort", "--reverse-sort", "--defined-only"] if is_llvm
         else [nm_bin, "-S", "--size-sort", "-r", "--defined-only"]),
        [nm_bin, "-S"],
    )
    code_syms: list[dict[str, Any]] = []
    other_syms: list[dict[str, Any]] = []
    for obj in obj_files[:32]:
        stdout = ""
        for base_cmd in cmd_variants:
            try:
                proc = subprocess.run(
                    [*base_cmd, str(obj)],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                )
            except (OSError, subprocess.SubprocessError):
                continue
            if proc.returncode == 0 and proc.stdout.strip():
                stdout = proc.stdout
                break
        if not stdout:
            continue
        for line in stdout.splitlines():
            m = _NM_LINE_RE.match(line.strip())
            if not m:
                continue
            size_hex, sym_type, sym_name = m.group(1), m.group(2), m.group(3).strip()
            try:
                size_bytes = int(size_hex, 16)
            except ValueError:
                continue
            if size_bytes <= 0:
                continue
            row = {
                "symbol": sym_name[:120],
                "bytes": size_bytes,
                "type": sym_type,
                "file": obj.name,
                "exceeds_16kb_l1i": size_bytes >= AIV_L1I_REDLINE_BYTES,
            }
            if sym_type in {"T", "t", "W", "w"}:
                code_syms.append(row)
            else:
                other_syms.append(row)
    chosen = code_syms or other_syms
    chosen.sort(key=lambda r: int(r["bytes"]), reverse=True)
    return chosen[:limit]


def inspect_elf(
    workspace: Path,
    problem: str,
    sha: str | None = None,
    limit: int = 15,
) -> dict[str, Any]:
    """Inspect kernel ELF / .o hot symbols, 16 KB AIV L1I redline, and build metrics."""
    ws = Path(workspace).expanduser().resolve()
    lim = max(1, min(50, int(limit)))
    art = _load_run_artifacts(ws, problem, sha=sha, require_passing=False, allow_build_logs=True)
    guard = evaluate_elf_guard(ws, problem, sha=sha)
    gm = guard.get("metrics") or {}

    run_dir = art.get("run_dir")
    if run_dir is None:
        canonical_title = str(guard.get("title") or problem)
        res_root = ws / "results" / canonical_title
        if res_root.is_dir():
            if sha:
                sha_low = sha.strip().lower()
                exact = res_root / sha.strip()
                if exact.is_dir():
                    run_dir = exact
                else:
                    run_dir = next(
                        (d for d in sorted(res_root.iterdir()) if d.is_dir() and d.name.lower().startswith(sha_low)),
                        None,
                    )
            else:
                dirs = [d for d in res_root.iterdir() if d.is_dir()]
                if dirs:
                    dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
                    run_dir = dirs[0]
    obj_files: list[Path] = []
    if isinstance(run_dir, Path) and run_dir.is_dir():
        found = [p for p in run_dir.rglob("*.o") if p.is_file() and not p.is_symlink()]
        found.sort(key=lambda p: p.stat().st_size, reverse=True)
        obj_files = found[:32]

    nm_syms = _nm_symbols_from_objects(obj_files, lim)
    top_symbols: list[dict[str, Any]] = []
    if nm_syms:
        top_symbols = nm_syms
    else:
        raw_syms = (art.get("result_json") or {}).get("top_symbols") or gm.get("top_symbols") or []
        for s in raw_syms[:lim]:
            if isinstance(s, dict) and s.get("symbol") and isinstance(s.get("bytes"), (int, float)):
                sz = int(s["bytes"])
                row: dict[str, Any] = {
                    "symbol": str(s["symbol"])[:120],
                    "bytes": sz,
                    "exceeds_16kb_l1i": sz >= AIV_L1I_REDLINE_BYTES,
                }
                if s.get("file"):
                    row["file"] = str(s["file"])
                top_symbols.append(row)
        top_symbols.sort(key=lambda r: int(r["bytes"]), reverse=True)

    max_hot_bytes: int | None = None
    if top_symbols:
        max_hot_bytes = int(top_symbols[0]["bytes"])
    elif gm.get("max_hot_symbol_bytes") is not None:
        max_hot_bytes = int(gm["max_hot_symbol_bytes"])

    o_max_text = gm.get("kernel_o_max_text_bytes")
    exceeds_16kb = bool(
        (max_hot_bytes is not None and max_hot_bytes >= AIV_L1I_REDLINE_BYTES)
        or (max_hot_bytes is None and isinstance(o_max_text, (int, float)) and o_max_text >= AIV_L1I_REDLINE_BYTES)
    )
    available = bool(gm.get("has_telemetry") or top_symbols or obj_files)

    if not available:
        out: dict[str, Any] = {
            "kind": "elf",
            "problem": guard.get("title") or problem,
            "sha": guard.get("sha") or (sha or ""),
            "available": False,
            "status": "unavailable",
            "aiv_l1i_redline_bytes": AIV_L1I_REDLINE_BYTES,
            "exceeds_16kb_l1i": False,
            "top_symbols": [],
            "alerts": [
                {"code": a.get("code"), "severity": a.get("severity"), "message": str(a.get("message") or "")[:160]}
                for a in (guard.get("alerts") or [])[:4]
            ],
            "suggestion": "No ELF or build artifacts found yet; run parhelion_test with build_only=True or level='probe' first.",
        }
        return _enforce_budget(out, list_keys=("alerts",))

    compact_metrics = {
        "kernel_o_count": gm.get("kernel_o_count") if gm.get("kernel_o_count") is not None else (len(obj_files) or None),
        "kernel_o_max_bytes": gm.get("kernel_o_max_bytes") if gm.get("kernel_o_max_bytes") is not None else (obj_files[0].stat().st_size if obj_files else None),
        "kernel_o_sum_bytes": gm.get("kernel_o_sum_bytes"),
        "kernel_o_max_text_bytes": o_max_text,
        "max_hot_symbol_bytes": max_hot_bytes,
        "phase_a_cpu_sec": gm.get("phase_a_cpu_sec"),
        "template_instantiation_count": gm.get("template_instantiation_count"),
        "template_source": gm.get("template_source"),
    }
    compact_alerts = [
        {"code": a.get("code"), "severity": a.get("severity"), "message": str(a.get("message") or "")[:180]}
        for a in (guard.get("alerts") or [])[:5]
    ]
    out = {
        "kind": "elf",
        "problem": guard.get("title") or problem,
        "sha": str(guard.get("sha") or "")[:40],
        "sha_source": guard.get("sha_source", "none"),
        "available": True,
        "status": guard.get("status", "ok"),
        "aiv_l1i_redline_bytes": AIV_L1I_REDLINE_BYTES,
        "exceeds_16kb_l1i": exceeds_16kb,
        "metrics": compact_metrics,
        "top_symbols": top_symbols[:lim],
        "object_files": [{"name": p.name, "bytes": p.stat().st_size} for p in obj_files[:8]],
        "alerts": compact_alerts,
    }
    return _enforce_budget(out, list_keys=("object_files", "top_symbols", "alerts"))


# ---------------------------------------------------------------- 2. inspect_sdk

def _sdk_roots() -> dict[str, Path]:
    """Return allowed read-only SDK & template roots (never credentials or workspace state)."""
    roots: dict[str, Path] = {}
    sdk_dir = _resolve_sdk_mirror_dir()
    if sdk_dir is not None:
        roots["sdk-mirror"] = sdk_dir
    for name, rel in (("hardware", "templates/hardware"), ("snippets", "templates/snippets")):
        cand = (_cfg.SUPERVISOR_ROOT / rel)
        if cand.is_dir() and not cand.is_symlink():
            roots[name] = cand.resolve()
    return roots


def _validate_rel_sdk_path(raw: str) -> PurePosixPath:
    text = str(raw or "").strip()
    if not text:
        raise ValueError("SDK path must be non-empty")
    if "\x00" in text or "\\" in text or text.startswith("/") or text.startswith("~"):
        raise ValueError("Invalid SDK path: absolute paths, backslashes, or home expansion are not allowed")
    posix = PurePosixPath(text)
    if posix.is_absolute() or any(part in ("..", "") for part in posix.parts):
        raise ValueError("Invalid SDK path: path traversal ('..') is not allowed")
    return posix


def _safe_resolve_under(root: Path, rel: PurePosixPath) -> Path | None:
    root_res = root.resolve()
    cur = root_res
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError("Invalid SDK path: symlinks are not allowed")
    try:
        resolved = cur.resolve()
    except OSError:
        return None
    if resolved != root_res and not resolved.is_relative_to(root_res):
        raise ValueError("Invalid SDK path: escapes allowed root")
    return resolved


def _iter_root_files(root: Path) -> list[tuple[str, Path]]:
    root_res = root.resolve()
    items: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root_res, followlinks=False):
        dp = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if not (dp / d).is_symlink() and not d.startswith("."))
        for name in sorted(filenames):
            if name.startswith("."):
                continue
            fp = dp / name
            if fp.is_symlink() or not fp.is_file():
                continue
            try:
                rel = fp.relative_to(root_res).as_posix()
            except ValueError:
                continue
            items.append((rel, fp))
    return items


def _is_text_file(path: Path) -> bool:
    try:
        if path.stat().st_size > _MAX_SCAN_FILE_BYTES:
            return False
        with path.open("rb") as fh:
            head = fh.read(1024)
        return b"\x00" not in head
    except OSError:
        return False


def inspect_sdk(
    query: str = "",
    path: str = "",
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    """Read-only search or paged file read across SDK mirror, templates/hardware, and templates/snippets."""
    lim = max(1, min(50, int(limit)))
    off = max(0, int(offset))
    roots = _sdk_roots()

    req_path = str(path or "").strip()
    if req_path:
        rel_posix = _validate_rel_sdk_path(req_path)
        parts = rel_posix.parts
        candidates: list[tuple[str, Path, PurePosixPath]] = []
        if parts[0] in roots and len(parts) >= 2:
            candidates.append((parts[0], roots[parts[0]], PurePosixPath(*parts[1:])))
        else:
            for rname, rpath in roots.items():
                candidates.append((rname, rpath, rel_posix))

        found_target: tuple[str, str, Path] | None = None
        for rname, rpath, subrel in candidates:
            target = _safe_resolve_under(rpath, subrel)
            if target is not None and target.is_file():
                found_target = (rname, subrel.as_posix(), target)
                break

        if found_target is None:
            return _enforce_budget({
                "kind": "sdk",
                "mode": "read",
                "path": req_path,
                "available": False,
                "error": f"SDK/template file not found: {req_path}",
                "roots": list(roots.keys()),
            })

        rname, rel_str, fpath = found_target
        if not _is_text_file(fpath):
            return {
                "kind": "sdk",
                "mode": "read",
                "path": f"{rname}/{rel_str}",
                "available": False,
                "error": "Binary or oversized file cannot be read as text",
            }
        full_text = fpath.read_text(encoding="utf-8", errors="replace")
        total_chars = len(full_text)
        slice_src = full_text[off:]
        # Fit chunk within SDK_FILE_READ_LIMIT UTF-8 bytes
        chunk = slice_src
        if len(chunk.encode("utf-8")) > SDK_FILE_READ_LIMIT:
            lo, hi = 0, len(slice_src)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if len(slice_src[:mid].encode("utf-8")) <= SDK_FILE_READ_LIMIT:
                    lo = mid
                else:
                    hi = mid - 1
            chunk = slice_src[:lo]
        next_offset = (off + len(chunk)) if (off + len(chunk)) < total_chars else None
        out: dict[str, Any] = {
            "kind": "sdk",
            "mode": "read",
            "available": True,
            "path": f"{rname}/{rel_str}",
            "offset": off,
            "next_offset": next_offset,
            "total_chars": total_chars,
            "truncated": next_offset is not None,
            "content": chunk,
        }
        return _enforce_budget(out, str_keys=("content",))

    req_query = str(query or "").strip()
    if req_query:
        q_low = req_query.lower()
        matches: list[dict[str, Any]] = []
        total_matches = 0
        for rname, rpath in roots.items():
            for rel_str, fpath in _iter_root_files(rpath):
                full_rel = f"{rname}/{rel_str}"
                if q_low in full_rel.lower():
                    total_matches += 1
                    if len(matches) < lim:
                        matches.append({"path": full_rel, "match": "filename"})
                if not _is_text_file(fpath):
                    continue
                try:
                    text = fpath.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                per_file_hits = 0
                for lineno, line in enumerate(text.splitlines(), start=1):
                    if q_low in line.lower():
                        total_matches += 1
                        per_file_hits += 1
                        if len(matches) < lim:
                            snippet = " ".join(line.strip().split())[:140]
                            matches.append({"path": full_rel, "line": lineno, "snippet": snippet})
                        if per_file_hits >= 5:
                            break
        out = {
            "kind": "sdk",
            "mode": "search",
            "available": True,
            "query": req_query,
            "roots": list(roots.keys()),
            "sdk_mirror_configured": "sdk-mirror" in roots,
            "matches": matches,
            "total_matches": total_matches,
            "truncated": total_matches > len(matches),
        }
        return _enforce_budget(out, list_keys=("matches",))

    listing: list[str] = []
    total_files = 0
    for rname, rpath in roots.items():
        for rel_str, _ in _iter_root_files(rpath):
            total_files += 1
            if len(listing) < lim:
                listing.append(f"{rname}/{rel_str}")
    out = {
        "kind": "sdk",
        "mode": "list",
        "available": bool(listing),
        "roots": list(roots.keys()),
        "sdk_mirror_configured": "sdk-mirror" in roots,
        "files": listing,
        "total_files": total_files,
        "truncated": total_files > len(listing),
    }
    return _enforce_budget(out, list_keys=("files",))


# ---------------------------------------------------------------- 3. inspect_history_diff

def _git_run(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["git", "--no-replace-objects", "--literal-pathspecs", "-C", str(repo), *args],
        capture_output=True,
        timeout=10.0,
        env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0"},
    )


def _resolve_repo_commit(repo: Path, rev: str) -> str | None:
    ref = str(rev or "").strip()
    if not ref:
        return None
    proc = _git_run(repo, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    if proc.returncode != 0:
        return None
    out = proc.stdout.decode("ascii", errors="ignore").strip()
    return out if re.fullmatch(r"[0-9a-f]{40}", out) else None


def _text_page(result: dict[str, Any], text: str, offset: int, limit: int) -> dict[str, Any]:
    if offset > len(text):
        raise ValueError("Offset past the end of the inspection")
    start, end = offset, min(len(text), offset + limit)
    while start < end:
        mid = (start + end + 1) // 2
        page = {**result, "text": text[offset:mid], "next_offset": mid}
        if _json_bytes(page) <= MAX_BYTES:
            start = mid
        else:
            end = mid - 1
    return {**result, "text": text[offset:end], "next_offset": end if end < len(text) else None}


def inspect_suite(workspace: Path, problem: str, *, offset: int, limit: int) -> dict[str, Any]:
    from scheduler.suite import load_suite

    from ..mcp.seat_source import problem_checkout

    title, _ = problem_checkout(workspace, problem)
    suite = load_suite(workspace, title)
    result = {"kind": "suite", "problem": title, "suite_version": suite["suite_version"]}
    text = json.dumps(suite, ensure_ascii=False, indent=2)
    if not offset and len(text) <= limit and _json_bytes({**result, "suite": suite}) <= MAX_BYTES:
        return {**result, "suite": suite, "next_offset": None}
    return _text_page(result, text, offset, limit)


def inspect_worktree_diff(workspace: Path, problem: str, *, seat: str = "", path: str = "",
                          sha: str = "", base_sha: str = "", offset: int = 0,
                          limit: int = DIFF_PATCH_LIMIT) -> dict[str, Any]:
    from ..drivers.brief import resolve_board_champion_sha
    from ..mcp.seat_source import active_problem_worktrees, problem_checkout

    title, repo = problem_checkout(workspace, problem)
    if path and not public_file(path):
        raise ValueError("Choose a public repository-relative source path")
    rows = active_problem_worktrees(workspace, title, repo, seat)
    base = base_sha or resolve_board_champion_sha(workspace, title, repo) or _resolve_repo_commit(repo, "HEAD")
    worktrees, blocks = [], []
    for row in rows:
        tree = Path(row["worktree"])
        if not (tree / ".git").exists():
            continue
        head = _resolve_repo_commit(tree, sha or "HEAD")
        resolved_base = _resolve_repo_commit(tree, base) if base else None
        descriptor = {"agent_id": row["agent_id"], "seat": row.get("seat") or tree.name,
                      "branch": row["branch"], "sha": head}
        worktrees.append(descriptor)
        label = f"{descriptor['seat']} ({row['agent_id']})"
        if not head:
            blocks.append(f"{label}\nRevision unavailable in this worktree.")
            continue
        if path and sha:
            result = _git_run(tree, "cat-file", "blob", f"{head}:{path}")
        elif resolved_base:
            names = _git_run(tree, "diff", "--name-only", "-z", resolved_base, head, "--", *([path] if path else []))
            files = [os.fsdecode(p) for p in names.stdout.split(b"\0") if p and public_file(os.fsdecode(p))]
            if not files:
                note = "Diff unavailable." if names.returncode else "No public source changes."
                blocks.append(f"{label} · {head[:12]}\n{note}")
                continue
            result = _git_run(tree, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
                              resolved_base, head, "--", *files)
        else:
            blocks.append(f"{label}\nBase revision unavailable in this worktree.")
            continue
        output = result.stdout.decode("utf-8", errors="replace") if result.returncode == 0 else "Source unavailable."
        blocks.append(f"{label} · {head[:12]}\n{output or 'No public source changes.'}")
    summary = _enforce_budget({"kind": "worktree_diff", "problem": title, "worktrees": worktrees},
                              list_keys=("worktrees",), budget=MAX_BYTES // 2)
    return _text_page(summary, "\n\n".join(blocks), offset, limit)


def _resolve_named_base(workspace: Path, title: str, kind: str) -> str:
    """Resolve 'best' or 'board' alias to a full commit SHA (or '' if unavailable)."""
    from . import state_card_ext
    from .judge_score_fetch import receipts_module

    rows = state_card_ext.receipts_rows(workspace, title)
    if kind == "best":
        receipts = receipts_module()
        passing = [
            (float(score), str(r.get("sha") or ""))
            for r in rows
            if r.get("status") == "Pass"
            and isinstance((score := receipts.official_score(r)), (int, float))
            and str(r.get("sha") or "").strip()
        ]
        if passing:
            passing.sort(key=lambda item: item[0], reverse=True)
            return passing[0][1]
        return state_card_ext.base_of(workspace, title)
    # kind == "board"
    return state_card_ext.base_of(workspace, title)


def _public_commit_log(repo: Path, rev_spec: str, limit: int) -> list[dict[str, Any]]:
    proc = _git_run(
        repo,
        "log",
        "--first-parent",
        "-n",
        str(limit),
        "--date=short",
        "--format=%H%x1f%h%x1f%ad%x1f%s",
        rev_spec,
    )
    if proc.returncode != 0:
        return []
    commits: list[dict[str, Any]] = []
    for raw_line in proc.stdout.decode("utf-8", errors="replace").splitlines():
        parts = raw_line.split("\x1f")
        if len(parts) != 4:
            continue
        full_sha, short_sha, date_s, subject = parts
        dt = _git_run(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "--root", full_sha)
        pub_files: list[str] = []
        if dt.returncode == 0:
            for item in dt.stdout.split(b"\0"):
                if not item:
                    continue
                name = item.decode("utf-8", errors="replace")
                if public_file(name):
                    pub_files.append(name)
        commits.append({
            "sha": short_sha,
            "date": date_s,
            "subject": subject.strip()[:96],
            "public_files": pub_files[:8],
        })
    return commits


def inspect_history_diff(
    workspace: Path,
    problem: str,
    *,
    base_sha: str = "",
    sha: str = "HEAD",
    limit: int = 15,
) -> dict[str, Any]:
    """Read-only public-file git log / diff --stat / bounded patch (<=3.5KB patch, <=3.8KB total)."""
    ws = Path(workspace).expanduser().resolve()
    lim = max(1, min(30, int(limit)))
    title, repo, _ = resolve_problem_repo(ws, problem)
    if not (repo / ".git").exists():
        title, repo = _resolve_problem_info(ws, problem)
    if not (repo / ".git").exists():
        return {
            "kind": "history_diff",
            "problem": title,
            "available": False,
            "error": f"No local git repository found for {title}",
        }

    head_sha = _resolve_repo_commit(repo, sha or "HEAD")
    if not head_sha:
        raise ValueError(f"Cannot resolve revision '{sha}' for {title}")

    raw_base = str(base_sha or "").strip()
    resolved_base = ""
    base_source = "none"
    note = ""
    if raw_base:
        low = raw_base.lower()
        if low in ("best", "board"):
            base_source = low
            cand_base = _resolve_named_base(ws, title, low)
            if cand_base:
                resolved_base = _resolve_repo_commit(repo, cand_base) or ""
            if not resolved_base:
                note = f"No {low} commit SHA recorded in this repo yet; showing recent public git history."
        else:
            base_source = "explicit"
            resolved_base = _resolve_repo_commit(repo, raw_base) or ""
            if not resolved_base:
                raise ValueError(f"Cannot resolve base_sha '{raw_base}' for {title}")

    if not resolved_base:
        commits = _public_commit_log(repo, head_sha, lim)
        out: dict[str, Any] = {
            "kind": "history_diff",
            "mode": "log",
            "problem": title,
            "available": True,
            "sha": head_sha[:12],
            "base_sha": None,
            "base_source": base_source,
            "commits": commits,
        }
        if note:
            out["note"] = note
        return _enforce_budget(out, list_keys=("commits",))

    # Strict public-file-only diff: discover changed paths, keep ONLY public_file() paths, never pass hidden paths.
    names_proc = _git_run(repo, "diff", "--name-only", "-z", resolved_base, head_sha)
    changed_all = [
        p.decode("utf-8", errors="replace")
        for p in names_proc.stdout.split(b"\0")
        if p
    ] if names_proc.returncode == 0 else []
    pub_changed = [p for p in changed_all if public_file(p)]

    stat_lines: list[str] = []
    patch_text = ""
    patch_truncated = False
    if pub_changed:
        stat_proc = _git_run(repo, "diff", "--stat", resolved_base, head_sha, "--", *pub_changed)
        if stat_proc.returncode == 0:
            stat_lines = [ln.strip()[:140] for ln in stat_proc.stdout.decode("utf-8", errors="replace").splitlines() if ln.strip()][:15]
        patch_proc = _git_run(repo, "diff", "--no-color", "-U3", resolved_base, head_sha, "--", *pub_changed)
        if patch_proc.returncode == 0:
            raw_patch = patch_proc.stdout.decode("utf-8", errors="replace")
            if len(raw_patch.encode("utf-8")) > DIFF_PATCH_LIMIT:
                patch_text = _clip_utf8(raw_patch, DIFF_PATCH_LIMIT)
                patch_truncated = True
            else:
                patch_text = raw_patch

    commits = _public_commit_log(repo, f"{resolved_base}..{head_sha}", min(lim, 10))
    out = {
        "kind": "history_diff",
        "mode": "diff",
        "problem": title,
        "available": True,
        "sha": head_sha[:12],
        "base_sha": resolved_base[:12],
        "base_source": base_source,
        "public_files_changed": pub_changed[:20],
        "stat": stat_lines,
        "commits": commits,
        "patch": patch_text,
        "truncated": patch_truncated,
    }
    return _enforce_budget(out, list_keys=("commits", "stat", "public_files_changed"), str_keys=("patch",))


# ---------------------------------------------------------------- 4. inspect_stage_breakdown

def _load_latest_report(workspace: Path, title: str, sha: str | None = None) -> dict[str, Any]:
    """Find the newest formal or probe bench report.json for ``title`` (optionally matching ``sha``)."""
    roots = [workspace / "results" / title, _cfg.workspace_data_dir(workspace)]
    patterns = (
        f"{sha or '*'}/bench-runs/*/report.json",
        "bench-runs/*/report.json",
        "bench-runs/*/*/report.json",
    )
    seen: set[Path] = set()
    candidates: list[tuple[tuple[int, str, float], dict[str, Any]]] = []
    sha_low = (sha or "").strip().lower()
    title_low = title.lower()
    for root in roots:
        if not root.is_dir():
            continue
        for pat in patterns:
            for path in sorted(root.glob(pat)):
                if path in seen or not path.is_file():
                    continue
                seen.add(path)
                doc = _cfg.read_json(path, {})
                if not isinstance(doc, dict) or not doc:
                    continue
                doc_prob = str(doc.get("problem") or doc.get("title") or "").strip().lower()
                if doc_prob and doc_prob != title_low:
                    continue
                doc_sha = str(doc.get("sha") or "").strip().lower()
                if sha_low and doc_sha and not doc_sha.startswith(sha_low):
                    continue
                try:
                    mtime = path.stat().st_mtime
                except OSError:
                    mtime = 0.0
                exact_sha = 1 if (sha_low and doc_sha.startswith(sha_low)) else 0
                finished = str(doc.get("finished_at") or "")
                candidates.append(((exact_sha, finished, mtime), doc))
    if not candidates:
        return {}
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _case_warm_cold(case: dict[str, Any]) -> tuple[float | None, float | None]:
    samples = [
        float(v)
        for key in ("profiler_us", "event_us", "device_us", "runs_us", "runs")
        for v in (case.get(key) or [])
        if _num(v) is not None and float(v) > 0
    ]
    warm = _num(case.get("min_us")) or _num(case.get("median_us")) or (min(samples) if samples else None)
    cold = _num(case.get("first_iter_us")) or _num(case.get("cold_us")) or _num(case.get("max_us"))
    if cold is None and len(samples) >= 2:
        cold = samples[0]
    return warm, cold


def _tbest_by_case(workspace: Path, title: str) -> dict[str, float]:
    """Map local case IDs (and judge IDs) to latest receipt tbest_us when available."""
    out: dict[str, float] = {}
    try:
        from . import state_card_ext

        rows = state_card_ext.receipts_rows(workspace, title)
        rc = state_card_ext.receipt_cases(rows)
        j2l = state_card_ext.judge_to_local(workspace, title)
        for judge_key, info in (rc.get("cases") or {}).items():
            tb = _num((info or {}).get("tbest"))
            if tb is None or tb <= 0:
                continue
            out[str(judge_key)] = tb
            local = j2l.get(str(judge_key))
            if local:
                out[str(local)] = tb
    except Exception:
        pass
    return out


def inspect_stage_breakdown(
    workspace: Path,
    problem: str,
    sha: str | None = None,
    top_n: int = 6,
) -> dict[str, Any]:
    """Aggregate PMU card, cold3 probe, and latest formal/probe report.json into a single bottleneck screen."""
    ws = Path(workspace).expanduser().resolve()
    n = max(1, min(20, int(top_n)))
    canonical_title, _ = _resolve_problem_info(ws, problem)

    try:
        pmu_card = build_pmu_torch_card(ws, canonical_title, sha=sha, top_n=n)
    except Exception:
        pmu_card = {}
    try:
        cold3 = pmu_card.get("cold3") if isinstance(pmu_card.get("cold3"), dict) else evaluate_cold3_probe(ws, canonical_title, sha=sha)
    except Exception:
        cold3 = {}

    report_doc = _load_latest_report(ws, canonical_title, sha=sha)
    tbest_map = _tbest_by_case(ws, canonical_title)

    pmu_raw = pmu_card.get("pmu") if isinstance(pmu_card.get("pmu"), dict) else {}
    pipes = {
        "vec": _num(pmu_raw.get("aiv_vec_ratio")),
        "mte2": _num(pmu_raw.get("aiv_mte2_ratio")),
        "mte3": _num(pmu_raw.get("aiv_mte3_ratio")),
        "scalar": _num(pmu_raw.get("aiv_scalar_ratio")),
    }
    active_pipes = {k: v for k, v in pipes.items() if v is not None}
    dominant_bottleneck = str(pmu_card.get("dominant_bottleneck") or "unknown")
    dominant_pipe = max(active_pipes.items(), key=lambda kv: kv[1])[0] if active_pipes else dominant_bottleneck

    # Merge per-case timings from report.json and pmu_torch_card buckets
    merged: dict[str, dict[str, Any]] = {}
    for b in pmu_card.get("buckets") or []:
        if not isinstance(b, dict) or not b.get("bucket"):
            continue
        cid = str(b["bucket"])
        ours = _num(b.get("ours_us"))
        tb = tbest_map.get(cid) or _num(b.get("torch_us"))
        ratio = round(ours / tb, 3) if (ours and tb and tb > 0) else _num(b.get("ratio_vs_torch"))
        merged[cid] = {
            "case": cid,
            "ours_us": round(ours, 3) if ours is not None else None,
            "cold_us": None,
            "tbest_us": round(tb, 3) if tb is not None else None,
            "ours_over_tbest": round(ratio, 3) if ratio is not None else None,
            "status": "PASS",
            "source": "pmu_card",
        }

    for c in (report_doc.get("cases") or []) if isinstance(report_doc, dict) else []:
        if not isinstance(c, dict):
            continue
        cid = str(c.get("id") or c.get("case") or "").strip()
        if not cid:
            continue
        warm, cold = _case_warm_cold(c)
        prev = merged.get(cid, {})
        ours = warm if warm is not None else prev.get("ours_us")
        tb = tbest_map.get(cid) or prev.get("tbest_us")
        ratio = round(ours / tb, 3) if (ours and tb and tb > 0) else prev.get("ours_over_tbest")
        merged[cid] = {
            "case": cid,
            "ours_us": round(ours, 3) if ours is not None else None,
            "cold_us": round(cold, 3) if cold is not None else prev.get("cold_us"),
            "tbest_us": round(tb, 3) if tb is not None else None,
            "ours_over_tbest": round(ratio, 3) if ratio is not None else None,
            "status": str(c.get("status") or prev.get("status") or "UNKNOWN"),
            "source": "report",
        }

    slowest_cases = sorted(
        merged.values(),
        key=lambda r: (
            float(r["ours_over_tbest"]) if r.get("ours_over_tbest") is not None else -1.0,
            float(r["ours_us"]) if r.get("ours_us") is not None else -1.0,
        ),
        reverse=True,
    )[:n]

    c3m = cold3.get("metrics") if isinstance(cold3.get("metrics"), dict) else {}
    cold_vs_warm = {
        "status": cold3.get("status", "ok"),
        "first_iter_us": c3m.get("first_iter_us"),
        "cold_3run_mean_us": c3m.get("cold_3run_mean_us"),
        "warm_median_us": c3m.get("warm_median_us"),
        "cold_tax_us": c3m.get("cold_tax_us"),
        "cold_spread_median_us": c3m.get("cold_spread_median_us"),
        "bimodal_spike": bool(c3m.get("bimodal_spike_detected")),
    }
    raw_alerts = [
        *(pmu_card.get("elf_guard", {}).get("alerts") or []),
        *(cold3.get("alerts") or []),
    ]
    alerts = [
        {"code": a.get("code"), "severity": a.get("severity"), "message": str(a.get("message") or "")[:160]}
        for a in raw_alerts[:4]
        if isinstance(a, dict)
    ]

    resolved_sha = str(report_doc.get("sha") or pmu_card.get("sha") or sha or "")[:40]
    available = bool(
        slowest_cases
        or pmu_card.get("pmu_available")
        or c3m.get("has_telemetry")
        or report_doc
    )

    out: dict[str, Any] = {
        "kind": "stage_breakdown",
        "problem": canonical_title,
        "sha": resolved_sha,
        "available": available,
        "dominant_bottleneck": dominant_bottleneck,
        "dominant_pipe": dominant_pipe,
        "pmu": {
            "available": bool(pmu_card.get("pmu_available")),
            "mode": str(pmu_raw.get("pmu_mode") or "unavailable"),
            "vec": round(pipes["vec"], 3) if pipes["vec"] is not None else None,
            "mte2": round(pipes["mte2"], 3) if pipes["mte2"] is not None else None,
            "mte3": round(pipes["mte3"], 3) if pipes["mte3"] is not None else None,
            "scalar": round(pipes["scalar"], 3) if pipes["scalar"] is not None else None,
            "bank_conflict": (
                round(float(pmu_raw["bank_conflict_ratio"]), 3)
                if _num(pmu_raw.get("bank_conflict_ratio")) is not None
                else None
            ),
        },
        "cold_vs_warm": cold_vs_warm,
        "report_run": (
            {
                "run_id": str(report_doc.get("run_id") or "")[:12],
                "level": report_doc.get("level") or ("formal" if report_doc.get("formal") else "probe"),
                "formal": bool(report_doc.get("formal")),
            }
            if report_doc
            else None
        ),
        "slowest_cases": slowest_cases,
        "alerts": alerts,
    }
    if not available:
        out["suggestion"] = "No PMU, cold3, or bench report found yet; run parhelion_test (level='probe' or 'smoke') first."
    return _enforce_budget(out, list_keys=("slowest_cases", "alerts"))


__all__ = [
    "AIV_L1I_REDLINE_BYTES",
    "DIFF_PATCH_LIMIT",
    "MAX_BYTES",
    "SDK_FILE_READ_LIMIT",
    "inspect_elf",
    "inspect_history_diff",
    "inspect_sdk",
    "inspect_stage_breakdown",
]
