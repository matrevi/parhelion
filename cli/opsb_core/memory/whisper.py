"""Contrastive WhisperCard builder (<= 450 tokens / 1620 bytes) with anti-spam & novelty guards."""
from __future__ import annotations

import datetime
import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from .. import config as _cfg
from ..ledger.auto import guard
from . import bandit, graph_store
from .crystals import load_crystals, locked, memory_root, text_similarity
from .schema import (
    WHISPER_MAX_BYTES,
    BottleneckSignature,
    ThoughtCrystal,
    clip_utf8,
    estimate_tokens,
)
from .signature import extract_worker_signature, score_crystal_for_worker
from .stigmergy import on_delivery

_SHINGLE_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]{2,}", re.I)
_PASS_OUTCOMES = frozenset({"better", "neutral", "noise", "worse", "pass", "Pass", "PASS"})
_FAIL_OUTCOMES = frozenset({"compile_fail", "WA", "RE", "TLE", "ERROR", "failed"})


def _memory_settings(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(_cfg.DEFAULT_CONFIG.get("collective_memory") or {})
    try:
        doc = cfg if cfg is not None else _cfg.ConfigRepository.load()
    except Exception:
        doc = {}
    sec = doc.get("collective_memory") if isinstance(doc, dict) else None
    if isinstance(sec, dict):
        base.update(sec)
    return base


def _state_path(ws: Path | str) -> Path:
    return memory_root(ws) / "whisper_state.json"


def _log_path(ws: Path | str) -> Path:
    return memory_root(ws) / "whisper_log.jsonl"


def read_whisper_state(ws: Path | str) -> dict[str, Any]:
    doc = _cfg.read_json(_state_path(ws), {})
    return doc if isinstance(doc, dict) else {}


def _write_whisper_state(base: Path, doc: dict[str, Any]) -> None:
    tmp = base / f".whisper_state.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(tmp, base / "whisper_state.json")


def _append_whisper_log(base: Path, event: dict[str, Any]) -> None:
    with (base / "whisper_log.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": _cfg.utc_now().isoformat(timespec="seconds"), **event}, ensure_ascii=False) + "\n")


def _word_shingles(text: str, k: int = 3) -> set[str]:
    toks = [t.lower() for t in _SHINGLE_RE.findall(str(text or "")) if len(t) >= 2]
    if len(toks) < k:
        return set(toks)
    return {" ".join(toks[i : i + k]) for i in range(len(toks) - k + 1)}


def _is_novel_for_worker(
    crystal: ThoughtCrystal,
    *,
    seen_ids: set[str],
    recent_ledger_texts: list[str],
    jaccard_max: float = 0.75,
) -> bool:
    """ShinkaEvolve novelty rejection: filter already-seen crystals and near-duplicates of recent ledger rows."""
    if crystal.crystal_id in seen_ids:
        return False
    c_shingles = _word_shingles(crystal.narrative_text(), k=3)
    if not c_shingles:
        return True
    for txt in recent_ledger_texts:
        l_shingles = _word_shingles(txt, k=3)
        if not l_shingles:
            continue
        union = c_shingles | l_shingles
        if union and (len(c_shingles & l_shingles) / len(union)) >= jaccard_max:
            return False
        if text_similarity(crystal.thought_template, txt) >= jaccard_max:
            return False
    return True


