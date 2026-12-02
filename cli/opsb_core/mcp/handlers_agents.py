"""MCP handlers for Multi-Harness Agent Mesh orchestration & worker messaging (daemon-proxied)."""
from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any

from ..agents import event_hub, outbox
from ..agents.event_hub import DEFAULT_BLOCK_SEC, MAX_BLOCK_SEC, SCAN_SEC, EventHub, normalize_sources
from ..agents.manager import DEFAULT_WAIT_SEC, MAX_WAIT_SEC, AgentMeshManager
from .paging import finish_page, page_window

_LOG = logging.getLogger(__name__)
OPERATOR_WAIT_SOURCES = ("outbox", "approvals")

#: 4.3 P27: the orchestrator has no bus seat, so its broadcast envelope is signed with this name.
ORCHESTRATOR_SENDER = "orchestrator"

_LOCAL_MANAGER: AgentMeshManager | None = None
_ACTIVE_DAEMON_MANAGER: AgentMeshManager | None = None


def bind_daemon_agent_manager(manager: AgentMeshManager | None) -> None:
    """Bind the in-process daemon AgentMeshManager so HTTP `/v1/mcp` avoids self-loopback.

    The daemon's manager owns the event hub, so its legacy waits block on hub events.
    """
    global _ACTIVE_DAEMON_MANAGER
    _ACTIVE_DAEMON_MANAGER = manager
    if manager is not None:
        manager.hub_enabled = True


def daemon_hub(workspace: Path) -> EventHub | None:
    """The event hub when this code runs inside the daemon; None in a stdio or CLI process."""
    return _ACTIVE_DAEMON_MANAGER.event_hub(workspace) if _ACTIVE_DAEMON_MANAGER is not None else None


def _get_local_manager() -> AgentMeshManager:
    global _LOCAL_MANAGER
    if _LOCAL_MANAGER is None:
        _LOCAL_MANAGER = AgentMeshManager()
    return _LOCAL_MANAGER


def _proxy_daemon(
    method: str,
    path: str,
    workspace: Path,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 12.0,
    missing_ok: bool = False,
) -> dict[str, Any] | None:
    """If `opsb daemon` is running (and we are NOT inside it), forward the bus call to daemon HTTP.

    ``missing_ok``: a 404 means the running daemon predates the route; return None so the caller
    falls back to its local path instead of failing.
    """
    if _ACTIVE_DAEMON_MANAGER is not None or os.environ.get("PARHELION_DISABLE_DAEMON_PROXY") == "1":
        return None
    try:
        from ..daemon.server import probe_daemon_health, read_daemon_state

        st = read_daemon_state()
        if not st or not probe_daemon_health(st, timeout=0.6):
            return None
        port = int(st["port"])
        token = str(st["token"])
    except Exception:
        return None

    ws_q = urllib.parse.urlencode({"workspace": str(workspace.expanduser().resolve())})
    sep = "&" if "?" in path else "?"
    url = f"http://127.0.0.1:{port}{path}{sep}{ws_q}"
    data = json.dumps({**(payload or {}), "workspace": str(workspace.expanduser().resolve())}).encode("utf-8") if method == "POST" else None
    headers = {"X-Opsb-Token": token}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if missing_ok and exc.code == 404:
            return None
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            err_obj = json.loads(raw)
            msg = str(err_obj.get("error") or raw)
        except Exception:
            msg = raw or str(exc)
        raise RuntimeError(msg) from None


def _mgr() -> AgentMeshManager:
    return _ACTIVE_DAEMON_MANAGER or _get_local_manager()


def process_pending_inboxes(manager: AgentMeshManager, workspace: Path) -> None:
    process = getattr(manager, "process_pending_inboxes", None)
    if callable(process):
        try:
            process(workspace)
        except Exception:
            _LOG.exception("Inbox dispatch failed for %s", workspace)


