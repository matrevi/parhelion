import subprocess
import sys
from pathlib import Path

import pytest

from scripts.architecture_audit import cycles, directory_naming_issues, import_edges, reachable


@pytest.fixture(scope="module")
def import_graph():
    return import_edges()


def test_production_python_imports_are_acyclic(import_graph):
    assert cycles(import_graph) == []


def test_owned_directory_names_are_lowercase():
    assert directory_naming_issues([
        "sources/parhelion/features/npu_monitor/Monitor.swift",
        "tests/parhelion_tests/fixtures/original_name/fixture.json",
        "runtime/npu_runtime/profiler.py",
        "cli/tests/fixtures/op/bench-runs/README.md",
        "docs/v4.2/research/notes.md",
        "tools/codex-seat/Dockerfile",
    ]) == []

    issues = directory_naming_issues([
        "Sources/parhelion/core/Decoder.swift",
        "sources/parhelion/Features/View.swift",
        "scheduler/SharedRules/gate.py",
        "cli/opsb-core/app.py",
        "docs/Benchmarks/notes.md",
        "tests/ParhelionTests/Unit.swift",
    ])
    assert issues == [
        "Sources must use lowercase snake_case",
        "cli/opsb-core must use lowercase snake_case",
        "docs/Benchmarks must be lowercase",
        "scheduler/SharedRules must use lowercase snake_case",
        "sources conflicts with Sources on a case-insensitive filesystem",
        "sources/parhelion conflicts with Sources/parhelion on a case-insensitive filesystem",
        "sources/parhelion/Features must use lowercase snake_case",
        "tests/ParhelionTests must use lowercase snake_case",
    ]


def test_directory_names_reject_case_collisions_in_fixtures():
    issues = directory_naming_issues([
        "cli/tests/fixtures/Op/report.json",
        "cli/tests/fixtures/op/README.md",
    ])
    assert issues == [
        "cli/tests/fixtures/Op must be lowercase",
        "cli/tests/fixtures/op conflicts with cli/tests/fixtures/Op on a case-insensitive filesystem",
    ]


def test_prompt_inputs_do_not_import_the_driver_brief(import_graph):
    for module in (
        "opsb_core.drivers.startup_pack",
        "opsb_core.memory_v6.war_room",
        "opsb_core.ledger.gitref",
        "opsb_core.services.state_card",
    ):
        assert "opsb_core.drivers.brief" not in reachable(import_graph, module), module
    assert "opsb_core.services.state_card" not in reachable(import_graph, "opsb_core.services.state_card_ext")


def test_account_projection_does_not_import_submission_dispatch(import_graph):
    for module in ("opsb_core.services.quota_helpers", "opsb_core.services.judge_sync"):
        assert "opsb_core.services.submit_runner" not in reachable(import_graph, module), module


def test_case_specs_and_report_checks_do_not_import_the_runner(import_graph):
    for module in ("scheduler.case_reference", "scheduler.suite", "scheduler.cpu_sim", "scheduler.case_feedback"):
        assert "scheduler.case_bench" not in reachable(import_graph, module), module
    assert "scheduler.calibration" not in reachable(import_graph, "scheduler.case_bench")


def test_timing_diagnostics_do_not_import_the_score_estimator(import_graph):
    for module in (
        "scheduler.timing",
        "opsb_core.fast_feedback.common",
        "opsb_core.commands.tools_cmd",
        "opsb_core.services.breakthrough_service",
    ):
        assert "scheduler.estimator" not in reachable(import_graph, module), module


def test_receipt_and_pricing_rules_do_not_import_the_estimator(import_graph):
    for module in (
        "scheduler.ranking",
        "scheduler.close_sweep",
        "scheduler.intent_pricing",
        "scheduler.submit_intent",
        "scheduler.bench_evolution",
        "scheduler.pairwise_anchor",
        "opsb_core.agents.judge_feedback",
    ):
        downstream = reachable(import_graph, module)
        assert {"scheduler.estimator", "scheduler.gate"}.isdisjoint(downstream), module
    assert "scheduler.submit_intent" not in reachable(import_graph, "scheduler.intent_pricing")


def test_calibration_does_not_import_backfill_dispatch(import_graph):
    assert {"scheduler.backfill", "scheduler.npu_scheduler", "scheduler.gate"}.isdisjoint(
        reachable(import_graph, "scheduler.calibration")
    )


def test_case_cache_doctor_does_not_import_command_dispatch(import_graph):
    assert "opsb_core.commands.doctor_cmd" not in reachable(import_graph, "opsb_core.commands.doctor_cases")


def test_driver_session_store_does_not_import_the_launcher(import_graph):
    assert "opsb_core.drivers.base" not in reachable(import_graph, "opsb_core.drivers.session_store")


def test_ledger_note_does_not_import_automatic_recording(import_graph):
    assert "opsb_core.ledger.auto" not in reachable(import_graph, "opsb_core.ledger.note")


def test_run_registry_does_not_import_ledger_retest_presentation(import_graph):
    assert "opsb_core.ledger.retest" not in reachable(import_graph, "opsb_core.services.test_runs")


def test_cannlab_status_does_not_import_the_poll_worker(import_graph):
    assert "opsb_core.services.cannlab_poll" not in reachable(import_graph, "opsb_core.services.cannlab_service")


