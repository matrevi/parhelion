"""Role-scoped collaboration board and problem reviewer decisions."""
from __future__ import annotations

import math
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from ..agents import inbox_runtime, outbox
from ..agents.event_hub import MAX_BLOCK_SEC
from ..memory_v6 import dreamer, notes, redlines, war_room
from .handlers_agents import _mgr, _proxy_daemon, process_pending_inboxes
from .peek import agent_row

REVIEWER_GATE_ACTION = "reviewer_gate_submit"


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


def tool_board_post(args, workspace):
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


def tool_board_read(args, workspace):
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


def tool_board_wait(args, workspace):
    filters = wait_filters(args)
    requested = filters["scope"]
    global_scope = str(requested or "").casefold() == "global"
    scope, row = bound_problem(args, workspace, None if global_scope else requested)
    filters["scope"] = "global" if global_scope else scope or None
    if row:
        filters.update(role="worker", agent_id=row["agent_id"], problem=scope, role_label=row["role_label"])
    return (_proxy_daemon("POST", "/v1/board/wait", workspace, filters, timeout=MAX_BLOCK_SEC + 5, missing_ok=True)
            or _mgr().board_wait(workspace, **filters))


def tool_outbox(args, workspace, *, manager=None):
    store = (manager or _mgr())._store(workspace)
    action = args.get("action", "list")
    if action == "ack":
        seqs = args.get("seqs")
        if seqs is not None and (not isinstance(seqs, list) or any(type(seq) is not int or seq < 1 for seq in seqs)):
            raise ValueError("seqs must contain positive integers")
        return {"ok": True, "acked": outbox.ack_outbox(store, seqs, ack_all=args.get("ack_all") is True)}
    if action != "list":
        raise ValueError("action must be list or ack")
    events = outbox.list_outbox(store, since_seq=max(0, int(args.get("since_seq", 0))),
                                unacked_only=str(args.get("unacked_only", False)).lower() in {"1", "true", "yes"},
                                limit=max(1, min(200, int(args.get("limit", 40)))))
    with closing(store._connect()) as conn:
        counts = conn.execute(
            "SELECT COUNT(*) FILTER (WHERE acknowledged_at = ''), COALESCE(MAX(seq), 0) FROM outbox_events"
        ).fetchone()
    return {"ok": True, "events": events, "unacked_count": counts[0], "latest_seq": counts[1]}


def tool_approval(args, workspace, *, manager=None):
    action = args.get("action", "list")
    if action == "list":
        store = (manager or _mgr())._store(workspace)
        status = args.get("status", "pending")
        approvals = outbox.list_approvals(store, status=None if status == "all" else status,
                                          problem=args.get("problem") or None,
                                          limit=max(1, min(200, int(args.get("limit", 40)))))
        with closing(store._connect()) as conn:
            count = conn.execute("SELECT COUNT(*) FROM pending_approvals WHERE status = 'pending'").fetchone()[0]
        return {"ok": True, "approvals": approvals, "pending_count": count}
    if action != "resolve":
        raise ValueError("action must be list or resolve")
    approval_id = str(args.get("approval_id") or "").strip()
    decision = str(args.get("decision") or "").strip().upper()
    if not approval_id or decision not in {"APPROVE", "REJECT"}:
        raise ValueError("approval_id and decision (APPROVE or REJECT) are required")
    body = {"decision": decision, "note": str(args.get("note") or ""),
            "decided_by": str(args.get("decided_by") or args.get("_caller_agent_id") or "admin")}
    if manager is None:
        path = f"/v1/approvals/{quote(approval_id, safe='')}/resolve"
        if proxied := _proxy_daemon("POST", path, workspace, body, missing_ok=True):
            return proxied
        manager = _mgr()
    approval = outbox.resolve_approval(manager._store(workspace), approval_id, **body)
    if decision == approval["decision"] == "APPROVE" and approval["action"] == REVIEWER_GATE_ACTION:
        process_pending_inboxes(manager, workspace)
    return {"ok": True, "approval": approval}


