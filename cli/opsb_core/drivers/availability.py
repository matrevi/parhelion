"""4.4 P34: which Harness drivers the platform may use for workers and scouts (the user ticks them).

``agents.available_drivers`` in ``config.json`` is a list of driver kinds. The orchestrator chooses only
among these when it opens seats, dispatches an external worker or answers a scout request; every spawn
path checks the list and refuses another driver with a reason. During development the default is the
DeepSeek Harness alone, set in the deployment config (``opsb driver available --set deepseek``). Without
the key every driver except Claude is available (the 4.3 behaviour). The older Claude-only switch
(``allow_claude_workers`` or ``PARHELION_ALLOW_CLAUDE_WORKERS=1``) still adds Claude on top of the list.
"""
from __future__ import annotations

import os
from typing import Any

CLAUDE = "claude"


def _config(cfg: dict[str, Any] | None) -> dict[str, Any]:
    if cfg is not None:
        return cfg
    try:
        from .base import load_parhelion_config
        return load_parhelion_config()
    except Exception:
        return {}


def _legacy_claude(cfg: dict[str, Any]) -> bool:
    env = str(os.environ.get("PARHELION_ALLOW_CLAUDE_WORKERS", "")).strip().lower()
    return env in ("1", "true", "yes", "on") or bool(cfg.get("allow_claude_workers"))


def available(cfg: dict[str, Any] | None = None) -> list[str]:
    """The ticked driver kinds, in the order the user listed them (unknown kinds are dropped)."""
    from .registry import VALID_DRIVERS
    doc = _config(cfg)
    agents = doc.get("agents") if isinstance(doc.get("agents"), dict) else {}
    raw = agents.get("available_drivers")
    kinds = ([str(k).strip().lower() for k in raw] if isinstance(raw, list)
             else [k for k in VALID_DRIVERS if k != CLAUDE])
    out = [k for k in dict.fromkeys(kinds) if k in VALID_DRIVERS]
    if _legacy_claude(doc) and CLAUDE not in out:
        out.append(CLAUDE)
    return out


def is_available(kind: str, cfg: dict[str, Any] | None = None) -> bool:
    return str(kind or "").strip().lower() in available(cfg)


def refusal(kind: str, cfg: dict[str, Any] | None = None) -> str:
    """The reason a spawn of ``kind`` is refused ("" when the driver is available)."""
    if is_available(kind, cfg):
        return ""
    return (f"Harness '{kind}' is not available: the user enabled only {', '.join(available(cfg)) or 'none'} "
            "(Settings > Drivers, or `opsb driver available --set ...`).")


def set_available(kinds: list[str]) -> dict[str, Any]:
    """Store the ticked list (validated) in ``config.json`` and return it."""
    from .base import load_parhelion_config, save_parhelion_config
    from .registry import VALID_DRIVERS
    clean = [str(k).strip().lower() for k in kinds if str(k).strip()]
    unknown = [k for k in clean if k not in VALID_DRIVERS]
    if unknown:
        raise ValueError(f"Unknown driver(s): {', '.join(unknown)}. Supported: {', '.join(VALID_DRIVERS)}")
    cfg = load_parhelion_config()
    agents = cfg.get("agents") if isinstance(cfg.get("agents"), dict) else {}
    cfg["agents"] = {**agents, "available_drivers": list(dict.fromkeys(clean))}
    save_parhelion_config(cfg)
    return {"ok": True, "available_drivers": available(cfg)}


def choose(preferred: str = "", cfg: dict[str, Any] | None = None) -> str:
    """``preferred`` when it is available, else the first available driver ("" when none is)."""
    kinds = available(cfg)
    want = str(preferred or "").strip().lower()
    return want if want in kinds else (kinds[0] if kinds else "")


