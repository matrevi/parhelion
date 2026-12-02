from __future__ import annotations

import base64
import json
import shlex
import subprocess
import sys
import threading
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opsb_core.cli_app import main
from opsb_core.commands import admin_cmd
from opsb_core.daemon import server
from opsb_core.services import auth_service, judge_credentials

PASSWORD = '  fictional: "\'\\ $ ! 密码\r\n '


def test_keychain_uses_stdin_and_round_trips_arbitrary_passwords(monkeypatch):
    monkeypatch.setattr(judge_credentials, "is_supported", lambda: True)
    service = 'dev.example."Judge"\\test'
    monkeypatch.setenv("OPSB_JUDGE_KEYCHAIN_SERVICE", service)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(judge_credentials.subprocess, "run", run)

    assert judge_credentials.save_credentials("teammate-3", " judge@example.test ", PASSWORD, login_type="email")
    call = run.call_args
    assert call.args == (["/usr/bin/security", "-i"],)
    assert PASSWORD not in call.kwargs["input"]
    command, update, service_flag, service_arg, account_flag, account_arg, password_flag, encoded = shlex.split(
        call.kwargs["input"]
    )
    assert [command, update, service_flag, service_arg, account_flag, account_arg, password_flag] == [
        "add-generic-password", "-U", "-s", service, "-a", "teammate-3", "-w",
    ]
    assert call.kwargs["input"].endswith("\n")
    assert call.kwargs["capture_output"] and call.kwargs["text"] and call.kwargs["timeout"] == 10
    assert encoded.startswith("b64:")
    assert json.loads(base64.urlsafe_b64decode(encoded[4:])) == {
        "v": 1, "account": "judge@example.test", "login_type": "email", "password": PASSWORD,
    }

    run.return_value = subprocess.CompletedProcess([], 0, encoded + "\n", "")
    assert judge_credentials.load_credentials("teammate-3") == {
        "account": "judge@example.test", "login_type": "email", "password": PASSWORD,
    }
    assert run.call_args.args == ([
        "/usr/bin/security", "find-generic-password", "-s", service, "-a", "teammate-3", "-w",
    ],)

    assert judge_credentials.delete_credentials("teammate-3")
    assert run.call_args.args == ([
        "/usr/bin/security", "delete-generic-password", "-s", service, "-a", "teammate-3",
    ],)
    run.return_value = subprocess.CompletedProcess([], 44, "", "")
    assert not judge_credentials.delete_credentials("teammate-3")
    assert judge_credentials.load_credentials("teammate-3") is None


@pytest.mark.parametrize("account_id", ["", "../primary", "a\n", '" -A', "a" * 65])
def test_invalid_keychain_id_never_runs_security(monkeypatch, account_id):
    monkeypatch.setattr(judge_credentials, "is_supported", lambda: True)
    run = Mock()
    monkeypatch.setattr(judge_credentials.subprocess, "run", run)
    assert not judge_credentials.save_credentials(account_id, "judge", PASSWORD)
    assert judge_credentials.load_credentials(account_id) is None
    assert not judge_credentials.delete_credentials(account_id)
    run.assert_not_called()


def test_keychain_handles_disabled_malformed_and_unavailable_storage(monkeypatch):
    monkeypatch.setenv("OPSB_JUDGE_KEYCHAIN_DISABLED", "1")
    run = Mock()
    monkeypatch.setattr(judge_credentials.subprocess, "run", run)
    assert not judge_credentials.is_supported()
    assert not judge_credentials.save_credentials("primary", "judge", PASSWORD)
    run.assert_not_called()

    monkeypatch.setattr(judge_credentials, "is_supported", lambda: True)
    for payload in ("plain", "b64:%%%", "b64:W10=", "b64:eyJ2IjogMn0="):
        run.return_value = subprocess.CompletedProcess([], 0, payload, "")
        assert judge_credentials.load_credentials("primary") is None
    run.side_effect = subprocess.TimeoutExpired(["/usr/bin/security"], 10)
    assert not judge_credentials.save_credentials("primary", "judge", PASSWORD)
    assert judge_credentials.load_credentials("primary") is None
    assert not judge_credentials.delete_credentials("primary")


