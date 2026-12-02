from scripts.architecture_audit import directory_naming_issues


def test_directory_names_follow_their_toolchain_conventions():
    assert directory_naming_issues([
        "Sources/Parhelion/Features/NpuMonitor/Monitor.swift",
        "Tests/ParhelionTests/Fixtures/OriginalName/fixture.json",
        "runtime/npu_runtime/profiler.py",
        "cli/tests/fixtures/Op/README.md",
        "docs/v4.2/research/notes.md",
        "tools/codex-seat/Dockerfile",
    ]) == []

    issues = directory_naming_issues([
        "Sources/Parhelion/core/Decoder.swift",
        "scheduler/SharedRules/gate.py",
        "cli/opsb-core/app.py",
        "docs/Benchmarks/notes.md",
        "TESTS/ParhelionTests/Unit.swift",
    ])
    assert issues == [
        "Sources/Parhelion/core must use PascalCase",
        "TESTS must use the SwiftPM root Tests",
        "cli/opsb-core must use lowercase snake_case",
        "docs/Benchmarks must be lowercase",
        "scheduler/SharedRules must use lowercase snake_case",
    ]


def test_directory_names_reject_case_collisions_in_fixtures():
    issues = directory_naming_issues([
        "cli/tests/fixtures/Op/report.json",
        "cli/tests/fixtures/op/README.md",
    ])
    assert issues == [
        "cli/tests/fixtures/op conflicts with cli/tests/fixtures/Op on a case-insensitive filesystem",
    ]
