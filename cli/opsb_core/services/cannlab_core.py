"""Core helpers for isolated multi-account CANNLab CLI invocation and profile storage."""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
import shutil
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..config import _resolve_parhelion_home, read_json, utc_now
from ..process_io import pid_alive
from .cannlab_errors import (  # noqa: F401
    DEVENV_ERROR_DETAILS,
    STATUS_MAP,
    classify_cannlab_error,
    parse_npu_spec,
    status_name,
)


def parhelion_home() -> Path:
    return _resolve_parhelion_home()


def accounts_registry_path() -> Path:
    return parhelion_home() / "cannlab_accounts.json"


def profiles_dir() -> Path:
    return parhelion_home() / "cannlab-profiles"


def polls_dir() -> Path:
    return parhelion_home() / "cannlab-polls"


def list_polls(*, limit: int = 20) -> list[dict[str, Any]]:
    """Return active jobs first and observe worker failures without writing the registry."""
    d = polls_dir()
    if not d.is_dir():
        return []
    active: list[dict[str, Any]] = []
    recent: list[dict[str, Any]] = []
    for p in sorted(d.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        job = read_json(p, {})
        if not isinstance(job, dict) or not job.get("id"):
            continue
        if job.get("state") == "polling" and job.get("background"):
            pid = job.get("pid")
            if pid and pid != os.getpid() and not (isinstance(pid, int) and pid_alive(pid)):
                # The worker may have saved its terminal state between our read and the PID check.
                job = read_json(p, job)
                if job.get("state") == "polling":
                    message = "后台轮询进程意外退出"
                    finished = datetime.datetime.fromtimestamp(p.stat().st_mtime, datetime.timezone.utc)
                    job.update(state="failed", phase="failed", phase_message=message, last_error=message,
                               last_error_kind="worker_error", next_attempt_at=None, finished_at=finished.isoformat())
        if job.get("state") == "polling":
            active.append(job)
        elif len(recent) < limit:
            recent.append(job)
    return active + recent[:max(0, limit - len(active))]


def logins_dir() -> Path:
    return parhelion_home() / "cannlab-logins"


def runtime_usage_path() -> Path:
    return parhelion_home() / "cannlab_runtime_usage.json"


def find_cannlab_bin() -> str:
    env_bin = os.environ.get("CANNLAB_BIN", "").strip()
    if env_bin and Path(env_bin).is_file() and os.access(env_bin, os.X_OK):
        return env_bin
    for cand in (
        Path.home() / ".local" / "bin" / "cannlab",
        Path("/opt/homebrew/bin/cannlab"),
        Path("/usr/local/bin/cannlab"),
    ):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return shutil.which("cannlab") or "cannlab"


def cannlab_data_dir(home_dir: Path) -> Path:
    """Where Go's os.UserConfigDir() places `cannlab/` on macOS vs Linux."""
    if os.uname().sysname == "Darwin":
        return home_dir / "Library" / "Application Support" / "cannlab"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg and home_dir == Path.home():
        return Path(xdg) / "cannlab"
    return home_dir / ".config" / "cannlab"


def environment_compute_spec(env: dict[str, Any]) -> tuple[str, int, str]:
    """Use the advertised type/count when available, falling back to the spec description."""
    count, model = parse_npu_spec(str(env.get("desc") or ""), env.get("content_json") or "")
    raw_count = str(env.get("npu_count", ""))
    if raw_count.isascii() and raw_count.isdecimal():
        count = int(raw_count)
    kind = str(env.get("compute_type") or "").strip().upper()
    if kind == "CPU" or (kind != "NPU" and count == 0):
        return "CPU", 0, "CPU"
    return "NPU", count, str(env.get("npu_model") or (model if model != "CPU" else "NPU"))


def validate_account_id(account_id: str) -> str:
    if not isinstance(account_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,47}", account_id):
        raise ValueError("Invalid CANNLab account ID (expected [a-z0-9][a-z0-9_-]{0,47})")
    return account_id


def account_home_dir(account: dict[str, Any]) -> Path:
    account_id = validate_account_id(account["id"])
    if account.get("use_system_home"):
        return Path.home()
    raw = str(account.get("profile_dir") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return profiles_dir() / account_id


def account_cannlab_dir(account: dict[str, Any]) -> Path:
    return cannlab_data_dir(account_home_dir(account))


def atomic_write_json(path: Path, payload: Any, mode: int = 0o600) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(lock_path, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _system_cannlab_username() -> str | None:
    cred_file = cannlab_data_dir(Path.home()) / "credentials.json"
    if not cred_file.is_file():
        return None
    try:
        doc = json.loads(cred_file.read_text(encoding="utf-8"))
        user = doc.get("user") or {}
        return str(user.get("login") or user.get("name") or "") or None
    except Exception:
        return None


def load_accounts() -> list[dict[str, Any]]:
    """Load configured CANNLab accounts, auto-seeding the system profile if present."""
    path = accounts_registry_path()
    with file_lock(path.with_suffix(".lock")):
        raw = read_json(path, {})
        items = raw.get("accounts") if isinstance(raw, dict) else []
        accounts = [dict(x) for x in (items or []) if isinstance(x, dict) and x.get("id")]
        if not accounts:
            sys_user = _system_cannlab_username()
            if sys_user or (cannlab_data_dir(Path.home()) / "credentials.json").is_file():
                accounts = [{
                    "id": "primary",
                    "label": sys_user or "主账号",
                    "use_system_home": True,
                    "profile_dir": "",
                    "port_base": 22022,
                    "created_at": utc_now().isoformat(),
                }]
                atomic_write_json(path, {"accounts": accounts})
        return accounts


def save_accounts(accounts: list[dict[str, Any]]) -> None:
    path = accounts_registry_path()
    with file_lock(path.with_suffix(".lock")):
        atomic_write_json(path, {"accounts": accounts})


def get_account(account_id: str) -> dict[str, Any] | None:
    validate_account_id(account_id)
    for a in load_accounts():
        if a.get("id") == account_id:
            return a
    return None


def _extract_last_json_object(text: str) -> dict[str, Any] | None:
    text = text.strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except ValueError:
        pass
    dec = json.JSONDecoder()
    idx = text.rfind("{")
    while idx >= 0:
        try:
            obj, _ = dec.raw_decode(text[idx:])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        idx = text.rfind("{", 0, idx)
    return None


def cannlab_env_vars(account: dict[str, Any]) -> dict[str, str]:
    env = dict(os.environ)
    home = account_home_dir(account)
    if not account.get("use_system_home"):
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        env["HOME"] = str(home)
        env["XDG_CONFIG_HOME"] = str(home / ".config")
        env["XDG_DATA_HOME"] = str(home / ".local" / "share")
    return env


def run_cannlab(
    account: dict[str, Any],
    args: list[str],
    *,
    timeout: float = 30.0,
    output_json: bool = True,
) -> dict[str, Any]:
    """Run `cannlab` under `account`'s isolated profile and return structured outcome."""
    bin_path = find_cannlab_bin()
    cmd = [bin_path]
    if output_json:
        cmd.extend(["--output", "json"])
    cmd.extend(args)
    env = cannlab_env_vars(account)
    try:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return {
            "ok": False,
            "exit_code": 127,
            "data": None,
            "error": {"code": "cannlab_not_found", "message": f"cannlab CLI not found: {bin_path}", "detail": ""},
            "error_kind": "unknown",
            "retryable": False,
            "hint": "请先安装 cannlab CLI",
        }
    except subprocess.TimeoutExpired as exc:
        msg = f"cannlab {' '.join(args)} 超时 ({int(timeout)}s)"
        return {
            "ok": False,
            "exit_code": 124,
            "data": None,
            "error": {"code": "timeout", "message": msg, "detail": (exc.stderr or "")[:400]},
            "error_kind": "timeout",
            "retryable": True,
            "hint": "命令超时，可重试",
        }

    parsed = _extract_last_json_object(proc.stdout) if output_json else None
    if isinstance(parsed, dict):
        ok = bool(parsed.get("ok"))
        err = parsed.get("error") or {}
        if not isinstance(err, dict):
            err = {"code": "", "message": str(err), "detail": ""}
        if ok:
            return {
                "ok": True,
                "exit_code": int(parsed.get("exit_code", proc.returncode)),
                "data": parsed.get("data"),
                "error": None,
                "error_kind": None,
                "retryable": False,
                "hint": "",
            }
        ek, retry, hint = classify_cannlab_error(
            str(err.get("code") or ""),
            str(err.get("message") or ""),
            str(err.get("detail") or proc.stderr or ""),
        )
        return {
            "ok": False,
            "exit_code": int(parsed.get("exit_code", proc.returncode or 1)),
            "data": parsed.get("data"),
            "error": err,
            "error_kind": ek,
            "retryable": retry,
            "hint": hint,
        }

    if proc.returncode == 0:
        return {
            "ok": True,
            "exit_code": 0,
            "data": {"stdout": proc.stdout},
            "error": None,
            "error_kind": None,
            "retryable": False,
            "hint": "",
        }
    err_text = (proc.stderr or proc.stdout).strip()
    ek, retry, hint = classify_cannlab_error("", err_text, "")
    return {
        "ok": False,
        "exit_code": proc.returncode,
        "data": None,
        "error": {"code": "cli_error", "message": err_text[:300] or f"Exit {proc.returncode}", "detail": err_text[:800]},
        "error_kind": ek,
        "retryable": retry,
        "hint": hint,
    }


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()
