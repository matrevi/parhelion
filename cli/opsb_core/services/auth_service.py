"""Seamless shared Judge & GitCode authentication + batch collaborator invite."""
from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..config import (
    SUPERVISOR_ROOT,
    _resolve_parhelion_home,
    discover_default_workspace,
    invalidate_ttl_cache,
    parse_iso,
    read_json,
    read_ttl_cache,
    resolve_python_exe,
    utc_now,
    write_ttl_cache,
)
from ..device_env import device_text
from . import judge_credentials

LEGACY_SESSIONS_DIR = Path.home() / ".judge" / "sessions"
_ACCOUNTS_LOCK_STATE = threading.local()
_AUTO_REFRESH_LOCK = threading.Lock()
_AUTO_REFRESH_BACKOFF: dict[str, float] = {}
_JUDGE_LOGIN_ERRORS = {
    "captcha_required": "Judge requires a CAPTCHA. Sign in manually.",
    "login_timeout": "Judge sign-in timed out.",
    "login_failed": "Judge sign-in failed. Check your credentials and sign in manually.",
}


def _sessions_dir() -> Path:
    return _resolve_parhelion_home() / "sessions"


def _accounts_registry_path() -> Path:
    return _resolve_parhelion_home() / "cj_accounts.json"


@contextmanager
def _locked_accounts() -> Iterator[None]:
    """Serialize session and Keychain changes across the CLI and daemon."""
    if getattr(_ACCOUNTS_LOCK_STATE, "held", False):
        yield
        return
    path = _accounts_registry_path().with_suffix(".lock")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _ACCOUNTS_LOCK_STATE.held = True
        try:
            yield
        finally:
            _ACCOUNTS_LOCK_STATE.held = False


def _resolve_judge_submit_dir() -> Path:
    candidates: list[Path] = [
        SUPERVISOR_ROOT / "runtime" / "judge",
    ]
    ws = discover_default_workspace()
    if ws is not None:
        candidates.append(ws / "skills" / "judge-submit")
    candidates.append(SUPERVISOR_ROOT.parent / "skills" / "judge-submit")
    candidates.append(SUPERVISOR_ROOT / "skills" / "judge-submit")
    for c in candidates:
        if (c / "judge_cli.py").is_file():
            return c
    return candidates[0]

GC_CANDIDATES = [
    Path.home() / ".local" / "share" / "pnpm" / "bin" / "gc",
    Path("/opt/homebrew/bin/gc"),
]


def find_gc_bin() -> str:
    for c in GC_CANDIDATES:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    return shutil.which("gc") or str(GC_CANDIDATES[0])


def _find_node_bin_dir() -> str | None:
    """Locate a directory containing `node` for GUI/daemon processes with a minimal PATH."""
    home = Path.home()
    candidates: list[Path] = []
    nvm_root = home / ".nvm"
    nvm_versions = nvm_root / "versions" / "node"
    if nvm_versions.is_dir():
        alias_file = nvm_root / "alias" / "default"
        if alias_file.is_file():
            try:
                want = alias_file.read_text(encoding="utf-8").strip().lstrip("v")
            except OSError:
                want = ""
            if want:
                matched = sorted(
                    (p / "bin" for p in nvm_versions.iterdir() if p.is_dir() and p.name.lstrip("v").startswith(want)),
                    key=lambda p: tuple(int(x) for x in re.findall(r"\d+", p.parent.name)) or (0,),
                    reverse=True,
                )
                candidates.extend(matched)
        all_nvm = sorted(
            (p / "bin" for p in nvm_versions.iterdir() if p.is_dir()),
            key=lambda p: tuple(int(x) for x in re.findall(r"\d+", p.parent.name)) or (0,),
            reverse=True,
        )
        candidates.extend(all_nvm)
    candidates.extend([
        home / ".volta" / "bin",
        home / ".fnm" / "current" / "bin",
        home / ".local" / "share" / "fnm" / "aliases" / "default" / "bin",
        home / ".asdf" / "shims",
        home / ".local" / "share" / "mise" / "shims",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    ])
    for d in candidates:
        node = d / "node"
        if node.is_file() and os.access(node, os.X_OK):
            return str(d)
    return None


def _gc_env() -> dict[str, str]:
    """Build subprocess env for `gc` (pnpm shim requires `node` on PATH)."""
    env = dict(os.environ)
    path = env.get("PATH", "")
    if not shutil.which("node", path=path):
        node_dir = _find_node_bin_dir()
        if node_dir:
            env["PATH"] = f"{node_dir}:{path}" if path else node_dir
    return env


