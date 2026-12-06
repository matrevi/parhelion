"""SSH configuration parser, one-click command importer, and managed host block writer (`~/.ssh/config`)."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..config import SUPERVISOR_ROOT
from ..device_hosts import cpu_hosts, device_hosts, set_cpu_pool, set_pool

_SSH_OPTS_WITH_ARG = frozenset("BbcDEeFIiJLlmOopQRSWw")
_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,47}$")


def parse_ssh_hosts(cfg: dict[str, Any]) -> dict[str, Any]:
    hosts: list[dict[str, Any]] = []
    ssh_path = Path.home() / ".ssh" / "config"
    if ssh_path.is_file():
        current: dict[str, Any] | None = None
        for raw_line in ssh_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            key, val = parts[0].lower(), parts[1].strip()
            if key == "host":
                if current and current.get("alias") and "*" not in current["alias"]:
                    hosts.append(current)
                current = {
                    "alias": val.split()[0],
                    "hostname": "",
                    "port": 22,
                    "user": "root",
                    "identity_file": "",
                    "source": "ssh_config",
                }
            elif current is not None:
                if key == "hostname":
                    current["hostname"] = val
                elif key == "port" and val.isdigit():
                    current["port"] = int(val)
                elif key == "user":
                    current["user"] = val
                elif key == "identityfile":
                    current["identity_file"] = val
        if current and current.get("alias") and "*" not in current["alias"]:
            hosts.append(current)

    by_alias = {h["alias"]: h for h in hosts}
    for ch in cfg.get("custom_ssh_hosts") or []:
        if isinstance(ch, dict) and ch.get("alias"):
            by_alias[ch["alias"]] = {**ch, "source": ch.get("source", "opsb_config")}

    active_alias = cfg.get("npu_ssh_host", "npu")
    pool, cpu_pool = device_hosts(cfg), cpu_hosts(cfg)
    out = list(by_alias.values())
    for h in out:
        h["is_active"] = h["alias"] == active_alias
        h["in_pool"] = h["alias"] in pool
        h["in_cpu_pool"] = h["alias"] in cpu_pool
        h["host_role"] = "cpu" if h["in_cpu_pool"] else "npu"
    out.sort(key=lambda h: (not h["is_active"], "npu" not in h["alias"].lower(), h["alias"]))
    return {"active_host": active_alias, "pool": pool, "cpu_pool": cpu_pool, "hosts": out}


def _detect_provider(hostname: str) -> str:
    low = hostname.lower()
    if "huaweicloud" in low or "modelarts" in low:
        return "huaweicloud"
    if "autodl" in low or "seetacloud" in low:
        return "autodl"
    return "external"


def parse_ssh_command(raw_command: str) -> dict[str, Any]:
    """Parse a pasted `ssh ...` command string into structured host connection fields."""
    text = (raw_command or "").strip()
    if text.startswith("$ "):
        text = text[2:].strip()
    elif text.startswith("# "):
        text = text[2:].strip()
    if not text:
        raise ValueError("SSH 命令不能为空")
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        raise ValueError(f"无法解析 SSH 命令（引号不匹配）: {exc}") from exc
    if not tokens:
        raise ValueError("SSH 命令不能为空")
    if Path(tokens[0]).name == "ssh":
        tokens = tokens[1:]

    hostname = ""
    user = ""
    port: int | None = None
    identity_file = ""
    strict_hkc = ""
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            i += 1
            if i < len(tokens) and not hostname:
                hostname = tokens[i]
            break
        if tok.startswith("-") and len(tok) >= 2:
            flag = tok[1]
            rest = tok[2:]
            if flag in _SSH_OPTS_WITH_ARG:
                if rest:
                    val = rest
                elif i + 1 < len(tokens):
                    i += 1
                    val = tokens[i]
                else:
                    raise ValueError(f"SSH 参数 -{flag} 缺少值")
                if flag == "p":
                    if not val.isdigit() or not (1 <= int(val) <= 65535):
                        raise ValueError(f"无效端口号: {val}")
                    port = int(val)
                elif flag == "l":
                    user = val.strip()
                elif flag == "i":
                    identity_file = val.strip()
                elif flag == "o":
                    if "=" in val:
                        ok, ov = val.split("=", 1)
                    elif " " in val:
                        ok, ov = val.split(None, 1)
                    else:
                        ok, ov = val, ""
                    ok_low, ov = ok.strip().lower(), ov.strip()
                    if ok_low == "stricthostkeychecking" and ov:
                        strict_hkc = ov
                    elif ok_low == "port" and ov.isdigit() and 1 <= int(ov) <= 65535:
                        port = int(ov)
                    elif ok_low == "user" and ov:
                        user = ov
                    elif ok_low == "hostname" and ov:
                        hostname = ov
                    elif ok_low == "identityfile" and ov:
                        identity_file = ov
            i += 1
            continue
        if not hostname:
            hostname = tok
            i += 1
            continue
        break

    if not hostname:
        raise ValueError("未在 SSH 命令中找到目标主机（例如 ma-user@host）")

    if hostname.startswith("ssh://"):
        parsed = urlparse(hostname)
        if not parsed.hostname:
            raise ValueError(f"无效的 ssh:// 地址: {hostname}")
        if parsed.username and not user:
            user = parsed.username
        if parsed.port and port is None:
            port = parsed.port
        hostname = parsed.hostname
    else:
        if "@" in hostname:
            u_part, hostname = hostname.rsplit("@", 1)
            if u_part and not user:
                user = u_part
        if ":" in hostname and not hostname.startswith("["):
            host_part, port_part = hostname.rsplit(":", 1)
            if port_part.isdigit() and 1 <= int(port_part) <= 65535:
                hostname = host_part
                if port is None:
                    port = int(port_part)
        hostname = hostname.strip("[]")

    hostname = hostname.strip()
    if not hostname or any(ch.isspace() for ch in hostname):
        raise ValueError(f"无效主机地址: {hostname!r}")

    return {
        "hostname": hostname,
        "port": int(port or 22),
        "user": user or "root",
        "identity_file": identity_file,
        "strict_host_key_checking": strict_hkc or "accept-new",
        "provider": _detect_provider(hostname),
    }


def resolve_and_install_identity_file(
    raw_key: str,
    *,
    search_dirs: list[Path] | None = None,
) -> tuple[str, str | None]:
    """Locate a private key (e.g. `KeyPair-xxxx.pem` in `~/Downloads`), install into `~/.ssh/` with `0600`."""
    key_str = (raw_key or "").strip()
    if not key_str:
        return "", None

    home = Path.home()
    ssh_dir = home / ".ssh"
    direct = Path(key_str).expanduser()
    found: Path | None = direct if direct.is_file() else None
    searched: list[str] = [str(direct)]

    if found is None:
        base = Path(key_str).name
        dirs = list(search_dirs) if search_dirs is not None else [
            ssh_dir,
            home / "Downloads",
            home / "Desktop",
            home,
        ]
        for d in dirs:
            cand = d / base
            searched.append(str(cand))
            if cand.is_file():
                found = cand
                break

    if found is None:
        raise FileNotFoundError(
            f"未找到密钥文件 `{key_str}`（已查找 ~/.ssh、~/Downloads、~/Desktop）。请先将密钥放到 ~/Downloads 或 ~/.ssh 后重试。"
        )

    found_real = found.resolve()
    ssh_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    ssh_real = ssh_dir.resolve()

    if found_real.is_relative_to(ssh_real):
        target = found_real
        if (target.stat().st_mode & 0o077) != 0:
            os.chmod(target, 0o600)
        installed_from = None
    else:
        target = ssh_dir / found_real.name
        if target.exists():
            src_hash = hashlib.sha256(found_real.read_bytes()).hexdigest()
            dst_hash = hashlib.sha256(target.read_bytes()).hexdigest()
            if src_hash != dst_hash:
                target = ssh_dir / f"{found_real.stem}-{src_hash[:6]}{found_real.suffix}"
        if not target.exists():
            shutil.copy2(found_real, target)
        os.chmod(target, 0o600)
        installed_from = str(found_real)

    try:
        rel = target.resolve().relative_to(home.resolve())
        portable = f"~/{rel.as_posix()}"
    except ValueError:
        portable = str(target)
    return portable, installed_from


def suggest_ssh_alias(
    hostname: str,
    port: int,
    user: str,
    existing_hosts: list[dict[str, Any]],
    *,
    role: str = "npu",
) -> str:
    for h in existing_hosts:
        if (
            str(h.get("hostname") or "").strip() == hostname
            and int(h.get("port") or 22) == int(port)
            and str(h.get("user") or "").strip() == user
            and h.get("alias")
        ):
            return str(h["alias"])

    used = {str(h.get("alias") or "").strip() for h in existing_hosts}
    prov = _detect_provider(hostname)
    suffix = "cpu" if role == "cpu" else "npu"
    base = f"hw-{suffix}" if prov == "huaweicloud" else (f"autodl-{suffix}" if prov == "autodl" else f"ext-{suffix}")
    if base not in used:
        return base
    n = 2
    while f"{base}{n}" in used:
        n += 1
    return f"{base}{n}"


def import_ssh_command(
    raw_command: str,
    cfg: dict[str, Any],
    *,
    alias: str = "",
    key_file: str = "",
    role: str = "npu",
    activate: bool = False,
    pool: bool = True,
    write_ssh_config: bool = True,
    search_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    """Parse an SSH command, secure its key in `~/.ssh/`, write `~/.ssh/config`, and register in Parhelion."""
    norm_role = "cpu" if str(role or "").strip().lower() == "cpu" else "npu"
    parsed = parse_ssh_command(raw_command)
    raw_key = (key_file or "").strip() or parsed["identity_file"]
    portable_key, installed_from = resolve_and_install_identity_file(
        raw_key,
        search_dirs=search_dirs,
    )
    existing = parse_ssh_hosts(cfg)["hosts"]
    chosen_alias = alias.strip()
    if chosen_alias:
        if not _ALIAS_RE.fullmatch(chosen_alias):
            raise ValueError("无效主机别名（仅支持字母、数字、_、-、.，最长 48 字符）")
    else:
        chosen_alias = suggest_ssh_alias(
            parsed["hostname"],
            parsed["port"],
            parsed["user"],
            existing,
            role=norm_role,
        )

    entry: dict[str, Any] = {
        "alias": chosen_alias,
        "hostname": parsed["hostname"],
        "port": parsed["port"],
        "user": parsed["user"],
        "identity_file": portable_key,
        "identities_only": bool(portable_key),
        "strict_host_key_checking": parsed["strict_host_key_checking"],
        "provider": parsed["provider"],
        "source": "opsb_config",
    }
    cfg["custom_ssh_hosts"] = [
        h for h in (cfg.get("custom_ssh_hosts") or [])
        if isinstance(h, dict) and h.get("alias") != chosen_alias
    ] + [entry]

    if norm_role == "cpu":
        if pool:
            set_cpu_pool(cfg, cpu_hosts(cfg) + [chosen_alias])
    else:
        if activate:
            cfg["npu_ssh_host"] = chosen_alias
            set_pool(cfg, device_hosts(cfg) + [chosen_alias])
        elif pool:
            set_pool(cfg, device_hosts(cfg) + [chosen_alias])

    if write_ssh_config:
        upsert_ssh_config_block({**entry, "server_alive_interval": 30})

    listing = parse_ssh_hosts(cfg)
    return {
        "ok": True,
        "alias": chosen_alias,
        "role": norm_role,
        "provider": parsed["provider"],
        "saved": entry,
        "key_installed_from": installed_from,
        "active_host": listing["active_host"],
        "pool": listing["pool"],
        "cpu_pool": listing["cpu_pool"],
        "hosts": listing["hosts"],
    }


def upsert_ssh_config_block(entry: dict[str, Any]) -> None:
    ssh_dir = Path.home() / ".ssh"
    ssh_dir.mkdir(mode=0o700, exist_ok=True)
    ssh_cfg = ssh_dir / "config"
    existing = ssh_cfg.read_text(encoding="utf-8", errors="replace") if ssh_cfg.is_file() else ""

    alias = entry["alias"]
    begin_tag = f"# BEGIN OPSB HOST {alias}"
    end_tag = f"# END OPSB HOST {alias}"
    lines = [
        begin_tag,
        f"Host {alias}",
        f"    HostName {entry['hostname']}",
        f"    Port {int(entry.get('port') or 22)}",
        f"    User {entry.get('user') or 'developer'}",
    ]
    identity_files = [
        str(p).strip()
        for p in (entry.get("identity_files") or ([entry["identity_file"]] if entry.get("identity_file") else []))
        if str(p).strip()
    ]
    for path in dict.fromkeys(identity_files):
        lines.append(f"    IdentityFile {path}")
    if entry.get("identities_only"):
        lines.append("    IdentitiesOnly yes")
    if entry.get("strict_host_key_checking"):
        lines.append(f"    StrictHostKeyChecking {entry['strict_host_key_checking']}")
    if entry.get("server_alive_interval"):
        lines.append(f"    ServerAliveInterval {int(entry['server_alive_interval'])}")
        lines.append("    ServerAliveCountMax 3")
    lines.append(end_tag)
    block = "\n".join(lines) + "\n"

    pattern = re.compile(rf"^{re.escape(begin_tag)}$.*?^{re.escape(end_tag)}$\n?", re.MULTILINE | re.DOTALL)
    if pattern.search(existing):
        updated = pattern.sub(lambda _: block, existing)
    else:
        sep = "\n" if (existing and not existing.endswith("\n")) else ""
        updated = existing + sep + "\n" + block
    ssh_cfg.write_text(updated, encoding="utf-8")
    os.chmod(ssh_cfg, 0o600)


def deploy_ssh_host(alias: str) -> dict[str, Any]:
    """One-click remote bootstrap for Huawei Cloud / external Ascend servers.

    Tests SSH, installs telemetry probes (`~/.opsb/npu*_probe.py`), syncs `runtime/npu_runtime/*.py`
    (arena accelerator + deferred profiler), prepares `~/work`, and audits CANN + cgroup quotas.
    """
    from .npu_service import SSH_CONTROL_OPTS, deploy_probe, test_ssh_connectivity

    ssh_test = test_ssh_connectivity(alias)
    if not ssh_test.get("ok"):
        return {
            "ok": False,
            "host": alias,
            "ssh_test": ssh_test,
            "error": ssh_test.get("info") or f"SSH 连接 {alias} 失败",
        }

    probe_res = deploy_probe(alias)
    probe_snap = probe_res.get("probe") if isinstance(probe_res.get("probe"), dict) else {}
    primary_npu = probe_snap.get("primary_npu") if isinstance(probe_snap.get("primary_npu"), dict) else {}

    rt_dir = SUPERVISOR_ROOT / "runtime" / "npu_runtime"
    files_payload: dict[str, str] = {}
    if rt_dir.is_dir():
        for py_file in sorted(rt_dir.glob("*.py")):
            b64 = base64.b64encode(py_file.read_bytes()).decode("ascii")
            files_payload[py_file.name] = b64
            if py_file.name == "fast_profiler.py":
                files_payload["fast_msprof.py"] = b64

    remote_bootstrap = """
