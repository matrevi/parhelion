"""Daemon-hosted Multi-Harness AgentMeshManager coordinating worker lifecycles & message bus."""
from __future__ import annotations

import importlib
import inspect
import json
import logging
import os
import queue
import re
import shlex
import subprocess
import threading
import time
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .. import config as _cfg
from .. import evidence as _evidence
from .. import worker_boundary
from ..drivers.base import resolve_session_logs_dir, resolve_workspace_state_dir
from ..drivers.brief import (
    SEAT_CONTRACTS,
    compose_bench_author_brief,
    compose_minimal_worker_brief,
    compose_seat_contract,
    compose_session_brief,
    prepare_session_worktree,
    resolve_problem_repo,
)
from ..drivers import availability
from ..drivers.registry import (
    VALID_DRIVERS,
    doctor_drivers,
    get_active_driver_kind,
    get_driver,
    normalize_role_key,
    resolve_role_target,
    worker_model,
)
from ..guidance import monitor as guidance_monitor
from ..ledger import auto as ledger_auto
from ..ledger.checkpoint import CHECKPOINT_TAIL, STAGE_FALLBACK_CHARS, build as build_checkpoint, seed_budget  # noqa: F401
from ..ledger.handoff import HandoffSession
from ..metrics.store import UsageMonitor, orchestrator_target, worker_target
from ..memory_v6 import dreamer, redlines, war_room
from ..services.git_fast import read_head_fast
from .adapters import BaseWorkerAdapter, create_worker_adapter, worker_runtime_dir
from . import blackboard, inbox_runtime, outbox
from .bus_store import AgentBusStore
from .concurrency_pool import LLMConcurrencyPool, P1_REVIEWER, P2_ARCHITECT, P3_DREAMER
from .event_hub import EventHub, inbox_predicate
from .judge_feedback import build_receipt_board_payload, calibration_evidence, epoch_gains, judge_feedback, receipt_stamp
from .ownership import claim_runner, owned_groups, reap_groups
from . import peer
from .seat_plan import POOLED_SESSION, SLEEP_WAKE, worker_lifecycle

AdapterFactory = Callable[[Path, Path, str, str, Path], BaseWorkerAdapter]
MAX_WAIT_SEC = 45.0
DEFAULT_WAIT_SEC = 25.0
STAGNATION_STREAK_THRESHOLD = 6
STRATEGIC_KINDS = frozenset({"breakthrough", "stagnation", "escape_zero", "directive", "question", "error"})
BENCH_CALIBRATOR_ROLES = blackboard.REVIEWER_ROLES
AUX_ROLES = BENCH_CALIBRATOR_ROLES | {"scout", "knowledge"}
REVIEWER_BRIEF = (
    "Review SUBMIT_REQ, RECEIPT, and ESCAPE events for this problem. Use reviewer_gate to approve "
    "or request revisions, and suite_update to publish validated suite changes (auto-posts BENCH_UPDATE). "
    "Quiet-run rule: if there is no pending SUBMIT_REQ, no suite_update performed, and no new actionable "
    "finding that changes what architects should do, finish silently without calling board_post. Never "
    "post 'No suite edit / No SUBMIT_REQ' filler or raw SSH/infra errors to the blackboard; keep any "
    "posted card concise (<=4 lines, 7-char SHAs, actionable takeaway only)."
)
MAX_BACKFILL_CALIBRATION = 3
MAX_STOPPED_SEATS_PER_PROBLEM = 2
AUTH_BILLING_FAULT = re.compile(
    r"insufficient balance|billing|payment required|\b402\b|\b401\b"
    r"|unauthori[sz]ed|invalid api key", re.I)
QUOTA_CAPACITY_FAULT = re.compile(
    r"insufficient[_ ]quota|quota (?:exceeded|exhausted)|exceeded your current quota|individual quota reached"
    r"|model capacity|\b1308\b|5\s*小时的使用上限", re.I)
AUTH_OR_QUOTA_FAULT = re.compile(
    f"{AUTH_BILLING_FAULT.pattern}|{QUOTA_CAPACITY_FAULT.pattern}", re.I)
RATE_LIMIT_FAULT = re.compile(r"rate[-_ ]limit|\b429\b|too many requests", re.I)
# Full provider-fault vocabulary retained for compatibility across adapters and callers.
PROVIDER_FAULT = re.compile(f"{AUTH_OR_QUOTA_FAULT.pattern}|{RATE_LIMIT_FAULT.pattern}", re.I)
TURN_RATE_LIMIT_RETRIES = 3
INBOX_COALESCE_SEC = 0.15
_LOG = logging.getLogger(__name__)
SUSPENDED_ERROR = "suspended: provider fault"
DAEMON_STOPPED = "Daemon stopped; send a follow-up to resume this seat."
DEFAULT_CONTEXT_WINDOW = 200_000
COMPACT_PERCENT = 70
#: 4.2 F: how long an idle recipient's peer queue may coalesce before one merged wake.
PEER_COALESCE_SEC = 0.4


class _TurnRateLimited(RuntimeError):
    pass


class _ProviderDegraded(RuntimeError):
    pass


def _update_live_agent(store: AgentBusStore, agent_id: str, **fields: Any) -> bool:
    """Commit a turn transition only while its seat remains live."""
    fields.update(updated_at=_cfg.utc_now().isoformat(), last_active_epoch=time.time())
    assignments = ", ".join(f"{key} = ?" for key in fields)
    with store._runtime_transaction() as conn:
        return bool(conn.execute(f"UPDATE agents SET {assignments} WHERE agent_id = ? AND status <> 'stopped'",
                                 (*fields.values(), agent_id)).rowcount)


def _pooled_turn(pool, driver, model, agent_id, priority, stop_flag, on_queued, on_working, turn):
    """Retry in place so later prompts cannot overtake this turn during cooldown."""
    for attempt in range(1 + TURN_RATE_LIMIT_RETRIES):
        on_queued()
        with pool.acquire(driver, model, priority=priority, agent_id=agent_id, cancel_event=stop_flag):
            if stop_flag.is_set():
                raise InterruptedError("Worker turn cancelled")
            on_working()
            try:
                result = turn()
            except Exception as exc:
                if stop_flag.is_set():
                    raise
                reason = str(exc)
                if AUTH_OR_QUOTA_FAULT.search(reason):
                    raise _ProviderDegraded(reason) from exc
                if not RATE_LIMIT_FAULT.search(reason):
                    raise
                # Reduce capacity before releasing the slot so queued turns see the cooldown.
                if pool.on_rate_limit(driver, model, reason=reason)["hard_fault"]:
                    raise _ProviderDegraded(reason) from exc
                if attempt == TURN_RATE_LIMIT_RETRIES:
                    raise _TurnRateLimited(reason) from exc
            else:
                pool.on_success(driver, model)
                return result


@dataclass
class _InboxWake:
    agent_id: str
    cancel: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    adapter: BaseWorkerAdapter | None = None
    adapter_lock: threading.Lock = field(default_factory=threading.Lock)

    def stop_adapter(self) -> None:
        with self.adapter_lock:
            if self.adapter is not None:
                self.adapter.stop()
                self.adapter = None


def compact_threshold(window: int | None = None, cfg: dict[str, Any] | None = None) -> int:
    """Absolute-token compaction threshold.

    Default: 30% of the reported model window clamped to [120k, 400k] (200k assumed when
    no window was reported). `agents.compact_tokens` overrides it, clamped to [80k, 600k].
    """
    try:
        doc = cfg if cfg is not None else _cfg.ConfigRepository.load()
    except Exception:
        doc = {}
    agents_cfg = (doc or {}).get("agents") if isinstance(doc, dict) else None
    override = agents_cfg.get("compact_tokens") if isinstance(agents_cfg, dict) else None
    if override is not None:
        try:
            return max(80_000, min(600_000, int(override)))
        except (TypeError, ValueError):
            pass
    size = int(window) if isinstance(window, int) and window > 0 else DEFAULT_CONTEXT_WINDOW
    return max(120_000, min(400_000, int(size * 0.3)))


def _git_branch_and_sha(path: Path) -> tuple[str, str]:
    if not path.is_dir():
        return "", ""
    sha, _, _ = read_head_fast(path)
    branch = ""
    head_file = path / ".git"
    try:
        if head_file.is_file():
            txt = head_file.read_text(encoding="utf-8", errors="replace").strip()
            if txt.startswith("gitdir:"):
                gd = Path(txt.split(":", 1)[1].strip())
                if not gd.is_absolute():
                    gd = (path / gd).resolve()
                hf = gd / "HEAD"
                if hf.is_file():
                    ht = hf.read_text(encoding="utf-8", errors="replace").strip()
                    if ht.startswith("ref: refs/heads/"):
                        branch = ht[len("ref: refs/heads/"):]
        elif (head_file / "HEAD").is_file():
            ht = (head_file / "HEAD").read_text(encoding="utf-8", errors="replace").strip()
            if ht.startswith("ref: refs/heads/"):
                branch = ht[len("ref: refs/heads/"):]
    except Exception:
        pass
    return branch, (sha[:7] if sha else "")


def _git_diff_stat(path: Path) -> str:
    if not path.is_dir():
        return ""
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "diff", "--stat", "HEAD"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2.5,
        )
        return proc.stdout.strip()[-400:] if proc.returncode == 0 else ""
    except Exception:
        return ""


CLAUDE_DRIVER = "claude"


def claude_workers_allowed(cfg: dict[str, Any] | None = None) -> bool:
    """Admin opt-in for Claude workers.

    Policy: the orchestrator prefers its own harness (native subagents) and must not
    dispatch Claude workers unless an administrator explicitly allows it —
    `PARHELION_ALLOW_CLAUDE_WORKERS=1` or `"allow_claude_workers": true` in config.json.
    4.4 P34: Claude is also available when the user ticks it in ``agents.available_drivers``.
    """
    return availability.is_available(CLAUDE_DRIVER, cfg)


def same_harness_workers_allowed(cfg: dict[str, Any] | None = None) -> bool:
    """Admin opt-in allowing the orchestrator to dispatch managed workers on its own Harness."""
    return availability.same_harness_allowed(cfg)


