"""Asynchronous test-run registry: submit `opsb test` in the background, poll, wait, cancel, deliver.

Records live at ``resolve_workspace_state_dir(ws) / "test_runs" / "<request_id>.json"``. The orchestration
package reads finished records only through ``list_undelivered``, ``mark_delivered`` and ``compact_line``.
"""
from __future__ import annotations

import contextlib
import datetime
import fcntl
import hashlib
import heapq
import json
import os
import re
import signal
import stat
import subprocess
import threading
import time
import uuid
from functools import lru_cache
from operator import itemgetter
from pathlib import Path
from typing import Any, Callable, Iterator

from .. import config as _cfg
from ..drivers.base import resolve_workspace_state_dir
from .contest_service import resolve_workspace_meta

LEVELS = ("sim", "probe", "smoke", "standard", "final")
PROBE_MAX_CASES = 3
ACTIVE = ("queued", "running")
TERMINAL = ("finished", "failed", "cancelled")
REUSE_WINDOW_SEC = 30 * 60
WAIT_MAX_SEC = 45
GC_INTERVAL_SEC = 3600
POLL_SEC = 1.0
VIEW_LIMIT = 2500
ERROR_LIMIT = 600
LINE_LIMIT = 600
STARTED_PREFIX = "OPSB_RUN_STARTED "
CMD_OVERRIDE_ENV = "OPSB_TEST_CMD_OVERRIDE"
STALL_SEC = 45 * 60
REAP_INTERVAL_SEC = 60.0
_REAPED: dict[str, float] = {}
_FINAL_KEYS = ("run_id", "exit_code", "digest", "report", "reused", "joined", "deferred", "reason")


# ---------------------------------------------------------------- problem / revision resolution

def _find_problem(problems: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    q = query.strip().lower()
    return next((p for p in problems if str(p.get("title", "")).lower() == q), None)


def _recent_commits(repo: Path, count: int = 5) -> list[str]:
    try:
        out = subprocess.run(["git", "-C", str(repo), "log", f"-{count}", "--format=%h %s"],
                             capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return []
    return [ln.strip() for ln in out.stdout.splitlines() if ln.strip()] if out.returncode == 0 else []


def _problem_commit(workspace: Path, problem: str, revision: str) -> tuple[str, str]:
    """Resolve a problem title and revision to (canonical title, full commit SHA)."""
    prob = _find_problem(resolve_workspace_meta(workspace).get("problems") or [], problem)
    if not prob:
        raise ValueError(f"Unknown problem: {problem}")
    repo = workspace / prob["path"]
    if not (repo / ".git").exists():
        raise ValueError(f"No local problem repository for {problem}")
    ref = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "--end-of-options",
                          revision + "^{commit}"], capture_output=True, text=True, timeout=3)
    if ref.returncode:
        recent = _recent_commits(repo)
        listing = "; ".join(recent) if recent else "no commits found"
        raise ValueError(f"Cannot resolve {revision} for {problem}. Pick one of the recent commits "
                         f"(sha7 subject): {listing}")
    return prob["title"], ref.stdout.strip()


def _compare_ref(workspace: Path, problem: str, compare: str) -> str:
    """Baseline of an A/B paired run: ``board`` (resolved by the run) or a commit of the problem."""
    text = str(compare).strip()
    return "board" if text.lower() == "board" else _problem_commit(workspace, problem, text)[1]


# ---------------------------------------------------------------- registry storage

def registry_dir(ws: Path | str) -> Path:
    return resolve_workspace_state_dir(ws) / "test_runs"


def _record_path(ws: Path | str, request_id: str) -> Path:
    if len(request_id) != 32 or any(c not in "0123456789abcdef" for c in request_id):
        raise ValueError(f"Invalid request_id: {request_id!r}")
    return registry_dir(ws) / f"{request_id}.json"


@contextlib.contextmanager
def _flock(path: Path) -> Iterator[None]:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _read(ws: Path | str, request_id: str) -> dict[str, Any] | None:
    try:
        return _read_record(_record_path(ws, request_id))
    except ValueError:
        return None


