"""Always-On storage, leases, timer delivery, and provider backpressure."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import sys
import threading
import time
from types import SimpleNamespace

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from opsb_core.agents import inbox_runtime as inbox, outbox
from opsb_core.agents.bus_store import AgentBusStore
from opsb_core.agents.concurrency_pool import (
    LLMConcurrencyPool,
    P0_CRITICAL,
    P1_REVIEWER,
    P2_ARCHITECT,
    P3_DREAMER,
)


@pytest.fixture
def store(tmp_path):
    return AgentBusStore(tmp_path)


def _race_stores(store, operation):
    barrier = threading.Barrier(2, timeout=5)

    def run(connection_store, index):
        barrier.wait()
        return operation(connection_store, index)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(run, connection_store, index)
            for index, connection_store in enumerate((store, AgentBusStore(store.workspace)))
        ]
        return [future.result(timeout=5) for future in futures]


def test_runtime_migrates_existing_bus_and_persists_lifecycle_mode(store):
    store.create_agent({"agent_id": "old", "driver": "codex"})
    store.append_message("old", "orch_to_worker", "task", "original")
    store.append_board_message(
        scope="Op", author_id="old", author_role="worker", tag="PROGRESS", body="board", targets=("old",),
    )
    with closing(store._connect()) as conn, conn:
        conn.execute("ALTER TABLE agents DROP COLUMN lifecycle_mode")
        for table in ("event_inbox", "timers", "outbox_events", "pending_approvals"):
            conn.execute(f"DROP TABLE {table}")

    migrated = AgentBusStore(store.workspace)
    assert migrated.get_agent("old")["lifecycle_mode"] == "pooled_session"
    assert migrated.list_messages(agent_id="old")[0]["body"] == "original"
    assert migrated.list_board_messages()[0]["body"] == "board"
    assert migrated.get_board_cursor("old")["pending_wake_seq"] == 1
    record = migrated.create_agent({"agent_id": "new", "driver": "codex", "lifecycle_mode": "sleep_wake"})
    assert record["lifecycle_mode"] == "sleep_wake"
    reopened = AgentBusStore(store.workspace)
    assert reopened.get_agent("new")["lifecycle_mode"] == "sleep_wake"
    assert reopened.update_agent("new", lifecycle_mode="pooled_session")["lifecycle_mode"] == "pooled_session"
    with closing(reopened._connect()) as conn:
        indexes = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {
        "idx_event_inbox_key_status", "idx_event_inbox_dedup", "idx_timers_status_fire", "idx_timers_dedup",
        "idx_outbox_ack_seq", "idx_outbox_dedup", "idx_approvals_status",
    } <= indexes


def test_inbox_dedup_coalescing_and_transitions(store):
    reviewer = inbox.reviewer_inbox_key("Op")
    dreamer = inbox.dreamer_inbox_key("Op")
    assert (reviewer, dreamer) == ("reviewer:Op", "dreamer:Op")
    first = inbox.enqueue_event(store, reviewer, "RECEIPT", {"detail": "逐例"}, dedup_key="receipt:1")
    assert inbox.enqueue_event(store, reviewer, "ESCAPE", dedup_key="receipt:1") == {
        **first, "deduplicated": True,
    }
    second = inbox.enqueue_event(store, reviewer, "ESCAPE")
    third = inbox.enqueue_event(store, reviewer, "BRIEF")
    inbox.enqueue_event(store, dreamer, "DREAM")
    assert inbox.pending_inboxes(store) == [dreamer, reviewer]

    leased = inbox.claim_batch(store, reviewer, "r1", limit=2)
    assert [event["id"] for event in leased] == [first["id"], second["id"]]
    assert all(event["status"] == "leased" and event["lease_owner"] == "r1" for event in leased)
    assert leased[0]["payload"] == {"detail": "逐例"}
    assert inbox.claim_batch(store, reviewer, "r1") == []
    assert inbox.pending_inboxes(store) == [dreamer]
    assert inbox.complete_batch(store, [first["id"]], "wrong") == 0
    assert inbox.complete_batch(store, [first["id"], first["id"]], "r1") == 1
    assert inbox.complete_batch(store, [first["id"]], "r1") == 0
    assert inbox.complete_batch(store, [], "r1") == 0
    assert inbox.claim_batch(store, reviewer, "r2") == []
    assert inbox.fail_batch(store, [second["id"]], "r1", error="retry", requeue=True) == 1

    retried = inbox.claim_batch(store, reviewer, "r2")
    assert [event["id"] for event in retried] == [second["id"], third["id"]]
    assert retried[0]["error"] == "retry"
    assert inbox.fail_batch(store, [second["id"]], "r2", error="permanent") == 1
    assert inbox.complete_batch(store, [third["id"]], "r2") == 1
    assert inbox.pending_inboxes(store) == [dreamer]
    assert inbox.enqueue_event(store, reviewer, "RECEIPT", dedup_key="receipt:1")["status"] == "done"
    with closing(store._connect()) as conn:
        failed = conn.execute("SELECT * FROM event_inbox WHERE id = ?", (second["id"],)).fetchone()
    assert (failed["status"], failed["error"], failed["lease_owner"], failed["lease_until"]) == (
        "failed", "permanent", "", 0,
    )


def test_inbox_single_active_lease_and_expiry_across_store_instances(store, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(inbox, "time", SimpleNamespace(time=lambda: now[0]))
    key = inbox.reviewer_inbox_key("Op")
    event_ids = [inbox.enqueue_event(store, key, "TEST")["id"] for _ in range(3)]
    first, second = _race_stores(store, lambda current, index: inbox.claim_batch(current, key, str(index), lease_sec=5))
    assert bool(first) != bool(second)
    winner = first or second
    assert [event["id"] for event in winner] == event_ids
    assert inbox.pending_inboxes(store) == []
    now[0] = 105.0
    assert inbox.complete_batch(store, event_ids, winner[0]["lease_owner"]) == 0
    assert inbox.pending_inboxes(store) == [key]
    reclaimed = inbox.claim_batch(store, key, "new")
    assert [event["id"] for event in reclaimed] == event_ids
    assert inbox.fail_batch(store, event_ids, winner[0]["lease_owner"], requeue=True) == 0
    assert inbox.complete_batch(store, event_ids, "new") == len(event_ids)


def test_timers_fire_once_concurrently_and_rearm_from_scan_time(store, monkeypatch):
    monkeypatch.setattr(inbox, "time", SimpleNamespace(time=lambda: 100.0))
    target = inbox.dreamer_inbox_key("Op")
    once = inbox.schedule_timer(store, target, "ONCE", delay_sec=5, payload={"x": 1}, dedup_key="once")
    assert inbox.schedule_timer(store, target, "OTHER", delay_sec=1, dedup_key="once") == {
        **once, "deduplicated": True,
    }
    repeat = inbox.schedule_timer(store, target, "REPEAT", delay_sec=10, interval_sec=10, created_by="worker")
    cancelled = inbox.schedule_timer(store, target, "CANCELLED", delay_sec=0)
    assert inbox.cancel_timer(store, cancelled["timer_id"])
    assert not inbox.cancel_timer(store, cancelled["timer_id"])
    assert not inbox.cancel_timer(store, "missing")
    assert inbox.list_timers(store, limit=1) == [once]
    assert inbox.fire_due_timers(store, now=104.0) == []
    first, second = _race_stores(store, lambda current, _: inbox.fire_due_timers(current, now=105.0))
    assert bool(first) != bool(second)
    event, = first or second
    assert (event["inbox_key"], event["event_type"], event["payload"]) == (target, "ONCE", {"x": 1})
    assert not inbox.cancel_timer(store, once["timer_id"])
    assert [event["event_type"] for event in inbox.fire_due_timers(store, now=137.0)] == ["REPEAT"]
    rearmed, = inbox.list_timers(store)
    assert (rearmed["timer_id"], rearmed["fire_at"], rearmed["created_by"]) == (repeat["timer_id"], 147.0, "worker")
    assert inbox.fire_due_timers(store, now=137.0) == []
    assert len(inbox.fire_due_timers(store, now=147.0)) == 1
    assert [timer["status"] for timer in inbox.list_timers(store, status=None)] == ["cancelled", "fired", "armed"]
    assert [event["event_type"] for event in inbox.claim_batch(store, target, "dreamer")] == ["ONCE", "REPEAT", "REPEAT"]


def _abort_inserts(store, table):
    with closing(store._connect()) as conn, conn:
        conn.execute(f"""CREATE TRIGGER abort_insert BEFORE INSERT ON {table}
                         BEGIN SELECT RAISE(ABORT, 'injected failure'); END""")


def test_timer_advance_rolls_back_if_event_write_fails(store):
    timer = inbox.schedule_timer(store, "dreamer:Op", "TEST", delay_sec=0)
    _abort_inserts(store, "event_inbox")
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        inbox.fire_due_timers(store, now=timer["fire_at"])
    assert inbox.list_timers(store) == [timer]
    assert inbox.pending_inboxes(store) == []


def test_quiet_outbox_dedup_pagination_and_ack(store):
    assert outbox.OUTBOX_CATEGORIES == (
        "GO_SUBMITTED", "OFFICIAL_RECEIPT", "ESCAPE_DETECTED", "DEFERRED_APPROVAL",
        "PROVIDER_DEGRADED", "STAGNATION_HANDOFF",
    )
    assert outbox.emit_outbox(store, "PROGRESS", "background", "quiet") is None
    assert outbox.list_outbox(store) == []
    first, retry = _race_stores(
        store, lambda current, _: outbox.emit_outbox(
            current, "OFFICIAL_RECEIPT", "Pass", "accepted",
            problem="Op", meta={"score": 99.0}, dedup_key="receipt:1",
        ),
    )
    assert first["seq"] == retry["seq"]
    assert sum(event.get("deduplicated", False) for event in (first, retry)) == 1
    assert first["meta"] == {"score": 99.0}
    second = outbox.emit_outbox(store, "GO_SUBMITTED", "Submitted", "in flight")
    assert outbox.list_outbox(store, since_seq=first["seq"], limit=1) == [second]
    assert outbox.ack_outbox(store) == 0
    assert outbox.ack_outbox(store, [first["seq"], first["seq"]]) == 1
    assert outbox.ack_outbox(store, [first["seq"]]) == 0
    assert outbox.list_outbox(store, unacked_only=True) == [second]
    assert outbox.ack_outbox(store, ack_all=True) == 1
    assert outbox.ack_outbox(store, ack_all=True) == 0
    assert all(event["acknowledged_at"] for event in outbox.list_outbox(store))


def _approval(store, **fields):
    return outbox.create_approval(store, **{
        "problem": "Op", "sha": "abc", "action": "reviewer_gate_submit",
        "risk_code": "LAST_SLOT", "summary": "Use the last account slot?", **fields,
    })


def test_approval_default_route_and_concurrent_first_decision_wins(store):
    ticket = _approval(store, requested_by="r1", meta={"context": "quota"})
    approval_id = ticket["approval_id"]
    assert re.fullmatch(r"apr-[0-9a-f]{10}", approval_id)
    assert ticket["options"] == ["APPROVE", "REJECT"]
    assert outbox.get_approval(store, approval_id) == ticket
    assert outbox.get_approval(store, "missing") is None
    assert outbox.list_approvals(store, problem="Op") == [ticket]
    assert outbox.list_approvals(store, problem="Other") == []
    alert, = outbox.list_outbox(store, unacked_only=True)
    assert (alert["category"], alert["dedup_key"]) == ("DEFERRED_APPROVAL", f"outbox:approval:{approval_id}")
    assert alert["meta"]["approval_id"] == approval_id
    with pytest.raises(ValueError, match="Invalid decision"):
        outbox.resolve_approval(store, approval_id, "postpone")
    assert outbox.list_outbox(store, unacked_only=True) == [alert]
    assert inbox.pending_inboxes(store) == []

    def resolve(current, index):
        return outbox.resolve_approval(
            current, approval_id, (" approve ", "reject")[index], decided_by=f"admin-{index}", note="first",
        )

    decision, repeated = _race_stores(store, resolve)
    assert decision == repeated
    assert decision["status"] == {"APPROVE": "approved", "REJECT": "rejected"}[decision["decision"]]
    assert decision["note"] == "first"
    assert outbox.resolve_approval(store, approval_id, "reject", note="retry") == decision
    assert outbox.list_approvals(store) == []
    assert outbox.list_approvals(store, status=None) == [decision]
    assert outbox.list_approvals(store, status=decision["status"], limit=1) == [decision]
    assert outbox.list_outbox(store, unacked_only=True) == []
    event, = inbox.claim_batch(store, "reviewer:Op", "r1")
    assert event["event_type"] == "APPROVAL_RESOLVED"
    assert event["payload"] == decision


def test_approval_custom_option_and_inbox_route(store):
    approval = _approval(store, options=["HOLD", "APPROVE"], inbox_key="reviewer:custom")
    with pytest.raises(ValueError, match="Invalid decision"):
        outbox.resolve_approval(store, approval["approval_id"], "reject")
    resolved = outbox.resolve_approval(store, approval["approval_id"], "hold")
    assert resolved["decision"] == "HOLD"
    assert resolved["status"] == "rejected"
    assert inbox.pending_inboxes(store) == ["reviewer:custom"]


def test_approval_creation_rolls_back_if_alert_write_fails(store):
    _abort_inserts(store, "outbox_events")
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        _approval(store)
    assert outbox.list_approvals(store, status=None) == []


def test_approval_resolution_rolls_back_decision_and_ack_if_event_write_fails(store):
    approval = _approval(store)
    _abort_inserts(store, "event_inbox")
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        outbox.resolve_approval(store, approval["approval_id"], "APPROVE")
    assert outbox.list_approvals(store) == [approval]
    assert len(outbox.list_outbox(store, unacked_only=True)) == 1


def _wait_for_queue(pool, size):
    deadline = time.monotonic() + 4.0
    while pool.snapshot()["total_queued"] != size:
        if time.monotonic() >= deadline:
            pytest.fail(f"Queue never reached size {size}: {pool.snapshot()}")
        time.sleep(0.002)


def test_pool_priority_fifo_and_independent_buckets():
    assert (P0_CRITICAL, P1_REVIEWER, P2_ARCHITECT, P3_DREAMER) == (0, 1, 2, 3)
    pool = LLMConcurrencyPool(default_limit=1)
    order = []

    def turn(priority, agent_id):
        with pool.acquire("codex", "model", priority=priority, agent_id=agent_id, timeout=5) as lease:
            order.append(lease.agent_id)

    with ThreadPoolExecutor(max_workers=4) as executor:
        with pool.acquire("codex", "model") as held:
            futures = []
            for index, (priority, agent_id) in enumerate(
                ((P3_DREAMER, "dreamer"), (P1_REVIEWER, "r1"), (P1_REVIEWER, "r2"), (P0_CRITICAL, "critical")), 1,
            ):
                futures.append(executor.submit(turn, priority, agent_id))
                _wait_for_queue(pool, index)
            with pool.acquire("codex", "other", timeout=0), pool.acquire("gemini", "model", timeout=0):
                assert pool.snapshot()["total_active"] == 3
                assert pool.snapshot()["total_limit"] == 3
            held.release()
        for future in futures:
            future.result(timeout=5)
    assert order == ["critical", "r1", "r2", "dreamer"]
    assert pool.snapshot()["total_active"] == pool.snapshot()["total_queued"] == 0


def test_pool_cancel_timeout_and_resize_during_active_leases():
    pool = LLMConcurrencyPool(default_limit=2)
    cancelled = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as executor:
        with pool.acquire("codex") as first, pool.acquire("codex"):
            pool.set_limit("codex", "", 1)
            future = executor.submit(pool.acquire, "codex", cancel_event=cancelled, timeout=5)
            _wait_for_queue(pool, 1)
            cancelled.set()
            with pytest.raises(InterruptedError):
                future.result(timeout=2)
            first.release()
            first.release()
            assert pool.snapshot()["total_active"] == 1
            with pytest.raises(TimeoutError):
                pool.acquire("codex", timeout=0.01)
            assert pool.snapshot()["total_queued"] == 0
    with pytest.raises(InterruptedError):
        pool.acquire("codex", cancel_event=cancelled)
    with pytest.raises(RuntimeError), pool.acquire("codex", timeout=0):
        raise RuntimeError("turn failed")
    assert pool.snapshot()["total_active"] == pool.snapshot()["total_queued"] == 0


def test_pool_aimd_backoff_hard_fault_and_recovery():
    now = [10.0]
    pool = LLMConcurrencyPool(
        default_limit=4, recovery_window_sec=8, base_backoff_sec=1, max_backoff_sec=6, clock=lambda: now[0],
    )
    assert pool.on_rate_limit("codex", "model", reason="429") == {
        "key": "codex:model", "new_limit": 2, "cooldown_sec": 1,
        "consecutive_at_min": 0, "hard_fault": False,
    }
    for expected_limit, cooldown, streak in ((1, 2, 0), (1, 4, 1), (1, 6, 2), (1, 6, 3)):
        rate_limit = pool.on_rate_limit("codex", "model")
        assert (rate_limit["new_limit"], rate_limit["cooldown_sec"], rate_limit["consecutive_at_min"]) == (
            expected_limit, cooldown, streak,
        )
        assert rate_limit["hard_fault"] == (streak == 3)
    assert pool.snapshot() == {
        "total_active": 0, "total_queued": 0, "total_limit": 1,
        "buckets": [{
            "key": "codex:model", "driver": "codex", "model": "model", "active": 0, "queued": 0,
            "limit": 1, "max_limit": 4, "cooldown_remaining_sec": 6, "rate_limit_hits": 5,
        }],
    }
    with pytest.raises(TimeoutError):
        pool.acquire("codex", "model", timeout=0.01)
    now[0] = 16.0
    with pool.acquire("codex", "model", timeout=0):
        pool.on_success("codex", "model")
        assert pool.snapshot()["total_limit"] == 1
    now[0] = 18.0
    for expected in (2, 3, 4, 4):
        pool.on_success("codex", "model")
        assert pool.snapshot()["total_limit"] == expected
    reset = pool.on_rate_limit("codex", "model")
    assert reset["cooldown_sec"] == 1 and reset["consecutive_at_min"] == 0
    assert pool.snapshot()["buckets"][0]["rate_limit_hits"] == 6
