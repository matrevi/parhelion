"""Parhelion v5.3 Collective Thought & Memory Mesh (CTMM).

Submodules (stdlib, hot-reload safe):
- ``schema``      ThoughtCrystal & 7-dim BottleneckSignature dataclasses + <=180-token cap;
- ``crystals``    Atomic JSONL store + Mem0 consolidation (ADD/UPDATE/REFUTE/NOOP) + Graphiti bi-temporal refutation;
- ``signature``   7-dim BottleneckSignature extraction & cross-problem structural similarity scoring;
- ``distiller``   Inflection detection and bounded model/deterministic extraction;
- ``async_distiller``  Persistent event queue and background execution;
- ``graph_store``  SQLite WAL temporal graph and card outcomes;
- ``bandit``      Cross-model and execution-unit routing from resolved deliveries;
- ``api``         Shared CLI/HTTP views and crystal mutations;
- ``whisper``     Contrastive Triad WhisperCard builder (<=450 tokens / 1620 B) + cooldown/streak/novelty guards;
- ``stigmergy``   Pheromone updates, exponential decay, refutation->dead_end derivation, >=2-problem KB promotion;
- ``projection``  ``.parhelion/dossier/collective.md``, Startup Pack seeds, and ``parhelion_recall(scope="collective")``.
"""
from __future__ import annotations

from typing import Any

from .crystals import (
    consolidate_crystal,
    crystals_path,
    get_crystal,
    load_crystals,
    memory_root,
    refute_crystal,
    save_crystal,
    update_crystal,
)
from .distiller import (
    detect_inflection,
    deterministic_distill,
    distill_event,
    distill_from_ledger_row,
    resolve_distiller_target,
    slice_context_window,
)
from .projection import (
    recall_collective,
    render_collective_md,
    render_startup_seeds,
    write_workspace_collective_md,
)
from .schema import (
    CRYSTAL_KINDS,
    CRYSTAL_MAX_TOKENS,
    EVIDENCE_TIERS,
    TEMPORAL_STATUSES,
    WHISPER_MAX_BYTES,
    WHISPER_MAX_TOKENS,
    BottleneckSignature,
    CrystalEvidence,
    CrystalOrigin,
    CrystalTemporal,
    ThoughtCrystal,
    UtilityStats,
    estimate_tokens,
)
from .signature import (
    extract_signature_from_text,
    extract_worker_signature,
    score_crystal_for_worker,
    signature_similarity,
)
from .stigmergy import (
    apply_time_decay,
    on_delivery,
    on_outcome,
    promote_to_kb,
    recompute_pheromone,
)
from .whisper import (
    build_whisper_for_worker,
    format_whisper_card,
    get_active_whisper,
    is_on_improvement_streak,
    mark_whisper_attributed,
    select_contrastive_triad,
)


def settings(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """``collective_memory`` config merged over ``config.DEFAULT_CONFIG`` defaults."""
    from .. import config as _cfg
    base = dict(_cfg.DEFAULT_CONFIG.get("collective_memory") or {})
    try:
        doc = cfg if cfg is not None else _cfg.ConfigRepository.load()
    except Exception:
        doc = {}
    section = doc.get("collective_memory") if isinstance(doc, dict) else None
    if isinstance(section, dict):
        base.update(section)
    return base


__all__ = [
    "CRYSTAL_KINDS",
    "CRYSTAL_MAX_TOKENS",
    "EVIDENCE_TIERS",
    "TEMPORAL_STATUSES",
    "WHISPER_MAX_BYTES",
    "WHISPER_MAX_TOKENS",
    "BottleneckSignature",
    "CrystalEvidence",
    "CrystalOrigin",
    "CrystalTemporal",
    "ThoughtCrystal",
    "UtilityStats",
    "apply_time_decay",
    "build_whisper_for_worker",
    "consolidate_crystal",
    "crystals_path",
    "detect_inflection",
    "deterministic_distill",
    "distill_event",
    "distill_from_ledger_row",
    "estimate_tokens",
    "extract_signature_from_text",
    "extract_worker_signature",
    "format_whisper_card",
    "get_active_whisper",
    "get_crystal",
    "is_on_improvement_streak",
    "load_crystals",
    "mark_whisper_attributed",
    "memory_root",
    "on_delivery",
    "on_outcome",
    "promote_to_kb",
    "recall_collective",
    "recompute_pheromone",
    "refute_crystal",
    "render_collective_md",
    "render_startup_seeds",
    "resolve_distiller_target",
    "save_crystal",
    "score_crystal_for_worker",
    "select_contrastive_triad",
    "settings",
    "signature_similarity",
    "slice_context_window",
    "update_crystal",
    "write_workspace_collective_md",
]
