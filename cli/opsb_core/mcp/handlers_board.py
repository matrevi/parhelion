"""Role-scoped collaboration board and problem reviewer decisions."""
from __future__ import annotations

from pathlib import Path

from ..agents.event_hub import MAX_BLOCK_SEC
from .handlers_agents import _mgr, _proxy_daemon
from .peek import agent_row


def bound_problem(args, workspace: Path, problem=None):
    """Resolve a worker's binding from the agent bus, never from tool arguments."""
    if not args.get("_worker_request"):
        return str(problem or "").strip(), None
    agent_id = args.get("_caller_agent_id")
    row = agent_row(workspace, agent_id) if agent_id else None
    owned = str((row or {}).get("problem") or "").strip()
    if not owned or (problem and str(problem).casefold() != owned.casefold()):
        raise PermissionError("This worker is restricted to its assigned problem")
    return owned, row


def post_board(workspace, **message):
    return (_proxy_daemon("POST", "/v1/board/post", workspace, message, missing_ok=True)
            or _mgr().board_post(workspace, **message))


def tool_parhelion_board_post(args, workspace):
    scope = str(args.get("scope") or "").strip()
    tag = str(args.get("tag") or "").strip().upper()
    if scope.casefold() == "global":
        scope = "global"
        if args.get("_worker_request") and tag not in {"INSIGHT", "BREAKTHROUGH"}:
            raise PermissionError("Workers can post INSIGHT and BREAKTHROUGH to global")
        _, row = bound_problem(args, workspace)
    else:
        scope, row = bound_problem(args, workspace, scope)
    return post_board(workspace, scope=scope or "global", tag=tag, body=args.get("body"),
                      mentions=args.get("mentions"), meta=args.get("meta"),
                      author_id=row["agent_id"] if row else "orchestrator",
                      author_role=row["role_label"] if row else "orchestrator")


def read_filters(args):
    return dict(since=int(args.get("since") or 0), scope=args.get("scope") or None,
                tags=args.get("tags"), limit=int(args.get("limit") or 30), seqs=args.get("seqs"),
                include_global=args.get("include_global") is not False)


def tool_parhelion_board_read(args, workspace):
    filters = read_filters(args)
    global_scope = str(filters["scope"] or "").casefold() == "global"
    scope, _ = bound_problem(args, workspace, None if global_scope else filters["scope"])
    filters["scope"] = "global" if global_scope else scope or None
    # Filtered and out-of-order lookups must leave the runner's unread stream intact.
    return _mgr().board_read(workspace, **filters)


def wait_filters(args):
    return dict(since=int(args.get("since") or 0), scope=args.get("scope") or None,
                tags=args.get("tags"), mentions_only=args.get("mentions_only") is not False,
                timeout_sec=args.get("timeout_sec"))


def tool_parhelion_board_wait(args, workspace):
    filters = wait_filters(args)
    requested = filters["scope"]
    global_scope = str(requested or "").casefold() == "global"
    scope, row = bound_problem(args, workspace, None if global_scope else requested)
    filters["scope"] = "global" if global_scope else scope or None
    if row:
        filters.update(role="worker", agent_id=row["agent_id"], problem=scope, role_label=row["role_label"])
    return (_proxy_daemon("POST", "/v1/board/wait", workspace, filters, timeout=MAX_BLOCK_SEC + 5, missing_ok=True)
            or _mgr().board_wait(workspace, **filters))


def tool_parhelion_reviewer_gate(args, workspace):
    from scheduler.cli_bridge import SchedulerEngine
    from scheduler.health import check_preflight

    from ..config import CLI_DIR, invalidate_ttl_cache
    from ..services.submit_runner import spawn_jump_submit
    from ..services.test_runs import _problem_commit

    problem, reviewer = bound_problem(args, workspace, args.get("problem"))
    decision = str(args.get("decision") or "").strip().upper()
    rationale = str(args.get("rationale") or "").strip()
    revision = str(args.get("sha") or "").strip()
    if decision not in {"APPROVE", "REVISE"} or not rationale or not problem or not revision:
        raise ValueError("problem, sha, decision (APPROVE or REVISE), and rationale are required")
    title, sha = _problem_commit(workspace, problem, revision)
    requests = _mgr()._store(workspace).list_board_messages(scope=title, tags=["SUBMIT_REQ"],
                                                          include_global=False, limit=None)
    author = next((row["author_id"] for row in reversed(requests) if row["meta"].get("sha") == sha), "")
    mentions = [f"@{title}:architects", "@orchestrator"]
    if author:
        mentions.append(f"@{author}")

    def notice(outcome, **meta):
        return post_board(
            workspace, scope=title, author_id=reviewer["agent_id"] if reviewer else "orchestrator",
            author_role=reviewer["role_label"] if reviewer else "orchestrator",
            tag="GATE_DECISION", mentions=mentions, body=f"{outcome} {sha[:7]} · {rationale}",
            meta={"sha": sha, "decision": outcome, "rationale": rationale, **meta},
        )["seq"]

    if decision == "REVISE":
        return {"ok": True, "decision": decision, "submitted": False, "board_seq": notice(decision)}
    violations = check_preflight(workspace, title, sha)
    if any(item["severity"] == "block" for item in violations):
        return {"ok": False, "approved": False, "blocked_by": "PREFLIGHT_VIOLATION",
                "preflight_violations": violations, "board_seq": notice("BLOCKED", violations=violations)}
    result = SchedulerEngine(workspace).override(title, "approve", sha=sha, reason=rationale, agent_id=author)
    if not result.get("override_written"):
        safety = result.get("safety") or {}
        code = safety.get("code") or "SAFETY"
        return {"ok": False, "approved": False, "blocked_by": code, "safety": safety,
                "board_seq": notice("BLOCKED", blocked_by=code, reason=safety.get("reason"))}
    invalidate_ttl_cache("scheduler_bridge")
    enqueued = bool(result.get("enqueued") or result.get("already_queued"))
    dispatch = None
    if enqueued and args.get("submit_now", True):
        dispatch = spawn_jump_submit(CLI_DIR / "opsb", workspace, title, sha, rationale,
                                     force=True, confirm_start=True)
    submitted = bool(dispatch and dispatch.get("ok"))
    return {"ok": True, "approved": True, "decision": decision, "override_written": True,
            "enqueued": enqueued, "submitted": submitted, "dispatch": dispatch,
            "board_seq": notice(decision, enqueued=enqueued, submitted=submitted)}
