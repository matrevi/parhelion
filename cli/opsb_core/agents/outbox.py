"""Operator notifications and durable, asynchronous approval decisions."""
from __future__ import annotations

from contextlib import closing
import json
import sqlite3
import time
from typing import Any
from uuid import uuid4

from .bus_store import AgentBusStore, _decode_json_columns
from .inbox_runtime import _insert_event, _timestamp, reviewer_inbox_key

OUTBOX_CATEGORIES = (
    "GO_SUBMITTED", "OFFICIAL_RECEIPT", "ESCAPE_DETECTED",
    "DEFERRED_APPROVAL", "PROVIDER_DEGRADED", "STAGNATION_HANDOFF",
)


def _insert_outbox(
    conn: sqlite3.Connection, category: str, title: str, body: str,
    *, problem: str, severity: str, meta: dict[str, Any] | None, dedup_key: str | None, now: float,
) -> dict[str, Any]:
    row = conn.execute(
        """INSERT INTO outbox_events
           (severity, category, problem, title, body, meta_json, dedup_key, created_at, epoch)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(dedup_key) DO NOTHING RETURNING *""",
        (severity, category, problem, title, body, json.dumps(meta or {}), dedup_key, _timestamp(now), now),
    ).fetchone()
    if row is None:
        existing = conn.execute("SELECT * FROM outbox_events WHERE dedup_key = ?", (dedup_key,)).fetchone()
        return {**_decode_json_columns(existing, "meta"), "deduplicated": True}
    return _decode_json_columns(row, "meta")


def emit_outbox(
    store: AgentBusStore, category: str, title: str, body: str, *, problem: str = "",
    severity: str = "info", meta: dict[str, Any] | None = None, dedup_key: str | None = None,
) -> dict[str, Any] | None:
    if category not in OUTBOX_CATEGORIES:
        return None
    with store._runtime_transaction() as conn:
        return _insert_outbox(
            conn, category, title, body, problem=problem, severity=severity, meta=meta,
            dedup_key=dedup_key, now=time.time(),
        )


def list_outbox(
    store: AgentBusStore, *, since_seq: int = 0, unacked_only: bool = False, limit: int = 40,
) -> list[dict[str, Any]]:
    unacked = "AND acknowledged_at = ''" if unacked_only else ""
    with closing(store._connect()) as conn:
        rows = conn.execute(
            f"SELECT * FROM outbox_events WHERE seq > ? {unacked} ORDER BY seq LIMIT ?",
            (since_seq, limit),
        )
        return [_decode_json_columns(row, "meta") for row in rows]


def ack_outbox(store: AgentBusStore, seqs: list[int] | None = None, *, ack_all: bool = False) -> int:
    if ack_all:
        clause, params = "", []
    elif seqs:
        placeholders = ", ".join("?" for _ in seqs)
        clause, params = f"AND seq IN ({placeholders})", seqs
    else:
        return 0
    with store._runtime_transaction() as conn:
        return conn.execute(
            f"UPDATE outbox_events SET acknowledged_at = ? WHERE acknowledged_at = '' {clause}",
            (_timestamp(time.time()), *params),
        ).rowcount


def create_approval(
    store: AgentBusStore, *, problem: str, sha: str, action: str, risk_code: str, summary: str,
    requested_by: str = "", options: list[str] | None = None, meta: dict[str, Any] | None = None,
    inbox_key: str = "",
) -> dict[str, Any]:
    allowed = ["APPROVE", "REJECT"] if options is None else [option.strip().upper() for option in options]
    if not allowed or "" in allowed:
        raise ValueError("Approval options must contain nonempty decisions")
    with store._runtime_transaction() as conn:
        now = time.time()
        while True:
            approval_id = f"apr-{uuid4().hex[:10]}"
            row = conn.execute(
                """INSERT INTO pending_approvals
                   (approval_id, problem, sha, action, risk_code, summary, options_json,
                    meta_json, requested_by, inbox_key, created_at, epoch)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(approval_id) DO NOTHING RETURNING *""",
                (approval_id, problem, sha, action, risk_code, summary, json.dumps(allowed),
                 json.dumps(meta or {}), requested_by, inbox_key, _timestamp(now), now),
            ).fetchone()
            if row is not None:
                break
        _insert_outbox(
            conn, "DEFERRED_APPROVAL", f"Approval requested for {problem}", summary,
            problem=problem, severity="info", now=now, dedup_key=f"outbox:approval:{approval_id}",
            meta={**(meta or {}), "approval_id": approval_id, "sha": sha, "action": action, "risk_code": risk_code},
        )
        return _decode_json_columns(row, "options", "meta")


def list_approvals(
    store: AgentBusStore, *, status: str | None = "pending", problem: str | None = None, limit: int = 40,
) -> list[dict[str, Any]]:
    clauses, params = [], []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if problem is not None:
        clauses.append("problem = ?")
        params.append(problem)
    where = "WHERE " + " AND ".join(clauses) if clauses else ""
    with closing(store._connect()) as conn:
        rows = conn.execute(
            f"SELECT * FROM pending_approvals {where} ORDER BY epoch DESC, rowid DESC LIMIT ?",
            (*params, limit),
        )
        return [_decode_json_columns(row, "options", "meta") for row in rows]


def get_approval(store: AgentBusStore, approval_id: str) -> dict[str, Any] | None:
    with closing(store._connect()) as conn:
        row = conn.execute("SELECT * FROM pending_approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        return _decode_json_columns(row, "options", "meta") if row is not None else None


def resolve_approval(
    store: AgentBusStore, approval_id: str, decision: str, *, decided_by: str = "admin", note: str = "",
) -> dict[str, Any]:
    """Record the first decision, acknowledge its alert and enqueue the result in one transaction."""
    with store._runtime_transaction() as conn:
        row = conn.execute("SELECT * FROM pending_approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        if row is None:
            raise KeyError(approval_id)
        approval = _decode_json_columns(row, "options", "meta")
        if approval["status"] != "pending":
            return approval
        normalized = decision.strip().upper()
        if normalized not in approval["options"]:
            raise ValueError(f"Invalid decision {decision!r} for approval {approval_id}")
        now = time.time()
        timestamp = _timestamp(now)
        row = conn.execute(
            """UPDATE pending_approvals SET status = ?, decision = ?, decided_by = ?, note = ?, decided_at = ?
               WHERE approval_id = ? RETURNING *""",
            ("approved" if normalized == "APPROVE" else "rejected",
             normalized, decided_by, note, timestamp, approval_id),
        ).fetchone()
        approval = _decode_json_columns(row, "options", "meta")
        conn.execute(
            "UPDATE outbox_events SET acknowledged_at = ? WHERE dedup_key = ? AND acknowledged_at = ''",
            (timestamp, f"outbox:approval:{approval_id}"),
        )
        _insert_event(
            conn, approval["inbox_key"] or reviewer_inbox_key(approval["problem"]),
            "APPROVAL_RESOLVED", approval, f"inbox:approval:{approval_id}", now,
        )
        return approval