def same_harness_allowed(cfg: dict[str, Any] | None = None) -> bool:
    """Whether the orchestrator may spawn external workers on its own Harness driver."""
    env = str(os.environ.get("PARHELION_ALLOW_SAME_HARNESS_WORKERS", "")).strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    doc = _config(cfg)
    agents = doc.get("agents") if isinstance(doc.get("agents"), dict) else {}
    return bool(agents.get("allow_same_harness_workers", False))


def set_same_harness(enabled: bool) -> dict[str, Any]:
    """Persist ``agents.allow_same_harness_workers`` in ``config.json``."""
    from .base import load_parhelion_config, save_parhelion_config
    cfg = load_parhelion_config()
    agents = cfg.get("agents") if isinstance(cfg.get("agents"), dict) else {}
    cfg["agents"] = {**agents, "allow_same_harness_workers": bool(enabled)}
    save_parhelion_config(cfg)
    return {"ok": True, "allow_same_harness_workers": bool(enabled)}


def minimal_mode_enabled(cfg: dict[str, Any] | None = None) -> bool:
    """Master switch: degrade Parhelion to unified NPU/CPU scheduling + submit MCP with minimal tools."""
    env = str(os.environ.get("PARHELION_MINIMAL_MODE", "")).strip().lower()
    if env in ("1", "true", "yes", "on"):
        return True
    if env in ("0", "false", "no", "off"):
        return False
    doc = _config(cfg)
    agents = doc.get("agents") if isinstance(doc.get("agents"), dict) else {}
    if "minimal_mode" in agents:
        return bool(agents.get("minimal_mode"))
    return bool(doc.get("minimal_mode", False))


def set_minimal_mode(enabled: bool) -> dict[str, Any]:
    """Persist ``agents.minimal_mode`` in ``config.json``."""
    from .base import load_parhelion_config, save_parhelion_config
    cfg = load_parhelion_config()
    agents = cfg.get("agents") if isinstance(cfg.get("agents"), dict) else {}
    cfg["agents"] = {**agents, "minimal_mode": bool(enabled)}
    save_parhelion_config(cfg)
    return {"ok": True, "minimal_mode": bool(enabled), "minimal_problems": minimal_problems(cfg)}


def minimal_problems(cfg: dict[str, Any] | None = None) -> list[str]:
    """Per-problem minimal_mode allowlist for A/B experiments (shared NPU/CPU + submit queue)."""
    env = os.environ.get("PARHELION_MINIMAL_PROBLEMS")
    if env is not None:
        raw = [part.strip() for part in str(env).split(",") if part.strip()]
        return list(dict.fromkeys(raw))
    doc = _config(cfg)
    agents = doc.get("agents") if isinstance(doc.get("agents"), dict) else {}
    raw_list = agents.get("minimal_problems")
    if not isinstance(raw_list, list):
        raw_list = doc.get("minimal_problems") if isinstance(doc.get("minimal_problems"), list) else []
    clean = [str(item).strip() for item in raw_list if str(item or "").strip()]
    return list(dict.fromkeys(clean))


def set_minimal_problems(problems: list[str]) -> dict[str, Any]:
    """Persist ``agents.minimal_problems`` in ``config.json``."""
    from .base import load_parhelion_config, save_parhelion_config
    clean = list(dict.fromkeys(str(p).strip() for p in problems if str(p or "").strip()))
    cfg = load_parhelion_config()
    agents = cfg.get("agents") if isinstance(cfg.get("agents"), dict) else {}
    cfg["agents"] = {**agents, "minimal_problems": clean}
    save_parhelion_config(cfg)
    return {"ok": True, "minimal_mode": minimal_mode_enabled(cfg), "minimal_problems": clean}


def is_minimal_problem(problem: str | None, cfg: dict[str, Any] | None = None) -> bool:
    """True when global ``minimal_mode`` is on OR ``problem`` is in ``agents.minimal_problems``."""
    if minimal_mode_enabled(cfg):
        return True
    key = str(problem or "").strip().casefold()
    if not key:
        return False
    return any(p.casefold() == key for p in minimal_problems(cfg))
