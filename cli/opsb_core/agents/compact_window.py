"""When to compact (4.2 C #7, 5.0.5): at a judgement or a stage boundary, not only when the window fills.

Three boundaries trigger a compaction:

``test_terminal``   a ``standard`` or ``final`` ``test`` run of this worker reached a terminal
                    state (lightweight ``build``, ``probe`` and ``smoke`` runs do not trigger compaction);
``judged``          a judge receipt arrived (a hypothesis just got its conclusion);
``stage_boundary``  the worker filed a stage report (``agent_report``).

A boundary only acts once the context is at least ``agents.compact_floor_percent`` of the threshold
(default 40%), so a worker does not pay for a handoff after every short turn. Boundary compaction is
also skipped after ``squad_turn`` (peer message replies). ``compact_threshold`` stays the hard
ceiling: at the threshold the context is compacted whatever the boundary. A compaction never starts
while a tool call is running, because the handoff prompt would race the running call.
"""
from __future__ import annotations

from typing import Any

from .. import config as _cfg

BOUNDARIES = ("test_terminal", "judged", "stage_boundary")
COMPACT_TEST_LEVELS = frozenset({"standard", "final"})
FLOOR_PERCENT = 40
FLOOR_MIN = 10
FLOOR_MAX = 100
DEFAULT_CONTEXT_WINDOW = 200_000
DEFAULT_PERCENT = 70


def is_test_boundary(record: dict[str, Any] | None) -> bool:
    """Whether a finished test record qualifies for ``test_terminal`` boundary compaction."""
    if not isinstance(record, dict) or record.get("build_only"):
        return False
    return str(record.get("level") or "").strip().lower() in COMPACT_TEST_LEVELS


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


def floor_percent(cfg: dict[str, Any] | None = None) -> int:
    """``agents.compact_floor_percent`` (default 40), clamped to 10..100."""
    try:
        doc = cfg if cfg is not None else _cfg.ConfigRepository.load()
    except Exception:
        doc = {}
    agents = (doc or {}).get("agents") if isinstance(doc, dict) else None
    value = agents.get("compact_floor_percent") if isinstance(agents, dict) else None
    try:
        return max(FLOOR_MIN, min(FLOOR_MAX, int(value)))
    except (TypeError, ValueError):
        return FLOOR_PERCENT


def should_compact(tokens: int | None, window: int | None, *, boundary: str = "", cfg: dict[str, Any] | None = None,
                   tool_in_flight: bool = False, percent: int | None = None,
                   threshold: int | None = None, squad_turn: bool = False) -> tuple[bool, str]:
    """``(compact?, reason)`` for the current context; ``threshold`` defaults to ``compact_threshold``."""
    if tool_in_flight:
        return False, "tool_in_flight"
    if threshold is None:
        threshold = compact_threshold(window, cfg)
    used = int(tokens or 0)
    if used >= int(threshold) or int(percent or 0) >= DEFAULT_PERCENT:
        return True, "hard_cap"
    if squad_turn:
        return False, "squad_turn"
    floor = int(threshold) * floor_percent(cfg) // 100
    if used < floor:
        return False, "below_floor"
    if str(boundary or "") in BOUNDARIES:
        return True, str(boundary)
    return False, "no_boundary"