def test_policy_and_handoff_readers_do_not_depend_on_runtime_orchestration(import_graph):
    for reader, orchestrator in (
        ("agents.compact_window", "agents.manager"),
        ("drivers.availability", "drivers.registry"),
        ("ledger.handoff", "drivers.registry"),
        ("ledger.seed", "guidance.monitor"),
    ):
        assert f"opsb_core.{orchestrator}" not in reachable(import_graph, f"opsb_core.{reader}")
    assert "opsb_core.agents.manager" not in import_graph["opsb_core.agents.sprint"]


def test_agent_bus_and_compaction_policy_do_not_load_the_manager(tmp_path):
    cli_dir = Path(__file__).resolve().parents[1]
    run = """
import sys

sys.path.insert(0, sys.argv[1])
from opsb_core.agents import AgentBusStore, compact_window

assert compact_window.compact_threshold(cfg={}) == 120_000
assert "opsb_core.agents.manager" not in sys.modules
from opsb_core.agents import AgentMeshManager, bus_store, manager

assert AgentBusStore is bus_store.AgentBusStore
assert AgentMeshManager is manager.AgentMeshManager
assert compact_window.compact_threshold is manager.compact_threshold
"""
    subprocess.run([sys.executable, "-c", run, str(cli_dir)], cwd=tmp_path, check=True,
                   capture_output=True, text=True)


def test_driver_availability_and_session_storage_do_not_load_the_registry(tmp_path):
    cli_dir = Path(__file__).resolve().parents[1]
    run = """
import sys

sys.path.insert(0, sys.argv[1])
from opsb_core.drivers import availability, session_store

assert availability.available({"agents": {"available_drivers": ["deepseek"]}}) == ["deepseek"]
assert "opsb_core.drivers.registry" not in sys.modules
from opsb_core.drivers import DRIVER_CLASSES, SessionRecord, VALID_DRIVERS, get_driver, registry

assert SessionRecord is session_store.SessionRecord
assert DRIVER_CLASSES is registry.DRIVER_CLASSES
assert VALID_DRIVERS is availability.VALID_DRIVERS is registry.VALID_DRIVERS
assert VALID_DRIVERS == ("antigravity", "codex", "claude", "pi", "deepseek")
assert get_driver is registry.get_driver
"""
    subprocess.run([sys.executable, "-c", run, str(cli_dir)], cwd=tmp_path, check=True,
                   capture_output=True, text=True)


@pytest.mark.parametrize("first", ["calibration", "estimator"])
def test_estimation_and_calibration_support_independent_cold_imports(tmp_path, first):
    root = Path(__file__).resolve().parents[2]
    run = """
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import scheduler

workspace = Path.cwd()
if sys.argv[2] == "calibration":
    standalone = scheduler.BenchmarkCalibrator(workspace)
    assert "scheduler.estimator" not in sys.modules
    assert standalone.estimator.get_problem_ledger("Example").board_status == "board-unknown"
else:
    scheduler.ScoreEstimator(workspace)
    assert "scheduler.calibration" not in sys.modules

from scheduler import calibration, candidate_revision, estimator, score_state

assert scheduler.ProblemLedger is estimator.ProblemLedger is score_state.ProblemLedger
assert scheduler.resolve_sha is estimator.resolve_sha is candidate_revision.resolve_sha
assert estimator._code_fingerprint is calibration._code_fingerprint
verified_escapes = {"Example": {"proof": True}}
score = estimator.ScoreEstimator(workspace, verified_escapes=verified_escapes)
calibrator = score.get_calibrator()
assert isinstance(calibrator, calibration.BenchmarkCalibrator)
assert calibrator is score.get_calibrator()
assert calibrator.estimator is score
assert calibrator.verified_escapes is verified_escapes
"""
    subprocess.run([sys.executable, "-c", run, str(root), first], cwd=tmp_path, check=True,
                   capture_output=True, text=True)


def test_escape_status_and_close_report_do_not_load_candidate_prediction(tmp_path):
    root = Path(__file__).resolve().parents[2]
    (tmp_path / "opsb.workspace.json").write_text('{"problems":[{"title":"Op","path":"Op"}]}')
    run = """
import sys
from pathlib import Path

sys.path[:0] = [sys.argv[1], str(Path(sys.argv[1]) / "cli")]
from opsb_core.mcp import call_tool

workspace = Path.cwd()
assert call_tool("escape_status", {"problem": "Op"}, workspace)["problem"] == "Op"
assert call_tool("report", {"view": "close"}, workspace)["view"] == "close"
assert "scheduler.estimator" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", run, str(root)], cwd=tmp_path, check=True,
                   capture_output=True, text=True)


def test_opsb_pmu_entrypoint_does_not_load_gate_execution(tmp_path):
    entrypoint = Path(__file__).resolve().parents[1] / "opsb"
    run = """
import runpy
import sys

sys.argv = sys.argv[1:]
try:
    runpy.run_path(sys.argv[0], run_name="__main__")
except SystemExit as exc:
    assert exc.code == 0, exc.code
assert "scheduler.gate" not in sys.modules
assert "scheduler.estimator" not in sys.modules
"""
    subprocess.run(
        [sys.executable, "-c", run, str(entrypoint), "bench", "pmu", "Op",
         "--workspace", str(tmp_path), "--json"],
        cwd=tmp_path, check=True, capture_output=True, text=True,
    )


def test_judge_score_reconstruction_does_not_depend_on_rule_refresh(import_graph):
    downstream = reachable(import_graph, "opsb_core.services.judge_score_fetch")
    assert "opsb_core.services.judge_rules" not in downstream
    assert "opsb_core.services.orphan_receipts" not in downstream
