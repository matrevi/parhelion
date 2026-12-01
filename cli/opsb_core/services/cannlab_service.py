"""Multi-account CANNLab server orchestration and status aggregation."""
from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from ..config import ConfigRepository
from ..device_hosts import device_hosts
from . import cannlab_tunnels
from .cannlab_core import (
    classify_cannlab_error,
    get_account,
    load_accounts,
    now_iso,
    parse_npu_spec,
    profiles_dir,
    run_cannlab,
    save_accounts,
    status_name,
)
from .cannlab_login import get_login_session_state, read_whoami
from .cannlab_quota import fetch_account_quota, format_env_error, record_runtime_usage
from .ssh_service import parse_ssh_hosts

_is_port_free = cannlab_tunnels.is_port_free
list_port_forwards = cannlab_tunnels.list_port_forwards


def _slugify_account_id(raw: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", raw.strip().lower()).strip("-")
    return slug[:32] or "acct"


def add_account(
    *,
    account_id: str = "",
    label: str = "",
    use_system_home: bool = False,
    port_base: int = 0,
) -> dict[str, Any]:
    accounts = load_accounts()
    existing_ids = {a["id"] for a in accounts}
    if account_id.strip():
        aid = _slugify_account_id(account_id)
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

    pdir = "" if use_system_home else str(profiles_dir() / aid)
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
        if pdir.is_dir() and profiles_dir() in pdir.parents:
            shutil.rmtree(pdir, ignore_errors=True)
    return {"ok": True, "removed": account_id, "accounts": [_sanitize_account(a) for a in kept]}


def set_web_token(account_id: str, web_token: str) -> dict[str, Any]:
    accounts = load_accounts()
    found = None
    for a in accounts:
        if a["id"] == account_id:
            a["web_token"] = web_token.strip()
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


def list_environments(account_id: str, *, include_detail_on_error: bool = True) -> dict[str, Any]:
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "error": f"未找到账号: {account_id}", "environments": []}
    res = run_cannlab(acct, ["env", "list"], timeout=15.0)
    if not res["ok"]:
        return {
            "ok": False,
            "error": (res["error"] or {}).get("message") or "获取环境列表失败",
            "error_kind": res.get("error_kind"),
            "hint": res.get("hint"),
            "environments": [],
        }

    raw_envs = res["data"] if isinstance(res["data"], list) else []
    forwards = cannlab_tunnels.list_port_forwards(acct, runner=run_cannlab)
    usage = record_runtime_usage(account_id, raw_envs)
    env_usage = usage.get("envs") or {}
    cfg = ConfigRepository.load()
    ssh_hosts = parse_ssh_hosts(cfg)
    active_host = str(cfg.get("npu_ssh_host") or "npu")
    pool = set(device_hosts(cfg))

    enriched: list[dict[str, Any]] = []
    for raw in raw_envs:
        if not isinstance(raw, dict):
            continue
        eid = str(raw.get("id") or "")
        st_code = raw.get("status")
        err_code = raw.get("error_code")
        st_name = status_name(st_code, err_code)
        if include_detail_on_error and st_name in ("EXCEPTION", "CREATE_FAILED") and not err_code:
            show = run_cannlab(acct, ["env", "show", eid], timeout=10.0)
            if show["ok"] and isinstance(show["data"], dict):
                err_code = show["data"].get("error_code")
                st_name = status_name(show["data"].get("status", st_code), err_code)

        npu_count, npu_model = parse_npu_spec(str(raw.get("desc") or ""))
        fw = next((f for f in forwards if f["env_id"] == eid), None)
        bound_host = None
        if fw and fw.get("local_port"):
            bound_host = next(
                (h for h in ssh_hosts if h.get("hostname") in ("127.0.0.1", "localhost") and int(h.get("port") or 0) == int(fw["local_port"])),
                None,
            )
        alias = bound_host["alias"] if bound_host else None
        er = env_usage.get(eid) or {}
        err_msg = format_env_error(err_code)
        ek = None
        if err_code:
            ek, _, _ = classify_cannlab_error(env_error_code=str(err_code))
        elif st_name == "EXCEPTION":
            ek = "runtime_exception"

        enriched.append({
            "id": eid,
            "name": str(raw.get("name") or eid[:12]),
            "username": str(raw.get("username") or "developer"),
            "workspace_folder": str(raw.get("workspace_folder") or "/mnt/workspace"),
            "status_code": st_code,
            "status": st_name,
            "desc": str(raw.get("desc") or ""),
            "compute_type": str(raw.get("compute_type") or ("NPU" if npu_count > 0 else "CPU")),
            "deployment_mode": str(raw.get("deployment_mode") or ""),
            "npu_count": npu_count,
            "npu_model": npu_model,
            "create_time": str(raw.get("create_time") or ""),
            "error_code": err_code,
            "error_kind": ek,
            "error_message": err_msg,
            "tunnel": fw,
            "ssh_alias": alias,
            "is_primary": bool(alias and alias == active_host),
            "in_pool": bool(alias and alias in pool),
            "observed_hours": float(er.get("observed_hours") or 0.0),
            "running_since": er.get("running_since"),
        })

    return {"ok": True, "account_id": account_id, "environments": enriched, "observed_usage": usage}


