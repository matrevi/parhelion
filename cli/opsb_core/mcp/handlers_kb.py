"""MCP tool handlers for Triad Knowledge Base (`parhelion_kb_query`, `record`, `feedback`)."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .. import config as _cfg
from ..drivers.base import load_parhelion_config, resolve_parhelion_home
from ..knowledge.evolution import record_kb_entry, record_kb_feedback, verify_workspace_evidence
from ..knowledge.query import EVIDENCE_CLASSES, format_prompt_cache_digest, get_kb_entry, query_kb
from ..knowledge.seeding import ensure_triad_kb_seeded
from .paging import PAGE_KEYS, page_window, paginate_keys

AUX_KB_ROLES = frozenset({"knowledge", "scout", "bench_calibrator", "bench-author"})

SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
KB_DEFAULT_LIMIT = 3
KB_FULL_DEFAULT_LIMIT = 8
KB_SUMMARY_LIMIT = 600
KB_PAGE_MAX = 50


def _validate_evidence(
    *, problem: str, sha: str, verdict: str,
    delta_raw: float | None = None, delta_us: float | None = None, note: str = "",
    evidence_class: str = "",
) -> dict[str, Any]:
    if not str(problem or "").strip():
        raise ValueError("Evidence gate rejected write: non-empty 'problem' is required.")
    sha_s = str(sha or "").strip()
    if not SHA_RE.match(sha_s):
        raise ValueError("Evidence gate rejected write: 'sha' must be 7-40 hex characters.")
    v = str(verdict or "").strip().lower()
    if v not in ("win", "fail", "anti-pattern"):
        raise ValueError("Evidence gate rejected write: 'verdict' must be 'win', 'fail', or 'anti-pattern'.")
    note_s = str(note or "").strip()
    if delta_raw is None and delta_us is None and ("profiler" not in note_s.lower()) and ("online" not in note_s.lower()):
        raise ValueError(
            "Evidence gate rejected write: provide at least one measurable metric "
            "('delta_raw', 'delta_us', or 'note' citing 'profiler' / 'online')."
        )
    ev_class = str(evidence_class or "").strip().lower()
    if ev_class and ev_class not in EVIDENCE_CLASSES:
        raise ValueError("Evidence gate rejected write: 'evidence_class' must be 'local', 'paired', or 'online_receipt'.")
    return {
        "problem": str(problem).strip(), "sha": sha_s, "verdict": v,
        "evidence_class": ev_class or "local",
        "delta_raw": float(delta_raw) if delta_raw is not None else None,
        "delta_us": float(delta_us) if delta_us is not None else None,
        "note": note_s, "recorded_at": _cfg.utc_now().isoformat(),
    }


def _compact_kb_entry(entry: Any) -> Any:
    """Keep id, pillar, title, confidence, tags and a summary of at most 600 characters."""
    if not isinstance(entry, dict):
        return entry
    summary = str(entry.get("summary") or "").strip()
    if not summary:
        summary = str(entry.get("body") or entry.get("markdown") or entry.get("doc_markdown")
                      or entry.get("transferable_rule") or entry.get("code") or "").strip()
    summary = " ".join(summary.split())
    if len(summary) > KB_SUMMARY_LIMIT:
        summary = summary[:KB_SUMMARY_LIMIT - 3].rstrip() + "..."
    tags = entry.get("tags")
    if not isinstance(tags, list):
        tags = []
        for key in ("bottlenecks", "regimes", "dtypes"):
            tags.extend(str(t) for t in (entry.get(key) or []) if str(t).strip() and str(t) not in tags)
    out = {"id": entry.get("id"), "pillar": entry.get("pillar"), "title": entry.get("title"),
           "confidence": entry.get("confidence"), "tags": tags, "summary": summary}
    if entry.get("pillar") == "hardware" and isinstance(entry.get("evidence_composition"), dict):
        # Keep the brief honest about evidence strength (P28 scope 1/3).
        out["evidence"] = entry["evidence_composition"]
        out["validation"] = "pending" if entry.get("pending_validation") else "strong"
    return out


def _compact_kb_result(res: dict[str, Any]) -> dict[str, Any]:
    out = {k: res[k] for k in ("result_count", "anti_pattern_count", "digest") if k in res}
    for key in ("results", "anti_patterns"):
        if key in res:
            out[key] = [_compact_kb_entry(e) for e in (res.get(key) or [])]
    out["full_hint"] = "full=true returns complete entries"
    return out


def _format(args: dict[str, Any]) -> str:
    """``brief`` (default) or ``full``; the legacy ``full=true`` boolean is the same request."""
    raw = args.get("format")
    if raw is None:
        return "full" if bool(args.get("full", False)) else "brief"
    mode = str(raw).strip().lower()
    if mode not in ("brief", "full"):
        raise ValueError("format must be brief or full")
    return mode


def tool_parhelion_kb_query(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Ranked KB entries; brief keeps 3 entries of 600 characters, full keeps complete entries."""
    mode = _format(args)
    default = KB_FULL_DEFAULT_LIMIT if mode == "full" else KB_DEFAULT_LIMIT
    offset, limit = page_window(args, default=default, maximum=KB_PAGE_MAX)
    # One row beyond the page tells us whether another page exists without a count query.
    res = _kb_query_full(args, limit=offset + limit + 1)
    out = res if mode == "full" else _compact_kb_result(res)
    # 4.2 J-1: ``entries`` mirrors ``results`` for older readers of the query layer; in a model's
    # reply it only doubled the payload (48% of a brief reply), so the MCP answer keeps ``results``.
    out.pop("entries", None)
    if isinstance(out.get("anti_patterns"), list):  # anti-patterns are not paged; keep the page size
        out["anti_patterns"] = out["anti_patterns"][:limit]
    total = len(out.get("results") or [])  # the ranked list from the first entry, before paging
    paginate_keys(out, PAGE_KEYS["parhelion_kb_query"], args, total=total,
                  default=default, maximum=KB_PAGE_MAX)
    if "result_count" in out:  # the counts describe the page the caller receives
        out["result_count"] = len(out.get("results") or [])
    if "anti_pattern_count" in out:
        out["anti_pattern_count"] = len(out.get("anti_patterns") or [])
    return out