def is_on_improvement_streak(
    exps: list[dict[str, Any]],
    *,
    streak_guard: float = 1.05,
) -> bool:
    """True when the worker is actively improving (never interrupt flow!)."""
    if not exps:
        return False
    recent = list(exps)[-3:]
    latest = recent[-1]
    latest_out = str(latest.get("outcome") or "").strip()
    if latest_out in _FAIL_OUTCOMES:
        return False
    actual = latest.get("actual_outcome") if isinstance(latest.get("actual_outcome"), dict) else {}
    sp = actual.get("speedup")
    if isinstance(sp, (int, float)) and float(sp) >= streak_guard:
        return True
    # Also detect 2 consecutive strictly improving passing runs
    passing_speedups: list[float] = []
    for row in recent[-2:]:
        if str(row.get("outcome") or "").strip() not in _PASS_OUTCOMES:
            return False
        act = row.get("actual_outcome") if isinstance(row.get("actual_outcome"), dict) else {}
        val = act.get("speedup")
        if isinstance(val, (int, float)):
            passing_speedups.append(float(val))
    if len(passing_speedups) == 2 and passing_speedups[1] > passing_speedups[0] * 1.02 and passing_speedups[1] > 1.01:
        return True
    return False


def _in_cooldown(
    seat_state: dict[str, Any],
    *,
    cooldown_min: float,
    now: datetime.datetime,
) -> bool:
    last_ts = _cfg.parse_iso(seat_state.get("last_delivered_at"))
    if last_ts is None:
        return False
    if last_ts.tzinfo is None:
        last_ts = last_ts.replace(tzinfo=datetime.timezone.utc)
    cur = now if now.tzinfo else now.replace(tzinfo=datetime.timezone.utc)
    return (cur - last_ts).total_seconds() < float(cooldown_min) * 60.0


