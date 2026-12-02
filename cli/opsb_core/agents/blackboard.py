"""Workspace collaboration board, mention routing and worker prompt delivery."""
from __future__ import annotations

import logging

from ..worker_access import REVIEWER_ROLES
from . import inbox_runtime

BOARD_TAGS = ("SUBMIT_REQ", "GATE_DECISION", "RECEIPT", "BENCH_UPDATE", "ESCAPE",
              "BREAKTHROUGH", "INSIGHT", "DIRECTIVE")
HIGH_PRIORITY_TAGS = frozenset({"GATE_DECISION", "RECEIPT", "ESCAPE", "BREAKTHROUGH"})
AUTO_INJECT_TAGS = frozenset({"BENCH_UPDATE", "RECEIPT", "ESCAPE"})
BOARD_SYNC_PROMPT = "New blackboard updates arrived while you were busy. Review the updates below and act accordingly."
_INJECTION_LIMIT = 8000
_LOG = logging.getLogger(__name__)


def normalize_mentions(mentions):
    if mentions is None:
        return []
    if not isinstance(mentions, (list, tuple)) or any(not isinstance(m, str) for m in mentions):
        raise ValueError("mentions must be an array of strings")
    return list(dict.fromkeys("@" + m.strip().lstrip("@") for m in mentions if m.strip().lstrip("@")))


def mention_matches_agent(mention, agent_row):
    name = mention.removeprefix("@")
    problem = str(agent_row.get("problem") or "").casefold()
    role = str(agent_row.get("role_label") or agent_row.get("role") or "").lower()
    if name.casefold() == "all":
        return True
    if name.casefold() == "orchestrator":
        return role == "orchestrator"
    if name == agent_row.get("agent_id"):
        return True
    if not problem:
        return False
    name = name.casefold()
    if name == problem:
        return True
    if name == problem + ":reviewer":
        return role in REVIEWER_ROLES
    if name == problem + ":architects":
        return role in {"worker", "architect", "impl", "implementation", "race", "solo"} or (
            role.startswith(("race-", "impl-")) and role not in REVIEWER_ROLES
        )
    return False


def _relevant(message, agent):
    return (
        (message["tag"] in AUTO_INJECT_TAGS
         and message["scope"].casefold() in {"global", str(agent.get("problem") or "").casefold()})
        or any(mention_matches_agent(m, agent) for m in message["mentions"])
    )


def resolve_target_agents(store, scope, mentions, *, author_id="", tag=""):
    message = {"scope": scope, "tag": tag, "mentions": mentions}
    return [agent for agent in store.list_agents(include_stopped=False, limit=-1)
            if (agent["agent_id"] != author_id or f"@{author_id}" in mentions)
            and _relevant(message, agent)]


def post_board_message(store, *, scope, author_id, author_role, tag, body, mentions=None,
                       meta=None, event_key=None, wake_callback=None, reviewer_event_type=None):
    scope, tag, body = str(scope or "").strip(), str(tag or "").strip().upper(), str(body or "").strip()
    if tag not in BOARD_TAGS or not scope or not body:
        raise ValueError("scope, body and a valid board tag are required")
    if scope.casefold() == "global":
        scope = "global"
    if meta is not None and not isinstance(meta, dict):
        raise ValueError("meta must be an object")
    mentions = normalize_mentions(mentions)
    targets = [a["agent_id"] for a in resolve_target_agents(store, scope, mentions, author_id=author_id, tag=tag)]
    message = store.append_board_message(scope=scope, author_id=author_id, author_role=author_role,
                                         tag=tag, body=body, mentions=mentions, meta=meta,
                                         event_key=event_key, targets=targets)
    woken = []
    if message.pop("duplicate", False):
        targets = []
    else:
        seq = message["seq"]
        if scope != "global" and tag in ("SUBMIT_REQ", "RECEIPT", "ESCAPE"):
            payload = {**message["meta"], "board_seq": seq, "body": body,
                       "author_id": author_id, "tag": tag}
            inbox_runtime.enqueue_event(store, inbox_runtime.reviewer_inbox_key(scope), reviewer_event_type or tag,
                                        payload, dedup_key=f"board:{seq}:reviewer")
            if tag == "ESCAPE" or (tag == "RECEIPT" and message["meta"].get("drift_alerts")):
                inbox_runtime.enqueue_event(store, inbox_runtime.dreamer_inbox_key(scope),
                                            "ESCAPE" if tag == "ESCAPE" else "DRIFT_ALERT", payload,
                                            dedup_key=f"board:{seq}:dreamer")
        if wake_callback:
            try:
                woken = list(wake_callback(targets, message) or [])
            except Exception:
                _LOG.debug("Deferred board wake for #%s", seq, exc_info=True)
    return {"ok": True, "seq": message["seq"], "message": message, "woken_targets": woken,
            "queued_targets": [agent for agent in targets if agent not in woken]}


def read_board_messages(store, *, since=0, scope=None, tags=None, limit=30, seqs=None,
                        include_global=True, reader_agent_id=None, tail=False, before=None):
    messages = store.list_board_messages(since=since, scope=scope, tags=tags,
                                         limit=max(1, min(200, int(limit))), seqs=seqs,
                                         include_global=include_global, tail=tail, before=before)
    if reader_agent_id and messages:
        store.mark_board_read(reader_agent_id, messages[-1]["seq"])
    return {"ok": True, "messages": messages, "latest_seq": store.latest_board_seq()}


def build_unread_injection(store, agent_id, *, consume=True):
    agent = store.get_agent(agent_id)
    if not agent:
        return "", 0
    after = store.get_board_cursor(agent_id)["last_read_seq"]
    before = store.latest_board_seq() + 1
    lines, size, first, last = [], 0, 0, after
    while messages := store.list_board_messages(since=last, before=before, limit=100):
        for message in messages:
            addressed = message["author_id"] != agent_id or f"@{agent_id}" in message["mentions"]
            if addressed and _relevant(message, agent):
                line = (f"#{message['seq']} [{message['scope']} · {message['tag']}] "
                        f"{message['author_id']}: {message['body'][:1400]}")
                if lines and size + len(line) > _INJECTION_LIMIT:
                    break
                size += len(line) + 1
                lines.append(line)
                first = first or message["seq"]
            last = message["seq"]
        else:
            continue
        break
    if consume and last > after:
        store.mark_board_read(agent_id, last)
    if not lines:
        return "", last
    return f"[BLACKBOARD UPDATES #{first}..#{last}]\n" + "\n".join(lines), last