def _kb_query_full(args: dict[str, Any], *, limit: int) -> dict[str, Any]:
    bottlenecks = [str(x) for x in (args.get("bottlenecks") or []) if str(x).strip()]
    regime, dtype, pillar = args.get("regime"), args.get("dtype"), args.get("pillar")
    text = str(args.get("text") or "")
    include_anti = bool(args.get("include_anti_patterns", True))
    # Refill missing template documents even when the indexes already exist.
    ensure_triad_kb_seeded(parhelion_home=resolve_parhelion_home())
    res = query_kb(
        bottlenecks=bottlenecks or None, regime=regime, dtype=dtype,
        pillar=None if pillar in (None, "all") else pillar,
        text=text, include_anti_patterns=include_anti, limit=limit,
    )
    if args.get("digest"):
        res["digest"] = format_prompt_cache_digest(res)
    return res


def _caller_kb_identity(args: dict[str, Any], workspace: Path) -> tuple[str, str]:
    """Return ``(normalized_role, model)`` for the calling agent/session."""
    role = str(args.get("_caller_role") or "").strip().lower()
    model = ""
    agent_id = str(args.get("_caller_agent_id") or "").strip()
    if agent_id:
        try:
            from ..agents.bus_store import AgentBusStore
            rec = AgentBusStore(workspace).get_agent(agent_id) or {}
            bus_role = str(rec.get("role_label") or "").strip().lower()
            if not role or role == "worker":
                role = bus_role or role
            model = str(rec.get("model") or "").strip()
        except Exception:
            pass
    return role, model


def _kb_force_unverified_enabled() -> bool:
    try:
        cfg = load_parhelion_config()
        guid = cfg.get("guidance") if isinstance(cfg.get("guidance"), dict) else {}
        harv = guid.get("kb_harvester") if isinstance(guid.get("kb_harvester"), dict) else {}
        return bool(harv.get("force_unverified", True))
    except Exception:
        return True


