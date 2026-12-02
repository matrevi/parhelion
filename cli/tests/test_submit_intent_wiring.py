"""4.3 P23 wiring: the `intent` argument reaches the gate, the bridge and the tool table."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
from opsb_core.mcp import list_tool_schemas  # noqa: E402
from opsb_core.mcp import handlers_bench  # noqa: E402


def test_submit_gate_schema_carries_the_intent_enum() -> None:
    schemas = {t["name"]: t for t in list_tool_schemas(role="worker")}
    gate = schemas["submit_gate"]
    intent = gate["inputSchema"]["properties"]["intent"]
    assert intent == {"type": "string", "enum": ["exploit", "probe", "restore"]}
    assert "force" in gate["inputSchema"]["properties"]  # the 4.2.1 bypass stays declared
    assert gate["inputSchema"]["required"] == ["problem"]


def test_submit_gate_passes_the_intent_to_the_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []

    def fake_bridge(workspace, action, options, **kwargs):
        seen.append([action, *options])
        return {"stages": [{"stage": "SAFETY", "passed": True, "code": "PASS", "reason": "ok", "metrics": {}},
                           {"stage": "NOISE_FLOOR", "passed": True, "code": "PROBE_INTENT", "reason": "probe",
                            "metrics": {"next_step": "roll back with x"}},
                           {"stage": "CIRCUIT_BREAKER", "passed": True, "code": "CIRCUIT_CLOSED", "reason": "ok",
                            "metrics": {}},
                           {"stage": "QUOTA_RESERVE", "passed": True, "code": "QUOTA_OK", "reason": "ok",
                            "metrics": {}}],
                "approved": True, "status_tag": "PROBE", "priority_score": 1.0,
                "intent": "probe", "requested_intent": "probe", "intent_code": "PROBE_INTENT",
                "intent_reason": "probe", "undo": {"kind": "best_board_keeps_its_score"},
                "estimate": {"estimated_score": 51.0, "current_score": 50.0, "delta_expected": 1.0,
                             "detail": "", "estimation_method": "case_bench_paired"}}

    monkeypatch.setattr(handlers_bench, "invoke_bridge", fake_bridge)
    monkeypatch.setattr(handlers_bench, "_problem_commit", lambda ws, problem, sha: ("Op", "a" * 40))
    result = handlers_bench.tool_submit_gate(
        {"problem": "Op", "sha": "HEAD", "intent": "probe", "enqueue": False}, tmp_path)
    assert seen[0][0] == "evaluate"
    assert seen[0][-2:] == ["--intent", "probe"]
    assert result["intent"] == "probe"
    assert result["next_step"] == "roll back with x"
    assert result["badge"] == "PROBE"


def test_an_unknown_intent_is_rejected_before_the_gate(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="intent must be one of"):
        handlers_bench.tool_submit_gate(
            {"problem": "Op", "sha": "HEAD", "intent": "yolo"}, tmp_path)


def test_opsb_submit_parser_accepts_the_intent() -> None:
    from opsb_core.cli_app import build_parser

    parser = build_parser()
    args = parser.parse_args(["submit", "Op", "abc1234", "--intent", "restore"])
    assert args.intent == "restore"
    assert parser.parse_args(["submit", "Op"]).intent == "exploit"
    with pytest.raises(SystemExit):
        parser.parse_args(["submit", "Op", "--intent", "yolo"])


def test_gate_switches_expose_every_p23_switch() -> None:
    from scheduler.gate import GATE_SWITCHES, GateConfig

    for name in ("submit_intents", "opening_until_first_score", "opening_max_probes",
                 "probe_per_window", "probe_window_hours", "probe_min_prob"):
        assert name in GATE_SWITCHES
        assert hasattr(GateConfig(), name)
    config = GateConfig()
    assert config.set_switch("probe_per_window=4") == ("probe_per_window", 4)
    assert isinstance(config.probe_per_window, int)  # an int switch stays an int
    assert config.set_switch("probe_window_hours=24") == ("probe_window_hours", 24.0)


def test_queue_config_persists_only_an_accepted_submit_mode(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "opsb.workspace.json").write_text('{"problems":[]}')
    home = tmp_path / "home"
    home.mkdir()
    config = home / "config.json"
    config.write_text('{"scheduler":{"submit_mode":"stats_gate"}}')
    env = {**os.environ, "PARHELION_HOME": str(home), "OPSB_DISABLE_BOARD_REFRESH": "1"}
    cmd = [
        sys.executable, str(CLI_DIR / "opsb"), "queue", "config",
        "--workspace", str(workspace), "--submit-mode", "reviewer_gate",
    ]
    rejected = subprocess.run(
        [*cmd, "--gate", "unknown_switch=1"], cwd=workspace, env=env, capture_output=True, text=True,
    )
    assert rejected.returncode == 2
    assert "gate switch rejected" in rejected.stderr
    assert json.loads(config.read_text())["scheduler"]["submit_mode"] == "stats_gate"

    accepted = subprocess.check_output(cmd, cwd=workspace, env=env, text=True)
    assert json.loads(accepted)["scheduler"]["submit_mode"] == "reviewer_gate"
    assert json.loads(config.read_text())["scheduler"]["submit_mode"] == "reviewer_gate"


def test_opsb_submit_writes_the_intent_into_the_queue_row(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`opsb submit --intent probe` asks the bridge for the same judgement and queues the intent."""
    import argparse

    from opsb_core.commands import queue_cmd
    from scheduler.tests.test_submit_intents import _make_workspace, _pass_row, BASE

    ws, title, sha = _make_workspace(tmp_path, receipts=[_pass_row(BASE, 55.0, when="2026-11-20T00:00:00Z")])
    seen: list[list[str]] = []

    def fake_bridge(workspace, action, options, **kwargs):
        seen.append([action, *options])
        if action == "status":
            return {}
        return {"approved": True, "status_tag": "PROBE", "estimated_score": 51.0, "current_score": 50.0,
                "delta_expected": 1.0, "estimate": {"estimated_score": 51.0, "detail": "",
                                                    "exploration_eligible": True},
                "stages": [{"stage": "SAFETY", "passed": True, "code": "PASS", "reason": "ok", "metrics": {}},
                           {"stage": "NOISE_FLOOR", "passed": True, "code": "PROBE_INTENT", "reason": "p",
                            "metrics": {}},
                           {"stage": "CIRCUIT_BREAKER", "passed": True, "code": "CIRCUIT_CLOSED", "reason": "ok",
                            "metrics": {}},
                           {"stage": "QUOTA_RESERVE", "passed": True, "code": "QUOTA_OK", "reason": "ok",
                            "metrics": {}}]}

    monkeypatch.setattr(queue_cmd, "invoke_bridge", fake_bridge)
    args = argparse.Namespace(problem=title, sha=sha, note="speculative", intent="probe",
                              workspace=str(ws), json=True, force=False, now=False)
    assert queue_cmd.run_submit(args) == 0
    evaluate = [call for call in seen if call[0] == "evaluate"]
    assert evaluate and evaluate[0][-2:] == ["--intent", "probe"]
    row = json.loads((ws / "results" / "submit-queue.jsonl").read_text().splitlines()[-1])
    assert row["intent"] == "probe"
    assert row["sha"] == sha


