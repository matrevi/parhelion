"""v5.1 auxiliary bench_calibrator trigger helper (disabled by default via auto_spawn=False).

Detects calibration triggers from workspace telemetry (escape lock, unexplained score residual,
or unmapped official judge cases) with cooldown tracking in ``<state>/guidance/calibrator.jsonl``.
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

from .. import config as _cfg
from . import cards

DEFAULT_OPTIONS: dict[str, Any] = {
    "enabled": True,
    "auto_spawn": False,
    "trigger_on_escape_lock": True,
    "trigger_residual_pts": 3.0,
    "trigger_min_unpaired": 1,
    "min_interval_minutes": 45,
    "max_variants_per_receipt": 4,
    "idle_ttl_minutes": 30,
}


def options(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    doc = cfg if cfg is not None else _cfg.ConfigRepository.load()
    guidance = doc.get("guidance") if isinstance(doc.get("guidance"), dict) else {}
    raw = guidance.get("calibrator") if isinstance(guidance.get("calibrator"), dict) else {}
    return {**DEFAULT_OPTIONS, **raw}


def _log_path(ws: Path | str) -> Path:
    return cards.root(ws) / "calibrator.jsonl"


def log(ws: Path | str) -> list[dict[str, Any]]:
    return _cfg.read_jsonl(_log_path(ws))


def _unpaired_count(ws: Path, problem: str, cal: dict[str, Any]) -> int:
    if isinstance(cal.get("unpaired_bucket_count"), int):
        return int(cal["unpaired_bucket_count"])
    if isinstance(cal.get("unmapped_judge_cases"), list):
        return len(cal["unmapped_judge_cases"])
    cmap = _cfg.read_json(_cfg.workspace_bench_specs_dir(ws) / problem / "case-map.json", {})
    if isinstance(cmap, dict):
        unmapped = cmap.get("unmapped_judge") or cmap.get("unpaired") or []
        if isinstance(unmapped, list):
            return len(unmapped)
    return 0


def evaluate_trigger(
    ws: Path | str,
    problem: str,
    *,
    now: datetime.datetime | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return ``{due, reasons, problem, cooldown_remaining_sec, opt}`` without spawning anything."""
    root = Path(ws).expanduser().resolve()
    opt = options(cfg)
    ts_now = now or _cfg.utc_now()
    if not opt.get("enabled", True):
        return {"due": False, "reasons": [], "problem": problem, "skipped": "disabled", "opt": opt}

    cal = _cfg.read_json(root / "results" / problem / "calibration.json", {})
    if not isinstance(cal, dict):
        cal = {}

    reasons: list[str] = []
    if opt.get("trigger_on_escape_lock", True) and bool(cal.get("escape_lock")):
        reasons.append("escape_lock")
    residual = cal.get("last_residual_pts")
    try:
        res_val = abs(float(residual)) if residual is not None else 0.0
    except (TypeError, ValueError):
        res_val = 0.0
    if res_val >= float(opt.get("trigger_residual_pts", 3.0)):
        reasons.append(f"residual={res_val:.2f}pts")
    unpaired = _unpaired_count(root, problem, cal)
    if unpaired >= int(opt.get("trigger_min_unpaired", 1)):
        reasons.append(f"unpaired={unpaired}")

    if not reasons:
        return {"due": False, "reasons": [], "problem": problem, "cooldown_remaining_sec": 0.0, "opt": opt}

    rows = [r for r in log(root) if r.get("problem") == problem and r.get("event") == "triggered"]
    min_gap_sec = float(opt.get("min_interval_minutes", 45)) * 60.0
    last = max((_cfg.parse_iso(r.get("ts")) for r in rows), default=None, key=lambda t: t or ts_now)
    if last is not None:
        elapsed = (ts_now - last).total_seconds()
        if elapsed < min_gap_sec:
            return {
                "due": False,
                "reasons": reasons,
                "problem": problem,
                "cooldown_remaining_sec": round(min_gap_sec - elapsed, 1),
                "skipped": "cooldown",
                "opt": opt,
            }

    return {"due": True, "reasons": reasons, "problem": problem, "cooldown_remaining_sec": 0.0, "opt": opt}


def step(
    manager: Any,
    ws: Path | str,
    problem: str,
    *,
    now: datetime.datetime | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate trigger and optionally spawn a ``bench_calibrator`` seat when ``auto_spawn=True``."""
    root = Path(ws).expanduser().resolve()
    ts_now = now or _cfg.utc_now()
    verdict = evaluate_trigger(root, problem, now=ts_now, cfg=cfg)
    if not verdict["due"]:
        return {"triggered": False, **verdict}

    event = {
        "event": "triggered",
        "problem": problem,
        "reasons": verdict["reasons"],
        "ts": ts_now.isoformat(timespec="seconds"),
    }
    with cards.locked(root) as base:
        with (base / "calibrator.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")

    out: dict[str, Any] = {"triggered": True, "problem": problem, "reasons": verdict["reasons"], "spawned": []}
    if verdict["opt"].get("auto_spawn", False):
        try:
            from ..agents.sprint import start_sprint
            res = start_sprint(manager, root, problems=[problem], role="bench_calibrator")
            out["spawned"] = [a.get("agent_id") for a in res.get("assignments") or [] if a.get("agent_id")]
        except Exception as exc:
            out["spawn_error"] = str(exc)[:200]
    return out