def tool_war_room(args, workspace):
    problem, worker = bound_problem(args, workspace, args.get("problem"))
    if not problem:
        raise ValueError("problem is required")
    action = args.get("action", "read")
    if action == "read":
        rules = redlines.read_redlines(workspace)
        room = war_room.read_war_room(workspace, problem)
        pareto = war_room.build_pareto_envelope(workspace, problem)
        last = dreamer.last_dream_meta(workspace, problem) or {}
        return {"ok": True, "problem": pareto["problem"], "redlines": rules, "war_room": room,
                "redlines_lines": len(rules.splitlines()), "war_room_lines": len(room.splitlines()),
                "pareto": pareto, "last_dream_at": last.get("ts", "")}
    if action == "dream":
        return {"ok": True, "dream": dreamer.run_dream(workspace, problem,
                                                     reason=str(args.get("reason") or "manual"))}
    if action == "append_note":
        body = str(args.get("body") or "").strip()
        if not body:
            raise ValueError("body is required")
        seat = (worker.get("seat") or worker["agent_id"]) if worker else (args.get("seat") or "orchestrator")
        path = notes.append_note(workspace, problem, seat, body, tag=str(args.get("tag") or ""))
        return {"ok": True, "problem": problem, "path": str(path)}
    raise ValueError("action must be read, dream or append_note")


def tool_timer(args, workspace, *, manager=None):
    problem, worker = bound_problem(args, workspace, args.get("problem"))
    store = (manager or _mgr())._store(workspace)
    action = args.get("action", "list")
    status = args.get("status", "armed")
    limit = max(1, min(200, int(args.get("limit", 50))))
    owned_inboxes = {inbox_runtime.reviewer_inbox_key(problem), inbox_runtime.dreamer_inbox_key(problem)}

    def listed(status):
        if not worker:
            return inbox_runtime.list_timers(store, status=status, limit=limit)
        rows = inbox_runtime.list_timers(store, status=status, limit=-1)
        return [row for row in rows if row["target_inbox"] in owned_inboxes]

    if action == "schedule":
        target = str(args.get("target_inbox") or (inbox_runtime.reviewer_inbox_key(problem) if problem else "")).strip()
        event_type = str(args.get("event_type") or "TIMER").strip()
        payload = args.get("payload")
        if not target or not event_type or (payload is not None and not isinstance(payload, dict)):
            raise ValueError("target_inbox and event_type must be nonempty and payload must be an object")
        if worker and target not in owned_inboxes:
            raise PermissionError("A worker can schedule timers only for its own problem")
        if worker and event_type.upper() in {"APPROVAL_RESOLVED", "SUBMIT_REQ", "RECEIPT", "JUDGE_RECEIPT", "ESCAPE"}:
            raise PermissionError("This event type is reserved for the platform")
        delay, interval = float(args.get("delay_sec", 0)), float(args.get("interval_sec", 0))
        if not all(math.isfinite(value) and value >= 0 for value in (delay, interval)):
            raise ValueError("delay_sec and interval_sec must be finite and nonnegative")
        dedup_key = args.get("dedup_key") or None
        created_by = worker["agent_id"] if worker else str(args.get("created_by") or "orchestrator")
        timer = inbox_runtime.schedule_timer(store, target, event_type, delay_sec=delay, interval_sec=interval,
                                             payload=payload, created_by=created_by,
                                             dedup_key=f"worker:{created_by}:{dedup_key}" if worker and dedup_key else dedup_key)
        return {"ok": True, "timers": [timer]}
    if action == "cancel":
        timer_id = str(args.get("timer_id") or "").strip()
        if not timer_id:
            raise ValueError("timer_id is required")
        if worker and not any(row["timer_id"] == timer_id and row["created_by"] == worker["agent_id"]
                              for row in listed(None)):
            raise PermissionError("A worker can cancel only its own timers")
        inbox_runtime.cancel_timer(store, timer_id)
    elif action != "list":
        raise ValueError("action must be schedule, list or cancel")
    return {"ok": True, "timers": listed(None if status == "all" else status)[:limit]}