@pytest.fixture
def judge_state(tmp_path, monkeypatch):
    config_home = tmp_path / "parhelion"
    monkeypatch.setattr(auth_service, "_resolve_parhelion_home", lambda: config_home)
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.delenv("JUDGE_SESSION_FILE", raising=False)
    monkeypatch.setattr(auth_service, "_AUTO_REFRESH_BACKOFF", {})
    monkeypatch.setattr(auth_service, "invalidate_ttl_cache", Mock())
    monkeypatch.setattr(judge_credentials, "save_credentials", Mock(return_value=True))
    monkeypatch.setattr(judge_credentials, "load_credentials", Mock(return_value=None))
    monkeypatch.setattr(judge_credentials, "delete_credentials", Mock(return_value=True))
    return config_home


def _successful_login(argv, *, input, env, **kwargs):
    assert all(PASSWORD not in arg for arg in argv)
    assert all(PASSWORD not in value for value in env.values())
    assert json.loads(input) == PASSWORD
    path = Path(env["OPSB_CJ_SESSION_FILE"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "user_id": "judge-user", "logged_in_at": auth_service.utc_now().timestamp(), "cookies": ["test-cookie"],
    }))
    return subprocess.CompletedProcess(argv, 0, '{"ok": true, "user_id": "judge-user"}', "")


@pytest.mark.parametrize("existing", [False, True])
def test_primary_login_remembers_password_and_preserves_metadata(judge_state, monkeypatch, existing):
    if existing:
        auth_service._save_accounts_registry([{
            "id": "primary", "enabled": False, "label": "Captain", "last_refresh_error": "expired",
        }])
    monkeypatch.setattr(auth_service.subprocess, "run", Mock(side_effect=_successful_login))

    result = auth_service.login_judge(" judge@example.test ", PASSWORD, login_type="email", remember_password=True)
    assert result["ok"] and result["password_saved"] and result["account_id"] == "primary"
    judge_credentials.save_credentials.assert_called_once_with(
        "primary", "judge@example.test", PASSWORD, login_type="email"
    )
    primary = result["accounts"][0]
    assert primary["label"] == ("Captain" if existing else "主账号")
    assert primary["enabled"] == (not existing)
    assert primary["account_hint"] == "judge@example.test"
    assert primary["has_saved_password"] is True
    assert primary["last_refresh_error"] == ""
    assert primary["logged_in"]
    assert auth_service.parse_iso(auth_service._load_accounts_registry()[0]["last_refreshed_at"])
    assert PASSWORD not in Path(primary["session_file"]).read_text()
    assert set(json.loads((judge_state / "cj_accounts.json").read_text())["accounts"][0]) == {
        "id", "label", "enabled", "account_hint", "session_file", "last_refreshed_at", "last_refresh_error",
        "has_saved_password",
    }

    second = auth_service.login_judge("judge@example.test", PASSWORD)
    assert "password_saved" not in second
    assert second["accounts"][0]["has_saved_password"] is True
    assert judge_credentials.save_credentials.call_count == 1


def test_refresh_checks_freshness_and_refreshes_the_exact_slot(judge_state, monkeypatch):
    auth_service._save_accounts_registry([{
        "id": "teammate-3", "enabled": False, "label": "Teammate", "has_saved_password": True,
    }])
    judge_credentials.load_credentials.return_value = {
        "account": "judge@example.test", "password": PASSWORD, "login_type": "email",
    }
    run = Mock(side_effect=_successful_login)
    monkeypatch.setattr(auth_service.subprocess, "run", run)

    result = auth_service.refresh_judge_account("teammate-3")
    assert result["refreshed"] and result["user_id"] == "judge-user"
    assert not result["accounts"][1]["enabled"]
    judge_credentials.load_credentials.assert_called_once_with("teammate-3")
    judge_credentials.save_credentials.assert_called_once_with("teammate-3", "judge@example.test", PASSWORD,
                                                                login_type="email")
    assert run.call_args.kwargs["env"]["OPSB_CJ_CID"] == run.call_args.kwargs["env"]["OPSB_CJ_CCODE"] == ""

    fresh = auth_service.refresh_judge_account("teammate-3")
    assert fresh["skipped"] and fresh["reason"] == "session_fresh"
    assert auth_service.refresh_judge_account("teammate-3", force=True)["refreshed"]
    assert run.call_count == 2
    assert auth_service.refresh_judge_account("unregistered")["error"] == "Unknown account slot: unregistered"


