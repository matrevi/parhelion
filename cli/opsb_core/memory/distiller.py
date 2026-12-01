"""Event-triggered ThoughtCrystal distiller with a deterministic fallback and a bounded context slice."""
from __future__ import annotations

import datetime
import json
import re
from pathlib import Path
from typing import Any, Callable

from .. import config as _cfg
from .crystals import consolidate_crystal
from .schema import (
    BYTES_PER_TOKEN,
    CRYSTAL_MAX_TOKENS,
    CrystalEvidence,
    CrystalOrigin,
    CrystalTemporal,
    ThoughtCrystal,
    clip_utf8,
    normalize_evidence_tier,
    normalize_kind,
)
from .signature import extract_signature_from_text

TRIGGER_KINDS: tuple[str, ...] = (
    "speedup_jump",
    "near_miss_crash",
    "micro_cliff",
    "dead_end_boundary",
    "consecutive_fail_pivot",
    "explicit_insight",
    "handoff_compaction",
)

DEFAULT_DISTILL_WINDOW_LINES = 25
DEFAULT_MAX_INPUT_TOKENS = 3000
DEFAULT_MAX_OUTPUT_TOKENS = 300
DEFAULT_SPEEDUP_JUMP_MIN = 1.15
DEFAULT_RECEIPT_JUMP_RAW_MIN = 1.5

_FAIL_OUTCOMES = frozenset({"compile_fail", "WA", "RE", "TLE", "ERROR", "failed"})
_PASS_OUTCOMES = frozenset({"better", "neutral", "noise", "worse", "pass", "Pass", "PASS"})
_RESOURCE_RE = re.compile(
    r"ub\s*(?:overflow|spill|limit|exceed)|icache|elf|mix[-_ ]?block|>\s*8\s*mix|max_abs_err|runtime\s*error|syncall",
    re.I,
)
_MAX_ERR_RE = re.compile(r"max_abs_err\s*[=:]\s*([0-9]+(?:\.[0-9]+)?(?:e[+-]?\d+)?)", re.I)
_RECEIPT_SUMMARY = re.compile(
    r"(?:(?:.+?\s+)?receipt\s+[\w -]+|pass|accepted|runtime error|wrong answer|time limit exceeded|RE|WA|TLE)"
    r"\s+score\s*=\s*\S+(?:\s+gain\s*=\s*\S+)?", re.I,
)


def _is_hollow_receipt_text(text: str) -> bool:
    return not text.strip() or _RECEIPT_SUMMARY.fullmatch(text.strip()) is not None


_PROBE_SUMMARY = re.compile(
    r"(?:[a-f0-9]{7,40}\s+)?(?P<level>probe|smoke|standard|final):\s*"
    r"(?:better|worse|flat|neutral|noise|pass|fail)(?:\s*\((?P<metrics>[^()]*)\))?\.?", re.I,
)
_METRIC_TOKEN = re.compile(
    r"[a-f0-9]{7,40}|[\d.]+(?:x|[µu]s|ms|s)?|vs|baseline|base|sha|pass(?:ed)?|fail(?:ed)?|"
    r"timed|cases?|repeats?|total|none|[\s,;:+/%=-]+", re.I,
)
_LOGISTICS = re.compile(
    r"dns lookup failed|only sprint-integrator is present|awaits measured branch heads|"
    r"private checkouts? lack|expose baseline commit|fetchable ref|waiting for (?:a |the )?branch", re.I,
)
_MECHANISM = re.compile(
    r"\b(?:ub\b|mte[123]?\b|cube|aiv|aic|pipe_v|tpipe|til(?:e|ing)|gather|scatter|swizzle|simd|vector|"
    r"split-k|fp16|fp32|l1i|bank|align|unroll|coalesc|broadcast|prefix|reduc|cell-list|radix|stockham|"
    r"(?:aclrt)?malloc|syncall|dma)\w*", re.I,
)


def _is_hollow_probe_text(text: str) -> bool:
    match = _PROBE_SUMMARY.fullmatch(text.strip())
    return bool(match and not _METRIC_TOKEN.sub("", match["metrics"] or ""))


def _is_logistics_only_text(text: str) -> bool:
    return bool(_LOGISTICS.search(text) and not _MECHANISM.search(text))


