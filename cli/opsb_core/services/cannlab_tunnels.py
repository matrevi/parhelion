"""CANNLab port-forward tunnels, account SSH key symlinks, and ~/.ssh/config + Parhelion host binding."""
from __future__ import annotations

import re
import shlex
import socket
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

from ..config import ConfigRepository
from ..device_hosts import cpu_hosts, device_hosts, set_cpu_pool, set_pool
from .cannlab_core import (
    account_cannlab_dir, environment_compute_spec, file_lock, get_account, load_accounts,
    parhelion_home, run_cannlab, status_name,
)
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
    for h in parse_ssh_hosts(ConfigRepository.load())["hosts"]:
        if h.get("hostname") in ("127.0.0.1", "localhost") and h.get("port"):
            used_ports.add(int(h["port"]))
    port = int(account.get("port_base") or 22022)
    while port in used_ports or not port_free_fn(port):
        port += 1
        if port > 65000:
            raise RuntimeError("No free localhost port available for CANNLab tunnel")
    return port


def _account_private_keys(account: dict[str, Any]) -> list[Path]:
    keys_dir = account_cannlab_dir(account) / "keys"
    if not keys_dir.is_dir():
        return []
    return [
        p for p in sorted(keys_dir.glob("account-v1-*"))
        if p.is_file() and not p.name.endswith((".pub", ".tmp"))
    ]


def _link_key(ssh_dir: Path, link_name: str, target: Path) -> str:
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


def ensure_account_key_symlinks(account: dict[str, Any]) -> list[str]:
    """Ensure stable ~/.ssh symlinks for every private key belonging to this CANNLab account."""
    key_files = _account_private_keys(account)
    if not key_files:
        return []
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    base_name = "cannlab_account_key" if account.get("use_system_home") else f"cannlab_key_{account['id']}"
    refs: list[str] = []
    for idx, target in enumerate(key_files):
        name = base_name if idx == 0 else f"{base_name}_{target.name[-8:]}"
        ref = _link_key(ssh_dir, name, target)
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def ensure_account_key_symlink(account: dict[str, Any]) -> str:
    refs = ensure_account_key_symlinks(account)
    return refs[0] if refs else ""