import base64, json, os, pathlib, shutil, sys
payload = json.load(sys.stdin)
home = pathlib.Path.home()
rt = home / '.opsb' / 'runtime'
rt.mkdir(parents=True, exist_ok=True)
written = 0
for name, b64 in (payload.get('files') or {}).items():
    dst = rt / name
    dst.write_bytes(base64.b64decode(b64))
    os.chmod(dst, 0o755 if name.startswith('fast_') else 0o644)
    written += 1

work_root = home / 'work'
work_root.mkdir(parents=True, exist_ok=True)

toolchain_env = ''
for cand in (
    '/usr/local/Ascend/ascend-toolkit/set_env.sh',
    '/usr/local/Ascend/cann/set_env.sh',
    str(home / 'Ascend/ascend-toolkit/set_env.sh'),
):
    if pathlib.Path(cand).is_file():
        toolchain_env = cand
        break

host_cpus = os.cpu_count() or 1
cgroup_vcpus = host_cpus
try:
    v2 = pathlib.Path('/sys/fs/cgroup/cpu.max')
    q = pathlib.Path('/sys/fs/cgroup/cpu/cpu.cfs_quota_us')
    p = pathlib.Path('/sys/fs/cgroup/cpu/cpu.cfs_period_us')
    if v2.is_file():
        parts = v2.read_text().strip().split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit() and int(parts[1]) > 0:
            cgroup_vcpus = min(host_cpus, max(1, int(parts[0]) // int(parts[1])))
    elif q.is_file() and p.is_file():
        qv, pv = int(q.read_text().strip()), int(p.read_text().strip())
        if qv > 0 and pv > 0:
            cgroup_vcpus = min(host_cpus, max(1, qv // pv))
except Exception:
    pass

cgroup_mem_gib = None
try:
    for mp in ('/sys/fs/cgroup/memory.max', '/sys/fs/cgroup/memory/memory.limit_in_bytes'):
        fp = pathlib.Path(mp)
        if fp.is_file():
            raw = fp.read_text().strip()
            if raw.isdigit():
                val = int(raw)
                if 0 < val < (1 << 50):
                    cgroup_mem_gib = round(val / (1024 ** 3), 1)
                    break
except Exception:
    pass

tools = {name: bool(shutil.which(name)) for name in ('git', 'cmake', 'g++', 'msprof', 'npu-smi')}
print(json.dumps({
    'ok': True,
    'runtime_files_count': written,
    'work_root': str(work_root),
    'toolchain_env': toolchain_env,
    'host_cpus': host_cpus,
    'cgroup_vcpus': cgroup_vcpus,
    'cgroup_mem_gib': cgroup_mem_gib,
    'python_version': '.'.join(str(x) for x in sys.version_info[:3]),
    'tools': tools,
}))
""".strip()

    audit: dict[str, Any] = {}
    audit_err = ""
    try:
        proc = subprocess.run(
            ["ssh", *SSH_CONTROL_OPTS, alias, "python3 -c " + shlex.quote(remote_bootstrap)],
            input=json.dumps({"files": files_payload}),
            capture_output=True,
            text=True,
            timeout=20.0,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            audit = json.loads(proc.stdout.strip().splitlines()[-1])
        else:
            audit_err = (proc.stderr or proc.stdout).strip()[:220]
    except Exception as exc:
        audit_err = str(exc)[:220]

    return {
        "ok": bool(ssh_test.get("ok") and probe_res.get("ok") and audit.get("ok", False)),
        "host": alias,
        "ssh_latency_ms": ssh_test.get("latency_ms"),
        "ssh_test": ssh_test,
        "probe_installed": bool(probe_res.get("ok")),
        "runtime_synced": bool(audit.get("ok")),
        "runtime_files_count": int(audit.get("runtime_files_count") or 0),
        "soc_name": primary_npu.get("soc_name") or "",
        "hbm_total_mib": primary_npu.get("hbm_total_mib"),
        "sdk_version": probe_snap.get("sdk_version") or "",
        "host_cpus": audit.get("host_cpus"),
        "cgroup_vcpus": audit.get("cgroup_vcpus"),
        "cgroup_mem_gib": audit.get("cgroup_mem_gib"),
        "toolchain_env": audit.get("toolchain_env") or "",
        "work_root": audit.get("work_root") or "",
        "python_version": audit.get("python_version") or "",
        "tools": audit.get("tools") or {},
        "error": audit_err or ("" if probe_res.get("ok") else str(probe_res.get("error") or "")),
    }
