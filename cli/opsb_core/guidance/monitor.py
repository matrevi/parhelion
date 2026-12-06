"""The daemon tick of the stuck guidance (P30-P32), the hot-state fields and the reply attachment.

Every ``guidance.tick_sec`` the daemon calls ``tick``: for each live implementer seat it classifies the
stuck state (``stuck.classify``), records it in ``seats.json`` (the hot state reads it), refreshes the
problem's WAR ROOM, issues a card on a new class, delivers an undelivered card
through the inbox when the worker is idle (or after ``inbox_after_sec`` otherwise), and follows each
live card's outcome: adoption by a ledger row that cites it, and the first new local best after it.
Each seat runs under its own guard, so one bad seat never stops the others or the daemon tick.
"""
from __future__ import annotations

import datetime
import sys
import time
from pathlib import Path
from typing import Any

from ..ledger.auto import guard
from ..memory_v6 import dreamer, war_room
from . import cards, gap as _gap, scout as _scout, settings, stuck

NON_IMPLEMENTER = frozenset({"bench-author", "bench_calibrator", "recon", "knowledge", "scout"})
_LAST: dict[str, float] = {}


def _warn(what: str, exc: BaseException) -> None:
    print(f"guidance: {what} failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


class Context:
    """Per-tick caches: ledger rows and gap triage are read once per problem."""

    def __init__(self, ws: Path, s: dict[str, Any], now: datetime.datetime) -> None:
        self.ws, self.s, self.now = ws, s, now
        self._rows: dict[str, list[dict[str, Any]]] = {}
        self._gap: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
        self._errors: dict[str, dict[str, str]] | None = None
        self.scouts: set[str] = set()  # agent ids of doc-scout seats (any status)
        self.live: set[str] = set()  # agent ids of the live seats this tick

    def rows(self, problem: str) -> list[dict[str, Any]]:
        if problem not in self._rows:
            from ..ledger import store
            self._rows[problem] = store.read_problem(self.ws, problem)
        return self._rows[problem]

    def gap(self, problem: str) -> tuple[dict[str, Any], dict[str, Any]]:
        """``(triage, meta)`` from the newest receipt with per-case times (no network, no writes)."""
        if problem not in self._gap:
            from ..services import state_card_ext as ext
            receipts = ext.receipts_rows(self.ws, problem)
            got = ext.receipt_cases(receipts)
            names = ext.labels(self.ws, problem) if got else {}
            case_rows = [{"case": names.get(k, f"#{i:02d}"), "judge": k, "ours_us": (v or {}).get("ours"),
                          "tbest_us": (v or {}).get("tbest")}
                         for i, (k, v) in enumerate((got.get("cases") or {}).items(), start=1)]
            weight = ext.weight_of(self.ws, problem)
            meta = {"sha": got.get("sha"), "observed_at": got.get("at"),
                    "standing": ext.standing(self.ws, problem, weight)}
            self._gap[problem] = (_gap.triage(case_rows, weight, self.s), meta)
        return self._gap[problem]

    def errors(self, agent_id: str) -> dict[str, str]:
        if self._errors is None:
            from ..services import test_runs
            self._errors = {}
            for rec in test_runs._all_records(self.ws):
                if rec.get("status") == "failed" and rec.get("agent_id"):
                    sig = stuck.compile_signature(rec.get("error"))
                    if sig:
                        self._errors.setdefault(str(rec["agent_id"]), {})[str(rec["request_id"])] = sig
        return self._errors.get(agent_id, {})


def lead_of(rows: list[dict[str, Any]], agent_id: str) -> dict[str, Any] | None:
    """The seat's most urgent open hypothesis, else its newest unexploited insight, else a teammate's insight.

    Only the ref reaches the card; the worker reads the ledger row on demand.
    """
    from ..ledger import view
    insights = sorted(view.unexploited_insights(rows), key=view.order_key, reverse=True)
    hyps = [r for r in view.open_hypotheses(rows) if r.get("worker") == agent_id and r.get("source") == "worker"]
    own = [r for r in insights if r.get("worker") == agent_id and r.get("source") == "worker"]
    mates = [r for r in insights if r.get("worker") != agent_id and r.get("source") == "worker"]
    row = (hyps or own or mates or [None])[0]
    return {"ref": view.ref(row), "claim": row.get("claim")} if row else None


def follow(ctx: Context, agent_id: str, card: dict[str, Any], own: list[dict[str, Any]],
           exps: list[dict[str, Any]]) -> None:
    """Record a live card's outcome: adoption (citation or objective speedup), next local best, expiry."""
    cid, status = str(card.get("card_id")), str(card.get("status"))
    if status not in cards.LIVE:
        return
    if status in ("delivered",):
        found = cards.adoption(card, own)
        if found:
            cards.mark(ctx.ws, agent_id, cid, found[0], adopted_by=found[1])
            status = found[0]
    since = str(card.get("delivered_at") or "")
    best = card.get("next_best")
    if since and not best:
        events = [e for e in stuck.progress(exps, ctx.s)["events"] if str(e.get("ts") or "") > since]
        if events:
            first = events[0]
            minutes = (stuck.parse_ts(first["ts"]) - stuck.parse_ts(since)).total_seconds() / 60.0
            best = {"speedup": round(float(first["speedup"]), 4), "minutes": round(minutes, 1), "ref": first["id"]}
            cards.set_next_best(ctx.ws, agent_id, cid, best)
    # v5.0 WP3: objective local-best speedup after delivery marks the card adopted without requiring a G-N note.
    if status == "delivered" and isinstance(best, dict) and best.get("ref"):
        exp_ref = str(best["ref"])
        if "/" not in exp_ref and agent_id:
            exp_ref = f"{agent_id}/{exp_ref}"
        cards.mark(ctx.ws, agent_id, cid, "adopted", adopted_by=exp_ref)
        status = "adopted"
    issued = stuck.parse_ts(card.get("issued_at"))
    window = float(ctx.s.get("outcome_window_minutes") or 120) * 60.0
    if issued and (ctx.now - issued).total_seconds() > window and status in ("issued", "delivered"):
        cards.mark(ctx.ws, agent_id, cid, "not_adopted",
                   outcome="no objective progress or card citation in the window")


def deliver(manager: Any, ctx: Context, rec: dict[str, Any], card: dict[str, Any]) -> bool:
    """Inbox delivery of an undelivered card: at once when idle, after ``inbox_after_sec`` otherwise."""
    if card.get("status") != "issued":
        return False
    issued = stuck.parse_ts(card.get("issued_at"))
    age = (ctx.now - issued).total_seconds() if issued else 0.0
    idle = rec.get("status") == "idle"
    if not idle and age < float(ctx.s.get("inbox_after_sec") or 600):
        return False
    agent_id = rec["agent_id"]
    text = card["text"]
    store = manager._store(ctx.ws)
    store.append_message(agent_id, "orch_to_worker", "guide", text, problem=str(rec.get("problem") or ""),
                         event_key=f"guide:{card['card_id']}")
    woke = manager._enqueue_to_worker(ctx.ws, rec, text, spawn_runner=False)
    cards.mark(ctx.ws, agent_id, card["card_id"], "delivered", via="inbox" if woke.get("ok") else "bus",
               delivered_at=ctx.now.isoformat(timespec="seconds"))
    return True


def seat(manager: Any, ctx: Context, rec: dict[str, Any]) -> dict[str, Any]:
    agent_id, problem = str(rec["agent_id"]), str(rec.get("problem") or "")
    from ..ledger import view
    rows = ctx.rows(problem)
    own = [r for r in rows if r.get("worker") == agent_id]
    cur = view.current(own)
    exps = [r for r in cur if r.get("type") == "experiment"]
    gates = [r for r in cur if r.get("type") == "hypothesis" and str(r.get("ekey") or "").startswith("gate:")]
    triage, _ = ctx.gap(problem)
    start = stuck.parse_ts(rec.get("created_at"))
    found = stuck.classify(exps, now=ctx.now, start=start, gates=gates, errors=ctx.errors(agent_id),
                           gap=triage, settings=ctx.s)
    cls = found["class"] if found else ""
    previous = cards.read_seats(ctx.ws).get(agent_id) or {}
    state = cards.update_seat(ctx.ws, agent_id, {
        "problem": problem, "class": cls, "signal": (found or {}).get("signal", ""),
        "since": (found or {}).get("since"), "checked_at": ctx.now.isoformat(timespec="seconds")})
    if cls in ("plateau", "scale_mismatch") and cls != previous.get("class"):
        sha = str(exps[-1].get("sha") or "") if exps else ""
        key = _scout.key_of(problem, cls, triage, sha)
        guard(dreamer.run_dream, ctx.ws, problem, reason="stagnation",
              trigger_meta={"dedup_key": key, "stuck_class": cls, "sha": sha})
    card = state.get("card") if isinstance(state.get("card"), dict) else None
    scout_live = bool(card and card.get("class") == "scout" and card.get("status") in cards.LIVE)
    if found and ctx.s.get("cards", True) and not scout_live and (
            not card or card.get("class") != cls or card.get("status") not in cards.LIVE):
        limit = int(ctx.s.get("card_max_bytes") or 800)
        text, meta_card = cards.build(cls, problem, found, triage, lead=lead_of(rows, agent_id), limit=limit)
        made = cards.issue(ctx.ws, agent_id, problem, cls, text, {**meta_card, "problem": problem},
                           repeat_sec=float(ctx.s.get("repeat_minutes") or 30) * 60.0, max_bytes=limit)
        card = made or card
    if card and ctx.s.get("cards", True):
        deliver(manager, ctx, rec, card)
        fresh = (cards.read_seats(ctx.ws).get(agent_id) or {}).get("card") or card
        follow(ctx, agent_id, fresh, own, exps)
    scouting(manager, ctx, rec, found, triage, exps, rows, None)
    return {"agent_id": agent_id, "class": cls}


def _scout_evidence(found_rows: list[dict[str, Any]], reason: Any) -> dict[str, Any]:
    """Build scout card evidence with refs and up to 3 newest claim highlights (<=90 chars each)."""
    from ..ledger import view
    recent = list(reversed(found_rows))[:3]
    refs = [view.ref(r) for r in recent]
    highlights = [" ".join(str(r["claim"]).split())[:90] for r in recent if str(r.get("claim") or "").strip()]
    return {"refs": refs, "reason": reason, "highlights": highlights}


def scouting(manager: Any, ctx: Context, rec: dict[str, Any], found: dict[str, Any] | None,
             triage: dict[str, Any], exps: list[dict[str, Any]], rows: list[dict[str, Any]],
             worktree: Path | None) -> dict[str, Any] | None:
    """4.4 P34 / v5.0 WP3: doc-scout step with highlight-enriched scout cards."""
    agent_id, problem = str(rec["agent_id"]), str(rec.get("problem") or "")
    lead = lead_of(rows, agent_id)
    card = (cards.read_seats(ctx.ws).get(agent_id) or {}).get("card")
    sha = str(exps[-1].get("sha") or "") if exps else ""
    key = _scout.key_of(problem, (found or {}).get("class", ""), triage, sha)
    reason = _scout.due(ctx.ws, problem, found, card, key, ctx.now, ctx.s)
    if reason:
        _scout.request(
            manager, ctx.ws, problem, agent_id, reason,
            _scout.question(problem, found or {}, triage, reason=reason, lead_ref=(lead or {}).get("ref", "")),
            key, ctx.s, now=ctx.now,
        )
    pending = _scout.open_request(ctx.ws, problem, agent_id, ctx.live)
    if not pending or not ctx.s.get("cards", True):
        return None
    found_rows = _scout.answers(rows, ctx.scouts, str(pending.get("ts") or ""))
    if not found_rows:
        return None
    ev = _scout_evidence(found_rows, pending.get("reason"))
    doc = {"signal": "doc scout answer", "evidence": ev}
    text, meta = cards.build("scout", problem, doc, triage, limit=int(ctx.s.get("card_max_bytes") or 800))
    made = cards.issue(ctx.ws, agent_id, problem, "scout", text, meta, repeat_sec=0)
    if made:
        _scout.mark_answered(ctx.ws, str(pending.get("key")), ev["refs"], made["card_id"])
    return made


def tick(manager: Any, ws: Path | str, *, force: bool = False, now: datetime.datetime | None = None) -> dict[str, Any]:
    """One guidance pass over the live seats (throttled to ``guidance.tick_sec``; never raises)."""
    try:
        from ..drivers.availability import is_minimal_problem, minimal_mode_enabled
        if minimal_mode_enabled():
            return {"skipped": "minimal_mode"}
        s = settings()
        root = Path(ws).expanduser().resolve()
        ctx = Context(root, s, now or datetime.datetime.now(datetime.timezone.utc))
        if not s.get("enabled", True):
            return {"skipped": "guidance.enabled is off"}
        if not force and time.monotonic() - _LAST.get(str(root), 0.0) < float(s.get("tick_sec") or 30):
            return {"skipped": "throttled"}
        _LAST[str(root)] = time.monotonic()
        every = manager._store(root).list_agents(include_stopped=False, limit=-1)
        recs = [
            r for r in every
            if r.get("problem")
            and r.get("role_label") not in NON_IMPLEMENTER
            and not is_minimal_problem(str(r.get("problem") or ""))
        ]
        ctx.scouts = {str(r["agent_id"]) for r in manager._store(root).list_agents(limit=-1)
                      if r.get("role_label") == "scout"}
        ctx.live = {str(r["agent_id"]) for r in every}
    except Exception as exc:
        _warn("tick", exc)
        return {"error": str(exc)[:200]}
    tracks: dict[str, list[str]] = {}
    for rec in every:
        if (problem := rec.get("problem")) and not is_minimal_problem(str(problem)):
            active = tracks.setdefault(problem, [])
            role = str(rec.get("role_label") or "")
            if role not in NON_IMPLEMENTER:
                active.append(f"{rec['agent_id']} ({role or 'worker'})")
    for problem, active in tracks.items():
        guard(war_room.refresh_war_room, root, problem, active_tracks=sorted(active))
    out = []
    for rec in recs:
        try:
            out.append(seat(manager, ctx, rec))
        except Exception as exc:
            _warn(f"seat {rec.get('agent_id')}", exc)
    return {"seats": out}


def hot_fields(ws: Path | str) -> dict[str, dict[str, Any]]:
    """``{agent_id: {"stuck": {...} | None, "guide": {...} | None}}`` for the agent-mesh hot state."""
    try:
        doc = cards.read_seats(ws)
    except Exception:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for agent_id, seat_doc in doc.items():
        if not isinstance(seat_doc, dict):
            continue
        card = seat_doc.get("card") if isinstance(seat_doc.get("card"), dict) else None
        out[agent_id] = {
            "stuck": {"class": seat_doc["class"], "signal": seat_doc.get("signal", ""),
                      "since": seat_doc.get("since")} if seat_doc.get("class") else None,
            "guide": {"card_id": card.get("card_id"), "class": card.get("class"),
                      "status": card.get("status")} if card else None,
        }
    return out


def attach(reply: Any, ws: Path | str, agent_id: str | None) -> Any:
    """Add the worker's undelivered guide card to a ``test_wait`` reply."""
    if not agent_id or not isinstance(reply, dict):
        return reply
    out = reply
    try:
        from ..drivers.availability import is_minimal_problem, minimal_mode_enabled
        from ..mcp.tools import worker_problem
        if minimal_mode_enabled() or is_minimal_problem(worker_problem(Path(ws), agent_id)):
            return out
        s = settings()
        if not s.get("enabled", True):
            return out
        if s.get("cards", True):
            card = cards.take_for_reply(ws, agent_id)
            if card:
                out = {**out, "guide": card}
    except Exception as exc:
        _warn("attach", exc)
    return out


def seed_line(ws: Path | str, agent_id: str) -> str:
    try:
        return cards.seed_line(ws, agent_id)
    except Exception:
        return ""