class _WorkerRunner:
    """Per-agent turn pump keeping persistent RPC adapters warm across follow-up messages."""

    def __init__(self, agent_id: str, store: AgentBusStore, adapter: BaseWorkerAdapter,
                 on_notify: Callable[[], None], *, resume: bool = False,
                 on_fault: Callable[[str, str], None] | None = None,
                 on_state_change: Callable[..., bool] | None = None,
                 concurrency_pool: LLMConcurrencyPool | None = None) -> None:
        self.agent_id = agent_id
        self.store = store
        self.adapter = adapter
        self._on_notify = on_notify
        self._queue: queue.Queue[tuple[str, bool] | None] = queue.Queue()
        self._board_wake_lock = threading.Lock()
        self._board_retry_after = 0
        self.squad_turn = False
        self._stop_flag = threading.Event()
        self._context_percent: int | None = None
        self._context_tokens = 0
        self._context_window: int | None = None
        self._on_fault = on_fault
        self._on_state_change = on_state_change
        self.concurrency_pool = concurrency_pool if concurrency_pool is not None else LLMConcurrencyPool()
        self._stage_result = ""
        # 4.2 F: a peer batch flushes at this runner's turn boundary (never mid-turn).
        self.busy = False
        self.on_turn_end: Callable[[], None] | None = None
        # 4.2 C #7: the compaction boundary the platform just observed, consumed by the next decision.
        self._boundary = ""
        self._tools_running = 0
        self.compact_reason = ""
        self.lease = claim_runner(store.db_path.parent, agent_id)
        if resume:
            try:
                current = store.get_agent(agent_id)
                if not current or current["status"] == "stopped":
                    raise RuntimeError("Worker seat is inactive")
                reap_groups(agent_id, owned_groups({agent_id}).get(agent_id, set()))
            except BaseException:
                self.lease.close()
                raise
        self.adapter.on_spawn = lambda pid, pgid: store.update_agent(agent_id, pid=pid, pgid=pgid)
        # 4.2 K: a live hit alerts the orchestrator and the administrator once per class; no auto-stop.
        self.adapter.on_boundary = self._on_boundary
        self._thread = threading.Thread(target=self._loop, name=f"agent-{agent_id}", daemon=True)
        self._thread.start()

    def enqueue(self, prompt: str, *, squad: bool = False) -> None:
        if not self._stop_flag.is_set():
            self._queue.put((prompt, squad))

    def interrupt(self) -> None:
        self.adapter.interrupt()

    def stop(self) -> None:
        self._stop_flag.set()
        self.adapter.stop()
        self._queue.put(None)
        self._thread.join(timeout=10)
        if self._thread.is_alive():
            raise RuntimeError(f"Worker {self.agent_id} is still stopping")

    def _on_tool_event(self, kind: str, label: str) -> None:
        if kind == "context":
            percent = int(label)
            if self._context_percent != percent:
                self._context_percent = percent
                self.store.update_agent(self.agent_id, context_percent=percent)
                self._on_notify()
            return
        if kind == "context_tokens":
            self._context_tokens = int(label)
            return
        if kind == "context_window":
            self._context_window = int(label) or None
            return
        if kind == "model":
            self.store.append_message(self.agent_id, self._reply_direction, "model", label)
            self._on_notify()
            return
        if kind == "tool":
            self._tools_running = 1  # a call started; the runner clears it when the turn returns
            updates: dict[str, Any] = {"last_tool": label}
            if self.adapter.native_session_id:
                updates["native_session_id"] = self.adapter.native_session_id
            if self.adapter.pid:
                updates["pid"] = self.adapter.pid
                updates["pgid"] = self.adapter.pgid
            self.store.update_agent(self.agent_id, **updates)
            self._on_notify()

    def _on_boundary(self, category: str) -> None:
        """One live boundary class from this worker's tool calls (4.2 K); alert, mark, keep running."""
        try:
            out = worker_boundary.report(self.store, self.adapter.workspace, self.agent_id, category)
        except Exception:
            return
        if out.get("alerts") or out.get("ledger"):
            self._on_notify()

    @property
    def _reply_direction(self):
        return "squad_note" if self.squad_turn else "worker_to_orch"

    def note_boundary(self, kind: str) -> None:
        """Remember that a test settled, a receipt was judged or a stage report was filed (4.2 C #7)."""
        self._boundary = str(kind or "")

    def _should_compact(self) -> bool:
        """At a boundary once the context is past the floor; the threshold stays the hard ceiling."""
        from . import compact_window
        boundary = self._boundary
        try:
            cfg = _cfg.ConfigRepository.load()
        except Exception:
            cfg = {}
        ok, self.compact_reason = compact_window.should_compact(
            self._context_tokens, self._context_window, boundary=boundary, cfg=cfg,
            tool_in_flight=bool(self._tools_running), percent=self._context_percent,
            threshold=compact_threshold(self._context_window, cfg),
            squad_turn=self.squad_turn)
        if not self.squad_turn or ok:
            self._boundary = ""
        return ok

    def _checkpoint(self, rec: dict[str, Any], reply: str) -> str:
        """State card, then the END of the stage result (or the reply tail), then a continuation line.

        Sized by ``agents.seed_budget_chars``; see ``ledger.checkpoint``.
        """
        from ..services import state_card
        card = state_card.build(self.adapter.workspace, str(rec.get("problem") or ""), self.agent_id)
        stage = (self._stage_result or str(reply or "")[-STAGE_FALLBACK_CHARS:]).strip()
        return build_checkpoint(card, stage, seed_budget())

    def _compact(self, rec: dict[str, Any], reply: str) -> None:
        if not self._update_turn_state(status="compacting"):
            return
        self._on_notify()
        checkpoint = self._checkpoint(rec, reply)
        self._context_percent = None
        # The adapter validates the model's handoff against the ledger with this session (ledger.handoff).
        try:
            self.adapter.handoff = HandoffSession(self.adapter.workspace, str(rec.get("problem") or ""),
                                                  self.agent_id, self.adapter.worktree, self.adapter.driver_kind)
        except Exception:
            self.adapter.handoff = None
        try:
            outcome = self.adapter.compact(checkpoint)
            if outcome:
                self.store.append_message(self.agent_id, self._reply_direction, "compact", outcome)
        finally:
            self._context_tokens = 0
            if not self._stop_flag.is_set():
                self._update_turn_state(status="idle", native_session_id=self.adapter.native_session_id,
                                        context_percent=self._context_percent)

    def _update_turn_state(self, **fields: Any) -> bool:
        cb = getattr(self, "_on_state_change", None)
        if cb is not None:
            return cb(**fields)
        self.store.update_agent(self.agent_id, **fields)
        return True

    def _loop(self) -> None:
        try:
            self._run_turns()
        finally:
            try:
                self.adapter.stop()
                self.store.update_agent(self.agent_id, pid=None, pgid=None)
            finally:
                self.lease.close()

    def wake_for_board(self) -> bool:
        if availability.minimal_mode_enabled():
            return False
        with self._board_wake_lock:
            rec = self.store.get_agent(self.agent_id)
            if self.busy or self._stop_flag.is_set() or not self._queue.empty() or not rec:
                return False
            if availability.is_minimal_problem(rec.get("problem")):
                return False
            cursor = self.store.get_board_cursor(self.agent_id)
            if cursor["pending_wake_seq"] <= max(cursor["last_read_seq"], self._board_retry_after):
                return False
            self.enqueue(blackboard.BOARD_SYNC_PROMPT)
            return True

    def _run_turns(self) -> None:
        while not self._stop_flag.is_set():
            try:
                item = self._queue.get(timeout=1.0)
            except queue.Empty:
                self.wake_for_board()
                continue
            if item is None or self._stop_flag.is_set():
                break
            prompt, self.squad_turn = item
            rec = self.store.get_agent(self.agent_id) or {}
            if rec.get("status") == "stopped":
                return
            self.squad_turn = self.squad_turn or rec.get("role_label") in BENCH_CALIBRATOR_ROLES
            turn_n = int(rec.get("turn_count") or 0) + 1
            self.busy = True
            self._stage_result = ""

            def set_status(status):
                if not self._update_turn_state(status=status, turn_count=turn_n, error=""):
                    self._stop_flag.set()
                    raise InterruptedError("Worker seat stopped")
                self._on_notify()

            try:
                if availability.is_minimal_problem(rec.get("problem")):
                    updates, seq = "", 0
                else:
                    updates, seq = blackboard.build_unread_injection(self.store, self.agent_id, consume=False)
                if updates:
                    prompt = f"{prompt}\n\n{updates}"
                elif prompt == blackboard.BOARD_SYNC_PROMPT:
                    self.store.mark_board_read(self.agent_id, seq)
                    self._update_turn_state(status="idle")
                    continue
                reply = _pooled_turn(
                    self.concurrency_pool, self.adapter.driver_kind,
                    str(getattr(self.adapter, "model", "") or rec.get("model") or ""), self.agent_id,
                    P2_ARCHITECT, self._stop_flag, lambda: set_status("queued"), lambda: set_status("working"),
                    lambda: self.adapter.send_turn(prompt, on_event=self._on_tool_event),
                )
                if seq:
                    self.store.mark_board_read(self.agent_id, seq)
                self._tools_running = 0  # the turn is over: no tool call is in progress any more
                branch, sha7 = _git_branch_and_sha(self.adapter.worktree)
                if not self._update_turn_state(
                    status="idle" if not self._stop_flag.is_set() else "stopped",
                    pid=self.adapter.pid,
                    pgid=self.adapter.pgid,
                    native_session_id=self.adapter.native_session_id,
                    branch=branch or rec.get("branch", ""),
                    last_commit_sha=sha7 or rec.get("last_commit_sha", ""),
                    last_tool="",
                ):
                    return
                if not self._stop_flag.is_set() and reply:
                    # 4.2 F: a long reply lands in peer/<msg_id>.md; the bus keeps claim plus path.
                    peer.result_row(self.store, self.adapter.workspace, agent_id=self.agent_id, text=reply,
                                    direction=self._reply_direction, commit_sha=sha7,
                                    problem=str(rec.get("problem") or ""))
                    if self._should_compact():
                        self._compact(rec, reply)
                self.busy = False
                if not self._stop_flag.is_set() and callable(self.on_turn_end):
                    try:
                        self.on_turn_end()  # deliver a peer batch queued during this turn
                    except Exception:
                        pass
            except _TurnRateLimited as exc:
                self._tools_running = 0
                self._board_retry_after = seq
                if self._update_turn_state(status="idle", last_tool=""):
                    self.store.append_message(self.agent_id, self._reply_direction, "turn_rate_limited", str(exc)[:600])
            except Exception as exc:
                fault = ""
                if not self._stop_flag.is_set():
                    err_s = str(exc)[:600]
                    if isinstance(exc, _ProviderDegraded) or AUTH_OR_QUOTA_FAULT.search(err_s):
                        fault = err_s
                    if self._update_turn_state(status="error", error=err_s, last_tool=""):
                        self.store.append_message(self.agent_id, "worker_to_orch", "error", err_s)
                self._stop_flag.set()
                if fault and callable(self._on_fault):
                    try:
                        self._on_fault(self.adapter.driver_kind, fault)
                    except Exception:
                        pass
                return
            finally:
                self.busy = False
                self.squad_turn = False
                self.wake_for_board()
                self._on_notify()


