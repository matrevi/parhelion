from scripts.architecture_audit import directory_naming_issues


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
