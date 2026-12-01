"""Tests for multi-account CANNLab orchestration, quota parsing, polling start, and sandbox isolation."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from opsb_core import worker_sandbox
from opsb_core.config import ConfigRepository
from opsb_core.services import cannlab_core, cannlab_poll, cannlab_quota, cannlab_service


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
    assert any(p.endswith("cannlab_accounts.json") for p in deny["files"])
    assert any(p.endswith("cannlab-profiles") for p in deny["dirs"])


def test_polling_start_retries_no_resources_then_connects(isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch):
    cannlab_service.add_account(account_id="acct-1", label="号1")
    attempts = {"n": 0}

    def fake_start(account_id: str, env_id: str, *, wait: bool = True):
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
        return {"ok": True, "alias": kwargs.get("alias") or "cl-npu", "local_port": 22023}

    monkeypatch.setattr(cannlab_poll, "start_environment", fake_start)
    monkeypatch.setattr(cannlab_poll, "connect_environment", fake_connect)
    monkeypatch.setattr(cannlab_poll.time, "sleep", lambda _: None)

    out = cannlab_poll.start_poll(
        "acct-1",
        "env-npu-1",
        env_name="DevEnv_NPU",
        interval_sec=5,
        max_attempts=5,
        auto_connect=True,
        alias="npu-cl",
        activate=True,
        background=False,
    )
    assert out["ok"] is True
    assert out["job"]["state"] == "succeeded"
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


def test_connect_environment_writes_ssh_block_and_updates_pool(isolated_env: dict[str, Path], monkeypatch: pytest.MonkeyPatch):
    cannlab_service.add_account(account_id="acct-2", label="号2", port_base=22030)
    acct = cannlab_core.get_account("acct-2")
    assert acct is not None
    kdir = cannlab_core.account_cannlab_dir(acct) / "keys"
    kdir.mkdir(parents=True)
    key_file = kdir / "account-v1-abc123"
    key_file.write_text("PRIVATE_KEY_PLACEHOLDER", encoding="utf-8")

    def fake_run(account, args, **kwargs):
        if args[:2] == ["env", "show"]:
            return {"ok": True, "data": {"id": "env-2", "name": "DevEnvC_ABCDE", "status": 2, "username": "developer", "compute_type": "NPU"}}
        if args[:2] == ["operation", "list"]:
            return {"ok": True, "data": {"operations": []}}
        if args[0] == "port-forward":
            return {"ok": True, "data": {"operation": {"id": "op-123"}}}
        return {"ok": True, "data": {}}

    monkeypatch.setattr(cannlab_service, "run_cannlab", fake_run)
    monkeypatch.setattr(cannlab_service, "_is_port_free", lambda port: port == 22030)

    res = cannlab_service.connect_environment("acct-2", "env-2", alias="npu2", activate=True, pool=True)
    assert res["ok"] is True
    assert res["alias"] == "npu2"
    assert res["local_port"] == 22030
    assert res["active_host"] == "npu2"

    cfg_txt = (isolated_env["home"] / ".ssh" / "config").read_text(encoding="utf-8")
    assert "Host npu2" in cfg_txt
    assert "HostName 127.0.0.1" in cfg_txt
    assert "Port 22030" in cfg_txt
    assert "IdentitiesOnly yes" in cfg_txt
    assert "StrictHostKeyChecking accept-new" in cfg_txt
    assert (isolated_env["home"] / ".ssh" / "cannlab_key_acct-2").resolve() == key_file.resolve()

    loaded = ConfigRepository.load()
    assert loaded["npu_ssh_host"] == "npu2"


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
