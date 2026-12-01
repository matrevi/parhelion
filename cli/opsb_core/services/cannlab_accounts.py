"""CANNLab account registration, credential settings and public account metadata."""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from . import cannlab_tunnels
from .cannlab_core import load_accounts, now_iso, profiles_dir, run_cannlab, save_accounts, validate_account_id
from .cannlab_quota import fetch_account_quota, normalize_web_token


def add_account(
    *,
    account_id: str | None = None,
    label: str = "",
    use_system_home: bool = False,
    port_base: int = 0,
) -> dict[str, Any]:
    accounts = load_accounts()
    existing_ids = {a["id"] for a in accounts}
    if account_id is not None:
        aid = validate_account_id(account_id)
        if aid in existing_ids:
            return {"ok": False, "error": f"账号 ID 已存在: {aid}"}
    else:
        n = len(accounts) + 1
        while f"acct-{n}" in existing_ids:
            n += 1
        aid = f"acct-{n}"

    if port_base <= 0:
        used_bases = [int(a.get("port_base") or 22022) for a in accounts]
        port_base = max(used_bases, default=22012) + 10 if used_bases else 22022

    pdir = "" if use_system_home else str(profiles_dir() / validate_account_id(aid))
    if pdir:
        Path(pdir).mkdir(mode=0o700, parents=True, exist_ok=True)
    entry: dict[str, Any] = {
        "id": aid,
        "label": label.strip() or f"账号 {aid}",
        "use_system_home": bool(use_system_home),
        "profile_dir": pdir,
        "port_base": int(port_base),
        "created_at": now_iso(),
    }
    accounts.append(entry)
    save_accounts(accounts)
    return {"ok": True, "account": _sanitize_account(entry), "accounts": [_sanitize_account(a) for a in accounts]}


def remove_account(account_id: str) -> dict[str, Any]:
    validate_account_id(account_id)
    accounts = load_accounts()
    target = next((a for a in accounts if a["id"] == account_id), None)
    if target is None:
        return {"ok": False, "error": f"未找到账号: {account_id}"}
    for op in cannlab_tunnels.list_port_forwards(target, runner=run_cannlab):
        run_cannlab(target, ["operation", "cancel", op["id"]], timeout=8.0)

    kept = [a for a in accounts if a["id"] != account_id]
    save_accounts(kept)
    if not target.get("use_system_home"):
        pdir = Path(str(target.get("profile_dir") or ""))
        if pdir == profiles_dir() / account_id and pdir.is_dir():
            shutil.rmtree(pdir, ignore_errors=True)
    return {"ok": True, "removed": account_id, "accounts": [_sanitize_account(a) for a in kept]}


def set_web_token(account_id: str, web_token: str) -> dict[str, Any]:
    validate_account_id(account_id)
    accounts = load_accounts()
    found = None
    for a in accounts:
        if a["id"] == account_id:
            a["web_token"] = normalize_web_token(web_token)
            found = a
            break
    if found is None:
        return {"ok": False, "error": f"未找到账号: {account_id}"}
    save_accounts(accounts)
    quota = fetch_account_quota(found)
    return {"ok": True, "account_id": account_id, "quota": quota}


def _sanitize_account(a: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": a["id"],
        "label": a.get("label") or a["id"],
        "use_system_home": bool(a.get("use_system_home")),
        "profile_dir": a.get("profile_dir") or "",
        "port_base": int(a.get("port_base") or 22022),
        "has_web_token": bool(str(a.get("web_token") or "").strip()),
        "created_at": a.get("created_at") or "",
    }
