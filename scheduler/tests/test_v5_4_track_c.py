"""Track C contracts across validation, prediction, queue priority and offline reporting."""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "cli"))

from opsb_core.mcp.tools import call_tool, list_tool_schemas
from opsb_core.memory import graph_store
from opsb_core.replay.gate_replay import GROUP_421
from scheduler import case_bench, receipt_predict, receipts, timing
from scheduler.gate import GateConfig
from scheduler.tests.test_case_bench import device, suite  # noqa: F401 - fake SSH and problem fixtures
from scheduler.tests.test_gate_421 import _ledger, _verdict
from scheduler.tests.test_gate_confidence import CAND, _estimate


def _module(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _size(payload):
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())


@pytest.mark.parametrize(("override", "seconds"), [(None, 90), ("12.5", 12.5)])
def test_final_ages_into_probe_tier(monkeypatch, override, seconds):
    monkeypatch.delenv("OPSB_STARVATION_SEC", raising=False)
    if override is not None:
        monkeypatch.setenv("OPSB_STARVATION_SEC", override)
    broker = _module("broker", "runtime/npu_runtime/device_broker.py")
    assert broker.STARVATION_SEC == seconds
    spec = dict(client_pid=1, cases=[], case_timeout=30, executable="sample", prio=1.0)
    final = broker.Job(dict(spec, run_id="final", tier=1, created=100), None)
    probe = broker.Job(dict(spec, run_id="probe", tier=2, created=100 + seconds), None)
    assert final.key(100 + seconds - 0.01)[0] == 1
    assert final.key(100 + seconds)[0] == 2
    assert final.key(100 + seconds) > probe.key(100 + seconds)


@pytest.fixture(params=[True, False], ids=["shared-ssh", "plain-ssh"])
def multiplex(request, monkeypatch):
    if request.param:
        monkeypatch.delenv("OPSB_SSH_MULTIPLEX", raising=False)
    else:
        monkeypatch.setenv("OPSB_SSH_MULTIPLEX", "0")
    return request.param


def _check_ssh(command, multiplex):
    assert command[0] == "ssh" and command[-2] == "npu"
    options = [value for flag, value in zip(command[1:-2], command[2:-2]) if flag == "-o"]
    assert "BatchMode=yes" in options
    shared = ["ControlMaster=auto", "ControlPersist=120", "ControlPath=/tmp/opsb-ssh-%C"]
    assert [opt for opt in options if opt.startswith("Control")] == (shared if multiplex else [])


def test_case_bench_ssh(device, multiplex):
    ws, repo, sha = device
    with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as launch:
        assert case_bench.run(ws, "Op", repo, sha, "npu", stream=False)["verified"]
    command, = [call.args[0] for call in launch.call_args_list if call.args[0][0] == "ssh"]
    _check_ssh(command, multiplex)


@pytest.mark.parametrize("template", [False, True], ids=["legacy", "template"])
def test_runtime_ssh(tmp_path, monkeypatch, multiplex, template):
    runtime = _module("npu_test", "runtime/npu-test.py")
    _json(tmp_path / "opsb.workspace.json", {"problems": [{"title": "Op", "slug": "op"}]})
    repo = tmp_path / "Op"
    repo.mkdir()
    if template:
        (repo / "CMakeLists.txt").touch()
        (repo / "run.sh").touch()
    monkeypatch.setattr(runtime, "git", lambda _repo, *args: "origin" if args[0] == "remote" else CAND)
    monkeypatch.setattr(runtime, "expected_origin_url", lambda *_: "origin")
    monkeypatch.setattr(runtime, "_compute_scheduler_priority", lambda *a, **kw: (1, "Q1", 600))
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: "username=test\npassword=test\n")
    with patch.object(subprocess, "Popen", return_value=Mock(stdout=[], wait=lambda: 0)) as launch:
        result = runtime.run_3phase_validation("Op", CAND, build_only=True, workspace=tmp_path)
    assert result["exit_code"] == 0
    _check_ssh(launch.call_args.args[0], multiplex)


def _event(samples):
    return {"id": "01", "status": "PASS", "source": "official", "event_us": samples,
            "event_min_us": min(samples), "min_us": min(samples)}


def test_robust_events_take_one_lower_mode_median_per_run():
    # Lower-mode medians are 2, 11, 15. Raw medians and pooled samples give different answers.
    clean = [{"cases": [_event(samples)]} for samples in (
        [2] * 9, [10, 30, 12, 32], [14, 40, 16, 42])]
    profiled = [{"cases": [dict(_event(samples), profiler_min_us=hardware)]}
                for samples, hardware in [([20, 40, 22, 42], 4), ([30, 60, 32, 62], 6)]]
    docs = clean + profiled
    assert timing.minima_by_regime(docs) == {
        "event_clean": {"01": 2}, "event_profiled": {"01": 20}, "profiler": {"01": 4}}
    assert timing.minima_by_regime(iter(docs), event_robust=True) == {
        "event_clean": {"01": 11}, "event_profiled": {"01": 26}, "profiler": {"01": 4}}
    assert timing.best_minima(clean, "event", stat="min", across_runs="median") == {"01": 10}
    assert timing.best_minima(profiled, "event", stat="median") == {"01": 21}


