"""Judge-side daily quota cache.

The local receipt count is not the judge's usage: submissions sent outside the Parhelion
queue (manual `--force`, another agent's shell) never write a receipt, so the UI showed
"3/50" while the judge had accepted 13 that day. This cache is written from the judge's own
data (submission history or a 429 body) and is authoritative for the Beijing calendar day.
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Any

from ..config import read_json, utc_now

BEIJING_TZ = datetime.timezone(datetime.timedelta(hours=8))


def beijing_date(now: datetime.datetime | None = None) -> str:
    now = now or datetime.datetime.now(datetime.timezone.utc)
    return now.astimezone(BEIJING_TZ).strftime("%Y-%m-%d")


def quota_path(workspace: Path | str) -> Path:
    return Path(workspace).expanduser() / "results" / ".judge-quota.json"


def write_quota(workspace: Path | str, *, used: int, limit: int = 50, source: str = "") -> bool:
    try:
        doc = {
            "beijing_date": beijing_date(),
            "used": max(0, int(used)),
            "limit": max(1, int(limit)),
            "remaining": max(0, int(limit) - int(used)),
            "source": source,
            "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        path = quota_path(workspace)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        return True
    except Exception:
        return False


def read_quota(workspace: Path | str) -> dict[str, Any] | None:
    """Return the cache only when it belongs to the current Beijing day."""
    try:
        doc = json.loads(quota_path(workspace).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or str(doc.get("beijing_date") or "") != beijing_date():
        return None
    return doc


def _judge_cooldown_path(workspace: Path) -> Path:
    return workspace / "results" / ".judge-cooldown.json"


def judge_cooldown_remaining(workspace: Path) -> int:
    """Seconds left on the *judge-wide* submission cooldown (0 = free to attempt).

    The judge rate-limits the account, not the title: with several problems queued,
    per-title pacing let every worker race for the same slot and all of them got 429.
    """
    try:
        doc = read_json(_judge_cooldown_path(workspace), {})
        not_before = float(doc.get("not_before_epoch") or 0.0)
        return max(0, int(round(not_before - utc_now().timestamp())))
    except Exception:
        return 0


def set_judge_cooldown(workspace: Path, seconds: float, reason: str = "") -> None:
    try:
        epoch = utc_now().timestamp() + max(0.0, float(seconds))
        path = _judge_cooldown_path(workspace)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "not_before_epoch": epoch,
            "not_before": datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).isoformat(),
            "reason": reason,
            "updated_at": utc_now().isoformat(),
        }, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass
