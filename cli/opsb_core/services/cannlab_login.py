"""Isolated per-account CANNLab OAuth login (browser, no-browser, manual callback PTY, zip import)."""
from __future__ import annotations

import json
import os
import pty
import re
import select
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from ..config import discover_default_workspace, read_json, resolve_python_exe
from .cannlab_core import (
    atomic_write_json,
    cannlab_data_dir,
    cannlab_env_vars,
    find_cannlab_bin,
    get_account,
    logins_dir,
    now_iso,
    run_cannlab,
    validate_account_id,
)

AUTH_URL_RE = re.compile(r"https://[^\s\r\n]+oauth/authorize[^\s\r\n]+")


def _login_state_path(account_id: str) -> Path:
    return logins_dir() / f"{validate_account_id(account_id)}.json"


def _login_callback_path(account_id: str) -> Path:
    return logins_dir() / f"{validate_account_id(account_id)}.callback"


def read_whoami(account: dict[str, Any]) -> dict[str, Any]:
    res = run_cannlab(account, ["whoami"], timeout=6.0)
    if res["ok"] and isinstance(res["data"], dict):
        return {
            "authenticated": bool(res["data"].get("authenticated")),
            "user": str(res["data"].get("user") or "") or None,
        }
    return {"authenticated": False, "user": None}


def get_login_session_state(account_id: str) -> dict[str, Any]:
    path = _login_state_path(account_id)
    state = read_json(path, {})
    if not isinstance(state, dict) or not state:
        return {"account_id": account_id, "status": "idle"}
    acct = get_account(account_id)
    if state.get("status") in ("waiting_browser", "waiting_manual") and acct is not None:
        who = read_whoami(acct)
        if who["authenticated"]:
            state["status"] = "succeeded"
            state["user"] = who["user"]
            state["finished_at"] = now_iso()
            atomic_write_json(path, state)
    return state


def start_login_session(
    account_id: str,
    *,
    manual: bool = False,
    no_browser: bool = False,
    port: int = 3000,
) -> dict[str, Any]:
    """Start a background CANNLab login session for `account_id` and return the OAuth URL."""
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "error": f"Unknown CANNLab account: {account_id}"}

    # Cancel any stale login worker for this account first
    prior = read_json(_login_state_path(account_id), {})
    old_pid = prior.get("pid")
    if isinstance(old_pid, int) and old_pid > 0:
        try:
            os.kill(old_pid, signal.SIGTERM)
        except OSError:
            pass
    _login_callback_path(account_id).unlink(missing_ok=True)

    py = resolve_python_exe(discover_default_workspace())
    cli_bin = Path(__file__).resolve().parents[2] / "opsb"
    mode = "manual" if manual else ("no_browser" if no_browser else "browser")
    cmd = [py, str(cli_bin), "cannlab", "_login-worker", account_id, "--mode", mode, "--port", str(port)]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )

    deadline = time.monotonic() + 8.0
    state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = read_json(_login_state_path(account_id), {})
        if state.get("auth_url") or state.get("status") in ("failed", "succeeded"):
            break
        if proc.poll() is not None and not state:
            break
        time.sleep(0.15)

    if not state:
        return {"ok": False, "error": "启动 CANNLab 登录会话失败，未获取到授权链接"}
    return {"ok": state.get("status") != "failed", **state}


def complete_manual_login(account_id: str, callback_url: str) -> dict[str, Any]:
    """Deliver pasted OAuth callback URL to the running `_login-worker` PTY."""
    url = callback_url.strip()
    if not url.startswith("http"):
        return {"ok": False, "error": "请输入完整的回调地址 (http://127.0.0.1:.../extension/callback?code=...)"}
    cb_path = _login_callback_path(account_id)
    cb_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cb_path.write_text(url + "\n", encoding="utf-8")
    os.chmod(cb_path, 0o600)

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        state = read_json(_login_state_path(account_id), {})
        if state.get("status") in ("succeeded", "failed"):
            return {"ok": state["status"] == "succeeded", **state}
        time.sleep(0.2)
    return {"ok": False, "error": "等待 CANNLab 交换 OAuth Token 超时"}