def tool_harness_pool(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    if proxied := _proxy_daemon("GET", "/v1/agents/pool", workspace):
        return proxied
    return _mgr().get_harness_pool(workspace)


def tool_sprint_start(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    from ..agents.sprint import MODES, start_sprint
    mode = str(args.get("mode") or "solo").strip().lower()
    if mode not in MODES:
        raise ValueError(f"mode must be one of: {', '.join(MODES)}")
    body = {"driver": args.get("driver") or "", "preview": args.get("preview") is True,
            "enable_auto_submit": args.get("enable_auto_submit") is True, "mode": mode,
            "adjust": args.get("adjust") is True, "role": str(args.get("role") or ""),
            "force_stop": args.get("force_stop") is True,
            "stop_reason": str(args.get("stop_reason") or "").strip()}
    if args.get("seats") is not None:
        body["seats"] = int(args["seats"])
    problems = args.get("problems")
    if problems is not None:
        valid = isinstance(problems, list) and all(
            (isinstance(p, str) and p.strip()) or isinstance(p, dict) for p in problems)
        if not valid:
            raise ValueError("problems must be a list of problem titles or {title, mode, seats} objects")
        body["problems"] = problems
    for name in ("stop", "replace"):
        value = args.get(name)
        if value is None:
            continue
        if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
            raise ValueError(f"{name} must be a list of seat names" if name == "stop" else f"{name} must be a list of problem titles")
        body[name] = value
    if _ACTIVE_DAEMON_MANAGER is not None:
        return start_sprint(_ACTIVE_DAEMON_MANAGER, workspace, **body)
    result = _proxy_daemon("POST", "/v1/agents/sprint", workspace, body, timeout=180)
    if result is None:
        raise RuntimeError("Start the Parhelion daemon for this workspace before starting a sprint")
    return result


def tool_agent_spawn(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    body = {
        "driver": str(args.get("driver") or ""),
        "model": str(args.get("model") or ""),
        "task": str(args.get("task") or ""),
        "role_label": str(args.get("role_label") or "worker"),
        "problem": str(args.get("problem") or ""),
        "collab_mode": str(args.get("collab_mode") or "solo"),
        "axis": str(args.get("axis") or ""),
        "worktree_mode": str(args.get("worktree_mode") or "isolated"),
        "track": str(args.get("track") or ""),
    }
    if proxied := _proxy_daemon("POST", "/v1/agents/spawn", workspace, body, timeout=20.0):
        return proxied
    return _mgr().spawn_agent(workspace, **body)


def tool_agent_send(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    agent_id = str(args.get("agent_id") or "").strip()
    if not agent_id:
        raise ValueError("agent_id is required")
    body = {
        "message": str(args.get("message") or ""),
        "delivery": str(args.get("delivery") or "queue"),
    }
    if proxied := _proxy_daemon("POST", f"/v1/agents/{urllib.parse.quote(agent_id, safe='')}/send", workspace, body):
        return proxied
    return _mgr().send_message(workspace, agent_id, body["message"], delivery=body["delivery"])


def tool_agent_wait(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    since_seq = int(args.get("since_seq") or 0)
    agent_ids = args.get("agent_ids") if isinstance(args.get("agent_ids"), list) else None
    problem = str(args.get("problem") or "").strip() or None
    strategic_only = bool(args.get("strategic_only", True))
    raw_timeout = float(args.get("timeout_sec") if args.get("timeout_sec") is not None else DEFAULT_WAIT_SEC)
    capped = max(0.5, min(MAX_WAIT_SEC, raw_timeout))
    body = {"since_seq": since_seq, "agent_ids": agent_ids, "problem": problem, "strategic_only": strategic_only, "timeout_sec": capped}
    if proxied := _proxy_daemon("POST", "/v1/agents/wait", workspace, body, timeout=capped + 6.0):
        return proxied
    return _mgr().wait_events(workspace, since_seq=since_seq, agent_ids=agent_ids, problem=problem, strategic_only=strategic_only, timeout_sec=capped)


def wait_body(args: dict[str, Any]) -> dict[str, Any]:
    """Validated ``EventHub.wait`` keyword arguments from MCP arguments (or a daemon route body)."""
    timeout = args.get("timeout")
    ids = args.get("agent_ids")
    requested = args.get("sources", args.get("until"))
    if isinstance(requested, str):
        requested = [requested]
    explicit = [str(source).strip().lower() for source in requested or ()]
    operator_sources = [source for source in OPERATOR_WAIT_SOURCES if source in explicit]
    regular_sources = [source for source in explicit if source not in OPERATOR_WAIT_SOURCES]
    if operator_sources and args.get("_worker_request"):
        raise PermissionError("Outbox and approval waits are restricted to the orchestrator")
    until = normalize_sources(regular_sources) if regular_sources or not operator_sources else ()
    if args.get("_worker_request"):
        until = [source for source in until if source not in OPERATOR_WAIT_SOURCES]
    return {
        "since": str(args.get("since") or "").strip() or None,
        "until": list(until) + operator_sources,
        "timeout": max(0.0, min(MAX_BLOCK_SEC, float(timeout))) if timeout is not None else None,
        "agent_ids": [str(x) for x in ids] if isinstance(ids, list) else None,
        "problem": str(args.get("problem") or "").strip() or None,
        "strategic_only": args.get("strategic_only") is True,
    }


def wait_for_events(manager: AgentMeshManager, workspace: Path, body: dict[str, Any]) -> dict[str, Any]:
    hub = manager.event_hub(workspace)
    operator = set(body["until"]).intersection(OPERATOR_WAIT_SOURCES)
    if operator.issubset(event_hub.SOURCES):
        return hub.wait(role="orchestrator", **body)
    return _wait_for_operator_events(hub, body, operator)


def _wait_for_operator_events(hub: EventHub, body: dict[str, Any], operator: set[str]) -> dict[str, Any]:
    """Use the durable WP1 cursors when the installed hub predates WP3's event sources."""
    until = [source for source in body["until"] if source not in operator]
    since, _, position = (body["since"] or "").partition("|")
    seq, _, event_id = position.partition(":")
    if not seq.isdigit() or not event_id.isdigit() or hub.parse_since(since) is None:
        with closing(hub.store._connect()) as conn:
            outbox_seq, inbox_id = conn.execute(
                "SELECT (SELECT COALESCE(MAX(seq), 0) FROM outbox_events), "
                "(SELECT COALESCE(MAX(id), 0) FROM event_inbox)"
            ).fetchone()
    else:
        outbox_seq, inbox_id = int(seq), int(event_id)
    deadline = time.monotonic() + (DEFAULT_BLOCK_SEC if body["timeout"] is None else body["timeout"])
    problem = (body["problem"] or "").casefold()
    ids = set(body["agent_ids"] or ())
    while True:
        events = []
        alerts = outbox.list_outbox(hub.store, since_seq=outbox_seq, limit=32)
        for alert in alerts:
            outbox_seq = alert["seq"]
            if ("outbox" in operator or alert["category"] == "DEFERRED_APPROVAL") and (
                not problem or alert["problem"].casefold() == problem
            ) and (not ids or alert["meta"].get("agent_id") in ids):
                events.append(f"outbox #{outbox_seq} {alert['category']}: {alert['title']}")
        decisions = []
        if "approvals" in operator:
            with closing(hub.store._connect()) as conn:
                decisions = conn.execute(
                    "SELECT id, payload_json FROM event_inbox WHERE id > ? AND event_type = 'APPROVAL_RESOLVED' "
                    "ORDER BY id LIMIT 32", (inbox_id,),
                ).fetchall()
            for row in decisions:
                inbox_id, ticket = row["id"], json.loads(row["payload_json"])
                if (not problem or ticket["problem"].casefold() == problem) and (
                    not ids or ticket["requested_by"] in ids or ticket["meta"].get("agent_id") in ids
                ):
                    events.append(f"approval {ticket['approval_id']} {ticket['problem']}: {ticket['decision']}")

        remaining = max(0.0, deadline - time.monotonic())
        if until:
            reply = hub.wait(role="orchestrator", **{
                **body, "since": since or None, "until": until,
                "timeout": 0 if events else min(SCAN_SEC, remaining),
            })
            since = reply["rev"]
        else:
            since = hub.rev
            reply = {"changed": False, "waiting_for": "Waiting for Outbox or approval events.",
                     "next_timeout": DEFAULT_BLOCK_SEC}
        if events:
            reply.pop("waiting_for", None)
            reply["events"] = [*reply.get("events", []), *events]
            reply["more"] = bool(reply.get("more") or len(alerts) == 32 or len(decisions) == 32)
            reply["changed"] = True
        if reply["changed"] or not remaining:
            return {**reply, "rev": f"{since}|{outbox_seq}:{inbox_id}"}
        if not until:
            time.sleep(min(SCAN_SEC, remaining))


def tool_wait(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    body = wait_body(args)
    if args.get("_worker_request"):
        agent_id = str(args.get("_caller_agent_id") or "").strip()
        if not agent_id:
            raise ValueError("worker agent_id context missing")
        scoped = {k: body[k] for k in ("since", "until", "timeout")}  # a worker's scope is fixed
        return _mgr().event_hub(workspace).wait(role="worker", agent_id=agent_id, **scoped)
    block = body["timeout"] if body["timeout"] is not None else MAX_BLOCK_SEC
    if proxied := _proxy_daemon("POST", "/v1/events/wait", workspace, body, timeout=block + 6.0, missing_ok=True):
        return proxied
    return wait_for_events(_mgr(), workspace, body)


def tool_agent_peek(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """4.2 G: bounded read of one worker's worktree, session tail or diff stat (orchestrator only)."""
    from .peek import peek

    return peek(args, workspace)


def tool_agent_messages(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Message history, one page at a time; offset/cursor walk the same result set."""
    agent_id = str(args.get("agent_id") or "").strip() or None
    problem = str(args.get("problem") or "").strip() or None
    since_seq = int(args.get("since_seq") or 0)
    offset, limit = page_window(args, default=60, maximum=500)
    # A later page must not acknowledge rows it does not show; the first page keeps the old rule.
    ack = bool(args.get("ack", True)) and offset == 0
    # Fetch exactly up to the end of this page: the read acknowledges every row it returns, so a
    # look-ahead row would be marked read without being shown. A full page means "maybe more".
    fetch = offset + limit
    q_dict: dict[str, Any] = {"since_seq": since_seq, "limit": fetch, "ack": "1" if ack else "0",
                              "audience": "orchestrator"}
    if problem:
        q_dict["problem"] = problem
    q = urllib.parse.urlencode(q_dict)
    path = f"/v1/agents/{urllib.parse.quote(agent_id, safe='')}/messages?{q}" if agent_id else f"/v1/agents/messages?{q}"
    if proxied := _proxy_daemon("GET", path, workspace):
        return _page_messages(proxied, offset, limit)
    reply = _mgr().read_messages(workspace, agent_id=agent_id, problem=problem, since_seq=since_seq, limit=fetch,
                                 ack=ack, include_squad=False)
    return _page_messages(reply, offset, limit)


def _page_messages(payload: dict[str, Any], offset: int, limit: int) -> dict[str, Any]:
    """Cut one page out of ``payload['messages']`` and let the caller continue with ``next_cursor``."""
    if not isinstance(payload, dict):
        return payload
    rows = payload.get("messages") if isinstance(payload.get("messages"), list) else []
    payload["messages"] = rows[offset:offset + limit]
    # ``rows`` starts at the first message, not at ``offset``. A full fetch may have more behind it
    # (one more page is offered; an empty page then ends the walk); a short fetch is the end.
    total = len(rows) + (1 if len(rows) >= offset + limit else 0)
    return finish_page(payload, "messages", offset, total)


def tool_agent_stop(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    agent_id = str(args.get("agent_id") or "").strip()
    if not agent_id:
        raise ValueError("agent_id is required")
    body = {"cleanup_worktree": bool(args.get("cleanup_worktree", False))}
    if proxied := _proxy_daemon("POST", f"/v1/agents/{urllib.parse.quote(agent_id, safe='')}/stop", workspace, body):
        return proxied
    return _mgr().stop_agent(workspace, agent_id, cleanup_worktree=body["cleanup_worktree"])


def tool_agent_report(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    agent_id = str(args.get("_caller_agent_id") or args.get("agent_id") or os.environ.get("PARHELION_AGENT_ID") or "").strip()
    if not agent_id:
        raise ValueError("worker agent_id context missing")
    streak = int(args["no_gain_streak"]) if args.get("no_gain_streak") is not None else None
    body = {
        "kind": str(args.get("kind") or "progress"),
        "summary": str(args.get("summary") or ""),
        "no_gain_streak": streak,
        "artifacts": args.get("artifacts") if isinstance(args.get("artifacts"), list) else [],
    }
    if proxied := _proxy_daemon("POST", f"/v1/agents/{urllib.parse.quote(agent_id, safe='')}/report", workspace, body):
        return proxied
    return _mgr().worker_report(
        workspace, agent_id, kind=body["kind"], summary=body["summary"],
        no_gain_streak=streak, artifacts=body["artifacts"],
    )


def tool_agent_inbox(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    agent_id = str(args.get("_caller_agent_id") or args.get("agent_id") or os.environ.get("PARHELION_AGENT_ID") or "").strip()
    if not agent_id:
        raise ValueError("worker agent_id context missing")
    since_seq = int(args.get("since_seq") or 0)
    ack_seq = int(args["ack_seq"]) if args.get("ack_seq") is not None else None
    qs_dict: dict[str, Any] = {"since_seq": since_seq}
    if ack_seq is not None:
        qs_dict["ack_seq"] = ack_seq
    path = f"/v1/agents/{urllib.parse.quote(agent_id, safe='')}/inbox?{urllib.parse.urlencode(qs_dict)}"
    if proxied := _proxy_daemon("GET", path, workspace):
        return proxied
    return _mgr().worker_inbox(workspace, agent_id, since_seq=since_seq, ack_seq=ack_seq)


def squad_body(args: dict[str, Any]) -> dict[str, Any]:
    """The envelope fields of one ``squad`` call (shared by the MCP handler and the route)."""
    body = {k: str(args.get(k) or "").strip()
            for k in ("recipient", "to", "message", "request_id", "claim", "ask")}
    evidence = args.get("evidence")
    if isinstance(evidence, dict):
        body["evidence"] = {k: str(evidence.get(k) or "").strip() for k in ("class", "ref")}
    elif evidence is not None:
        body["evidence"] = evidence
    refs = args.get("refs")
    if isinstance(refs, list):
        body["refs"] = [str(ref).strip() for ref in refs if str(ref).strip()]
    elif isinstance(refs, str) and refs.strip():
        body["refs"] = refs
    return body


def tool_squad(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """One peer envelope, or a workspace broadcast with ``to="all"`` (4.3 P27)."""
    sender = str(args.get("_caller_agent_id") or "").strip()
    if not sender:
        if args.get("_worker_request"):
            raise ValueError("A bound worker identity is required")
        sender = ORCHESTRATOR_SENDER  # the orchestrator has no seat: it broadcasts and names itself
    body = squad_body(args)
    if proxied := _proxy_daemon("POST", f"/v1/agents/{urllib.parse.quote(sender, safe='')}/squad", workspace, body):
        return proxied
    return _mgr().squad(workspace, sender, **body)
