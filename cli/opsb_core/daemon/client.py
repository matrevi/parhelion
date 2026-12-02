"""Discover and call the local daemon without loading its runtime."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from ..config import DAEMON_STATE_PATH


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def read_daemon_state(path: Path | None = None) -> dict[str, Any] | None:
    path = path if path is not None else DAEMON_STATE_PATH
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and data.get("port") and data.get("token"):
            return data
    except Exception:
        pass
    return None


def probe_daemon_health(state: dict[str, Any] | None, timeout: float = 1.2) -> dict[str, Any] | None:
    if not state:
        return None
    pid = int(state.get("pid") or 0)
    if pid and not pid_alive(pid):
        return None
    port = int(state["port"])
    token = str(state["token"])
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/v1/health",
        headers={"X-Opsb-Token": token},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                body = json.loads(resp.read().decode("utf-8"))
                if isinstance(body, dict) and body.get("ok"):
                    return body
    except Exception:
        return None
    return None


def request_daemon_reload(state: dict[str, Any] | None, timeout: float = 30.0) -> dict[str, Any]:
    """Ask the running daemon to hot-reload its scheduling modules (`opsb daemon reload`)."""
    if not state or not pid_alive(int(state.get("pid") or 0)):
        return {"ok": False, "error": "daemon not running"}
    req = urllib.request.Request(
        f"http://127.0.0.1:{int(state['port'])}/v1/daemon/reload",
        data=b"{}", headers={"X-Opsb-Token": str(state["token"]), "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        return {"ok": False, "error": f"reload request failed: {exc}"}
    return body if isinstance(body, dict) else {"ok": False, "error": "unexpected reply"}


def request_workspace(
    method: str,
    path: str,
    workspace: Path,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 12.0,
    missing_ok: bool = False,
) -> dict[str, Any] | None:
    """Send a workspace-scoped request when a healthy daemon is available."""
    try:
        st = read_daemon_state()
        if not st or not probe_daemon_health(st, timeout=0.6):
            return None
        port = int(st["port"])
        token = str(st["token"])
    except Exception:
        return None

    resolved_workspace = str(workspace.expanduser().resolve())
    ws_q = urllib.parse.urlencode({"workspace": resolved_workspace})
    sep = "&" if "?" in path else "?"
    url = f"http://127.0.0.1:{port}{path}{sep}{ws_q}"
    data = None
    if method == "POST":
        data = json.dumps({**(payload or {}), "workspace": resolved_workspace}).encode("utf-8")
    headers = {"X-Opsb-Token": token}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if missing_ok and exc.code == 404:
            return None
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            err_obj = json.loads(raw)
            msg = str(err_obj.get("error") or raw)
        except Exception:
            msg = raw or str(exc)
        raise RuntimeError(msg) from None