def test_forget_logout_and_remove_delete_keychain_entries(judge_state, monkeypatch):
    monkeypatch.setattr(auth_service.subprocess, "run", Mock(side_effect=_successful_login))
    primary = auth_service.login_judge("judge@example.test", PASSWORD, remember_password=True)["accounts"][0]
    teammate = auth_service.login_judge("judge@example.test", PASSWORD, account_id="new", remember_password=True)
    teammate_id = teammate["account_id"]
    teammate_path = Path(teammate["accounts"][1]["session_file"])
    registry = auth_service._load_accounts_registry()
    registry[0]["last_refresh_error"] = "expired"
    auth_service._save_accounts_registry(registry)

    forgotten = auth_service.forget_judge_password("primary")
    assert forgotten["ok"]
    judge_credentials.delete_credentials.assert_called_once_with("primary")
    assert forgotten["accounts"][0]["has_saved_password"] is False
    assert forgotten["accounts"][0]["last_refresh_error"] == ""
    assert Path(primary["session_file"]).is_file()
    assert auth_service.logout_judge(forget_password=True)["ok"]
    assert not Path(primary["session_file"]).exists()
    assert judge_credentials.delete_credentials.call_count == 2
    assert auth_service.remove_judge_account(teammate_id)["ok"]
    judge_credentials.delete_credentials.assert_called_with(teammate_id)
    assert not teammate_path.exists()
    assert [slot["id"] for slot in auth_service.list_judge_accounts()] == ["primary"]
    assert {"judge_quota", "auth"} <= {call.args[0] for call in auth_service.invalidate_ttl_cache.call_args_list}


def test_no_saved_password_returns_manual_login(judge_state):
    result = auth_service.refresh_judge_account("primary")
    assert result == {"ok": False, "error": "no_saved_password", "account_id": "primary", "needs_manual_login": True}


def test_refresh_stops_when_judge_requests_captcha(judge_state, monkeypatch, tmp_path):
    (tmp_path / "judge_cli.py").write_text("""
from types import SimpleNamespace

class JudgeClient:
    def __init__(self, session_file):
        self.session = SimpleNamespace(hooks={"response": []})

    def login(self, account, password):
        response = SimpleNamespace(text='{"error": "captcha_required"}')
        for hook in self.session.hooks["response"]:
            hook(response)
        raise RuntimeError(f"Request rejected with submitted password: {password}")
""")
    monkeypatch.setattr(auth_service, "_resolve_judge_submit_dir", lambda: tmp_path)
    monkeypatch.setattr(auth_service, "resolve_python_exe", lambda _: sys.executable)
    auth_service._save_accounts_registry([{"id": "primary", "has_saved_password": True}])
    judge_credentials.load_credentials.return_value = {"account": "judge", "password": PASSWORD}

    result = auth_service.refresh_judge_account("primary")
    assert not result["ok"] and result["needs_manual_login"]
    assert result["error"] == "Judge requires a CAPTCHA. Sign in manually."
    assert auth_service.list_judge_accounts()[0]["last_refresh_error"] == result["error"]
    judge_credentials.save_credentials.assert_not_called()


def test_auto_refresh_backs_off_on_captcha_and_sanitizes_failures(judge_state, monkeypatch):
    auth_service._save_accounts_registry([{"id": "primary", "enabled": True, "has_saved_password": True}])
    judge_credentials.load_credentials.return_value = {"account": "judge", "password": PASSWORD}
    clock = Mock(return_value=10.0)
    monkeypatch.setattr(auth_service, "time", SimpleNamespace(monotonic=clock))
    run = Mock(side_effect=[
        subprocess.CompletedProcess([], 1, '{"ok": false, "error": "captcha_required"}', PASSWORD),
        subprocess.CompletedProcess([], 1, json.dumps({"ok": False, "error": PASSWORD}), PASSWORD),
        subprocess.CompletedProcess([], 0, '{"ok": true, "user_id": "judge-user"}', ""),
    ])
    monkeypatch.setattr(auth_service.subprocess, "run", run)

    first = auth_service.auto_refresh_expiring_accounts(cooldown_sec=20.0)
    assert first["failed"][0]["account_id"] == "primary"
    assert "CAPTCHA" in first["failed"][0]["error"]
    assert first["accounts"][0]["last_refresh_error"] == first["failed"][0]["error"]
    assert auth_service._AUTO_REFRESH_BACKOFF == {"primary": 30.0}

    clock.return_value = 29.0
    assert auth_service.auto_refresh_expiring_accounts()["skipped"] == ["primary"]
    assert run.call_count == 1
    direct = auth_service.refresh_judge_account("primary", force=True)
    assert direct["needs_manual_login"]
    assert PASSWORD not in direct["error"]
    assert PASSWORD not in (judge_state / "cj_accounts.json").read_text()
    success = auth_service.auto_refresh_expiring_accounts(force=True)
    assert success["refreshed"] == ["primary"]
    assert success["accounts"][0]["last_refresh_error"] == ""
    assert not auth_service._AUTO_REFRESH_BACKOFF


