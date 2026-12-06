"""Tests for multi-account CANNLab orchestration, quota parsing, polling start, and sandbox isolation."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from opsb_core import worker_sandbox
from opsb_core.config import ConfigRepository
from opsb_core.cli_app import build_parser
from opsb_core.services import cannlab_core, cannlab_login, cannlab_poll, cannlab_quota, cannlab_service, cannlab_tunnels
from opsb_core.services.ssh_service import upsert_ssh_config_block


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    home = tmp_path / "home"
    phome = tmp_path / "phome"
    home.mkdir(parents=True)
    phome.mkdir(parents=True)
    (home / ".ssh").mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PARHELION_HOME", str(phome))
    monkeypatch.setenv("PARHELION_DISABLE_DAEMON_PROXY", "1")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return {"home": home, "phome": phome}


@pytest.fixture
def poll_clock(monkeypatch):
    elapsed = 0.0

    def monotonic():
        return elapsed

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    clock = SimpleNamespace(monotonic=monotonic, sleep=sleep)
    monkeypatch.setattr(cannlab_poll, "time", clock)
    return clock


def test_error_classification_covers_no_resource_and_runtime():
    ek, retry, _ = cannlab_core.classify_cannlab_error(env_error_code="devenv.0003", message="当前规格资源不足")
    assert ek == "no_resources" and retry is True

    ek, retry, _ = cannlab_core.classify_cannlab_error(message="unschedulable: no available NPU node")
    assert ek == "no_resources" and retry is True

    ek, retry, _ = cannlab_core.classify_cannlab_error(env_error_code="devenv.0002", message="pull image failed")
    assert ek == "runtime_exception" and retry is False

    ek, retry, _ = cannlab_core.classify_cannlab_error(error_code="authentication_required", message="尚未登录")
    assert ek == "auth_error" and retry is False

    ek, retry, _ = cannlab_core.classify_cannlab_error(message="卡时不足，请充值")
    assert ek == "quota_exhausted" and retry is False


@pytest.mark.parametrize("message", [
    "HTTP 423", "HTTP 429", "HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504", "Too Many Requests",
    "Bad Gateway", "Service Unavailable", "Gateway Timeout",
])
def test_transient_api_errors_are_retryable(message):
    assert cannlab_core.classify_cannlab_error(message=f"CANNLab API 返回 {message}") == (
        "transient_api", True, "云端接口短暂繁忙，自动重试中",
    )


def test_http_423_lock_cools_down_and_keeps_polling(isolated_env, monkeypatch, poll_clock):
    cannlab_service.add_account(account_id="acct-1")
    starts = []

    def run(account, args, *, timeout):
        starts.append(poll_clock.monotonic())
        if len(starts) <= 2:
            error = "CANNLab API 返回 HTTP 423"
            kind, retryable, hint = cannlab_core.classify_cannlab_error(message=error)
            return {"ok": False, "error": {"message": error}, "error_kind": kind, "retryable": retryable, "hint": hint}
        if len(starts) == 3:
            error = "CANNLab API 返回 HTTP 400"
            kind, retryable, hint = cannlab_core.classify_cannlab_error(message=error)
            return {"ok": False, "error": {"message": error}, "error_kind": kind, "retryable": retryable, "hint": hint}
        return {"ok": True, "data": {"environment": {"status": 2}}}

    monkeypatch.setattr(cannlab_service, "run_cannlab", run)
    job = cannlab_poll.start_poll("acct-1", "env-1", interval_sec=1, auto_connect=False, background=False)["job"]
    assert job["state"] == "succeeded"
    assert job["attempt"] == 4
    # 1st 423 -> 10s cooldown, 2nd 423 -> 20s cooldown, 3rd 400 -> resets back to 1s
    assert starts == pytest.approx([0, 10, 30, 31])


def test_capacity_http_400_yields_to_auth_and_quota_errors():
    message = "CANNLab API 返回 HTTP 400"
    classify = cannlab_core.classify_cannlab_error
    assert classify(message=message)[:2] == ("no_resources", True)
    assert classify(error_code="authentication_required", message=f"{message} 卡时不足")[:2] == ("auth_error", False)
    assert classify(message=f"{message} 卡时不足", detail="HTTP 503")[:2] == ("quota_exhausted", False)


def test_quota_overview_parsing_and_runtime_usage(isolated_env: dict[str, Path]):
    payload = {
        "data": {
            "score_balance": 320,
            "quotas": [
                {"spec_code": "A2", "label": "Ascend 910B", "total": 100, "used": 92.5, "remaining": 7.5},
                {"spec_code": "CPU", "label": "CPU 32C", "total": 720, "used": 720, "remaining": 0},
            ],
            "providers": [{"provider_name": "cann", "running_instance_count": 1}],
        }
    }
    parsed = cannlab_quota.parse_overview_payload(payload)
    assert parsed["quota_status"] == "ok"
    assert parsed["points"] == 320.0
    assert parsed["items"][0]["type"] == "A2"
    assert parsed["items"][0]["status"] == "low"
    assert parsed["items"][0]["unit_label"] == "卡时"
    assert parsed["items"][1]["type"] == "CPU"
    assert parsed["items"][1]["status"] == "used_up"
    assert parsed["items"][1]["unit_label"] == "核时"

    envs = [
        {"id": "e1", "status": 2, "desc": "ASCEND, 1*NPU 910B3, 32vCPUs, 32GiB"},
        {"id": "e2", "status": 4, "desc": "ARM, 32vCPUs, 64GiB"},
    ]
    usage = cannlab_quota.record_runtime_usage("acct-1", envs)
    assert usage["envs"]["e1"]["npu_count"] == 1
    assert usage["envs"]["e1"]["running_since"] is not None
    assert usage["envs"]["e2"]["running_since"] is None


def test_multi_account_isolation_and_sandbox_deny(isolated_env: dict[str, Path]):
    res1 = cannlab_service.add_account(account_id="acct-a", label="主号A")
    res2 = cannlab_service.add_account(account_id="acct-b", label="副号B")
    assert res1["ok"] and res2["ok"]
    accounts = cannlab_core.load_accounts()
    assert [a["id"] for a in accounts] == ["acct-a", "acct-b"]

    env_a = cannlab_core.cannlab_env_vars(accounts[0])
    env_b = cannlab_core.cannlab_env_vars(accounts[1])
    assert env_a["HOME"] != env_b["HOME"]
    assert Path(env_a["HOME"]).parent == cannlab_core.profiles_dir()

    deny = worker_sandbox.read_deny_paths(home=isolated_env["home"], parhelion=isolated_env["phome"])
    phome = isolated_env["phome"].resolve()
    assert str(phome / "cannlab_accounts.json") in deny["files"]
    assert {str(phome / name) for name in ("cannlab-profiles", "cannlab-logins")} <= set(deny["dirs"])


@pytest.mark.parametrize("bad", ["../escape", "a/b", r"a\b", "", "..", "x..y", "A", "-abc", "a" * 49, "a\n", " é"])
def test_account_paths_reject_invalid_ids(isolated_env, bad):
    for call in (cannlab_core.validate_account_id, cannlab_login.get_login_session_state,
                 cannlab_login._login_callback_path, lambda aid: cannlab_core.account_home_dir({"id": aid}),
                 lambda aid: cannlab_service.add_account(account_id=aid)):
        with pytest.raises(ValueError):
            call(bad)
    assert not cannlab_core.profiles_dir().exists()
    assert not cannlab_core.logins_dir().exists()


def test_account_and_job_id_boundaries(isolated_env):
    valid = "0_a-" * 12
    assert cannlab_core.validate_account_id(valid) == valid
    assert cannlab_service.add_account()["account"]["id"] == "acct-1"
    with pytest.raises(ValueError):
        cannlab_poll.stop_poll("../escape")


@pytest.mark.parametrize("force", [False, True])
def test_polling_start_retries_no_resources_then_connects(isolated_env, monkeypatch, poll_clock, force):
    cannlab_service.add_account(account_id="acct-1", label="号1")
    attempts = {"n": 0}

    def fake_start(account_id: str, env_id: str, *, wait: bool = True):
        assert not wait
        attempts["n"] += 1
        if attempts["n"] < 3:
            return {
                "ok": False,
                "env_id": env_id,
                "error_kind": "no_resources",
                "retryable": True,
                "hint": "当前规格资源不足",
                "error": {"code": "devenv.0003", "message": "当前规格资源不足"},
            }
        return {"ok": True, "env_id": env_id, "status": "RUNNING"}

    def fake_connect(account_id: str, env_id: str, **kwargs):
        assert kwargs["force_npu_bind"] is force
        return {"ok": True, "alias": kwargs.get("alias") or "cl-npu", "local_port": 22023}

    monkeypatch.setattr(cannlab_poll, "start_environment", fake_start)
    monkeypatch.setattr(cannlab_poll, "connect_environment", fake_connect)
    monkeypatch.setattr(cannlab_poll, "_verify_and_lock_card", lambda *_: True)

    out = cannlab_poll.start_poll(
        "acct-1",
        "env-npu-1",
        env_name="DevEnv_NPU",
        interval_sec=1,
        max_attempts=5,
        auto_connect=True,
        alias="npu-cl",
        activate=True,
        force_npu_bind=force,
        background=False,
    )
    assert out["ok"] is True
    assert out["job"]["state"] == "succeeded"
    assert out["job"]["interval_sec"] == 1
    assert out["job"]["attempt"] == 3
    assert out["job"]["connect_result"]["alias"] == "npu-cl"


def test_polling_start_stops_on_auth_error(isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch):
    cannlab_service.add_account(account_id="acct-1", label="号1")

    def fake_start(account_id: str, env_id: str, *, wait: bool = True):
        return {
            "ok": False,
            "env_id": env_id,
            "error_kind": "auth_error",
            "retryable": False,
            "hint": "请重新登录",
            "error": {"code": "authentication_required", "message": "尚未登录"},
        }

    monkeypatch.setattr(cannlab_poll, "start_environment", fake_start)
    out = cannlab_poll.start_poll("acct-1", "env-1", max_attempts=5, background=False)
    assert out["ok"] is False
    assert out["job"]["state"] == "failed"
    assert out["job"]["attempt"] == 1
    assert out["job"]["last_error_kind"] == "auth_error"


def test_one_second_poll_paces_from_attempt_start_without_inspecting_failures(isolated_env, monkeypatch, poll_clock):
    cannlab_service.add_account(account_id="acct-1")
    starts = []

    def run(account, args, *, timeout):
        assert args == ["env", "start", "--wait=false", "env-1"]
        starts.append(poll_clock.monotonic())
        poll_clock.sleep(0.6)
        if len(starts) > 2:
            return {"ok": True, "data": {"environment": {"status": 2}}}
        error = "CANNLab API 返回 HTTP 400" if len(starts) == 1 else "HTTP 429"
        kind, retryable, hint = cannlab_core.classify_cannlab_error(message=error)
        return {"ok": False, "error": {"message": error}, "error_kind": kind, "retryable": retryable, "hint": hint}

    monkeypatch.setattr(cannlab_service, "run_cannlab", run)
    job = cannlab_poll.start_poll("acct-1", "env-1", auto_connect=False, background=False)["job"]
    assert starts == pytest.approx([0, 1, 2])
    assert (job["state"], job["attempt"], job["interval_sec"]) == ("succeeded", 3, 1)


def test_start_environment_still_inspects_errors_by_default(isolated_env, monkeypatch):
    cannlab_service.add_account(account_id="acct-1")
    run = mock.Mock(side_effect=[
        {"ok": False, "error": {"message": "启动失败"}},
        {"ok": True, "data": {"error_code": "devenv.0003"}},
    ])
    monkeypatch.setattr(cannlab_service, "run_cannlab", run)
    result = cannlab_service.start_environment("acct-1", "env-1")
    assert run.call_args.args[1] == ["env", "show", "env-1"]
    assert (result["error_kind"], result["retryable"]) == ("no_resources", True)


def test_running_poll_uses_updated_interval(isolated_env, monkeypatch, poll_clock):
    cannlab_service.add_account(account_id="acct-1")
    starts = []

    def start(*args, **kwargs):
        starts.append(poll_clock.monotonic())
        if len(starts) == 2:
            return {"ok": True, "status": "RUNNING"}
        return {"ok": False, "retryable": True, "error": "暂时无卡"}

    advance = poll_clock.sleep

    def sleep(seconds):
        advance(seconds)
        if poll_clock.monotonic() == 0.2:
            job = cannlab_poll.list_polls()[0]
            path = cannlab_core.polls_dir() / f"{job['id']}.json"
            with cannlab_core.file_lock(path.with_suffix(".lock")):
                job["interval_sec"] = 1
                cannlab_core.atomic_write_json(path, job)

    monkeypatch.setattr(poll_clock, "sleep", sleep)
    monkeypatch.setattr(cannlab_poll, "start_environment", start)
    result = cannlab_poll.start_poll("acct-1", "env-1", interval_sec=15, auto_connect=False, background=False)
    assert result["ok"] and result["job"]["interval_sec"] == 1
    assert starts == pytest.approx([0, 1])


def test_poll_publishes_boot_rollback_and_lock_phases(isolated_env, monkeypatch, poll_clock):
    cannlab_service.add_account(account_id="acct-1")
    snapshots = []
    save = cannlab_poll._save_job
    starts, shows, connects = [], [], []
    statuses = iter([3, 4, 1, 2])

    def record(job):
        if save(job):
            snapshots.append(dict(job))
            return True
        return False

    def start(account_id, env_id, *, wait, inspect_on_error):
        assert not wait and not inspect_on_error
        starts.append(poll_clock.monotonic())
        return {"ok": True, "status": "BOOTING" if len(starts) == 1 else "CREATING"}

    def show(account, args, *, timeout):
        assert args == ["env", "show", "env-1"] and timeout == 10.0
        shows.append(poll_clock.monotonic())
        status = next(statuses)
        return {"ok": True, "data": {"status": status, "error_code": "devenv.0003" if status == 4 else None}}

    def connect(account_id, env_id, **kwargs):
        assert kwargs["cpu_pool"] is True and kwargs["start_if_stopped"] is False
        connects.append(poll_clock.monotonic())
        if len(connects) <= 3:
            return {"ok": False, "error": "sshd unavailable", "detail": {"error_kind": "tunnel_error"}}
        return {"ok": True, "alias": "cpu", "cpu_bound": True}

    verify = mock.Mock(return_value=True)
    monkeypatch.setattr(cannlab_poll, "_save_job", record)
    monkeypatch.setattr(cannlab_poll, "start_environment", start)
    monkeypatch.setattr(cannlab_poll, "run_cannlab", show)
    monkeypatch.setattr(cannlab_poll, "connect_environment", connect)
    monkeypatch.setattr(cannlab_poll, "_verify_and_lock_card", verify)
    result = cannlab_poll.start_poll("acct-1", "env-1", cpu_pool=True, background=False)

    transitions = []
    for job in snapshots:
        phase = (job["phase"], job["attempt"], job["env_status"], job["boot_rollbacks"])
        assert job["phase_message"]
        if not transitions or phase != transitions[-1]:
            transitions.append(phase)
    assert transitions == [
        ("polling", 0, None, 0), ("polling", 1, None, 0), ("booting", 1, "BOOTING", 0),
        ("polling", 1, "STOPPED", 1), ("polling", 2, "STOPPED", 1), ("booting", 2, "CREATING", 1),
        ("connecting", 2, "RUNNING", 1), ("locking", 2, "RUNNING", 1), ("succeeded", 2, "RUNNING", 1),
    ]
    assert any("开机回滚 (STOPPED)" in (job.get("last_error") or "") for job in snapshots)
    assert starts == [0, 2]
    assert shows == [0, 2, 2, 4]
    assert connects == [4, 6, 8, 10]
    verify.assert_called_once_with(mock.ANY, "env-1", "cpu")
    assert result["ok"] and result["job"]["phase_message"] == "已占卡并入池 (cpu)"


def test_cancelling_mid_boot_stays_cancelled_when_show_returns(isolated_env, monkeypatch):
    cannlab_service.add_account(account_id="acct-1")
    monkeypatch.setattr(cannlab_poll, "start_environment", lambda *args, **kwargs: {"ok": True, "status": "BOOTING"})
    connect = mock.Mock()
    monkeypatch.setattr(cannlab_poll, "connect_environment", connect)

    def show(*args, **kwargs):
        job = cannlab_poll.list_polls()[0]
        assert job["phase"] == "booting"
        cannlab_poll.stop_poll(job["id"])
        return {"ok": True, "data": {"status": 2}}

    monkeypatch.setattr(cannlab_poll, "run_cannlab", show)
    job = cannlab_poll.start_poll("acct-1", "env-1", background=False)["job"]
    assert job["state"] == job["phase"] == "cancelled"
    assert job["next_attempt_at"] is None and job["finished_at"]
    connect.assert_not_called()


def test_boot_watch_is_bounded(isolated_env, monkeypatch, poll_clock):
    cannlab_service.add_account(account_id="acct-1")
    monkeypatch.setattr(cannlab_poll, "start_environment", lambda *args, **kwargs: {"ok": True, "status": "BOOTING"})
    show = mock.Mock(return_value={"ok": True, "data": {"status": 3}})
    monkeypatch.setattr(cannlab_poll, "run_cannlab", show)
    job = cannlab_poll.start_poll("acct-1", "env-1", timeout_sec=0, background=False)["job"]
    assert (job["state"], job["phase"], job["last_error_kind"]) == ("failed", "failed", "timeout")
    assert show.call_count == 120
    assert poll_clock.monotonic() == 240


def test_lock_syncs_once_then_reprobes_ssh(monkeypatch, poll_clock):
    probe = mock.Mock(side_effect=[False, False, False, True, True])
    sync = mock.Mock(return_value=True)
    monkeypatch.setattr(cannlab_poll, "_probe_ssh", probe)
    monkeypatch.setattr(cannlab_poll, "sync_account_authorized_keys", sync)

    assert cannlab_poll._verify_and_lock_card({"id": "acct-1"}, "env-1", "npu3")
    assert poll_clock.monotonic() == 3
    assert probe.call_args_list == [mock.call("npu3")] * 4
    assert cannlab_poll._verify_and_lock_card({"id": "acct-1"}, "env-1", "npu3")
    sync.assert_called_once_with({"id": "acct-1"}, "env-1")


def test_poll_reports_failed_ssh_verification(isolated_env, monkeypatch):
    cannlab_service.add_account(account_id="acct-1")
    monkeypatch.setattr(cannlab_poll, "start_environment", lambda *args, **kwargs: {"ok": True})
    monkeypatch.setattr(cannlab_poll, "connect_environment", lambda *args, **kwargs: {"ok": True, "alias": "npu3"})
    monkeypatch.setattr(cannlab_poll, "_verify_and_lock_card", lambda *_: False)
    result = cannlab_poll.start_poll("acct-1", "env-1", background=False)
    job = result["job"]
    assert not result["ok"]
    assert (job["state"], job["phase"], job["env_status"]) == ("failed", "failed", "RUNNING")
    assert job["last_error_kind"] == "ssh_unavailable"
    assert "npu3" in job["phase_message"]


def test_key_sync_appends_missing_public_keys_and_preserves_existing_lines(isolated_env, tmp_path):
    cannlab_service.add_account(account_id="acct-1")
    account = cannlab_core.get_account("acct-1")
    keys = cannlab_core.account_cannlab_dir(account) / "keys"
    keys.mkdir(parents=True, exist_ok=True)
    remote_home = tmp_path / "remote"
    ssh = remote_home / ".ssh"
    ssh.mkdir(parents=True, mode=0o755)
    authorized = ssh / "authorized_keys"
    existing = "ssh-ed25519 AAAA preexisting"
    extra = "ssh-ed25519 BBBB alice's $(echo key comment)"
    authorized.write_text(existing, encoding="utf-8")
    authorized.chmod(0o644)
    (keys / "account-v1-a.pub").write_text(existing + "\n", encoding="utf-8")
    (keys / "account-v1-b.pub").write_text(extra, encoding="utf-8")
    (keys / "account-v1-b").write_text("private-key placeholder", encoding="utf-8")
    (keys / "unrelated.pub").write_text("ssh-ed25519 CCCC unrelated", encoding="utf-8")

    def execute(acct, args, *, timeout):
        assert acct == account and args[:-1] == ["exec", "env-1", "--", "bash", "-lc"]
        subprocess.run(["/bin/bash", "-c", args[-1]], env={**os.environ, "HOME": str(remote_home)}, check=True)
        return {"ok": True}

    runner = mock.Mock(side_effect=execute)
    for count in (1, 2):
        assert cannlab_tunnels.sync_account_authorized_keys(account, "env-1", runner=runner)
        assert runner.call_count == count
        assert authorized.read_text(encoding="utf-8") == f"{existing}\n{extra}\n"
    assert ssh.stat().st_mode & 0o777 == 0o700
    assert authorized.stat().st_mode & 0o777 == 0o600
    assert not cannlab_tunnels.sync_account_authorized_keys(account, "env-1", runner=mock.Mock(side_effect=OSError))


@pytest.mark.parametrize(("spec", "alias", "binding", "expected_alias", "bound"), [
    ({"compute_type": "NPU"}, "npu2", {"activate": True, "pool": True}, "npu2", True),
    ({"npu_count": 1}, "npu2", {"pool": True}, "npu2", True),
    ({"desc": "1*NPU 910B"}, "npu2", {"activate": True}, "npu2", True),
    ({"compute_type": "CPU"}, "", {"set_primary": True}, "cpu", False),
    ({"npu_count": 0}, "cpu2", {"pool": True}, "cpu2", False),
    ({"compute_type": "CPU"}, "npu", {"activate": True, "pool": True}, "cpu", False),
    ({"compute_type": "CPU"}, "cpu", {"set_primary": True, "pool": True, "force_npu_bind": True}, "cpu", True),
])
def test_tunnel_binding_and_control_master(isolated_env, monkeypatch, spec, alias, binding, expected_alias, bound):
    cannlab_service.add_account(account_id="acct-2", port_base=22030)
    acct = cannlab_core.get_account("acct-2")
    kdir = cannlab_core.account_cannlab_dir(acct) / "keys"
    kdir.mkdir(parents=True)
    key_file = kdir / "account-v1-abc123"
    key_file.touch()
    cfg = {"npu_ssh_host": "npu", "npu_ssh_hosts": ["npu", "device-b"]}
    if alias == "npu2":
        cfg["custom_ssh_hosts"] = [{"alias": alias, "hostname": "127.0.0.1", "user": "developer", "port": 22029}]
    ConfigRepository.save(cfg)
    config_path = isolated_env["phome"] / "config.json"
    before = config_path.read_bytes()
    operations = []
    events = []

    def fake_run(account, args, **kwargs):
        if args[:2] == ["env", "show"]:
            return {"ok": True, "data": {"id": "env-2", "status": 2, **spec}}
        if args[:2] == ["operation", "list"]:
            return {"ok": True, "data": {"operations": operations}}
        if args[0] == "port-forward":
            operations.append({"id": "op-123", "kind": "port-forward", "environment_selector": "env-2", "command": args})
            return {"ok": True, "data": {"operation": {"id": "op-123"}}}
        assert args == ["operation", "cancel", "op-123"]
        events.append("cancel")
        return {"ok": True}

    def flush(host):
        port_line = next(line.strip() for line in (isolated_env["home"] / ".ssh/config").read_text().splitlines()
                         if line.strip().startswith("Port "))
        events.append((host, port_line))
        return False  # A missing master is normal.

    monkeypatch.setattr(cannlab_service, "run_cannlab", fake_run)
    monkeypatch.setattr(cannlab_service, "_is_port_free", lambda port: port == 22030)
    monkeypatch.setattr(cannlab_tunnels, "flush_ssh_control_master", flush)
    monkeypatch.setattr(cannlab_tunnels.time, "sleep", lambda _: None)
    has_old_block = alias == expected_alias
    if has_old_block:
        upsert_ssh_config_block({"alias": expected_alias, "hostname": "127.0.0.1", "port": 22029})
    res = cannlab_service.connect_environment("acct-2", "env-2", alias=alias, **binding)
    assert res["ok"] and res["npu_bound"] is bound
    assert res["compute_type"] == ("CPU" if expected_alias.startswith("cpu") else "NPU")
    assert res["alias"] == expected_alias
    assert res["local_port"] == 22030
    if bound:
        assert expected_alias in res["pool"]
        assert res["active_host"] == (expected_alias if binding.get("activate") or binding.get("set_primary") else "npu")
    elif binding == {"pool": True}:
        assert res["cpu_bound"] and expected_alias in res["cpu_pool"] and "warning" not in res
    else:
        assert "--force-npu-bind" in res["warning"]
        assert config_path.read_bytes() == before

    cfg_txt = (isolated_env["home"] / ".ssh" / "config").read_text(encoding="utf-8")
    assert f"Host {expected_alias}\n" in cfg_txt
    assert "HostName 127.0.0.1" in cfg_txt
    assert "Port 22030" in cfg_txt
    assert "IdentitiesOnly yes" in cfg_txt
    assert "StrictHostKeyChecking accept-new" in cfg_txt
    assert (isolated_env["home"] / ".ssh" / "cannlab_key_acct-2").resolve() == key_file.resolve()

    flushed = (expected_alias, "Port 22030")
    expected = [(expected_alias, "Port 22029")] if has_old_block else []
    assert events == [*expected, flushed]
    assert cannlab_service.disconnect_environment("acct-2", "env-2")["cancelled"] == ["op-123"]
    assert events[-2:] == ["cancel", flushed]


@pytest.mark.parametrize("outcome,success", [(0, True), (1, False), (OSError(), False),
                                            (subprocess.TimeoutExpired("ssh", 2), False)])
def test_flush_ssh_control_master_is_bounded(outcome, success):
    with mock.patch.object(subprocess, "run") as run:
        if isinstance(outcome, Exception):
            run.side_effect = outcome
        else:
            run.return_value.returncode = outcome
        assert cannlab_tunnels.flush_ssh_control_master("cpu2") is success
        args, kwargs = run.call_args
        assert args[0] == ["ssh", "-O", "exit", "-o", "ControlPath=/tmp/opsb-ssh-%C", "-o", "BatchMode=yes", "--", "cpu2"]
        assert kwargs["timeout"] == 2.0 and kwargs["stdin"] == subprocess.DEVNULL


@pytest.mark.parametrize("subcommand", [["connect"], ["poll", "start"], ["env", "start", "--poll"]])
def test_force_npu_bind_cli(subcommand):
    args = ["cannlab", *subcommand, "env-1", "--account", "acct-1"]
    parser = build_parser()
    assert parser.parse_args(args).force_npu_bind is False
    assert parser.parse_args([*args, "--force-npu-bind"]).force_npu_bind is True

@pytest.mark.parametrize("connected", [True, False])
def test_background_poll_preserves_early_connection_result(isolated_env, monkeypatch, connected):
    cannlab_service.add_account(account_id="acct-1")
    monkeypatch.setattr(cannlab_poll, "start_environment", lambda *a, **kw: {"ok": True})
    result = {"ok": True, "alias": "cpu"} if connected else {"ok": False, "error": "tunnel unavailable"}
    monkeypatch.setattr(cannlab_poll, "connect_environment", lambda *a, **kw: result)
    monkeypatch.setattr(cannlab_poll, "_verify_and_lock_card", lambda *_: True)

    def spawn(cmd, **kwargs):
        cannlab_poll.run_poll_loop(cmd[-1])
        return mock.Mock(pid=123)

    monkeypatch.setattr(cannlab_poll.subprocess, "Popen", spawn)
    job = cannlab_poll.start_poll("acct-1", "env-1")["job"]
    assert job == cannlab_poll.list_polls()[0]
    assert job["state"] == ("succeeded" if connected else "failed")
    assert job["connect_result"] == result
    assert cannlab_poll.stop_poll(job["id"])["job"] == job

@pytest.mark.parametrize("flags", [["--stdin"], ["--token", "test-only"]])
def test_web_token_input(flags, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("test-only\n"))
    with mock.patch.object(cannlab_service, "set_web_token", return_value={"ok": True}) as save:
        args = build_parser().parse_args(["cannlab", "account", "web-token", "acct-1", *flags, "--json"])
        assert args.func(args) == 0
        save.assert_called_once_with("acct-1", "test-only")
    assert "test-only" not in capsys.readouterr().out

def test_cli_cannlab_account_and_status(tmp_path: Path):
    cli = Path(__file__).resolve().parents[1] / "opsb"
    env = {
        **os.environ,
        "HOME": str(tmp_path / "home"),
        "PARHELION_HOME": str(tmp_path / "phome"),
        "PARHELION_DISABLE_DAEMON_PROXY": "1",
    }
    env.pop("PYTHONPATH", None)
    (tmp_path / "home").mkdir()
    r1 = subprocess.run([sys.executable, str(cli), "cannlab", "account", "add", "--id", "u2", "--label", "二号", "--json"], env=env, capture_output=True, text=True, timeout=30)
    assert r1.returncode == 0
    d1 = json.loads(r1.stdout)
    assert d1["ok"] and d1["account"]["id"] == "u2"

    r2 = subprocess.run([sys.executable, str(cli), "cannlab", "status", "--no-quota", "--json"], env=env, capture_output=True, text=True, timeout=30)
    assert r2.returncode == 0
    d2 = json.loads(r2.stdout)
    assert d2["ok"] and any(a["id"] == "u2" for a in d2["accounts"])

def test_normalize_web_token_variants():
    assert cannlab_quota.normalize_web_token("  eyJabc.def  ") == "eyJabc.def"
    assert cannlab_quota.normalize_web_token("Bearer eyJabc.def") == "eyJabc.def"
    assert cannlab_quota.normalize_web_token('GITCODE_ACCESS_TOKEN=eyJabc.def; Path=/') == "eyJabc.def"
    assert cannlab_quota.normalize_web_token('"eyJabc.def"') == "eyJabc.def"

def test_default_alias_sequential_naming():
    npu_env = {"compute_type": "NPU", "name": "DevEnvC_Z0PSG"}
    cpu_env = {"compute_type": "CPU", "name": "DevEnvC_FYgiD"}
    assert cannlab_tunnels.default_alias({"id": "a1"}, npu_env, used=set()) == "npu"
    assert cannlab_tunnels.default_alias({"id": "a1"}, npu_env, used={"npu"}) == "npu2"
    assert cannlab_tunnels.default_alias({"id": "a1"}, npu_env, used={"npu", "npu2"}) == "npu3"
    assert cannlab_tunnels.default_alias({"id": "a1"}, cpu_env, used=set()) == "cpu"
    assert cannlab_tunnels.default_alias({"id": "a1"}, cpu_env, used={"cpu"}) == "cpu2"
    assert cannlab_tunnels.default_alias({"id": "a1"}, cpu_env, used={"cpu", "cpu2"}) == "cpu3"
