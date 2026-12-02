"""Persistent inbox leases and timer delivery for sleep/wake workers."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3
import time
from typing import Any
from uuid import uuid4

from .bus_store import AgentBusStore, _decode_json_columns


def reviewer_inbox_key(problem: str) -> str:
    return f"reviewer:{problem}"


def dreamer_inbox_key(problem: str) -> str:
    return f"dreamer:{problem}"


def _timestamp(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


def _insert_event(
    conn: sqlite3.Connection,
    inbox_key: str,
    event_type: str,
    payload: dict[str, Any] | None,
    dedup_key: str | None,
    now: float,
) -> dict[str, Any]:
    timestamp = _timestamp(now)
    row = conn.execute(
        """INSERT INTO event_inbox
           (inbox_key, event_type, dedup_key, payload_json, created_at, updated_at, epoch)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(dedup_key) DO NOTHING RETURNING *""",
        (inbox_key, event_type, dedup_key, json.dumps(payload or {}), timestamp, timestamp, now),
    ).fetchone()
    if row is None:
        existing = conn.execute("SELECT * FROM event_inbox WHERE dedup_key = ?", (dedup_key,)).fetchone()
        return {**_decode_json_columns(existing, "payload"), "deduplicated": True}
    return _decode_json_columns(row, "payload")


def enqueue_event(
    store: AgentBusStore, inbox_key: str, event_type: str, payload: dict[str, Any] | None = None,
    *, dedup_key: str | None = None,
) -> dict[str, Any]:
    with store._runtime_transaction() as conn:
        return _insert_event(conn, inbox_key, event_type, payload, dedup_key, time.time())


def claim_batch(
    store: AgentBusStore, inbox_key: str, lease_owner: str, *, lease_sec: float = 300.0, limit: int = 20,
) -> list[dict[str, Any]]:
    with store._runtime_transaction() as conn:
        now = time.time()
        timestamp = _timestamp(now)
        conn.execute(
            """UPDATE event_inbox
               SET status = 'pending', lease_owner = '', lease_until = 0, updated_at = ?
               WHERE status = 'leased' AND lease_until <= ?""",
            (timestamp, now),
        )
        active = conn.execute(
            "SELECT 1 FROM event_inbox WHERE inbox_key = ? AND status = 'leased' LIMIT 1",
            (inbox_key,),
        ).fetchone()
        if active:
            return []
        rows = conn.execute(
            """UPDATE event_inbox
               SET status = 'leased', lease_owner = ?, lease_until = ?, updated_at = ?
               WHERE id IN (
                   SELECT id FROM event_inbox WHERE inbox_key = ? AND status = 'pending'
                   ORDER BY id LIMIT ?
               )
               RETURNING *""",
            (lease_owner, now + lease_sec, timestamp, inbox_key, max(0, limit)),
        ).fetchall()
        return [_decode_json_columns(row, "payload") for row in sorted(rows, key=lambda row: row["id"])]


def _finish_batch(
    store: AgentBusStore, event_ids: list[int], lease_owner: str, status: str, error: str,
) -> int:
    if not event_ids:
        return 0
    placeholders = ", ".join("?" for _ in event_ids)
    with store._runtime_transaction() as conn:
        now = time.time()
        return conn.execute(
            f"""UPDATE event_inbox
                SET status = ?, error = ?, lease_owner = '', lease_until = 0, updated_at = ?
                WHERE status = 'leased' AND lease_owner = ? AND lease_until > ?
                  AND id IN ({placeholders})""",
            (status, error, _timestamp(now), lease_owner, now, *event_ids),
        ).rowcount


def complete_batch(store: AgentBusStore, event_ids: list[int], lease_owner: str) -> int:
    return _finish_batch(store, event_ids, lease_owner, "done", "")


def fail_batch(
    store: AgentBusStore, event_ids: list[int], lease_owner: str, *, error: str = "", requeue: bool = False,
) -> int:
    return _finish_batch(store, event_ids, lease_owner, "pending" if requeue else "failed", error)


def pending_inboxes(store: AgentBusStore) -> list[str]:
    with closing(store._connect()) as conn:
        now = time.time()
        # An inbox containing only expired leases must be discoverable after a worker dies.
        rows = conn.execute(
            """SELECT DISTINCT events.inbox_key FROM event_inbox AS events
               WHERE (events.status = 'pending' OR (events.status = 'leased' AND events.lease_until <= ?))
                 AND NOT EXISTS (
                     SELECT 1 FROM event_inbox AS active WHERE active.inbox_key = events.inbox_key
                       AND active.status = 'leased' AND active.lease_until > ?
                 )
               ORDER BY events.inbox_key""",
            (now, now),
        )
        return [row["inbox_key"] for row in rows]


def schedule_timer(
    store: AgentBusStore, target_inbox: str, event_type: str, *, delay_sec: float,
    interval_sec: float = 0.0, payload: dict[str, Any] | None = None,
    created_by: str = "platform", dedup_key: str | None = None,
) -> dict[str, Any]:
    with store._runtime_transaction() as conn:
        now = time.time()
        timestamp = _timestamp(now)
        row = conn.execute(
            """INSERT INTO timers
               (timer_id, workspace, target_inbox, event_type, payload_json, fire_at,
                interval_sec, created_by, dedup_key, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(dedup_key) DO NOTHING RETURNING *""",
            (f"tmr-{uuid4().hex}", str(store.workspace), target_inbox, event_type, json.dumps(payload or {}),
             now + delay_sec, interval_sec, created_by, dedup_key, timestamp, timestamp),
        ).fetchone()
        if row is None:
            existing = conn.execute("SELECT * FROM timers WHERE dedup_key = ?", (dedup_key,)).fetchone()
            return {**_decode_json_columns(existing, "payload"), "deduplicated": True}
        return _decode_json_columns(row, "payload")


def cancel_timer(store: AgentBusStore, timer_id: str) -> bool:
    with store._runtime_transaction() as conn:
        return bool(conn.execute(
            "UPDATE timers SET status = 'cancelled', updated_at = ? WHERE timer_id = ? AND status = 'armed'",
            (_timestamp(time.time()), timer_id),
        ).rowcount)


def list_timers(
    store: AgentBusStore, *, status: str | None = "armed", limit: int = 50,
) -> list[dict[str, Any]]:
    where, params = ("", ()) if status is None else ("WHERE status = ?", (status,))
    with closing(store._connect()) as conn:
        rows = conn.execute(f"SELECT * FROM timers {where} ORDER BY fire_at, timer_id LIMIT ?", (*params, limit))
        return [_decode_json_columns(row, "payload") for row in rows]


def fire_due_timers(store: AgentBusStore, *, now: float | None = None) -> list[dict[str, Any]]:
    with store._runtime_transaction() as conn:
        if now is None:
            now = time.time()
        rows = conn.execute(
            "SELECT * FROM timers WHERE status = 'armed' AND fire_at <= ? ORDER BY fire_at, timer_id",
            (now,),
        ).fetchall()
        timestamp = _timestamp(now)
        events = []
        for row in rows:
            interval = row["interval_sec"]
            # Advancing the timer and inserting the event commit together, including on retries.
            events.append(_insert_event(
                conn, row["target_inbox"], row["event_type"], json.loads(row["payload_json"]), None, now,
            ))
            conn.execute(
                "UPDATE timers SET status = ?, fire_at = ?, updated_at = ? WHERE timer_id = ?",
                ("armed" if interval > 0 else "fired", now + interval if interval > 0 else row["fire_at"],
                 timestamp, row["timer_id"]),
            )
        return events