def test_judge_auth_commands_dispatch_and_accept_password_only_on_stdin(monkeypatch):
    for name in ("login_judge", "refresh_judge_account", "auto_refresh_expiring_accounts",
                 "forget_judge_password", "logout_judge"):
        monkeypatch.setattr(admin_cmd, name, Mock(return_value={"ok": True}))
    monkeypatch.setattr(sys, "stdin", StringIO(PASSWORD))
    assert main(["auth", "judge-login", "--account", "judge", "--remember-password", "--json"]) == 0
    admin_cmd.login_judge.assert_called_once_with("judge", PASSWORD, "auto", "", "",
                                                  account_id="primary", label="", remember_password=True)
    assert main(["auth", "judge-refresh", "--account-id", "primary", "--force", "--min-hours", "3"]) == 0
    admin_cmd.refresh_judge_account.assert_called_once_with("primary", force=True, min_remaining_hours=3.0)
    assert main(["auth", "judge-refresh", "--all", "--json"]) == 0
    admin_cmd.auto_refresh_expiring_accounts.assert_called_once_with(
        min_remaining_hours=12.0, force=False, include_disabled=True, cooldown_sec=0.0,
    )
    assert main(["auth", "judge-forget", "--account-id", "primary", "--json"]) == 0
    admin_cmd.forget_judge_password.assert_called_once_with("primary")
    assert main(["auth", "judge-logout", "--forget-password", "--json"]) == 0
    admin_cmd.logout_judge.assert_called_once_with("primary", forget_password=True)


def test_daemon_refresh_is_periodic_and_invalidates_state_cache(tmp_path, monkeypatch, capsys):
    monotonic = Mock(return_value=100.0)
    monkeypatch.setattr(server, "time", SimpleNamespace(monotonic=monotonic))
    runtime = server.OpsbDaemonRuntime(workspace=tmp_path, ssh_host="npu", port=0, token="t")
    invalidate = Mock()
    notify = Mock()
    monkeypatch.setattr(runtime.state_cache, "invalidate", invalidate)
    monkeypatch.setattr(runtime, "notify_subscribers", notify)
    started, release = threading.Event(), threading.Event()

    def do_refresh(*, min_remaining_hours):
        assert min_remaining_hours == 12.0
        started.set()
        assert release.wait(timeout=5)
        return {"refreshed": ["primary"]}

    refresh = Mock(side_effect=do_refresh)
    monkeypatch.setattr(server, "auto_refresh_expiring_accounts", refresh)
    monkeypatch.setenv("OPSB_AUTO_REFRESH_JUDGE", "0")
    monotonic.return_value = 115.0
    runtime._maybe_refresh_judge_sessions(tmp_path)
    refresh.assert_not_called()

    monkeypatch.delenv("OPSB_AUTO_REFRESH_JUDGE")
    monotonic.return_value = 114.0
    runtime._maybe_refresh_judge_sessions(tmp_path)
    refresh.assert_not_called()

    monotonic.return_value = 115.0
    runtime._maybe_refresh_judge_sessions(tmp_path)
    assert started.wait(timeout=5)
    thread = next(t for t in threading.enumerate() if t.name == "opsb-auth-refresh")
    try:
        assert thread.daemon and runtime._auth_refresh_busy
        assert runtime._next_auth_refresh_at == 415.0
        monotonic.return_value = 416.0
        runtime._maybe_refresh_judge_sessions(tmp_path)
        refresh.assert_called_once_with(min_remaining_hours=12.0)
        invalidate.assert_not_called()
    finally:
        release.set()
        thread.join(timeout=5)
    assert not runtime._auth_refresh_busy
    invalidate.assert_called_once_with(tmp_path)
    notify.assert_called_once_with()
    assert "Refreshed 1 Judge session" in capsys.readouterr().err