def _read_session_file_status(cj_path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {
        "logged_in": False,
        "session_file": str(cj_path),
        "base_url": device_text("judge_base"),
        "user_id": None,
        "logged_in_at": None,
        "expires_at": None,
        "remaining_hours": None,
    }
    if not cj_path.is_file():
        return info
    try:
        st = cj_path.stat()
        d = json.loads(cj_path.read_text(encoding="utf-8"))
        uid = d.get("user_id")
        has_cookies = bool(d.get("cookies"))
        raw_la = d.get("logged_in_at")
        dt = None
        if isinstance(raw_la, (int, float)) and raw_la > 0:
            dt = datetime.datetime.fromtimestamp(float(raw_la), tz=datetime.timezone.utc)
        elif isinstance(raw_la, str) and raw_la.strip():
            try:
                dt = datetime.datetime.fromtimestamp(float(raw_la.strip()), tz=datetime.timezone.utc)
            except ValueError:
                dt = parse_iso(raw_la)
        if dt is None:
            dt = datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc)
        if uid and has_cookies and dt:
            exp = dt + datetime.timedelta(days=7)
            rem_h = round((exp - utc_now()).total_seconds() / 3600.0, 1)
            info.update(
                {
                    "logged_in": rem_h > 0,
                    "base_url": d.get("base_url") or device_text("judge_base"),
                    "user_id": uid,
                    "logged_in_at": dt.isoformat(),
                    "expires_at": exp.isoformat(),
                    "remaining_hours": max(0.0, rem_h),
                }
            )
    except Exception as exc:
        info["error"] = str(exc)[:160]
    return info


def _primary_session_paths() -> list[Path]:
    candidates = []
    env_p = os.environ.get("JUDGE_SESSION_FILE")
    if env_p:
        candidates.append(Path(env_p).expanduser())
    candidates.append(_sessions_dir() / "primary.json")
    candidates.append(Path.home() / ".judge" / "session.json")
    return candidates


def read_judge_status() -> dict[str, Any]:
    paths = _primary_session_paths()
    return _read_session_file_status(next((path for path in paths if path.is_file()), paths[-1]))


def _load_accounts_registry() -> list[dict[str, Any]]:
    raw = read_json(_accounts_registry_path(), {"accounts": []})
    items = raw.get("accounts") if isinstance(raw, dict) else []
    return [x for x in (items or []) if isinstance(x, dict) and x.get("id")]


def _save_accounts_registry(items: list[dict[str, Any]]) -> None:
    ph = _resolve_parhelion_home()
    reg_path = _accounts_registry_path()
    ph.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = reg_path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"accounts": items}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, reg_path)


def _invalidate_judge_auth_caches() -> None:
    invalidate_ttl_cache("judge_quota")
    invalidate_ttl_cache("auth")


def list_judge_accounts() -> list[dict[str, Any]]:
    """Return all configured Judge team submitter slots (primary + extra teammate sessions)."""
    sdir = _sessions_dir()
    reg = _load_accounts_registry()
    primary_meta = next((x for x in reg if x.get("id") == "primary"), None)
    prim_st = read_judge_status()
    out: list[dict[str, Any]] = [
        {
            "id": "primary",
            "label": (primary_meta or {}).get("label") or "主账号",
            "account_hint": (primary_meta or {}).get("account_hint") or "",
            "enabled": bool((primary_meta or {}).get("enabled", True)),
            "has_saved_password": bool((primary_meta or {}).get("has_saved_password", False)),
            "last_refresh_error": str((primary_meta or {}).get("last_refresh_error") or ""),
            "is_primary": True,
            **prim_st,
        }
    ]
    for item in reg:
        aid = str(item.get("id") or "")
        if not aid or aid == "primary":
            continue
        sf = Path(str(item.get("session_file") or (sdir / f"{aid}.json"))).expanduser()
        if not sf.is_file():
            for alt in (sdir / f"{aid}.json", LEGACY_SESSIONS_DIR / f"{aid}.json"):
                if alt.is_file():
                    sf = alt
                    break
        st = _read_session_file_status(sf)
        out.append(
            {
                "id": aid,
                "label": str(item.get("label") or aid),
                "account_hint": str(item.get("account_hint") or ""),
                "enabled": bool(item.get("enabled", True)),
                "has_saved_password": bool(item.get("has_saved_password", False)),
                "last_refresh_error": str(item.get("last_refresh_error") or ""),
                "is_primary": False,
                **st,
            }
        )
    return out


