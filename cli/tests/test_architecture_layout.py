from scripts.architecture_audit import directory_naming_issues, import_edges, reachable


def test_owned_directory_names_are_lowercase():
    assert directory_naming_issues([
        "sources/parhelion/features/npu_monitor/Monitor.swift",
        "tests/parhelion_tests/fixtures/OriginalName/fixture.json",
        "runtime/npu_runtime/profiler.py",
        "cli/tests/fixtures/Op/README.md",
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
        "cli/tests/fixtures/op conflicts with cli/tests/fixtures/Op on a case-insensitive filesystem",
    ]


def test_prompt_inputs_do_not_import_the_driver_brief():
    graph = import_edges()
    for module in (
        "opsb_core.drivers.startup_pack",
        "opsb_core.memory_v6.war_room",
        "opsb_core.ledger.gitref",
        "opsb_core.services.state_card",
    ):
        assert "opsb_core.drivers.brief" not in reachable(graph, module), module
    assert "opsb_core.services.state_card" not in reachable(graph, "opsb_core.services.state_card_ext")


def test_account_projection_does_not_import_submission_dispatch():
    graph = import_edges()
    for module in ("opsb_core.services.quota_helpers", "opsb_core.services.judge_sync"):
        assert "opsb_core.services.submit_runner" not in reachable(graph, module), module


def test_case_specs_and_report_checks_do_not_import_the_runner():
    graph = import_edges()
    for module in ("scheduler.case_reference", "scheduler.suite", "scheduler.cpu_sim", "scheduler.case_feedback"):
        assert "scheduler.case_bench" not in reachable(graph, module), module
    assert "scheduler.calibration" not in reachable(graph, "scheduler.case_bench")
