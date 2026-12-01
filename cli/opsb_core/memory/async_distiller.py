"""Persistent, deduplicated background distillation with bounded context and model calls."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
import queue
import sqlite3
import threading
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .. import config as _cfg
from ..ledger import gitref, store
from ..ledger.auto import guard
from ..ledger.view import sha_match
from .crystals import load_crystals, memory_root
from .distiller import (
    DEFAULT_DISTILL_WINDOW_LINES, DEFAULT_MAX_INPUT_TOKENS, detect_inflection,
    _is_hollow_receipt_text, distill_event, resolve_distiller_target, slice_context_window,
)
from .schema import BYTES_PER_TOKEN

# Preserve queued hooks and any in-flight I/O across module reloads.
if "_HOOKS" not in globals():
    _HOOKS = queue.SimpleQueue()
    _HOOK_LOCK = threading.Lock()
    _HOOK_THREAD = None
    _LLM_SLOTS = threading.BoundedSemaphore(4)


def _run_hooks() -> None:
    while True:
        fn, args, kwargs = _HOOKS.get()
        guard(fn, *args, **kwargs)


def submit_hook(fn, *args, **kwargs) -> None:
    """Post an event without acquiring a disk lock or waiting for a distillation."""
    global _HOOK_THREAD
    if _HOOK_THREAD is None:
        with _HOOK_LOCK:
            if _HOOK_THREAD is None:
                worker = threading.Thread(target=_run_hooks, name="ctmm-events", daemon=True)
                worker.start()
                _HOOK_THREAD = worker
    _HOOKS.put((fn, args, kwargs))


@contextlib.contextmanager
def _connect(path: Path):
    with contextlib.closing(sqlite3.connect(path, timeout=5)) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS distill_jobs (
                job_id INTEGER PRIMARY KEY, event_key TEXT NOT NULL UNIQUE,
                payload TEXT, completed_at TEXT
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS idx_distill_pending ON distill_jobs (job_id) WHERE completed_at IS NULL")
        with db:
            yield db


def enqueue_distill_job(
    ws, event: dict[str, Any], *, event_type: str, log_path=None, anchor_idx=None, event_key: str = "",
) -> dict[str, Any]:
    """Persist an event once, including across retries after a successful drain."""
    payload = json.dumps({
        "event": event, "event_type": event_type, "log_path": str(log_path) if log_path else None,
        "anchor_idx": anchor_idx,
    }, ensure_ascii=False, sort_keys=True, default=str)
    key = event_key or hashlib.sha256(payload.encode("utf-8")).hexdigest()
    root = memory_root(ws)
    root.mkdir(parents=True, exist_ok=True)
    with _connect(root / "distill_queue.db") as db:
        inserted = db.execute("INSERT OR IGNORE INTO distill_jobs (event_key, payload) VALUES (?, ?)",
                              (key, payload)).rowcount == 1
    return {"ok": True, "enqueued": inserted, "duplicate": not inserted, "event_key": key}


def _tail(path: str) -> list[str]:
    """Read only a bounded suffix, even when a session log contains a very long line."""
    max_bytes = int(DEFAULT_MAX_INPUT_TOKENS * BYTES_PER_TOKEN)
    try:
        with Path(path).open("rb") as fh:
            end = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, end - max_bytes))
            data = fh.read(max_bytes)
    except OSError:
        return []
    return data.decode("utf-8", "replace").splitlines()[-DEFAULT_DISTILL_WINDOW_LINES:]


def _bounded_llm(llm_fn, timeout: float):
    def call(prompt, target):
        if not _LLM_SLOTS.acquire(blocking=False):
            raise TimeoutError("distillation model slots busy")
        reply = queue.Queue(maxsize=1)

        def request():
            try:
                reply.put(llm_fn(prompt, target))
            except Exception as exc:
                reply.put(exc)
            finally:
                _LLM_SLOTS.release()

        worker = threading.Thread(target=request, name="ctmm-model", daemon=True)
        try:
            worker.start()
        except Exception:
            _LLM_SLOTS.release()
            raise
        try:
            result = reply.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError("distillation model timed out") from exc
        if isinstance(result, Exception):
            raise result
        return result

    return call


def build_default_llm_adapter(cfg: dict[str, Any]):
    """Opt in to an OpenAI-compatible chat endpoint for the configured knowledge model."""
    from . import settings
    s = settings(cfg)
    endpoint = str(s.get("llm_distill_endpoint") or "").strip()
    if not s.get("llm_distill_enabled") or not endpoint:
        return None
    try:
        parsed = urllib.parse.urlparse(endpoint)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return None
    target = resolve_distiller_target(cfg)
    timeout = max(0.1, float(s["llm_distill_timeout_sec"]))
    output_tokens = min(300, max(1, int(s["distill_max_output_tokens"])))
    key_env = str(s.get("llm_distill_api_key_env") or "")
    headers = {"Content-Type": "application/json"}
    if key_env and os.environ.get(key_env):
        headers["Authorization"] = f"Bearer {os.environ[key_env]}"

    def request(prompt, _target):
        body = json.dumps({
            "model": target["model"], "messages": [{"role": "user", "content": prompt}],
            "max_tokens": output_tokens,
        }).encode("utf-8")
        req = urllib.request.Request(endpoint, body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return str(json.loads(response.read(128 * 1024))["choices"][0]["message"]["content"])

    return request


def drain_distill_queue(ws, *, llm_fn=None, max_jobs: int = 4, now=None) -> dict[str, Any]:
    """Drain one bounded batch. A process loss leaves unacknowledged jobs available for retry."""
    from . import settings
    s = settings()
    result: dict[str, Any] = {"ok": True, "processed": 0, "failed": 0, "results": []}
    root = memory_root(ws)
    path = root / "distill_queue.db"
    if not path.is_file() or not s.get("enabled") or not s.get("distill_on_events") or max_jobs <= 0:
        return result
    if llm_fn is None:
        llm_fn = guard(build_default_llm_adapter, _cfg.ConfigRepository.load())
    if llm_fn is not None:
        llm_fn = _bounded_llm(llm_fn, max(0.01, float(s["llm_distill_timeout_sec"])))
    with (root / ".distill-drain.lock").open("a", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {**result, "busy": True}
        with _connect(path) as db:
            jobs = db.execute(
                "SELECT event_key, payload FROM distill_jobs WHERE completed_at IS NULL ORDER BY job_id LIMIT ?",
                (int(max_jobs),),
            ).fetchall()
        for key, payload in jobs:
            try:
                job = json.loads(payload)
                event = job["event"]
                job_ref = f"distill:{key}"
                if any(job_ref in c.origin.source_refs for c in load_crystals(ws)):
                    distilled = {"ok": True, "action": "NOOP", "reason": "crystal already persisted"}
                else:
                    event["source_refs"] = [*(event.get("source_refs") or []), job_ref]
                    lines = _tail(job["log_path"]) if job["log_path"] else (event.get("log_lines") or "")
                    # An anchor indexes the retained window, so old sessions never require an unbounded scan.
                    window = slice_context_window(
                        lines, anchor_idx=job["anchor_idx"],
                        max_lines=int(s["distill_window_lines"]),
                        max_input_tokens=min(DEFAULT_MAX_INPUT_TOKENS, int(s["distill_max_input_tokens"])),
                    )
                    distilled = distill_event(
                        ws, event, event_type=job["event_type"], history=event.get("history"),
                        log_lines=window, llm_fn=llm_fn, now=now,
                    )
                if not distilled.get("ok"):
                    raise RuntimeError(str(distilled.get("reason") or "distillation failed"))
                if distilled.get("action") == "SKIPPED":
                    break  # The administrator disabled distillation during this batch.
                with _connect(path) as db:
                    db.execute("UPDATE distill_jobs SET completed_at = ?, payload = NULL WHERE event_key = ?",
                               ((now or _cfg.utc_now()).isoformat(timespec="seconds"), key))
                result["processed"] += 1
                result["results"].append({"event_key": key, **distilled})
            except Exception as exc:
                result["ok"] = False
                result["failed"] += 1
                result["results"].append({"event_key": key, "error": str(exc)})
        with _connect(path) as db:
            db.execute("""
                DELETE FROM distill_jobs WHERE job_id IN (
                    SELECT job_id FROM distill_jobs WHERE completed_at IS NOT NULL
                    ORDER BY completed_at DESC, job_id DESC LIMIT -1 OFFSET 2000
                )
            """)
    return result


def enqueue_ledger_row(ws, problem, row, *, agent_id="", ledger=None) -> None:
    """Capture Phase 1 local inflections without reading or distilling on the caller's thread."""
    from . import settings
    s = settings()
    if not s.get("enabled") or not s.get("distill_on_events"):
        return
    kind = "experiment" if row.get("type") == "experiment" else "explicit_insight"
    ref = f"{row.get('worker') or agent_id}/{row['id']}"
    event = {**row, "problem": problem, "agent_id": agent_id, "source_ref": ref}
    history = [r for r in ledger.rows() if r.get("type") == "experiment"
               and r.get("id") != row["id"]][-32:] if ledger is not None else None
    if detect_inflection(kind, event, history=history, settings=s):
        if history:
            event["history"] = [{"outcome": r.get("outcome")} for r in history]
        enqueue_distill_job(ws, event, event_type=kind, event_key=f"ledger:{problem}:{ref}")