@_locked_accounts()
def set_judge_account_enabled(account_id: str, enabled: bool) -> dict[str, Any]:
    reg = _load_accounts_registry()
    found = False
    for item in reg:
        if item.get("id") == account_id:
            item["enabled"] = bool(enabled)
            found = True
            break
    if not found and account_id == "primary":
        reg.insert(0, {"id": "primary", "label": "主账号", "enabled": bool(enabled), "session_file": str(Path.home() / ".judge" / "session.json")})
        found = True
    if not found:
        return {"ok": False, "error": f"Unknown account slot: {account_id}"}
    _save_accounts_registry(reg)
    return {"ok": True, "accounts": list_judge_accounts()}


@_locked_accounts()
def remove_judge_account(account_id: str) -> dict[str, Any]:
    if account_id == "primary":
        return {"ok": False, "error": "Cannot remove primary slot (use logout instead)"}
    reg = _load_accounts_registry()
    kept = []
    removed = None
    for item in reg:
        if item.get("id") == account_id:
            removed = item
        else:
            kept.append(item)
    if removed is None:
        return {"ok": False, "error": f"Unknown account slot: {account_id}"}
    sf = Path(str(removed.get("session_file") or "")).expanduser()
    if sf.is_file() and (_sessions_dir() in sf.parents or LEGACY_SESSIONS_DIR in sf.parents):
        sf.unlink(missing_ok=True)
    judge_credentials.delete_credentials(account_id)
    _save_accounts_registry(kept)
    _invalidate_judge_auth_caches()
    return {"ok": True, "accounts": list_judge_accounts()}


@_locked_accounts()
def forget_judge_password(account_id: str) -> dict[str, Any]:
    judge_credentials.delete_credentials(account_id)
    reg = _load_accounts_registry()
    item = next((row for row in reg if row.get("id") == account_id), None)
    if item is not None:
        item.update(has_saved_password=False, last_refresh_error="")
        _save_accounts_registry(reg)
    _invalidate_judge_auth_caches()
    return {"ok": True, "account_id": account_id, "accounts": list_judge_accounts()}


@_locked_accounts()
def logout_judge(account_id: str = "primary", *, forget_password: bool = False) -> dict[str, Any]:
    slot = next((row for row in list_judge_accounts() if row["id"] == account_id), None)
    if slot is None:
        return {"ok": False, "error": f"Unknown account slot: {account_id}"}
    paths = _primary_session_paths() if account_id == "primary" else [Path(slot["session_file"])]
    for path in paths:
        path.unlink(missing_ok=True)
    if forget_password:
        return forget_judge_password(account_id)
    _invalidate_judge_auth_caches()
    return {"ok": True}


