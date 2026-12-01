"""The daemon tick of the stuck guidance (P30-P32), the hot-state fields and the reply attachment.

Every ``guidance.tick_sec`` the daemon calls ``tick``: for each live implementer seat it classifies the
stuck state (``stuck.classify``), records it in ``seats.json`` (the hot state reads it), refreshes the
seat's dossier when its inputs changed, issues a card on a new class, delivers an undelivered card
through the inbox when the worker is idle (or after ``inbox_after_sec`` otherwise), and follows each
live card's outcome: adoption by a ledger row that cites it, and the first new local best after it.
Each seat runs under its own guard, so one bad seat never stops the others or the daemon tick.
"""
from __future__ import annotations

import datetime
import math
import sys
import threading
import time
from pathlib import Path
from typing import Any

from ..ledger.auto import guard
from . import cards, dossier, gap as _gap, scout as _scout, settings, stuck

NON_IMPLEMENTER = frozenset({"bench-author", "bench_calibrator", "recon", "knowledge", "scout"})
KB_TTL_SEC = 300.0
_LAST: dict[str, float] = {}
_LAST_DECAY: dict[str, float] = {}
_LAST_DISTILL: dict[str, float] = {}
_MEMORY_RUNNING: set[Path] = set()
_MEMORY_LOCK = threading.Lock()
_FINGERPRINTS: dict[tuple[str, str], tuple[Any, ...]] = {}
_KB: dict[str, Any] = {"at": 0.0, "entries": []}