def select_contrastive_triad(
    crystals: list[ThoughtCrystal],
    worker_sig: BottleneckSignature,
    *,
    worker_problem: str = "",
    worker_model: str = "",
    seen_ids: set[str] | None = None,
    recent_ledger_texts: list[str] | None = None,
    min_score: float = 0.35,
    jaccard_max: float = 0.75,
    decay_lambda: float = 0.03,
    now: datetime.datetime | None = None,
    stuck_class: str = "",
    ws: Path | str | None = None,
) -> dict[str, Any]:
    """Select the 3 contrastive slots: Working Analog + Dead-End Boundary + Orthogonal Seed."""
    seen = set(seen_ids or ())
    recent_txt = list(recent_ledger_texts or ())
    bonuses = bandit.routing_bonuses(guard(bandit.summarize_bandit_arms, ws) or []) if ws is not None else {}

    scored_pool: list[tuple[dict[str, Any], ThoughtCrystal]] = []
    for c in crystals:
        if not c.is_active:
            continue
        if c.utility_stats.cold_pool and c.kind != "dead_end_boundary" and (
            ws is None or c.kind != "micro_cliff"
        ):
            continue
        if not _is_novel_for_worker(c, seen_ids=seen, recent_ledger_texts=recent_txt, jaccard_max=jaccard_max):
            continue
        meta = score_crystal_for_worker(
            c,
            worker_sig,
            worker_problem=worker_problem,
            worker_model=worker_model,
            now=now,
            decay_lambda=decay_lambda,
            bandit_bonus=bandit.score_bonus(bonuses, c, worker_model=worker_model, stuck_class=stuck_class)
            if bonuses else None,
        )
        scored_pool.append((meta, c))

    scored_pool.sort(key=lambda pair: (-pair[0]["score"], -pair[0]["sim"], pair[1].crystal_id))

    # Slot 1: Working Analog (prefer cross-problem verified/strong positive crystal)
    analog_candidates = [
        (m, c) for m, c in scored_pool
        if c.kind in ("analog_template", "pivot", "near_miss") and m["score"] >= min_score
    ]
    # Prefer cross-problem analogs when close in score (within 0.08)
    working_analog: tuple[dict[str, Any], ThoughtCrystal] | None = None
    if analog_candidates:
        top_score = analog_candidates[0][0]["score"]
        cross_top = [pair for pair in analog_candidates if pair[0]["cross_problem"] and pair[0]["score"] >= top_score - 0.08]
        working_analog = cross_top[0] if cross_top else analog_candidates[0]

    used_ids: set[str] = {working_analog[1].crystal_id} if working_analog else set()

    # Slot 2: Dead-End Boundary (anti-pattern / micro_cliff / refuted guard)
    boundary_candidates = [
        (m, c) for m, c in scored_pool
        if c.crystal_id not in used_ids
        and c.kind in ("dead_end_boundary", "micro_cliff")
        and (c.kind == "dead_end_boundary" or not c.utility_stats.cold_pool)
        and m["score"] >= max(0.25, min_score - 0.10)
    ]
    nearby = guard(graph_store.safety_neighbors, ws, working_analog[1].crystal_id) if (
        ws is not None and working_analog
    ) else set()
    linked = [(m, c) for m, c in scored_pool
              if c.crystal_id in (nearby or ()) and c.kind in ("dead_end_boundary", "micro_cliff")]
    dead_end_boundary = next(iter(linked or boundary_candidates), None)
    if dead_end_boundary:
        used_ids.add(dead_end_boundary[1].crystal_id)

    # Slot 3: Orthogonal Seed (heterogeneous model family OR different exec_unit_shift / kind from Slot 1)
    analog_model = working_analog[1].origin.model_family if working_analog else ""
    analog_shift = working_analog[1].signature.exec_unit_shift if working_analog else ""
    analog_prob = working_analog[1].origin.problem.lower() if working_analog else ""

    escalate = stuck_class in ("plateau", "scale_mismatch")

    def _orthogonality_key(pair: tuple[dict[str, Any], ThoughtCrystal]) -> tuple:
        m, c = pair
        diff_model = int(bool(c.origin.model_family) and c.origin.model_family != (worker_model or "").lower()
                         and c.origin.model_family != analog_model)
        diff_shift = int(bool(c.signature.exec_unit_shift) and c.signature.exec_unit_shift != analog_shift)
        diff_prob = int(bool(c.origin.problem) and c.origin.problem.lower() != analog_prob)
        if escalate:
            diff_model = int(bool(c.origin.model_family) and c.origin.model_family != worker_model.lower())
            diff_shift = int(bool(c.signature.exec_unit_shift)
                             and c.signature.exec_unit_shift != (worker_sig.exec_unit_shift or analog_shift))
            return (diff_model + diff_shift, diff_shift, diff_model, diff_prob, m["score"])
        return (diff_model, diff_shift, diff_prob, m["score"])

    ortho_pool = [
        (m, c) for m, c in scored_pool
        if c.crystal_id not in used_ids and m["score"] >= max(0.25, min_score - 0.12)
        and (c.kind == "dead_end_boundary" or not c.utility_stats.cold_pool)
    ]
    ortho_pool.sort(key=_orthogonality_key, reverse=True)
    orthogonal_seed = ortho_pool[0] if ortho_pool else None

    return {
        "working_analog": working_analog,
        "dead_end_boundary": dead_end_boundary,
        "orthogonal_seed": orthogonal_seed,
        "top_score": working_analog[0]["score"] if working_analog else (
            dead_end_boundary[0]["score"] if dead_end_boundary else (
                orthogonal_seed[0]["score"] if orthogonal_seed else 0.0
            )
        ),
    }