def test_invoke_bridge_default_timeout_and_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess
    from opsb_core import ipc_bridge

    seen_timeouts: list[float] = []

    def fake_run(cmd, **kwargs):
        seen_timeouts.append(kwargs["timeout"])
        return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}\n', stderr="")

    monkeypatch.setattr(ipc_bridge.subprocess, "run", fake_run)
    monkeypatch.delenv("PARHELION_BRIDGE_TIMEOUT_SEC", raising=False)
    assert ipc_bridge.invoke_bridge(tmp_path, "status") == {"ok": True}
    assert seen_timeouts[-1] == 30.0

    monkeypatch.setenv("PARHELION_BRIDGE_TIMEOUT_SEC", "45.5")
    assert ipc_bridge.invoke_bridge(tmp_path, "status") == {"ok": True}
    assert seen_timeouts[-1] == 45.5

    monkeypatch.setenv("PARHELION_BRIDGE_TIMEOUT_SEC", "not-a-number")
    assert ipc_bridge.invoke_bridge(tmp_path, "status") == {"ok": True}
    assert seen_timeouts[-1] == 30.0


def test_invoke_bridge_logs_timeout_and_nonzero_exit_to_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import subprocess
    from opsb_core import ipc_bridge

    monkeypatch.delenv("PARHELION_BRIDGE_TIMEOUT_SEC", raising=False)

    def raise_timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(ipc_bridge.subprocess, "run", raise_timeout)
    assert ipc_bridge.invoke_bridge(tmp_path, "status") is None
    err = capsys.readouterr().err
    assert "[ipc_bridge] status timed out after 30s" in err

    def return_error(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 2, stdout="", stderr="first line\nfatal bridge error\n")

    monkeypatch.setattr(ipc_bridge.subprocess, "run", return_error)
    assert ipc_bridge.invoke_bridge(tmp_path, "drain") is None
    err = capsys.readouterr().err
    assert "[ipc_bridge] drain exited 2: fatal bridge error" in err


def test_opsb_cli_and_config_expose_scheduler_without_pythonpath(tmp_path: Path) -> None:
    import os
    import subprocess

    repo_root = CLI_DIR.parent
    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    clean_env["PARHELION_HOME"] = str(tmp_path / "home")
    clean_env["OPSB_VENV_BOOTSTRAPPED"] = "1"

    # 1. `cli/opsb mcp call submit_gate` reaches `scheduler.submit_intent` cleanly.
    proc = subprocess.run(
        [
            sys.executable,
            str(CLI_DIR / "opsb"),
            "mcp",
            "call",
            "submit_gate",
            "--workspace",
            str(tmp_path),
            "--args-json",
            json.dumps({"problem": "Op", "intent": "yolo"}),
        ],
        cwd=str(tmp_path),
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    combined = proc.stdout + "\n" + proc.stderr
    assert "No module named 'scheduler'" not in combined
    assert "intent must be one of" in combined

    # 2. Direct import of `opsb_core.config` with only `cli/` on sys.path also exposes `scheduler`.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                f"import sys; sys.path.insert(0, {str(CLI_DIR)!r}); "
                "import opsb_core.config; "
                "from scheduler.submit_intent import normalize_intent; "
                "print(normalize_intent('probe'))"
            ),
        ],
        cwd=str(tmp_path),
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == "probe"
    assert (repo_root / "scheduler").is_dir()
