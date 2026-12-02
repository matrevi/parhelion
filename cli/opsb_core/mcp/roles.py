"""Role policy, tool names, and discovery for the MCP catalog."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from .schemas import TOOL_SCHEMAS

VALID_ROLES = ("orchestrator", "worker")
#: Worker subroles (4.3 P26 item 3, 5.0 WP5, 5.1 WP2). They narrow the worker table and are the only
#: permission boundary: every MCP tool call passes through this registry, whatever the driver.
WORKER_SUBROLES = ("recon", "knowledge", "scout", "architect", "bench_calibrator", "bench_reviewer")
SUBROLE_ALIASES: dict[str, str] = {
    "bench-reviewer": "bench_reviewer",
    "bench-author": "bench_calibrator",
    "bench_author": "bench_calibrator",
    "calibration": "bench_calibrator",
    "harness": "bench_calibrator",
    "doc_scout": "scout",
    "doc-scout": "scout",
    "kb_harvester": "knowledge",
    "kb-harvester": "knowledge",
}
WORKER_ROLES = ("worker",) + WORKER_SUBROLES
#: Tools a subrole does not get at all. ``recon`` and ``architect`` keep ``submit_gate`` for previews only.
SUBROLE_DENIED: dict[str, frozenset[str]] = {
    "recon": frozenset({
        "seat_source",
        "test", "test_wait", "test_cancel", "test_plan",
        "escape_rebind", "escape_reproducer", "suite_propose",
    }),
    # 4.4 P34 / 5.1 WP2: a doc scout reads docs and platform views; writes insights via note only.
    "scout": frozenset({
        "seat_source",
        "test", "test_wait", "test_cancel", "test_plan",
        "escape_rebind", "escape_reproducer", "submit_gate",
        "kb_record", "kb_feedback", "suite_propose",
        "bench_diagnose", "pmu_card", "elf_cold3_check",
    }),
    # 5.1 WP2: knowledge harvester records quarantined unverified KB drafts; no tests/submit/suite mutations.
    "knowledge": frozenset({
        "seat_source",
        "test", "test_wait", "test_cancel", "test_plan",
        "escape_rebind", "escape_reproducer", "submit_gate",
        "bench_diagnose", "pmu_card", "elf_cold3_check",
        "suite_propose",
    }),
    # 5.0 WP5: architect inspects freely and runs probe/smoke/build_only tests, but never rebinds escapes or submits.
    "architect": frozenset({
        "escape_rebind", "escape_reproducer", "test_plan",
        "suite_propose",
    }),
    # 5.1 WP2: bench_calibrator diagnoses, runs committed-SHA tests, and proposes append-only local/* variants.
    "bench_calibrator": frozenset({
        "submit_gate",
        "escape_rebind",
        "escape_reproducer",
        "kb_record",
        "kb_feedback",
        "test_plan",
    }),
}
SUBROLE_DENIED["bench_reviewer"] = SUBROLE_DENIED["bench_calibrator"]

TOOL_ALIASES: dict[str, str] = {f"parhelion_{schema['name']}": schema["name"] for schema in TOOL_SCHEMAS}

_TOOL_ROLES: dict[str, tuple[str, ...]] = {t["name"]: tuple(t.get("roles") or VALID_ROLES) for t in TOOL_SCHEMAS}
_HIDDEN_FOR_ROLES: dict[str, tuple[str, ...]] = {
    t["name"]: tuple(t.get("hidden_for_roles") or ())
    for t in TOOL_SCHEMAS
}


def canonical_tool_name(name: str) -> str:
    return TOOL_ALIASES.get(name, name)


def normalize_role(role: str | None) -> str:
    label = "orchestrator" if role is None else str(role).strip().lower()
    return SUBROLE_ALIASES.get(label, label)


def tool_allowed(name: str, role: str | None = None) -> bool:
    """Whether a normalized role sees ``name``; a subrole sees the worker table (+ subrole-specific tools) minus its deny list."""
    name = canonical_tool_name(name)
    roles = _TOOL_ROLES.get(name)
    if roles is None:
        return False
    norm = normalize_role(role)
    if norm in WORKER_SUBROLES:
        return (norm in roles or "worker" in roles) and name not in SUBROLE_DENIED[norm]
    return norm in roles


def is_tool_allowed_for_role(name: str, role: str | None = None) -> bool:
    return tool_allowed(name, role)


def list_tool_schemas(role: str | None = None, *, all_roles: bool = False) -> list[dict[str, Any]]:
    """Public tool schemas for a role, or the full catalog for CLI discovery."""
    norm = normalize_role(role)
    return [
        {k: t[k] for k in ("name", "description", "inputSchema", "annotations") if k in t}
        for t in TOOL_SCHEMAS
        if all_roles or (tool_allowed(t["name"], norm) and norm not in _HIDDEN_FOR_ROLES.get(t["name"], ()))
    ]


_SUBROLE_CACHE: dict[tuple[str, str], str] = {}


def worker_subrole(workspace: Path | None, agent_id: str | None) -> str:
    """The subrole of a worker seat, read from its bus record's role label ("" when plain or unknown).

    A seat is spawned with its role label (``recon``, ``knowledge``, ``integrator``, ...), so the bus
    record is what makes the filter effective without threading a role through every driver.
    """
    if workspace is None or not agent_id:
        return ""
    key = (str(Path(workspace).expanduser().resolve()), str(agent_id))
    if key in _SUBROLE_CACHE:
        return _SUBROLE_CACHE[key]
    role = ""
    try:
        from ..agents.bus_store import AgentBusStore

        record = AgentBusStore(Path(key[0])).get_agent(key[1]) or {}
        label = str(record.get("role_label") or "").strip().lower()
        mapped = SUBROLE_ALIASES.get(label, label)
        role = mapped if mapped in WORKER_SUBROLES else ""
    except Exception:
        role = ""
    _SUBROLE_CACHE[key] = role
    return role
