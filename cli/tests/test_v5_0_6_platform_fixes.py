"""Regression tests for Parhelion v5.0.6 platform fixes.

Covers:
1. `parhelion_elf_cold3_check` / `_load_run_artifacts` falling back to `latest-bench.json` ->
   `bench-runs/<run_id>/report.json["build_metrics"]` for `probe` / `build_only` Codex workers,
   and `runtime/npu-test.py` persisting `kernel_o_*` stats into `result-build.json`.
2. Seeding fresh `parhelion_sprint_start` (`replace` / `solo` / `architect`) worktrees from the
   current board-champion passing SHA when available locally, without clobbering existing worktrees
   or failing when the board SHA is unavailable locally.
3. Adaptive sub-100 us repeat boost (`3 -> 7` ONLY for `<100 us` timed cases, keeping `>=100 us`
   at `3` and untimed `wa-repro`/`hidden-final` at `1`) plus spike-trimmed CV in `verdicts.cv()`.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CLI_DIR = REPO_ROOT / "cli"
RUNTIME_DIR = REPO_ROOT / "runtime" / "npu_runtime"
for _p in (str(REPO_ROOT), str(CLI_DIR), str(RUNTIME_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from opsb_core.agents.adapters import BaseWorkerAdapter  # noqa: E402
from opsb_core.agents.manager import AgentMeshManager  # noqa: E402
from opsb_core.agents.sprint import start_sprint  # noqa: E402
from opsb_core.drivers.brief import (  # noqa: E402
    prepare_session_worktree,
    resolve_board_champion_sha,
)
from opsb_core.fast_feedback.elf_guard import evaluate_elf_guard  # noqa: E402
from scheduler import cpu_build  # noqa: E402
from scheduler import suite as suites  # noqa: E402
from scheduler import verdicts  # noqa: E402

import case_batch  # noqa: E402
import device_broker  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Parhelion Test",
        "GIT_AUTHOR_EMAIL": "test@parhelion.local",
        "GIT_COMMITTER_NAME": "Parhelion Test",
        "GIT_COMMITTER_EMAIL": "test@parhelion.local",
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=True, env=env,
    ).stdout.strip()


def _init_problem_repo(ws: Path, title: str = "DemoOp") -> tuple[Path, str]:
    repo = ws / title
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    (repo / "CMakeLists.txt").write_text("cmake_minimum_required(VERSION 3.16)\n", encoding="utf-8")
    (repo / "run.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (repo / "kernel.asc").write_text("// baseline v0\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    sha0 = _git(repo, "rev-parse", "HEAD")
    manifest = {
        "contest_id": "test-contest",
        "git_owner": "winbeau",
        "problems": [{"title": title, "slug": title.lower(), "path": title, "repo_slug": f"accel-{title.lower()}"}],
    }
    (ws / "opsb.workspace.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return repo, sha0


class _StubAdapter(BaseWorkerAdapter):
    def __init__(self, workspace: Path, worktree: Path, driver_kind: str, agent_id: str, log_path: Path) -> None:
        super().__init__(workspace, worktree, driver_kind, agent_id, log_path)
        self.turns: list[str] = []

    def send_turn(self, prompt: str, on_event=None) -> str:
        self.turns.append(prompt)
        return "ok"


# ---------------------------------------------------------------------------
# Fix 1: ELF guard fallback to latest-bench.json -> report.json["build_metrics"]
#        and npu-test.py build_only persistence
# ---------------------------------------------------------------------------

def test_elf_guard_reads_probe_latest_bench_build_metrics_without_result_json(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_problem_repo(ws, "NeighborListPbcFixedK")
    sha = "4d19819" + "0" * 33
    sha_dir = ws / "results" / "NeighborListPbcFixedK" / sha
    run_dir = sha_dir / "bench-runs" / "probe-run-01"
    run_dir.mkdir(parents=True)
    report = {
        "run_id": "probe-run-01",
        "level": "probe",
        "formal": False,
        "exit_code": 0,
        "finished_at": "2026-11-30T20:00:00+00:00",
        "build_metrics": [
            {
                "tree": "repo",
                "candidate": True,
                "compile_sec": 21.4,
                "template_instantiations": 6,
                "kernel_o_count": 2,
                "kernel_o_sum_bytes": 162000,
                "kernel_o_max_bytes": 150864,
            }
        ],
    }
    (run_dir / "report.json").write_text(json.dumps(report), encoding="utf-8")
    (sha_dir / "latest-bench.json").write_text(json.dumps({
        "run_id": "probe-run-01",
        "formal": False,
        "finished_at": "2026-11-30T20:00:00+00:00",
        "report": str(run_dir / "report.json"),
    }), encoding="utf-8")

    res = evaluate_elf_guard(ws, "NeighborListPbcFixedK", sha=sha)
    assert res["status"] == "ok"
    assert res["metrics"]["has_telemetry"] is True
    assert res["metrics"]["kernel_o_max_bytes"] == 150864
    assert res["metrics"]["kernel_o_sum_bytes"] == 162000
    assert res["metrics"]["kernel_o_count"] == 2
    assert res["metrics"]["phase_a_cpu_sec"] == 21.4
    assert any(a["code"] == "ELF_OBJECT_BLOAT" and a["severity"] == "info" for a in res["alerts"])

    # Verify the MCP tool wrapper returns the same populated ELF metrics.
    from opsb_core.mcp.tools import call_tool
    mcp_res = call_tool("parhelion_elf_cold3_check", {"problem": "NeighborListPbcFixedK", "sha": sha}, ws)
    assert mcp_res["elf_guard"]["metrics"]["kernel_o_max_bytes"] == 150864
    assert mcp_res["elf_guard"]["status"] == "ok"


def test_elf_guard_merges_bench_build_metrics_when_result_build_lacks_binary_stats(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    _init_problem_repo(ws, "PatchEmbedOverlap")
    sha = "91d8077" + "a" * 33
    sha_dir = ws / "results" / "PatchEmbedOverlap" / sha
    run_dir = sha_dir / "bench-runs" / "probe-run-02"
    run_dir.mkdir(parents=True)
    # Legacy Codex build_only wrote result-build.json with phase_a_cpu_sec only (no kernel_o_*).
    (sha_dir / "result-build.json").write_text(json.dumps({
        "title": "PatchEmbedOverlap",
        "sha": sha,
        "exit_code": 0,
        "build_only": True,
        "phase_a_cpu_sec": 17.5,
        "finished_at": "2026-11-30T19:50:00+00:00",
    }), encoding="utf-8")
    (run_dir / "report.json").write_text(json.dumps({
        "run_id": "probe-run-02",
        "level": "probe",
        "formal": False,
        "exit_code": 0,
        "finished_at": "2026-11-30T19:55:00+00:00",
        "build_metrics": {
            "kernel_o_count": 1,
            "kernel_o_max_bytes": 121248,
            "kernel_o_total_bytes": 121248,
            "kernel_o_files": {"kernel.asc.o": 121248},
        },
    }), encoding="utf-8")
    (sha_dir / "latest-bench.json").write_text(json.dumps({
        "run_id": "probe-run-02",
        "report": str(run_dir / "report.json"),
    }), encoding="utf-8")

    res = evaluate_elf_guard(ws, "PatchEmbedOverlap", sha=sha)
    assert res["status"] == "ok"
    assert res["metrics"]["has_telemetry"] is True
    assert res["metrics"]["kernel_o_max_bytes"] == 121248
    assert res["metrics"]["kernel_o_sum_bytes"] == 121248
    assert res["metrics"]["phase_a_cpu_sec"] == 17.5
    assert res["metrics"]["largest_objects"] == {"kernel.asc.o": 121248}
    assert any(a["code"] == "ELF_OBJECT_WARN" and a["severity"] == "info" for a in res["alerts"])


def test_npu_test_template_build_only_persists_kernel_o_stats_to_result_build_json(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    repo, sha = _init_problem_repo(ws, "FFT3DBatchComplex")
    _git(repo, "remote", "add", "origin", "https://gitcode.com/winbeau/accel-fft3dbatchcomplex.git")

    npu_test_path = REPO_ROOT / "runtime" / "npu-test.py"
    spec = importlib.util.spec_from_file_location("test_v506_npu_test", str(npu_test_path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Verify both remote scripts remain syntactically valid Python.
    compile(mod.REMOTE_TEMPLATE, "<REMOTE_TEMPLATE>", "exec")
    compile(mod.REMOTE_3PHASE, "<REMOTE_3PHASE>", "exec")
    assert "kernel_o_max_bytes" in mod.REMOTE_TEMPLATE
    assert "KERNEL_BINARY_STATS" in mod.REMOTE_TEMPLATE

    fake_metrics = {
        "layout": "template",
        "phase_a_cpu_sec": 19.3,
        "soc": "ascend910b3",
        "build_only": True,
        "kernel_o_count": 2,
        "kernel_o_max_bytes": 109360,
        "kernel_o_sum_bytes": 122000,
        "kernel_o_max_text_bytes": 18432,
        "kernel_o_files": {"kernel.asc.o": 109360, "main.asc.o": 12640},
        "max_hot_symbol_bytes": 12000,
        "top_symbols": [{"symbol": "fft3d_kernel", "bytes": 12000, "file": "kernel.asc.o"}],
        "template_instantiations": 4,
    }
    monkeypatch.setattr(cpu_build, "run", lambda *args, **kwargs: None)
    monkeypatch.setattr(mod, "_stream_remote", lambda script, cfg, dest, log_base, stream: (0, fake_metrics))
    orig_check_output = subprocess.check_output
    monkeypatch.setattr(
        mod.subprocess,
        "check_output",
        lambda cmd, **kw: "username=u\npassword=p\n" if cmd[:2] == ["git", "credential"] else orig_check_output(cmd, **kw),
    )

    res = mod.run_3phase_validation(
        title="FFT3DBatchComplex",
        sha_override=sha,
        build_only=True,
        workspace=ws,
        stream_stdout=False,
    )
    assert res["exit_code"] == 0
    assert res["kernel_o_max_bytes"] == 109360
    assert res["kernel_o_sum_bytes"] == 122000
    assert res["kernel_o_files"] == {"kernel.asc.o": 109360, "main.asc.o": 12640}

    persisted = json.loads((ws / "results" / "FFT3DBatchComplex" / sha / "result-build.json").read_text(encoding="utf-8"))
    assert persisted["kernel_o_max_bytes"] == 109360
    assert persisted["kernel_o_count"] == 2
    assert persisted["kernel_o_max_text_bytes"] == 18432
    assert persisted["template_instantiations"] == 4

    guard = evaluate_elf_guard(ws, "FFT3DBatchComplex", sha=sha)
    assert guard["status"] == "ok"
    assert guard["metrics"]["kernel_o_max_bytes"] == 109360
    assert guard["metrics"]["largest_objects"]["kernel.asc.o"] == 109360


# ---------------------------------------------------------------------------
# Fix 2: Seed fresh sprint worktrees from current board-champion passing SHA
# ---------------------------------------------------------------------------

def test_worktree_seeds_fresh_replace_solo_architect_from_board_champion(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    repo, sha_stale = _init_problem_repo(ws, "MeshEdgeMessagePassing")

    # Commit two improvements on a separate worktree branch (simulating sprint-dataflow).
    wt_df = repo / ".worktrees" / "sprint-dataflow"
    _git(repo, "worktree", "add", "-b", "sprint-dataflow", str(wt_df), "HEAD")
    (wt_df / "kernel.asc").write_text("// v1 score 35\n", encoding="utf-8")
    _git(wt_df, "commit", "-am", "v1")
    sha_v1 = _git(wt_df, "rev-parse", "HEAD")

    (wt_df / "kernel.asc").write_text("// v2 board champion 48.5\n", encoding="utf-8")
    _git(wt_df, "commit", "-am", "v2 champion")
    sha_champ = _git(wt_df, "rev-parse", "HEAD")

    # Also commit a newer failing WA commit on another branch to ensure WA is never chosen.
    wt_bad = repo / ".worktrees" / "sprint-bad"
    _git(repo, "worktree", "add", "-b", "sprint-bad", str(wt_bad), sha_champ)
    (wt_bad / "kernel.asc").write_text("// broken WA\n", encoding="utf-8")
    _git(wt_bad, "commit", "-am", "broken")
    sha_wa = _git(wt_bad, "rev-parse", "HEAD")

    # Main repo HEAD stays stale at sha_stale.
    assert _git(repo, "rev-parse", "HEAD") == sha_stale

    results_dir = ws / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / "score-snapshot.json").write_text(json.dumps({
        "MeshEdgeMessagePassing": {
            "status": "Pass",
            "submission_id": "sub-champ",
            "score": 48.5,
            "rank": 12,
        }
    }), encoding="utf-8")
    outcomes = [
        {"title": "MeshEdgeMessagePassing", "sha": sha_v1, "submission_id": "sub-v1",
         "status": "Pass", "score": 35.0, "official_score": 35.0, "beat_board": True,
         "submitted_at": "2026-11-30T18:00:00+00:00"},
        {"title": "MeshEdgeMessagePassing", "sha": sha_champ, "submission_id": "sub-champ",
         "status": "Pass", "score": 48.5, "official_score": 48.5, "beat_board": True,
         "submitted_at": "2026-11-30T19:00:00+00:00"},
        {"title": "MeshEdgeMessagePassing", "sha": sha_wa, "submission_id": "sub-wa",
         "status": "Wrong Answer", "score": 0, "official_score": 0.0, "beat_board": False,
         "submitted_at": "2026-11-30T20:00:00+00:00"},
    ]
    (results_dir / "submit-queue-outcome.jsonl").write_text(
        "\n".join(json.dumps(r) for r in outcomes) + "\n", encoding="utf-8"
    )

    assert resolve_board_champion_sha(ws, "MeshEdgeMessagePassing", repo) == sha_champ

    mgr = AgentMeshManager(adapter_factory=lambda w, wt, drv, aid, lp: _StubAdapter(w, wt, drv, aid, lp))
    monkeypatch.setattr(
        mgr,
        "_cached_doctor",
        lambda: {"diagnostics": [{"kind": "deepseek", "installed": True, "binary_path": "/bin/echo", "auth_ok": True}]},
    )

    # 1. Fresh solo seat starts at board champion.
    solo_res = start_sprint(mgr, ws, driver="deepseek", mode="solo", problems=["MeshEdgeMessagePassing"])
    solo_wt = Path(mgr._store(ws).get_agent(solo_res["assignments"][0]["agent_id"])["worktree"])
    assert _git(solo_wt, "rev-parse", "HEAD") == sha_champ

    # 2. Fresh architect seat starts at board champion.
    arch_res = start_sprint(mgr, ws, driver="deepseek", role="architect", problems=["MeshEdgeMessagePassing"])
    arch_wt = Path(mgr._store(ws).get_agent(arch_res["assignments"][0]["agent_id"])["worktree"])
    assert _git(arch_wt, "rev-parse", "HEAD") == sha_champ

    # 3. Fresh replace seat starts at board champion.
    rep_res = start_sprint(mgr, ws, driver="deepseek", replace=["MeshEdgeMessagePassing"])
    rep_wt = Path(mgr._store(ws).get_agent(rep_res["replaced"][0]["agent_id"])["worktree"])
    assert _git(rep_wt, "rev-parse", "HEAD") == sha_champ

    mgr.stop_all()


def test_prepare_worktree_preserves_existing_dirty_worktree_and_falls_back_on_missing_sha(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    repo, sha0 = _init_problem_repo(ws, "RevINNorm")

    # Create an existing worktree at sha0 with uncommitted edits.
    existing_wt = prepare_session_worktree(ws, "RevINNorm", track_name="sprint-solo")
    assert _git(existing_wt, "rev-parse", "HEAD") == sha0
    (existing_wt / "kernel.asc").write_text("// dirty uncommitted work\n", encoding="utf-8")
    (existing_wt / "wip_notes.h").write_text("// keep me\n", encoding="utf-8")

    # Add a newer board champion commit on another branch.
    other_wt = repo / ".worktrees" / "sprint-other"
    _git(repo, "worktree", "add", "-b", "sprint-other", str(other_wt), sha0)
    (other_wt / "kernel.asc").write_text("// champion\n", encoding="utf-8")
    _git(other_wt, "commit", "-am", "champion")
    sha_champ = _git(other_wt, "rev-parse", "HEAD")

    results_dir = ws / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    (results_dir / "score-snapshot.json").write_text(json.dumps({
        "RevINNorm": {"status": "Pass", "score": 61.2, "sha": sha_champ},
    }), encoding="utf-8")

    # Reusing sprint-solo MUST preserve its HEAD and uncommitted work untouched.
    reused = prepare_session_worktree(ws, "RevINNorm", track_name="sprint-solo")
    assert reused == existing_wt
    assert _git(reused, "rev-parse", "HEAD") == sha0
    assert (reused / "kernel.asc").read_text(encoding="utf-8") == "// dirty uncommitted work\n"
    assert (reused / "wip_notes.h").is_file()

    # If score-snapshot points to a remote-only commit missing locally, fall back cleanly to HEAD.
    (results_dir / "score-snapshot.json").write_text(json.dumps({
        "RevINNorm": {"status": "Pass", "score": 99.0, "sha": "f" * 40},
    }), encoding="utf-8")
    fallback_wt = prepare_session_worktree(ws, "RevINNorm", track_name="sprint-replace-1")
    assert _git(fallback_wt, "rev-parse", "HEAD") == sha0


# ---------------------------------------------------------------------------
# Fix 3: Adaptive sub-100 us repeats + spike-trimmed CV in verdicts
# ---------------------------------------------------------------------------

FAKE_ADAPTIVE_SAMPLE = r'''#!{python}
import os, sys
from pathlib import Path
out = os.fdopen(int(os.environ["OPSB_BATCH_FD"]), "w", buffering=1)
for line in sys.stdin:
    timed, path = line.rstrip("\n").split(" ", 1)
    p = Path(path)
    (p / "output" / "y.bin").write_bytes(b"\x01\x02\x03\x04")
    us = 0.0
    for token in os.path.basename(os.path.dirname(path)).split("_"):
        kind, _, value = token.partition("-")
        if kind == "us":
            us = float(value)
    out.write(f"0 {{us + (100.0 if p.name.startswith('warm') else 0.0)}}\n")
'''

FAKE_ADAPTIVE_ENGINE = r'''
import json, os, sys
from pathlib import Path
index, case = int(sys.argv[1]), Path(sys.argv[2])
base = case / os.environ["FAKE_BEHAVIORS"].split(",")[index]
base.mkdir()
(base / "case.desc").write_text("desc")
(base / "input").mkdir()
(base / "y.npy").write_bytes(b"\x01\x02\x03\x04")
(case / "parts.json").write_text(json.dumps([{"path": str(base), "tolerances": {"y": {}}}]))
'''


@pytest.fixture
def adaptive_broker_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (tmp_path / "broker").mkdir()
    short = Path(tempfile.mkdtemp(prefix="pb506-", dir="/tmp"))
    link = short / "b"
    link.symlink_to(tmp_path / "broker")
    sample = tmp_path / "sample"
    sample.write_text(FAKE_ADAPTIVE_SAMPLE.format(python=sys.executable), encoding="utf-8")
    sample.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("OPSB_BROKER_DIR", str(link))
    monkeypatch.setenv("OPSB_TICKET_DIR", str(tmp_path / "tickets"))
    monkeypatch.setenv("OPSB_BROKER_IDLE", "60")
    want = types.SimpleNamespace(dtype="uint8", nbytes=4)
    fake_np = types.ModuleType("numpy")
    fake_np.load = lambda path, **kw: want
    fake_np.fromfile = lambda path, dtype=None: Path(path).read_bytes()
    monkeypatch.setitem(sys.modules, "numpy", fake_np)
    yield types.SimpleNamespace(tmp=tmp_path, sock=link / "broker.sock", lock=tmp_path / "device.lock", sample=sample)
    info = device_broker._exchange(link / "broker.sock", {"op": "hello"})
    if info:
        device_broker._exchange(link / "broker.sock", {"op": "drain"})
        try:
            os.kill(info["pid"], signal.SIGKILL)
        except OSError:
            pass
    shutil.rmtree(short, ignore_errors=True)


def test_adaptive_fast_case_boosts_under_100us_keeps_slow_at_3_and_untimed_at_1(adaptive_broker_env, monkeypatch):
    env = adaptive_broker_env
    repo = env.tmp / "repo"
    (repo / "build-casebench").mkdir(parents=True)
    shutil.copy(env.sample, repo / "build-casebench/sample")
    (env.tmp / "reference_cases.py").write_text(FAKE_ADAPTIVE_ENGINE, encoding="utf-8")
    monkeypatch.setenv("FAKE_BEHAVIORS", "us-15,us-150,us-10")

    selected = [
        {"id": "01", "timed": True},
        {"id": "02", "timed": True},
        {"id": "local/wa-deadbeef-00", "timed": False, "origin": "wa-repro"},
    ]
    cfg = {
        "lock": str(env.lock),
        "device": "0",
        "timeout": 5,
        "title": "BucketPackMask",
        "sha": "a" * 40,
        "run_id": "r" * 32,
        "selected": selected,
        "warmup": 1,
        "repeats": 3,
        **suites.fast_case_policy(3),
    }
    work = env.tmp / "work"
    work.mkdir()
    plans = case_batch.prepare(repo, cfg, work, lambda p: None)

    # Timed cases allocate 8 (even) symlink slots; untimed wa-repro allocates only 1 slot and 0 warmups.
    assert len(plans[0]["parts"][0]["runs"]) == 8
    assert len(plans[1]["parts"][0]["runs"]) == 8
    assert len(plans[2]["parts"][0]["runs"]) == 1 and plans[2]["parts"][0]["warm"] == []

    batch = case_batch.execute_batch(repo, cfg, plans)
    assert batch["broker"] is True

    compare = lambda got, want, tol, strict: {"pass": got == b"\x01\x02\x03\x04"}
    fast_res = case_batch.verify(plans[0], cfg, compare)
    slow_res = case_batch.verify(plans[1], cfg, compare)
    wa_res = case_batch.verify(plans[2], cfg, compare)

    assert fast_res["status"] == "PASS" and fast_res["device_us"] == [15.0] * 8
    assert slow_res["status"] == "PASS" and slow_res["device_us"] == [150.0] * 3
    assert len(plans[1]["parts"][0]["runs"]) == 3  # keep_executed trimmed unexecuted slots
    assert wa_res["status"] == "PASS" and wa_res["device_us"] == []


def test_adaptive_fast_case_fallback_lane_matches_broker(adaptive_broker_env, monkeypatch):
    env = adaptive_broker_env
    repo = env.tmp / "repo-lane"
    (repo / "build-casebench").mkdir(parents=True)
    shutil.copy(env.sample, repo / "build-casebench/sample")
    (env.tmp / "reference_cases.py").write_text(FAKE_ADAPTIVE_ENGINE, encoding="utf-8")
    monkeypatch.setenv("FAKE_BEHAVIORS", "us-20,us-250")
    monkeypatch.setattr(case_batch, "ensure_broker", lambda cfg, src, companions=None: None)

    cfg = {
        "lock": str(env.lock),
        "device": "0",
        "timeout": 5,
        "title": "SlidingWindowGather",
        "sha": "b" * 40,
        "run_id": "s" * 32,
        "selected": [{"id": "01", "timed": True}, {"id": "02", "timed": True}],
        "warmup": 1,
        "repeats": 3,
        **suites.fast_case_policy(3),
    }
    work = env.tmp / "work-lane"
    work.mkdir()
    plans = case_batch.prepare(repo, cfg, work, lambda p: None)
    batch = case_batch.execute_batch(repo, cfg, plans)
    assert batch["broker"] is False

    compare = lambda got, want, tol, strict: {"pass": got == b"\x01\x02\x03\x04"}
    assert case_batch.verify(plans[0], cfg, compare)["device_us"] == [20.0] * 8
    assert case_batch.verify(plans[1], cfg, compare)["device_us"] == [250.0] * 3


def test_verdicts_spike_trimmed_cv_prevents_sub20us_false_noisy():
    # Real sub-20us case with 7 adaptive repeats and 1-2 dispatch spikes (+2 us).
    before = {"min_us": 4.0, "device_us": [4.0, 4.02, 6.1, 4.01, 4.0, 4.03, 4.01]}
    after = {"min_us": 2.0, "device_us": [2.0, 2.01, 4.2, 2.0, 4.1, 2.02, 2.01]}
    assert verdicts.cv(before["device_us"]) < verdicts.NOISY_CV
    assert verdicts.cv(after["device_us"]) < verdicts.NOISY_CV
    call = verdicts.paired(before, after)
    assert call is not None
    assert call["verdict"] == "improved"
    assert call["noisy"] is False
    assert verdicts.summarize({"01": call})["improved"] == ["01"]

    # Genuinely jittery 7-sample distribution still triggers noisy=True.
    jittery = [2.0, 2.3, 2.6, 2.9, 3.2, 3.5, 4.0]
    assert verdicts.cv(jittery) > verdicts.NOISY_CV

    # 3-sample runs keep untrimmed CV behavior.
    assert verdicts.cv([2.0, 4.0, 2.0]) > verdicts.NOISY_CV
    assert suites.fast_case_policy(3) == {"fast_case_us": 100.0, "fast_case_repeats": 8}
    assert suites.fast_case_policy(9) == {"fast_case_us": 100.0, "fast_case_repeats": 9}
