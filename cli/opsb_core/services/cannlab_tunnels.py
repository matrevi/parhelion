"""CANNLab port-forward tunnels, account SSH key symlinks, and ~/.ssh/config + Parhelion host binding."""
from __future__ import annotations

import re
import socket
import time
from pathlib import Path
from typing import Any, Callable

from ..config import ConfigRepository
from ..device_hosts import device_hosts, set_pool
from .cannlab_core import account_cannlab_dir, get_account, load_accounts, run_cannlab, status_name
from .ssh_service import parse_ssh_hosts, upsert_ssh_config_block


def _parse_port_forward_cmd(cmd: list[str] | None) -> int | None:
    if not cmd:
        return None
    for idx, tok in enumerate(cmd):
        if tok == "--local-port" and idx + 1 < len(cmd) and cmd[idx + 1].isdigit():
            return int(cmd[idx + 1])
        if tok.startswith("--local-port=") and tok.split("=", 1)[1].isdigit():
            return int(tok.split("=", 1)[1])
    return None


def list_port_forwards(account: dict[str, Any], *, runner: Callable[..., dict[str, Any]] = run_cannlab) -> list[dict[str, Any]]:
    res = runner(account, ["operation", "list", "--status", "running"], timeout=10.0)
    if not res["ok"] or not isinstance(res["data"], dict):
        return []
    out: list[dict[str, Any]] = []
    for op in res["data"].get("operations") or []:
        if not isinstance(op, dict) or op.get("kind") != "port-forward":
            continue
        env_obj = op.get("environment") or {}
        out.append({
            "id": str(op.get("id") or ""),
            "status": str(op.get("status") or ""),
            "env_id": str(env_obj.get("id") or op.get("environment_selector") or ""),
            "env_name": str(env_obj.get("name") or ""),
            "local_port": _parse_port_forward_cmd(op.get("command")),
            "worker_pid": op.get("worker_pid"),
            "started_at": op.get("started_at"),
        })
    return out


def is_port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def pick_local_port(
    account: dict[str, Any],
    *,
    preferred: int = 0,
    port_free_fn: Callable[[int], bool] = is_port_free,
    runner: Callable[..., dict[str, Any]] = run_cannlab,
) -> int:
    if preferred > 0 and port_free_fn(preferred):
        return preferred
    used_ports: set[int] = set()
    for a in load_accounts():
        for fw in list_port_forwards(a, runner=runner):
            if fw.get("local_port"):
                used_ports.add(int(fw["local_port"]))
    for h in parse_ssh_hosts(ConfigRepository.load()):
        if h.get("hostname") in ("127.0.0.1", "localhost") and h.get("port"):
            used_ports.add(int(h["port"]))
    port = int(account.get("port_base") or 22022)
    while port in used_ports or not port_free_fn(port):
        port += 1
        if port > 65000:
            raise RuntimeError("No free localhost port available for CANNLab tunnel")
    return port


def ensure_account_key_symlink(account: dict[str, Any]) -> str:
    keys_dir = account_cannlab_dir(account) / "keys"
    key_files = sorted(keys_dir.glob("account-v1-*")) if keys_dir.is_dir() else []
    if not key_files:
        return ""
    target = key_files[0]
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    link_name = "cannlab_account_key" if account.get("use_system_home") else f"cannlab_key_{account['id']}"
    link_path = ssh_dir / link_name
    try:
        if link_path.is_symlink():
            if link_path.resolve() == target.resolve():
                return f"~/.ssh/{link_name}"
            link_path.unlink()
        elif link_path.exists():
            return str(target)
        link_path.symlink_to(target)
        return f"~/.ssh/{link_name}"
    except OSError:
        return str(target)


def default_alias(account: dict[str, Any], env_info: dict[str, Any]) -> str:
    ctype = str(env_info.get("compute_type") or "").upper()
    prefix = "npu" if ctype == "NPU" else "cpu"
    acct_part = "" if account.get("use_system_home") else f"-{account['id']}"
    name_part = re.sub(r"[^a-zA-Z0-9_-]+", "", str(env_info.get("name") or "")).lower()[-5:]
    return f"cl-{prefix}{acct_part}-{name_part}" if name_part else f"cl-{prefix}{acct_part}"