def _enrich_receipt_context(ws, problem, sha, receipt) -> dict[str, Any]:
    """Recover a mechanism from the candidate's worker notes, commit or judge diagnostics."""
    def mechanism(value):
        return value.strip() if isinstance(value, str) and not _is_hollow_receipt_text(value) else ""

    claim = why = ""
    sha = str(sha or "").strip().lower()
    if gitref.valid_sha(sha):
        for row in reversed(guard(store.read_problem, Path(ws), problem) or []):
            if not isinstance(row, dict) or row.get("source") == "platform" or not sha_match(sha, row.get("sha")):
                continue
            claim = next((text for k in ("claim", "approach", "actionable_next")
                          if (text := mechanism(row.get(k)))), "")
            why = mechanism(row.get("why")) or mechanism(row.get("why_failed"))
            if claim or why:
                break
        if not claim:
            repo = guard(gitref.problem_repo, Path(ws), problem)
            subject = mechanism(guard(gitref.subject, repo, sha)) if repo else ""
            if not subject.lower().startswith("merge "):
                claim = subject
    if receipt.get("status") in ("Runtime Error", "Wrong Answer", "Time Limit Exceeded"):
        detail = next((text for k in ("judge_message", "detail", "error_summary")
                       if (text := mechanism(receipt.get(k))) and text != receipt["status"]), "")
        if detail:
            why = " ".join(dict.fromkeys(filter(None, (why, detail))))
    return {"claim": claim or why, **({"why": why} if why else {}), "mechanism_enriched": bool(claim or why)}


