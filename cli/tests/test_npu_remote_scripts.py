"""Remote NPU ticket scripts must survive ssh's argument joining.

ssh concatenates the remote command words into one shell command line, so a multi-line
``python3 -c <script>`` is re-split by the remote shell and python only sees ``import``.
These tests replay that joining through a local ``sh -c`` and run the real scripts.
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time

from opsb_core.daemon.npu_stream import PROBE_VERSION_MARKER
from opsb_core.services import npu_service

_REAL_RUN = subprocess.run


def _fake_ssh(calls: list[list[str]]):
    def run(argv, **kw):
        assert argv[0] == "ssh"
        calls.append(list(argv))
        remote = list(argv[len(npu_service.SSH_CONTROL_OPTS) + 2:])
        if remote and remote[0] == "python3":
            remote[0] = sys.executable
        # what sshd does: one command line handed to the login shell
        return _REAL_RUN(["sh", "-c", " ".join(remote)], input=kw.get("input"),
                         capture_output=True, text=True, timeout=kw.get("timeout", 6.0))
    return run


def test_deployed_probes_run_without_the_cli_package(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPSB_DEVICE_ISOLATED", "1")  # Force the CLI fallback without a driver library.
    monkeypatch.delenv("PYTHONPATH", raising=False)
    tools = tmp_path / "bin"
    tools.mkdir()
    smi = tools / "npu-smi"
    smi.write_text(
        '#!/bin/sh\n'
        'printf "%s\\n" "$*" >> "$HOME/smi-calls"\n'
        'if [ "$#" -eq 1 ]; then\n'
        "cat <<'INFO'\n"
        "npu-smi 25.5.0\n"
        "| 7 AccelX | OK | 93.4 42 0 / 0 |\n"
        "| 0 | 0000:08:00.0 | 10 0 / 0 1500 / 65536 |\n"
        "| NPU Chip | Process id | Process name | Memory (MiB) |\n"
        "| 7 0 | 4242 | python3 | 128 |\n"
        "INFO\n"
        'elif [ "$5" = 7 ]; then\n'
        'printf "Aivector Usage Rate: 45\\nAicore Usage Rate: 16\\n"\n'
        "fi\n",
        encoding="utf-8",
    )
    smi.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(npu_service.subprocess, "run", _fake_ssh([]))
    installed = npu_service.deploy_probe("npu-test")

    assert installed["ok"], installed
    assert installed["installed_paths"] == ["~/.opsb/npu_probe.py", "~/.opsb/npu_stream_probe.py"]
    deployed = tmp_path / ".opsb"
    assert PROBE_VERSION_MARKER in (deployed / "npu_stream_probe.py").read_text().splitlines()[1]
    stream = installed["probe"]
    assert isinstance(stream["tasks"], list) and isinstance(stream["die_locks"], list)
    assert stream["probe_backend"] == "npu-smi"
    assert stream["primary_npu"]["npu_id"] == 7
    assert stream["primary_npu"]["aivector_pct"] == 45
    calls = tmp_path / "smi-calls"
    assert "info -t usages -i 5" in calls.read_text().splitlines()
    hint = deployed / "npu_id_hint"
    assert not hint.exists()
    hint.write_text("6", encoding="utf-8")
    _REAL_RUN([sys.executable, str(deployed / "npu_stream_probe.py"), "--once"],
              cwd=tmp_path, capture_output=True, text=True, timeout=8, check=True)
    assert "info -t usages -i 6" in calls.read_text().splitlines()
    assert hint.read_text() == "6"

    # The pre-stream fallback was a standalone file. Keep that upgrade path exercised.
    (deployed / "npu_stream_probe.py").unlink()
    legacy = _REAL_RUN([sys.executable, str(deployed / "npu_probe.py")],
                       cwd=tmp_path, capture_output=True, text=True, timeout=8, check=True)
    snapshot = json.loads(legacy.stdout)
    assert isinstance(snapshot["tasks"], list) and isinstance(snapshot["die_locks"], list)
    assert "probe_backend" not in snapshot and "cpu_sim_slots_active" not in snapshot
    assert "cpu_sim_slots_active" in stream
    assert snapshot["smi_version"] == stream["smi_version"] == "25.5.0"
    assert snapshot["primary_npu"] == stream["primary_npu"]
    assert snapshot["npu_processes"] == stream["npu_processes"]
    assert hint.read_text() == "7"

    # A fresh host uses the same one-shot source through SSH stdin, with no probe files.
    (deployed / "npu_probe.py").unlink()
    monkeypatch.setattr(npu_service, "read_mac_npu_waiters", lambda: [])
    inline = npu_service.poll_npu_telemetry("npu-test")
    assert inline["online"] and inline["primary_npu"] == snapshot["primary_npu"]
    assert inline["npu_processes"] == snapshot["npu_processes"]
    assert "probe_backend" not in inline


def test_cancel_kills_the_task_through_a_joined_command_line(monkeypatch):
    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        calls: list[list[str]] = []
        monkeypatch.setattr(npu_service.subprocess, "run", _fake_ssh(calls))
        res = npu_service.cancel_npu_task("npu-test", proc.pid)
        assert res == {"ok": True, "pid": proc.pid}, res
        deadline = time.monotonic() + 5
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        assert proc.returncode == -signal.SIGTERM
        assert "-c" not in calls[0]
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)


def test_boost_script_is_sent_on_stdin_and_compiles(monkeypatch):
    seen: dict = {}

    def run(argv, **kw):
        seen["argv"] = argv
        seen["input"] = kw.get("input")
        return subprocess.CompletedProcess(argv, 0, '{"ok": true}', "")

    monkeypatch.setattr(npu_service.subprocess, "run", run)
    res = npu_service.boost_npu_ticket("npu-test", 4242, "Prob", "abc1234")
    assert res["ok"] is True
    assert seen["argv"][-2:] == ["python3", "-"]
    compile(seen["input"], "<boost>", "exec")
    assert "4242" in seen["input"]