def format_whisper_card(
    whisper_id: str,
    problem: str,
    worker_sig: BottleneckSignature,
    triad: dict[str, Any],
    *,
    max_bytes: int = WHISPER_MAX_BYTES,
) -> dict[str, Any] | None:
    """Render a Contrastive Triad WhisperCard strictly within ``<= max_bytes`` (default 1620 B / ~450 tokens)."""
    slots: list[tuple[str, ThoughtCrystal, dict[str, Any]]] = []
    for slot_key, label in (
        ("working_analog", "Working Analog"),
        ("dead_end_boundary", "Dead-End Boundary"),
        ("orthogonal_seed", "Orthogonal Seed"),
    ):
        item = triad.get(slot_key)
        if item is not None:
            meta, crystal = item
            slots.append((label, crystal, meta))
    if not slots:
        return None

    limit = max(360, min(int(max_bytes), WHISPER_MAX_BYTES))
    cids = [c.crystal_id for _lbl, c, _m in slots]
    head = f"[whisper {whisper_id} · cross-pollination · {problem} · sig: {worker_sig.compact_label()}]"
    ids_arg = ",".join(f'"{cid}"' for cid in cids)
    foot = (
        f"-> Non-binding leads (verify via local probe). Full chain: .parhelion/dossier/collective.md "
        f"or parhelion_recall(scope=\"collective\", ids=[{ids_arg}])."
    )

    def _render_with_slot_cap(body_cap: int, trigger_cap: int) -> str:
        lines = [head]
        for idx, (label, c, _m) in enumerate(slots, start=1):
            src = c.origin.problem or c.origin.model_family or "collective"
            ev = c.evidence.tier
            lines.append(f"{idx}. [{label} · {ev} · {src}/{c.crystal_id}]")
            if label == "Dead-End Boundary":
                pit = c.boundary_and_pitfall or c.thought_template
                lines.append(f"   Guard: {clip_utf8(pit, body_cap)}")
                if c.trigger_condition and trigger_cap >= 40:
                    lines.append(f"   When: {clip_utf8(c.trigger_condition, trigger_cap)}")
            elif label == "Orthogonal Seed":
                via = f" ({c.origin.model_family})" if c.origin.model_family else ""
                lines.append(f"   Spark{via}: {clip_utf8(c.thought_template, body_cap)}")
                if c.boundary_and_pitfall and trigger_cap >= 40:
                    lines.append(f"   Bound: {clip_utf8(c.boundary_and_pitfall, trigger_cap)}")
            else:
                metric = f" ({c.evidence.metric})" if c.evidence.metric else ""
                lines.append(f"   Template: {clip_utf8(c.thought_template + metric, body_cap)}")
                if c.trigger_condition and trigger_cap >= 40:
                    lines.append(f"   Trigger: {clip_utf8(c.trigger_condition, trigger_cap)}")
        lines.append(foot)
        return "\n".join(lines)

    # Iteratively tighten slot body budgets until strictly <= limit bytes (preserving head, all 3 slots, and footer)
    text = _render_with_slot_cap(260, 120)
    for body_cap, trig_cap in ((210, 96), (170, 76), (140, 60), (110, 44), (96, 0), (72, 0), (56, 0)):
        if len(text.encode("utf-8")) <= limit:
            break
        text = _render_with_slot_cap(body_cap, trig_cap)

    if len(text.encode("utf-8")) > limit:
        # Preserve head & foot, clip middle lines proportionally
        lines = text.splitlines()
        while len("\n".join(lines).encode("utf-8")) > limit and len(lines) > 2:
            longest = max(range(1, len(lines) - 1), key=lambda i: len(lines[i].encode("utf-8")))
            cur_b = len(lines[longest].encode("utf-8"))
            if cur_b <= 32:
                break
            lines[longest] = clip_utf8(lines[longest], max(32, cur_b - 24))
        text = "\n".join(lines)
        if len(text.encode("utf-8")) > limit:
            text = clip_utf8(text, limit)

    raw_bytes = len(text.encode("utf-8"))
    return {
        "whisper_id": whisper_id,
        "problem": problem,
        "signature": worker_sig.to_dict(),
        "crystal_ids": cids,
        "slots": {
            slot_key: triad[slot_key][1].crystal_id
            for slot_key in ("working_analog", "dead_end_boundary", "orthogonal_seed")
            if triad.get(slot_key) is not None
        },
        "top_score": triad["top_score"],
        "text": text,
        "bytes": raw_bytes,
        "est_tokens": estimate_tokens(text),
        "dossier": ".parhelion/dossier/collective.md",
    }