def start_environment(account_id: str, env_id: str, *, wait: bool = True) -> dict[str, Any]:
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "env_id": env_id, "error_kind": "unknown", "retryable": False, "error": {"message": f"未找到账号: {account_id}"}}
    args = ["env", "start", f"--wait={'true' if wait else 'false'}", env_id]
    res = run_cannlab(acct, args, timeout=320.0 if wait else 30.0)
    if res["ok"]:
        data = res["data"] if isinstance(res["data"], dict) else {}
        env_obj = data.get("environment") if isinstance(data.get("environment"), dict) else {}
        st = status_name(env_obj.get("status"), env_obj.get("error_code"))
        if env_obj.get("error_code") or st in ("EXCEPTION", "CREATE_FAILED"):
            ek, retry, hint = classify_cannlab_error(
                env_error_code=str(env_obj.get("error_code") or ""),
                message=f"环境启动后处于 {st}",
            )
            return {
                "ok": False,
                "env_id": env_id,
                "status": st,
                "error_code": env_obj.get("error_code"),
                "error_kind": ek,
                "retryable": retry,
                "hint": hint,
                "error": {"code": str(env_obj.get("error_code") or st), "message": format_env_error(env_obj.get("error_code")) or f"环境进入 {st} 状态"},
            }
        return {"ok": True, "env_id": env_id, "status": st, "environment": env_obj}

    show = run_cannlab(acct, ["env", "show", env_id], timeout=10.0)
    if show["ok"] and isinstance(show["data"], dict):
        ec = str(show["data"].get("error_code") or "")
        if ec:
            ek, retry, hint = classify_cannlab_error(
                str((res.get("error") or {}).get("code") or ""),
                str((res.get("error") or {}).get("message") or ""),
                str((res.get("error") or {}).get("detail") or ""),
                env_error_code=ec,
            )
            res["error_kind"] = ek
            res["retryable"] = retry
            res["hint"] = hint
            res["error_code"] = ec
    return {"env_id": env_id, **res}


def start_environments(account_id: str, env_ids: list[str], *, wait: bool = True) -> dict[str, Any]:
    results = [start_environment(account_id, eid, wait=wait) for eid in env_ids]
    return {"ok": all(r.get("ok") for r in results), "account_id": account_id, "results": results}


def stop_environment(account_id: str, env_id: str, *, wait: bool = True, disconnect: bool = True) -> dict[str, Any]:
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "env_id": env_id, "error": {"message": f"未找到账号: {account_id}"}}
    if disconnect:
        disconnect_environment(account_id, env_id)
    args = ["env", "stop", f"--wait={'true' if wait else 'false'}", env_id]
    res = run_cannlab(acct, args, timeout=180.0 if wait else 30.0)
    return {"env_id": env_id, **res}


def stop_environments(account_id: str, env_ids: list[str], *, wait: bool = True, disconnect: bool = True) -> dict[str, Any]:
    results = [stop_environment(account_id, eid, wait=wait, disconnect=disconnect) for eid in env_ids]
    return {"ok": all(r.get("ok") for r in results), "account_id": account_id, "results": results}


def recover_environment(account_id: str, env_id: str) -> dict[str, Any]:
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "env_id": env_id, "error": {"message": f"未找到账号: {account_id}"}}
    return {"env_id": env_id, **run_cannlab(acct, ["env", "recover", env_id], timeout=360.0)}


def inspect_environment(account_id: str, env_id: str) -> dict[str, Any]:
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "env_id": env_id, "error": {"message": f"未找到账号: {account_id}"}}
    return {"env_id": env_id, **run_cannlab(acct, ["env", "inspect", "--no-start", env_id], timeout=35.0)}


def connect_environment(
    account_id: str,
    env_id: str,
    *,
    alias: str = "",
    local_port: int = 0,
    activate: bool = False,
    pool: bool = False,
    start_if_stopped: bool = False,
) -> dict[str, Any]:
    return cannlab_tunnels.connect_environment(
        account_id,
        env_id,
        alias=alias,
        local_port=local_port,
        activate=activate,
        pool=pool,
        start_if_stopped=start_if_stopped,
        runner=run_cannlab,
        port_free_fn=_is_port_free,
        start_fn=start_environment,
    )


def disconnect_environment(account_id: str, env_id: str) -> dict[str, Any]:
    return cannlab_tunnels.disconnect_environment(account_id, env_id, runner=run_cannlab)


def get_status(account_id: str | None = None, *, include_quota: bool = True) -> dict[str, Any]:
    from .cannlab_poll import list_polls

    accounts = load_accounts()
    if account_id:
        accounts = [a for a in accounts if a["id"] == account_id]

    cfg = ConfigRepository.load()
    active_host = str(cfg.get("npu_ssh_host") or "npu")
    pool = device_hosts(cfg)
    all_ssh = parse_ssh_hosts(cfg)
    bound_aliases: set[str] = set()

    out_accounts: list[dict[str, Any]] = []
    for acct in accounts:
        who = read_whoami(acct)
        login_state = get_login_session_state(acct["id"])
        quota = fetch_account_quota(acct) if (include_quota and who["authenticated"]) else {
            "quota_status": "unauthenticated" if not who["authenticated"] else "skipped",
            "points": None,
            "items": [],
            "providers": [],
            "fetched_at": now_iso(),
            "error": None,
        }
        env_res = list_environments(acct["id"]) if who["authenticated"] else {"ok": False, "environments": [], "error": "尚未登录"}
        envs = env_res.get("environments") or []
        for e in envs:
            if e.get("ssh_alias"):
                bound_aliases.add(str(e["ssh_alias"]))
        out_accounts.append({
            **_sanitize_account(acct),
            "authenticated": who["authenticated"],
            "username": who["user"],
            "login_session": login_state,
            "quota": quota,
            "observed_usage": env_res.get("observed_usage") or {},
            "environments": envs,
            "env_error": None if env_res.get("ok") else env_res.get("error"),
        })

    external_hosts = [h for h in all_ssh if h["alias"] not in bound_aliases]
    return {
        "ok": True,
        "active_host": active_host,
        "pool": pool,
        "accounts": out_accounts,
        "polls": list_polls(),
        "external_ssh_hosts": external_hosts,
        "generated_at": now_iso(),
    }