def connect_environment(
    account_id: str,
    env_id: str,
    *,
    alias: str = "",
    local_port: int = 0,
    activate: bool = False,
    pool: bool = False,
    start_if_stopped: bool = False,
    runner: Callable[..., dict[str, Any]] = run_cannlab,
    port_free_fn: Callable[[int], bool] = is_port_free,
    start_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Start background `port-forward`, configure `~/.ssh/config`, and optionally bind Parhelion host/pool."""
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "error": f"未找到账号: {account_id}"}

    show = runner(acct, ["env", "show", env_id], timeout=12.0)
    if not show["ok"] or not isinstance(show["data"], dict):
        return {"ok": False, "error": (show.get("error") or {}).get("message") or f"无法查询环境 {env_id}", "detail": show}
    env_info = show["data"]
    st = status_name(env_info.get("status"), env_info.get("error_code"))
    if st != "RUNNING":
        if not start_if_stopped or start_fn is None:
            return {"ok": False, "error": f"环境当前状态为 {st}，请先启动（或使用 --start）", "status": st}
        started = start_fn(account_id, env_id, wait=True)
        if not started.get("ok"):
            return started

    existing = next((f for f in list_port_forwards(acct, runner=runner) if f["env_id"] == env_id), None)
    if existing and existing.get("local_port"):
        chosen_port = int(existing["local_port"])
        op_id = existing["id"]
    else:
        chosen_port = pick_local_port(acct, preferred=local_port, port_free_fn=port_free_fn, runner=runner)
        pf = runner(
            acct,
            ["port-forward", "--background", "--no-start", "--local-port", str(chosen_port), env_id, "22"],
            timeout=25.0,
        )
        if not pf["ok"]:
            return {"ok": False, "error": (pf.get("error") or {}).get("message") or "端口转发建立失败", "detail": pf}
        op_id = str(((pf.get("data") or {}).get("operation") or {}).get("id") or "")
        time.sleep(0.4)

    key_ref = ensure_account_key_symlink(acct)
    if not key_ref:
        runner(acct, ["reset", "ssh-credentials", env_id], timeout=15.0)
        key_ref = ensure_account_key_symlink(acct)

    cfg = ConfigRepository.load()
    existing_hosts = parse_ssh_hosts(cfg)
    matched = next(
        (h for h in existing_hosts if h.get("hostname") in ("127.0.0.1", "localhost") and int(h.get("port") or 0) == chosen_port),
        None,
    )
    host_alias = alias.strip() or (matched["alias"] if matched else default_alias(acct, env_info))
    user_name = str(env_info.get("username") or "developer")

    upsert_ssh_config_block({
        "alias": host_alias,
        "hostname": "127.0.0.1",
        "port": chosen_port,
        "user": user_name,
        "identity_file": key_ref,
        "identities_only": True,
        "strict_host_key_checking": "accept-new",
    })

    if activate:
        cur_pool = device_hosts(cfg)
        cfg["npu_ssh_host"] = host_alias
        if cfg.get("npu_ssh_hosts") or pool:
            set_pool(cfg, cur_pool + [host_alias])
        ConfigRepository.save(cfg)
    elif pool:
        set_pool(cfg, device_hosts(cfg) + [host_alias])
        ConfigRepository.save(cfg)

    return {
        "ok": True,
        "account_id": account_id,
        "env_id": env_id,
        "alias": host_alias,
        "local_port": chosen_port,
        "identity_file": key_ref,
        "operation_id": op_id,
        "active_host": cfg.get("npu_ssh_host", "npu"),
        "pool": device_hosts(cfg),
    }


def disconnect_environment(account_id: str, env_id: str, *, runner: Callable[..., dict[str, Any]] = run_cannlab) -> dict[str, Any]:
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "error": f"未找到账号: {account_id}"}
    forwards = [f for f in list_port_forwards(acct, runner=runner) if f["env_id"] == env_id]
    cancelled: list[str] = []
    for fw in forwards:
        res = runner(acct, ["operation", "cancel", fw["id"]], timeout=10.0)
        if res["ok"]:
            cancelled.append(fw["id"])
    return {"ok": True, "account_id": account_id, "env_id": env_id, "cancelled": cancelled}