def build_whisper_for_worker(
    ws: Path | str,
    problem: str,
    *,
    agent_id: str = "",
    worker_model: str = "",
    worker_sig: BottleneckSignature | None = None,
    triage: dict[str, Any] | None = None,
    rows: list[dict[str, Any]] | None = None,
    exps: list[dict[str, Any]] | None = None,
    stuck_info: dict[str, Any] | None = None,
    ignore_cooldown: bool = False,
    ignore_streak: bool = False,
    record_delivery: bool = False,
    now: datetime.datetime | None = None,
) -> dict[str, Any] | None:
    """Build (and optionally record delivery of) a Contrastive WhisperCard for a worker."""
    s = _memory_settings()
    if not s.get("enabled", True) or not s.get("whisper_enabled", True):
        return None
    cur_now = now or _cfg.utc_now()
    if cur_now.tzinfo is None:
        cur_now = cur_now.replace(tzinfo=datetime.timezone.utc)

    state = read_whisper_state(ws)
    seat_state = state.get(agent_id) if (agent_id and isinstance(state.get(agent_id), dict)) else {}

    # Guard 1: 20-min cooldown per worker
    cooldown_min = float(s.get("whisper_cooldown_min") or 20)
    if agent_id and not ignore_cooldown and _in_cooldown(seat_state, cooldown_min=cooldown_min, now=cur_now):
        return None

    # Gather worker ledger rows & experiments if not provided
    if rows is None:
        try:
            from ..ledger import store as lstore
            rows = lstore.read_problem(Path(ws), problem)
        except Exception:
            rows = []
    own_rows = [r for r in (rows or []) if not agent_id or r.get("worker") == agent_id]
    if exps is None:
        exps = [r for r in own_rows if r.get("type") == "experiment"]

    # Guard 2: Silent while worker is on an active improvement streak
    streak_guard = float(s.get("streak_speedup_guard") or 1.05)
    if not ignore_streak and is_on_improvement_streak(exps, streak_guard=streak_guard):
        return None

    sig = worker_sig or extract_worker_signature(
        ws, problem, agent_id=agent_id, triage=triage, rows=rows, stuck_info=stuck_info
    )
    crystals = load_crystals(ws, status="active")
    if not crystals:
        return None

    seen_ids = set(seat_state.get("seen_crystal_ids") or []) if agent_id and not ignore_cooldown else set()
    recent_texts = [
        " ".join(str(r.get(k) or "") for k in ("claim", "why", "approach", "actionable_next"))
        for r in own_rows[-10:]
    ]

    triad = select_contrastive_triad(
        crystals,
        sig,
        worker_problem=problem,
        worker_model=worker_model,
        seen_ids=seen_ids,
        recent_ledger_texts=recent_texts,
        min_score=float(s.get("whisper_min_score") or 0.45),
        jaccard_max=float(s.get("novelty_jaccard_max") or 0.75),
        decay_lambda=float(s.get("pheromone_decay_lambda") or 0.03),
        now=cur_now,
        stuck_class=str((stuck_info or {}).get("class") or ""),
        ws=ws,
    )
    if not any(triad.get(k) for k in ("working_analog", "dead_end_boundary", "orthogonal_seed")):
        return None

    next_num = int(state.get("_seq") or 0) + 1
    whisper_id = f"W-{next_num}"
    max_bytes = int(s.get("whisper_max_bytes") or WHISPER_MAX_BYTES)
    card = format_whisper_card(whisper_id, problem, sig, triad, max_bytes=max_bytes)
    if card is None:
        return None

    if record_delivery and agent_id:
        ts = cur_now.isoformat(timespec="seconds")
        with locked(ws) as base:
            doc = read_whisper_state(ws)
            seq = int(doc.get("_seq") or 0) + 1
            wid = f"W-{seq}"
            cur_seat = dict(doc.get(agent_id) or {})
            if not ignore_cooldown and _in_cooldown(cur_seat, cooldown_min=cooldown_min, now=cur_now):
                return None
            if wid != whisper_id:
                card = format_whisper_card(wid, problem, sig, triad, max_bytes=max_bytes)
            doc["_seq"] = seq
            seen_list = list(dict.fromkeys([*(cur_seat.get("seen_crystal_ids") or []), *card["crystal_ids"]]))[-60:]
            cur_seat["last_delivered_at"] = ts
            cur_seat["seen_crystal_ids"] = seen_list
            cur_seat["active_whisper"] = {
                "whisper_id": wid,
                "problem": problem,
                "crystal_ids": list(card["crystal_ids"]),
                "delivered_at": ts,
                "status": "delivered",
                "attributed": False,
            }
            doc[agent_id] = cur_seat
            _write_whisper_state(base, doc)
            _append_whisper_log(base, {
                "event": "delivered",
                "whisper_id": wid,
                "agent_id": agent_id,
                "problem": problem,
                "crystal_ids": list(card["crystal_ids"]),
                "bytes": card["bytes"],
                "top_score": card["top_score"],
            })
        guard(graph_store.record_delivery, ws, whisper_id=wid, agent_id=agent_id, problem=problem,
              worker_model=worker_model, stuck_class=str((stuck_info or {}).get("class") or ""),
              crystal_ids=card["crystal_ids"], tokens_est=card["est_tokens"], delivered_at=ts, crystals=crystals)
        guard(on_delivery, ws, card["crystal_ids"], agent_id=agent_id, problem=problem, now=cur_now)

    return card