def _mechanism_text(*fields: str) -> str:
    text = " ".join(dict.fromkeys(s.strip() for s in fields
                                  if not _is_hollow_receipt_text(s) and not _is_hollow_probe_text(s)))
    return "" if _is_logistics_only_text(text) else text


def _memory_settings(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(_cfg.DEFAULT_CONFIG.get("collective_memory") or {})
    try:
        doc = cfg if cfg is not None else _cfg.ConfigRepository.load()
    except Exception:
        doc = {}
    sec = doc.get("collective_memory") if isinstance(doc, dict) else None
    if isinstance(sec, dict):
        base.update(sec)
    return base


def resolve_distiller_target(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve the background distiller model from ``agents.role_models.knowledge`` (default gemini-4-hydrogen-high)."""
    s = _memory_settings(cfg)
    role = str(s.get("distill_role") or "knowledge").strip() or "knowledge"
    default_model = str(s.get("distill_model") or "gemini-4-hydrogen-high").strip()
    try:
        from ..drivers.registry import resolve_role_target
        doc = cfg if cfg is not None else _cfg.ConfigRepository.load()
        resolved = resolve_role_target(role, cfg=doc)
        if isinstance(resolved, dict) and (resolved.get("model") or resolved.get("driver")):
            return {
                "role": role,
                "driver": str(resolved.get("driver") or "antigravity"),
                "model": str(resolved.get("model") or default_model),
                "source": "role_models",
            }
    except Exception:
        pass
    try:
        doc = cfg if cfg is not None else _cfg.ConfigRepository.load()
        rm = ((doc.get("agents") or {}).get("role_models") or {}).get(role)
        if isinstance(rm, dict) and rm.get("model"):
            return {
                "role": role,
                "driver": str(rm.get("driver") or "antigravity"),
                "model": str(rm.get("model") or default_model),
                "source": "config.role_models",
            }
    except Exception:
        pass
    return {"role": role, "driver": "antigravity", "model": default_model, "source": "default"}


def slice_context_window(
    lines: list[str] | str,
    *,
    anchor_idx: int | None = None,
    max_lines: int = DEFAULT_DISTILL_WINDOW_LINES,
    max_input_tokens: int = DEFAULT_MAX_INPUT_TOKENS,
) -> str:
    """Slice at most ``max_lines`` (default <=25) lines around an inflection, strictly <= ``max_input_tokens``."""
    raw_lines = lines.splitlines() if isinstance(lines, str) else [str(x) for x in (lines or [])]
    limit_lines = max(1, min(int(max_lines), DEFAULT_DISTILL_WINDOW_LINES))
    if len(raw_lines) <= limit_lines:
        picked = raw_lines
    elif anchor_idx is None:
        picked = raw_lines[-limit_lines:]
    else:
        idx = max(0, min(len(raw_lines) - 1, int(anchor_idx)))
        half = limit_lines // 2
        start = max(0, idx - half)
        end = min(len(raw_lines), start + limit_lines)
        start = max(0, end - limit_lines)
        picked = raw_lines[start:end]
    joined = "\n".join(line.rstrip() for line in picked)
    max_bytes = max(256, int(max_input_tokens * BYTES_PER_TOKEN))
    encoded = joined.encode("utf-8")
    if len(encoded) <= max_bytes:
        return joined
    # Keep the tail around the inflection within the UTF-8 byte cap
    return encoded[-max_bytes:].decode("utf-8", "ignore").lstrip()


def _extract_max_abs_err(text: str) -> float | None:
    m = _MAX_ERR_RE.search(str(text or ""))
    if not m:
        return None
    try:
        return float(m.group(1))
    except ValueError:
        return None


def detect_inflection(
    event_type: str,
    payload: dict[str, Any],
    *,
    history: list[dict[str, Any]] | None = None,
    settings: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Detect a local, receipt or handoff inflection."""
    s = settings if settings is not None else _memory_settings()
    ev = str(event_type or "").strip().lower()
    speedup_min = float(s.get("speedup_jump_min") or DEFAULT_SPEEDUP_JUMP_MIN)
    receipt_min = float(s.get("receipt_jump_raw_min") or DEFAULT_RECEIPT_JUMP_RAW_MIN)

    # 1. Explicit insight / constraint / failure / dead_end note
    if ev in ("explicit_insight", "note", "parhelion_note"):
        note_type = str(payload.get("type") or "").strip().lower()
        if note_type in ("insight", "constraint", "failure", "dead_end", "dead_end_boundary"):
            claim = str(payload.get("claim") or payload.get("approach") or "").strip()
            if claim and _mechanism_text(claim, str(payload.get("why") or ""), str(payload.get("approach") or "")):
                return {
                    "trigger": "explicit_insight",
                    "suggested_kind": "dead_end_boundary" if note_type in ("failure", "dead_end", "dead_end_boundary")
                    else ("micro_cliff" if note_type == "constraint" else "pivot"),
                    "reason": f"worker note ({note_type})",
                }
        return None

    # 2. Compaction / handoff rescue
    if ev in ("handoff_compaction", "compaction", "handoff"):
        text = str(payload.get("narrative_final") or payload.get("summary") or payload.get("claim") or "").strip()
        if text or payload.get("lessons") or payload.get("avoid_patterns"):
            return {
                "trigger": "handoff_compaction",
                "suggested_kind": "pivot",
                "reason": "context compaction / seat handoff",
            }
        return None

    # 3. Receipt jump
    if ev in ("receipt", "online_receipt"):
        delta_raw = payload.get("delta_raw")
        if delta_raw is None:
            delta_raw = payload.get("gain")
        status = str(payload.get("status") or "").strip()
        if (status.lower() in ("pass", "accepted") and payload.get("beat_board") is True
                and isinstance(delta_raw, (int, float)) and float(delta_raw) >= max(1.5, receipt_min)):
            return {
                "trigger": "speedup_jump",
                "suggested_kind": "analog_template",
                "reason": f"online receipt delta=+{float(delta_raw):.2f} raw pts",
            }
        failures = {
            "Runtime Error": ("near_miss_crash", "near_miss"),
            "Wrong Answer": ("micro_cliff", "micro_cliff"),
            "Time Limit Exceeded": ("dead_end_boundary", "dead_end_boundary"),
        }
        status = {"RE": "Runtime Error", "WA": "Wrong Answer", "TLE": "Time Limit Exceeded"}.get(status, status)
        if status in failures:
            trigger, kind = failures[status]
            return {
                "trigger": trigger,
                "suggested_kind": kind,
                "reason": f"online {status} boundary",
            }
        return None

    # 4. Test / experiment events: check consecutive_fail_pivot, speedup_jump, near_miss_crash
    outcome = str(payload.get("outcome") or payload.get("status") or "").strip()
    actual = payload.get("actual_outcome") if isinstance(payload.get("actual_outcome"), dict) else {}
    speedup = payload.get("speedup")
    if speedup is None:
        speedup = actual.get("speedup")
    why_blob = " ".join(
        str(payload.get(k) or "") for k in ("claim", "why", "why_failed", "error", "note", "detail")
    )

    # 4a. Consecutive >=2 failures followed by green pass
    if outcome in _PASS_OUTCOMES and history:
        streak = 0
        for row in reversed(list(history)):
            r_out = str(row.get("outcome") or row.get("status") or "").strip()
            if r_out in _FAIL_OUTCOMES:
                streak += 1
            else:
                break
        if streak >= 2:
            return {
                "trigger": "consecutive_fail_pivot",
                "suggested_kind": "pivot",
                "reason": f"recovered to green after {streak} consecutive failures",
            }

    # 4b. Speedup jump >= 1.15x
    if outcome in _PASS_OUTCOMES and isinstance(speedup, (int, float)) and float(speedup) >= speedup_min:
        level = payload.get("level") or payload.get("test_level") or actual.get("level") or ev
        summary = _PROBE_SUMMARY.fullmatch(str(payload.get("claim") or "").strip())
        if summary:
            level = summary["level"].lower()
        if level in ("probe", "smoke") and not _mechanism_text(
                *(str(payload.get(k) or "") for k in ("claim", "why", "approach"))):
            return None
        return {
            "trigger": "speedup_jump",
            "suggested_kind": "analog_template",
            "reason": f"measured speedup={float(speedup):.2f}x (>= {speedup_min:.2f}x)",
        }

    # 4c. Near-miss: small precision error (< 1e-2) or resource/UB/ELF cliff or fast WA
    max_err = payload.get("max_abs_err")
    if max_err is None:
        max_err = _extract_max_abs_err(why_blob)
    if outcome in _FAIL_OUTCOMES:
        if isinstance(max_err, (int, float)) and 0.0 < float(max_err) < 1e-2:
            return {
                "trigger": "near_miss_crash",
                "suggested_kind": "near_miss",
                "reason": f"near-miss precision gap max_abs_err={float(max_err):.2e}",
            }
        if isinstance(speedup, (int, float)) and float(speedup) >= speedup_min:
            return {
                "trigger": "near_miss_crash",
                "suggested_kind": "near_miss",
                "reason": f"fast near-miss ({float(speedup):.2f}x) blocked by {outcome}",
            }
        if _RESOURCE_RE.search(why_blob):
            return {
                "trigger": "near_miss_crash",
                "suggested_kind": "micro_cliff" if re.search(r"mix|cliff|icache|elf|10[- ]?core", why_blob, re.I)
                else "dead_end_boundary",
                "reason": f"hardware/resource boundary hit ({outcome})",
            }
    return None


def build_distill_prompt(
    event: dict[str, Any],
    *,
    context_slice: str = "",
    existing_summaries: list[dict[str, Any]] | None = None,
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
) -> str:
    """Build a bounded prompt (<=3K tokens in, <=300 tokens out) for ``role_models.knowledge``."""
    target = resolve_distiller_target()
    header = (
        f"You are Parhelion CTMM Thought Distiller ({target['model']}). "
        f"Distill the inflection event into ONE atomic cross-problem ThoughtCrystal JSON object "
        f"(output <= {max_output_tokens} tokens, crystal narrative <= {CRYSTAL_MAX_TOKENS} tokens).\n"
        'Return strict JSON: {"action":"ADD|UPDATE|REFUTE|NOOP","refutes_id":"","crystal":'
        '{"kind":"pivot|analog_template|near_miss|micro_cliff|dead_end_boundary",'
        '"title":"...","thought_template":"...","trigger_condition":"...",'
        '"boundary_and_pitfall":"...","tags":["..."]}}.\n'
        "Rules: abstract away problem-specific variable names into transferable hardware/dataflow causality; "
        "do NOT paste raw kernel code; include explicit boundary/pitfall."
    )
    max_bytes = int(DEFAULT_MAX_INPUT_TOKENS * BYTES_PER_TOKEN)
    event_json = json.dumps(
        {k: v for k, v in event.items() if k not in ("log_lines", "raw_logs", "history")},
        ensure_ascii=False,
        default=str,
    )
    existing_json = json.dumps((existing_summaries or [])[:5], ensure_ascii=False)
    prompt = f"{header}\n\nEvent:\n{clip_utf8(event_json, max_bytes // 3)}\n"
    if existing_summaries:
        prompt += f"\nRelated existing crystals:\n{clip_utf8(existing_json, max_bytes // 6)}\n"
    if context_slice:
        prompt += "\nContext slice (<=25 lines):\n"
        remaining = max(0, max_bytes - len(prompt.encode("utf-8")))
        if remaining:
            prompt += context_slice.encode("utf-8")[-remaining:].decode("utf-8", "ignore")
    return prompt.encode("utf-8")[:max_bytes].decode("utf-8", "ignore")


def parse_distill_response(raw: str) -> dict[str, Any] | None:
    """Parse strict JSON output from an LLM distiller (handles optional markdown code fences)."""
    text = str(raw or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        doc = json.loads(text[start : end + 1])
    except Exception:
        return None
    if not isinstance(doc, dict):
        return None
    action = str(doc.get("action") or "ADD").strip().upper()
    if action not in ("ADD", "UPDATE", "REFUTE", "NOOP"):
        action = "ADD"
    crystal_doc = doc.get("crystal") if isinstance(doc.get("crystal"), dict) else None
    return {
        "action": action,
        "refutes_id": str(doc.get("refutes_id") or "").strip(),
        "crystal": crystal_doc,
    }


def _infer_evidence_tier(event: dict[str, Any], trigger: str) -> tuple[str, str]:
    explicit = str(event.get("evidence_tier") or event.get("evidence_class") or "").strip()
    level = str(event.get("level") or (event.get("actual_outcome") or {}).get("level") or "").strip().lower()
    speedup = event.get("speedup")
    if speedup is None and isinstance(event.get("actual_outcome"), dict):
        speedup = event["actual_outcome"].get("speedup")
    delta_raw = event.get("delta_raw") if event.get("delta_raw") is not None else event.get("gain")

    metric_parts: list[str] = []
    if isinstance(speedup, (int, float)):
        metric_parts.append(f"speedup={float(speedup):.2f}x")
    if isinstance(delta_raw, (int, float)):
        metric_parts.append(f"delta_raw={float(delta_raw):+.2f}")
    if event.get("metric"):
        metric_parts.append(str(event["metric"]).strip())
    metric = "; ".join(p for p in metric_parts if p) or trigger

    if explicit:
        return normalize_evidence_tier(explicit), metric
    if str(event.get("event_type") or "").lower() in ("receipt", "online_receipt") or event.get("receipt_id"):
        return "online_receipt", metric
    if level == "final":
        return "final_msprof", metric
    if level in ("probe", "standard", "smoke") or event.get("test_run_id"):
        return "probe", metric
    return "hypothesis", metric


def deterministic_distill(
    event: dict[str, Any],
    inflection: dict[str, Any],
    *,
    context_slice: str = "",
    now: datetime.datetime | None = None,
) -> ThoughtCrystal | dict[str, Any]:
    """Zero-LLM deterministic structured extraction fallback (100% reproducible for tests & offline replay)."""
    trigger = str(inflection.get("trigger") or "explicit_insight")
    kind = normalize_kind(event.get("kind") or inflection.get("suggested_kind") or "pivot")
    problem = str(event.get("problem") or "").strip()
    agent_id = str(event.get("agent_id") or event.get("worker") or "").strip()
    model_family = str(event.get("model_family") or "").strip().lower()
    sha = str(event.get("sha") or "").strip()

    claim = str(
        event.get("thought_template")
        or event.get("claim")
        or event.get("approach")
        or event.get("narrative_final")
        or event.get("summary")
        or ""
    ).strip()
    why = str(event.get("why") or event.get("why_failed") or event.get("error") or "").strip()
    actionable = str(event.get("actionable_next") or event.get("retry_conditions") or "").strip()

    if not _mechanism_text(claim):
        narrative = _mechanism_text(claim, why, str(event.get("approach") or ""))
        claim = narrative or next((line.strip() for line in context_slice.splitlines()
                                   if _mechanism_text(line) and _MECHANISM.search(line)), "")
        if not claim:
            return {"ok": True, "action": "NOOP", "reason": "no mechanism in the event or context"}

    template = claim
    if why and why.lower() not in template.lower():
        template = f"{template} ({clip_utf8(why, 140)})"

    trigger_cond = str(event.get("trigger_condition") or "").strip()
    if not trigger_cond:
        if actionable:
            trigger_cond = f"Apply when: {actionable}"
        else:
            trigger_cond = f"Triggered on {inflection.get('reason') or trigger} with matching bottleneck signature."

    boundary = str(event.get("boundary_and_pitfall") or "").strip()
    if not boundary:
        if kind == "dead_end_boundary":
            boundary = why or str(event.get("retry_conditions") or "Do not repeat without changing the blocking constraint.")
        elif kind == "near_miss":
            boundary = why or "Direction promising but requires fixing precision/resource constraint before scaling."
        elif kind == "micro_cliff":
            boundary = why or "Hardware/compiler cliff observed on Ascend 910B3 / CANN 9.0.0; guard regime dispatch."
        else:
            boundary = str(event.get("retry_conditions") or "Validate regime crossover on local probe before full rollout.")

    full_blob = " ".join([problem, template, trigger_cond, boundary, context_slice])
    sig = extract_signature_from_text(
        full_blob,
        tbest_tier=str(event.get("tbest_tier") or ""),
        error_class=str(event.get("error_class") or ""),
        tags=list(event.get("tags") or []),
    )
    tier, metric = _infer_evidence_tier(event, trigger)

    source_refs: list[str] = []
    for k in ("source_ref", "ledger_ref", "test_run_id", "receipt_id"):
        val = str(event.get(k) or "").strip()
        if val and val not in source_refs:
            source_refs.append(val)
    for ref in event.get("source_refs") or []:
        s = str(ref or "").strip()
        if s and s not in source_refs:
            source_refs.append(s)

    ts = (now or _cfg.utc_now()).isoformat(timespec="seconds")
    init_pheromone = {
        "online_receipt": 0.85,
        "final_msprof": 0.78,
        "probe": 0.65,
        "hypothesis": 0.50,
    }.get(tier, 0.55)
    if kind == "dead_end_boundary":
        init_pheromone = max(init_pheromone, 0.72)

    crystal = ThoughtCrystal(
        crystal_id="",
        kind=kind,
        title=str(event.get("title") or clip_utf8(claim, 84)),
        origin=CrystalOrigin(
            problem=problem,
            agent_id=agent_id,
            model_family=model_family,
            sha=sha,
            source_refs=source_refs,
        ),
        signature=sig,
        thought_template=template,
        trigger_condition=trigger_cond,
        boundary_and_pitfall=boundary,
        evidence=CrystalEvidence(tier=tier, metric=metric),
        temporal=CrystalTemporal(status="active", created_at=ts, updated_at=ts),
        pheromone_weight=init_pheromone,
        tags=list(dict.fromkeys([trigger, *list(event.get("tags") or [])])),
    )
    return crystal.enforce_token_cap()


def distill_event(
    ws: Path | str,
    event: dict[str, Any],
    *,
    event_type: str = "",
    history: list[dict[str, Any]] | None = None,
    log_lines: list[str] | str | None = None,
    anchor_idx: int | None = None,
    llm_fn: Callable[[str, dict[str, Any]], str] | None = None,
    verify_evidence: bool = True,
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Detect inflection, slice <=25 lines, distill (LLM or deterministic fallback), and consolidate into store."""
    s = _memory_settings()
    if not s.get("enabled", True) or not s.get("distill_on_events", True):
        return {"ok": True, "action": "SKIPPED", "reason": "collective_memory disabled"}

    ev_type = (event_type or str(event.get("event_type") or "")).strip().lower()
    ctx_slice = slice_context_window(
        log_lines or event.get("context_slice") or event.get("log_lines") or "",
        anchor_idx=anchor_idx,
        max_lines=int(s.get("distill_window_lines") or DEFAULT_DISTILL_WINDOW_LINES),
        max_input_tokens=min(DEFAULT_MAX_INPUT_TOKENS, int(s.get("distill_max_input_tokens") or DEFAULT_MAX_INPUT_TOKENS)),
    )

    is_receipt = ev_type in ("receipt", "online_receipt")
    if is_receipt:
        claim = str(event.get("claim") or "").strip()
        why = str(event.get("why") or "").strip()
        if _is_hollow_receipt_text(why):
            why = ""
        if _is_hollow_receipt_text(claim):
            claim = why or next((line.strip() for line in ctx_slice.splitlines()
                                 if not _is_hollow_receipt_text(line)), "")
        event = {**event, "claim": claim, "why": why}
        if not claim and llm_fn is None:
            return {"ok": True, "action": "NOOP", "reason": "no mechanism context for receipt"}
    inflection = detect_inflection(ev_type, event, history=history, settings=s)
    if inflection is None:
        return {"ok": True, "action": "NOOP", "reason": "no inflection detected"}

    mode = "deterministic"
    refutes_id = str(event.get("refutes_id") or "").strip()
    candidate: ThoughtCrystal | None = None
    target_cfg = resolve_distiller_target()

    if llm_fn is not None:
        prompt = build_distill_prompt(
            event,
            context_slice=ctx_slice,
            max_output_tokens=int(s.get("distill_max_output_tokens") or DEFAULT_MAX_OUTPUT_TOKENS),
        )
        try:
            raw_reply = llm_fn(prompt, target_cfg)
            parsed = parse_distill_response(raw_reply)
            if parsed:
                if parsed["action"] == "NOOP":
                    return {
                        "ok": True,
                        "action": "NOOP",
                        "trigger": inflection["trigger"],
                        "mode": "llm",
                        "distiller_model": target_cfg["model"],
                    }
                refutes_id = parsed.get("refutes_id") or refutes_id
                c_doc = parsed.get("crystal")
                if isinstance(c_doc, dict) and c_doc.get("thought_template"):
                    base = deterministic_distill({**event, "thought_template": c_doc["thought_template"]},
                                                 inflection, context_slice=ctx_slice, now=now)
                    if isinstance(base, dict):
                        return base
                    base.kind = normalize_kind(c_doc.get("kind") or base.kind)
                    base.title = str(c_doc.get("title") or base.title)
                    base.thought_template = str(c_doc.get("thought_template") or base.thought_template)
                    base.trigger_condition = str(c_doc.get("trigger_condition") or base.trigger_condition)
                    base.boundary_and_pitfall = str(c_doc.get("boundary_and_pitfall") or base.boundary_and_pitfall)
                    if isinstance(c_doc.get("tags"), list):
                        base.tags = list(dict.fromkeys([*base.tags, *[str(t).lower() for t in c_doc["tags"] if t]]))
                    base.signature = extract_signature_from_text(
                        f"{base.origin.problem} {base.narrative_text()}",
                        tbest_tier=base.signature.tbest_tier,
                        error_class=base.signature.error_class,
                        tags=base.tags,
                    )
                    base.enforce_token_cap(int(s.get("crystal_max_tokens") or CRYSTAL_MAX_TOKENS))
                    candidate = base
                    mode = "llm"
        except Exception:
            candidate = None  # Fall back cleanly to deterministic extraction

    if candidate is None:
        if is_receipt and not event["claim"]:
            return {"ok": True, "action": "NOOP", "reason": "no mechanism context for receipt"}
        distilled = deterministic_distill(event, inflection, context_slice=ctx_slice, now=now)
        if isinstance(distilled, dict):
            return distilled
        candidate = distilled

    action, stored = consolidate_crystal(
        ws,
        candidate,
        refutes_id=refutes_id,
        refutation_reason=str(event.get("refutation_reason") or candidate.boundary_and_pitfall),
        verify_evidence=verify_evidence,
        max_tokens=int(s.get("crystal_max_tokens") or CRYSTAL_MAX_TOKENS),
        now=now,
    )
    return {
        "ok": True,
        "action": action,
        "trigger": inflection["trigger"],
        "mode": mode,
        "distiller_model": target_cfg["model"],
        "crystal": stored.to_dict(),
    }


def distill_from_ledger_row(
    ws: Path | str,
    problem: str,
    row: dict[str, Any],
    *,
    agent_id: str = "",
    model_family: str = "",
    history: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Fast zero-LLM hook for parhelion_note / on_test_settled / on_receipt; never raises."""
    try:
        rtype = str(row.get("type") or "").strip().lower()
        ev_type = "explicit_insight" if rtype in ("insight", "constraint", "failure") else (
            "receipt" if row.get("receipt_id") else "experiment"
        )
        event = {
            **row,
            "event_type": ev_type,
            "problem": problem,
            "agent_id": agent_id or str(row.get("worker") or ""),
            "model_family": model_family,
            "source_ref": f"{row.get('worker') or agent_id}/{row.get('id')}" if row.get("id") else "",
        }
        res = distill_event(ws, event, event_type=ev_type, history=history)
        return res if res.get("action") in ("ADD", "UPDATE", "REFUTE") else None
    except Exception:
        return None


__all__ = [
    "DEFAULT_DISTILL_WINDOW_LINES",
    "DEFAULT_MAX_INPUT_TOKENS",
    "DEFAULT_MAX_OUTPUT_TOKENS",
    "TRIGGER_KINDS",
    "build_distill_prompt",
    "detect_inflection",
    "deterministic_distill",
    "distill_event",
    "distill_from_ledger_row",
    "parse_distill_response",
    "resolve_distiller_target",
    "slice_context_window",
]
