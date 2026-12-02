"""Parhelion 5.7 acceptance through the local daemon, MCP, CLI and scheduler contracts."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "cli"))

from opsb_core import config
from opsb_core.agents.adapters import BaseWorkerAdapter
from opsb_core.agents.manager import AgentMeshManager, _WorkerRunner
from opsb_core.cli_app import main
from opsb_core.commands import queue_cmd
from opsb_core.daemon.agent_routes import handle_agent_get, handle_agent_post
from opsb_core.drivers.codex_appserver import render_codex_config_toml
from opsb_core.fast_feedback.elf_guard import evaluate_elf_guard
from opsb_core.ipc_bridge import merge_bridge_enrichment
from opsb_core.ledger import retest
from opsb_core.mcp import call_tool
from opsb_core.mcp import handlers_agents
from opsb_core.services import submit_runner, test_runs
from opsb_core.worker_access import readonly_seatbelt_rules
from scheduler import health, suite
from scheduler.cli_bridge import SchedulerEngine
from scheduler.estimator import ScoreEstimator
from scheduler.parhelion_paths import workspace_data_dir

TITLE = "Op"
ARCH = "cod-architect"
REVIEWER = "cod-reviewer"
ALTERNATIVES = """
void run_kernel(bool tiled) {
    if (tiled) fast<<<1, nullptr>>>();
    else fallback<<<1, nullptr>>>();
}
"""


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True, stderr=subprocess.PIPE).strip()


def _json(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload) + "\n")


def _commit(repo: Path, source: str) -> str:
    (repo / "kernel.asc").write_text(source)
    _git(repo, "add", "kernel.asc")
    _git(repo, "commit", "-qm", "synthetic candidate")
    return _git(repo, "rev-parse", "HEAD")


def _validation(ws: Path, sha: str, **fields):
    folder = ws / "results" / TITLE / sha
    _json(folder / "result.json", {"sha": sha, "title": TITLE, "exit_code": 0, "layout": "template",
                                   "finished_at": config.utc_now().isoformat(), **fields})
    (folder / "validation.log").write_text("EXTENDED_PASSED 12 cases\nEXTENDED_RC=0\n")


def _seat(mesh, ws, repo, agent_id, role, **fields):
    return mesh._store(ws).create_agent({"agent_id": agent_id, "role_label": role, "driver": "codex",
                                        "problem": TITLE, "worktree": str(repo), "status": "idle", **fields})


def _review(ws, sha, decision="APPROVE", **fields):
    return call_tool("reviewer_gate",
                     {"problem": TITLE, "sha": sha, "decision": decision, "rationale": "Matched validation", **fields},
                     ws, role="bench_reviewer", agent_id=REVIEWER)


@pytest.fixture
def contest(tmp_path, monkeypatch):
    home = tmp_path / "platform"
    monkeypatch.setenv("PARHELION_HOME", str(home))
    monkeypatch.setenv("OPSB_HOME", str(home))
    monkeypatch.setenv("PARHELION_DISABLE_DAEMON_PROXY", "1")
    monkeypatch.setattr(config, "DAEMON_STATE_PATH", home / "daemon.json")
    ws = tmp_path / "contest"
    repo = ws / "bench" / TITLE
    repo.mkdir(parents=True)
    _json(ws / "bench" / "problems.json", [{"title": TITLE, "path": "bench/Op"}])
    _git(repo, "init", "-q", "--template=")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Fixture")
    (repo / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.16)\n")
    (repo / "main.asc").write_text(
        "int main() { aclrtGetDeviceInfo(0, ACL_DEV_ATTR_AICORE_CORE_NUM, nullptr); return 0; }\n"
    )
    _git(repo, "add", "CMakeLists.txt", "main.asc")
    sha = _commit(repo, "void run_kernel() { single<<<1, nullptr>>>(); }\n")
    mesh = AgentMeshManager()
    monkeypatch.setattr(handlers_agents, "_LOCAL_MANAGER", mesh)
    yield ws, repo, sha, mesh
    mesh.stop_all()


def test_board_post_read_wait_and_busy_delivery(contest):
    ws, repo, _, mesh = contest
    _seat(mesh, ws, repo, ARCH, "architect")
    _seat(mesh, ws, repo, REVIEWER, "bench_reviewer")
    _seat(mesh, ws, repo, "cod-other", "architect", problem="Other")
    store = mesh._store(ws)
    started, release, synced = threading.Event(), threading.Event(), threading.Event()
    prompts = []

    class Adapter(BaseWorkerAdapter):
        def send_turn(self, prompt, on_event=None):
            prompts.append(prompt)
            if prompt == "busy":
                started.set()
                assert release.wait(5)
            else:
                synced.set()
            return ""

    adapter = Adapter(ws, repo, "codex", ARCH, ws / "fake.log")
    runner = _WorkerRunner(ARCH, store, adapter, mesh._notify)
    mesh._runners[ARCH] = runner
    runner.enqueue("busy")
    runtime = SimpleNamespace(agent_mesh=mesh)
    external = AgentMeshManager()
    try:
        assert started.wait(3)
        with ThreadPoolExecutor(max_workers=1) as workers:
            waiting = workers.submit(call_tool, "board_wait", {"scope": TITLE, "timeout_sec": 3}, ws)
            with pytest.raises(TimeoutError):
                waiting.result(timeout=0.05)
            ignored = call_tool("board_post", {"scope": TITLE, "tag": "INSIGHT", "body": "ordinary"}, ws)
            assert not waiting.done()
            # Separate writer uses the same durable store without the worker's runner or hub.
            result = external.board_post(ws, scope=TITLE, author_id="platform", author_role="platform",
                                         tag="BENCH_UPDATE", body="Use torture case",
                                         mentions=["@Op:architects", "@orchestrator"], event_key="test:bench")
            assert ARCH in result["queued_targets"] and REVIEWER in result["queued_targets"]
            assert waiting.result(timeout=4)["messages"][0]["seq"] == result["seq"]
        assert store.get_board_cursor(ARCH)["pending_wake_seq"] == result["seq"]
        assert len(prompts) == 1
        # A filtered explicit lookup does not advance the turn-delivery cursor.
        exact = call_tool("board_read", {"seqs": [result["seq"]]}, ws, role="worker", agent_id=ARCH)
        assert [row["seq"] for row in exact["messages"]] == [result["seq"]]
        release.set()
        assert synced.wait(3)
        deadline = time.monotonic() + 3
        while store.get_board_cursor(ARCH)["last_read_seq"] < result["seq"] and time.monotonic() < deadline:
            time.sleep(0.01)
        assert store.get_board_cursor(ARCH)["last_read_seq"] == result["seq"]
        assert "Use torture case" in prompts[1] and "ordinary" not in prompts[1]
        code, response = handle_agent_get("/v1/board/messages", {"scope": TITLE, "tail": "true", "limit": "1"},
                                          ws, runtime)
        assert code == 200 and response["messages"][0]["seq"] == result["seq"]
        assert mesh.build_hot_mesh(ws)["board_latest_seq"] == result["seq"]
        code, response = handle_agent_post("/v1/board/wait", {"since": result["seq"], "timeout_sec": 0}, ws, runtime)
        assert code == 200 and response["timed_out"]
        assert ignored["seq"] < result["seq"]
        with pytest.raises(PermissionError):
            call_tool("board_post", {"scope": "Other", "tag": "INSIGHT", "body": "x"},
                      ws, role="worker", agent_id=ARCH)
    finally:
        release.set()
        external.stop_all()


def test_bench_reviewer_gate_and_clean_queue(contest, monkeypatch, capsys):
    ws, repo, first, mesh = contest
    _seat(mesh, ws, repo, ARCH, "architect")
    _seat(mesh, ws, repo, REVIEWER, "bench_reviewer", worktree_mode="readonly")
    sha = _commit(repo, ALTERNATIVES)
    _validation(ws, first)
    _validation(ws, sha)
    assert main(["queue", "config", "-w", str(ws), "--submit-mode", "reviewer_gate", "--problem-budget", "Op=1"]) == 0
    capsys.readouterr()
    engine = SchedulerEngine(ws)
    assert engine.config.submit_mode == "reviewer_gate" and engine.config.problem_budgets == {"Op": 1}
    assert config.ConfigRepository.load()["scheduler"]["submit_mode"] == "reviewer_gate"
    assert json.loads(engine.state_file.read_text())["config"]["submit_mode"] == "reviewer_gate"
    estimate = ScoreEstimator.estimate

    def negative(self, *args, **kwargs):
        return replace(estimate(self, *args, **kwargs), delta_expected=-4.0, ucb_delta=-2.0)

    monkeypatch.setattr(ScoreEstimator, "estimate", negative)
    assert engine._discover_unsubmitted_candidates()
    snapshot = engine.status()
    assert snapshot["unsubmitted_candidates"] == [] and engine.held_items == {}
    summary = {"scheduler": {}, "problems": [], "submission_queue": []}
    merge_bridge_enrichment(summary, snapshot)
    assert summary["submission_queue"] == []
    request = call_tool("submit_gate", {"problem": TITLE, "sha": sha, "enqueue": True},
                        ws, role="worker", agent_id=ARCH)
    assert request["awaiting_approval"] and not request["enqueued"]
    revised = _review(ws, sha, decision="REVISE")
    assert not revised["submitted"]
    revised_card = mesh._store(ws).list_board_messages(seqs=[revised["board_seq"]])[0]
    assert f"@{ARCH}" in revised_card["mentions"]
    launched = []

    def dispatch(*args, **options):
        launched.append((args, options))
        return {"ok": True}

    monkeypatch.setattr(submit_runner, "spawn_jump_submit", dispatch)
    approved = _review(ws, sha)
    assert approved["approved"] and approved["enqueued"] and approved["submitted"], approved
    assert launched[0][0][3] == sha and launched[0][1]["force"]
    engine = SchedulerEngine(ws)
    verdict = engine.gate.evaluate(TITLE, sha)
    assert verdict.estimate.delta_expected == -4.0 and verdict.forced
    assert next(s for s in verdict.stages if s.stage == "NOISE_FLOOR").code == "FORCED_APPROVAL"
    queued = config.read_jsonl(ws / "results" / "submit-queue.jsonl")
    assert [(row["sha"], row["agent_id"]) for row in queued] == [(sha, ARCH)]
    denied = _review(ws, first)
    assert denied["blocked_by"] == "PROBLEM_BUDGET_EXCEEDED" and len(launched) == 1


def test_bench_reviewer_cross_worktree_diff_and_suite_update(contest):
    import tomllib

    ws, repo, base, mesh = contest
    _seat(mesh, ws, repo, REVIEWER, "bench_reviewer", worktree_mode="readonly")
    trees = []
    for index in (1, 2):
        tree = repo / ".worktrees" / f"track-{index}"
        _git(repo, "worktree", "add", "-qb", f"track-{index}", str(tree), base)
        sha = _commit(tree, f"void run_kernel() {{ lane{index}<<<1, nullptr>>>(); }}\n")
        _seat(mesh, ws, tree, f"cod-track-{index}", "worker", seat=f"track-{index}", branch=f"track-{index}")
        trees.append((tree, sha))

    def tool(name, **args):
        return call_tool(name, args, ws, role="bench_reviewer", agent_id=REVIEWER)

    diff = tool("inspect", kind="worktree_diff", base_sha=base)
    assert {row["seat"] for row in diff["worktrees"]} == {"track-1", "track-2"}
    assert "+void run_kernel() { lane1" in diff["text"] and "+void run_kernel() { lane2" in diff["text"]
    committed = tool("inspect", kind="worktree_diff", seat="track-2", sha=trees[1][1], path="kernel.asc")
    assert "lane2" in committed["text"] and "lane1" not in committed["text"]
    assert "lane1" in tool("seat_source", seat="track-1")["text"]
    with pytest.raises(PermissionError):
        tool("seat_source", seat="track-1", edits=[])
    with pytest.raises(PermissionError):
        tool("inspect", kind="suite", problem="Other")
    with pytest.raises(ValueError):
        tool("inspect", kind="worktree_diff", path="../secret")

    runtime = ws / "runtime-state"
    rules = "\n".join(readonly_seatbelt_rules(ws, role_label="bench_reviewer", repo_dir=repo, runtime_dir=runtime))
    assert f'(deny file-write* (subpath "{repo / ".worktrees"}"))' in rules
    assert f'(allow file-write* (subpath "{runtime}"))' in rules
    permissions = tomllib.loads(render_codex_config_toml(ws, role="worker", agent_id=REVIEWER, worktree=repo,
                                                         readonly=True, readable_dirs=[repo / ".worktrees"]))
    assert permissions["permissions"]["parhelion_worker"]["filesystem"][str(repo)] == "read"
    assert permissions["mcp_servers"]["parhelion"]["tools"]["suite_update"]["approval_mode"] == "approve"
    data_dir = workspace_data_dir(ws)
    old = suite.write_suite(data_dir, TITLE, {"version": 2, "timed": ["01"], "weights": {"01": 2},
                                              "buckets": {"shape": ["01"]}})
    assert suite.suite_path(ws, TITLE) == suite.suite_path(data_dir, TITLE)
    assert not (data_dir / "workspaces").exists()
    edited = tool("suite_update", problem=TITLE, reason="Correct benchmark shape", ops=[
        {"op": "upsert_variant", "variant": {"id": "local/aligned", "base": "01"}},
        {"op": "replace_timed", "raw_id": "01", "variant_id": "local/aligned", "judge_roster_aligned": True},
    ])
    assert edited["suite_version"] == old["suite_version"] + 1
    assert edited["suite"]["timed"] == ["local/aligned"]
    assert edited["suite"]["weights"] == {"local/aligned": 2.0}
    assert edited["suite"]["buckets"] == {"shape": ["local/aligned"]}
    assert json.loads(tool("seat_source", file="suite.json")["text"])["judge_roster_aligned"]
    assert tool("inspect", kind="suite")["suite"] == edited["suite"]
    board = mesh._store(ws).list_board_messages(seqs=[edited["board_seq"]])[0]
    assert board["tag"] == "BENCH_UPDATE" and board["meta"]["suite_version"] == edited["suite_version"]
    for bad in ({"op": "upsert_variant", "variant": {"id": "local/local/bad", "base": "01"}},
                {"op": "replace_timed", "raw_id": "01", "variant_id": "local/aligned", "timing_map": {}}):
        with pytest.raises(ValueError):
            tool("suite_update", problem=TITLE, reason="Invalid", ops=[bad])
    assert suite.load_suite(ws, TITLE)["suite_version"] == edited["suite_version"]


def test_receipt_auto_board_post_and_warepro_no_stale_cache(contest, monkeypatch):
    ws, repo, sha, mesh = contest
    _seat(mesh, ws, repo, REVIEWER, "bench_reviewer", worktree_mode="readonly")
    _seat(mesh, ws, repo, ARCH, "worker")
    report = ws / "results" / TITLE / sha / "bench-runs" / "pre-submit" / "report.json"
    _json(report, {"title": TITLE, "sha": sha, "run_id": "pre-submit", "formal": True,
                   "finished_at": "2026-11-25T00:00:00Z",
                   "cases": [{"id": "01", "status": "PASS", "profiler_min_us": 10, "event_min_us": 30},
                             {"id": "02", "status": "PASS", "event_min_us": 20}]})
    _json(ws / "results" / TITLE / sha / "bench-runs" / "later" / "report.json",
          {"title": TITLE, "sha": sha, "run_id": "later", "formal": True, "finished_at": "2026-11-29T00:00:00Z",
           "cases": [{"id": "01", "status": "PASS", "profiler_min_us": 99}]})
    receipt = {"title": TITLE, "sha": sha, "status": "Pass", "score": 10.0, "submission_id": "test-17",
               "submitted_at": "2026-11-26T00:00:00Z", "finished_at": "2026-11-26T00:00:10Z",
               "case_times_us": {"01": 30, "02": 6}, "tbest_by_case": {"01": 3, "02": 2}}
    _json(ws / "results" / "submit-queue-outcome.jsonl", receipt)
    _json(ws / "results" / "scoring-evidence" / "live-board-tbest.json",
          {"problems": {TITLE: {"our_public_times_us": [25, 5], "tbest": [3, 2], "total_testcase_count": 2}}})
    mesh.deliver_judgements(ws, 0.5)
    mesh.deliver_judgements(ws, 0.5)
    cards = mesh._store(ws).list_board_messages(tags=["RECEIPT"])
    assert len(cards) == 1 and "DRIFT_ALERT" in cards[0]["body"]
    assert cards[0]["meta"]["drift_alerts"] == ["01", "02"]
    row = cards[0]["meta"]["per_case"][0]
    assert (row["online_us"], row["same_sha_local_us"], row["drift_ratio"], row["board_best_us"], row["tbest_us"]) == (
        30, 10, 3, 25, 3,
    )
    assert mesh._store(ws).get_board_cursor(REVIEWER)["pending_wake_seq"] == cards[0]["seq"]

    runner = ws / "fake-test"
    payload = {"exit_code": 0, "run_id": "test-run", "digest": {"formal": True, "summary": {"counts": {"PASS": 1}}}}
    runner.write_text(f"#!{sys.executable}\nprint({json.dumps(json.dumps(payload))})\n")
    runner.chmod(0o755)
    monkeypatch.setenv(test_runs.CMD_OVERRIDE_ENV, str(runner))
    monkeypatch.setattr(test_runs, "POLL_SEC", 0.01)

    def run():
        queued = call_tool("test", {"problem": TITLE, "sha": sha, "level": "standard"}, ws)
        assert not queued.get("reused")
        finished = test_runs.wait(ws, queued["request_id"], wait_sec=4)
        assert finished["status"] == "finished" and finished["exit_code"] == 0
        assert retest.intercept(ws, TITLE, sha, "standard")["request_id"] == queued["request_id"]
        assert test_runs.submit(ws, problem=TITLE, sha=sha)["reused"]
        return finished["suite_cache_key"]

    first = run()
    suite.write_suite(ws, TITLE, {"version": 2})
    assert retest.intercept(ws, TITLE, sha, "standard") is None
    second = run()
    active = suite.load_suite(ws, TITLE)
    active["variants"] = [{"id": "local/wa-replay", "base": "01", "origin": "wa-repro", "tier": "final"}]
    _json(suite.suite_path(ws, TITLE), active)  # Confirm fingerprint invalidation independent of the version.
    assert retest.intercept(ws, TITLE, sha, "standard") is None
    third = run()
    _json(ws / "results" / TITLE / "calibration.json", {"escape_lock": True, "escape_sha": sha})
    assert retest.intercept(ws, TITLE, sha, "standard") is None
    fourth = run()
    assert len({first, second, third, fourth}) == 4


def test_preflight_blocks_static_ptr_and_rule12_allows_large_elf(contest, monkeypatch, capsys):
    ws, repo, _, mesh = contest
    _seat(mesh, ws, repo, REVIEWER, "bench_reviewer")
    static = _commit(repo, "static float *buffer = nullptr;\nvoid run_kernel() {}\n")
    multiple = _commit(repo, "void run_kernel(bool choose) { if (choose) a<<<1, 0>>>(); b<<<1, 0>>>(); }\n")
    forbidden = _commit(repo, "__global__ void f(uint32_t word) { auto cast = static_cast<float>(word); }\n")
    clean = _commit(repo, "// __cube__\nvoid host(uint32_t x) { (void)static_cast<float>(x); }\n" + ALTERNATIVES)
    for sha, rule in ((static, "STATIC_DEVICE_PTR"), (multiple, "RULE12_MULTI_LAUNCH"),
                      (forbidden, "CANN9_BANNED_OPS")):
        _validation(ws, sha)
        assert {v["rule_id"] for v in health.check(ws, TITLE, sha)["preflight_violations"]} == {rule}
        assert not SchedulerEngine(ws).gate.evaluate(TITLE, sha, force=True).approved
        assert _review(ws, sha)["blocked_by"] == "PREFLIGHT_VIOLATION"
        assert main(["queue", "submit-now", TITLE, sha, "--force", "-w", str(ws)]) == 2
        assert json.loads(capsys.readouterr().out)["blocked_by"] == "PREFLIGHT_VIOLATION"
    assert health.check_preflight(ws, TITLE, clean) == []
    _validation(ws, clean, kernel_o_max_bytes=200_000, kernel_o_max_text_bytes=8_000, kernel_o_count=1)
    elf = evaluate_elf_guard(ws, TITLE, sha=clean)
    assert elf["status"] == "ok"
    assert any(a["code"] == "ELF_OBJECT_BLOAT" and a["severity"] == "info" for a in elf["alerts"])
    assert health.check(ws, TITLE, clean)["status"] == "ok"

    def launch(_cli, workspace, title, sha, _note, **kwargs):
        assert kwargs["force"] and SchedulerEngine(workspace).overrides[f"{title}:{sha}"]["action"] == "approve"
        return {"ok": True}

    monkeypatch.setattr(queue_cmd, "spawn_jump_submit", launch)
    assert main(["queue", "submit-now", TITLE, clean, "--force", "-w", str(ws)]) == 0
    assert json.loads(capsys.readouterr().out)["ok"]