def get_active_whisper(ws: Path | str, agent_id: str) -> dict[str, Any] | None:
    if not agent_id:
        return None
    seat = read_whisper_state(ws).get(agent_id)
    if not isinstance(seat, dict):
        return None
    active = seat.get("active_whisper")
    return dict(active) if isinstance(active, dict) else None


def record_guide_delivery(ws: Path | str, agent_id: str, problem: str, card: dict[str, Any]) -> None:
    """Account for a stuck guide's memory teaser when it actually reaches the worker."""
    seed = card["memory_seed"]
    ids = card["crystal_ids"]
    inserted = graph_store.record_delivery(
        ws, whisper_id=card["card_id"], agent_id=agent_id, problem=problem,
        worker_model=seed["worker_model"], stuck_class=card["class"], crystal_ids=ids,
        tokens_est=seed["tokens_est"], delivered_at=card["delivered_at"], crystals=load_crystals(ws),
    )
    if inserted:
        guard(on_delivery, ws, ids, agent_id=agent_id, problem=problem)


def mark_whisper_attributed(
    ws: Path | str,
    agent_id: str,
    whisper_id: str,
    *,
    outcome: str,
    ref: str = "",
    speedup: float | None = None,
    now: datetime.datetime | None = None,
) -> None:
    if not agent_id or not whisper_id:
        return
    with locked(ws) as base:
        doc = read_whisper_state(ws)
        seat = doc.get(agent_id)
        if not isinstance(seat, dict):
            return
        active = seat.get("active_whisper")
        if not isinstance(active, dict) or active.get("whisper_id") != whisper_id:
            return
        active["status"] = outcome
        active["attributed"] = True
        if ref:
            active["ref"] = ref
        if speedup is not None:
            active["speedup"] = round(float(speedup), 4)
        seat["active_whisper"] = active
        doc[agent_id] = seat
        _write_whisper_state(base, doc)
        _append_whisper_log(base, {
            "event": "outcome",
            "whisper_id": whisper_id,
            "agent_id": agent_id,
            "outcome": outcome,
            "crystal_ids": list(active.get("crystal_ids") or []),
            "ref": ref,
            "speedup": speedup,
        })
        guard(graph_store.attribute_delivery, ws, agent_id, whisper_id, outcome=outcome, speedup=speedup,
              attributed_at=(now or _cfg.utc_now()).isoformat(timespec="seconds"))


__all__ = [
    "build_whisper_for_worker",
    "format_whisper_card",
    "get_active_whisper",
    "is_on_improvement_streak",
    "mark_whisper_attributed",
    "read_whisper_state",
    "select_contrastive_triad",
]