def run_login_worker(account_id: str, mode: str = "manual", port: int = 3000) -> int:
    """Detached worker running `cannlab login` and persisting state/auth_url."""
    acct = get_account(account_id)
    if acct is None:
        return 1
    state_path = _login_state_path(account_id)
    cb_path = _login_callback_path(account_id)
    env = cannlab_env_vars(acct)
    bin_path = find_cannlab_bin()

    if mode == "manual":
        master, slave = pty.openpty()
        proc = subprocess.Popen(
            [bin_path, "login", "--manual"],
            env=env,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
        )
        os.close(slave)
        buf = ""
        state: dict[str, Any] = {
            "account_id": account_id,
            "mode": mode,
            "pid": os.getpid(),
            "child_pid": proc.pid,
            "status": "starting",
            "started_at": now_iso(),
        }
        atomic_write_json(state_path, state)
        deadline = time.monotonic() + 600.0
        sent_cb = False
        try:
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.25)[0]:
                    try:
                        chunk = os.read(master, 4096).decode("utf-8", "replace")
                    except OSError:
                        chunk = ""
                    if chunk:
                        buf += chunk
                        m = AUTH_URL_RE.search(buf)
                        if m and not state.get("auth_url"):
                            state["auth_url"] = m.group(0)
                            state["status"] = "waiting_manual"
                            atomic_write_json(state_path, state)
                if not sent_cb and cb_path.is_file():
                    cb_val = cb_path.read_text(encoding="utf-8").strip()
                    cb_path.unlink(missing_ok=True)
                    if cb_val:
                        os.write(master, (cb_val + "\n").encode("utf-8"))
                        sent_cb = True
                if proc.poll() is not None:
                    break
        finally:
            try:
                os.close(master)
            except OSError:
                pass
        rc = proc.poll()
        if rc is None:
            proc.terminate()
            rc = 1
        who = read_whoami(acct)
        if rc == 0 and who["authenticated"]:
            state.update({"status": "succeeded", "user": who["user"], "finished_at": now_iso()})
            atomic_write_json(state_path, state)
            return 0
        state.update({"status": "failed", "error": buf.strip()[-400:] or f"login exited {rc}", "finished_at": now_iso()})
        atomic_write_json(state_path, state)
        return 1

    # Browser or no-browser localhost callback mode
    args = [bin_path, "login", "--port", str(port)]
    if mode == "no_browser":
        args.append("--no-browser")
    proc = subprocess.Popen(args, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    state = {
        "account_id": account_id,
        "mode": mode,
        "pid": os.getpid(),
        "child_pid": proc.pid,
        "status": "waiting_browser",
        "started_at": now_iso(),
    }
    if proc.stdout is not None:
        sel = select.select([proc.stdout], [], [], 4.0)[0]
        if sel:
            out_chunk = os.read(proc.stdout.fileno(), 4096).decode("utf-8", "replace")
            m = AUTH_URL_RE.search(out_chunk)
            if m:
                state["auth_url"] = m.group(0)
    atomic_write_json(state_path, state)
    try:
        out, err = proc.communicate(timeout=300)
    except subprocess.TimeoutExpired:
        proc.kill()
        state.update({"status": "failed", "error": "OAuth 回调等待超时 (300s)", "finished_at": now_iso()})
        atomic_write_json(state_path, state)
        return 1

    who = read_whoami(acct)
    if proc.returncode == 0 and who["authenticated"]:
        state.update({"status": "succeeded", "user": who["user"], "finished_at": now_iso()})
        atomic_write_json(state_path, state)
        return 0
    state.update({"status": "failed", "error": (err or out).strip()[-400:] or f"login exited {proc.returncode}", "finished_at": now_iso()})
    atomic_write_json(state_path, state)
    return 1


def import_credentials_zip(account_id: str, zip_path: str, *, force: bool = True) -> dict[str, Any]:
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "error": f"Unknown CANNLab account: {account_id}"}
    args = ["credentials", "import"]
    if force:
        args.append("--force")
    args.append(str(Path(zip_path).expanduser()))
    res = run_cannlab(acct, args, timeout=20.0)
    if res["ok"]:
        who = read_whoami(acct)
        return {"ok": True, "account_id": account_id, **who}
    return res


def logout_account(account_id: str) -> dict[str, Any]:
    acct = get_account(account_id)
    if acct is None:
        return {"ok": False, "error": f"Unknown CANNLab account: {account_id}"}
    res = run_cannlab(acct, ["logout"], timeout=10.0)
    _login_state_path(account_id).unlink(missing_ok=True)
    if res["ok"]:
        return {"ok": True, "account_id": account_id}
    # Even if already logged out, ensure credentials.json is gone
    cred = cannlab_data_dir(Path(acct["profile_dir"])) / "credentials.json" if acct.get("profile_dir") else None
    if cred and cred.is_file():
        cred.unlink(missing_ok=True)
    return res
