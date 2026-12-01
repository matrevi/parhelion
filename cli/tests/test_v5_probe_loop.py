"""Tests for WP2 (Parhelion v5.0): fast probe level, inline wait_sec, advisory near-dup, probe_safety."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from unittest import mock

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from opsb_core.ledger import retest, store  # noqa: E402
from opsb_core.mcp import call_tool, handlers_bench  # noqa: E402
from opsb_core.services import test_runs  # noqa: E402

DIGEST = {
    "level": "standard", "suite_version": 1, "formal": True,
    "summary": {"total": 2, "passed": 2, "counts": {"PASS": 2}},
    "failures": [],
    "timing": {"eligible": True, "source": "event_warm", "warmup": 1, "repeats": 3,
               "cases": {"01": {"min_us": 8.4, "median_us": 8.6, "cold_us": 210.0}}},
    "public": None,
    "baseline": None,
    "hint": "",
}

FAKE_OPSB = textwrap.dedent('''\
    #!{python}
    import json, os, sys, time
    from pathlib import Path
    ctl = Path(os.environ["FAKE_OPSB_DIR"])
    argv = sys.argv[1:]
    run_id = "run-%d-%d" % (os.getpid(), int(time.time() * 1000) % 10000)
    run_dir = ctl / "bench-runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    with (ctl / "invocations.jsonl").open("a") as fh:
        fh.write(json.dumps({{"argv": argv, "pid": os.getpid()}}) + "\\n")
    level = argv[argv.index("--level") + 1] if "--level" in argv else "standard"
    print("OPSB_RUN_STARTED " + json.dumps({{"run_id": run_id, "dir": str(run_dir), "level": level, "selected": 2}}), flush=True)
    with (run_dir / "events.jsonl").open("w") as ev:
        ev.write(json.dumps({{"event": "launch", "run_id": run_id}}) + "\\n")
        ev.write(json.dumps({{"event": "case", "run_id": run_id, "id": "01", "status": "PASS"}}) + "\\n")
    deadline = time.time() + 15
    while not (ctl / "release").exists() and time.time() < deadline:
        time.sleep(0.02)
    digest = json.loads((ctl / "digest.json").read_text())
    print(json.dumps({{"run_id": run_id, "exit_code": 0, "level": level, "formal": True,
                      "summary": digest["summary"], "digest": digest, "report": str(run_dir / "report.json")}}), flush=True)
    sys.exit(0)
''')

WORKER = "cod-probe1"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "parhelion_home"))
    monkeypatch.setattr(test_runs, "POLL_SEC", 0.05)

    ws = tmp_path / "ws"
    repo = ws / "bench" / "Demo"
    repo.mkdir(parents=True)
    (ws / "bench" / "problems.json").write_text(json.dumps([{"title": "Demo", "path": "bench/Demo"}]))
    body = "".join(f"int line_{i} = {i};\n" for i in range(1, 21))
    (repo / "kernel.cpp").write_text(body)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "baseline")
    base = _git(repo, "rev-parse", "HEAD")

    # Commit 1: tile 64 change (large enough that 1-line tweak stays >= 0.90 similarity)
    tile_body = body.replace("int line_2 = 2;\n", "int line_2 = 64;\n")
    for i in range(3, 14):
        tile_body = tile_body.replace(f"int line_{i} = {i};\n", f"int line_{i} = {i * 10};\n")
    (repo / "kernel.cpp").write_text(tile_body)
    _git(repo, "commit", "-q", "-am", "tile 64")
    tile_sha = _git(repo, "rev-parse", "HEAD")

    # Commit 2: near-duplicate branch from base with one tiny tweak
    _git(repo, "checkout", "-q", "-b", "near-branch", base)
    near_body = tile_body.replace("int line_13 = 130;\n", "int line_13 = 131;\n")
    (repo / "kernel.cpp").write_text(near_body)
    _git(repo, "commit", "-q", "-am", "tile 64 near tweak")
    near_sha = _git(repo, "rev-parse", "HEAD")

    ctl = tmp_path / "fake"
    ctl.mkdir()
    digest = {**DIGEST, "suite_version": retest.suite_version(ws.resolve(), "Demo") or 1}
    (ctl / "digest.json").write_text(json.dumps(digest))
    script = ctl / "opsb"
    script.write_text(FAKE_OPSB.format(python=sys.executable))
    script.chmod(0o755)
    monkeypatch.setenv("FAKE_OPSB_DIR", str(ctl))
    monkeypatch.setenv(test_runs.CMD_OVERRIDE_ENV, str(script))

    yield {"ws": ws.resolve(), "repo": repo, "base": base, "tile": tile_sha, "near": near_sha, "ctl": ctl}
    (ctl / "release").touch()
    for rec in test_runs._all_records(ws.resolve()):
        if rec.get("status") == "running" and isinstance(rec.get("pid"), int):
            try:
                os.killpg(rec["pid"], 9)
            except OSError:
                pass


def _invocations(ctl: Path) -> list[dict]:
    path = ctl / "invocations.jsonl"
    return [json.loads(ln) for ln in path.read_text().splitlines()] if path.exists() else []


def test_probe_level_validation_command_mapping_and_no_cache(env):
    ws, sha, ctl = env["ws"], env["tile"], env["ctl"]
    assert test_runs.LEVELS == ("sim", "probe", "smoke", "standard", "final")

    # Probe requires 1..3 focused cases
    for bad_cases in (None, [], ["01", "02", "03", "04"]):
        with pytest.raises(ValueError, match="probe level accepts 1 to 3 focused cases"):
            test_runs.submit(ws, problem="Demo", sha=sha, level="probe", cases=bad_cases)
        with pytest.raises(ValueError, match="probe level accepts 1 to 3 focused cases"):
            call_tool("parhelion_test", {"problem": "Demo", "sha": sha, "level": "probe", "cases": bad_cases}, ws)

    with pytest.raises(ValueError, match="level must be sim, probe, smoke, standard or final"):
        call_tool("parhelion_test", {"problem": "Demo", "sha": sha, "level": "invalid"}, ws)

    # CLI mapping uses --level smoke + --case <id>, preserving scheduler contract
    cmd = test_runs.build_command(ws, "Demo", sha, "probe", ["01", "03"], False, False)
    assert cmd[cmd.index("--level") + 1] == "smoke"
    assert cmd[cmd.index("--case"):] == ["--case", "01", "--case", "03"]

    # Record & finished digest stay formal=False and level="probe"
    (ctl / "release").touch()
    first = call_tool(
        "parhelion_test",
        {"problem": "Demo", "sha": sha, "level": "probe", "cases": ["01", "02"], "wait_sec": 10},
        ws, role="worker", agent_id=WORKER,
    )
    assert first["status"] == "finished"
    assert first["level"] == "probe"
    assert first["formal"] is False
    assert first["digest"]["formal"] is False
    rec = test_runs._load(ws, first["request_id"])
    assert rec["level"] == "probe" and rec["formal"] is False
    assert retest.formal_record(rec) is False
    assert retest.intercept(ws, "Demo", sha, "probe", cases=["01", "02"]) is None

    # Underlying CLI received --level smoke with both --case flags
    inv = _invocations(ctl)[-1]["argv"]
    assert inv[inv.index("--level") + 1] == "smoke"
    assert "--case" in inv and "01" in inv and "02" in inv

    # Running the same probe again is never intercepted or reused (allows variance/cold-start checks)
    second = call_tool(
        "parhelion_test",
        {"problem": "Demo", "sha": sha, "level": "probe", "cases": ["01", "02"], "wait_sec": 10},
        ws, role="worker", agent_id=WORKER,
    )
    assert second["status"] == "finished"
    assert second["request_id"] != first["request_id"]
    assert not second.get("intercepted") and not second.get("reused")
    assert len(_invocations(ctl)) == 2


def test_parhelion_test_inline_wait_sec_timeout_cap_and_guidance(env, monkeypatch):
    ws, sha, ctl = env["ws"], env["tile"], env["ctl"]

    # wait_sec=0 / None stays immediately async
    async_view = call_tool("parhelion_test", {"problem": "Demo", "sha": sha, "level": "probe", "cases": ["01"], "wait_sec": 0}, ws)
    assert async_view["status"] == "running"
    test_runs.cancel(ws, async_view["request_id"])

    # Invalid wait_sec fails fast before launching
    for bad in ("abc", True):
        with pytest.raises(ValueError, match="wait_sec"):
            call_tool("parhelion_test", {"problem": "Demo", "sha": sha, "level": "smoke", "wait_sec": bad}, ws)

    # Timeout returns status=running + request_id for follow-up parhelion_test_wait
    timed_out = call_tool(
        "parhelion_test",
        {"problem": "Demo", "sha": sha, "level": "probe", "cases": ["02"], "wait_sec": 1},
        ws, role="worker", agent_id=WORKER,
    )
    assert timed_out["status"] == "running" and timed_out["request_id"]
    (ctl / "release").touch()
    followed = call_tool("parhelion_test_wait", {"request_id": timed_out["request_id"], "wait_sec": 10}, ws)
    assert followed["status"] == "finished"

    # wait_sec > WAIT_MAX_SEC is clamped to 45s and guidance.attach rides on inline wait
    captured_wait: list[float] = []
    real_wait = test_runs.wait

    def spy_wait(workspace, request_id, wait_sec=30, **kwargs):
        captured_wait.append(float(wait_sec))
        return real_wait(workspace, request_id, wait_sec, **kwargs)

    monkeypatch.setattr(test_runs, "wait", spy_wait)
    from opsb_core.guidance import monitor as guidance_mod
    monkeypatch.setattr(guidance_mod, "attach", lambda reply, w, aid: {**reply, "guide": {"card_id": "G-1"}} if aid else reply)

    done = call_tool(
        "parhelion_test",
        {"problem": "Demo", "sha": sha, "level": "probe", "cases": ["03"], "wait_sec": 120},
        ws, role="worker", agent_id=WORKER,
    )
    assert done["status"] == "finished"
    assert done["guide"] == {"card_id": "G-1"}
    assert captured_wait == [float(test_runs.WAIT_MAX_SEC)]


def test_near_duplicate_is_advisory_not_blocking(env):
    ws, ctl = env["ws"], env["ctl"]
    led = store.Ledger(ws, "Demo", WORKER)
    led.append(
        "experiment",
        {"claim": "tile 64", "sha": env["tile"], "outcome": "worse", "diff_hash": "", "change_summary": "tile 64"},
        source="platform",
    )

    # Confirm similarity triggers near_duplicate
    found = retest.near_duplicate(ws, "Demo", env["near"], led.rows(), WORKER)
    assert found is not None and found["similarity"] >= retest.SIMILARITY

    # Standard test queues normally AND attaches advisory_near_duplicate (no blocking intercept)
    (ctl / "release").touch()
    out = call_tool(
        "parhelion_test",
        {"problem": "Demo", "sha": env["near"], "level": "standard", "wait_sec": 10},
        ws, role="worker", agent_id=WORKER,
    )
    assert out["status"] == "finished"
    assert not out.get("intercepted")
    assert out.get("queued") is not False
    adv = out.get("advisory_near_duplicate")
    assert isinstance(adv, dict)
    assert adv["near_duplicate"]["id"].endswith("L-0001")
    assert "difference" in adv["note"]

    # Explicit reason suppresses the advisory reminder
    with_reason = call_tool(
        "parhelion_test",
        {"problem": "Demo", "sha": env["near"], "level": "smoke", "reason": "testing tail fix", "wait_sec": 10},
        ws, role="worker", agent_id=WORKER,
    )
    assert with_reason["status"] == "finished"
    assert "advisory_near_duplicate" not in with_reason

    # Probe level never attaches near_duplicate advisory
    probe_out = call_tool(
        "parhelion_test",
        {"problem": "Demo", "sha": env["near"], "level": "probe", "cases": ["01"], "wait_sec": 10},
        ws, role="worker", agent_id=WORKER,
    )
    assert probe_out["status"] == "finished"
    assert "advisory_near_duplicate" not in probe_out

    # Exact formal cache intercept on standard STILL short-circuits
    cached = call_tool(
        "parhelion_test",
        {"problem": "Demo", "sha": env["near"], "level": "standard"},
        ws, role="worker", agent_id=WORKER,
    )
    assert cached["intercepted"] is True and cached["reused"] is True


def _fake_verdict(sha: str, *, intent: str = "probe", undo: dict | None = None, budget: dict | None = None,
                  restore_command: str = "") -> dict:
    s2_metrics: dict = {"delta_expected": 1.2, "threshold": 2.0}
    if undo is not None:
        s2_metrics["undo"] = undo
    if budget is not None:
        s2_metrics["budget"] = budget
    if restore_command:
        s2_metrics["restore_command"] = restore_command
    return {
        "title": "Demo",
        "sha": sha,
        "short_sha": sha[:7],
        "approved": True,
        "status_tag": "PROBE" if intent == "probe" else "READY",
        "gate_reason": "PROBE intent approved",
        "priority_score": 12.5,
        "intent": intent,
        "requested_intent": intent,
        "undo": undo if undo is not None else {},
        "estimate": {
            "estimated_score": 68.5,
            "current_score": 67.3,
            "delta_expected": 1.2,
            "estimation_method": "calibrated",
            "detail": "ok",
        },
        "stages": [
            {"stage": "SAFETY", "passed": True, "code": "OK", "reason": "ok", "metrics": {}},
            {"stage": "NOISE_FLOOR", "passed": True, "code": "PROBE_INTENT" if intent == "probe" else "ABOVE_NOISE_FLOOR",
             "reason": "ok", "metrics": s2_metrics},
            {"stage": "CIRCUIT_BREAKER", "passed": True, "code": "CIRCUIT_CLOSED", "reason": "ok", "metrics": {}},
            {"stage": "QUOTA_RESERVE", "passed": True, "code": "OK", "reason": "ok", "metrics": {}},
        ],
    }


def test_submit_gate_probe_safety_and_zero_write_preview(env, monkeypatch):
    ws, tile, near = env["ws"], env["tile"], env["near"]
    undo_proven = {
        "exists": True,
        "kind": "proven_sha_at_or_above_board",
        "board": 67.3,
        "targets": [{"sha": tile, "score": 67.3}],
    }
    budget = {"allowed": True, "used": 1, "limit": 4, "window_hours": 24.0}
    restore_cmd = f'opsb submit Demo {tile[:7]} --intent restore --note "undo a failed probe"'

    # 1. Probe with proven rollback target from verdict.undo (preview mode = strictly zero write)
    monkeypatch.setattr(
        handlers_bench, "invoke_bridge",
        lambda *a, **k: _fake_verdict(near, intent="probe", undo=undo_proven, budget=budget, restore_command=restore_cmd),
    )
    res = call_tool(
        "parhelion_submit_gate",
        {"problem": "Demo", "sha": near, "intent": "probe", "enqueue": False},
        ws, role="worker", agent_id=WORKER,
    )
    assert res["dry_run"] is True and res["enqueued"] is False
    ps = res["probe_safety"]
    assert ps["rollback_ready"] is True
    assert ps["rollback_target_sha"] == tile
    assert ps["undo_kind"] == "proven_sha_at_or_above_board"
    assert ps["budget"] == budget
    assert ps["restore_command"] == restore_cmd
    # Preview must not write ledger rows or submit queue files
    assert store.Ledger(ws, "Demo", WORKER).rows() == []
    assert not (ws / "results" / "submit-queue.jsonl").exists()

    # 2. Probe with no undo target under latest board -> rollback_ready=False
    monkeypatch.setattr(
        handlers_bench, "invoke_bridge",
        lambda *a, **k: _fake_verdict(near, intent="exploit", undo={"exists": False, "kind": "none", "targets": []}),
    )
    no_undo = call_tool(
        "parhelion_submit_gate",
        {"problem": "Demo", "sha": near, "intent": "probe", "enqueue": False},
        ws, role="worker", agent_id=WORKER,
    )
    assert no_undo["probe_safety"]["rollback_ready"] is False
    assert no_undo["probe_safety"]["rollback_target_sha"] is None

    # 3. Fallback to submit-queue-outcome.jsonl when verdict has no undo targets (e.g. opening/mocked)
    outcomes = ws / "results" / "submit-queue-outcome.jsonl"
    outcomes.parent.mkdir(parents=True, exist_ok=True)
    outcomes.write_text(
        json.dumps({"title": "Demo", "sha": env["base"], "status": "Pass", "official_score": 50.0}) + "\n"
        + json.dumps({"title": "Demo", "sha": tile, "status": "Pass", "official_score": 67.3}) + "\n"
        + json.dumps({"title": "Demo", "sha": near, "status": "Wrong Answer", "official_score": 0.0}) + "\n"
    )
    monkeypatch.setattr(
        handlers_bench, "invoke_bridge",
        lambda *a, **k: _fake_verdict(near, intent="probe", undo={}),
    )
    fallback = call_tool(
        "parhelion_submit_gate",
        {"problem": "Demo", "sha": near, "intent": "probe", "enqueue": False},
        ws, role="worker", agent_id=WORKER,
    )
    assert fallback["probe_safety"]["rollback_ready"] is True
    assert fallback["probe_safety"]["rollback_target_sha"] == tile

    # 4. Exploit intent does not attach probe_safety
    monkeypatch.setattr(
        handlers_bench, "invoke_bridge",
        lambda *a, **k: _fake_verdict(near, intent="exploit"),
    )
    exploit = call_tool(
        "parhelion_submit_gate",
        {"problem": "Demo", "sha": near, "intent": "exploit", "enqueue": False},
        ws, role="worker", agent_id=WORKER,
    )
    assert "probe_safety" not in exploit