def _high_risk_reason(gate, store, problem, sha, *, intent, force_high_risk):
    from scheduler.intent_pricing import passed_draws, undo_for_probe

    risks = {}
    if gate._escape_state(problem).get("escape_lock"):
        risks["ESCAPE_LOCK"] = "An escape lock is active"

    receipts = store.list_board_messages(scope=problem, tags=["RECEIPT"], include_global=False, limit=None)
    official = [row for row in receipts if row["author_role"] == "platform"]
    if official:
        latest = official[-1]
        drift_alert = bool(latest["meta"].get("drift_alerts") or "DRIFT_ALERT" in latest["body"])
        candidate = next((row["meta"] for row in reversed(official) if row["meta"].get("sha") == sha), {})
        paired = not candidate.get("drift_alerts") and any(
            case.get("drift_ratio") is not None for case in candidate.get("per_case", [])
        )
    else:
        drift_alert = paired = False
    if force_high_risk:
        risks["DRIFT_ALERT"] = "High-risk submission explicitly requested"
    elif drift_alert and not paired:
        risks["DRIFT_ALERT"] = "High-risk submission lacks a reliable online timing comparison"

    proven_restore = intent == "restore" and bool(passed_draws(gate.estimator, problem, sha))
    if not proven_restore:
        quota = gate.get_quota_status()
        if quota.remaining_today <= 1:
            risks["LAST_QUOTA_SHOT"] = f"Only {quota.remaining_today} daily submission slot(s) remain"
        keeps_best = gate._keeps_best(problem)
        if not keeps_best:
            ledger = gate.estimator.get_problem_ledger(problem)
            if not undo_for_probe(gate.estimator, ledger, problem, keeps_best)["exists"]:
                risks["NO_ROLLBACK_TARGET"] = "The latest-score board has no proven rollback target"
    return risks