def enqueue_receipt(ws, problem, receipt, agent_id, gain) -> None:
    """Capture canonical board improvements and locally passing candidates that escaped online."""
    from . import settings
    from ..services.queue_service import check_commit_safety_gate

    s = settings()
    if not s.get("enabled") or not s.get("distill_on_events"):
        return
    status, sha = str(receipt.get("status") or ""), str(receipt.get("sha") or "").strip()
    sid = str(receipt.get("submission_id") or "")
    if not sid:
        return
    if status in ("Pass", "Accepted"):
        if (receipt.get("beat_board") is not True or not isinstance(gain, (int, float))
                or not math.isfinite(gain) or gain < max(1.5, float(s["receipt_jump_raw_min"]))):
            return
    else:
        if status not in ("Runtime Error", "Wrong Answer", "Time Limit Exceeded") or not sha:
            return
        if not check_commit_safety_gate(ws, problem, sha):
            return
    seat = guard(_receipt_seat, ws, str(agent_id)) if agent_id else None
    event = {
        "problem": problem, "agent_id": str(agent_id or ""), "sha": sha, "receipt_id": sid,
        "status": status, "delta_raw": gain, "beat_board": receipt.get("beat_board"),
        "metric": f"{status} score={receipt.get('official_score')} gain={gain}",
        **_enrich_receipt_context(ws, problem, sha, receipt),
        "evidence_tier": "online_receipt", "source_ref": f"receipt:{sid}",
        "model_family": (seat or {}).get("driver") or (seat or {}).get("model") or "",
        "error_class": {"Runtime Error": "re", "Wrong Answer": "wa", "Time Limit Exceeded": "tle"}.get(status, ""),
    }
    enqueue_distill_job(ws, event, event_type="receipt", event_key=f"receipt:{problem}:{sid}")


def _receipt_seat(ws, agent_id):
    from ..agents.bus_store import AgentBusStore
    return AgentBusStore(Path(ws)).get_agent(agent_id)