def _account_public_keys(account: dict[str, Any]) -> list[str]:
    keys_dir = account_cannlab_dir(account) / "keys"
    if not keys_dir.is_dir():
        return []
    keys: list[str] = [
        line.strip()
        for path in sorted(keys_dir.glob("account-v1-*.pub")) if path.is_file()
        for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    for priv in _account_private_keys(account):
        try:
            proc = subprocess.run(
                ["ssh-keygen", "-y", "-f", str(priv)],
                capture_output=True, text=True, timeout=5.0, check=False,
            )
            if proc.returncode == 0:
                pub = proc.stdout.strip()
                if pub:
                    keys.append(pub)
        except (OSError, subprocess.TimeoutExpired):
            continue
    return list(dict.fromkeys(keys))


def sync_account_authorized_keys(account: dict[str, Any], env_id: str, *, runner=run_cannlab) -> bool:
    """Install missing public keys from this account without resetting existing SSH credentials."""
    try:
        keys = _account_public_keys(account)
        if not keys:
            return True
        script = f'''set -eu
umask 077
mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
file="$HOME/.ssh/authorized_keys"
touch "$file"
chmod 600 "$file"
if [ -s "$file" ] && [ -n "$(tail -c 1 "$file")" ]; then
    printf '\\n' >> "$file"
fi
for key in {shlex.join(keys)}; do
    grep -Fqx -- "$key" "$file" || printf '%s\\n' "$key" >> "$file"
done'''
        return bool(runner(account, ["exec", env_id, "--", "bash", "-lc", script], timeout=15.0).get("ok"))
    except Exception:
        return False


def _next_numbered_alias(prefix: str, used: set[str], *, start_number: int) -> str:
    if prefix not in used:
        return prefix
    number = start_number
    while f"{prefix}{number}" in used:
        number += 1
    return f"{prefix}{number}"


def default_alias(account: dict[str, Any], env_info: dict[str, Any], used: set[str] | None = None) -> str:
    ctype, _, _ = environment_compute_spec(env_info)
    taken = {name.lower() for name in (used or set())}
    prefix = "npu" if ctype == "NPU" else "cpu"
    return _next_numbered_alias(prefix, taken, start_number=2)


def flush_ssh_control_master(host_alias: str) -> bool:
    """Close the shared OpenSSH master, if the alias currently resolves to one."""
    try:
        result = subprocess.run(
            ["ssh", "-O", "exit", "-o", "ControlPath=/tmp/opsb-ssh-%C", "-o", "BatchMode=yes", "--", host_alias],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2.0,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _write_tunnel_host(
    host_alias: str, chosen_port: int, user_name: str, key_refs: str | list[str], existing_hosts: list[dict[str, Any]],
) -> None:
    # %C includes host, user and port. After rewriting the block ssh cannot find the old socket.
    previous = next((h for h in existing_hosts if h["alias"].lower() == host_alias.lower()), None)
    if previous and (previous.get("hostname"), previous.get("user"), previous.get("port")) != ("127.0.0.1", user_name, chosen_port):
        flush_ssh_control_master(host_alias)
    keys = [k for k in ([key_refs] if isinstance(key_refs, str) else list(key_refs)) if k]
    upsert_ssh_config_block({
        "alias": host_alias,
        "hostname": "127.0.0.1",
        "port": chosen_port,
        "user": user_name,
        "identity_file": keys[0] if keys else "",
        "identity_files": keys,
        "identities_only": True,
        "strict_host_key_checking": "accept-new",
    })
    flush_ssh_control_master(host_alias)


def connect_environment(
    account_id: str,
    env_id: str,
    *,
    alias: str = "",
    local_port: int = 0,
    activate: bool = False,
    pool: bool = False,
    cpu_pool: bool = False,
    set_primary: bool = False,
    force_npu_bind: bool = False,
    start_if_stopped: bool = False,
    runner: Callable[..., dict[str, Any]] = run_cannlab,
    port_free_fn: Callable[[int], bool] = is_port_free,
    start_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Start background `port-forward`, configure `~/.ssh/config`, and optionally bind Parhelion host/pool."""
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "error": f"未找到账号: {account_id}"}
    alias = alias.strip()
    if alias and not re.fullmatch(r"[\w.][\w.-]*", alias, re.ASCII):
        return {"ok": False, "error": "Invalid SSH host alias"}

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

    compute_type, _, _ = environment_compute_spec(env_info)
    if cpu_pool and compute_type != "CPU":
        return {"ok": False, "error": "--cpu-pool requires a CPU environment"}
    activate = activate or set_primary
    with file_lock(parhelion_home() / "cannlab-tunnels.lock"):
        cfg = ConfigRepository.load()
        existing_hosts = parse_ssh_hosts(cfg)["hosts"]
        protected = {name.lower() for name in device_hosts(cfg)}
        local_hosts = [h for h in existing_hosts if h.get("hostname") in ("127.0.0.1", "localhost")]
        ssh_only = compute_type == "CPU" and not force_npu_bind
        # A free port can still be the configured endpoint of an offline device.
        if ssh_only and any(h["alias"].lower() in protected and h["port"] == local_port for h in local_hosts):
            local_port = 0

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
        key_refs = list(dict.fromkeys(k for k in (key_ref, *ensure_account_key_symlinks(acct)) if k))

        matched = next((h for h in local_hosts if h["port"] == chosen_port), None)
        host_alias = alias or (matched["alias"] if matched else "")
        warning = None
        if ssh_only and (activate or host_alias.lower() in protected):
            warning = "CPU-only hosts use SSH only. To bind one as an NPU primary or pool member, specify --force-npu-bind."
            activate = False
            pool = cpu_pool = False
            if host_alias.lower() in protected:
                host_alias = ""
        if ssh_only and pool:
            cpu_pool, pool = True, False
        if not host_alias:
            used_aliases = protected | {h["alias"].lower() for h in existing_hosts}
            host_alias = default_alias(acct, env_info, used=used_aliases)
        user_name = str(env_info.get("username") or "developer")
        _write_tunnel_host(host_alias, chosen_port, user_name, key_refs, existing_hosts)

        # ssh list overlays saved host records onto ~/.ssh/config. Keep a pre-existing record in sync.
        cfg = ConfigRepository.load()
        saved = next((h for h in cfg.get("custom_ssh_hosts") or [] if h.get("alias") == host_alias), None)
        if saved is not None:
            saved.update(hostname="127.0.0.1", port=chosen_port, user=user_name, identity_file=key_ref)
        if activate:
            cur_pool = device_hosts(cfg)
            cfg["npu_ssh_host"] = host_alias
            set_pool(cfg, cur_pool + [host_alias] if cfg.get("npu_ssh_hosts") or pool else [host_alias])
        elif pool:
            set_pool(cfg, device_hosts(cfg) + [host_alias])
        elif cpu_pool:
            set_cpu_pool(cfg, cpu_hosts(cfg) + [host_alias])
        if activate or pool or cpu_pool or saved is not None:
            ConfigRepository.save(cfg)

        return {
            "ok": True,
            "account_id": acct["id"],
            "compute_type": compute_type,
            "npu_bound": host_alias in device_hosts(cfg),
            "cpu_bound": host_alias in cpu_hosts(cfg),
            **({"warning": warning} if warning else {}),
            "env_id": env_id,
            "alias": host_alias,
            "local_port": chosen_port,
            "identity_file": key_ref,
            "operation_id": op_id,
            "active_host": cfg.get("npu_ssh_host", "npu"),
            "pool": device_hosts(cfg),
            "cpu_pool": cpu_hosts(cfg),
        }


def disconnect_environment(account_id: str, env_id: str, *, runner: Callable[..., dict[str, Any]] = run_cannlab) -> dict[str, Any]:
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "error": f"未找到账号: {account_id}"}
    with file_lock(parhelion_home() / "cannlab-tunnels.lock"):
        forwards = [f for f in list_port_forwards(acct, runner=runner) if f["env_id"] == env_id]
        hosts = parse_ssh_hosts(ConfigRepository.load())["hosts"]
        cancelled: list[str] = []
        for fw in forwards:
            res = runner(acct, ["operation", "cancel", fw["id"]], timeout=10.0)
            if res["ok"]:
                cancelled.append(fw["id"])
                for host in hosts:
                    if host.get("hostname") in ("127.0.0.1", "localhost") and host.get("port") == fw["local_port"]:
                        flush_ssh_control_master(host["alias"])
        return {"ok": True, "account_id": account_id, "env_id": env_id, "cancelled": cancelled}
