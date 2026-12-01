"""CANNLab card-hours quota (GitCode web overview API) & local runtime usage tracking."""
from __future__ import annotations

import datetime
import json
import urllib.error
import urllib.request
from typing import Any

from ..config import parse_iso, read_json
from .cannlab_core import (
    DEVENV_ERROR_DETAILS,
    atomic_write_json,
    environment_compute_spec,
    file_lock,
    now_iso,
    runtime_usage_path,
    status_name,
)

GITCODE_OVERVIEW_URL = "https://web-api.gitcode.com/score-proxy/api/v1/shop/third-party/overview?type=cann"
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


def _num(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        n = float(val)
        return n if n == n else None
    except (TypeError, ValueError):
        return None


def _pick_num(item: dict[str, Any], keys: tuple[str, ...]) -> float | None:
    sub = item.get("resource_info") if isinstance(item.get("resource_info"), dict) else {}
    for k in keys:
        v = _num(item.get(k))
        if v is not None:
            return v
        v = _num(sub.get(k))
        if v is not None:
            return v
    return None


def _pick_str(item: dict[str, Any], keys: tuple[str, ...]) -> str:
    sub = item.get("resource_info") if isinstance(item.get("resource_info"), dict) else {}
    for k in keys:
        v = item.get(k) if item.get(k) is not None else sub.get(k)
        if v is not None and str(v).strip():
            return str(v).strip()
    return ""


def _normalize_quota_type(item: dict[str, Any]) -> tuple[str, str]:
    text = " ".join(
        _pick_str(item, ("spec_code", "resource_type", "spec_category", "quota_type", "goods_name", "spec_name", "label"))
        for _ in (0,)
    ).lower()
    if "a5" in text or "950" in text:
        return "A5", "card"
    if "a3" in text or "910c" in text:
        return "A3", "card"
    if "cpu" in text or "core" in text or "核" in text:
        return "CPU", "core"
    if "npu" in text or "a2" in text or "910" in text or "ascend" in text:
        return "A2", "card"
    return "NPU", "card"


def parse_overview_payload(raw: dict[str, Any], *, unlimited: bool = False) -> dict[str, Any]:
    """Normalize `/score-proxy/api/v1/shop/third-party/overview?type=cann` payload."""
    data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
    points = _pick_num(data, ("score", "biz_score", "score_balance", "points", "balance"))
    raw_items = data.get("quotas") or data.get("quota") or data.get("resource_quotas") or data.get("resources") or []
    items: list[dict[str, Any]] = []
    if isinstance(raw_items, list):
        for idx, entry in enumerate(raw_items):
            if not isinstance(entry, dict):
                continue
            qtype, unit_kind = _normalize_quota_type(entry)
            total = _pick_num(entry, ("total", "total_quota", "quota_total"))
            used = _pick_num(entry, ("used", "used_quota", "quota_used"))
            rem = _pick_num(entry, ("remaining", "remain", "available"))
            if rem is None and total is not None and used is not None:
                rem = max(total - used, 0.0)
            if used is None and total is not None and rem is not None:
                used = max(total - rem, 0.0)
            pct = round((used / total) * 100.0, 2) if (total and used is not None and total > 0) else 0.0
            label = _pick_str(entry, ("label", "goods_name", "spec_name", "spec_category", "resource_type")) or qtype
            if unlimited:
                status = "unlimited"
            elif rem is not None and rem <= 0 and (total is None or total > 0):
                status = "used_up"
            elif rem is not None and rem < 10:
                status = "low"
            else:
                status = "enough"
            items.append({
                "key": f"{qtype}-{idx}",
                "type": qtype,
                "unit_kind": unit_kind,
                "unit_label": "核时" if unit_kind == "core" else "卡时",
                "label": label,
                "remaining": round(rem, 2) if rem is not None else None,
                "used": round(used, 2) if used is not None else None,
                "total": round(total, 2) if total is not None else None,
                "percent": max(0.0, min(100.0, pct)),
                "status": status,
            })

    providers = []
    for p in data.get("providers") or []:
        if isinstance(p, dict) and p.get("provider_name"):
            providers.append({
                "name": str(p.get("provider_name")).upper(),
                "running_count": int(_num(p.get("running_instance_count")) or 0),
            })

    return {
        "quota_status": "ok",
        "points": round(points, 2) if points is not None else None,
        "items": items,
        "providers": providers,
        "fetched_at": now_iso(),
        "error": None,
    }


def normalize_web_token(raw: str) -> str:
    """Clean pasted GitCode web token (supports raw JWT, `Bearer ...`, or `GITCODE_ACCESS_TOKEN=...`)."""
    tok = str(raw or "").strip().strip("\"'").strip()
    if tok.lower().startswith("bearer "):
        tok = tok[7:].strip()
    if tok.startswith("GITCODE_ACCESS_TOKEN="):
        tok = tok.split("=", 1)[1].strip()
    if ";" in tok:
        tok = tok.split(";", 1)[0].strip()
    return tok.strip("\"'").strip()


def fetch_account_quota(account: dict[str, Any], *, timeout: float = 8.0) -> dict[str, Any]:
    """Fetch remote GitCode CANNLab card-hours quota if `web_token` is configured."""
    token = normalize_web_token(str(account.get("web_token") or ""))
    if not token:
        return {
            "quota_status": "unconfigured",
            "points": None,
            "items": [],
            "providers": [],
            "fetched_at": now_iso(),
            "error": "未配置 GITCODE_ACCESS_TOKEN，仅显示本机观测运行时长与状态",
        }
    req = urllib.request.Request(
        GITCODE_OVERVIEW_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "Cookie": f"GITCODE_ACCESS_TOKEN={token}",
            "Accept": "application/json",
            "Origin": "https://gitcode.com",
            "Referer": "https://gitcode.com/org/cann/cannlab/environment",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        return parse_overview_payload(payload)
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")[:240]
        except Exception:
            pass
        expired = exc.code in (400, 401, 403) and ("TOKEN_INVALID" in body or "unauthorized" in body.lower() or exc.code == 401)
        return {
            "quota_status": "token_expired" if expired else "error",
            "points": None,
            "items": [],
            "providers": [],
            "fetched_at": now_iso(),
            "error": "GitCode 网页 Token 已失效，请重新配置" if expired else f"HTTP {exc.code}: {body or exc.reason}",
        }
    except Exception as exc:
        return {
            "quota_status": "error",
            "points": None,
            "items": [],
            "providers": [],
            "fetched_at": now_iso(),
            "error": str(exc)[:200],
        }


def record_runtime_usage(account_id: str, envs: list[dict[str, Any]]) -> dict[str, Any]:
    """Track observed RUNNING duration and estimated card-hours per account and server."""
    path = runtime_usage_path()
    now = datetime.datetime.now(datetime.timezone.utc)
    with file_lock(path.with_suffix(".lock")):
        doc = read_json(path, {"accounts": {}})
        accts = doc.setdefault("accounts", {})
        rec = accts.setdefault(account_id, {"observed_card_hours": 0.0, "observed_core_hours": 0.0, "envs": {}})
        env_map = rec.setdefault("envs", {})

        for env in envs:
            eid = str(env.get("id") or "")
            if not eid:
                continue
            st = status_name(env.get("status"), env.get("error_code"))
            _, npu_count, _ = environment_compute_spec(env)
            er = env_map.setdefault(eid, {"running_since": None, "last_seen_running": None, "observed_hours": 0.0, "npu_count": npu_count})
            er["npu_count"] = npu_count
            if st == "RUNNING":
                prev_ts = parse_iso(er.get("last_seen_running"))
                if prev_ts is not None:
                    delta_h = max(0.0, min((now - prev_ts).total_seconds() / 3600.0, 0.25))
                    if npu_count > 0:
                        rec["observed_card_hours"] = round(float(rec.get("observed_card_hours") or 0.0) + delta_h * npu_count, 4)
                    else:
                        rec["observed_core_hours"] = round(float(rec.get("observed_core_hours") or 0.0) + delta_h, 4)
                    er["observed_hours"] = round(float(er.get("observed_hours") or 0.0) + delta_h, 4)
                if not er.get("running_since"):
                    er["running_since"] = now.isoformat()
                er["last_seen_running"] = now.isoformat()
            else:
                er["running_since"] = None
                er["last_seen_running"] = None

        atomic_write_json(path, doc)
        return dict(rec)


def format_env_error(error_code: Any) -> str:
    code = str(error_code or "").strip().lower()
    if not code:
        return ""
    return DEVENV_ERROR_DETAILS.get(code, f"后端错误码: {error_code}")