def test_event_outlier_run_does_not_predict_a_gain(tmp_path):
    base = "b" * 40
    for sha, runs in [(base, [[100, 100, 100]]), (CAND, [[25] * 3, [70, 100, 100], [100] * 3])]:
        for i, samples in enumerate(runs):
            _json(tmp_path / "results" / "Op" / sha / "bench-runs" / str(i) / "report.json",
                  {"sha": sha, "run_id": str(i), "formal": True, "verified": True, "exit_code": 0,
                   "timing_score_eligible": True, "cases": [_event(samples)]})
    receipts.ledger_path(tmp_path).write_text(json.dumps({
        "title": "Op", "sha": base, "submission_id": "s1", "status": "Pass",
        "timing_score": {"time_by_case": {"j1": 100}, "tbest_by_case": {"j1": 55}},
    }) + "\n")
    mapping = {"method": "roster", "judge_ids": ["j1"],
               "pairs": [{"local": "01", "judge": "j1", "judge_mapped": True}]}
    result = receipt_predict.predict(tmp_path, "Op", CAND, [base], doc=mapping, tbest_override={"j1": 55})
    assert result["runs"] == [3, 1] and result["timing_source"] == "event"
    assert result["cases"]["j1"]["ratio"] == 1 and result["gain"] == 0


@pytest.mark.parametrize(("top5", "factor"), [(0, 1), (8, 0.7), (45, 1.25), (95, 1.6)])
def test_top5_changes_only_approved_priority(top5, factor):
    cfg = GateConfig()
    assert cfg.headroom_roi_weighting and GROUP_421["headroom_roi_weighting"] is False
    assert cfg.set_switch("headroom_roi_weighting=off") == ("headroom_roi_weighting", False)
    ledger = _ledger()
    ledger.current_score, ledger.frontier_top5 = 10, top5
    for delta, approved in [(4, True), (-10, False)]:
        estimate = _estimate(delta, 0.5)
        plain = _verdict(estimate, ledger=ledger, headroom_roi_weighting=False)
        weighted = _verdict(estimate, ledger=ledger)
        assert weighted.approved == plain.approved == approved
        assert weighted.stages == plain.stages
        assert weighted.priority_score == round(plain.priority_score * (factor if approved else 1), 2)


def test_critical_restore_keeps_its_priority():
    ledger = _ledger()
    ledger.current_score, ledger.frontier_top5 = 0, 95
    ledger.confirmed_board_zero, ledger.historical_best_sha = True, CAND
    estimate = _estimate(10, 0.5, current_score=0)
    plain = _verdict(estimate, ledger=ledger, headroom_roi_weighting=False)
    weighted = _verdict(estimate, ledger=ledger)
    assert weighted.is_critical_restore and weighted.approved
    assert weighted.priority_score == plain.priority_score


def test_roi_sweep_uses_cached_scores_and_canonical_judgements(tmp_path):
    _json(tmp_path / "opsb.workspace.json", {"problems": [{"title": "Op", "difficulty": 4}, {"title": "Other"}]})
    _json(tmp_path / "results/scoring-evidence/live-board-tbest.json", {"problems": {
        "Op": {"our_score": 0, "frontier_top5": 40, "board_submission_id": "s1"},
        "Other": {"frontier_top5": 85}, "Missing": {"frontier_top5": 74}}})
    _json(tmp_path / "results/score-snapshot.json", {"Other": {"submission_id": "s3"}})
    shot = {"title": "Op", "status": "Accepted", "submission_id": "s1", "score": 60}
    journal = [shot, dict(shot, status="Wrong Answer", submission_id="s2"),
               dict(shot, status="Runtime Error", submission_id="s4"), shot,
               dict(shot, status="rejected", submission_id="s5"),
               dict(shot, title="Other", submission_id="s3", score=50)]
    receipts.ledger_path(tmp_path).write_text("".join(json.dumps(r) + "\n" for r in journal))
    result = call_tool("parhelion_report", {"view": "sweep", "metric": "roi"}, tmp_path, role="orchestrator")
    assert result["view"] == "sweep" and result["metric"] == "roi"
    assert result["columns"] == ["title", "wt", "score", "top5", "gap_top5_w", "shots", "pass_pct", "fail_streak"]
    assert result["problems"] == [["Op", 4, 0, 40, 160, 3, 33, 2], ["Other", 2, 50, 85, 70, 1, 100, 0],
                                  ["Missing", 2, None, 74, None, 0, 0, 0]]


def test_roi_sweep_keeps_highest_headroom_within_budget(tmp_path):
    live = {"题目" * 6 + str(i): {"our_score": 0, "frontier_top5": i / 2} for i in range(150)}
    _json(tmp_path / "results/scoring-evidence/live-board-tbest.json", {"problems": live})
    args = {"view": "sweep", "metric": "roi"}
    result = call_tool("parhelion_report", args, tmp_path, role="orchestrator")
    gaps = [row[4] for row in result["problems"]]
    assert gaps == list(range(149, 149 - len(gaps), -1)) and 0 < len(gaps) < 150
    assert result["truncated"] and _size(result) <= 4096
    assert _size(list_tool_schemas("orchestrator")) <= 17_500  # v5.7.0: five new tool schemas
    assert _size(list_tool_schemas("worker")) <= 13_500


def test_macos_clone_failure_copies_database_and_wal_once(tmp_path, monkeypatch):
    db, wal = tmp_path / "graph.db", tmp_path / "graph.db-wal"
    db.write_bytes(b"database")
    wal.write_bytes(b"journal")
    real_run = subprocess.run
    calls = []

    def copy(args, **kwargs):
        calls.append(args)
        if args[:2] == ["cp", "-c"]:
            return subprocess.CompletedProcess(args, 1, stderr=b"cross-device link")
        return real_run(args, **kwargs)

    monkeypatch.setattr(graph_store.sys, "platform", "darwin")
    monkeypatch.setattr(graph_store.subprocess, "run", copy)
    with graph_store._read_path(db) as snapshot:
        assert snapshot != db and snapshot.read_bytes() == db.read_bytes()
        assert (snapshot.parent / wal.name).read_bytes() == wal.read_bytes()
        dest = str(snapshot.parent)
        assert calls == [["cp", "-c", db, wal, dest], ["cp", db, wal, dest]]
