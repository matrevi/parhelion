"""Shared provider suspension state and alerts for the daemon and detached sessions."""
from __future__ import annotations

import fcntl
import json
import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from .. import config
from ..drivers.session_store import resolve_workspace_state_dir
from . import outbox
from .bus_store import AgentBusStore

AUTH_BILLING_FAULT = re.compile(
    r"insufficient balance|billing|payment required|\b402\b|\b401\b"
    r"|unauthori[sz]ed|invalid api key", re.I)
QUOTA_CAPACITY_FAULT = re.compile(
    r"insufficient[_ ]quota|quota (?:exceeded|exhausted)|exceeded your current quota|individual quota reached"
    r"|model capacity|\b1308\b|5\s*小时的使用上限", re.I)
AUTH_OR_QUOTA_FAULT = re.compile(
    f"{AUTH_BILLING_FAULT.pattern}|{QUOTA_CAPACITY_FAULT.pattern}", re.I)
RATE_LIMIT_FAULT = re.compile(r"rate[-_ ]limit|\b429\b|too many requests", re.I)
PROVIDER_FAULT = re.compile(f"{AUTH_OR_QUOTA_FAULT.pattern}|{RATE_LIMIT_FAULT.pattern}", re.I)


def _path(workspace: Path) -> Path:
    return resolve_workspace_state_dir(Path(workspace).expanduser().resolve()) / "driver_suspensions.json"


def _read(path: Path) -> dict[str, Any]:
    doc = config.read_json(path, {})
    return doc if isinstance(doc, dict) else {}


def read(workspace: Path) -> dict[str, Any]:
    return _read(_path(workspace))


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Serialize changes to the same workspace's suspension file across processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _save(path: Path, doc: dict[str, Any]) -> None:
    from scheduler.parhelion_paths import atomic_write_text

    atomic_write_text(path, json.dumps(doc, ensure_ascii=False, indent=2))


def _suspension_key(driver: str, model: str, reason: str) -> tuple[str, str]:
    model = str(model or "").strip()
    text = str(reason or "")
    if not AUTH_BILLING_FAULT.search(text) and model and (
        QUOTA_CAPACITY_FAULT.search(text) or RATE_LIMIT_FAULT.search(text) or not text.strip()
    ):
        return f"{driver}:{model}", model
    return driver, ""


def suspend(
    workspace: Path, driver: str, model: str = "", reason: str = "", *,
    store_for: Callable[[Path], AgentBusStore] = AgentBusStore,
) -> dict[str, Any]:
    """Record provider health and emit the shared alerts. The caller owns its running seats."""
    workspace = Path(workspace).expanduser().resolve()
    driver = str(driver or "").strip().lower()
    key, scoped_model = _suspension_key(driver, model, reason)
    path = _path(workspace)
    with _locked(path):
        doc = _read(path)
        entry = doc.get(key)
        fresh = not isinstance(entry, dict)
        if fresh:
            entry = {
                "since": config.utc_now().strftime("%Y-%m-%dT%H:%M:%SZ"),
                "reason": " ".join(str(reason or "").split())[:300],
                "driver": driver,
                "model": scoped_model,
                "outage_id": uuid.uuid4().hex,
            }
            doc[key] = entry
            _save(path, doc)
    store = store_for(workspace)
    outbox.emit_outbox(store, "PROVIDER_DEGRADED", f"Provider suspended: {key}", entry["reason"],
                       severity="warning", meta={"driver": driver, "model": scoped_model, "since": entry["since"]},
                       dedup_key=f"outbox:provider:{key}:{entry.get('outage_id') or entry['since']}")
    if fresh:
        store.append_message(
            "platform", "worker_to_orch", "error",
            f"驱动 {key} 因供应商故障暂停：{entry['reason']}。恢复后用 sprint_start 或 agent_spawn 重新派发。",
            priority="strategic", event_key=f"suspend:{key}:{str(entry['since'])[:13]}")
    return {"ok": True, "key": key, "driver": driver, "model": scoped_model, "since": entry["since"], "new": fresh}


def clear(workspace: Path, driver: str, model: str = "") -> tuple[str, str] | None:
    """Clear a suspension and return the recovered driver/model when state changed."""
    driver = str(driver or "").strip()
    model = str(model or "").strip()
    if ":" in driver and not model:
        driver, model = (part.strip() for part in driver.split(":", 1))
    driver = driver.lower()
    path = _path(workspace)
    if not path.is_file():
        return None
    with _locked(path):
        doc = _read(path)
        removed = [key for key in doc if key == driver or (
            key == f"{driver}:{model}" if model else key.startswith(f"{driver}:")
        )]
        if not removed:
            return None
        for key in removed:
            del doc[key]
        _save(path, doc)
    return driver, model