def _warn(what: str, exc: BaseException) -> None:
    print(f"guidance: {what} failed: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)


def _fp(path: Path) -> tuple[int, int]:
    try:
        st = path.stat()
        return st.st_mtime_ns, st.st_size
    except OSError:
        return 0, 0


class Context:
    """Per-tick caches: ledger rows, gap triage and KB entries are read once per problem."""

    def __init__(self, ws: Path, s: dict[str, Any], now: datetime.datetime) -> None:
        self.ws, self.s, self.now = ws, s, now
        from ..memory import settings as memory_settings
        memory = memory_settings()
        self.win_min = _threshold(memory, "whisper_win_speedup_min", 1.03, minimum=1.0)
        self.min_lag = _threshold(memory, "whisper_min_lag_sec", 10)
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


def kb_entries() -> list[dict[str, Any]]:
    if time.monotonic() - float(_KB["at"]) > KB_TTL_SEC or not _KB["entries"]:
        try:
            from ..knowledge.query import list_kb_entries
            _KB["entries"] = list_kb_entries(auto_seed=False).get("entries") or []
        except Exception as exc:  # a missing or broken KB only leaves the KB files empty
            _warn("kb read", exc)
            _KB["entries"] = []
        _KB["at"] = time.monotonic()
    return list(_KB["entries"])


def valid_worktree(ws: Path, problem: str, worktree: str) -> Path | None:
    """The seat's worktree when it is a git tree inside the problem repository (never the contest root)."""
    if not worktree:
        return None
    try:
        from ..drivers.brief import resolve_problem_repo
        path = Path(worktree).expanduser().resolve()
        repo = resolve_problem_repo(ws, problem)[1]
    except Exception:
        return None
    if path == ws.resolve() or not (path / ".git").exists() or not path.is_dir():
        return None
    return path if path == repo or repo in path.parents else None


def lead_of(rows: list[dict[str, Any]], agent_id: str) -> dict[str, Any] | None:
    """The seat's most urgent open hypothesis, else its newest unexploited insight, else a teammate's insight.

    Only the ref reaches the card; the worker reads the row in findings.md.
    """
    from ..ledger import view
    insights = sorted(view.unexploited_insights(rows), key=view.order_key, reverse=True)
    hyps = [r for r in view.open_hypotheses(rows) if r.get("worker") == agent_id and r.get("source") == "worker"]
    own = [r for r in insights if r.get("worker") == agent_id and r.get("source") == "worker"]
    mates = [r for r in insights if r.get("worker") != agent_id and r.get("source") == "worker"]
    row = (hyps or own or mates or [None])[0]
    return {"ref": view.ref(row), "claim": row.get("claim")} if row else None


def refresh_dossier(ctx: Context, problem: str, agent_id: str, worktree: Path, triage: dict[str, Any],
                    meta: dict[str, Any], cls: str) -> list[str]:
    from ..ledger import store as lstore
    from ..memory.crystals import crystals_path
    led = lstore.problem_dir(ctx.ws, problem)
    inputs = (cls, triage.get("focus"), meta.get("sha"), meta.get("observed_at"), tuple(sorted(ctx.scouts)),
              tuple(sorted((p.name, _fp(p)) for p in led.glob("*.jsonl"))) if led.is_dir() else (),
              _fp(cards.root(ctx.ws) / "cards.jsonl"), _fp(crystals_path(ctx.ws)), round(float(_KB["at"]), 0),
              (_scout.mirror_status() or {}).get("files"))
    key = (str(worktree), problem)
    if _FINGERPRINTS.get(key) == inputs and (dossier.path_of(worktree) / "index.md").is_file():
        return []
    rows = ctx.rows(problem)
    entries = kb_entries()
    words = dossier.keywords(problem, rows)
    tier = str(triage.get("focus") or "")
    terms = ctx.s.get("generic_terms") if isinstance(ctx.s.get("generic_terms"), dict) else None
    built = ctx.now.isoformat(timespec="seconds")
    files = {
        "index.md": dossier.render_index(problem, _gap.summary_line(triage), built, _scout.mirror_status()),
        "gap.md": dossier.render_gap(problem, triage, meta),
        "findings.md": dossier.render_findings(problem, rows, ctx.scouts),
        "dead-ends.md": dossier.render_dead_ends(problem, rows),
        "hardware.md": dossier.render_hardware(problem, dossier.rank_hardware(problem, entries, words, tier), terms),
        "prior-art.md": dossier.render_prior_art(problem, dossier.rank_prior(problem, entries, words, tier), tier,
                                                 terms),
        "cards.md": dossier.render_cards(problem, cards.history(ctx.ws, problem)),
        "collective.md": dossier.render_collective(ctx.ws, problem, triage=triage, rows=rows),
    }
    changed = dossier.write(worktree, files)
    _FINGERPRINTS[key] = inputs
    return changed


def kb_refs(ctx: Context, problem: str, tier: str) -> list[str]:
    """Dossier anchors of citable KB entries for a card (``prior-art.md#2 (Problem, online_receipt)``)."""
    entries = kb_entries()
    words = dossier.keywords(problem, ctx.rows(problem))
    own, rest = dossier.rank_prior(problem, entries, words, tier)
    out = [f"prior-art.md#{i} ({e.get('problem') or e.get('pillar')}, online_receipt)"
           for i, e in enumerate([*own, *rest], start=1) if dossier.citable(e)]
    firm, _ = dossier.rank_hardware(problem, entries, words, tier)
    out += [f"hardware.md#{i} (online_receipt)" for i, e in enumerate(firm, start=1) if dossier.citable(e)]
    return out[:2]


def _threshold(settings: dict[str, Any], key: str, default: float, *, minimum: float = 0) -> float:
    value = settings.get(key)
    return value if type(value) in (int, float) and math.isfinite(value) and value >= minimum else default


def _wins(event: dict[str, Any], minimum: float) -> bool:
    speedup = event.get("speedup")
    return type(speedup) in (int, float) and math.isfinite(speedup) and speedup >= minimum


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
            if status in ("adopted", "declined") and card.get("memory_seed"):
                guard(_guide_memory_outcome, ctx, agent_id, card,
                      "adopted" if status == "adopted" else "not_adopted")
    since = str(card.get("delivered_at") or "")
    best = card.get("next_best")
    memory_card = card.get("memory_seed") or card.get("crystal_ids")
    if memory_card and best and not _wins(best, ctx.win_min):
        best = None
    if since and not best:
        events = [e for e in stuck.progress(exps, ctx.s)["events"] if str(e.get("ts") or "") > since
                  and (not memory_card or _wins(e, ctx.win_min))]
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
        if card.get("crystal_ids") and not card.get("memory_seed"):
            from ..memory import stigmergy
            guard(stigmergy.on_outcome, ctx.ws, agent_id=agent_id, problem=str(card.get("problem") or ""),
                  crystal_ids=card["crystal_ids"], outcome="next_best", speedup=best.get("speedup"),
                  exp_ref=exp_ref, now=ctx.now)
    if status == "adopted" and best and card.get("memory_seed"):
        guard(_guide_memory_outcome, ctx, agent_id, card, "next_best", best)
    issued = stuck.parse_ts(card.get("issued_at"))
    window = float(ctx.s.get("outcome_window_minutes") or 120) * 60.0
    if issued and (ctx.now - issued).total_seconds() > window and status in ("issued", "delivered"):
        cards.mark(ctx.ws, agent_id, cid, "not_adopted",
                   outcome="no objective progress or card citation in the window")
        if since and card.get("memory_seed"):
            guard(_guide_memory_outcome, ctx, agent_id, card, "not_adopted")
        elif card.get("crystal_ids") and not card.get("memory_seed"):
            from ..memory import stigmergy
            guard(stigmergy.on_outcome, ctx.ws, agent_id=agent_id, problem=str(card.get("problem") or ""),
                  crystal_ids=card["crystal_ids"], outcome="not_adopted", now=ctx.now)


def _guide_memory_outcome(ctx, agent_id, card, outcome, best=None) -> None:
    from ..memory import graph_store, stigmergy
    best = best or {}
    speedup = best.get("speedup")
    if not graph_store.attribute_delivery(
        ctx.ws, agent_id, card["card_id"], outcome=outcome, speedup=speedup,
        attributed_at=ctx.now.isoformat(timespec="seconds"),
    ) or outcome == "adopted":
        return
    exp_ref = str(best.get("ref") or "")
    if exp_ref and "/" not in exp_ref:
        exp_ref = f"{agent_id}/{exp_ref}"
    stigmergy.on_outcome(
        ctx.ws, agent_id=agent_id, problem=str(card.get("problem") or ""),
        crystal_ids=card["crystal_ids"], outcome=outcome, speedup=speedup, exp_ref=exp_ref, now=ctx.now,
    )


def _in_flight_at_delivery(ws: Path, delivered: datetime.datetime, event: dict, experiment: dict) -> bool:
    from ..services import test_runs

    for row in (event, experiment):
        request_id = row.get("request_id") or row.get("test_request_id") or row.get("test_run_id")
        if request_id:
            record = test_runs._read(ws, str(request_id)) or {}
            started = stuck.parse_ts(record.get("created_at")) or stuck.parse_ts(record.get("started_at"))
            if started and started < delivered:
                return True
    return False


def follow_whisper(ctx: Context, agent_id: str, problem: str, exps: list[dict[str, Any]]) -> None:
    """5.3 CTMM: attribute objective next_best speedup (or window expiry) back to active WhisperCard crystals."""
    try:
        from ..memory import stigmergy, whisper
        active = whisper.get_active_whisper(ctx.ws, agent_id)
        if not active or active.get("attributed"):
            return
        since = str(active.get("delivered_at") or "")
        cids = list(active.get("crystal_ids") or [])
        wid = str(active.get("whisper_id") or "")
        if not since or not cids or not wid:
            return
        delivered_ts = stuck.parse_ts(since)
        if delivered_ts is None:
            return
        window = float(ctx.s.get("outcome_window_minutes") or 120) * 60.0
        experiments = {(e.get("id"), e.get("ts")): e for e in exps}
        for first in stuck.progress(exps, ctx.s)["events"]:
            finished = stuck.parse_ts(first.get("ts"))
            if not _wins(first, ctx.win_min) or finished is None or finished <= delivered_ts:
                continue
            lag = (finished - delivered_ts).total_seconds()
            if not ctx.min_lag <= lag <= window:
                continue
            row = experiments.get((first.get("id"), first.get("ts")), {})
            if _in_flight_at_delivery(ctx.ws, delivered_ts, first, row):
                continue
            ref = str(first.get("id") or "")
            exp_ref = f"{agent_id}/{ref}" if ref and "/" not in ref else ref
            sp = first["speedup"]
            sha = str(first.get("sha") or "")
            stigmergy.on_outcome(
                ctx.ws, agent_id=agent_id, problem=problem or str(active.get("problem") or ""),
                crystal_ids=cids, outcome="next_best", speedup=sp, sha=sha, exp_ref=exp_ref, now=ctx.now,
            )
            whisper.mark_whisper_attributed(ctx.ws, agent_id, wid, outcome="next_best", ref=exp_ref,
                                            speedup=sp, now=ctx.now)
            return
        if (ctx.now - delivered_ts).total_seconds() > window:
            stigmergy.on_outcome(
                ctx.ws, agent_id=agent_id, problem=problem or str(active.get("problem") or ""),
                crystal_ids=cids, outcome="not_adopted", now=ctx.now,
            )
            whisper.mark_whisper_attributed(ctx.ws, agent_id, wid, outcome="not_adopted", now=ctx.now)
    except Exception as exc:
        _warn("follow_whisper", exc)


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
    text = f"{card['text']}\nDossier: {cards.DOSSIER}/index.md (read it with read)."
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
    triage, meta = ctx.gap(problem)
    start = stuck.parse_ts(rec.get("created_at"))
    found = stuck.classify(exps, now=ctx.now, start=start, gates=gates, errors=ctx.errors(agent_id),
                           gap=triage, settings=ctx.s)
    cls = found["class"] if found else ""
    state = cards.update_seat(ctx.ws, agent_id, {
        "problem": problem, "class": cls, "signal": (found or {}).get("signal", ""),
        "since": (found or {}).get("since"), "checked_at": ctx.now.isoformat(timespec="seconds")})
    worktree = valid_worktree(ctx.ws, problem, str(rec.get("worktree") or ""))
    if worktree is not None:
        try:
            refresh_dossier(ctx, problem, agent_id, worktree, triage, meta, cls)
        except Exception as exc:
            _warn(f"dossier {problem}/{agent_id}", exc)
    card = state.get("card") if isinstance(state.get("card"), dict) else None
    scout_live = bool(card and card.get("class") == "scout" and card.get("status") in cards.LIVE)
    if found and ctx.s.get("cards", True) and not scout_live and (
            not card or card.get("class") != cls or card.get("status") not in cards.LIVE):
        tier = "algorithm" if cls == "scale_mismatch" else str(triage.get("focus") or "")
        limit = int(ctx.s.get("card_max_bytes") or 800)
        seed = guard(_orthogonal_teaser, ctx, rec, found, triage, rows, exps, limit) if (
            cls in ("plateau", "scale_mismatch")
        ) else None
        teaser, memory_meta = seed or ("", {})
        # Leave room for the sequence number that cards.issue inserts into the rendered header.
        base_limit = limit - len(teaser.encode("utf-8")) - 12 if seed else limit
        text, meta_card = cards.build(cls, problem, found, triage, lead=lead_of(rows, agent_id),
                                      kb=kb_refs(ctx, problem, tier), limit=base_limit)
        made = cards.issue(ctx.ws, agent_id, problem, cls, text + teaser,
                           {**meta_card, **memory_meta, "problem": problem},
                           repeat_sec=float(ctx.s.get("repeat_minutes") or 30) * 60.0, max_bytes=limit)
        card = made or card
        if made and worktree is not None:
            _FINGERPRINTS.pop((str(worktree), problem), None)  # cards.md shows the new card next tick
    if card and ctx.s.get("cards", True):
        deliver(manager, ctx, rec, card)
        fresh = (cards.read_seats(ctx.ws).get(agent_id) or {}).get("card") or card
        follow(ctx, agent_id, fresh, own, exps)
    follow_whisper(ctx, agent_id, problem, exps)
    scouting(manager, ctx, rec, found, triage, exps, rows, worktree)
    return {"agent_id": agent_id, "class": cls}


def _orthogonal_teaser(ctx, rec, stuck_info, triage, rows, exps, limit):
    from ..memory import crystals, schema, whisper

    if limit < 320:
        return None
    worker_model = str(rec.get("driver") or rec.get("model") or "")
    preview = whisper.build_whisper_for_worker(
        ctx.ws, rec["problem"], agent_id=rec["agent_id"], worker_model=worker_model,
        stuck_info=stuck_info, triage=triage, rows=rows, exps=exps, now=ctx.now,
    )
    if not preview:
        return None
    shift = preview["signature"]["exec_unit_shift"]
    seed = None
    for slot in ("orthogonal_seed", "working_analog"):
        cid = preview["slots"].get(slot)
        candidate = crystals.get_crystal(ctx.ws, cid) if cid else None
        if candidate and (
            (candidate.origin.model_family and candidate.origin.model_family != worker_model.lower())
            or (shift and candidate.signature.exec_unit_shift and candidate.signature.exec_unit_shift != shift)
        ):
            seed = candidate
            break
    if seed is None:
        return None
    teaser = "\nOrthogonal seed " + seed.crystal_id + ": " + schema.clip_utf8(seed.thought_template, 88)
    if len(teaser.encode("utf-8")) > limit // 3:
        return None
    return teaser, {"crystal_ids": [seed.crystal_id], "memory_seed": {
        "worker_model": worker_model, "tokens_est": schema.estimate_tokens(teaser),
    }}


def _scout_evidence(found_rows: list[dict[str, Any]], reason: Any) -> dict[str, Any]:
    """Build scout card evidence with refs and up to 3 newest claim highlights (<=90 chars each)."""
    from ..ledger import view
    recent = list(reversed(found_rows))[:3]
    refs = [view.ref(r) for r in recent]
    highlights = [dossier.clip(r.get("claim") or "", 90) for r in recent if str(r.get("claim") or "").strip()]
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
        if worktree is not None:
            _FINGERPRINTS.pop((str(worktree), problem), None)
    return made


def memory_housekeeping(ctx: Context) -> None:
    """Run both CTMM maintenance schedules on a background thread."""
    from ..memory import async_distiller, graph_store, settings as mem_settings, stigmergy

    cfg = mem_settings()
    if not cfg.get("enabled"):
        return
    key, stamp = str(ctx.ws), time.monotonic()
    if stamp - _LAST_DECAY.get(key, float("-inf")) >= float(cfg["decay_interval_sec"]):
        _LAST_DECAY[key] = stamp
        guard(graph_store.migrate, ctx.ws)
        guard(stigmergy.apply_time_decay, ctx.ws, now=ctx.now)
    if cfg.get("distill_on_events") and stamp - _LAST_DISTILL.get(key, float("-inf")) >= float(cfg["distill_poll_sec"]):
        _LAST_DISTILL[key] = stamp
        guard(async_distiller.drain_distill_queue, ctx.ws,
              max_jobs=max(1, int(cfg.get("distill_batch_size") or 6)), now=ctx.now)


def _schedule_memory_housekeeping(ctx: Context) -> None:
    def run() -> None:
        try:
            guard(memory_housekeeping, ctx)
        finally:
            with _MEMORY_LOCK:
                _MEMORY_RUNNING.discard(ctx.ws)

    with _MEMORY_LOCK:
        if ctx.ws in _MEMORY_RUNNING:
            return
        _MEMORY_RUNNING.add(ctx.ws)
    try:
        threading.Thread(target=run, name="ctmm-housekeeping", daemon=True).start()
    except Exception:
        with _MEMORY_LOCK:
            _MEMORY_RUNNING.discard(ctx.ws)
        raise


def tick(manager: Any, ws: Path | str, *, force: bool = False, now: datetime.datetime | None = None) -> dict[str, Any]:
    """One guidance pass over the live seats (throttled to ``guidance.tick_sec``; never raises)."""
    try:
        s = settings()
        root = Path(ws).expanduser().resolve()
        ctx = Context(root, s, now or datetime.datetime.now(datetime.timezone.utc))
        if not s.get("enabled", True):
            guard(_schedule_memory_housekeeping, ctx)
            return {"skipped": "guidance.enabled is off"}
        if not force and time.monotonic() - _LAST.get(str(root), 0.0) < float(s.get("tick_sec") or 30):
            return {"skipped": "throttled"}
        _LAST[str(root)] = time.monotonic()
        guard(_schedule_memory_housekeeping, ctx)
        every = manager._store(root).list_agents(include_stopped=False, limit=-1)
        recs = [r for r in every if r.get("problem") and r.get("role_label") not in NON_IMPLEMENTER]
        ctx.scouts = {str(r["agent_id"]) for r in manager._store(root).list_agents(limit=-1)
                      if r.get("role_label") == "scout"}
        scout_recs = [r for r in every if r.get("problem") and r.get("role_label") == "scout"]
        ctx.live = {str(r["agent_id"]) for r in every}
    except Exception as exc:
        _warn("tick", exc)
        return {"error": str(exc)[:200]}
    out = []
    for rec in recs:
        try:
            out.append(seat(manager, ctx, rec))
        except Exception as exc:
            _warn(f"seat {rec.get('agent_id')}", exc)
    for rec in scout_recs:  # a doc scout reads the same dossier as the seat it answers
        try:
            problem = str(rec.get("problem") or "")
            tree = valid_worktree(ctx.ws, problem, str(rec.get("worktree") or ""))
            if tree is not None:
                triage, meta = ctx.gap(problem)
                refresh_dossier(ctx, problem, str(rec["agent_id"]), tree, triage, meta, "")
        except Exception as exc:
            _warn(f"scout dossier {rec.get('agent_id')}", exc)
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


def _agent_context_for_whisper(ws: Path | str, agent_id: str, reply: dict[str, Any]) -> tuple[str, str]:
    """Resolve ``(problem, model_family)`` for a worker without raising."""
    seat_doc = cards.read_seats(ws).get(agent_id) or {}
    problem = str(seat_doc.get("problem") or reply.get("problem") or "").strip()
    model_family = ""
    try:
        from ..agents.bus_store import AgentBusStore
        rec = AgentBusStore(Path(ws)).get_agent(agent_id) or {}
        if not problem:
            problem = str(rec.get("problem") or "").strip()
        model_family = str(rec.get("driver") or rec.get("model") or "").strip().lower()
    except Exception:
        pass
    if not model_family and "-" in agent_id:
        prefix = agent_id.split("-", 1)[0].lower()
        model_family = {"dee": "deepseek", "cod": "codex", "cla": "claude", "ant": "antigravity"}.get(prefix, prefix)
    return problem, model_family


def attach(reply: Any, ws: Path | str, agent_id: str | None) -> Any:
    """Add the worker's undelivered guide card and/or CTMM WhisperCard to a ``parhelion_test_wait`` reply."""
    if not agent_id or not isinstance(reply, dict):
        return reply
    out = reply
    try:
        s = settings()
        if not s.get("enabled", True):
            return out
        if s.get("cards", True):
            card = cards.take_for_reply(ws, agent_id)
            if card:
                out = {**out, "guide": card}
    except Exception as exc:
        _warn("attach", exc)
    try:
        from ..memory import settings as mem_settings, whisper as _whisper
        ms = mem_settings()
        if ms.get("enabled", True) and ms.get("whisper_enabled", True):
            problem, model_family = _agent_context_for_whisper(ws, agent_id, out)
            if problem:
                wcard = _whisper.build_whisper_for_worker(
                    ws, problem, agent_id=agent_id, worker_model=model_family, record_delivery=True,
                    stuck_info=cards.read_seats(ws).get(agent_id),
                )
                if wcard:
                    out = {
                        **out,
                        "whisper": {
                            "id": wcard["whisper_id"],
                            "crystal_ids": wcard["crystal_ids"],
                            "text": wcard["text"],
                            "bytes": wcard["bytes"],
                            "est_tokens": wcard["est_tokens"],
                            "dossier": wcard["dossier"],
                        },
                    }
    except Exception as exc:
        _warn("attach_whisper", exc)
    return out


def seed_line(ws: Path | str, agent_id: str) -> str:
    try:
        return cards.seed_line(ws, agent_id)
    except Exception:
        return ""