@_locked_accounts()
def import_judge_session(src_path: str, label: str = "") -> dict[str, Any]:
    src = Path(src_path).expanduser()
    if not src.is_file():
        return {"ok": False, "error": f"Session file not found: {src}"}
    try:
        data = json.loads(src.read_text(encoding="utf-8"))
        uid = data.get("user_id")
        if not uid or not data.get("cookies"):
            return {"ok": False, "error": "Invalid session.json (missing user_id or cookies)"}
    except Exception as exc:
        return {"ok": False, "error": f"Failed to parse session.json: {exc}"}

    reg = _load_accounts_registry()
    existing_ids = {str(x.get("id")) for x in reg} | {"primary"}
    n = 2
    while f"teammate-{n}" in existing_ids:
        n += 1
    aid = f"teammate-{n}"
    sdir = _sessions_dir()
    sdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    dst = sdir / f"{aid}.json"
    fields = ("version", "base_url", "user_id", "logged_in_at", "cookies")
    session = {key: data[key] for key in fields if key in data}
    dst.write_text(json.dumps(session, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.chmod(dst, 0o600)
    reg.append(
        {
            "id": aid,
            "label": label.strip() or f"队员{n}",
            "account_hint": str(uid)[:12],
            "session_file": str(dst),
            "enabled": True,
        }
    )
    _save_accounts_registry(reg)
    return {"ok": True, "account_id": aid, "user_id": uid, "accounts": list_judge_accounts()}


def read_gitcode_status(use_cache: bool = True) -> dict[str, Any]:
    if use_cache:
        cached = read_ttl_cache("gc_auth", ttl_sec=120.0)
        if isinstance(cached, dict):
            return cached

    gc_bin = find_gc_bin()
    info: dict[str, Any] = {"logged_in": False, "cli_path": gc_bin, "username": None, "protocol": "https"}
    if Path(gc_bin).is_file():
        try:
            proc = subprocess.run(
                [gc_bin, "auth", "status", "--no-update-check"],
                env=_gc_env(),
                capture_output=True,
                text=True,
                timeout=3.5,
            )
            combined = f"{proc.stdout}\n{proc.stderr}"
            m_user = re.search(r"Logged in as\s+([A-Za-z0-9_.-]+)", combined)
            m_proto = re.search(r"protocol:\s*([A-Za-z0-9]+)", combined)
            if m_user:
                info["logged_in"] = True
                info["username"] = m_user.group(1)
            elif proc.returncode != 0 and combined.strip():
                info["error"] = combined.strip()[:160]
            if m_proto:
                info["protocol"] = m_proto.group(1)
        except Exception as exc:
            info["error"] = str(exc)[:160]
    write_ttl_cache("gc_auth", info)
    return info


def get_auth_status(use_cache: bool = True) -> dict[str, Any]:
    return {
        "judge": read_judge_status(),
        "judge_accounts": list_judge_accounts(),
        "gitcode": read_gitcode_status(use_cache=use_cache),
    }


def fetch_judge_captcha() -> dict[str, Any]:
    judge_dir = _resolve_judge_submit_dir()
    py_exe = resolve_python_exe(discover_default_workspace())
    code = (
        "import json, sys, tempfile\n"
        f"sys.path.insert(0, {str(judge_dir)!r})\n"
        "from judge_cli import JudgeClient\n"
        "challenge = JudgeClient().get_captcha()\n"
        "with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', prefix='opsb-captcha-', suffix='.svg', delete=False) as f:\n"
        "    f.write(challenge['image'])\n"
        "print(json.dumps({'ok': True, 'captcha_id': challenge['captchaId'], 'svg_path': f.name}))\n"
    )
    try:
        proc = subprocess.run([py_exe, "-c", code], capture_output=True, text=True, timeout=20)
        if proc.returncode == 0:
            return json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        pass
    return {"ok": False, "error": "Could not fetch the Judge CAPTCHA."}


@_locked_accounts()
def login_judge(
    account: str,
    password: str,
    login_type: str = "auto",
    captcha_id: str = "",
    captcha_code: str = "",
    account_id: str | None = None,
    label: str = "",
    *,
    remember_password: bool = False,
) -> dict[str, Any]:
    account = account.strip()
    if not account or not password:
        return {"ok": False, "error": "Judge account and password are required."}
    target_slot = (account_id or "primary").strip() or "primary"
    if not judge_credentials.valid_account_id(target_slot):
        return {"ok": False, "error": "Invalid Judge account slot."}
    reg = _load_accounts_registry()
    if target_slot == "new":
        existing_ids = {str(x.get("id")) for x in reg}
        n = 2
        while f"teammate-{n}" in existing_ids:
            n += 1
        target_slot = f"teammate-{n}"
    if target_slot == "primary":
        paths = _primary_session_paths()
        session_file = paths[0] if os.environ.get("JUDGE_SESSION_FILE") else next(
            (path for path in paths if path.is_file()), paths[-1],
        )
    else:
        session_file = _sessions_dir() / f"{target_slot}.json"

    parsed = _run_judge_login(account, password, login_type, captcha_id, captcha_code, session_file)
    if not parsed.get("ok"):
        return parsed

    item = next((row for row in reg if row.get("id") == target_slot), None)
    if item is None:
        item = {"id": target_slot, "enabled": True}
        reg.append(item)
    default_label = "主账号" if target_slot == "primary" else target_slot.replace("teammate-", "队员")
    if target_slot == "primary":
        item["label"] = item.get("label") or label.strip() or default_label
    else:
        item["label"] = label.strip() or item.get("label") or default_label
    item.update(
        account_hint=account,
        session_file=str(session_file),
        last_refresh_error="",
        last_refreshed_at=utc_now().isoformat(),
    )
    if remember_password:
        saved = judge_credentials.save_credentials(target_slot, account, password, login_type=login_type)
        item["has_saved_password"] = parsed["password_saved"] = bool(saved)
    _save_accounts_registry(reg)
    _invalidate_judge_auth_caches()
    parsed.update(account_id=target_slot, accounts=list_judge_accounts())
    return parsed


def _run_judge_login(
    account: str, password: str, login_type: str, captcha_id: str, captcha_code: str, session_file: Path,
) -> dict[str, Any]:
    judge_dir = _resolve_judge_submit_dir()
    py_exe = resolve_python_exe(discover_default_workspace())
    script = (
        "import json, os, sys\n"
        f"sys.path.insert(0, {str(judge_dir)!r})\n"
        "from judge_cli import JudgeClient\n"
        "c = JudgeClient(session_file=os.environ['OPSB_CJ_SESSION_FILE'])\n"
        "responses = []\n"
        "c.session.hooks['response'].append(lambda response, **kwargs: responses.append(response))\n"
        "try:\n"
        "    pw = json.load(sys.stdin)\n"
        "    kw = {}\n"
        "    lt = os.environ.get('OPSB_CJ_LTYPE')\n"
        "    cid, cc = os.environ.get('OPSB_CJ_CID'), os.environ.get('OPSB_CJ_CCODE')\n"
        "    if lt and lt != 'auto': kw['login_type'] = lt\n"
        "    if cid and cc: kw['captcha_id'] = cid; kw['captcha_code'] = cc\n"
        "    c.login(os.environ['OPSB_CJ_ACCOUNT'], pw, **kw)\n"
        "    c.save_session()\n"
        "    print(json.dumps({'ok': True, 'user_id': c.user_id}))\n"
        "except Exception:\n"
        "    detail = responses[-1].text.lower() if responses else ''\n"
        "    reason = 'captcha_required' if 'captcha' in detail or '验证码' in detail else 'login_failed'\n"
        "    print(json.dumps({'ok': False, 'error': reason})); sys.exit(1)\n"
    )
    env = {
        **os.environ,
        "OPSB_CJ_ACCOUNT": account,
        "OPSB_CJ_LTYPE": login_type,
        "OPSB_CJ_CID": captcha_id,
        "OPSB_CJ_CCODE": captcha_code,
        "OPSB_CJ_SESSION_FILE": str(session_file),
    }
    try:
        proc = subprocess.run(
            [py_exe, "-c", script], input=json.dumps(password), env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=25,
        )
        parsed = json.loads((proc.stdout.strip().splitlines() or ["{}"])[-1])
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": _JUDGE_LOGIN_ERRORS["login_timeout"]}
    except (OSError, ValueError):
        return {"ok": False, "error": _JUDGE_LOGIN_ERRORS["login_failed"]}
    if isinstance(parsed, dict):
        if proc.returncode == 0 and parsed.get("ok") is True:
            return {"ok": True, "user_id": parsed.get("user_id")}
        if parsed.get("error") == "captcha_required":
            return {"ok": False, "error": _JUDGE_LOGIN_ERRORS["captcha_required"]}
    return {"ok": False, "error": _JUDGE_LOGIN_ERRORS["login_failed"]}


def _judge_session_is_fresh(slot: dict[str, Any], min_remaining_hours: float) -> bool:
    return bool(slot.get("logged_in") and (slot.get("remaining_hours") or 0.0) > min_remaining_hours)


@_locked_accounts()
def refresh_judge_account(
    account_id: str, *, force: bool = False, min_remaining_hours: float = 12.0,
) -> dict[str, Any]:
    slot = next((row for row in list_judge_accounts() if row["id"] == account_id), None)
    if slot is None:
        return {"ok": False, "error": f"Unknown account slot: {account_id}", "account_id": account_id}
    if not force and _judge_session_is_fresh(slot, min_remaining_hours):
        return {"ok": True, "skipped": True, "reason": "session_fresh", "account_id": account_id,
                "remaining_hours": slot.get("remaining_hours")}
    creds = judge_credentials.load_credentials(account_id)
    if creds is None:
        error = "no_saved_password"
    else:
        res = login_judge(
            creds["account"], creds["password"], login_type=creds.get("login_type") or "auto",
            account_id=account_id, label=str(slot.get("label") or ""), remember_password=True,
        )
        if res.get("ok"):
            return {"ok": True, "refreshed": True, "account_id": account_id,
                    "user_id": res.get("user_id"), "accounts": list_judge_accounts()}
        # Only known messages can leave the authenticator, even if a downstream error echoes input.
        error = res.get("error")
        if error not in _JUDGE_LOGIN_ERRORS.values():
            error = _JUDGE_LOGIN_ERRORS["login_failed"]

    reg = _load_accounts_registry()
    item = next((row for row in reg if row.get("id") == account_id), None)
    if item is not None:
        item["last_refresh_error"] = error
        _save_accounts_registry(reg)
    _invalidate_judge_auth_caches()
    return {"ok": False, "account_id": account_id, "error": error, "needs_manual_login": True}


def auto_refresh_expiring_accounts(
    *, min_remaining_hours: float = 12.0, force: bool = False,
    include_disabled: bool = False, cooldown_sec: float = 1800.0,
) -> dict[str, Any]:
    refreshed, skipped, failed = [], [], []
    with _AUTO_REFRESH_LOCK:
        for slot in list_judge_accounts():
            aid = slot["id"]
            if (
                not slot.get("has_saved_password")
                or (not include_disabled and not slot.get("enabled"))
                or (not force and (_judge_session_is_fresh(slot, min_remaining_hours)
                                   or time.monotonic() < _AUTO_REFRESH_BACKOFF.get(aid, 0.0)))
            ):
                skipped.append(aid)
                continue
            with _locked_accounts():
                # A separate CLI process may have disabled, forgotten, or removed this slot.
                current = next((row for row in list_judge_accounts() if row["id"] == aid), None)
                if (
                    not current or not current.get("has_saved_password")
                    or (not include_disabled and not current.get("enabled"))
                ):
                    skipped.append(aid)
                    continue
                result = refresh_judge_account(aid, force=force, min_remaining_hours=min_remaining_hours)
            if result.get("ok"):
                _AUTO_REFRESH_BACKOFF.pop(aid, None)
                (skipped if result.get("skipped") else refreshed).append(aid)
            else:
                _AUTO_REFRESH_BACKOFF[aid] = time.monotonic() + cooldown_sec
                failed.append({"account_id": aid, "error": result["error"]})
        return {"ok": True, "refreshed": refreshed, "skipped": skipped, "failed": failed,
                "accounts": list_judge_accounts()}


def login_gitcode_with_token(token: str) -> dict[str, Any]:
    gc_bin = find_gc_bin()
    proc = subprocess.run(
        [gc_bin, "auth", "login", "--with-token", "--no-interactive", "--no-update-check"],
        env=_gc_env(),
        input=token.strip() + "\n",
        capture_output=True,
        text=True,
        timeout=15,
    )
    invalidate_ttl_cache("gc_auth")
    st = read_gitcode_status(use_cache=False)
    ok = proc.returncode == 0 and st.get("logged_in", False)
    return {"ok": ok, "gitcode": st, "error": None if ok else (proc.stderr or proc.stdout).strip()[:200]}


def batch_invite_collaborator(problems: list[dict[str, Any]], owner: str, username: str, permission: str = "push", dry_run: bool = False) -> dict[str, Any]:
    clean_user = username.strip().lstrip("@")
    if not clean_user or not re.match(r"^[A-Za-z0-9_.-]+$", clean_user):
        raise ValueError(f"Invalid GitCode username: {username}")

    gc_bin = find_gc_bin()
    results = []
    body = json.dumps({"permission": permission})
    for p in problems:
        repo = p["repo_slug"]
        endpoint = f"repos/{owner}/{repo}/collaborators/{clean_user}"
        if dry_run:
            results.append({"problem": p["title"], "repo": f"{owner}/{repo}", "status": "dry-run", "detail": f"PUT {endpoint} ({permission})"})
            continue
        try:
            proc = subprocess.run(
                [gc_bin, "api", endpoint, "--method", "PUT", "--input", "-", "--no-interactive", "--no-update-check"],
                env=_gc_env(),
                input=body,
                capture_output=True,
                text=True,
                timeout=12.0,
            )
            if proc.returncode == 0:
                results.append({"problem": p["title"], "repo": f"{owner}/{repo}", "status": "invited", "detail": f"permission={permission}"})
            else:
                err = (proc.stderr or proc.stdout).strip()[:200]
                st = "already" if "already" in err.lower() or "已存在" in err else "error"
                results.append({"problem": p["title"], "repo": f"{owner}/{repo}", "status": st, "detail": err})
        except Exception as exc:
            results.append({"problem": p["title"], "repo": f"{owner}/{repo}", "status": "error", "detail": str(exc)[:160]})

    return {
        "ok": all(r["status"] in ("invited", "already", "dry-run") for r in results),
        "username": clean_user,
        "owner": owner,
        "permission": permission,
        "results": results,
    }
