"""Dossier collective.md projection, Startup Pack Collective Seeds, and parhelion_recall(scope='collective')."""
from __future__ import annotations

import datetime
import re
from pathlib import Path
from typing import Any

from .. import config as _cfg
from .crystals import load_crystals
from .schema import (
    WHISPER_MAX_BYTES,
    BottleneckSignature,
    ThoughtCrystal,
    clip_utf8,
    estimate_tokens,
)
from .signature import extract_worker_signature, score_crystal_for_worker
from .whisper import format_whisper_card, select_contrastive_triad

COLLECTIVE_MD_MAX_BYTES = 1600
_QUERY_TOK = re.compile(r"[a-z0-9_-]{2,}|[\u4e00-\u9fff]{2,}", re.I)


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


def render_collective_md(
    ws: Path | str,
    problem: str,
    *,
    worker_sig: BottleneckSignature | None = None,
    triage: dict[str, Any] | None = None,
    rows: list[dict[str, Any]] | None = None,
    max_bytes: int | None = None,
    now: datetime.datetime | None = None,
) -> str:
    """Render concise ``.parhelion/dossier/collective.md`` (< 1.6 KB progressive disclosure index)."""
    s = _memory_settings()
    limit = int(max_bytes or s.get("collective_md_max_bytes") or COLLECTIVE_MD_MAX_BYTES)
    crystals = load_crystals(ws, status="active", include_cold=True)
    sig = worker_sig or extract_worker_signature(ws, problem, triage=triage, rows=rows)

    header = [
        f"# Collective Thought Mesh · {problem}",
        f"sig: `{sig.compact_label()}` · active crystals: {len(crystals)} · drill-down: "
        '`parhelion_recall(scope="collective", ids=["TC-..."])`',
        "",
    ]
    if not crystals:
        return "\n".join(header + ["No collective crystals recorded yet."]) + "\n"

    scored = [
        (score_crystal_for_worker(c, sig, worker_problem=problem, now=now), c)
        for c in crystals
    ]
    scored.sort(key=lambda pair: (-pair[0]["score"], -pair[0]["sim"], pair[1].crystal_id))

    analogs = [(m, c) for m, c in scored if c.kind in ("analog_template", "pivot", "near_miss")][:3]
    guards = [(m, c) for m, c in scored if c.kind in ("dead_end_boundary", "micro_cliff")][:2]
    picked_ids = {c.crystal_id for _, c in (*analogs, *guards)}
    seeds = [(m, c) for m, c in scored if c.crystal_id not in picked_ids][:2]

    def _fmt_item(m: dict[str, Any], c: ThoughtCrystal, body_cap: int) -> str:
        src = c.origin.problem or "fleet"
        ev = c.evidence.tier
        text = c.boundary_and_pitfall if c.kind in ("dead_end_boundary", "micro_cliff") and c.boundary_and_pitfall else c.thought_template
        return (
            f"- `{c.crystal_id}` [{c.kind} · {ev} · {src} · s={m['score']:.2f}] "
            f"{clip_utf8(text, body_cap)}"
        )

    def _assemble(body_cap: int) -> str:
        lines = list(header)
        lines.append("## Working Analogs")
        lines.extend([_fmt_item(m, c, body_cap) for m, c in analogs] or ["- none"])
        lines.append("")
        lines.append("## Dead-End & Hardware Boundaries")
        lines.extend([_fmt_item(m, c, body_cap) for m, c in guards] or ["- none"])
        if seeds:
            lines.append("")
            lines.append("## Orthogonal Seeds")
            lines.extend([_fmt_item(m, c, body_cap) for m, c in seeds])
        return "\n".join(lines) + "\n"

    text = _assemble(160)
    for cap in (130, 104, 80, 60):
        if len(text.encode("utf-8")) <= limit:
            break
        text = _assemble(cap)
    if len(text.encode("utf-8")) > limit:
        text = clip_utf8(text, limit - 1) + "\n"
    return text


def render_startup_seeds(
    ws: Path | str,
    problem: str,
    *,
    worker_model: str = "",
    rows: list[dict[str, Any]] | None = None,
    max_bytes: int | None = None,
    now: datetime.datetime | None = None,
) -> str:
    """Render concise Startup Pack Collective Seeds (<= 450 tokens / 1620 bytes)."""
    s = _memory_settings()
    if not s.get("enabled", True):
        return ""
    crystals = load_crystals(ws, status="active", include_cold=False)
    if not crystals:
        return ""
    sig = extract_worker_signature(ws, problem, rows=rows)
    triad = select_contrastive_triad(
        crystals,
        sig,
        worker_problem=problem,
        worker_model=worker_model,
        min_score=max(0.30, float(s.get("whisper_min_score") or 0.45) - 0.10),
        now=now,
    )
    limit = min(WHISPER_MAX_BYTES, int(max_bytes or s.get("startup_seed_max_bytes") or WHISPER_MAX_BYTES))
    card = format_whisper_card("SEED", problem, sig, triad, max_bytes=limit)
    if not card:
        return ""
    return "Collective Seeds (cross-problem thought crystals):\n" + card["text"]


