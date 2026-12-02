"""macOS Keychain storage for Judge slot credentials."""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
from pathlib import Path

_SECURITY = "/usr/bin/security"
_ACCOUNT_ID = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def _service() -> str:
    return os.environ.get("OPSB_JUDGE_KEYCHAIN_SERVICE") or "dev.winbeau.Parhelion.judge"


def valid_account_id(account_id: str) -> bool:
    return isinstance(account_id, str) and _ACCOUNT_ID.fullmatch(account_id) is not None


def is_supported() -> bool:
    return (
        os.environ.get("OPSB_JUDGE_KEYCHAIN_DISABLED") != "1"
        and sys.platform == "darwin"
        and Path(_SECURITY).exists()
    )


def save_credentials(account_id: str, account: str, password: str, *, login_type: str = "auto") -> bool:
    if not valid_account_id(account_id) or not account.strip() or not password or not is_supported():
        return False
    service = _service()
    if any(c in service for c in "\r\n\x00"):
        return False
    # Escape the configured service name for security's own interactive parser.
    service = service.replace("\\", "\\\\").replace('"', '\\"')
    payload = {"v": 1, "account": account.strip(), "login_type": login_type or "auto", "password": password}
    encoded = "b64:" + base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    command = f'add-generic-password -U -s "{service}" -a "{account_id}" -w "{encoded}"\n'
    # security -i has a 4096-byte input buffer. Fail before it can parse a truncated command.
    if len(command.encode("utf-8")) >= 4096:
        return False
    try:
        proc = subprocess.run([_SECURITY, "-i"], input=command, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return False
    return proc.returncode == 0


def load_credentials(account_id: str) -> dict[str, str] | None:
    if not valid_account_id(account_id) or not is_supported():
        return None
    try:
        proc = subprocess.run(
            [_SECURITY, "find-generic-password", "-s", _service(), "-a", account_id, "-w"],
            capture_output=True, text=True, timeout=10,
        )
        encoded = proc.stdout.strip()
        if proc.returncode != 0 or not encoded.startswith("b64:"):
            return None
        raw = json.loads(base64.b64decode(encoded[4:], altchars=b"-_", validate=True).decode("utf-8"))
    except (OSError, subprocess.TimeoutExpired, ValueError, RecursionError):
        return None
    if not isinstance(raw, dict) or type(raw.get("v")) is not int or raw["v"] != 1:
        return None
    account, password, login_type = (raw.get(key) for key in ("account", "password", "login_type"))
    if not isinstance(account, str) or not account.strip() or not isinstance(password, str) or not password:
        return None
    if not isinstance(login_type, str):
        return None
    return {"account": account.strip(), "password": password, "login_type": login_type or "auto"}


def delete_credentials(account_id: str) -> bool:
    if not valid_account_id(account_id) or not is_supported():
        return False
    try:
        proc = subprocess.run(
            [_SECURITY, "delete-generic-password", "-s", _service(), "-a", account_id],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return False
    return proc.returncode == 0