def tool_reviewer_gate(args, workspace):
    from scheduler.cli_bridge import SchedulerEngine
    from scheduler.health import check_preflight
    from scheduler.submit_intent import normalize_intent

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
    store = _mgr()._store(workspace)
    requests = store.list_board_messages(scope=title, tags=["SUBMIT_REQ"], include_global=False, limit=None)
    request = next((row for row in reversed(requests) if row["meta"].get("sha") == sha), {})
    author = request.get("author_id", "")
    requester = reviewer["agent_id"] if reviewer else "orchestrator"
    submit_now = args.get("submit_now", True)
    intent = normalize_intent((request.get("meta") or {}).get("intent") or args.get("intent"))
    ticket_id = str(args.get("approval_id") or "").strip()
    mentions = [f"@{title}:architects", "@orchestrator"]
    if author:
        mentions.append(f"@{author}")

    def notice(outcome, *, event_key=None, label=None, **meta):
        return post_board(
            workspace, scope=title, author_id=requester,
            author_role=reviewer["role_label"] if reviewer else "orchestrator",
            tag="GATE_DECISION", mentions=mentions, body=f"{label or outcome} {sha[:7]} · {rationale}",
            meta={"sha": sha, "decision": outcome, "rationale": rationale, **meta},
            event_key=event_key,
        )["seq"]

    if decision == "REVISE":
        return {"ok": True, "decision": decision, "submitted": False, "board_seq": notice(decision)}
    violations = check_preflight(workspace, title, sha)
    if any(item["severity"] == "block" for item in violations):
        return {"ok": False, "approved": False, "blocked_by": "PREFLIGHT_VIOLATION",
                "preflight_violations": violations, "board_seq": notice("BLOCKED", violations=violations)}
    engine = SchedulerEngine(workspace)
    budget = engine.gate.problem_budget_stage(title, sha)
    if budget is not None and not budget.passed:
        return {"ok": False, "approved": False, "blocked_by": budget.code, "safety": budget.to_dict(),
                "board_seq": notice("BLOCKED", blocked_by=budget.code, reason=budget.reason)}

    approved_risks = set()
    if ticket_id:
        ticket = outbox.get_approval(store, ticket_id)
        if (not ticket or ticket["status"] != "approved" or ticket["decision"] != "APPROVE"
                or (ticket["problem"], ticket["sha"], ticket["action"]) != (title, sha, REVIEWER_GATE_ACTION)):
            raise PermissionError("approval_id must identify an approved reviewer submission for this problem and SHA")
        if store.has_board_message(f"approval-applied:{ticket_id}"):
            return {"ok": True, "approved": True, "decision": decision, "approval_id": ticket_id,
                    "already_applied": True}
        saved = ticket["meta"]
        submit_now = saved.get("submit_now", submit_now)
        rationale = saved.get("rationale", rationale)
        author = saved.get("agent_id", author)
        intent = saved.get("intent", intent)
        approved_risks = set(saved.get("risk_codes") or [ticket["risk_code"]])

    risks = _high_risk_reason(engine.gate, store, title, sha, intent=intent,
                              force_high_risk=args.get("force_high_risk") is True)
    remaining = risks.keys() - approved_risks
    if remaining:
        risk_code = next(code for code in risks if code in remaining)
        summary = f"{title} {sha[:12]}: " + "; ".join(risks.values())
        if args.get("allow_defer") is False:
            return {"ok": False, "approved": False, "blocked_by": risk_code, "summary": summary,
                    "board_seq": notice("BLOCKED", blocked_by=risk_code)}
        meta = {"rationale": rationale, "submit_now": submit_now, "agent_id": author,
                "intent": intent, "risk_codes": list(risks)}
        pending = outbox.list_approvals(store, problem=title, limit=-1)
        ticket = next((row for row in pending if row["sha"] == sha and row["action"] == REVIEWER_GATE_ACTION
                       and row["requested_by"] == requester and row["meta"] == meta), None)
        if ticket is None:
            ticket = outbox.create_approval(store, problem=title, sha=sha, action=REVIEWER_GATE_ACTION,
                                            risk_code=risk_code, summary=summary, requested_by=requester, meta=meta,
                                            inbox_key=inbox_runtime.reviewer_inbox_key(title))
        ticket_id = ticket["approval_id"]
        board_seq = notice("DEFERRED", label=f"DEFERRED ({ticket_id})", event_key=f"approval-deferred:{ticket_id}",
                           approval_id=ticket_id, risk_code=risk_code, summary=summary)
        return {"ok": True, "status": "deferred", "decision": "DEFERRED", "approval_id": ticket_id,
                "risk_code": risk_code, "summary": summary, "board_seq": board_seq,
                "next_step": "Non-blocking: continue other work; platform will resume upon approval."}

    result = engine.override(title, "approve", sha=sha, reason=rationale, agent_id=author)
    if not result.get("override_written"):
        safety = result.get("safety") or {}
        code = safety.get("code") or "SAFETY"
        return {"ok": False, "approved": False, "blocked_by": code, "safety": safety,
                "board_seq": notice("BLOCKED", blocked_by=code, reason=safety.get("reason"))}
    invalidate_ttl_cache("scheduler_bridge")
    enqueued = bool(result.get("enqueued") or result.get("already_queued"))
    dispatch = None
    if enqueued and submit_now and (not ticket_id or result.get("enqueued")):
        dispatch = spawn_jump_submit(CLI_DIR / "opsb", workspace, title, sha, rationale,
                                     force=True, confirm_start=True)
    submitted = bool(dispatch and dispatch.get("ok"))
    if submitted:
        outbox.emit_outbox(store, "GO_SUBMITTED", f"{title} submission started",
                           f"{sha[:12]} was released for submission.", problem=title,
                           meta={"sha": sha, "approval_id": ticket_id, "agent_id": author},
                           dedup_key=f"outbox:go:{title}:{sha[:12]}")
    return {"ok": True, "approved": True, "decision": decision, "override_written": True,
            "enqueued": enqueued, "submitted": submitted, "dispatch": dispatch,
            "board_seq": notice(decision, enqueued=enqueued, submitted=submitted,
                                event_key=f"approval-applied:{ticket_id}" if ticket_id else None)}
