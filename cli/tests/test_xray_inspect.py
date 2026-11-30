"""Unit tests for WP1 X-Ray inspection service and MCP handler."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_CLI_DIR = str(Path(__file__).resolve().parents[1])
if _CLI_DIR not in sys.path:
    sys.path.insert(0, _CLI_DIR)

from opsb_core.agents import seat_environment
from opsb_core.agents.bus_store import AgentBusStore
from opsb_core.mcp.handlers_xray import tool_parhelion_inspect
from opsb_core.services.xray_inspect import (
    AIV_L1I_REDLINE_BYTES,
    MAX_BYTES,
    inspect_elf,
    inspect_history_diff,
    inspect_sdk,
    inspect_stage_breakdown,
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _json_len(doc: dict) -> int:
    return len(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _make_workspace_with_repo(tmp_path: Path, title: str = "DemoOp") -> tuple[Path, Path, list[str]]:
    ws = (tmp_path / "ws").resolve()
    repo = ws / title
    repo.mkdir(parents=True)
    (ws / "opsb.workspace.json").write_text(json.dumps({"problems": [{"title": title, "path": title}]}))
    _git(repo, "init", "-b", "main")
    shas: list[str] = []
    for idx in range(3):
        (repo / "kernel.asc").write_text(f"// iter {idx}\nint run_{idx}(int x) {{ return x + {idx}; }}\n")
        hidden = repo / "hidden" / "judge_secret.py"
        hidden.parent.mkdir(exist_ok=True)
        hidden.write_text(f"SECRET_TOKEN_{idx} = 'private-oracle-{idx}'\n")
        _git(repo, "add", ".")
        _git(repo, "-c", "user.name=QA", "-c", "user.email=qa@localhost", "commit", "-m", f"commit {idx}")
        shas.append(_git(repo, "rev-parse", "HEAD"))
    return ws, repo, shas


def test_inspect_elf_unavailable_and_with_artifacts(tmp_path: Path) -> None:
    ws, _, shas = _make_workspace_with_repo(tmp_path)
    empty = inspect_elf(ws, "DemoOp")
    assert empty["kind"] == "elf"
    assert empty["available"] is False
    assert "probe" in empty["suggestion"] or "build_only" in empty["suggestion"]
    assert _json_len(empty) <= MAX_BYTES

    run_dir = ws / "results" / "DemoOp" / shas[-1]
    run_dir.mkdir(parents=True)
    (run_dir / "result.json").write_text(json.dumps({
        "exit_code": 0,
        "kernel_o_count": 2,
        "kernel_o_max_bytes": 65536,
        "kernel_o_max_text_bytes": 28672,
        "phase_a_cpu_sec": 18.5,
        "top_symbols": [
            {"symbol": "_Z10hot_kernelv", "bytes": 18432, "file": "kernel.o"},
            {"symbol": "_Z10cold_entryv", "bytes": 4096, "file": "kernel.o"},
        ],
    }))
    res = inspect_elf(ws, "DemoOp", sha=shas[-1], limit=5)
    assert res["available"] is True
    assert res["aiv_l1i_redline_bytes"] == AIV_L1I_REDLINE_BYTES
    assert res["exceeds_16kb_l1i"] is True
    assert res["top_symbols"][0]["symbol"] == "_Z10hot_kernelv"
    assert res["top_symbols"][0]["exceeds_16kb_l1i"] is True
    assert res["top_symbols"][1]["exceeds_16kb_l1i"] is False
    assert _json_len(res) <= MAX_BYTES


def test_inspect_sdk_search_paged_read_and_rejects_traversal(tmp_path: Path, monkeypatch) -> None:
    sdk_dir = tmp_path / "sdk"
    sdk_dir.mkdir()
    (sdk_dir / "ascend_intrinsics.h").write_text("// AscendC VecAdd intrinsic\n" + ("int x = 1;\n" * 400))
    secret_file = tmp_path / "secret.txt"
    secret_file.write_text("TOP_SECRET_CREDENTIAL")
    (sdk_dir / "escape_link.h").symlink_to(secret_file)

    monkeypatch.setattr("opsb_core.services.xray_inspect._resolve_sdk_mirror_dir", lambda: sdk_dir.resolve())

    # Search finds SDK mirror + templates/hardware + templates/snippets
    hits = inspect_sdk(query="VecAdd", limit=10)
    assert hits["mode"] == "search"
    assert any("ascend_intrinsics.h" in m["path"] for m in hits["matches"])
    assert not any("escape_link" in m["path"] for m in hits["matches"])
    assert _json_len(hits) <= MAX_BYTES

    # Paged read respects <= 3KB limit and supports offset continuation
    p1 = inspect_sdk(path="sdk-mirror/ascend_intrinsics.h")
    assert p1["available"] is True
    assert p1["truncated"] is True
    assert p1["next_offset"] is not None
    assert _json_len(p1) <= MAX_BYTES
    p2 = inspect_sdk(path="sdk-mirror/ascend_intrinsics.h", offset=p1["next_offset"])
    assert p2["available"] is True
    assert len(p1["content"]) + len(p2["content"]) > len(p1["content"])

    # Built-in hardware & snippets templates are readable
    hw_list = inspect_sdk(query="16KB", limit=10)
    assert hw_list["mode"] == "search"
    assert any(m["path"].startswith("hardware/") for m in hw_list["matches"])

    # Reject path traversal, absolute paths, home paths, and symlinks
    for bad in ("../secret.txt", "sdk-mirror/../secret.txt", "/etc/passwd", "~/secret", "sdk-mirror/escape_link.h"):
        with pytest.raises(ValueError):
            inspect_sdk(path=bad)


def test_inspect_history_diff_public_only_best_board_and_budget(tmp_path: Path) -> None:
    ws, repo, shas = _make_workspace_with_repo(tmp_path)

    # Add a large commit to test patch truncation within MAX_BYTES
    (repo / "kernel.asc").write_text("\n".join(f"int line_{i} = {i}; // payload" for i in range(400)) + "\n")
    (repo / "hidden" / "judge_secret.py").write_text("SUPER_HIDDEN_VALUE = 99999\n")
    _git(repo, "add", ".")
    _git(repo, "-c", "user.name=QA", "-c", "user.email=qa@localhost", "commit", "-m", "big public + hidden")
    head_sha = _git(repo, "rev-parse", "HEAD")

    # Write a passing receipt so base_sha="best" resolves to shas[0]
    (ws / "results").mkdir(exist_ok=True)
    (ws / "results" / "submit-queue-outcome.jsonl").write_text(
        json.dumps({"title": "DemoOp", "sha": shas[0], "status": "Pass", "official_score": 88.5, "submission_id": "s1"})
        + "\n"
    )

    log_view = inspect_history_diff(ws, "DemoOp", limit=10)
    assert log_view["mode"] == "log"
    assert len(log_view["commits"]) == 4
    assert "judge_secret" not in json.dumps(log_view)
    assert _json_len(log_view) <= MAX_BYTES

    diff_view = inspect_history_diff(ws, "DemoOp", base_sha="best", sha=head_sha)
    assert diff_view["mode"] == "diff"
    assert diff_view["base_source"] == "best"
    assert diff_view["base_sha"] == shas[0][:12]
    assert diff_view["public_files_changed"] == ["kernel.asc"]
    assert "SUPER_HIDDEN_VALUE" not in diff_view["patch"]
    assert "judge_secret" not in json.dumps(diff_view)
    assert diff_view["truncated"] is True
    assert _json_len(diff_view) <= MAX_BYTES


def test_inspect_stage_breakdown_merges_pmu_cold3_and_report(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "ph"))
    ws, _, shas = _make_workspace_with_repo(tmp_path)
    sha = shas[-1]

    run_dir = ws / "results" / "DemoOp" / sha
    bench_dir = run_dir / "bench-runs" / "run-probe-1"
    bench_dir.mkdir(parents=True)
    (run_dir / "result.json").write_text(json.dumps({
        "exit_code": 0,
        "cold3_stats": {
            "first_iter_us": 28.0,
            "warm_median_us": 12.0,
            "cold_3run_mean_us": 17.33,
            "cold_spread_median_us": 16.0,
        },
    }))
    (run_dir / "validation.log").write_text(
        "EXTENDED_PASSED\n"
        "aiv_mte2_ratio=0.72 aiv_vec_ratio=0.18 aiv_mte3_ratio=0.11 aiv_scalar_ratio=0.09\n"
    )
    (bench_dir / "report.json").write_text(json.dumps({
        "run_id": "run-probe-1",
        "problem": "DemoOp",
        "sha": sha,
        "level": "probe",
        "formal": False,
        "finished_at": "2026-11-30T10:00:00Z",
        "cases": [
            {"id": "c_fast", "status": "PASS", "min_us": 8.0, "first_iter_us": 10.0},
            {"id": "c_slow", "status": "PASS", "min_us": 55.0, "first_iter_us": 80.0},
            {"id": "c_mid", "status": "PASS", "min_us": 22.0, "first_iter_us": 26.0},
        ],
    }))

    res = inspect_stage_breakdown(ws, "DemoOp", sha=sha, top_n=2)
    assert res["kind"] == "stage_breakdown"
    assert res["available"] is True
    assert res["report_run"]["run_id"] == "run-probe-1"
    assert res["cold_vs_warm"]["first_iter_us"] == 28.0
    assert res["cold_vs_warm"]["warm_median_us"] == 12.0
    assert [c["case"] for c in res["slowest_cases"]] == ["c_slow", "c_mid"]
    assert res["slowest_cases"][0]["cold_us"] == 80.0
    assert _json_len(res) <= MAX_BYTES


def test_handler_parhelion_inspect_scoping_and_validation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "ph"))
    ws, _, _ = _make_workspace_with_repo(tmp_path, title="OpAlpha")
    AgentBusStore(ws).create_agent({
        "agent_id": "cod-alpha",
        "driver": "codex",
        "problem": "OpAlpha",
        "status": "working",
    })

    # Invalid kind -> ValueError
    with pytest.raises(ValueError, match="kind"):
        tool_parhelion_inspect({"kind": "invalid"}, ws)

    # Worker omits problem -> auto-filled from bus record
    auto = tool_parhelion_inspect(
        {"kind": "history_diff", "_worker_request": True, "_caller_agent_id": "cod-alpha"},
        ws,
    )
    assert auto["problem"] == "OpAlpha"
    assert auto["available"] is True

    # Worker queries another problem -> PermissionError
    with pytest.raises(PermissionError):
        tool_parhelion_inspect(
            {"kind": "elf", "problem": "OpBeta", "_worker_request": True, "_caller_agent_id": "cod-alpha"},
            ws,
        )

    # Worker without agent_id -> PermissionError
    with pytest.raises(PermissionError):
        tool_parhelion_inspect({"kind": "elf", "problem": "OpAlpha", "_worker_request": True}, ws)

    # kind="sdk" does not require problem even for workers
    sdk_res = tool_parhelion_inspect(
        {"kind": "sdk", "query": "16KB", "_worker_request": True, "_caller_agent_id": "cod-alpha"},
        ws,
    )
    assert sdk_res["kind"] == "sdk"
    assert sdk_res["mode"] == "search"

    # Orchestrator without problem on non-sdk kind -> ValueError
    with pytest.raises(ValueError, match="problem"):
        tool_parhelion_inspect({"kind": "elf"}, ws)


def test_inspect_elf_nm_parsing_and_empty_stage_breakdown(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "ph"))
    ws, _, shas = _make_workspace_with_repo(tmp_path)
    run_dir = ws / "results" / "DemoOp" / shas[-1]
    run_dir.mkdir(parents=True)
    (run_dir / "demo_kernel.o").write_bytes(b"\x7fELF" + b"\x00" * 64)

    monkeypatch.setattr("opsb_core.services.xray_inspect.shutil.which", lambda name: "/usr/bin/llvm-nm" if name == "llvm-nm" else None)
    nm_stdout = (
        "0000000000000000 0000000000004800 T _Z12heavy_kernelv\n"
        "0000000000004800 0000000000001000 t _Z10small_helpv\n"
    )
    real_run = subprocess.run

    def fake_nm_run(cmd, *a, **kw):
        if cmd and cmd[0] == "/usr/bin/llvm-nm":
            return subprocess.CompletedProcess(cmd, 0, stdout=nm_stdout, stderr="")
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr("opsb_core.services.xray_inspect.subprocess.run", fake_nm_run)

    elf = inspect_elf(ws, "DemoOp", sha=shas[-1], limit=5)
    assert elf["available"] is True
    assert elf["exceeds_16kb_l1i"] is True
    assert elf["top_symbols"][0]["symbol"] == "_Z12heavy_kernelv"
    assert elf["top_symbols"][0]["bytes"] == 0x4800
    assert elf["top_symbols"][1]["bytes"] == 0x1000
    assert elf["top_symbols"][1]["exceeds_16kb_l1i"] is False
    assert _json_len(elf) <= MAX_BYTES

    # Empty stage breakdown returns available=False with suggestion
    stage = inspect_stage_breakdown(ws, "DemoOp", sha=shas[-1])
    assert stage["available"] is False
    assert "probe" in stage["suggestion"]
    assert _json_len(stage) <= MAX_BYTES

    # SDK list mode works cleanly with no query or path
    listed = inspect_sdk(limit=10)
    assert listed["mode"] == "list"
    assert listed["available"] is True
    assert _json_len(listed) <= MAX_BYTES

    # History diff with base_sha="board" and no board receipts falls back gracefully to log mode
    fb = inspect_history_diff(ws, "DemoOp", base_sha="board", limit=5)
    assert fb["mode"] == "log"
    assert "note" in fb
    assert _json_len(fb) <= MAX_BYTES