def recall_collective(
    ws: Path | str,
    *,
    query: str = "",
    ids: list[str] | None = None,
    problem: str = "",
    kind: str = "",
    include_refuted: bool = False,
    limit: int = 12,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Full crystal drill-down for ``parhelion_recall(scope="collective")``."""
    all_crystals = load_crystals(ws, include_cold=True)
    by_id = {c.crystal_id.lower(): c for c in all_crystals}
    cap = max(1, min(40, int(limit or 12)))

    # 1. Exact ID drill-down (returns full details + linked crystals, including refuted if asked by ID)
    wanted_ids = [str(x).strip().lower() for x in (ids or []) if str(x).strip()]
    if wanted_ids:
        found: list[dict[str, Any]] = []
        for cid in wanted_ids:
            c = by_id.get(cid)
            if c is not None:
                found.append(c.to_dict())
        return {
            "ok": True,
            "scope": "collective",
            "query": query,
            "ids": list(ids or []),
            "count": len(found),
            "results": found[:cap],
        }

    # 2. Filtered + hybrid keyword & 7-dim signature search
    q_terms = {t.lower() for t in _QUERY_TOK.findall(str(query or ""))}
    worker_sig = extract_worker_signature(ws, problem) if problem else None

    scored: list[tuple[float, ThoughtCrystal]] = []
    for c in all_crystals:
        if not include_refuted and not c.is_active:
            continue
        if kind and c.kind != kind.strip().lower():
            continue

        blob = " ".join([
            c.crystal_id,
            c.kind,
            c.title,
            c.origin.problem,
            c.thought_template,
            c.trigger_condition,
            c.boundary_and_pitfall,
            " ".join(c.tags),
            " ".join(c.signature.bottlenecks),
            c.signature.exec_unit_shift,
            c.signature.memory_pattern,
        ]).lower()

        lex_score = 0.0
        if q_terms:
            hits = sum(1 for tok in q_terms if tok in blob)
            if hits == 0 and not worker_sig:
                continue
            lex_score = hits / len(q_terms)

        sig_score = 0.0
        if worker_sig is not None:
            sig_score = score_crystal_for_worker(c, worker_sig, worker_problem=problem, now=now)["score"]

        if q_terms and worker_sig is not None:
            total = 0.55 * lex_score + 0.45 * sig_score
        elif q_terms:
            total = 0.75 * lex_score + 0.25 * c.pheromone_weight
        elif worker_sig is not None:
            total = sig_score
        else:
            total = 0.65 * c.pheromone_weight + 0.35 * c.evidence.weight

        if q_terms and lex_score == 0.0 and total < 0.35:
            continue
        scored.append((round(total, 4), c))

    scored.sort(key=lambda pair: (-pair[0], pair[1].crystal_id))
    results = [{**c.to_dict(), "match_score": sc} for sc, c in scored[:cap]]
    return {
        "ok": True,
        "scope": "collective",
        "problem": problem,
        "query": query,
        "count": len(results),
        "total_crystals": len(all_crystals),
        "results": results,
    }


def write_workspace_collective_md(
    ws: Path | str,
    problem: str = "Fleet",
    *,
    target_dir: Path | str | None = None,
    max_bytes: int | None = None,
) -> Path:
    """Write ``.parhelion/dossier/collective.md`` atomically to a worktree or workspace root."""
    root = Path(target_dir).expanduser().resolve() if target_dir else Path(ws).expanduser().resolve()
    dossier_dir = root / ".parhelion" / "dossier"
    dossier_dir.mkdir(parents=True, exist_ok=True)
    gi = dossier_dir / ".gitignore"
    if not gi.is_file():
        gi.write_text("*\n", encoding="utf-8")
    text = render_collective_md(ws, problem, max_bytes=max_bytes)
    out = dossier_dir / "collective.md"
    out.write_text(text, encoding="utf-8")
    return out


__all__ = [
    "COLLECTIVE_MD_MAX_BYTES",
    "recall_collective",
    "render_collective_md",
    "render_startup_seeds",
    "write_workspace_collective_md",
]
