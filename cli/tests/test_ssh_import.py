"""Tests for one-click SSH command import (Huawei Cloud ModelArts & external servers)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from opsb_core.services import ssh_service


@pytest.fixture
def isolated_ssh_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    (home / "Downloads").mkdir(parents=True)
    (home / ".ssh").mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "phome"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    return home


def test_parse_huaweicloud_ssh_command_with_trailing_port():
    cmd = "ssh -o StrictHostKeyChecking=no -i KeyPair-demo.pem ma-user@dev-modelarts-demo.huaweicloud.com -p 30001"
    parsed = ssh_service.parse_ssh_command(cmd)
    assert parsed == {
        "hostname": "dev-modelarts-demo.huaweicloud.com",
        "port": 30001,
        "user": "ma-user",
        "identity_file": "KeyPair-demo.pem",
        "strict_host_key_checking": "no",
        "provider": "huaweicloud",
    }


def test_parse_ssh_command_variants():
    assert ssh_service.parse_ssh_command("$ ssh -l root -p2222 -i ~/.ssh/id_ed25519 10.0.0.5") == {
        "hostname": "10.0.0.5",
        "port": 2222,
        "user": "root",
        "identity_file": "~/.ssh/id_ed25519",
        "strict_host_key_checking": "accept-new",
        "provider": "external",
    }
    assert ssh_service.parse_ssh_command("ssh://developer@1.2.3.4:22022")["port"] == 22022
    with pytest.raises(ValueError):
        ssh_service.parse_ssh_command("ssh -p notaport user@host")
    with pytest.raises(ValueError):
        ssh_service.parse_ssh_command("")


def test_resolve_and_install_key_from_downloads_chmods_0600(isolated_ssh_home: Path):
    pem = isolated_ssh_home / "Downloads" / "KeyPair-demo.pem"
    pem.write_text("-----BEGIN PRIVATE KEY-----\ntest\n-----END PRIVATE KEY-----\n", encoding="utf-8")
    os.chmod(pem, 0o644)

    portable, installed_from = ssh_service.resolve_and_install_identity_file("KeyPair-demo.pem")
    assert portable == "~/.ssh/KeyPair-demo.pem"
    assert installed_from == str(pem.resolve())
    installed = isolated_ssh_home / ".ssh" / "KeyPair-demo.pem"
    assert installed.is_file()
    assert stat.S_IMODE(installed.stat().st_mode) == 0o600

    # Re-importing the exact same key stays idempotent and keeps the same filename
    portable2, installed_from2 = ssh_service.resolve_and_install_identity_file("KeyPair-demo.pem")
    assert portable2 == "~/.ssh/KeyPair-demo.pem"
    assert installed_from2 is None


def test_import_ssh_command_writes_config_and_pool(isolated_ssh_home: Path):
    pem = isolated_ssh_home / "Downloads" / "KeyPair-demo.pem"
    pem.write_text("dummy-key-material\n", encoding="utf-8")
    os.chmod(pem, 0o644)

    cfg: dict = {"npu_ssh_host": "npu", "npu_ssh_hosts": [], "cpu_ssh_hosts": [], "custom_ssh_hosts": []}
    cmd = "ssh -o StrictHostKeyChecking=no -i KeyPair-demo.pem ma-user@dev-modelarts-demo.huaweicloud.com -p 30001"
    res = ssh_service.import_ssh_command(cmd, cfg, activate=True)
    assert res["ok"] is True
    assert res["alias"] == "hw-npu"
    assert res["active_host"] == "hw-npu"
    assert "hw-npu" in res["pool"]
    assert res["saved"]["identity_file"] == "~/.ssh/KeyPair-demo.pem"

    ssh_cfg = (isolated_ssh_home / ".ssh" / "config").read_text(encoding="utf-8")
    assert "Host hw-npu" in ssh_cfg
    assert "HostName dev-modelarts-demo.huaweicloud.com" in ssh_cfg
    assert "Port 30001" in ssh_cfg
    assert "User ma-user" in ssh_cfg
    assert "IdentityFile ~/.ssh/KeyPair-demo.pem" in ssh_cfg
    assert "StrictHostKeyChecking no" in ssh_cfg
    assert "ServerAliveInterval 30" in ssh_cfg

    # Importing the same host again reuses hw-npu instead of creating hw-npu2
    res2 = ssh_service.import_ssh_command(cmd, cfg)
    assert res2["alias"] == "hw-npu"

    # Importing a second Huawei Cloud server gets hw-npu2
    cmd2 = "ssh -o StrictHostKeyChecking=no -i KeyPair-demo.pem ma-user@dev-modelarts-demo.huaweicloud.com -p 30002"
    res3 = ssh_service.import_ssh_command(cmd2, cfg)
    assert res3["alias"] == "hw-npu2"


def test_cli_ssh_import_stdin_roundtrip(tmp_path: Path):
    home = tmp_path / "home"
    (home / "Downloads").mkdir(parents=True)
    pem = home / "Downloads" / "KeyPair-demo.pem"
    pem.write_text("dummy-key\n", encoding="utf-8")
    os.chmod(pem, 0o644)

    env = {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "PARHELION_HOME": str(tmp_path / "phome"),
    }
    opsb = str(CLI_DIR / "opsb")
    cmd = "ssh -o StrictHostKeyChecking=no -i KeyPair-demo.pem ma-user@dev-modelarts-demo.huaweicloud.com -p 30001"
    proc = subprocess.run(
        [sys.executable, opsb, "ssh", "import", "--stdin", "--activate", "--json"],
        input=cmd,
        capture_output=True,
        text=True,
        env=env,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["ok"] is True
    assert out["alias"] == "hw-npu"
    assert out["active_host"] == "hw-npu"
    assert out["saved"]["port"] == 30001
    assert out["saved"]["user"] == "ma-user"
    assert out["saved"]["identity_file"] == "~/.ssh/KeyPair-demo.pem"