def tool_parhelion_kb_record(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    pillar = str(args.get("pillar") or "").strip().lower()
    if pillar not in ("snippets", "hardware", "community"):
        raise ValueError("Invalid 'pillar': must be 'snippets', 'hardware', or 'community'.")
    title, summary = str(args.get("title") or "").strip(), str(args.get("summary") or "").strip()
    if not title or not summary:
        raise ValueError("'title' and 'summary' must be non-empty.")

    evidence = _validate_evidence(
        problem=str(args.get("problem") or ""), sha=str(args.get("sha") or ""), verdict=str(args.get("verdict") or ""),
        delta_raw=args.get("delta_raw"), delta_us=args.get("delta_us"), note=str(args.get("note") or ""),
        evidence_class=str(args.get("evidence_class") or ""),
    )
    evidence["workspace"] = str(workspace)
    caller_role, caller_model = _caller_kb_identity(args, workspace)
    is_aux = caller_role in AUX_KB_ROLES
    force_unverified = is_aux and _kb_force_unverified_enabled()
    if is_aux:
        ok, why = verify_workspace_evidence(
            workspace, evidence["problem"], evidence["sha"], evidence_class=evidence.get("evidence_class", ""),
        )
        if not ok:
            raise ValueError(f"KB anti-poisoning gate rejected write: {why}")

    portability = "anti-pattern" if evidence["verdict"] == "anti-pattern" else str(args.get("portability") or ("native-accel" if pillar in ("snippets", "hardware") else "portable"))
    payload: dict[str, Any] = {
        "title": title, "summary": summary,
        "bottlenecks": [str(x) for x in (args.get("bottlenecks") or []) if str(x).strip()],
        "regimes": [str(x) for x in (args.get("regimes") or []) if str(x).strip()],
        "dtypes": [str(x) for x in (args.get("dtypes") or []) if str(x).strip()],
        "portability": portability, "code": args.get("code"),
        "markdown": args.get("doc_markdown"), "doc_markdown": args.get("doc_markdown"), "evidence": evidence,
    }
    if is_aux:
        payload["author_role"] = "kb_harvester" if caller_role == "knowledge" else caller_role
        if caller_model:
            payload["author_model"] = caller_model
        if force_unverified:
            payload["force_unverified"] = True

    return record_kb_entry(pillar, payload)


def tool_parhelion_kb_feedback(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    entry_id = str(args.get("entry_id") or "").strip()
    if not entry_id:
        raise ValueError("'entry_id' is required for parhelion_kb_feedback")
    evidence = _validate_evidence(
        problem=str(args.get("problem") or ""), sha=str(args.get("sha") or ""), verdict=str(args.get("verdict") or ""),
        delta_raw=args.get("delta_raw"), delta_us=args.get("delta_us"), note=str(args.get("note") or ""),
        evidence_class=str(args.get("evidence_class") or ""),
    )
    evidence["workspace"] = str(workspace)
    promote_code = args.get("promote_snippet_code")
    caller_role, _ = _caller_kb_identity(args, workspace)
    is_aux = caller_role in AUX_KB_ROLES
    if is_aux:
        ok, why = verify_workspace_evidence(
            workspace, evidence["problem"], evidence["sha"], evidence_class=evidence.get("evidence_class", ""),
        )
        if not ok:
            raise ValueError(f"KB anti-poisoning gate rejected feedback: {why}")
    allow_promote = caller_role != "knowledge"
    if not allow_promote:
        if promote_code and str(promote_code).strip():
            raise PermissionError(
                "knowledge role cannot promote snippets or KB entries to verified; "
                "promotion requires orchestrator/skill_curator or an independent implementer win."
            )
        if evidence["verdict"] == "win":
            ensure_triad_kb_seeded(parhelion_home=resolve_parhelion_home())
            try:
                existing = get_kb_entry(entry_id)
            except Exception:
                existing = None
            if existing and existing["status"] == "unverified":
                raise PermissionError(
                    "knowledge role cannot promote unverified KB entries to verified; "
                    "promotion requires orchestrator/skill_curator or an independent implementer win."
                )

    return record_kb_feedback(
        entry_id, evidence["verdict"], evidence,
        promote_snippet_code=promote_code, allow_promote=allow_promote,
    )
