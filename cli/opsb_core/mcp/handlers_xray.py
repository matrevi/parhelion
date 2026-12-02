"""MCP handler for ``parhelion_inspect`` (Parhelion 5.0 WP1 X-Ray Hardware & History Lab)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..services.xray_inspect import (
    DIFF_PATCH_LIMIT,
    inspect_elf,
    inspect_history_diff,
    inspect_sdk,
    inspect_stage_breakdown,
    inspect_suite,
    inspect_worktree_diff,
)
from .handlers_ledger import problem_of
from .seat_source import REVIEW_SCOPE_ROLES

VALID_KINDS = ("elf", "sdk", "history_diff", "stage_breakdown", "worktree_diff", "suite")
_DEFAULT_LIMITS = {
    "elf": 15,
    "sdk": 20,
    "history_diff": 15,
    "stage_breakdown": 6,
    "worktree_diff": DIFF_PATCH_LIMIT,
    "suite": DIFF_PATCH_LIMIT,
}


def _parse_int(value: Any, name: str, *, default: int, minimum: int = 1) -> int:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        raise ValueError(f"'{name}' must be an integer")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"'{name}' must be an integer") from exc
    if parsed < minimum:
        raise ValueError(f"'{name}' must be >= {minimum}")
    return parsed


def _resolve_scoped_problem(args: dict[str, Any], workspace: Path) -> str:
    """Resolve ``problem`` and enforce worker problem-domain boundary."""
    is_worker = bool(args.get("_worker_request"))
    agent_id = str(args.get("_caller_agent_id") or "").strip()
    asked = str(args.get("problem") or "").strip()

    if is_worker:
        if not agent_id:
            raise PermissionError("A bound worker identity is required for parhelion_inspect")
        owned = problem_of(workspace, agent_id).strip()
        if not owned:
            raise PermissionError("Worker identity is not bound to a problem")
        if asked and asked.lower() != owned.lower():
            raise PermissionError(f"Workers can only inspect their own problem ({owned}), not {asked}")
        return owned

    if not asked:
        raise ValueError("'problem' is required for parhelion_inspect when kind != 'sdk'")
    return asked


def tool_parhelion_inspect(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Dispatch read-only X-Ray inspection (elf, sdk, history_diff, stage_breakdown)."""
    kind = str(args.get("kind") or "").strip().lower()
    if kind not in VALID_KINDS:
        raise ValueError(f"Invalid 'kind': must be one of {', '.join(VALID_KINDS)}")

    limit = _parse_int(args.get("limit"), "limit", default=_DEFAULT_LIMITS[kind], minimum=1)

    if kind == "sdk":
        offset = _parse_int(args.get("offset"), "offset", default=0, minimum=0)
        return inspect_sdk(
            query=str(args.get("query") or ""),
            path=str(args.get("path") or ""),
            limit=limit,
            offset=offset,
        )

    ws = Path(workspace).expanduser().resolve()
    problem = _resolve_scoped_problem(args, ws)
    sha_raw = str(args.get("sha") or "").strip()

    if kind in {"worktree_diff", "suite"}:
        if args.get("_caller_role", "orchestrator") not in REVIEW_SCOPE_ROLES:
            raise PermissionError("Sibling worktrees and suites require a reviewer or orchestrator role")
        offset = _parse_int(args.get("offset"), "offset", default=0, minimum=0)
        if kind == "suite":
            return inspect_suite(ws, problem, offset=offset, limit=limit)
        return inspect_worktree_diff(ws, problem, seat=str(args.get("seat") or ""), sha=sha_raw,
                                     path=str(args.get("path") or ""), base_sha=str(args.get("base_sha") or ""),
                                     offset=offset, limit=limit)
    if kind == "elf":
        return inspect_elf(ws, problem, sha=sha_raw or None, limit=limit)
    if kind == "history_diff":
        return inspect_history_diff(
            ws,
            problem,
            base_sha=str(args.get("base_sha") or "").strip(),
            sha=sha_raw or "HEAD",
            limit=limit,
        )
    return inspect_stage_breakdown(ws, problem, sha=sha_raw or None, top_n=limit)


__all__ = ["VALID_KINDS", "tool_parhelion_inspect"]