def _read_record(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write(ws: Path | str, record: dict[str, Any]) -> None:
    path = _record_path(ws, record["request_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _update(ws: Path | str, request_id: str, **fields: Any) -> dict[str, Any]:
    with _flock(_record_path(ws, request_id).with_suffix(".lock")):
        record = _read(ws, request_id)
        if record is None:
            raise ValueError(f"Unknown test request: {request_id}")
        record.update(fields)
        _write(ws, record)
        return record


def _load(ws: Path | str, request_id: str) -> dict[str, Any]:
    record = _read(ws, request_id)
    if record is None:
        raise ValueError(f"Unknown test request: {request_id}")
    return record


def _all_records(ws: Path | str) -> list[dict[str, Any]]:
    root = registry_dir(ws)
    if not root.is_dir():
        return []
    out = []
    for path in root.glob("*.json"):
        rec = _read(ws, path.stem) if len(path.stem) == 32 else None
        if rec is not None:
            out.append(rec)
    out.sort(key=lambda r: str(r.get("created_at") or ""))
    return out


def _now_iso() -> str:
    return _cfg.utc_now().isoformat()


def _age_sec(iso: Any) -> float | None:
    try:
        ts = datetime.datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
    return (_cfg.utc_now() - ts).total_seconds()


def _pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _stall_sec() -> float:
    """Stall window in seconds: ``test_runs.stall_minutes`` from the user config, else ``STALL_SEC``."""
    try:
        section = _cfg.ConfigRepository.load().get("test_runs") or {}
        minutes = float(section["stall_minutes"])
    except Exception:
        return float(STALL_SEC)
    return minutes * 60.0 if minutes > 0 else float(STALL_SEC)


# ---------------------------------------------------------------- completed evidence

def suite_version(workspace: Path, problem: str) -> Any:
    """The committed suite version of the problem (None when it cannot be read)."""
    try:
        _cfg.ensure_scheduler_path()
        from scheduler.suite import load_suite

        suite = load_suite(Path(workspace), problem)
        return suite.get("suite_version") or suite.get("version")
    except Exception:
        return None


def suite_cache_signature(workspace: Path, problem: str) -> dict[str, Any]:
    """Identity shared by completed retests and in-flight registry requests."""
    _cfg.ensure_scheduler_path()
    from scheduler.suite import load_suite

    suite = load_suite(workspace, problem)
    calibration = _cfg.read_json(workspace / "results" / problem / "calibration.json", {})
    escape_lock = bool(calibration.get("escape_lock"))
    escape_sha = str(calibration.get("escape_full_sha") or calibration.get("escape_sha") or "") if escape_lock else ""
    variants = suite["variants"]
    payload = {field: suite[field] for field in ("variants", "timed", "timing_scope")}
    payload["wa_repro_ids"] = sorted(set(calibration.get("wa_repro_ids") or []) | {
        v["id"] for v in variants if v.get("origin") == "wa-repro" or v["id"].startswith("local/wa-")
    })
    payload["escape_sha"] = escape_sha
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    variants_hash = hashlib.sha256(encoded).hexdigest()[:16]
    version = suite["suite_version"]
    return {"suite_version": version, "variants_hash": variants_hash, "escape_lock": escape_lock,
            "escape_sha": escape_sha, "wa_repro_ids": payload["wa_repro_ids"],
            "legacy_reusable": not (version or variants or payload["wa_repro_ids"] or escape_lock),
            "key": f"v{version}:{variants_hash}:esc{int(escape_lock)}"}


def needs_fresh_repro(workspace: Path, problem: str, sha: str, level: str) -> bool:
    if level != "final":
        return False
    _cfg.ensure_scheduler_path()
    from scheduler.wa_repro import needs_repro_run

    return needs_repro_run(workspace, problem, sha)


def _paired(record: dict[str, Any]) -> bool:
    digest = record.get("digest")
    return bool(record.get("compare") or (isinstance(digest, dict) and digest.get("paired")))


def formal_record(record: dict[str, Any]) -> bool:
    """A finished, timed, all-pass formal run: the evidence a repeat request would only re-measure."""
    if (str(record.get("level") or "").strip().lower() in ("sim", "probe")
            or record.get("formal") is False or _paired(record)):
        return False
    digest = record.get("digest") if isinstance(record.get("digest"), dict) else {}
    summary = digest.get("summary") if isinstance(digest.get("summary"), dict) else {}
    counts = summary.get("counts") or {}
    return (record.get("status") == "finished" and record.get("exit_code") == 0
            and bool(digest) and digest.get("formal", True) is not False
            and not any(k != "PASS" and v for k, v in counts.items()))


def existing_run(workspace: Path, problem: str, sha: str, level: str, cases: list[str] | None = None,
                 version: Any = None) -> dict[str, Any] | None:
    """The newest formal run of ``(sha, level, cases)`` under the current suite."""
    signature = suite_cache_signature(workspace, problem)
    wanted = sorted(str(c) for c in (cases or []))
    best: tuple[str, dict[str, Any]] = ("", {})
    # Keep the filename order and support older records whose filenames were not UUIDs.
    for path in sorted(registry_dir(workspace).glob("*.json")):
        record = _read_record(path)
        if not record or str(record.get("problem") or "") != problem:
            continue
        if str(record.get("sha") or "") != sha or str(record.get("level") or "") != level:
            continue
        if not formal_record(record):
            continue
        got = sorted(str(c) for c in record.get("cases") or [])
        if got != wanted:
            continue
        digest = record.get("digest") if isinstance(record.get("digest"), dict) else {}
        key = record.get("suite_cache_key") or digest.get("suite_cache_key")
        if key != signature["key"] and (key or not signature["legacy_reusable"]):
            continue
        if not key and digest.get("suite_version") not in (None, 0, 2):
            continue  # Legacy empty-suite records sometimes stored the v2 schema number.
        if version is not None and digest.get("suite_version") != version:
            continue
        stamp = str(record.get("finished_at") or record.get("created_at") or "")
        if stamp >= best[0]:
            best = (stamp, record)
    return best[1] or None


# ---------------------------------------------------------------- submission

def _dedup_key(rec: dict[str, Any]) -> tuple[Any, ...]:
    return (rec.get("problem"), rec.get("sha"), rec.get("level"), tuple(sorted(rec.get("cases") or [])),
            bool(rec.get("build_only")), rec.get("compare") or None, _paired(rec), rec.get("suite_cache_key"))


def _base_command(ws: Path) -> list[str]:
    override = os.environ.get(CMD_OVERRIDE_ENV, "").strip()
    if override:
        return [override]
    return [_cfg.resolve_python_exe(ws), str(_cfg.CLI_DIR / "opsb")]


def build_command(ws: Path, title: str, sha: str, level: str, cases: list[str], remeasure: bool,
                  build_only: bool, compare: str | None = None) -> list[str]:
    cli_level = "smoke" if str(level or "").strip().lower() == "probe" else level
    cmd = [*_base_command(ws), "test", title, "--workspace", str(ws), "--sha", sha, "--level", cli_level]
    if compare:
        cmd.extend(["--compare", compare])
    for case_id in cases:
        cmd.extend(["--case", case_id])
    if remeasure:
        cmd.append("--remeasure")
    if build_only:
        cmd.append("--build-only")
    return cmd


def _normalize_cases(cases: Any, *, level: str | None = None) -> list[str]:
    if cases is None:
        out: list[str] = []
    else:
        if not isinstance(cases, list) or not all(isinstance(c, str) and c.strip() for c in cases):
            raise ValueError("cases must be a list of nonempty case IDs")
        out = [c.strip() for c in cases]
    if str(level or "").strip().lower() == "probe":
        if not out or len(out) > PROBE_MAX_CASES:
            raise ValueError("probe level accepts 1 to 3 focused cases; use smoke or standard for broader runs")
    return out


def submit(ws: Path, *, problem: str, sha: str | None = None, level: str | None = "standard",
           cases: list[str] | None = None, remeasure: bool = False, build_only: bool = False,
           agent_id: str | None = None, role: str = "orchestrator", compare: str | None = None,
           result_format: str = "brief") -> dict[str, Any]:
    """Start (or join / reuse) a background `opsb test` run and return its public view immediately."""
    ws = Path(ws).expanduser().resolve()
    req_level = str(level or "standard").strip().lower()
    if req_level not in LEVELS:
        raise ValueError(f"level must be one of {'|'.join(LEVELS)}")
    if req_level == "sim" and (cases or build_only or compare):
        raise ValueError("level=sim runs the template CPU check without cases, build_only or compare")
    case_ids = _normalize_cases(cases, level=req_level)
    title, full_sha = _problem_commit(ws, problem, str(sha or "HEAD"))
    rec_level = "build" if build_only else req_level
    gc(ws)

    compare = _compare_ref(ws, title, compare) if compare and not build_only else None
    with _flock(registry_dir(ws) / ".submit.lock"):
        signature = suite_cache_signature(ws, title)
        candidate = {"problem": title, "sha": full_sha, "level": rec_level, "cases": case_ids,
                     "build_only": bool(build_only), "compare": compare, "suite_cache_key": signature["key"]}
        key = _dedup_key(candidate)
        # The board comparison is resolved by the live run and may have a new baseline.
        can_reuse = (rec_level not in ("sim", "probe") and not remeasure and compare != "board"
                     and not needs_fresh_repro(ws, title, full_sha, rec_level))
        for rec in reversed(_all_records(ws)):
            if _dedup_key(rec) != key:
                continue
            if rec.get("status") in ACTIVE and _pid_alive(rec.get("pid")):
                return {**public_view(rec), "joined": True}
            if (can_reuse and rec.get("status") == "finished" and rec.get("exit_code") == 0
                    and (age := _age_sec(rec.get("finished_at"))) is not None and age <= REUSE_WINDOW_SEC):
                return {**public_view(rec), "reused": True}

        request_id = uuid.uuid4().hex
        log_path = registry_dir(ws) / f"{request_id}.log"
        record: dict[str, Any] = {
            "request_id": request_id, **candidate, "remeasure": bool(remeasure),
            "agent_id": agent_id or None, "role": role, "created_at": _now_iso(), "pid": None,
            "log": str(log_path), "status": "queued", "run_id": None, "exit_code": None, "digest": None,
            "report": None, "finished_at": None, "observed": False, "delivered": False,
            "progress": None, "joined": None, "reused": None, "deferred": None, "reason": None, "error": None,
            "result_format": "full" if str(result_format).strip().lower() == "full" else "brief",
        }
        if rec_level in ("sim", "probe"):
            record["formal"] = False
        _write(ws, record)
        cmd = build_command(ws, title, full_sha, req_level, case_ids, bool(remeasure), bool(build_only), compare)
        env = dict(os.environ)
        if role == "worker":
            env["PARHELION_MCP_ROLE"] = "worker"
        if agent_id:
            env["PARHELION_AGENT_ID"] = str(agent_id)
        else:
            env.pop("PARHELION_AGENT_ID", None)
        try:
            with log_path.open("wb") as log_fh:
                proc = subprocess.Popen(cmd, cwd=str(ws), stdin=subprocess.DEVNULL, stdout=log_fh,
                                        stderr=subprocess.STDOUT, start_new_session=True, env=env)
        except OSError as exc:
            record = _update(ws, request_id, status="failed", finished_at=_now_iso(),
                             error=f"Cannot launch test command: {exc}"[:ERROR_LIMIT])
            return public_view(record)
        record = _update(ws, request_id, pid=proc.pid, status="running")

    def _reap() -> None:
        returncode = proc.wait()
        try:
            _finalize(ws, record, returncode=returncode)
        except Exception:
            pass

    threading.Thread(target=_reap, name=f"test-run-{request_id[:8]}", daemon=True).start()
    return public_view(record)


# ---------------------------------------------------------------- completion / progress

def _log_text(record: dict[str, Any], limit: int = 512 * 1024) -> str:
    path = Path(str(record.get("log") or ""))
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - limit))
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _final_json(text: str) -> dict[str, Any] | None:
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    return None


_COMPILER_ERROR_RE = re.compile(
    r"(?:^|\s)(?:fatal\s+)?error:|CMake Error|undefined reference to",
    re.IGNORECASE,
)


def _is_build_only(record: dict[str, Any]) -> bool:
    return bool(record.get("build_only")) or record.get("level") == "build"


def _strip_final_json(text: str) -> str:
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and lines[-1].strip().startswith("{"):
        try:
            if isinstance(json.loads(lines[-1].strip()), dict):
                lines.pop()
        except ValueError:
            pass
    return "\n".join(lines).strip()


def _first_compiler_error(text: str) -> str | None:
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(STARTED_PREFIX) or stripped.startswith("{"):
            continue
        if _COMPILER_ERROR_RE.search(stripped):
            return stripped
    return None


def _finalize(ws: Path | str, record: dict[str, Any], *, returncode: int | None = None) -> dict[str, Any]:
    """Settle a run from its log, including completed simulation reports with failures."""
    request_id = record["request_id"]
    with _flock(_record_path(ws, request_id).with_suffix(".lock")):
        current = _read(ws, request_id) or dict(record)
        if current.get("status") in TERMINAL:
            return current
        text = _log_text(current)
        final = _final_json(text)
        fields: dict[str, Any] = {"finished_at": _now_iso()}
        if final is not None:
            fields.update({k: final[k] for k in _FINAL_KEYS if k in final})
        if current.get("level") in ("sim", "probe") or current.get("formal") is False:
            fields["formal"] = False
            if isinstance(fields.get("digest"), dict):
                digest = {**fields["digest"], "formal": False}
                timing_sec = digest.get("timing")
                if current.get("level") == "probe" and isinstance(timing_sec, dict) and timing_sec.get("source") != "profiler":
                    digest["timing"] = {
                        **timing_sec,
                        "timing_source": "aclrtEvent",
                        "timer_note": "aclrtEvent (~10-20us floor; not comparable to msprof baselines — run standard/final for msprof)",
                    }
                fields["digest"] = digest
        is_build_only = _is_build_only(current)
        exit_code = fields.get("exit_code", returncode)
        fields["exit_code"] = exit_code
        is_sim = current.get("level") == "sim"
        if final is not None and is_sim and final.get("error"):
            fields["error"] = str(final["error"])
        if current.get("cancel_requested"):
            fields["status"] = "cancelled"
        elif final is not None and (is_sim or exit_code == 0 or (not is_build_only and exit_code == 2)):
            fields["status"] = "finished"
        else:
            fields["status"] = "failed"
            body = _strip_final_json(text) if final is not None else text.strip()
            if is_build_only:
                first_err = _first_compiler_error(body)
                tail = body[-1500:]
                if first_err:
                    tail_lines = [ln.strip() for ln in tail.splitlines() if ln.strip()]
                    if not tail_lines or tail_lines[-1] != first_err:
                        budget = 1500 - len(first_err) - 1
                        prefix = tail[-budget:] if budget > 0 else ""
                        fields["error"] = f"{prefix}\n{first_err}".strip() if prefix else first_err[:1500]
                    else:
                        fields["error"] = tail
                else:
                    fields["error"] = tail or f"build failed (exit_code={exit_code})"
            elif fields.get("deferred") and fields.get("reason"):
                fields["error"] = str(fields["reason"])[:1500]
            else:
                code = exit_code if exit_code is not None else returncode
                fields["error"] = body[-1500:] or f"test command exited with {code}"
        current.update(fields)
        _write(ws, current)
    _ledger_settled(ws, current)
    return current


def _ledger_settled(ws: Path | str, record: dict[str, Any]) -> None:
    """Write the settled run to its worker's ledger (idempotent on the request id; never raises)."""
    from ..ledger import auto
    auto.guard(auto.on_test_settled, Path(ws), record)


def _started_info(record: dict[str, Any]) -> dict[str, Any] | None:
    """Latest ``OPSB_RUN_STARTED`` payload in the record's log, if its command announced one."""
    for line in reversed(_log_text(record).splitlines()):
        if line.startswith(STARTED_PREFIX):
            try:
                started = json.loads(line[len(STARTED_PREFIX):])
            except ValueError:
                return None
            return started if isinstance(started, dict) else None
    return None


def _last_activity(record: dict[str, Any]) -> float | None:
    """Newest mtime of the run's log and its ``events.jsonl``; missing files are ignored."""
    paths: list[Path] = []
    log = str(record.get("log") or "").strip()
    if log:
        paths.append(Path(log))
    started = _started_info(record) or {}
    if started.get("dir"):
        paths.append(Path(str(started["dir"])) / "events.jsonl")
    stamps = []
    for path in paths:
        try:
            stamps.append(path.stat().st_mtime)
        except OSError:
            continue
    return max(stamps) if stamps else None


def _progress(record: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    started = _started_info(record)
    if started is None:
        return {"phase": "starting", "cases_done": 0, "selected": None, "wait_sec": None}, None
    progress: dict[str, Any] = {"phase": "started", "cases_done": 0, "selected": started.get("selected"), "wait_sec": None}
    events = Path(str(started.get("dir") or "")) / "events.jsonl"
    try:
        lines = events.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        progress["phase"] = ev.get("event") or progress["phase"]
        if ev.get("event") == "case":
            progress["cases_done"] += 1
        elif ev.get("event") == "device_batch" and ev.get("wait_sec") is not None:
            progress["wait_sec"] = ev.get("wait_sec")
            if ev.get("hold_sec") is not None:
                progress["hold_sec"] = ev.get("hold_sec")
    run_id = started.get("run_id")
    return progress, str(run_id) if run_id else None


def refresh(ws: Path | str, request_id: str) -> dict[str, Any]:
    record = _load(ws, request_id)
    if record.get("status") == "queued" and not record.get("pid") and (_age_sec(record.get("created_at")) or 0) > 60:
        return _update(ws, request_id, status="failed", finished_at=_now_iso(),
                       error="Test command was never launched")
    if record.get("status") != "running":
        return record
    if not _pid_alive(record.get("pid")):
        return _finalize(ws, record)
    progress, run_id = _progress(record)
    fields: dict[str, Any] = {"progress": progress}
    if run_id and not record.get("run_id"):
        fields["run_id"] = run_id
    with _flock(_record_path(ws, request_id).with_suffix(".lock")):
        current = _read(ws, request_id) or record
        if current.get("status") == "running":
            current.update(fields)
            _write(ws, current)
        return current


# ---------------------------------------------------------------- views

REGISTRY_ROWS = 12
_REGISTRY_FILENAME = re.compile(r"[0-9a-f]{32}\.json")
_REGISTRY_LOCK = threading.Lock()
_REGISTRY_ACTIVE: dict[Path, set[str]] = {}


@lru_cache(maxsize=512)
def _cached_registry_record(path: Path, fingerprint: tuple[int, int, int, int]) -> dict[str, Any] | None:
    return _read_record(path)


def _registry_records(root: Path, limit: int) -> list[dict[str, Any]]:
    with _REGISTRY_LOCK:
        active = _REGISTRY_ACTIVE.get(root, set())
        files = []
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    if not _REGISTRY_FILENAME.fullmatch(entry.name):
                        continue
                    try:
                        info = entry.stat()
                    except OSError:
                        continue
                    if stat.S_ISREG(info.st_mode):
                        files.append((entry.name, info.st_mtime_ns, info.st_size, info.st_ctime_ns, info.st_ino))
        except (FileNotFoundError, NotADirectoryError):
            _REGISTRY_ACTIVE.pop(root, None)
            return []

        window = len(files) if limit < 0 else max(limit * 4, 64)
        newest = {file[0] for file in heapq.nlargest(window, files, key=itemgetter(1))}
        records, still_active = [], set()
        # Read in directory order to preserve the original tie order for identical created_at values.
        for name, mtime, size, ctime, inode in files:
            if name in newest or name in active:
                record = _cached_registry_record(root / name, (mtime, size, ctime, inode))
                if record is not None:
                    records.append(record)
                    if record.get("status") in ACTIVE:
                        still_active.add(name)
        if still_active:
            _REGISTRY_ACTIVE[root] = still_active
        else:
            _REGISTRY_ACTIVE.pop(root, None)
        return records


def registry_view(ws: Path | str, limit: int = REGISTRY_ROWS) -> list[dict[str, Any]]:
    """Newest runs for the app's test registry, without digests (fetched on demand by request ID).

    Progress of a running record is read from its event log; queue, hold and end-to-end seconds
    come from the run's device batch and its timestamps, so each problem keeps its own account.
    """
    rows = []
    records = _registry_records(registry_dir(ws), limit)
    for rec in sorted(records, key=lambda r: str(r.get("created_at") or ""), reverse=True)[:limit]:
        progress = rec.get("progress") or {}
        if rec.get("status") == "running":
            try:
                progress, _ = _progress(rec)
            except (OSError, ValueError):
                pass
        created = _age_sec(rec.get("created_at"))
        finished = _age_sec(rec.get("finished_at"))
        rows.append({
            "request_id": rec.get("request_id"), "problem": rec.get("problem"),
            "sha7": str(rec.get("sha") or "")[:7], "level": rec.get("level"), "status": rec.get("status"),
            "run_id": rec.get("run_id"), "exit_code": rec.get("exit_code"), "agent_id": rec.get("agent_id"),
            "compare": str(rec.get("compare") or "")[:7] or None,
            "cases_done": progress.get("cases_done"), "cases": progress.get("selected"),
            "phase": progress.get("phase"), "wait_sec": progress.get("wait_sec"), "hold_sec": progress.get("hold_sec"),
            "e2e_sec": round(created - (finished or 0.0), 1) if created is not None else None,
            "created_at": rec.get("created_at"), "has_digest": bool(rec.get("digest") or rec.get("error")),
        })
    return rows


def _shrink_digest(digest: Any) -> Any:
    if not isinstance(digest, dict):
        return digest
    out = dict(digest)
    for section in ("timing", "public", "baseline"):
        if isinstance(out.get(section), dict) and isinstance(out[section].get("cases"), dict):
            out[section] = {**out[section], "cases": dict(list(out[section]["cases"].items())[:3])}
    if isinstance(out.get("failures"), list):
        out["failures"] = out["failures"][:2]
    return out


def public_view(record: dict[str, Any], *, full: bool = False) -> dict[str, Any]:
    """Caller-facing projection of a registry record, at most ~2.5KB serialized unless ``full``.

    ``full=True`` is the brief's counterpart for ``format=full``: the complete digest and error,
    left to ``mcp.bound_output`` to page or spill like every other reply (4.2 E).
    """
    error = record.get("error")
    view: dict[str, Any] = {
        "request_id": record.get("request_id"), "problem": record.get("problem"),
        "sha7": str(record.get("sha") or "")[:7], "level": record.get("level"), "status": record.get("status"),
        "run_id": record.get("run_id"), "exit_code": record.get("exit_code"), "progress": record.get("progress"),
        "suite_cache_key": record.get("suite_cache_key"),
        "digest": record.get("digest"), "report": record.get("report"), "joined": record.get("joined"),
        "reused": record.get("reused"), "reason": record.get("reason"),
        "error": (str(error) if full else str(error)[-ERROR_LIMIT:]) if error else None,
    }
    if record.get("formal") is False:
        view["formal"] = False
    if full:
        return view

    def size() -> int:
        return len(json.dumps(view, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    if size() > VIEW_LIMIT:
        view["digest"] = _shrink_digest(view["digest"])
    if size() > VIEW_LIMIT:
        digest = view["digest"] if isinstance(view["digest"], dict) else {}
        view["digest"] = {"summary": digest.get("summary"), "truncated": True}
        if "formal" in digest:
            view["digest"]["formal"] = digest["formal"]
    if size() > VIEW_LIMIT and view["error"]:
        view["error"] = view["error"][-200:]
    if size() > VIEW_LIMIT and isinstance(view["reason"], str):
        view["reason"] = view["reason"][:200]
    return view


def wait(ws: Path | str, request_id: str, wait_sec: float = 30,
         block: Callable[[float], None] | None = None, full: bool = False) -> dict[str, Any]:
    """Wait on a run for at most `wait_sec` (clamped to [1, 45]) and return its public view.

    `block(remaining)` sleeps until the run may have changed; the daemon passes the event hub's
    blocker, other callers poll every POLL_SEC.
    """
    try:
        budget = float(wait_sec)
    except (TypeError, ValueError):
        budget = 30.0
    budget = min(float(WAIT_MAX_SEC), max(1.0, budget))
    deadline = time.monotonic() + budget
    while True:
        record = refresh(ws, request_id)
        if record.get("status") in TERMINAL:
            if not record.get("observed"):
                record = _update(ws, request_id, observed=True)
            return public_view(record, full=full)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return public_view(record, full=full)
        if block is None:
            time.sleep(min(POLL_SEC, remaining))
        else:
            block(remaining)


def _kill_group(pid: Any) -> None:
    """SIGTERM the process group, SIGKILL 5 s later; no-op for a missing or already dead group."""
    if not isinstance(pid, int) or pid <= 0 or not _group_alive(pid):
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, signal.SIGTERM)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _group_alive(pid):
        time.sleep(0.05)
    if _group_alive(pid):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and _group_alive(pid):
            time.sleep(0.05)


def cancel(ws: Path | str, request_id: str) -> dict[str, Any]:
    """SIGTERM the run's process group, SIGKILL after 5 s, and record it as cancelled."""
    record = _load(ws, request_id)
    if record.get("status") in TERMINAL:
        return public_view(record)
    record = _update(ws, request_id, cancel_requested=True)
    _kill_group(record.get("pid"))
    record = _update(ws, request_id, status="cancelled", finished_at=record.get("finished_at") or _now_iso())
    return public_view(record)


# ---------------------------------------------------------------- stalled runs

def reap_stalled(ws: Path | str, *, stall_sec: float | None = None,
                 now: float | None = None) -> list[str]:
    """Stop runs whose process is alive but has produced no output for the stall window.

    A detached run that stops progressing holds its problem's experiment flock until its process
    exits; the group is killed here and the record settled as failed (written to the ledger like
    ``_finalize``) so the slot is released. Returns the request ids it stopped.
    """
    threshold = float(stall_sec) if stall_sec is not None else None
    current = time.time() if now is None else float(now)
    stopped: list[str] = []
    for rec in _all_records(ws):
        if rec.get("status") != "running" or not _pid_alive(rec.get("pid")):
            continue
        activity = _last_activity(rec)
        if activity is None:
            continue
        if threshold is None:
            threshold = _stall_sec()
        if current - activity < threshold:
            continue
        request_id = rec["request_id"]
        with _flock(_record_path(ws, request_id).with_suffix(".lock")):
            record = _read(ws, request_id)
            if record is None or record.get("status") != "running":
                continue
            _kill_group(record.get("pid"))
            minutes = max(1, int(round((current - activity) / 60.0)))
            record.update({"status": "failed", "exit_code": None, "finished_at": _now_iso(),
                           "error": f"stalled: no output for {minutes} min; "
                                    f"the platform stopped it - resubmit"})
            _write(ws, record)
        _ledger_settled(ws, record)
        stopped.append(request_id)
    return stopped


# ---------------------------------------------------------------- delivery (consumed by orchestration)

def list_undelivered(ws: Path | str) -> list[dict[str, Any]]:
    """Ended records with an owning agent that have not been delivered yet (stale and stalled runs settle first)."""
    if time.monotonic() - _REAPED.get(str(ws), -1e9) >= REAP_INTERVAL_SEC:
        _REAPED[str(ws)] = time.monotonic()  # the scan reads every running log: once a minute is enough
        with contextlib.suppress(Exception):
            reap_stalled(ws)
    out = []
    for rec in _all_records(ws):
        if not rec.get("agent_id") or rec.get("delivered"):
            continue
        if rec.get("status") == "running" and not _pid_alive(rec.get("pid")):
            rec = _finalize(ws, rec)
        if rec.get("status") in TERMINAL:
            out.append(rec)
    out.sort(key=lambda r: str(r.get("finished_at") or ""))
    return out


def mark_delivered(ws: Path | str, request_id: str) -> None:
    _update(ws, request_id, delivered=True)


def _fmt_num(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


def result_message(record: dict[str, Any], workspace: Path | str) -> str:
    """The inbox message for a finished run: the brief line, or the line plus a bounded full view."""
    line = compact_line(record)
    if str(record.get("result_format") or "brief").strip().lower() != "full":
        return line
    from ..mcp import bound  # 4.2 E: a full digest is bounded like every other reply

    text, _ = bound.bound_output("test_result", public_view(record, full=True), workspace,
                                 agent_id=str(record.get("agent_id") or "") or None)
    return f"{line}\n{text}"


def compact_line(record: dict[str, Any]) -> str:
    """Summarize the run, identifying same-job paired and historical timing evidence separately."""
    digest = record.get("digest") if isinstance(record.get("digest"), dict) else {}
    summary = digest.get("summary") if isinstance(digest.get("summary"), dict) else {}
    if record.get("level") == "sim" and summary.get("status"):
        line = (f"{record.get('problem')} {str(record.get('sha') or '')[:7]} sim "
                f"{summary['status']} · {summary['elapsed_sec']:g}s · {summary['host']}")
        if summary.get("status") != "PASS":
            hint = str(digest.get("hint") or "").strip()
            err_lines = [ln.strip() for ln in str(record.get("error") or "").splitlines() if ln.strip()]
            why = hint or (err_lines[0] if err_lines else "")
            if why:
                line += f" · {why}"
        return line[:LINE_LIMIT]
    is_build_only = _is_build_only(record)
    is_deferred = bool(record.get("deferred")) or record.get("exit_code") == 75
    status_label = "deferred" if (is_deferred and record.get("status") != "finished") else record.get("status")
    line = f"{record.get('problem')} {str(record.get('sha') or '')[:7]} {record.get('level')} {status_label}"
    has_counts = (not is_build_only and not is_deferred
                  and (summary.get("passed") is not None or summary.get("total") is not None))
    if has_counts:
        passed = "?" if summary.get("passed") is None else summary.get("passed")
        total = "?" if summary.get("total") is None else summary.get("total")
        line += f" {passed}/{total}"
    for field, metric, ref, label in (("paired", "geomean_ratio", "base", "同机配对"),
                                      ("baseline", "geomean_speedup", "sha", "历史摘要")):
        evidence = digest.get(field)
        if isinstance(evidence, dict) and isinstance(evidence.get(metric), (int, float)):
            base = str(evidence.get(ref) or "")[:7]
            suffix = f" ({base})" if base else ""
            line += f" · {label} ×{_fmt_num(evidence[metric])}{suffix}"
    timing = digest.get("timing") if isinstance(digest.get("timing"), dict) else {}
    cases = timing.get("cases") if isinstance(timing.get("cases"), dict) else {}
    slow = [(cid, c.get("min_us")) for cid, c in cases.items()
            if isinstance(c, dict) and isinstance(c.get("min_us"), (int, float))]
    if slow:
        cid, min_us = max(slow, key=lambda item: item[1])
        line += f" · 慢例 {cid} {_fmt_num(min_us)}µs"
    if record.get("status") != "finished":
        raw_error = str(record.get("error") or "").strip()
        error_tail = [ln.strip() for ln in raw_error.splitlines() if ln.strip()]
        first_err = _first_compiler_error(raw_error) if is_build_only else None
        why = str(record.get("reason") or first_err or (error_tail[-1] if error_tail else "")).strip()
        if not why and is_build_only and record.get("exit_code") is not None:
            why = f"exit_code={record.get('exit_code')}"
        if why:
            line += f" · {why}"
    return line[:LINE_LIMIT]


# ---------------------------------------------------------------- housekeeping

def gc(ws: Path | str, keep_days: float = 3) -> int:
    """Delete ended records (and logs/locks) older than `keep_days`; runs at most once per hour."""
    root = registry_dir(ws)
    marker = root / ".gc"
    try:
        if marker.exists() and time.time() - marker.stat().st_mtime < GC_INTERVAL_SEC:
            return 0
        root.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError:
        return 0
    removed = 0
    for rec in _all_records(ws):
        age = _age_sec(rec.get("finished_at"))
        if rec.get("status") not in TERMINAL or age is None or age < keep_days * 86400:
            continue
        rid = rec["request_id"]
        for suffix in (".json", ".log", ".lock"):
            with contextlib.suppress(OSError):
                (root / f"{rid}{suffix}").unlink()
        removed += 1
    return removed


__all__ = [
    "LEVELS",
    "build_command",
    "cancel",
    "compact_line",
    "gc",
    "list_undelivered",
    "mark_delivered",
    "public_view",
    "reap_stalled",
    "refresh",
    "registry_dir",
    "submit",
    "wait",
]
