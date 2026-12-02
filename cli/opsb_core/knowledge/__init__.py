"""Self-Evolving 5-Pillar Knowledge Base package (`breakthrough` + `snippets` + `hardware` + `community`)."""
from __future__ import annotations

from .audit import get_kb_evolution_history, revert_event, rollback_last
from .evolution import compute_confidence, promote_entry, record_kb_entry, record_kb_feedback, validate_evidence
from .migration import classify_community_entry_is_hardware, migrate_evidence_classes, migrate_hardware_entries_from_community
from .projection import project_readonly_skills
from .query import (
    DEFAULT_EVIDENCE_CLASS, EVIDENCE_CLASSES, STRONG_EVIDENCE_CLASSES, VALID_CATEGORIES,
    evidence_composition, format_prompt_cache_digest, get_kb_entry, has_strong_evidence, list_kb_entries, query_kb,
)
from .seeding import ensure_triad_kb_seeded
from .store import (
    DEMOTE_MIN_FAILS,
    PROMOTE_MIN_DELTA_RAW,
    PROMOTE_MIN_SPEEDUP,
    VALID_PILLARS,
    VALID_PORTABILITIES,
    VALID_REGIMES,
    VALID_STATUSES,
    VALID_VERDICTS,
    WRITABLE_PILLARS,
    resolve_parhelion_home,
    triad_kb_dirs,
)

__all__ = [
    "DEFAULT_EVIDENCE_CLASS",
    "DEMOTE_MIN_FAILS",
    "EVIDENCE_CLASSES",
    "STRONG_EVIDENCE_CLASSES",
    "VALID_CATEGORIES",
    "PROMOTE_MIN_DELTA_RAW",
    "PROMOTE_MIN_SPEEDUP",
    "VALID_PILLARS",
    "VALID_PORTABILITIES",
    "VALID_REGIMES",
    "VALID_STATUSES",
    "VALID_VERDICTS",
    "WRITABLE_PILLARS",
    "classify_community_entry_is_hardware",
    "compute_confidence",
    "evidence_composition",
    "ensure_triad_kb_seeded",
    "format_prompt_cache_digest",
    "get_kb_entry",
    "get_kb_evolution_history",
    "has_strong_evidence",
    "list_kb_entries",
    "migrate_evidence_classes",
    "migrate_hardware_entries_from_community",
    "project_readonly_skills",
    "promote_entry",
    "query_kb",
    "record_kb_entry",
    "record_kb_feedback",
    "resolve_parhelion_home",
    "revert_event",
    "rollback_last",
    "triad_kb_dirs",
    "validate_evidence",
]
