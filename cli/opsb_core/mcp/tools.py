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
from .roles import (
    SUBROLE_ALIASES,
    SUBROLE_DENIED,
    TOOL_ALIASES,
    VALID_ROLES,
    WORKER_ROLES,
    WORKER_SUBROLES,
    canonical_tool_name,
    is_tool_allowed_for_role,
    list_tool_schemas,
    normalize_role,
    tool_allowed,
    worker_subrole,
)
from .schemas import TOOL_SCHEMAS
from .seat_source import read_seat_source

ToolHandler = Callable[[dict[str, Any], Path], dict[str, Any]]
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

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {**schema, "roles": tuple(schema.get("roles") or VALID_ROLES), "handler": TOOL_HANDLERS[schema["name"]]}
    for schema in TOOL_SCHEMAS
]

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
    if not tool_allowed(name, norm_role):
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
    "worker_subrole",
]
