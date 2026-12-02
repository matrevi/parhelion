"""JSON Schema definitions for the role-scoped Parhelion MCP tools.

The whole table rides on every model call, so a description here is context, not documentation: one
sentence of what the tool does plus the constraint a caller must not get wrong. A parameter carries a
note only when its name, type and enum do not already say it. Column meanings of the report views live in
the tool (``report(view="help")``), not in the schema. ``cli/tests/test_mcp_server.py`` pins the
serialized size of both role tables: a new tool or a longer description has to pay for itself there.
"""
from __future__ import annotations

from typing import Any

_STRING = {"type": "string"}
_STRINGS = {"type": "array", "items": _STRING}
_BOARD_FILTERS = {"since": {"type": "integer"}, "scope": _STRING, "tags": _STRINGS}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}
_NUMBER = {"type": "number"}
_WAIT_SOURCES = {"type": "array", "items": {
    "enum": ["inbox", "test", "agent", "judge", "board", "outbox", "approvals"],
}}

TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": "board_post",
        "description": "Post a collaboration card and wake mentioned seats.",
        "inputSchema": {"type": "object", "properties": {
            "scope": _STRING, "tag": _STRING, "body": _STRING, "mentions": _STRINGS,
            "meta": {"type": "object"},
        }, "required": ["tag", "body"]},
    },
    {
        "name": "board_read",
        "description": "Read blackboard cards in sequence order.",
        "inputSchema": {"type": "object", "properties": {
            **_BOARD_FILTERS, "limit": {"type": "integer"}, "include_global": {"type": "boolean"},
            "seqs": {"type": "array", "items": {"type": "integer"}},
        }},
    },
    {
        "name": "board_wait",
        "description": "Block for blackboard updates for up to 50 seconds.",
        "inputSchema": {"type": "object", "properties": {
            **_BOARD_FILTERS, "mentions_only": {"type": "boolean"}, "timeout_sec": {"type": "number"},
        }},
    },
    {
        "name": "reviewer_gate",
        "roles": ("orchestrator", "bench_reviewer", "bench_calibrator"),
        "description": "Queue a validated SHA or request revisions. Resume with an approved approval_id.",
        "inputSchema": {"type": "object", "properties": {
            "problem": _STRING, "sha": _STRING, "decision": {"enum": ["APPROVE", "REVISE"]},
            "rationale": _STRING, "submit_now": _BOOL, "approval_id": _STRING, "allow_defer": _BOOL,
            "force_high_risk": _BOOL, "intent": {"enum": ["exploit", "probe", "restore"]},
        }, "required": ["problem", "sha", "decision", "rationale"]},
    },
    {
        "name": "outbox", "roles": ("orchestrator",),
        "description": "Read or acknowledge Quiet Outbox events.",
        "inputSchema": {"type": "object", "properties": {
            "action": {"enum": ["list", "ack"]}, "since_seq": _INT, "unacked_only": _BOOL,
            "limit": _INT, "seqs": {"type": "array", "items": _INT}, "ack_all": _BOOL,
        }},
    },
    {
        "name": "approval", "roles": ("orchestrator",),
        "description": "List or resolve deferred approval tickets.",
        "inputSchema": {"type": "object", "properties": {
            "action": {"enum": ["list", "resolve"]}, "approval_id": _STRING,
            "status": {"enum": ["pending", "approved", "rejected", "all"]},
            "problem": _STRING, "limit": _INT, "decision": {"enum": ["APPROVE", "REJECT"]}, "note": _STRING,
        }},
    },
    {
        "name": "war_room",
        "description": "Read redlines and the problem War Room, append a note, or run Dreamer.",
        "inputSchema": {"type": "object", "properties": {
            "action": {"enum": ["read", "dream", "append_note"]}, "problem": _STRING,
            "reason": _STRING, "body": _STRING, "tag": _STRING, "seat": _STRING,
        }},
    },
    {
        "name": "timer",
        "description": "Schedule, list, or cancel inbox timers for your problem.",
        "inputSchema": {"type": "object", "properties": {
            "action": {"enum": ["schedule", "list", "cancel"]}, "problem": _STRING,
            "target_inbox": _STRING, "event_type": _STRING, "delay_sec": _NUMBER,
            "interval_sec": _NUMBER, "payload": {"type": "object"}, "dedup_key": _STRING,
            "timer_id": _STRING, "status": _STRING, "limit": _INT,
        }},
    },
    {
        "name": "suite_update",
        "roles": ("orchestrator", "bench_reviewer", "bench_calibrator"),
        "description": "Update suite atomically. Ops: upsert_variant, replace_timed, move_to_guard, set_weight, remove_variant.",
        "inputSchema": {"type": "object", "properties": {
            "problem": _STRING, "ops": {"type": "array", "items": {"type": "object"}}, "reason": _STRING,
        }, "required": ["problem", "ops", "reason"]},
    },
    {
        "name": "seat_source",
        "roles": ("orchestrator", "worker"),
        "description": "Read seat source or suite. Implementation seats can preview unapplied kernel edits.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
            "file": {"enum": ["kernel.asc", "main.asc", "reference.py", "sample.py", "PROBLEM.md", "README.md", "suite.json"]},
            "problem": _STRING,
            "seat": _STRING,
            "agent_id": _STRING,
            "offset": {"type": "integer", "minimum": 0},
            "sha256": {"type": "string"},
            "edits": {"type": "array", "items": {"type": "object", "properties": {
                "before": {"type": "string"}, "after": {"type": "string"}}, "required": ["before", "after"]}},
        }},
    },
    {
        "name": "inspect",
        "roles": ("orchestrator", "worker"),
        "description": "X-ray: elf, sdk, history_diff, stage_breakdown, worktree_diff, suite.",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"enum": ["elf", "sdk", "history_diff", "stage_breakdown", "worktree_diff", "suite"]},
                "problem": {"type": "string"},
                "sha": {"type": "string"},
                "base_sha": {"type": "string"},
                "query": {"type": "string"},
                "path": {"type": "string"},
                "seat": _STRING,
                "limit": {"type": "integer", "minimum": 1},
                "offset": {"type": "integer", "minimum": 0},
            },
            "required": ["kind"],
        },
    },
    {
        "name": "status",
        "description": "Scores, quota, problems. Pass rev as if_rev; wait via wait.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem": {"type": "string"},
                "if_rev": {"type": "string"},
                "include_npu": {"type": "boolean"},
                "include_queue": {"type": "boolean"},
                "format": {"type": "string", "enum": ["brief", "full"]},
                "verbose": {"type": "boolean"},
                "detail": {"type": "boolean"},
            },
        },
    },
    {
        "name": "report",
        "description": "Views: per_case, diff, history, queue, board, bottleneck, rules, close, sweep, env, help. Source of truth; never read ~/.parhelion or ~/.judge.",
        "roles": ("orchestrator", "worker"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "view": {"type": "string", "enum": ["per_case", "diff", "history", "queue", "board", "bottleneck", "rules", "close", "sweep", "env", "help"]},
                "problem": {"type": "string", "description": "worker: own problem"},
                "sha": {"type": "string"},
                "base": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "offset": {"type": "integer", "minimum": 0},
                "cursor": {"type": "string"},
                "metric": {"type": "string", "enum": ["size", "compile", "cold", "pmu", "roi"]},
            },
            "required": ["view"],
        },
    },
    {
        "name": "spill_read",
        "roles": ("orchestrator", "worker"),
        "description": "Read a spilled reply window via path and next_offset (workers: own only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "offset": {"type": "integer", "minimum": 0},
                "limit": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
        },
    },
    {
        "name": "bench_diagnose",
        "description": "Diagnose headroom strata, residuals, calibration trust and ESCAPE_LOCK.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem": {"type": "string"},
                "sha": {"type": "string"},
                "verbose": {"type": "boolean"},
            },
        },
    },
    {
        "name": "pmu_card",
        "description": "PMU bottleneck card: ours/torch ratio per bucket.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem": {"type": "string"},
                "sha": {"type": "string"},
                "top_n": {"type": "integer"},
            },
            "required": ["problem"],
        },
    },
    {
        "name": "elf_cold3_check",
        "description": "ELF .o/.text/template redlines and 3-run cold-start DVFS spikes.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem": {"type": "string"},
                "sha": {"type": "string"},
            },
            "required": ["problem"],
        },
    },
    {
        "name": "kb_query",
        "description": "Query 5-pillar KB by symptom, regime, dtype or text (brief|full, paged).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "bottlenecks": {"type": "array", "items": {"type": "string"}},
                "regime": {"type": "string"},
                "dtype": {"type": "string"},
                "pillar": {"type": "string", "enum": ["breakthrough", "snippets", "hardware", "community", "bugs", "all"]},
                "text": {"type": "string"},
                "include_anti_patterns": {"type": "boolean"},
                "limit": {"type": "integer"},
                "offset": {"type": "integer", "minimum": 0},
                "cursor": {"type": "string"},
                "digest": {"type": "boolean"},
                "format": {"type": "string", "enum": ["brief", "full"]},
                "full": {"type": "boolean"},
            },
        },
    },
    {
        "name": "kb_record",
        "description": "Propose a snippet, hardware law, community card or anti-pattern (evidence-gated).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pillar": {"type": "string", "enum": ["snippets", "hardware", "community"]},
                "title": {"type": "string"},
                "summary": {"type": "string"},
                "problem": {"type": "string"},
                "sha": {"type": "string"},
                "verdict": {"type": "string", "enum": ["win", "fail", "anti-pattern"]},
                "bottlenecks": {"type": "array", "items": {"type": "string"}},
                "regimes": {"type": "array", "items": {"type": "string"}},
                "dtypes": {"type": "array", "items": {"type": "string"}},
                "portability": {"type": "string", "enum": ["native-accel", "portable", "remap-to-accel", "anti-pattern"]},
                "code": {"type": "string"},
                "doc_markdown": {"type": "string"},
                "delta_raw": {"type": "number"},
                "delta_us": {"type": "number"},
                "note": {"type": "string"},
                "evidence_class": {"type": "string", "enum": ["local", "paired", "online_receipt"]},
            },
            "required": ["pillar", "title", "summary", "problem", "sha", "verdict"],
        },
    },
    {
        "name": "kb_feedback",
        "description": "Record win/fail/anti-pattern evidence on a KB; drives promotion.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "entry_id": {"type": "string"},
                "verdict": {"type": "string", "enum": ["win", "fail", "anti-pattern"]},
                "problem": {"type": "string"},
                "sha": {"type": "string"},
                "delta_raw": {"type": "number"},
                "delta_us": {"type": "number"},
                "note": {"type": "string"},
                "evidence_class": {"type": "string", "enum": ["local", "paired", "online_receipt"]},
                "promote_snippet_code": {"type": "string"},
            },
            "required": ["entry_id", "verdict", "problem", "sha"],
        },
    },
    {
        "name": "test",
        "description": "Submit test run (request_id <=2s); pass wait_sec (<=45) for inline wait or call test_wait.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem": {"type": "string"},
                "format": {"type": "string", "enum": ["brief", "full"]},
                "sha": {"type": "string"},
                "level": {"type": "string", "enum": ["sim", "probe", "smoke", "standard", "final"]},
                "cases": {"type": "array", "items": {"type": "string"}},
                "remeasure": {"type": "boolean"},
                "force_rerun": {"type": "boolean"},
                "reason": {"type": "string"},
                "build_only": {"type": "boolean"},
                "compare": {"type": "string"},
                "wait_sec": {"type": "number", "minimum": 0, "maximum": 45},
            },
            "required": ["problem"],
        },
    },
    {
        "name": "test_wait",
        "description": "Wait <=45s (default 30) for a test request; wait covers several.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "request_id": {"type": "string"},
                "wait_sec": {"type": "number", "minimum": 1, "maximum": 45},
                "format": {"type": "string", "enum": ["brief", "full"]},
            },
            "required": ["request_id"],
        },
    },
    {
        "name": "test_cancel",
        "description": "Cancel a running test request (workers: own only).",
        "inputSchema": {
            "type": "object",
            "properties": {"request_id": {"type": "string"}},
            "required": ["request_id"],
        },
    },
    {
        "name": "test_plan",
        "hidden_for_roles": ("worker",),
        "description": "Deprecated; use test.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem": {"type": "string"},
                "sha": {"type": "string"},
                "mode": {"type": "string", "enum": ["build-only", "fast", "full"]},
                "level": {"type": "string", "enum": ["sim", "probe", "smoke", "standard", "final"]},
                "execute": {"type": "boolean"},
                "cases": {"type": "array", "items": {"type": "string"}},
                "bucket": {"type": "string"},
                "experiment": {"type": "string"},
                "profile": {"type": "string"},
                "timing": {"type": "string", "enum": ["off", "perf", "all"]},
                "repeats": {"type": "integer", "minimum": 1},
                "remeasure": {"type": "boolean"},
                "suite": {"type": "string", "enum": ["adaptive", "all"]},
            },
            "required": ["problem"],
        },
    },
    {
        "name": "suite_propose",
        "roles": ("orchestrator", "bench_calibrator", "bench_reviewer"),
        "description": "Append local/* calibration variants (<=4/call, <=20/op).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem": {"type": "string"},
                "variants": {"type": "array", "items": {"type": "object"}},
                "rationale": {"type": "string"},
                "receipt_id": {"type": "string"},
            },
            "required": ["problem", "variants", "rationale"],
        },
    },
    {
        "name": "submit_gate",
        "description": "4-stage gate: preview default; enqueue=true queues passing SHA; intent=probe|restore.",
        "roles": ("orchestrator", "worker"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem": {"type": "string"},
                "sha": {"type": "string"},
                "note": {"type": "string"},
                "hypothesis_id": {"type": "string"},
                "predicted_effect": {"type": "object"},
                "enqueue": {"type": "boolean"},
                "force": {"type": "boolean"},
                "intent": {"type": "string", "enum": ["exploit", "probe", "restore"]},
            },
            "required": ["problem"],
        },
    },
    {
        "name": "escape_status",
        "description": "Escape locks per WA/RE receipt: reproducer, trial and next step.",
        "roles": ("orchestrator", "worker"),
        "inputSchema": {
            "type": "object",
            "properties": {"problem": {"type": "string"}},
            "required": ["problem"],
        },
    },
    {
        "name": "escape_rebind",
        "description": "Rebind escape lock trial to an unsubmitted repair SHA.",
        "roles": ("orchestrator", "worker"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem": {"type": "string"},
                "receipt": {"type": "string"},
                "sha": {"type": "string"},
                "review": {"type": "string"},
            },
            "required": ["problem", "receipt", "sha"],
        },
    },
    {
        "name": "escape_reproducer",
        "description": "Reproducer variants for a WA/RE receipt and confirming test calls.",
        "roles": ("orchestrator", "worker"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "problem": {"type": "string"},
                "receipt": {"type": "string"},
            },
            "required": ["problem", "receipt"],
        },
    },
    {
        "name": "note",
        "description": "Write one ledger entry; returns its id. A status change is a new row with supersedes.",
        "roles": ("orchestrator", "worker"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["hypothesis", "experiment", "insight", "failure", "decision", "constraint"]},
                "claim": {"type": "string", "description": "one assertive sentence, <=240 chars"},
                "why": {"type": "string"},
                "scope": {"type": "object"},
                "sha": {"type": "string"},
                "base_sha": {"type": "string"},
                "evidence": {"type": "array", "items": {"type": "string"}},
                "confidence": {"type": "string", "enum": ["inferred", "speculative"]},
                "links": {"type": "array", "items": {"type": "string"}},
                "supersedes": {"type": "array", "items": {"type": "string"}},
                "id": {"type": "string"},
                "revisit_if": {"type": "string"},
                "status": {"type": "string", "enum": ["open", "queued", "testing", "confirmed", "refuted", "inconclusive", "abandoned"]},
                "predicted_effect": {"type": "object"},
                "test_plan": {"type": "string"},
                "priority": {"type": "integer", "minimum": 1, "maximum": 5},
                "actionable_next": {"type": "string"},
                "est_gain": {"type": "object"},
                "cases": {"type": "array", "items": {"type": "string"}},
                "approach": {"type": "string"},
                "why_failed": {"type": "string"},
                "cost_spent": {"type": "string"},
                "retry_conditions": {"type": "string"},
                "chosen": {"type": "string"},
                "rejected": {"type": "string"},
                "reason": {"type": "string"},
                "text": {"type": "string"},
                "rule_source": {"type": "string"},
                "lesson": {"type": "string"},
                "problem": {"type": "string", "description": "orchestrator only"},
                "worker": {"type": "string"},
            },
            "required": ["type"],
        },
    },
    {
        "name": "ledger",
        "description": "One ledger view, one line per entry: open, unexploited, failures, case:<id>, since:<id>.",
        "roles": ("orchestrator", "worker"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "view": {"type": "string"},
                "problem": {"type": "string"},
                "worker": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 40},
                "offset": {"type": "integer", "minimum": 0},
                "cursor": {"type": "string"},
            },
        },
    },
    {
        "name": "recall",
        "description": "Search the problem's ledger, handoffs, session log and notes.",
        "roles": ("orchestrator", "worker"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 40},
                "problem": {"type": "string"},
                "worker": {"type": "string"},
                "refresh": {"type": "boolean"},
            },
        },
    },
    {
        "name": "harness_pool",
        "description": "Orchestrator, external Harnesses, squads and strategic alerts.",
        "annotations": {"readOnlyHint": True},
        "roles": ("orchestrator",),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "sprint_start",
        "description": "Start/reuse/stop/replace/adjust seats; preview plans branches; supports base_sha.",
        "roles": ("orchestrator",),
        "inputSchema": {"type": "object", "properties": {
            "driver": {"type": "string"}, "preview": {"type": "boolean"},
            "mode": {"type": "string", "enum": ["solo", "dual", "full", "race", "pipeline", "explore"], "description": "solo|dual|full|race(N)|pipeline|explore(solo+architect)"},
            "problems": {"type": "array", "items": {"anyOf": [{"type": "string"}, {"type": "object"}]}},
            "seats": {"type": "integer"},
            "role": {"type": "string", "enum": ["worker", "knowledge", "scout", "architect", "bench_calibrator", "bench_reviewer"]},
            "adjust": {"type": "boolean"},
            "stop": {"type": "array", "items": {"type": "string"}},
            "force_stop": {"type": "boolean"},
            "stop_reason": {"type": "string"},
            "replace": {"type": "array", "items": {"type": "string"}},
            "enable_auto_submit": {"type": "boolean", "description": "only when user asks"}
        }},
    },
    {
        "name": "agent_spawn",
        "description": "Spawn non-blocking external worker (or distinct-model aux worker).",
        "roles": ("orchestrator",),
        "inputSchema": {
            "type": "object",
            "properties": {
                "driver": {"type": "string", "enum": ["antigravity", "codex", "claude", "deepseek", "pi"]},
                "model": {"type": "string"},
                "task": {"type": "string"},
                "role_label": {"type": "string"},
                "problem": {"type": "string"},
                "collab_mode": {"type": "string", "enum": ["orthogonal", "pipeline", "solo"]},
                "axis": {"type": "string"},
                "worktree_mode": {"type": "string", "enum": ["isolated", "readonly", "shared"]},
                "track": {"type": "string"},
            },
            "required": ["driver", "task"],
        },
    },
    {
        "name": "agent_send",
        "description": "Send strategic adjustment or interrupt to a worker.",
        "roles": ("orchestrator",),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "message": {"type": "string"},
                "delivery": {"type": "string", "enum": ["queue", "interrupt"]},
            },
            "required": ["agent_id", "message"],
        },
    },
    {
        "name": "agent_wait",
        "description": "Block (<=45s) for strategic events; wait covers all.",
        "roles": ("orchestrator",),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_seq": {"type": "integer"},
                "agent_ids": {"type": "array", "items": {"type": "string"}},
                "problem": {"type": "string"},
                "strategic_only": {"type": "boolean"},
                "timeout_sec": {"type": "number"},
            },
        },
    },
    {
        "name": "wait",
        "description": "Wait for changes since rev (max 50s). Outbox and approvals require orchestrator.",
        "roles": ("orchestrator", "worker"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "string", "description": "rev from last reply"},
                "until": _WAIT_SOURCES,
                "sources": _WAIT_SOURCES,
                "timeout": {"type": "number", "minimum": 0, "maximum": 50},
                "agent_ids": {"type": "array", "items": {"type": "string"}},
                "problem": {"type": "string"},
                "strategic_only": {"type": "boolean"},
            },
        },
    },
    {
        "name": "agent_peek",
        "description": "Read worker worktree/logs (<=8KB): files, file, log_tail, diff_stat.",
        "roles": ("orchestrator",),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "what": {"type": "string", "enum": ["files", "file", "log_tail", "diff_stat"]},
                "path": {"type": "string"},
                "lines": {"type": "string"},
            },
            "required": ["agent_id"],
        },
    },
    {
        "name": "agent_messages",
        "description": "Message history (worker or squad) plus diff stat and commit.",
        "roles": ("orchestrator",),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "problem": {"type": "string"},
                "since_seq": {"type": "integer"},
                "limit": {"type": "integer"},
                "offset": {"type": "integer", "minimum": 0},
                "cursor": {"type": "string"},
                "ack": {"type": "boolean"},
            },
        },
    },
    {
        "name": "agent_stop",
        "description": "Stop a worker process group; optional worktree cleanup.",
        "roles": ("orchestrator",),
        "inputSchema": {
            "type": "object",
            "properties": {
                "agent_id": {"type": "string"},
                "cleanup_worktree": {"type": "boolean"},
            },
            "required": ["agent_id"],
        },
    },
    {
        "name": "agent_report",
        "description": "Report progress/question; kind=result with SHA, evidence and next idea.",
        "roles": ("worker",),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["progress", "breakthrough", "stagnation", "escape_zero", "question", "result", "error"]},
                "summary": {"type": "string"},
                "no_gain_streak": {"type": "integer"},
                "artifacts": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["summary"],
        },
    },
    {
        "name": "squad",
        "roles": ("orchestrator", "worker"),
        "description": "List seats or send peer envelope: to (agent_id|role|all), claim (<=600), optional evidence{class,ref} "
                       "(default local/unverified), refs, ask; >2400 chars attach.",
        "inputSchema": {"type": "object", "properties": {
            "recipient": {"type": "string"},
            "to": {"type": "string"},
            "claim": {"type": "string"},
            "refs": {"type": "array", "items": {"type": "string"}},
            "evidence": {"type": "object", "properties": {
                "class": {"type": "string", "enum": ["local", "paired", "online_receipt"]},
                "ref": {"type": "string"}}, "required": ["class", "ref"]},
            "ask": {"type": "string"},
            "message": {"type": "string"},
            "request_id": {"type": "string"},
        }},
    },
    {
        "name": "agent_inbox",
        "description": "Worker-only: pending directives and broadcasts; ack read seq.",
        "roles": ("worker",),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since_seq": {"type": "integer"},
                "ack_seq": {"type": "integer"},
            },
        },
    },
]
