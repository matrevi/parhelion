"""Role-scoped MCP tool registry assembling bench, KB, and Multi-Harness Agent Mesh tools."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from .handlers_agents import (
    tool_agent_inbox,
    tool_agent_messages,
    tool_agent_peek,
    tool_agent_report,
    tool_agent_send,
    tool_agent_spawn,
    tool_agent_stop,
    tool_agent_wait,
    tool_harness_pool,
    tool_sprint_start,
    tool_squad,
    tool_wait,
)
from .handlers_board import (
    tool_approval,
    tool_board_post,
    tool_board_read,
    tool_board_wait,
    tool_outbox,
    tool_reviewer_gate,
    tool_timer,
    tool_war_room,
)
from .handlers_bench import (
    tool_bench_diagnose,
    tool_elf_cold3_check,
    tool_pmu_card,
    tool_status,
    tool_submit_gate,
    tool_suite_propose,
    tool_suite_update,
    tool_test,
    tool_test_cancel,
    tool_test_plan,
    tool_test_wait,
)
from .handlers_ledger import (
    tool_ledger,
    tool_note,
    tool_recall,
)
from .handlers_report import tool_report
from .spill_read import tool_spill_read
from .handlers_escape import (
    tool_escape_rebind,
    tool_escape_reproducer,
    tool_escape_status,
)
from .handlers_kb import (
    tool_kb_feedback,
    tool_kb_query,
    tool_kb_record,
)
from .handlers_xray import tool_inspect
from .schemas import TOOL_SCHEMAS
from .seat_source import read_seat_source

ToolHandler = Callable[[dict[str, Any], Path], dict[str, Any]]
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
#: Tools a subrole may call only in their preview form (never to enqueue or change state).
SUBROLE_PREVIEW_ONLY = {
    "recon": ("submit_gate",),
    "architect": ("submit_gate",),
}
ARCHITECT_ALLOWED_TEST_LEVELS = frozenset({"sim", "probe", "smoke"})
WORKER_SCOPED_TEST_TOOLS = ("test", "test_wait", "test_cancel", "test_plan")
# Tools whose handler needs to know whether a worker or the orchestrator is calling.
ROLE_AWARE_TOOLS = WORKER_SCOPED_TEST_TOOLS + (
    "wait", "note", "ledger", "recall",
    "spill_read", "squad", "suite_propose",
    "kb_record", "kb_feedback", "seat_source",
    "board_post", "board_read", "board_wait",
    "reviewer_gate", "suite_update", "submit_gate", "war_room", "timer",
)
# Tools that check a worker acts on the problem its bus record names (escape locks, report views, inspect).
WORKER_SCOPED_PROBLEM_TOOLS = ("escape_status", "escape_rebind", "escape_reproducer",
                               "report", "inspect")

TOOL_HANDLERS: dict[str, ToolHandler] = {
    "board_post": tool_board_post,
    "board_read": tool_board_read,
    "board_wait": tool_board_wait,
    "reviewer_gate": tool_reviewer_gate,
    "outbox": tool_outbox,
    "approval": tool_approval,
    "war_room": tool_war_room,
    "timer": tool_timer,
    "suite_update": tool_suite_update,
    "seat_source": read_seat_source,
    "inspect": tool_inspect,
    "status": tool_status,
    "report": tool_report,
    "spill_read": tool_spill_read,
    "bench_diagnose": tool_bench_diagnose,
    "pmu_card": tool_pmu_card,
    "elf_cold3_check": tool_elf_cold3_check,
    "kb_query": tool_kb_query,
    "kb_record": tool_kb_record,
    "kb_feedback": tool_kb_feedback,
    "test": tool_test,
    "test_wait": tool_test_wait,
    "test_cancel": tool_test_cancel,
    "test_plan": tool_test_plan,
    "suite_propose": tool_suite_propose,
    "submit_gate": tool_submit_gate,
    "note": tool_note,
    "ledger": tool_ledger,
    "recall": tool_recall,
    "escape_status": tool_escape_status,
    "escape_rebind": tool_escape_rebind,
    "escape_reproducer": tool_escape_reproducer,
    "harness_pool": tool_harness_pool,
    "sprint_start": tool_sprint_start,
    "agent_spawn": tool_agent_spawn,
    "agent_send": tool_agent_send,
    "agent_wait": tool_agent_wait,
    "agent_messages": tool_agent_messages,
    "agent_stop": tool_agent_stop,
    "agent_report": tool_agent_report,
    "agent_peek": tool_agent_peek,
    "agent_inbox": tool_agent_inbox,
    "squad": tool_squad,
    "wait": tool_wait,
}

TOOL_ALIASES: dict[str, str] = {f"parhelion_{name}": name for name in TOOL_HANDLERS}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {**schema, "roles": tuple(schema.get("roles") or ("orchestrator", "worker")), "handler": TOOL_HANDLERS[schema["name"]]}
    for schema in TOOL_SCHEMAS
]

_TOOL_ROLES: dict[str, tuple[str, ...]] = {t["name"]: t["roles"] for t in TOOL_DEFINITIONS}
_HIDDEN_FOR_ROLES: dict[str, tuple[str, ...]] = {
    t["name"]: tuple(t.get("hidden_for_roles") or ())
    for t in TOOL_DEFINITIONS
}


MINIMAL_WORKER_TOOLS: frozenset[str] = frozenset({
    "test",
    "test_wait",
    "test_cancel",
    "submit_gate",
    "agent_report",
    "spill_read",
})
MINIMAL_ORCHESTRATOR_TOOLS: frozenset[str] = frozenset({
    "status",
    "test",
    "test_wait",
    "test_cancel",
    "submit_gate",
    "harness_pool",
    "agent_spawn",
    "agent_send",
    "agent_stop",
    "agent_messages",
    "wait",
    "spill_read",
})
MINIMAL_ALL_TOOLS: frozenset[str] = MINIMAL_WORKER_TOOLS | MINIMAL_ORCHESTRATOR_TOOLS


_PROBLEM_CACHE: dict[tuple[str, str], str] = {}


def worker_problem(workspace: Path | None, agent_id: str | None) -> str:
    """The bound problem of a worker seat, read from its bus record ("" when unbound or unknown)."""
    if workspace is None or not agent_id:
        return ""
    key = (str(Path(workspace).expanduser().resolve()), str(agent_id))
    cached = _PROBLEM_CACHE.get(key)
    if cached:
        return cached
    problem = ""
    try:
        from ..agents.bus_store import AgentBusStore

        record = AgentBusStore(Path(key[0])).get_agent(key[1]) or {}
        problem = str(record.get("problem") or "").strip()
    except Exception:
        problem = ""
    if problem:
        _PROBLEM_CACHE[key] = problem
    return problem


def _is_minimal(
    role: str | None = None,
    *,
    minimal: bool | None = None,
    workspace: Path | None = None,
    agent_id: str | None = None,
    problem: str | None = None,
) -> bool:
    if minimal is not None:
        return bool(minimal)
    from ..drivers.availability import is_minimal_problem, minimal_mode_enabled
    if minimal_mode_enabled():
        return True
    norm = normalize_role(role)
    if norm == "orchestrator" and not problem:
        return False
    target_problem = str(problem or "").strip() or worker_problem(workspace, agent_id)
    return is_minimal_problem(target_problem)


def canonical_tool_name(name: str) -> str:
    return TOOL_ALIASES.get(name, name)


def normalize_role(role: str | None) -> str:
    label = "orchestrator" if role is None else str(role).strip().lower()
    return SUBROLE_ALIASES.get(label, label)


def tool_allowed(
    name: str,
    role: str | None = None,
    *,
    minimal: bool | None = None,
    workspace: Path | None = None,
    agent_id: str | None = None,
    problem: str | None = None,
) -> bool:
    """Whether a normalized role sees ``name``; a subrole sees the worker table (+ subrole-specific tools) minus its deny list."""
    name = canonical_tool_name(name)
    roles = _TOOL_ROLES.get(name)
    if roles is None:
        return False
    norm = normalize_role(role)
    if _is_minimal(norm, minimal=minimal, workspace=workspace, agent_id=agent_id, problem=problem):
        if norm == "orchestrator":
            return name in MINIMAL_ORCHESTRATOR_TOOLS
        if norm in WORKER_ROLES:
            return name in MINIMAL_WORKER_TOOLS
        return False
    if norm in WORKER_SUBROLES:
        return (norm in roles or "worker" in roles) and name not in SUBROLE_DENIED[norm]
    return norm in roles


def is_tool_allowed_for_role(
    name: str,
    role: str | None = None,
    *,
    minimal: bool | None = None,
    workspace: Path | None = None,
    agent_id: str | None = None,
    problem: str | None = None,
) -> bool:
    return tool_allowed(name, role, minimal=minimal, workspace=workspace, agent_id=agent_id, problem=problem)


def list_tool_schemas(
    role: str | None = None,
    *,
    all_roles: bool = False,
    minimal: bool | None = None,
    workspace: Path | None = None,
    agent_id: str | None = None,
    problem: str | None = None,
) -> list[dict[str, Any]]:
    """Public tool schemas for a role, or the full catalog for CLI discovery."""
    norm = normalize_role(role)
    is_min = _is_minimal(
        None if all_roles else norm,
        minimal=minimal,
        workspace=workspace,
        agent_id=agent_id,
        problem=problem,
    )
    if all_roles:
        return [
            {k: t[k] for k in ("name", "description", "inputSchema", "annotations") if k in t}
            for t in TOOL_DEFINITIONS
            if not is_min or t["name"] in MINIMAL_ALL_TOOLS
        ]
    return [
        {k: t[k] for k in ("name", "description", "inputSchema", "annotations") if k in t}
        for t in TOOL_DEFINITIONS
        if tool_allowed(t["name"], norm, minimal=is_min, workspace=workspace, agent_id=agent_id, problem=problem)
        and (is_min or norm not in _HIDDEN_FOR_ROLES.get(t["name"], ()))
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


def call_tool(
    name: str,
    arguments: dict[str, Any] | None,
    workspace: Path,
    *,
    role: str | None = None,
    agent_id: str | None = None,
) -> dict[str, Any]:
    name = canonical_tool_name(name)
    handler = TOOL_HANDLERS.get(name)
    if handler is None:
        raise KeyError(f"Unknown tool: {name}")
    norm_role = normalize_role(role)
    resolved_ws = workspace.expanduser().resolve()
    is_min = _is_minimal(norm_role, workspace=resolved_ws, agent_id=agent_id)
    if not tool_allowed(name, norm_role, minimal=is_min):
        raise PermissionError(f"Tool '{name}' is disabled for MCP role '{norm_role}'")
    if arguments is not None and not isinstance(arguments, dict):
        raise ValueError("Tool 'arguments' must be a JSON object")
    call_args = dict(arguments or {})
    call_args.pop("_caller_agent_id", None)
    call_args.pop("_caller_role", None)
    call_args.pop("_worker_request", None)
    if name in ROLE_AWARE_TOOLS or name in WORKER_SCOPED_PROBLEM_TOOLS:
        call_args["_worker_request"] = norm_role in WORKER_ROLES
        call_args["_caller_role"] = norm_role
    if norm_role in WORKER_ROLES and name == "submit_gate" and call_args.get("force"):
        raise PermissionError("Worker submissions must pass the platform gate")
    if not is_min:
        if name in SUBROLE_PREVIEW_ONLY.get(norm_role, ()) and (call_args.get("enqueue") or call_args.get("force")):
            raise PermissionError(f"A {norm_role} seat may preview {name} but cannot enqueue a submission")
        if norm_role == "architect" and name == "test":
            req_level = str(call_args.get("level") or "standard").strip().lower()
            if not call_args.get("build_only") and req_level not in ARCHITECT_ALLOWED_TEST_LEVELS:
                raise PermissionError(
                    "An architect seat may run test only with level='sim', level='probe', level='smoke', "
                    "or build_only=true (standard/final are reserved for implementation seats)"
                )
    if agent_id:
        call_args["_caller_agent_id"] = agent_id
    return handler(call_args, workspace.expanduser().resolve())


__all__ = [
    "ARCHITECT_ALLOWED_TEST_LEVELS",
    "MINIMAL_ALL_TOOLS",
    "MINIMAL_ORCHESTRATOR_TOOLS",
    "MINIMAL_WORKER_TOOLS",
    "SUBROLE_ALIASES",
    "SUBROLE_DENIED",
    "SUBROLE_PREVIEW_ONLY",
    "TOOL_ALIASES",
    "TOOL_DEFINITIONS",
    "TOOL_HANDLERS",
    "TOOL_SCHEMAS",
    "ToolHandler",
    "VALID_ROLES",
    "call_tool",
    "canonical_tool_name",
    "is_tool_allowed_for_role",
    "list_tool_schemas",
    "normalize_role",
    "tool_allowed",
    "tool_agent_inbox",
    "tool_agent_messages",
    "tool_agent_peek",
    "tool_agent_report",
    "tool_agent_send",
    "tool_agent_spawn",
    "tool_agent_stop",
    "tool_agent_wait",
    "tool_approval",
    "tool_bench_diagnose",
    "tool_board_post",
    "tool_board_read",
    "tool_board_wait",
    "tool_elf_cold3_check",
    "tool_escape_rebind",
    "tool_escape_reproducer",
    "tool_escape_status",
    "tool_harness_pool",
    "tool_inspect",
    "tool_kb_feedback",
    "tool_kb_query",
    "tool_kb_record",
    "tool_ledger",
    "tool_note",
    "tool_outbox",
    "tool_pmu_card",
    "tool_recall",
    "tool_report",
    "tool_reviewer_gate",
    "tool_spill_read",
    "tool_sprint_start",
    "tool_squad",
    "tool_status",
    "tool_submit_gate",
    "tool_suite_propose",
    "tool_suite_update",
    "tool_test",
    "tool_test_cancel",
    "tool_test_plan",
    "tool_test_wait",
    "tool_timer",
    "tool_wait",
    "tool_war_room",
    "WORKER_ROLES",
    "WORKER_SUBROLES",
    "worker_problem",
    "worker_subrole",
]