class AgentMeshManager:
    """Manages cross-Harness external workers, role boundaries, and SSE hot-mesh projections."""

    def __init__(
        self,
        *,
        on_change: Callable[[], None] | None = None,
        adapter_factory: AdapterFactory = create_worker_adapter,
        max_workers: int | None = None,
        concurrency_pool: LLMConcurrencyPool | None = None,
    ) -> None:
        self._on_change = on_change
        self._adapter_factory = adapter_factory
        self.max_workers = int(max_workers) if max_workers is not None else None
        settings = _cfg.ConfigRepository.load().get("always_on", {})
        self._custom_pool = concurrency_pool is not None
        self.concurrency_pool = concurrency_pool if concurrency_pool is not None else LLMConcurrencyPool(
            default_limit=int(settings.get("llm_concurrency_default", 50)),
            recovery_window_sec=float(settings.get("aimd_recovery_sec", 300)),
            base_backoff_sec=float(settings.get("aimd_base_backoff_sec", 15)),
            max_backoff_sec=float(settings.get("aimd_max_backoff_sec", 180)),
            hard_fault_threshold=int(settings.get("hard_fault_threshold", 3)),
        )
        self._lock = threading.Lock()
        self.sprint_lock = threading.Lock()
        self._suspend_lock = threading.Lock()
        self.last_outage_resume: dict[str, Any] = {}
        self._cond = threading.Condition(self._lock)
        self._stores: dict[str, AgentBusStore] = {}
        self._feedback_versions = {}
        self._ledger_receipts: set[tuple[str, str]] = set()
        self._runners: dict[str, _WorkerRunner] = {}
        self._inbox_wakes: dict[tuple[Path, str], _InboxWake] = {}
        self._doctor_cache: tuple[float, dict[str, Any]] = (0.0, {})
        self._native_cache: dict[str, tuple[float, tuple[dict[str, Any], list[dict[str, Any]]]]] = {}
        self._ws_signals_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._usage_monitor = UsageMonitor()
        self._hubs: dict[str, EventHub] = {}
        # 4.2 F: one coalescing timer per recipient that holds a queued peer batch.
        self._peer_timers: dict[str, threading.Timer] = {}
        self._peer_stopped = threading.Event()
        # Set when this manager serves the daemon: legacy waits then block on the event hub.
        self.hub_enabled = False

    def event_hub(self, workspace: Path) -> EventHub:
        """The workspace's change-driven event hub, created on first use."""
        key = str(workspace.expanduser().resolve())
        store = self._store(Path(key))
        with self._lock:
            hub = self._hubs.get(key)
            if hub is None:
                hub = self._hubs[key] = EventHub(Path(key), store)
            return hub

    def board_post(self, ws: Path, *, dispatch_inboxes: bool = True, **message) -> dict[str, Any]:
        def wake(target_ids, row):
            with self._lock:
                runners = [self._runners.get(agent_id) for agent_id in target_ids]
            woken = [runner.agent_id for runner in runners
                     if runner and runner.store.workspace == ws.resolve() and runner.wake_for_board()]
            if dispatch_inboxes:
                self.process_pending_inboxes(ws)
            self._notify()
            return woken

        return blackboard.post_board_message(self._store(ws), wake_callback=wake, **message)

    def process_pending_inboxes(self, workspace: Path) -> int:
        """Dispatch eligible inboxes and return the number of background wakes scheduled."""
        if self._peer_stopped.is_set() or availability.minimal_mode_enabled():
            return 0
        if not self._custom_pool:
            try:
                cfg_limit = int(_cfg.ConfigRepository.load().get("always_on", {}).get("llm_concurrency_default", 50))
                self.concurrency_pool.set_default_limit(cfg_limit)
            except (TypeError, ValueError, OSError):
                pass
        store = self._store(workspace)
        ws = store.workspace
        inbox_runtime.fire_due_timers(store)
        pending = inbox_runtime.pending_inboxes(store)
        if not pending:
            return 0
        reviewers = {}
        reviewer_ids = set()
        reviewer_problems: dict[str, str] = {}
        if any(key.startswith(("reviewer:", "reviewer-seat:")) for key in pending):
            suspended = self.suspended_keys(ws)
            seats = store.list_agents(include_stopped=False, limit=-1)
            # An explicit reviewer owns the problem inbox when a calibration seat also exists.
            for seat in sorted(seats, key=lambda row: row["role_label"] != "bench_reviewer"):
                if (seat["lifecycle_mode"] == SLEEP_WAKE and seat["driver"] not in suspended
                        and f"{seat['driver']}:{seat['model']}" not in suspended):
                    reviewers.setdefault(seat["problem"].casefold(), seat["agent_id"])
                    reviewer_ids.add(seat["agent_id"])
                    reviewer_problems[seat["agent_id"]] = str(seat.get("problem") or "")
        scheduled = 0
        with self._lock:
            if self._peer_stopped.is_set():
                return 0
            active = {wake.agent_id for (root, _), wake in self._inbox_wakes.items() if root == ws}
            for key in pending:
                role, _, target = key.partition(":")
                if role == "reviewer":
                    if availability.is_minimal_problem(target):
                        continue
                    agent_id = reviewers.get(target.casefold())
                elif role == "reviewer-seat" and target in reviewer_ids:
                    if availability.is_minimal_problem(reviewer_problems.get(target)):
                        continue
                    agent_id = target
                elif role == "dreamer" and target:
                    if availability.is_minimal_problem(target):
                        continue
                    agent_id = key
                else:
                    continue
                if not agent_id or agent_id in active or (ws, key) in self._inbox_wakes:
                    continue
                wake = _InboxWake(agent_id)
                wake.thread = threading.Thread(target=self._consume_inbox, args=(store, key, wake),
                                               name=f"inbox-{key}", daemon=True)
                self._inbox_wakes[ws, key] = wake
                wake.thread.start()
                active.add(agent_id)
                scheduled += 1
        return scheduled

    def _consume_inbox(self, store: AgentBusStore, key: str, wake: _InboxWake) -> None:
        ws, agent_id = store.workspace, wake.agent_id
        claimed = False
        try:
            if wake.cancel.wait(INBOX_COALESCE_SEC):
                return
            role, problem = key.split(":", 1)
            rec = store.get_agent(agent_id) if role != "dreamer" else None
            if role != "dreamer" and (not rec or rec["status"] != "sleeping" or
                                      self.is_target_suspended(ws, rec["driver"], rec["model"])):
                return
            # Keep a live owner exclusive even if a slow tool call outlasts the database lease.
            lease_id = agent_id if rec else f"inbox-{uuid.uuid5(uuid.NAMESPACE_OID, key).hex}"
            try:
                lease = claim_runner(store.db_path.parent, lease_id)
            except RuntimeError:
                return
            with lease:
                if wake.cancel.is_set():
                    return
                batch = inbox_runtime.claim_batch(store, key, agent_id, lease_sec=900)
                if not batch:
                    return
                claimed = True
                event_ids = [row["id"] for row in batch]
                try:
                    if rec:
                        self._review_inbox(store, rec, wake, batch)
                    else:
                        self._dream_inbox(ws, problem, batch, wake.cancel)
                    if wake.cancel.is_set():
                        inbox_runtime.fail_batch(store, event_ids, agent_id, error="Wake cancelled", requeue=True)
                    else:
                        inbox_runtime.complete_batch(store, event_ids, agent_id)
                except Exception as exc:
                    rate_limited = isinstance(exc, _TurnRateLimited) or (
                        isinstance(exc, _ProviderDegraded) and not PROVIDER_FAULT.search(str(exc)))
                    inbox_runtime.fail_batch(store, event_ids, agent_id, error=str(exc)[:600],
                                             requeue=wake.cancel.is_set() or rate_limited)
                    if isinstance(exc, _ProviderDegraded) and rec:
                        self.suspend_driver(ws, rec["driver"], str(exc), model=rec["model"])
        except Exception:
            _LOG.exception("Inbox wake failed for %s", key)
        finally:
            with self._lock:
                self._inbox_wakes.pop((ws, key), None)
            self._notify()
            if claimed and not wake.cancel.is_set():
                # Events arriving during the leased batch are eligible as soon as it finishes.
                self.process_pending_inboxes(ws)

    def _review_inbox(self, store: AgentBusStore, rec: dict[str, Any], wake: _InboxWake,
                      batch: list[dict[str, Any]]) -> None:
        ws, agent_id, problem = store.workspace, rec["agent_id"], rec["problem"]
        turn_count = int(rec.get("turn_count") or 0) + 1
        events = []
        for row in batch:
            payload = row["payload"]
            ref = f" · board #{payload['board_seq']}" if payload.get("board_seq") else ""
            body = payload.get("body") or json.dumps(payload, ensure_ascii=False)
            events.append(f"[{row['event_type']}{ref}] {str(body)[:2500]}")
        messages = store.list_messages(agent_id=agent_id, direction="orch_to_worker", limit=1)
        instructions = messages[0]["body"] if messages and messages[0]["kind"] == "task" else ""
        prior_cards = [
            m for m in store.list_board_messages(scope=problem, include_global=False, limit=30, tail=True)
            if m.get("author_id") == agent_id
        ][-3:]
        reported_block = ""
        if prior_cards:
            lines = [
                f"- #{c['seq']} [{c['tag']}] {' '.join(str(c.get('body') or '').split())[:180]}"
                for c in prior_cards
            ]
            reported_block = (
                "[RECENTLY REPORTED BY YOU — DO NOT REPEAT]\n"
                + "\n".join(lines)
                + "\nDo not repeat findings already listed above; if this batch adds no new decision "
                "or suite change, end the run silently."
            )
        # Rebuild the memory prefix for each wake. Dynamic context (reported + event batch) always comes last.
        parts = [
            redlines.read_redlines(ws),
            war_room.read_war_room(ws, problem),
            f"{problem} · {rec['role_label']}\n{REVIEWER_BRIEF}\n"
            "Read linked calibration evidence in your inbox and handle this event batch.",
        ]
        if instructions:
            parts.append(instructions)
        if reported_block:
            parts.append(reported_block)
        parts.append("\n\n".join(events))
        prompt = "\n\n".join(parts)

        def set_status(status):
            if not _update_live_agent(store, agent_id, status=status, turn_count=turn_count, error=""):
                wake.cancel.set()
                raise InterruptedError("Reviewer seat stopped")
            self._notify()

        def send():
            with wake.adapter_lock:
                if wake.cancel.is_set():
                    raise InterruptedError("Reviewer wake cancelled")
                if wake.adapter is None:
                    wake.adapter = self._build_adapter(
                        ws, Path(rec["worktree"] or ws), rec["driver"], agent_id,
                        resolve_session_logs_dir() / f"mesh-{agent_id}.jsonl", model=rec["model"] or None,
                        worktree_mode=rec["worktree_mode"], role_label=rec["role_label"],
                    )
                    wake.adapter.on_spawn = lambda pid, pgid: store.update_agent(agent_id, pid=pid, pgid=pgid)
                adapter = wake.adapter
            return adapter.send_turn(prompt)

        try:
            reply = _pooled_turn(self.concurrency_pool, rec["driver"], rec["model"], agent_id, P1_REVIEWER,
                                 wake.cancel, lambda: set_status("queued"), lambda: set_status("working"), send)
        finally:
            try:
                wake.stop_adapter()
            finally:
                _update_live_agent(store, agent_id, status="sleeping", pid=None, pgid=None, native_session_id="",
                                   context_percent=None, last_tool="")
        if reply and not wake.cancel.is_set():
            peer.result_row(store, ws, agent_id=agent_id, text=reply, direction="squad_note",
                            commit_sha=rec["last_commit_sha"], problem=problem)

    def _dream_inbox(self, ws: Path, problem: str, batch: list[dict[str, Any]], cancel: threading.Event) -> None:
        reasons = list(dict.fromkeys(row["event_type"] for row in batch))
        key = f"dreamer:inbox:{batch[0]['id']}:{batch[-1]['id']}"
        drift = next((row for row in reversed(batch) if row["event_type"] == "DRIFT_ALERT"), None)
        trigger = {**drift["payload"], "drift_alert": True} if drift else batch[-1]["payload"]
        prev = dreamer.last_dream_meta(ws, problem) or {}
        prev_winners = set(prev.get("pareto_winners") or [])
        result = self.run_dream(ws, problem, reason=reasons[0], cancel_event=cancel,
                                trigger_meta={**trigger, "events": reasons, "dedup_key": key})
        pareto_changed = bool(result["pareto_winners"]) and set(result["pareto_winners"]) != prev_winners
        # Quiet-run rule: only post an INSIGHT when reconciliation actually changed state with actionable signal.
        if result["changed"] and (result["refuted_count"] > 0 or result["kb_drafts_created"] > 0 or pareto_changed):
            summary = result["summary"]
            if pareto_changed and result["split_opportunity"]:
                leaders = ", ".join(sha[:7] for sha in result["pareto_winners"][:3])
                summary += f" New Pareto split leaders ({leaders}) in WAR_ROOM.md."
            self.board_post(ws, scope=problem, author_id="dreamer", author_role="dreamer", tag="INSIGHT",
                            body=summary, mentions=[f"@{problem}:architects"], event_key=key)

    def run_dream(self, ws: Path, problem: str, *, reason: str, trigger_meta: dict[str, Any],
                  cancel_event: threading.Event | None = None) -> dict[str, Any]:
        """Run the local reconciliation at dreamer priority, including before a seat handoff."""
        with self.concurrency_pool.acquire("local", "dreamer", priority=P3_DREAMER,
                                           agent_id=inbox_runtime.dreamer_inbox_key(problem),
                                           cancel_event=cancel_event):
            return dreamer.run_dream(ws, problem, reason=reason, trigger_meta=trigger_meta)

    def board_read(self, ws: Path, **filters) -> dict[str, Any]:
        return blackboard.read_board_messages(self._store(ws), **filters)

    def board_wait(self, ws: Path, **filters) -> dict[str, Any]:
        return self.event_hub(ws).wait_board(**filters)

    # ---- provider fault circuit breaker -------------------------------------------------
    @staticmethod
    def _suspensions_path(ws: Path) -> Path:
        return resolve_workspace_state_dir(Path(ws).expanduser().resolve()) / "driver_suspensions.json"

    def _read_suspensions(self, ws: Path) -> dict[str, Any]:
        doc = _cfg.read_json(self._suspensions_path(ws), {})
        return doc if isinstance(doc, dict) else {}

    def _write_suspensions(self, ws: Path, doc: dict[str, Any]) -> None:
        path = self._suspensions_path(ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    @staticmethod
    def suspension_key(driver: str, model: str = "", reason: str = "") -> tuple[str, str]:
        """Return ``(key, scoped_model)`` for a provider fault.

        Auth/billing faults (401/402/invalid api key/insufficient balance) suspend the whole
        ``driver``. Quota/capacity/rate-limit faults (429/quota/capacity/1308) suspend only
        ``f"{driver}:{model}"`` when ``model`` is known so other models on the same driver keep
        running.
        """
        drv = str(driver or "").strip().lower()
        mod = str(model or "").strip()
        if AUTH_BILLING_FAULT.search(str(reason or "")):
            return drv, ""
        text = str(reason or "")
        if mod and (QUOTA_CAPACITY_FAULT.search(text) or RATE_LIMIT_FAULT.search(text) or not text.strip()):
            return f"{drv}:{mod}", mod
        return drv, ""

    def suspended_keys(self, ws: Path) -> set[str]:
        return set(self._read_suspensions(ws).keys())

    def is_target_suspended(self, ws: Path, driver: str, model: str = "") -> bool:
        doc = self._read_suspensions(ws)
        drv = str(driver or "").strip().lower()
        mod = str(model or "").strip()
        return drv in doc or (bool(mod) and f"{drv}:{mod}" in doc)

    def driver_suspended(self, ws: Path, driver: str, model: str = "") -> bool:
        """True when ``driver`` (or its requested/default model) is suspended."""
        drv = str(driver or "").strip().lower()
        mod = str(model or "").strip() or (worker_model(drv) or "")
        return self.is_target_suspended(ws, drv, mod)

    def suspension_rows(self, ws: Path, workers: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Provider-fault suspensions with the workers they stopped, for the hot mesh."""
        rows = []
        for key, entry in sorted(self._read_suspensions(ws).items()):
            entry = entry if isinstance(entry, dict) else {}
            drv = str(entry.get("driver") or (key.split(":", 1)[0] if ":" in key else key)).lower()
            mod = str(entry.get("model") or (key.split(":", 1)[1] if ":" in key else ""))
            matched = [
                w["agent_id"] for w in workers
                if str(w.get("driver") or "").lower() == drv
                and (not mod or str(w.get("model") or "") == mod)
                and w.get("error") == SUSPENDED_ERROR
            ]
            row: dict[str, Any] = {
                "driver": drv,
                "since": entry.get("since") or "",
                "reason": entry.get("reason") or "",
                "workers": matched[:12],
            }
            if mod:
                row["model"] = mod
            rows.append(row)
        return rows

    def clear_driver_suspension(self, ws: Path, driver: str, model: str = "") -> bool:
        raw = str(driver or "").strip()
        mod = str(model or "").strip()
        if ":" in raw and not mod:
            drv, mod = raw.split(":", 1)
            drv = drv.strip().lower()
            mod = mod.strip()
        else:
            drv = raw.lower()
        with self._suspend_lock:
            doc = self._read_suspensions(ws)
            removed = False
            if mod:
                scoped = f"{drv}:{mod}"
                if scoped in doc:
                    doc.pop(scoped, None)
                    removed = True
                if drv in doc:
                    doc.pop(drv, None)
                    removed = True
            else:
                if drv in doc:
                    doc.pop(drv, None)
                    removed = True
                for k in [k for k in list(doc) if k.startswith(f"{drv}:")]:
                    doc.pop(k, None)
                    removed = True
            if not removed:
                return False
            self._write_suspensions(ws, doc)
        self._notify()
        try:
            self.last_outage_resume = self.resume_after_outage(ws, drv, model=mod)
        except Exception as exc:  # recovery must never turn a lifted suspension into an error
            self.last_outage_resume = {"resumed_seats": [], "orchestrator": "", "error": str(exc)[:200]}
        self.process_pending_inboxes(ws)
        return True

    OUTAGE_FOLLOWUP = "The provider is available again. Resume your current experiment where you left it."
    OUTAGE_GOAL = ("Administrator: your last turn stopped on a provider fault and the provider is back. "
                   "The sprint is still running and only the administrator ends it. Do not stop seats and do "
                   "not write a wrap-up. Read the pending worker questions first and answer each under the "
                   "platform rules.")

    def resume_after_outage(self, ws: Path, driver: str, *, model: str = "") -> dict[str, Any]:
        """4.4.8: wake what a provider fault stopped once its suspension is lifted.

        Seats in ``error`` from the outage get a follow-up (stopped seats were stopped on purpose). The
        orchestrator's background session, when the outage ended it, is relaunched once with --resume.
        """
        ws = Path(ws).expanduser().resolve()
        drv = str(driver or "").strip().lower()
        mod = str(model or "").strip()
        store = self._store(ws)
        resumed = []
        for row in store.list_agents(limit=-1):
            err = str(row.get("error") or "")
            if (str(row.get("driver") or "").lower() != drv or row.get("status") != "error"
                    or not (err == SUSPENDED_ERROR or PROVIDER_FAULT.search(err))):
                continue
            if mod and str(row.get("model") or "") and str(row.get("model") or "") != mod:
                continue
            try:
                self.send_message(ws, row["agent_id"], self.OUTAGE_FOLLOWUP)
                resumed.append(row["agent_id"])
            except Exception:
                pass
        from ..drivers import registry, session_store
        from ..drivers.base import ORCHESTRATOR_PROBLEM

        sessions = session_store.list_sessions(ws, problem=ORCHESTRATOR_PROBLEM)
        relaunched = ""
        if not any(s.status == "running" for s in sessions):
            last = next((s for s in sessions if s.driver.lower() == drv), None)  # newest first
            if last is not None and last.status == "failed" and last.fault == "provider":
                session_store.update_session(ws, last.session_id, fault="provider-resumed")
                res = registry.launch_problem_session(ws, "ALL", driver_kind=drv, mode="background",
                                                      resume_id=last.native_session_id or None,
                                                      goal=self.OUTAGE_GOAL)
                relaunched = str((res.get("session") or {}).get("session_id") or "")
        return {"resumed_seats": resumed, "orchestrator": relaunched}

    def _make_runner(self, ws: Path, agent_id: str, store: AgentBusStore, adapter: BaseWorkerAdapter,
                     *, resume: bool = False) -> _WorkerRunner:
        runner = _WorkerRunner(
            agent_id, store, adapter, self._notify, resume=resume,
            concurrency_pool=self.concurrency_pool,
            on_state_change=lambda **fields: _update_live_agent(store, agent_id, **fields),
            on_fault=lambda drv, err: self.suspend_driver(ws, drv, err, model=str(getattr(adapter, "model", "") or "")),
        )
        runner.on_turn_end = lambda: self._flush_peer(ws, agent_id)
        return runner

    def _build_adapter(
        self,
        ws: Path,
        wt: Path,
        driver: str,
        agent_id: str,
        log_path: Path,
        *,
        model: str | None = None,
        worktree_mode: str = "isolated",
        role_label: str = "worker",
    ) -> BaseWorkerAdapter:
        """Call ``self._adapter_factory`` with v5.1 kwargs when supported, else positional fallback."""
        extra = {"model": model, "worktree_mode": worktree_mode, "role_label": role_label}
        try:
            sig = inspect.signature(self._adapter_factory)
            params = sig.parameters
            accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            call_kw = extra if accepts_var_kw else {k: v for k, v in extra.items() if k in params}
        except (TypeError, ValueError):
            call_kw = {}
        adapter = self._adapter_factory(ws, wt, driver, agent_id, log_path, **call_kw)
        if model and not getattr(adapter, "model", None):
            try:
                adapter.model = model
            except Exception:
                pass
        if not hasattr(adapter, "worktree_mode"):
            try:
                adapter.worktree_mode = worktree_mode
            except Exception:
                pass
        if not hasattr(adapter, "role_label"):
            try:
                adapter.role_label = role_label
            except Exception:
                pass
        return adapter

    def suspend_target(self, ws: Path, driver: str, model: str = "", reason: str = "") -> dict[str, Any]:
        """Pause dispatch to ``driver`` (auth/billing) or ``driver:model`` (quota/capacity) after a fault."""
        ws = Path(ws).expanduser().resolve()
        drv = str(driver or "").strip().lower()
        key, scoped_model = self.suspension_key(drv, model, reason)
        text = " ".join(str(reason or "").split())[:300]
        with self._suspend_lock:
            doc = self._read_suspensions(ws)
            entry = doc.get(key)
            fresh = not isinstance(entry, dict)
            if fresh:
                entry = {
                    "since": _cfg.utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "reason": text,
                    "driver": drv,
                    "model": scoped_model,
                    "outage_id": uuid.uuid4().hex,
                }
                doc[key] = entry
                self._write_suspensions(ws, doc)
        store = self._store(ws)
        target_label = f"{drv}:{scoped_model}" if scoped_model else drv
        outbox.emit_outbox(store, "PROVIDER_DEGRADED", f"Provider suspended: {target_label}", entry["reason"],
                           severity="warning", meta={"driver": drv, "model": scoped_model, "since": entry["since"]},
                           dedup_key=f"outbox:provider:{key}:{entry.get('outage_id') or entry['since']}")
        if fresh:
            store.append_message(
                "platform", "worker_to_orch", "error",
                f"驱动 {target_label} 因供应商故障暂停：{entry['reason']}。恢复后用 sprint_start 或 agent_spawn 重新派发。",
                priority="strategic", event_key=f"suspend:{key}:{str(entry['since'])[:13]}")
        with self._lock:
            runners = [
                r for r in self._runners.values()
                if r.store is store
                and str(r.adapter.driver_kind).lower() == drv
                and (not scoped_model or str(getattr(r.adapter, "model", "") or "") == scoped_model)
                and r._thread is not threading.current_thread()
            ]
            wakes = [wake for (root, _), wake in self._inbox_wakes.items() if root == ws]
        for wake in wakes:
            if wake.thread is threading.current_thread():
                continue
            seat = store.get_agent(wake.agent_id)
            if seat and seat["driver"] == drv and (not scoped_model or seat["model"] == scoped_model):
                wake.cancel.set()
                wake.stop_adapter()
        stopped = []
        for runner in runners:
            rec = store.get_agent(runner.agent_id) or {}
            if rec.get("status") in ("stopped", "error"):
                continue
            try:
                runner.stop()
            except Exception:
                pass
            store.update_agent(runner.agent_id, status="error", error=SUSPENDED_ERROR, last_tool="")
            stopped.append(runner.agent_id)
        self._notify()
        return {"ok": True, "key": key, "driver": drv, "model": scoped_model,
                "since": entry["since"], "stopped": stopped, "new": fresh}

    def suspend_driver(self, ws: Path, driver: str, reason: str, *, model: str = "") -> dict[str, Any]:
        """Pause dispatch to ``driver`` (or ``driver:model`` for quota faults) after a provider fault."""
        return self.suspend_target(ws, driver, model=model, reason=reason)

    def _note_boundary(self, agent_id: Any, kind: str) -> None:
        """Tell a running worker's runner that a compaction boundary just happened (4.2 C #7)."""
        with self._lock:
            runner = self._runners.get(str(agent_id or ""))
        if runner is not None:
            try:
                runner.note_boundary(kind)
            except Exception:
                pass

    def deliver_test_results(self, ws: Path) -> int:
        """Post finished test runs to the requesting worker; wake it if idle and it has not observed the result."""
        try:
            test_runs = importlib.import_module(__package__.rsplit(".", 1)[0] + ".services.test_runs")
        except Exception:
            return 0  # work package A not available yet
        ws = Path(ws).expanduser().resolve()
        store = self._store(ws)
        delivered = 0
        for record in test_runs.list_undelivered(ws) or []:
            request_id = str(record.get("request_id") or "")
            agent_id = str(record.get("agent_id") or "")
            if not request_id or not agent_id:
                continue
            ledger_auto.guard(ledger_auto.on_test_settled, ws, record)  # idempotent backstop of the settle hook
            from . import compact_window
            if compact_window.is_test_boundary(record):
                self._note_boundary(agent_id, "test_terminal")
            line = test_runs.result_message(record, ws)  # brief line, or the bounded full digest
            msg = store.append_message(agent_id, "orch_to_worker", "test_result", line,
                                       problem=str(record.get("problem") or ""), event_key=f"test:{request_id}")
            if msg and not record.get("observed"):
                rec = store.get_agent(agent_id)
                if rec and (rec.get("status") == "idle" or rec.get("lifecycle_mode") == SLEEP_WAKE):
                    try:
                        self._enqueue_to_worker(ws, rec, f"{line} Full digest: test_wait request_id={request_id}",
                                                inbox_event="TEST_RESULT", event_key=f"inbox:test:{request_id}")
                    except Exception:
                        pass
            test_runs.mark_delivered(ws, request_id)
            delivered += 1
        if delivered:
            self._notify()
        return delivered

    def deliver_judgements(self, ws: Path, threshold: float) -> None:
        ws = Path(ws).expanduser().resolve()
        try:
            self._deliver_judgements(ws, threshold)
        finally:
            # The daemon calls this on every queue tick, even when the receipt journal is unchanged.
            self.process_pending_inboxes(ws)

    def _deliver_judgements(self, ws: Path, threshold: float) -> None:
        ledger = ws / "results/submit-queue-outcome.jsonl"
        if not ledger.is_file():
            return
        store = self._store(ws)
        authors = {a["problem"]: (a["agent_id"], a.get("created_at"))
                   for a in reversed(store.list_agents(include_stopped=False, limit=-1))
                   if a["role_label"] in BENCH_CALIBRATOR_ROLES}
        version = ledger.stat().st_mtime_ns, ledger.stat().st_size, tuple(sorted(authors.items()))
        if self._feedback_versions.get(ws) == version:
            return
        rows_by_title = {}
        for row in _cfg.read_jsonl(ledger):
            if row.get("submission_id") and row.get("title"):
                rows_by_title.setdefault(row["title"], []).append(row)
        requests = {(r.get("title"), r.get("sha"), r.get("queued_at")): r.get("agent_id")
                    for r in _cfg.read_jsonl(ws / "results/submit-queue.jsonl") if r.get("agent_id")}
        for title, rows in rows_by_title.items():
            cal = _cfg.read_json(ws / "results" / title / "calibration.json", {})
            gamma = float(cal.get("decay_factor_gamma") or 1.0)
            results = list(judge_feedback(rows, threshold, gamma))
            if not results:
                continue
            latest_stamp = receipt_stamp(results[-1][0])  # canonical terminal receipts, oldest first
            author, created_at = authors.get(title, (None, None))
            calibration_start = 0
            if created := _cfg.parse_iso(created_at):
                cutoff = (created if created.tzinfo else created.replace(tzinfo=timezone.utc)) - timedelta(seconds=300)
                if not latest_stamp.tzinfo:
                    cutoff = cutoff.astimezone(timezone.utc).replace(tzinfo=None)
                first_recent = next((i for i, (row, _) in enumerate(results) if receipt_stamp(row) >= cutoff), len(results))
                calibration_start = max(0, first_recent - MAX_BACKFILL_CALIBRATION)
            gains = ledger_auto.guard(epoch_gains, rows, gamma) or {}
            from scheduler import receipts

            minimal = availability.is_minimal_problem(title)
            dream_threshold = max(1, int(_cfg.ConfigRepository.load().get("always_on", {}).get(
                "dreamer_no_gain_threshold", 3)))
            historical_window_sec = 3600.0
            max_initial_board_receipts = 8
            now_utc = _cfg.utc_now()
            last_pass_idx = max((idx for idx, (r, _) in enumerate(results) if receipts.is_pass(r)), default=-1)
            has_board_history = bool(store.list_board_messages(
                scope=title, tags=["RECEIPT", "ESCAPE"], include_global=False, limit=1,
            ))
            no_gain = 0
            calibration_seqs = []
            for i, (row, events) in enumerate(results):
                row_stamp = receipt_stamp(row)
                age_from_latest = (latest_stamp - row_stamp).total_seconds()
                row_stamp_utc = row_stamp if row_stamp.tzinfo else row_stamp.replace(tzinfo=timezone.utc)
                age_from_now = (now_utc - row_stamp_utc).total_seconds()
                if events and age_from_latest > 86400:
                    events = [(kind, message) for kind, message in events if kind != "stagnation"]
                sha, sid = row.get("sha") or "", row["submission_id"]
                agent = row.get("agent_id") or requests.get((title, sha, row.get("queued_at")))
                if (title, sid) not in self._ledger_receipts:  # the ledger write is idempotent; this skips the I/O
                    gain, prior = gains.get(sid, (None, None))
                    if ledger_auto.guard(ledger_auto.on_receipt, ws, title, row, agent, gain=gain, prior=prior):
                        self._ledger_receipts.add((title, sid))
                body = f"{title} {sha[:7]} · {row['status']} · score {row.get('score')} · submission {sid}"
                facts = {"submission_id": sid, "sha": sha, "status": row["status"], "score": row.get("score"),
                         "agent_id": agent or ""}
                no_gain = 0 if receipts.beat_board(row) else no_gain + 1
                revision = ":unscored" if row["status"] == "Pass" and row.get("score") is None else ""
                board_key = f"board:receipt:{sid}{revision}"
                already_on_board = store.has_board_message(board_key)
                # Prevent cold-start / multi-day historical receipt & escape tsunamis while always delivering live receipts.
                is_historical_backfill = (
                    (age_from_latest > historical_window_sec and i < len(results) - 1)
                    or ((has_board_history or len(results) > max_initial_board_receipts)
                        and age_from_now > historical_window_sec)
                    or (not has_board_history and len(results) > max_initial_board_receipts
                        and i < len(results) - max_initial_board_receipts)
                )
                if not is_historical_backfill:
                    # Quiet Outbox: skip already-delivered board receipts and unscored non-improvement Pass noise.
                    score_val = row.get("score")
                    is_unscored_pass = receipts.is_pass(row) and score_val is None and not receipts.beat_board(row)
                    if not already_on_board and not is_unscored_pass:
                        if receipts.is_pass(row):
                            score_txt = f"{score_val:.2f}" if isinstance(score_val, (int, float)) else str(score_val)
                            outbox_title = f"{title} · {score_txt} (Pass)"
                            outbox_body = f"SHA {sha[:7]} 线上通过（得分 {score_txt}）"
                        else:
                            outbox_title = f"{title} · {row['status']}"
                            outbox_body = f"SHA {sha[:7]} · {row['status']}"
                        outbox.emit_outbox(store, "OFFICIAL_RECEIPT", outbox_title, outbox_body,
                                           problem=title, meta=facts, dedup_key=f"outbox:receipt:{sid}")
                    if not minimal and no_gain == dream_threshold:
                        inbox_runtime.enqueue_event(store, inbox_runtime.dreamer_inbox_key(title), "NO_GAIN",
                                                    {**facts, "no_gain_streak": no_gain},
                                                    dedup_key=f"dreamer:no-gain:{sid}")
                    if not minimal and not already_on_board:
                        try:
                            board_body, meta = build_receipt_board_payload(ws, row)
                        except (OSError, TypeError, KeyError, ValueError):
                            board_body, meta = body, {"submission_id": sid, "sha": sha, "status": row["status"],
                                                      "score": row.get("score"), "per_case": [], "drift_alerts": []}
                        meta["drift_alerts"] = meta.get("drift_alerts") or row.get("drift_alerts") or row.get("drift_alert") or []
                        self.board_post(ws, dispatch_inboxes=False, scope=title, author_id="platform", author_role="platform",
                                        tag="RECEIPT", body=board_body, meta=meta, event_key=board_key,
                                        reviewer_event_type="JUDGE_RECEIPT",
                                        mentions=[f"@{title}:reviewer", f"@{title}:architects", "@orchestrator"])
                if author and i >= calibration_start:
                    key = f"calibration:{sid}:{sha}:{author}{revision}"
                    if not store.has_message(key):
                        evidence, artifacts = calibration_evidence(ws, row)
                        msg = store.append_message(author, "squad_to_worker", "calibration", evidence, artifacts=artifacts,
                                                   problem=title, commit_sha=sha, event_key=key)
                        if msg:
                            calibration_seqs.append(msg["seq"])
                if row["status"] in ("Wrong Answer", "Time Limit Exceeded", "Runtime Error", "Compile Error"):
                    from ..services.queue_service import check_commit_safety_gate
                    if sha and check_commit_safety_gate(ws, title, sha):
                        events.append(("escape_zero", "Review the local/online divergence, add a regression case, and assign an independent KB review."))
                        if not minimal and not is_historical_backfill and not already_on_board and i > last_pass_idx:
                            outbox.emit_outbox(store, "ESCAPE_DETECTED", f"{title} · 线上逃逸 ({row['status']})",
                                               f"SHA {sha[:7]} 本地通过但线上 {row['status']}，已触发复现校准",
                                               problem=title, severity="warning", meta=facts,
                                               dedup_key=f"outbox:escape:{sid}")
                            self.board_post(ws, dispatch_inboxes=False, scope=title, author_id="platform",
                                            author_role="platform", tag="ESCAPE",
                                            body=body, meta=facts, event_key=f"board:escape:{sid}")
                if agent:
                    self._note_boundary(agent, "judged")  # a hypothesis just got its conclusion
                    feedback = body + " " + " ".join(message for _, message in events)
                    msg = store.append_message(agent, "orch_to_worker", "judge_result", feedback,
                                               problem=title, commit_sha=sha, event_key=f"receipt:{sid}:{agent}{revision}")
                    if msg:
                        target = store.get_agent(agent)
                        if target and target["lifecycle_mode"] != SLEEP_WAKE:
                            self._enqueue_to_worker(ws, target, feedback, spawn_runner=False)
                        self._notify()
                for kind, message in events:
                    if not minimal and kind == "stagnation" and not is_historical_backfill and not already_on_board:
                        outbox.emit_outbox(store, "STAGNATION_HANDOFF", f"{title} · 6发停滞建议换席",
                                           f"近 6 发无同代增益（最新 {sha[:7]}）· sprint_start(replace=[\"{title}\"])",
                                           problem=title, meta=facts,
                                           dedup_key=f"outbox:stagnation:{sid}")
                        inbox_runtime.enqueue_event(store, inbox_runtime.dreamer_inbox_key(title), "STAGNATION",
                                                    facts, dedup_key=f"dreamer:stagnation:{sid}")
                    msg = store.append_message(agent or "platform", "worker_to_orch", kind, body + " " + message,
                                               problem=title, priority="strategic", commit_sha=sha,
                                               event_key=f"strategy:{sid}:{kind}")
                    if msg:
                        self._notify()
                        if kind == "stagnation":
                            self.auto_replace_on_stagnation(ws, title)
            if author and calibration_seqs:
                note = (f"{len(calibration_seqs)} official calibration receipt(s) for {title}. Read your inbox "
                        f"starting at since_seq={calibration_seqs[0] - 1} through seq {calibration_seqs[-1]}. "
                        "Use the linked reports to assess coverage, then send actionable findings to your teammates.")
                author_rec = store.get_agent(author)
                if author_rec and author_rec["lifecycle_mode"] != SLEEP_WAKE:
                    self._enqueue_to_worker(ws, author_rec, note, squad=True, spawn_runner=False)
                self._notify()
        self._feedback_versions[ws] = version

    def _aux_idle_ttl_minutes(self, role_label: str, cfg: dict[str, Any] | None = None) -> float:
        doc = cfg if cfg is not None else _cfg.ConfigRepository.load()
        guidance = doc.get("guidance") if isinstance(doc.get("guidance"), dict) else {}
        norm = normalize_role_key(role_label)
        if norm == "scout":
            section = guidance.get("scout") if isinstance(guidance.get("scout"), dict) else {}
            return float(section.get("idle_ttl_minutes", 20))
        if norm in {"bench_calibrator", "bench_reviewer"}:
            section = guidance.get("calibrator") if isinstance(guidance.get("calibrator"), dict) else {}
            return float(section.get("idle_ttl_minutes", 30))
        if norm == "knowledge":
            section = guidance.get("kb_harvester") if isinstance(guidance.get("kb_harvester"), dict) else {}
            return float(section.get("idle_ttl_minutes", 25))
        return 0.0

    def reap_idle_aux_workers(self, ws: Path, *, now_epoch: float | None = None,
                              cfg: dict[str, Any] | None = None) -> list[str]:
        """Gracefully stop auxiliary seats (scout/bench_calibrator/knowledge) idle past their TTL."""
        ws = Path(ws).expanduser().resolve()
        now = float(now_epoch) if now_epoch is not None else time.time()
        loaded = cfg if cfg is not None else _cfg.ConfigRepository.load()
        store = self._store(ws)
        reaped: list[str] = []
        for rec in store.list_agents(include_stopped=False, limit=-1):
            role = str(rec.get("role_label") or "").strip().lower()
            if role not in AUX_ROLES or rec.get("status") != "idle":
                continue
            ttl_min = self._aux_idle_ttl_minutes(role, loaded)
            if ttl_min <= 0:
                continue
            last_active = float(rec.get("last_active_epoch") or now)
            if (now - last_active) >= ttl_min * 60.0:
                try:
                    self.stop_agent(ws, rec["agent_id"])
                    reaped.append(rec["agent_id"])
                except Exception:
                    pass
        return reaped

    def guide_stuck_seats(self, ws: Path, *, force: bool = False) -> dict[str, Any]:
        """4.4 P30-P32: classify live seats, issue and deliver guide cards.

        Throttled to ``guidance.tick_sec`` inside ``guidance.monitor.tick``; it never raises.
        """
        root = Path(ws).expanduser().resolve()
        result = guidance_monitor.tick(self, root, force=force)
        if not result.get("skipped"):
            try:
                reaped = self.reap_idle_aux_workers(root)
                if reaped:
                    result["reaped_aux"] = reaped
            except Exception:
                pass
        if result.get("seats") or result.get("reaped_aux"):
            self._notify()
        return result

    def auto_replace_on_stagnation(self, workspace: Path, title: str) -> dict[str, Any]:
        """Run the seat replacement for a fresh stagnation event when the switch is on (00-PLAN D4).

        Off by default: the platform only prepares the handover and the executable call. When on, the
        replacement still goes through ``start_sprint(replace=...)``, which is idempotent per stagnation
        event, so replaying the same receipts cannot replace a problem twice.
        """
        cfg = _cfg.ConfigRepository.load()
        agents = cfg.get("agents") if isinstance(cfg.get("agents"), dict) else {}
        if not agents.get("auto_replace_on_stagnation"):
            return {"ok": True, "skipped": "agents.auto_replace_on_stagnation is off"}
        try:
            from .sprint import start_sprint

            slots = start_sprint(self, workspace, replace=[title]).get("replaced") or []
            return {"ok": True, "replaced": slots}
        except Exception as exc:  # a failed automatic replacement must not stop the feedback loop
            return {"ok": False, "error": str(exc)[:300]}

    def _notify(self) -> None:
        with self._cond:
            self._cond.notify_all()
        for hub in list(self._hubs.values()):
            hub.kick()
        if callable(self._on_change):
            try:
                self._on_change()
            except Exception:
                pass

    def _store(self, workspace: Path) -> AgentBusStore:
        key = str(workspace.expanduser().resolve())
        with self._lock:
            st = self._stores.get(key)
            if st is None:
                st = AgentBusStore(Path(key))
                self._stores[key] = st
            return st

    def recover_workers(self, workspace: Path) -> None:
        """Only daemon startup reconciles detached workers. A reader has no ownership."""
        store = self._store(workspace)
        records = store.list_agents(limit=-1)
        groups = owned_groups({r["agent_id"] for r in records})
        for rec in records:
            aid = rec["agent_id"]
            if rec["status"] in ("stopped", "error") and not (rec["pid"] or aid in groups):
                continue
            try:
                lease = claim_runner(store.db_path.parent, aid)
            except RuntimeError:
                continue
            with lease:
                reap_groups(aid, groups.get(aid, set()))
                current = store.get_agent(aid)
                if current and current["lifecycle_mode"] == SLEEP_WAKE and current["status"] != "stopped":
                    with closing(store._connect()) as conn:
                        leased = conn.execute("SELECT id FROM event_inbox WHERE lease_owner = ? AND status = 'leased'",
                                              (aid,)).fetchall()
                    inbox_runtime.fail_batch(store, [row["id"] for row in leased], aid,
                                             error="Previous reviewer runtime ended", requeue=True)
                    store.update_agent(aid, status="sleeping", error="", pid=None, pgid=None, last_tool="",
                                       native_session_id="", context_percent=None)
                elif current and current["status"] not in ("stopped", "error"):
                    error = "Previous worker runtime ended; send a follow-up to resume this seat."
                    store.update_agent(aid, status="error", error=error, pid=None, pgid=None, last_tool="")
                elif current:
                    store.update_agent(aid, pid=None, pgid=None)

    def _cached_doctor(self) -> dict[str, Any]:
        now = time.monotonic()
        ts, data = self._doctor_cache
        if data and (now - ts) < 6.0:
            return data
        try:
            fresh = doctor_drivers()
        except Exception:
            fresh = {"active_driver": get_active_driver_kind(), "diagnostics": []}
        self._doctor_cache = (now, fresh)
        return fresh

    def _observed_driver_sessions(self, workspace: Path, active_driver: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Return (primary_orchestrator_session, native_subagents) from a single cached GUI observation."""
        key = f"{workspace.expanduser().resolve()}::{active_driver}"
        now = time.monotonic()
        cached = self._native_cache.get(key)
        if cached and (now - cached[0]) < 3.5:
            return cached[1]
        primary: dict[str, Any] = {}
        subs: list[dict[str, Any]] = []
        try:
            rows = get_driver(active_driver).observe_gui_sessions(workspace=workspace, limit=12)
            for r in rows:
                if not primary and not r.get("parent_conversation_id"):
                    primary = r
                is_sub = bool(r.get("parent_conversation_id")) or str(r.get("status") or "") == "running"
                if not is_sub:
                    continue
                subs.append({
                    "id": str(r.get("session_id") or r.get("native_session_id") or "")[:24],
                    "driver": active_driver,
                    "role_label": str(r.get("agent_name") or "subagent")[:20],
                    "status": str(r.get("status") or "idle"),
                    "problem": str(r.get("problem") or workspace.name),
                    "steps": int(r.get("observed_steps") or 0),
                    "last_tool": str(r.get("last_tool") or "")[:32],
                    "title": str(r.get("brief_preview") or r.get("agent_name") or "")[:64],
                    "deep_link": str(r.get("deep_link") or ""),
                })
                if len(subs) >= 4:
                    break
            if not primary and rows:
                primary = rows[0]
        except Exception:
            primary, subs = {}, []
        res = (primary, subs)
        self._native_cache[key] = (now, res)
        return res

    @staticmethod
    def _fallback_driver_deep_link(driver: str, diag: dict[str, Any]) -> str:
        drv = str(driver or "").lower()
        scheme = str(diag.get("url_scheme") or "").strip()
        if drv == "antigravity":
            return "antigravity://open"
        if drv == "deepseek":
            return "dsh://open"
        if drv == "codex":
            return "codex://open"
        if drv == "claude":
            return "claude://" if diag.get("gui_installed") else ""
        return f"{scheme}://open" if scheme else ""

    def _build_worker_jump(
        self,
        ws: Path,
        worker: dict[str, Any],
        diag: dict[str, Any],
        orch_deep_link: str = "",
    ) -> tuple[str, str, str]:
        """Return (deep_link, resume_command, jump_mode) for an external MCP worker."""
        drv = str(worker.get("driver") or "").lower()
        aid = str(worker.get("agent_id") or "")
        nsid = str(worker.get("native_session_id") or "").strip()
        wt = str(worker.get("worktree") or ws)
        bin_path = str(diag.get("binary_path") or "").strip()

        if drv == "deepseek":
            # DSH ACP shares ~/.dsh/sessions with DeepSeek Harness Desktop
            return "dsh://open", "", "deeplink"

        if drv == "antigravity":
            dl = orch_deep_link if orch_deep_link.startswith("antigravity://") else "antigravity://open"
            return dl, "", "deeplink"

        if drv == "codex":
            worker_codex_home = worker_runtime_dir(ws, aid) / "codex_home"
            exe = bin_path or "codex"
            res_arg = shlex.quote(nsid) if nsid else "--last"
            cmd = f"cd {shlex.quote(wt)} && CODEX_HOME={shlex.quote(str(worker_codex_home))} {shlex.quote(exe)} resume {res_arg}"
            dl = f"codex://threads/{nsid}" if nsid else "codex://open"
            return dl, cmd, ("terminal" if bin_path else "deeplink")

        if drv == "claude":
            exe = bin_path or "claude"
            res_flag = f"--resume {shlex.quote(nsid)}" if nsid else "--continue"
            cmd = f"cd {shlex.quote(wt)} && {shlex.quote(exe)} {res_flag}"
            dl = "claude://" if diag.get("gui_installed") else ""
            return dl, cmd, ("terminal" if bin_path else "deeplink")

        if drv == "pi":
            exe = bin_path or drv
            cmd = f"cd {shlex.quote(wt)} && {shlex.quote(exe)}"
            return "", cmd, "terminal"

        return self._fallback_driver_deep_link(drv, diag), "", "deeplink"

    def _cached_ws_signals(self, workspace: Path) -> dict[str, Any]:
        """Cached (3s) per-problem score, difficulty & ESCAPE_LOCK map for Squad grouping & alerts."""
        key = str(workspace.expanduser().resolve())
        now = time.monotonic()
        cached = self._ws_signals_cache.get(key)
        if cached and (now - cached[0]) < 3.0:
            return cached[1]
        ws = Path(key)
        snap = _cfg.read_json(ws / "results" / "score-snapshot.json", {})
        scores: dict[str, dict[str, Any]] = {}
        escape_locked: list[str] = []
        if isinstance(snap, dict):
            for prob, row in snap.items():
                if not isinstance(row, dict):
                    continue
                cal = _cfg.read_json(ws / "results" / prob / "calibration.json", {})
                esc = bool(isinstance(cal, dict) and cal.get("escape_lock"))
                if esc:
                    escape_locked.append(prob)
                scores[prob] = {
                    "score": float(row.get("score") or 0.0),
                    "status": str(row.get("status") or ""),
                    "difficulty": int(_cfg.DEFAULT_DIFFICULTIES.get(prob, 2)),
                    "escape_locked": esc,
                }
        res = {"scores": scores, "escape_locked": escape_locked}
        self._ws_signals_cache[key] = (now, res)
        return res

    def get_harness_pool(self, workspace: Path) -> dict[str, Any]:
        doc = self._cached_doctor()
        active = str(doc.get("active_driver") or get_active_driver_kind()).lower()
        store = self._store(workspace)
        allow_claude = claude_workers_allowed()
        allow_same = same_harness_workers_allowed()
        eligible: list[dict[str, Any]] = []
        orchestrator_info: dict[str, Any] = {"kind": active, "display_name": active.upper(), "protocol": "", "gui_app_path": ""}
        for d in doc.get("diagnostics") or []:
            k = str(d.get("kind") or "").lower()
            if k == active:
                orchestrator_info = {
                    "kind": k,
                    "display_name": str(d.get("display_name") or k),
                    "protocol": str(d.get("protocol") or ""),
                    "gui_app_path": str(d.get("gui_app_path") or ""),
                    "installed": bool(d.get("installed")),
                    "auth_ok": bool(d.get("auth_ok")),
                }
                if not allow_same:
                    continue
            if k == CLAUDE_DRIVER and not allow_claude:
                continue  # policy: Claude workers need explicit admin opt-in
            if not availability.is_available(k):
                continue  # 4.4 P34: the user has not ticked this Harness
            eligible.append({
                "kind": k,
                "display_name": str(d.get("display_name") or k),
                "protocol": str(d.get("protocol") or ""),
                "gui_app_path": str(d.get("gui_app_path") or ""),
                "installed": bool(d.get("installed")),
                "auth_ok": bool(d.get("auth_ok")),
                "has_cli": bool(d.get("binary_path")),
                "detail": str(d.get("detail") or ""),
            })
        hot = self.build_hot_mesh(workspace)
        return {
            "ok": True,
            "workspace": str(workspace.expanduser().resolve()),
            "orchestrator": orchestrator_info,
            "disabled_self_driver": "" if allow_same else active,
            "eligible_external_drivers": eligible,
            "dispatch_policy": {
                "available_drivers": availability.available(),
                "prefer_native_subagents": not allow_same,
                "same_harness_workers_allowed": allow_same,
                "external_spawn_scope": "multi_or_same_harness" if allow_same else "admin_requested_multi_harness_only",
                "claude_workers_allowed": allow_claude,
            },
            "squads": hot["squads"],
            "strategic_alerts": hot["strategic_alerts"],
            "active_workers": store.list_agents(include_stopped=False),
            "all_workers": store.list_agents(include_stopped=True),
        }

    def spawn_agent(
        self,
        workspace: Path,
        *,
        driver: str = "",
        model: str = "",
        task: str,
        role_label: str = "worker",
        problem: str = "",
        collab_mode: str = "solo",
        axis: str = "",
        worktree_mode: str = "isolated",
        track: str = "",
        base_sha: str = "",
        seat: str = "",
        handover: str = "",
        _sprint: bool = False,
    ) -> dict[str, Any]:
        ws = workspace.expanduser().resolve()
        safe_role = re.sub(r"[^A-Za-z0-9._-]+", "-", (role_label or "worker").strip().lower()).strip("-")[:20] or "worker"
        if safe_role == "bench-reviewer":
            safe_role = "bench_reviewer"
        cfg = _cfg.ConfigRepository.load()
        raw_prob_title = problem.strip()
        if raw_prob_title:
            try:
                raw_prob_title, _, _ = resolve_problem_repo(ws, raw_prob_title)
            except Exception:
                pass
        is_minimal = availability.is_minimal_problem(raw_prob_title, cfg)
        lifecycle_mode = (
            POOLED_SESSION
            if is_minimal
            else worker_lifecycle(
                safe_role, reviewer_sleep_wake=bool(cfg.get("always_on", {}).get("reviewer_sleep_wake", True)) and bool(problem.strip()),
            )
        )
        raw_driver = str(driver or "").strip().lower()
        raw_model = str(model or "").strip()
        if raw_driver and raw_driver not in VALID_DRIVERS:
            raise ValueError(f"Unknown driver '{driver}'. Supported: {', '.join(VALID_DRIVERS)}")

        resolved_drv, resolved_model = resolve_role_target(
            safe_role,
            explicit_driver=raw_driver,
            explicit_model=raw_model,
            suspended=self.suspended_keys(ws),
            available_drivers=set(availability.available()),
        )
        drv_kind = raw_driver or resolved_drv
        if drv_kind not in VALID_DRIVERS:
            raise ValueError(f"Unknown driver '{driver}'. Supported: {', '.join(VALID_DRIVERS)}")
        active = get_active_driver_kind()
        orch_model = worker_model(active) or ""
        is_aux_role = safe_role in AUX_ROLES
        heterogeneous_aux = (
            is_aux_role
            and bool(resolved_model)
            and bool(orch_model)
            and resolved_model.strip().lower() != orch_model.strip().lower()
        )
        allow_same = same_harness_workers_allowed(cfg)
        if drv_kind == active and not _sprint and not heterogeneous_aux and not allow_same:
            raise ValueError(
                f"Self-dispatch blocked: '{drv_kind}' is the primary orchestrator. "
                "Enable agents.allow_same_harness_workers (`opsb driver same-harness --enable`), "
                "manage homogeneous subagents natively, or use Parhelion MCP for OTHER Harnesses "
                "(or a distinct cheap model for scout/bench_calibrator/knowledge)."
            )
        if drv_kind != CLAUDE_DRIVER and availability.refusal(drv_kind):
            raise ValueError(availability.refusal(drv_kind))  # 4.4 P34: only the user-ticked Harnesses
        if drv_kind == CLAUDE_DRIVER and not claude_workers_allowed():
            raise ValueError(
                "Claude workers are disabled by policy: prefer the orchestrator's own native "
                "subagents, and only dispatch Claude after an administrator enables it "
                "(`PARHELION_ALLOW_CLAUDE_WORKERS=1` or config allow_claude_workers=true)."
            )
        task = str(task or "").strip()
        if not task and lifecycle_mode != SLEEP_WAKE:
            raise ValueError("task prompt must be non-empty")

        if self.is_target_suspended(ws, drv_kind, resolved_model or ""):
            if _sprint:
                return {"ok": False, "blocked": True, "reason": "driver suspended"}
            # An explicit admin spawn confirms the provider has recovered.
            self.clear_driver_suspension(ws, drv_kind, resolved_model or "")

        store = self._store(ws)
        live_agents = store.list_agents(include_stopped=False, limit=-1)
        if self.max_workers is not None:
            live_count = len(live_agents)
            if live_count >= self.max_workers:
                raise RuntimeError(f"External worker limit reached ({live_count}/{self.max_workers}); stop an idle worker first.")
        if is_aux_role and lifecycle_mode != SLEEP_WAKE:
            agents_cfg = cfg.get("agents") if isinstance(cfg.get("agents"), dict) else {}
            raw_cap = agents_cfg.get("max_aux_workers", 4)
            try:
                max_aux = int(raw_cap) if raw_cap is not None else 4
            except (TypeError, ValueError):
                max_aux = 4
            if max_aux > 0:
                live_aux = sum(
                    1 for a in live_agents
                    if str(a.get("role_label") or "").lower() in AUX_ROLES
                    and str(a.get("lifecycle_mode") or "") != SLEEP_WAKE
                )
                if live_aux >= max_aux:
                    raise RuntimeError(
                        f"Auxiliary worker limit reached ({live_aux}/{max_aux}); stop an idle aux worker first."
                    )

        agent_id = f"{drv_kind[:3]}-{uuid.uuid4().hex[:6]}"
        mode = worktree_mode if worktree_mode in ("isolated", "readonly", "shared") else "isolated"
        if safe_role == "bench_reviewer":
            mode = "readonly"
        c_mode = collab_mode if collab_mode in ("orthogonal", "pipeline", "solo") else "solo"
        clean_axis = str(axis or "").strip()[:28]
        prob_title = problem.strip()
        if safe_role == "bench_reviewer" and not prob_title:
            raise ValueError("bench_reviewer requires an assigned problem")
        if prob_title:
            resolved_title, repo_dir, known = resolve_problem_repo(ws, prob_title)
            if safe_role == "bench_reviewer" and not known:
                raise ValueError(f"Unknown problem: {prob_title}")
            prob_title = resolved_title
            if mode == "isolated":
                wt = prepare_session_worktree(ws, resolved_title, track_name=track or f"{drv_kind}-{safe_role}-{agent_id[-4:]}",
                                              base_sha=base_sha)
                if _sprint and wt == repo_dir:
                    raise ValueError(f"Cannot isolate a sprint worker in {repo_dir}; check the repository HEAD")
            else:
                wt = repo_dir if repo_dir.is_dir() else ws
        else:
            wt = ws

        branch, sha7 = _git_branch_and_sha(wt)
        rec = store.create_agent({
            "agent_id": agent_id,
            "driver": drv_kind,
            "model": resolved_model or "",
            "role_label": safe_role,
            "problem": prob_title or ws.name,
            "collab_mode": c_mode,
            "axis": clean_axis,
            "seat": str(seat or clean_axis)[:28] if seat else "",
            "worktree": str(wt),
            "worktree_mode": mode,
            "branch": branch,
            "status": "sleeping" if lifecycle_mode == SLEEP_WAKE else "spawning",
            "lifecycle_mode": lifecycle_mode,
            "last_commit_sha": sha7,
        })
        if rec["agent_id"] != agent_id:
            return {"ok": rec["status"] != "error", "agent": rec, "reused": True}
        msg = store.append_message(agent_id, "orch_to_worker", "task", task, problem=prob_title or ws.name) if task else None
        if lifecycle_mode == SLEEP_WAKE:
            self.process_pending_inboxes(ws)
            self._notify()
            return {"ok": True, "agent": rec, "message": msg}
        worker_prompt = (
            f"{prob_title or ws.name} · {safe_role}\n{task}\n\n"
            "Use Parhelion for tests and candidate submissions. Use squad to share findings with teammates."
        )
        if is_minimal:
            if prob_title:
                worker_prompt = compose_minimal_worker_brief(
                    ws, prob_title, goal=task, worktree=wt, branch=branch, driver=drv_kind,
                )
            else:
                worker_prompt = (
                    f"{ws.name}\n{task}\n"
                    "Use `test` for NPU/CPU validation; when you have a breakthrough, report the SHA and evidence via `agent_report`."
                )
        elif safe_role in SEAT_CONTRACTS and (prob_title or safe_role == "knowledge"):
            worker_prompt = compose_seat_contract(ws, safe_role, problem=prob_title, worktree=wt, branch=branch,
                                                  goal=task)
        elif safe_role in BENCH_CALIBRATOR_ROLES and prob_title:
            worker_prompt = compose_bench_author_brief(ws, prob_title) + "\n\n" + task
            if safe_role == "bench_reviewer":
                worker_prompt += "\n\n" + REVIEWER_BRIEF
        elif prob_title:
            try:
                worker_prompt = compose_session_brief(ws, prob_title, goal=task, worktree=wt, branch=branch,
                                                      role=safe_role, agent_id=agent_id,
                                                      include_startup_pack=True, driver=drv_kind,
                                                      handover=handover)
            except Exception:
                pass
        if not is_minimal and handover and safe_role in SEAT_CONTRACTS:
            worker_prompt = worker_prompt + "\n\n" + str(handover).strip()
        log_path = resolve_session_logs_dir() / f"mesh-{agent_id}.jsonl"
        try:
            with self._lock:
                adapter = self._build_adapter(
                    ws, wt, drv_kind, agent_id, log_path,
                    model=resolved_model, worktree_mode=mode, role_label=safe_role,
                )
                runner = self._make_runner(ws, agent_id, store, adapter)
                self._runners[agent_id] = runner
        except Exception as exc:
            store.update_agent(agent_id, status="error", error=str(exc)[:600])
            raise
        runner.enqueue(worker_prompt)
        self._notify()
        return {"ok": True, "agent": rec, "message": msg}

    def send_message(self, workspace: Path, agent_id: str, message: str, *, delivery: str = "queue") -> dict[str, Any]:
        ws = workspace.expanduser().resolve()
        store = self._store(ws)
        rec = store.get_agent(agent_id)
        if rec is None:
            raise KeyError(f"Unknown agent_id: {agent_id}")
        if rec["status"] == "stopped":
            raise RuntimeError(f"Agent '{agent_id}' is stopped; spawn a new worker instead.")
        kind = "interrupt" if delivery == "interrupt" else "followup"
        msg = store.append_message(agent_id, "orch_to_worker", kind, message.strip())
        wake = self._enqueue_to_worker(ws, rec, message.strip(), interrupt=delivery == "interrupt", explicit=True)
        self._notify()
        out = {"ok": True, "agent_id": agent_id, "delivery": kind, "message": msg, "woken": bool(wake.get("ok"))}
        if not wake.get("ok"):
            out["reason"] = wake.get("reason", "")
        return out

    def _enqueue_to_worker(self, ws, rec, message, *, interrupt=False, squad=False, explicit=False,
                           spawn_runner=True, inbox_event="FOLLOWUP", event_key=None) -> dict[str, Any]:
        """Wake a worker with `message`. Never wakes stopped seats or seats of a suspended driver.

        Error seats are skipped unless an explicit orchestrator follow-up resumes them.
        Callers record the bus message themselves; a refusal only means nobody is woken.
        """
        store = self._store(ws)
        agent_id = rec["agent_id"]
        if self.is_target_suspended(ws, rec.get("driver") or "", rec.get("model") or ""):
            return {"ok": False, "reason": "driver suspended"}
        if rec.get("lifecycle_mode") == SLEEP_WAKE:
            # Directed follow-ups must reach the named seat even if another reviewer owns the board inbox.
            key = f"reviewer-seat:{agent_id}"
            with self._lock:
                current = store.get_agent(agent_id)
                if not current or current["status"] == "stopped":
                    return {"ok": False, "reason": "worker stopped"}
                if current["status"] == "error":
                    if not explicit:
                        return {"ok": False, "reason": "worker error"}
                    store.update_agent(agent_id, status="sleeping", error="")
                inbox_runtime.enqueue_event(store, key, inbox_event, {"body": message, "agent_id": agent_id},
                                            dedup_key=event_key)
                wake = next((job for (root, _), job in self._inbox_wakes.items()
                             if root == store.workspace and job.agent_id == agent_id), None) if interrupt else None
            if wake:
                with wake.adapter_lock:
                    if wake.adapter is not None:
                        wake.adapter.interrupt()
            self.process_pending_inboxes(ws)
            return {"ok": True}
        with self._lock:
            old = self._runners.get(agent_id)
        if explicit and rec["status"] == "error" and old and spawn_runner:
            old.stop()
        with self._lock:
            rec = store.get_agent(agent_id)
            if not rec or rec["status"] == "stopped":
                return {"ok": False, "reason": "worker stopped"}
            if rec["status"] == "error" and not explicit:
                return {"ok": False, "reason": "worker error"}
            runner = self._runners.get(agent_id)
            if runner is None or not runner._thread.is_alive():
                if not spawn_runner:
                    return {"ok": False, "reason": "worker runtime not attached"}
                log_path = resolve_session_logs_dir() / f"mesh-{agent_id}.jsonl"
                adapter = self._build_adapter(
                    ws, Path(rec["worktree"] or ws), rec["driver"], agent_id, log_path,
                    model=str(rec.get("model") or "") or None,
                    worktree_mode=str(rec.get("worktree_mode") or "isolated"),
                    role_label=str(rec.get("role_label") or "worker"),
                )
                adapter.native_session_id = str(rec.get("native_session_id") or "")
                adapter.resume_brief = lambda ws=ws, rec=dict(rec): self._resume_brief(ws, rec)
                runner = self._make_runner(ws, agent_id, store, adapter, resume=True)
                self._runners[agent_id] = runner
        if interrupt:
            runner.interrupt()
        runner.enqueue(message, squad=squad)
        return {"ok": True}

    def _resume_brief(self, ws: Path, rec: dict[str, Any]) -> str:
        """The seat brief again, for a resumed seat whose driver could not reload its conversation."""
        store = self._store(ws)
        agent_id = rec["agent_id"]
        tasks = [m for m in store.list_messages(agent_id=agent_id, direction="orch_to_worker", limit=20)
                 if m.get("kind") == "task"]
        task = str(tasks[0]["body"] if tasks else "").strip()
        role, problem = str(rec.get("role_label") or "worker"), str(rec.get("problem") or "")
        wt = Path(rec.get("worktree") or ws)
        branch = str(rec.get("branch") or "")
        if availability.is_minimal_problem(problem):
            brief = (
                compose_minimal_worker_brief(ws, problem, goal=task, worktree=wt, branch=branch, driver=str(rec.get("driver") or ""))
                if problem else task
            )
            return "Previous session restarted; check `git log` in your worktree and continue.\n\n" + brief
        if role in SEAT_CONTRACTS:
            brief = compose_seat_contract(ws, role, problem=problem, worktree=wt, branch=branch, goal=task)
        elif role in BENCH_CALIBRATOR_ROLES:
            brief = compose_bench_author_brief(ws, problem) + "\n\n" + task
            if role == "bench_reviewer":
                brief += "\n\n" + REVIEWER_BRIEF
        else:
            brief = compose_session_brief(ws, problem, goal=task, worktree=wt, branch=branch, role=role,
                                          agent_id=agent_id, include_startup_pack=True, driver=str(rec.get("driver") or ""))
        return ("Your previous conversation ended (platform restart) and could not be reloaded, so this is "
                "your seat brief again. Your worktree, branch, ledger and inbox are unchanged: read git log, "
                "your ledger and agent_inbox before you continue.\n\n" + brief)

    @staticmethod
    def _squad_targets(mates: dict[str, dict[str, Any]], recipient: str) -> list[str]:
        """Resolve agent_id, `all`, or an axis / role_label / sprint-<axis> name (case-insensitive)."""
        key = recipient.strip()
        if key in mates:
            return [key]
        low = key.lower()
        if low == "all" and mates:
            return list(mates)
        hits = []
        if low and low != "all":
            for aid, mate in mates.items():
                axis = str(mate.get("axis") or "").lower()
                names = {axis, str(mate.get("role_label") or "").lower(), ("sprint-" + axis) if axis else ""}
                if low in names - {""}:
                    hits.append(aid)
        if len(hits) == 1:
            return hits
        roster = ", ".join(f"{aid}:{m.get('axis') or '-'}:{m.get('role_label') or '-'}" for aid, m in mates.items())
        problem = "matches several teammates" if hits else "matches no active teammate"
        raise ValueError(f"Recipient '{key}' {problem}. Teammates (agent_id:axis:role_label): {roster or 'none'}")

    def squad(self, ws, sender, *, recipient="", to="", message="", request_id="", claim="", refs=None,
              evidence=None, ask=""):
        """List teammates, or queue one peer envelope per target (4.2 F; ``to`` is ``recipient``).

        5.0.5: for problem-seated workers, ``recipient="all"`` (or ``to="all"``) delivers ONLY to
        running teammates on the same problem (excluding the sender). Workspace-wide ``all`` fan-out
        is reserved for the orchestrator and unseated workspace-level roles (e.g. ``knowledge`` with
        no bound problem). A worker seat is limited to one broadcast per ``peer.broadcast_window``;
        the orchestrator (no seat of its own) is never limited. The evidence class decides the
        ``待验证`` mark the recipient reads.
        """
        ws = Path(ws).expanduser().resolve()
        recipient = recipient or to
        store = self._store(ws)
        me = store.get_agent(sender)
        me_problem = str((me or {}).get("problem") or "").strip()
        seated = bool(me and me_problem and me_problem != ws.name)
        if me and me["status"] in ("stopped", "error"):
            raise ValueError("An active problem worker is required")
        role = str((me or {}).get("role_label") or ("worker" if seated else "orchestrator")).strip().lower()
        running = {a["agent_id"]: a for a in store.list_agents(include_stopped=False, limit=-1)
                   if a["agent_id"] != sender}
        mates = {aid: a for aid, a in running.items()
                 if seated and a.get("problem") == me_problem}
        if not recipient and not any(str(v or "").strip() for v in (message, claim, evidence, ask)) \
                and not refs:
            return {"ok": True, "problem": me_problem if seated else "", "role": role, "peers": [
                {k: a[k] for k in ("agent_id", "role_label", "axis", "driver", "status", "problem")}
                for a in (mates if seated else running).values()]}
        if len(request_id) > 128:
            raise ValueError("request_id is limited to 128 characters")
        is_all = recipient.strip().lower() == "all" and "all" not in mates
        if is_all:
            targets = list(mates) if seated else list(running)
            gate = peer.broadcast_gate(ws, sender, role=role, evidence=evidence)
            if not gate["allowed"]:
                scope_label = f"{me_problem} squad" if seated else "workspace"
                return {"ok": False, "broadcast": True, "limited": True, "delivered": False,
                        "reason": (f"a {role} seat sends at most one {scope_label} broadcast per "
                                   f"{gate['window_sec'] // 60} minutes; retry in "
                                   f"{int(gate['retry_after_sec'])}s or send to named seats"),
                        "retry_after_sec": gate["retry_after_sec"], "recipients": []}
            if not targets:
                empty_reason = (f"no other running seat for {me_problem}" if seated
                                else "no other running seat in this workspace")
                return {"ok": False, "broadcast": True, "limited": False, "delivered": False,
                        "reason": empty_reason, "recipients": []}
        else:
            targets = self._squad_targets(mates if seated else running, recipient)
        out = peer.send(workspace=ws, sender=sender, problem=me_problem if seated else "",
                        targets=targets,
                        broadcast=is_all, request_id=request_id, claim=claim, message=message, refs=refs,
                        evidence=evidence, ask=ask, flush=lambda target: self._peer_poke(ws, target),
                        problems={aid: str(a.get("problem") or "") for aid, a in running.items()})
        if is_all and out.get("queued"):
            peer.note_broadcast(ws, sender)
        if out.get("queued"):
            self._notify()
        return out

    # ---- 4.2 F: merged peer delivery -----------------------------------------------------
    def _flush_peer(self, ws: Path, agent_id: str) -> int:
        """Deliver a recipient's queued peer envelopes as ONE bus row and ONE wake."""
        if self._peer_stopped.is_set():
            return 0
        ws = Path(ws).expanduser().resolve()
        store = self._store(ws)
        rec = store.get_agent(agent_id)
        if rec is None:
            return 0
        items = peer.take_pending(ws, agent_id)
        if not items:
            return 0
        items = peer.strip_repeats(items, peer.recent_bodies(ws, agent_id))
        body = peer.batch_body(items)
        # 4.3 P27: the row carries the batch's weakest evidence class so the collaboration page can
        # mark an unverified batch exactly like the recipient's body does.
        batch_class = _evidence.weakest([item.get("evidence") for item in items])
        msg = store.append_message(agent_id, "squad_to_worker", "peer", body,
                                   problem=str(rec.get("problem") or ""),
                                   event_key=f"peer-batch:{agent_id}:{items[0]['msg_id']}",
                                   evidence_class=batch_class)
        if msg:
            peer.remember_quotes(ws, agent_id, items)
            self._enqueue_to_worker(ws, rec, body, squad=True)
        self._notify()
        return len(items)

    def _peer_poke(self, ws: Path, agent_id: str) -> None:
        """Flush now when the worker is between turns; a busy worker's runner flushes the batch."""
        with self._lock:
            runner = self._runners.get(agent_id)
        if runner is not None and runner.busy:
            return
        with self._lock:
            old = self._peer_timers.get(agent_id)
            if old is not None and old.is_alive():
                return
            timer = threading.Timer(max(0.0, PEER_COALESCE_SEC), self._peer_timeout, args=(ws, agent_id))
            timer.daemon = True
            self._peer_timers[agent_id] = timer
            timer.start()

    def _peer_timeout(self, ws: Path, agent_id: str) -> None:
        with self._lock:
            self._peer_timers.pop(agent_id, None)
        try:
            self._flush_peer(ws, agent_id)
        except Exception:
            pass

    def wait_events(
        self,
        workspace: Path,
        *,
        since_seq: int = 0,
        agent_ids: list[str] | None = None,
        problem: str | None = None,
        strategic_only: bool = True,
        timeout_sec: float = DEFAULT_WAIT_SEC,
    ) -> dict[str, Any]:
        ws = workspace.expanduser().resolve()
        store = self._store(ws)
        cap_timeout = max(0.5, min(MAX_WAIT_SEC, float(timeout_sec)))
        id_set = {str(x) for x in (agent_ids or []) if str(x).strip()}
        deadline = time.monotonic() + cap_timeout

        def _collect() -> list[dict[str, Any]]:
            return store.list_messages(
                problem=problem or None,
                since_seq=since_seq,
                strategic_only=strategic_only,
                recipients=id_set,
                for_orchestrator=True,
                limit=40,
            )

        if self.hub_enabled:
            # Daemon: sleep on the hub until a matching inbox event, then read through list_messages.
            hub = self.event_hub(ws)
            pred = inbox_predicate(id_set, problem, strategic_only)
            after = hub.n
            matched = _collect()
            while not matched:
                rem = deadline - time.monotonic()
                if rem <= 0 or not hub.wait_until(pred, rem, since_n=after):
                    break
                after = hub.n
                matched = _collect()
        else:
            with self._cond:
                matched = _collect()
                while not matched:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        break
                    self._cond.wait(timeout=min(rem, 1.0))
                    matched = _collect()

        agents = store.list_agents(include_stopped=True)
        if id_set:
            agents = [a for a in agents if a["agent_id"] in id_set]
        if problem:
            agents = [a for a in agents if str(a.get("problem") or "").lower() == problem.lower()]
        # After a bus reset the old cursor is past the counter; resume from the top, not from it.
        next_seq = max([store.resolve_cursor(since_seq), *[int(m["seq"]) for m in matched]])
        squad_map: dict[str, list[str]] = {}
        for a in agents:
            p = str(a.get("problem") or ws.name)
            st_tag = f"{a['driver'][:3]}:{a['status']}"
            if int(a.get("no_gain_streak") or 0) >= STAGNATION_STREAK_THRESHOLD:
                st_tag += f"(stag:{a['no_gain_streak']})"
            squad_map.setdefault(p, []).append(st_tag)
        return {
            "ok": True,
            "timed_out": len(matched) == 0,
            "next_seq": next_seq,
            "strategic_only": strategic_only,
            "messages": matched,
            "squad_digest": [f"{p}: {', '.join(tags)}" for p, tags in sorted(squad_map.items())],
            "agents": [
                {
                    "agent_id": a["agent_id"], "driver": a["driver"], "role_label": a["role_label"],
                    "status": a["status"], "problem": a["problem"], "collab_mode": a.get("collab_mode", "solo"),
                    "axis": a.get("axis", ""), "turn_count": a["turn_count"],
                    "no_gain_streak": int(a.get("no_gain_streak") or 0),
                    "unread_for_orch": a["unread_for_orch"], "last_tool": a["last_tool"],
                    "last_commit_sha": a["last_commit_sha"],
                }
                for a in agents
            ],
        }

    def read_messages(
        self,
        workspace: Path,
        *,
        agent_id: str | None = None,
        problem: str | None = None,
        since_seq: int = 0,
        limit: int = 60,
        ack: bool = True,
        include_squad: bool = True,
    ) -> dict[str, Any]:
        ws = workspace.expanduser().resolve()
        store = self._store(ws)
        msgs = store.list_messages(agent_id=agent_id, problem=problem, since_seq=since_seq, limit=limit,
                                   include_squad=include_squad)
        if ack and agent_id and msgs:
            store.ack_messages(agent_id, max(int(m["seq"]) for m in msgs), reader="orch")
            self._notify()
        agent = store.get_agent(agent_id) if agent_id else None
        diff_stat = (
            _git_diff_stat(Path(agent["worktree"]))
            if (agent and agent.get("worktree") and agent.get("worktree_mode") != "readonly")
            else ""
        )
        return {
            "ok": True,
            "agent": agent,
            "problem": problem or (agent.get("problem") if agent else ""),
            "diff_stat": diff_stat,
            "latest_seq": store.latest_seq(),
            "cursor_reset": bool(since_seq) and store.resolve_cursor(since_seq) == 0,
            "messages": msgs,
        }

    def worker_report(
        self,
        workspace: Path,
        agent_id: str,
        *,
        kind: str = "progress",
        summary: str,
        no_gain_streak: int | None = None,
        artifacts: list[str] | None = None,
    ) -> dict[str, Any]:
        ws = workspace.expanduser().resolve()
        store = self._store(ws)
        rec = store.get_agent(agent_id)
        if rec is None:
            raise KeyError(f"Unknown worker agent_id: {agent_id}")
        valid_kinds = ("progress", "breakthrough", "stagnation", "escape_zero", "question", "result", "error")
        norm_kind = kind if kind in valid_kinds else "progress"
        with self._lock:
            runner = self._runners.get(agent_id)
        if norm_kind in ("result", "breakthrough", "stagnation", "escape_zero"):
            if runner is not None:
                runner._stage_result = summary.strip()[-4000:]  # the end holds the conclusions
                runner.note_boundary("stage_boundary")
        streak = int(rec.get("no_gain_streak") or 0)
        # Judged receipt analysis owns these automatic alerts. Workers can always
        # raise an explicit question when a decision is needed.
        if norm_kind in ("stagnation", "breakthrough", "escape_zero"):
            norm_kind = "progress"
        priority = "strategic" if norm_kind in STRATEGIC_KINDS else "normal"
        _, sha7 = _git_branch_and_sha(Path(rec["worktree"])) if rec.get("worktree") else ("", "")
        if norm_kind == "question":
            store.update_agent(agent_id, status="waiting_input")
        local = rec["role_label"] in BENCH_CALIBRATOR_ROLES or bool(runner and runner.squad_turn)
        problem = str(rec.get("problem") or "")
        body, attachment, ledger_id = summary.strip(), "", ""
        if norm_kind == "result" and body:
            # 4.2 F: the whole stage result lands on disk; the bus keeps a claim plus that path.
            item = peer.result_envelope(ws, agent_id=agent_id, text=body, problem=problem)
            body, attachment = peer.result_body(item), item["full"]
            ledger_id = peer.result_decision(ws, agent_id=agent_id, problem=problem, item=item, sha=sha7)
        elif len(body) > 4000:
            body = body[:4000]
        msg = store.append_message(
            agent_id, "squad_note" if local and priority == "normal" else "worker_to_orch", norm_kind, body,
            artifacts=artifacts, commit_sha=sha7, priority=priority, problem=problem,
        )
        self._notify()
        out = {"ok": True, "seq": msg["seq"], "agent_id": agent_id, "kind": norm_kind, "priority": priority,
               "no_gain_streak": streak}
        if attachment:
            out.update({"attachment": attachment, "ledger_id": ledger_id})
        return out

    def post_admin_directive(
        self,
        workspace: Path,
        body: str,
        *,
        problem: str = "",
        broadcast_workers: bool = False,
    ) -> dict[str, Any]:
        ws = workspace.expanduser().resolve()
        text = str(body or "").strip()
        if not text:
            raise ValueError("directive body must be non-empty")
        store = self._store(ws)
        msg = store.append_message(
            "admin", "system", "directive", text[:4000], priority="strategic", problem=problem.strip()
        )
        dispatched: list[str] = []
        if broadcast_workers:
            for a in store.list_agents(include_stopped=False):
                if problem and str(a.get("problem") or "").lower() != problem.lower():
                    continue
                try:
                    self.send_message(ws, a["agent_id"], f"[Admin Directive] {text}", delivery="queue")
                    dispatched.append(a["agent_id"])
                except Exception:
                    pass
        self._notify()
        return {"ok": True, "message": msg, "dispatched_workers": dispatched}

    def worker_inbox(self, workspace: Path, agent_id: str, *, since_seq: int = 0, ack_seq: int | None = None) -> dict[str, Any]:
        ws = workspace.expanduser().resolve()
        store = self._store(ws)
        if ack_seq is not None:
            store.ack_messages(agent_id, int(ack_seq), reader="worker")
        msgs = store.list_messages(agent_id=agent_id, since_seq=since_seq, worker_inbox=True, limit=30)
        return {"ok": True, "agent_id": agent_id, "messages": msgs, "latest_seq": store.latest_seq(),
                "cursor_reset": bool(since_seq) and store.resolve_cursor(since_seq) == 0}

    def stop_agent(self, workspace: Path, agent_id: str, *, cleanup_worktree: bool = False) -> dict[str, Any]:
        ws = workspace.expanduser().resolve()
        store = self._store(ws)
        rec = store.get_agent(agent_id)
        if rec is None:
            raise KeyError(f"Unknown agent_id: {agent_id}")
        with self._lock:
            runner = self._runners.get(agent_id)
            wakes = [wake for (root, _), wake in self._inbox_wakes.items()
                     if root == ws and wake.agent_id == agent_id]
            for wake in wakes:
                wake.cancel.set()
        if runner is not None:
            runner.stop()
        for wake in wakes:
            wake.stop_adapter()
            wake.thread.join(timeout=10)
        with self._lock, claim_runner(store.db_path.parent, agent_id):
            if not runner or rec.get("pid"):
                reap_groups(agent_id, owned_groups({agent_id}).get(agent_id, set()))
            updated = store.update_agent(agent_id, status="stopped", pid=None, pgid=None, last_tool="")
        removed_wt = False
        if cleanup_worktree and rec.get("worktree_mode") == "isolated" and rec.get("worktree"):
            wt_p = Path(rec["worktree"])
            if wt_p.is_dir() and ".worktrees" in wt_p.parts:
                try:
                    repo_root = wt_p.parent.parent
                    subprocess.run(["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt_p)], check=False, timeout=10)
                    removed_wt = not wt_p.exists()
                except Exception:
                    pass
        store.append_message(agent_id, "system", "lifecycle", f"Agent {agent_id} stopped.")
        self._notify()
        return {"ok": True, "agent": updated, "worktree_removed": removed_wt}

    def cleanup_stopped(self, workspace: Path, agent_id: str | None = None) -> dict[str, Any]:
        removed = self._store(workspace).cleanup_stopped(agent_id)
        self._notify()
        return {"ok": True, "removed": removed}

    def stop_all(self) -> None:
        self._peer_stopped.set()
        with self._lock:
            runners = list(self._runners.values())
            self._runners.clear()
            hubs = list(self._hubs.values())
            self._hubs.clear()
            timers = list(self._peer_timers.values())
            self._peer_timers.clear()
            wakes = list(self._inbox_wakes.values())
            for wake in wakes:
                wake.cancel.set()
        for timer in timers:
            timer.cancel()
        for hub in hubs:
            hub.stop()
        for wake in wakes:
            try:
                wake.stop_adapter()
                wake.thread.join(timeout=10)
            except Exception:
                _LOG.exception("Could not stop inbox wake for %s", wake.agent_id)
        # A daemon shutdown is not an administrator stopping the seat: `stopped` refuses follow-ups and
        # blocks sprint_start, so a restart used to end every worker of a running sprint (4.3 run 2).
        # The seat stays resumable, as after a crash (`recover_workers`).
        # 4.4.6: read the status before stopping. Stopping a runner mid-turn makes its loop write `stopped`
        # itself, and the old check (after the stop) then left every live seat stopped; only a seat the
        # administrator had already stopped stays stopped.
        for r in runners:
            try:
                before = (r.store.get_agent(r.agent_id) or {}).get("status")
            except Exception:
                before = None
            try:
                r.stop()
            except Exception:
                pass
            try:
                if before and before != "stopped":
                    r.store.update_agent(r.agent_id, status="error", pid=None, pgid=None, error=DAEMON_STOPPED)
            except Exception:
                pass

    def build_hot_mesh(self, workspace: Path) -> dict[str, Any]:
        ws = workspace.expanduser().resolve()
        doc = self._cached_doctor()
        active = str(doc.get("active_driver") or get_active_driver_kind()).lower()
        store = self._store(ws)
        from .seat_plan import sprint_seats
        all_workers = store.list_agents(limit=-1)
        seat_agent_ids = {w["agent_id"] for w in sprint_seats(all_workers).values()}
        stopped_by_problem: dict[str, list[dict[str, Any]]] = {}
        for w in all_workers:
            if w["status"] == "stopped" and w["agent_id"] in seat_agent_ids:
                stopped_by_problem.setdefault(str(w.get("problem") or ""), []).append(w)
        kept_stopped_ids = set()
        for stopped in stopped_by_problem.values():
            stopped.sort(key=lambda w: (str(w.get("updated_at") or ""), str(w.get("created_at") or ""),
                                        str(w.get("agent_id") or "")), reverse=True)
            kept_stopped_ids.update(w["agent_id"] for w in stopped[:MAX_STOPPED_SEATS_PER_PROBLEM])
        workers = [w for w in all_workers if w["status"] != "stopped" or w["agent_id"] in kept_stopped_ids]
        now = time.time()
        diag_by_kind = {str(d.get("kind") or "").lower(): d for d in (doc.get("diagnostics") or [])}
        orch_diag = diag_by_kind.get(active, {})
        ws_sig = self._cached_ws_signals(ws)
        scores_map = ws_sig.get("scores") or {}

        allow_claude = claude_workers_allowed()
        allow_same = same_harness_workers_allowed()
        ready_drivers = [
            {
                "kind": str(d.get("kind") or "").lower(),
                "display_name": str(d.get("display_name") or ""),
                "protocol": str(d.get("protocol") or ""),
                "gui_app_path": str(d.get("gui_app_path") or ""),
                "installed": bool(d.get("installed")),
                "auth_ok": bool(d.get("auth_ok")),
                "has_cli": bool(d.get("binary_path")),
            }
            for d in (doc.get("diagnostics") or [])
            if (str(d.get("kind") or "").lower() != active or allow_same)
            and not (str(d.get("kind") or "").lower() == CLAUDE_DRIVER and not allow_claude)
            and availability.is_available(str(d.get("kind") or "").lower())
        ]
        orch_session, native_subs = self._observed_driver_sessions(ws, active)
        orch_deep_link = str(orch_session.get("deep_link") or "") or self._fallback_driver_deep_link(active, orch_diag)
        orch_title = str(orch_session.get("brief_preview") or ws.name)[:64]
        for sub in native_subs:
            if not sub.get("deep_link"):
                sub["deep_link"] = orch_deep_link
        active_w_count = sum(1 for w in workers if w.get("status") not in ("stopped", "error"))
        # Cache hit/miss fields are optional: served from a background-refreshed cache, never parsed here.
        orch_usage_target = orchestrator_target(orch_session, active)
        usage_targets = [worker_target(w["agent_id"], str(w["driver"]).lower(), stopped=w.get("status") == "stopped")
                         for w in workers if w["lifecycle_mode"] != SLEEP_WAKE]
        usage_fields = self._usage_monitor.fields(ws, usage_targets + ([orch_usage_target] if orch_usage_target else []))

        guidance = guidance_monitor.hot_fields(ws)  # 4.4 P30/P32: stuck class and active guide card

        # Group workers into Problem Squads + collect 4 Strategic Alerts
        squad_groups: dict[str, list[dict[str, Any]]] = {}
        strategic_alerts: list[dict[str, Any]] = []
        for prob in ws_sig.get("escape_locked") or []:
            strategic_alerts.append({
                "id": f"esc-{prob}", "kind": "escape_zero", "problem": prob,
                "agent_id": "", "label": f"{prob} ESCAPE_LOCK",
            })

        worker_rows: list[dict[str, Any]] = []
        for w in workers:
            drv = str(w["driver"]).lower()
            w_diag = diag_by_kind.get(drv) or {}
            w_dl, w_resume_cmd, w_jump_mode = self._build_worker_jump(ws, w, w_diag, orch_deep_link=orch_deep_link)
            prob = str(w.get("problem") or ws.name)
            streak = int(w.get("no_gain_streak") or 0)
            if streak >= STAGNATION_STREAK_THRESHOLD and w.get("status") not in ("stopped",):
                strategic_alerts.append({
                    "id": f"stag-{w['agent_id']}", "kind": "stagnation", "problem": prob,
                    "agent_id": w["agent_id"], "label": f"{prob} · {w['role_label']} ({streak}/6)",
                })
            row = {
                "agent_id": w["agent_id"],
                "driver": drv,
                "model": str(w.get("model") or ""),
                "gui_app_path": str(w_diag.get("gui_app_path") or ""),
                "native_session_id": str(w.get("native_session_id") or ""),
                "deep_link": w_dl,
                "resume_command": w_resume_cmd,
                "jump_mode": w_jump_mode,
                "role_label": w["role_label"],
                "status": w["status"],
                "lifecycle_mode": w["lifecycle_mode"],
                "problem": prob,
                "collab_mode": str(w.get("collab_mode") or "solo"),
                "axis": str(w.get("axis") or ""),
                "worktree": w["worktree"],
                "worktree_mode": w["worktree_mode"],
                "branch": w["branch"],
                "turn_count": int(w.get("turn_count") or 0),
                "no_gain_streak": streak,
                "unread_count": int(w.get("unread_for_orch") or 0),
                "last_tool": w.get("last_tool") or "",
                "last_summary": w.get("last_summary") or "",
                "context_percent": w.get("context_percent"),
                "last_commit_sha": w.get("last_commit_sha") or "",
                "error": w.get("error") or "",
                "elapsed_sec": max(0, int(now - float(w.get("last_active_epoch") or now))),
                "last_msg_epoch": float(w.get("last_msg_epoch") or 0.0),
                "last_msg_dir": w.get("last_msg_dir") or "",
                "boundary_flags": worker_boundary.flags_of(w),
                **usage_fields.get(w["agent_id"], {}),
                **guidance.get(w["agent_id"], {}),
            }
            worker_rows.append(row)
            squad_groups.setdefault(prob, []).append(row)

        pulses = store.recent_pulses(window_sec=12.0, limit=16)
        for p in pulses:
            if p["kind"] in ("breakthrough", "directive", "stagnation"):
                strategic_alerts.append({
                    "id": f"msg-{p['seq']}", "kind": p["kind"], "problem": p.get("problem") or "",
                    "agent_id": p["agent_id"], "label": p["preview"][:40],
                })

        squads: list[dict[str, Any]] = []
        for prob, items in squad_groups.items():
            s_info = scores_map.get(prob) or {}
            modes = {i["collab_mode"] for i in items}
            squad_mode = "orthogonal" if "orthogonal" in modes else ("pipeline" if "pipeline" in modes else ("orthogonal" if len(items) > 1 else "solo"))
            squads.append({
                "problem": prob,
                "difficulty": int(s_info.get("difficulty") or _cfg.DEFAULT_DIFFICULTIES.get(prob, 2)),
                "current_score": float(s_info.get("score") or 0.0),
                "collab_mode": squad_mode,
                "escape_locked": bool(s_info.get("escape_locked", False)),
                "worker_ids": [i["agent_id"] for i in items],
                "active_count": sum(1 for i in items if i["status"] not in ("stopped", "error")),
                "stagnated_count": sum(1 for i in items if i["no_gain_streak"] >= STAGNATION_STREAK_THRESHOLD),
            })
        squads.sort(key=lambda s: (-int(s["escape_locked"]), -s["difficulty"], -s["active_count"], s["problem"]))

        with closing(store._connect()) as conn:
            counts = conn.execute("""SELECT
                (SELECT COUNT(*) FROM outbox_events WHERE acknowledged_at = '') AS outbox_unacked_count,
                (SELECT COUNT(*) FROM pending_approvals WHERE status = 'pending') AS pending_approvals_count
            """).fetchone()
        return {
            "orchestrator": {
                "driver": active,
                "display_name": str(orch_diag.get("display_name") or active.upper()),
                "protocol": str(orch_diag.get("protocol") or ""),
                "gui_app_path": str(orch_diag.get("gui_app_path") or ""),
                "deep_link": orch_deep_link,
                "session_title": orch_title,
                "workspace_name": ws.name,
                "active_workers": active_w_count,
                "native_subagents": len(native_subs),
                "squad_count": len(squads),
                "status": "active" if (active_w_count > 0 or any(n["status"] == "running" for n in native_subs)) else "standby",
                **(usage_fields.get(orch_usage_target["key"], {}) if orch_usage_target else {}),
            },
            "ready_drivers": ready_drivers,
            "native_subagents": native_subs,
            "squads": squads,
            "strategic_alerts": strategic_alerts[:12],
            "workers": worker_rows,
            "external_workers": worker_rows,
            "concurrency_pool": self.concurrency_pool.snapshot(),
            **dict(counts),
            "pulses": pulses,
            "suspensions": self.suspension_rows(ws, all_workers),
            "latest_seq": store.latest_seq(),
            "board_latest_seq": store.latest_board_seq(),
            "ts": now,
        }
