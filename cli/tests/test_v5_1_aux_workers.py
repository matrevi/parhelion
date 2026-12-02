"""Comprehensive v5.1.0 regression tests covering WP-1 through WP-4.

- WP-1: Per-role model routing, `opsb driver role-model`, per-(driver, model) quota circuit breaker,
  heterogeneous self-driver aux spawns, bus_store.model migration, hot-mesh model field, bench_calibrator sprint role.
- WP-2: OS Seatbelt read-only file-write* rules, driver read-only flags, WORKER_SUBROLES & SUBROLE_DENIED hardening.
- WP-3: `parhelion_suite_propose` append-only/oracle/cap gate, KB anti-poisoning gate, doc_scout citation & daily cap,
  aux concurrency cap (`max_aux_workers`), idle TTL reaper, and `guidance.calibrator` trigger helper.
- WP-4: Dedicated seat branch validation (`codex-architect-*`) and `wa_repro` 2/2 auto-cold & retest-bypass fix.
"""
from __future__ import annotations

import argparse
import datetime
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = CLI_DIR.parent
for _p in (str(CLI_DIR), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from opsb_core import config as _cfg  # noqa: E402
from opsb_core.agents.adapters import AcpWorkerAdapter, BaseWorkerAdapter, CodexWorkerAdapter  # noqa: E402
from opsb_core.agents.bus_store import AgentBusStore  # noqa: E402
from opsb_core.agents.candidate_publish import is_dedicated_seat_branch, publish_candidate  # noqa: E402
from opsb_core.agents.manager import AgentMeshManager  # noqa: E402
from opsb_core.agents.sprint import start_sprint  # noqa: E402
from opsb_core.commands.driver_mcp_cmd import register_driver_and_mcp_subcommands  # noqa: E402
from opsb_core.drivers import availability, registry  # noqa: E402
from opsb_core.guidance import calibrator as guid_calibrator  # noqa: E402
from opsb_core.guidance import dossier, scout as guid_scout  # noqa: E402
from opsb_core.ledger import retest  # noqa: E402
from opsb_core.mcp.tools import (  # noqa: E402
    SUBROLE_DENIED,
    WORKER_SUBROLES,
    call_tool,
    list_tool_schemas,
    tool_allowed,
    worker_subrole,
)
from opsb_core.worker_access import readonly_seatbelt_rules  # noqa: E402


class _FakeAdapter(BaseWorkerAdapter):
    def send_turn(self, prompt: str, on_event=None) -> str:
        return "done"


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
         "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args],
        text=True,
    ).strip()


def _make_workspace(tmp_path: Path, problem: str = "DemoOp", *, with_reference: bool = False) -> tuple[Path, Path, str]:
    ws = (tmp_path / "contest").resolve()
    repo = ws / problem
    repo.mkdir(parents=True)
    (ws / "results").mkdir(parents=True)
    (ws / "opsb.workspace.json").write_text(
        json.dumps({"problems": [{"title": problem, "path": problem, "difficulty": 2}]}),
        encoding="utf-8",
    )
    (repo / "kernel.asc").write_text("// baseline\n", encoding="utf-8")
    if with_reference:
        (repo / "sample.py").write_text("# sample\n", encoding="utf-8")
        (repo / "main.asc").write_text("// main\n", encoding="utf-8")
        (repo / "reference.py").write_text(
            "CASES = [\n"
            "    {'id': '01', 'name': 'small', 'params': {'n': 16, 'scale': 1.0}, 'seed': 1},\n"
            "]\n"
            "def make_inputs(params, seed=0):\n"
            "    n = int(params['n'])\n"
            "    scale = float(params.get('scale', 1.0))\n"
            "    if n <= 0 or n > 100000:\n"
            "        raise ValueError('invalid n')\n"
            "    return ([float(i) * scale for i in range(n)],)\n"
            "def reference(xs):\n"
            "    return [x * 2.0 for x in xs]\n",
            encoding="utf-8",
        )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "baseline")
    sha = _git(repo, "rev-parse", "HEAD")
    return ws, repo, sha


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    ph = tmp_path / "parhelion_home"
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("PARHELION_HOME", str(ph))
    return ph


# =====================================================================
# WP-1: Per-Role Model Routing, CLI, & (driver, model) Circuit Breaker
# =====================================================================

def test_wp1_resolve_role_target_precedence_aliases_and_fallback(isolated_env: Path) -> None:
    cfg = {
        "active_driver": "antigravity",
        "worker_models": {
            "antigravity": "gemini-4-neon-high",
            "deepseek": "DeepSeek V4.1 Flash",
            "codex": "gpt-6.2-sol",
        },
        "agents": {
            "role_models": {
                "scout": {
                    "driver": "deepseek",
                    "model": "DeepSeek V4.1 Flash",
                    "fallback": [
                        {"driver": "antigravity", "model": "gemini-4-hydrogen"},
                        {"driver": "antigravity", "model": "luna"},
                    ],
                },
                "bench_calibrator": {
                    "driver": "deepseek",
                    "model": "DeepSeek V4.1 Flash",
                    "fallback": [{"driver": "antigravity", "model": "gemini-4-hydrogen"}],
                },
            }
        },
    }
    # 1. Explicit driver + model wins unconditionally
    assert registry.resolve_role_target("scout", "codex", "gpt-6.2-astra", cfg=cfg) == ("codex", "gpt-6.2-astra")
    # 2. Primary role target resolved & aliases normalized
    assert registry.resolve_role_target("doc_scout", cfg=cfg) == ("deepseek", "DeepSeek V4.1 Flash")
    assert registry.resolve_role_target("bench-author", cfg=cfg) == ("deepseek", "DeepSeek V4.1 Flash")
    assert registry.resolve_role_target("calibration", cfg=cfg) == ("deepseek", "DeepSeek V4.1 Flash")
    # 3. Suspended primary (driver:model) walks to first non-suspended fallback
    assert registry.resolve_role_target(
        "scout", suspended={"deepseek:DeepSeek V4.1 Flash"}, cfg=cfg
    ) == ("antigravity", "gemini-4-hydrogen")
    # 4. Suspending Neon High does NOT block Hydrogen fallback!
    assert registry.resolve_role_target(
        "scout", suspended={"deepseek:DeepSeek V4.1 Flash", "antigravity:gemini-4-neon-high"}, cfg=cfg
    ) == ("antigravity", "gemini-4-hydrogen")
    # 5. Suspending Hydrogen walks to luna
    assert registry.resolve_role_target(
        "scout", suspended={"deepseek:DeepSeek V4.1 Flash", "antigravity:gemini-4-hydrogen"}, cfg=cfg
    ) == ("antigravity", "luna")
    # 6. Respects available_drivers filter
    assert registry.resolve_role_target(
        "scout", available_drivers={"antigravity"}, cfg=cfg
    ) == ("antigravity", "gemini-4-hydrogen")
    # 7. Explicit driver matches role fallback model for that driver
    assert registry.resolve_role_target("scout", explicit_driver="antigravity", cfg=cfg) == ("antigravity", "gemini-4-hydrogen")
    # 8. Empty role_models falls back to v5.0.6 worker_models
    empty_cfg = {"active_driver": "antigravity", "worker_models": {"antigravity": "gemini-4-neon-high"}, "agents": {"role_models": {}}}
    assert registry.resolve_role_target("scout", cfg=empty_cfg) == ("antigravity", "gemini-4-neon-high")


def test_wp1_driver_role_model_cli(isolated_env: Path, capsys: pytest.CaptureFixture[str]) -> None:
    parser = argparse.ArgumentParser(prog="opsb")
    sub = parser.add_subparsers(dest="cmd", required=True)
    register_driver_and_mcp_subcommands(sub)

    args = parser.parse_args(["driver", "role-model", "scout", "deepseek", "DeepSeek V4.1 Flash", "--json"])
    assert args.func(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True and out["role"] == "scout" and out["driver"] == "deepseek"

    args = parser.parse_args(["driver", "role-model", "--json"])
    assert args.func(args) == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["role_models"]["scout"]["model"] == "DeepSeek V4.1 Flash"

    args = parser.parse_args(["driver", "role-model", "doc_scout", "--clear", "--json"])
    assert args.func(args) == 0
    cleared = json.loads(capsys.readouterr().out)
    assert cleared["cleared"] is True and "scout" not in cleared["role_models"]


def test_wp1_per_model_suspension_isolation_and_heterogeneous_aux_spawn(isolated_env: Path, tmp_path: Path) -> None:
    ws, _, _ = _make_workspace(tmp_path)
    availability.set_available(["antigravity", "deepseek", "codex"])
    registry.select_active_driver("antigravity")
    registry.select_worker_model("antigravity", "gemini-4-neon-high")

    mgr = AgentMeshManager(adapter_factory=_FakeAdapter)
    try:
        # 1. Strike worker on active_driver without _sprint is still blocked even with distinct model
        with pytest.raises(ValueError, match="Self-dispatch blocked"):
            mgr.spawn_agent(ws, driver="antigravity", model="gemini-4-hydrogen", role_label="worker", task="strike")

        # 2. Aux worker on active_driver with SAME model as orchestrator is blocked
        with pytest.raises(ValueError, match="Self-dispatch blocked"):
            mgr.spawn_agent(ws, driver="antigravity", model="gemini-4-neon-high", role_label="scout", task="same model")

        # 3. Aux worker on active_driver with DISTINCT cheap model is ALLOWED!
        res = mgr.spawn_agent(
            ws, driver="antigravity", model="gemini-4-hydrogen", role_label="scout",
            problem="DemoOp", worktree_mode="readonly", task="check docs",
        )
        assert res["ok"] is True
        aid = res["agent"]["agent_id"]
        assert res["agent"]["model"] == "gemini-4-hydrogen"

        # Hot mesh carries model field
        hot = mgr.build_hot_mesh(ws)
        row = next(w for w in hot["workers"] if w["agent_id"] == aid)
        assert row["model"] == "gemini-4-hydrogen"

        # 4. Neon High quota/capacity fault suspends ONLY antigravity:gemini-4-neon-high
        sus = mgr.suspend_target(ws, "antigravity", "gemini-4-neon-high", "429 individual quota reached")
        assert sus["key"] == "antigravity:gemini-4-neon-high"
        assert mgr.is_target_suspended(ws, "antigravity", "gemini-4-neon-high") is True
        assert mgr.is_target_suspended(ws, "antigravity", "gemini-4-hydrogen") is False
        assert mgr.is_target_suspended(ws, "antigravity", "luna") is False
        assert aid not in sus["stopped"]

        # 5. Auth/billing fault suspends WHOLE driver (both Neon High and Hydrogen)
        sus_auth = mgr.suspend_target(ws, "antigravity", "gemini-4-neon-high", "401 invalid api key")
        assert sus_auth["key"] == "antigravity"
        assert mgr.is_target_suspended(ws, "antigravity", "gemini-4-hydrogen") is True
        assert mgr.is_target_suspended(ws, "antigravity", "luna") is True
    finally:
        mgr.stop_all()


def test_wp1_bus_store_idempotent_model_migration(isolated_env: Path, tmp_path: Path) -> None:
    ws, _, _ = _make_workspace(tmp_path)
    store1 = AgentBusStore(ws)
    # Simulate a legacy DB missing the `model` column by recreating a table without it
    conn = sqlite3.connect(str(store1.db_path))
    conn.execute("DROP TABLE agents")
    conn.execute(
        "CREATE TABLE agents (agent_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, driver TEXT NOT NULL, "
        "role_label TEXT NOT NULL DEFAULT 'worker', problem TEXT NOT NULL DEFAULT '', "
        "worktree TEXT NOT NULL DEFAULT '', worktree_mode TEXT NOT NULL DEFAULT 'isolated', "
        "branch TEXT NOT NULL DEFAULT '', native_session_id TEXT NOT NULL DEFAULT '', "
        "status TEXT NOT NULL DEFAULT 'idle', pid INTEGER, pgid INTEGER, turn_count INTEGER NOT NULL DEFAULT 0, "
        "unread_for_orch INTEGER NOT NULL DEFAULT 0, last_tool TEXT NOT NULL DEFAULT '', "
        "last_summary TEXT NOT NULL DEFAULT '', last_commit_sha TEXT NOT NULL DEFAULT '', "
        "error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL, "
        "last_active_epoch REAL NOT NULL, last_msg_epoch REAL NOT NULL DEFAULT 0, last_msg_dir TEXT NOT NULL DEFAULT '')"
    )
    conn.commit()
    conn.close()

    store2 = AgentBusStore(ws)
    rec = store2.create_agent({"agent_id": "dsh-123456", "driver": "deepseek", "model": "DeepSeek V4.1 Flash"})
    assert rec["model"] == "DeepSeek V4.1 Flash"
    assert store2.get_agent("dsh-123456")["model"] == "DeepSeek V4.1 Flash"


def test_wp1_sprint_bench_calibrator_readonly_mode(isolated_env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws, repo, _ = _make_workspace(tmp_path)
    availability.set_available(["deepseek"])
    mgr = AgentMeshManager(adapter_factory=_FakeAdapter)
    monkeypatch.setattr(mgr, "_cached_doctor", lambda: {
        "active_driver": "antigravity",
        "diagnostics": [{"kind": "deepseek", "installed": True, "binary_path": "dsh", "auth_ok": True}],
    })
    try:
        res = start_sprint(mgr, ws, driver="deepseek", problems=["DemoOp"], role="bench_calibrator")
        assert res["ok"] is True
        slot = res["assignments"][0]
        assert slot["role"] == "bench_calibrator" and slot["state"] == "started"
        rec = mgr._store(ws).get_agent(slot["agent_id"])
        assert rec["worktree_mode"] == "readonly"
        assert Path(rec["worktree"]).resolve() == repo.resolve()
        # No .worktrees/sprint-calibrator created
        assert not (repo / ".worktrees" / "sprint-calibrator").exists()
    finally:
        mgr.stop_all()


# =====================================================================
# WP-2: OS Seatbelt Read-Only Sandbox & Subrole Hardening
# =====================================================================

def test_wp2_readonly_seatbelt_rules_and_driver_flags(isolated_env: Path, tmp_path: Path) -> None:
    ws, repo, _ = _make_workspace(tmp_path)
    mirror = tmp_path / "docs_mirror"
    (mirror / "web").mkdir(parents=True)

    # Isolated strike worker gets no write-deny rules
    assert readonly_seatbelt_rules(ws, worktree_mode="isolated", role_label="worker", repo_dir=repo) == []

    # Scout gets deny on workspace + bench-specs + .agents, allow on mirror/web + /tmp
    scout_rules = "\n".join(readonly_seatbelt_rules(
        ws, worktree_mode="readonly", role_label="scout", repo_dir=repo, docs_mirror=mirror, parhelion=isolated_env,
    ))
    assert f'(deny file-write* (subpath "{ws.resolve()}"))' in scout_rules
    assert "bench-specs" in scout_rules
    assert f'(allow file-write* (subpath "{(mirror / "web").resolve()}"))' in scout_rules
    assert '(allow file-write* (subpath "/tmp"))' in scout_rules

    # bench_calibrator denies repo & bench-specs
    cal_rules = "\n".join(readonly_seatbelt_rules(
        ws, worktree_mode="readonly", role_label="bench_calibrator", repo_dir=repo, parhelion=isolated_env,
    ))
    assert f'(deny file-write* (subpath "{repo.resolve()}"))' in cal_rules
    assert "bench-specs" in cal_rules

    # knowledge denies repo, .agents, and direct writes to hardware/snippets/bugs, allows staging/knowledge
    kb_rules = "\n".join(readonly_seatbelt_rules(
        ws, worktree_mode="readonly", role_label="knowledge", repo_dir=repo, parhelion=isolated_env,
    ))
    for pillar in ("hardware", "snippets", "bugs"):
        assert f'(deny file-write* (subpath "{(isolated_env / pillar).resolve()}"))' in kb_rules
    assert "staging/knowledge" in kb_rules and "(allow file-write*" in kb_rules

    # Driver adapters reflect readonly mode
    codex_ro = CodexWorkerAdapter(ws, repo, "codex", "cod-ro1", tmp_path / "c.log", worktree_mode="readonly", role_label="bench_calibrator")
    codex_rw = CodexWorkerAdapter(ws, repo, "codex", "cod-rw1", tmp_path / "c2.log", worktree_mode="isolated", role_label="worker")
    assert codex_ro._codex_sandbox == "read-only"
    assert codex_rw._codex_sandbox == "workspace-write"
    acp_ro = AcpWorkerAdapter(ws, repo, "deepseek", "dsh-ro1", tmp_path / "d.log", worktree_mode="readonly", role_label="scout")
    assert acp_ro.is_readonly is True


def test_wp2_subrole_permissions_and_aliases(isolated_env: Path, tmp_path: Path) -> None:
    ws, _, _ = _make_workspace(tmp_path)
    assert "bench_calibrator" in WORKER_SUBROLES
    # bench_calibrator denied submit/escape mutations, allowed diagnose/test/suite_propose
    assert {"parhelion_submit_gate", "parhelion_escape_rebind", "parhelion_escape_reproducer"} <= SUBROLE_DENIED["bench_calibrator"]
    assert tool_allowed("parhelion_suite_propose", "bench_calibrator") is True
    assert tool_allowed("parhelion_suite_propose", "orchestrator") is True
    assert tool_allowed("parhelion_suite_propose", "worker") is False
    assert tool_allowed("parhelion_suite_propose", "scout") is False
    assert tool_allowed("parhelion_suite_propose", "knowledge") is False
    assert tool_allowed("parhelion_submit_gate", "bench_calibrator") is False
    assert tool_allowed("parhelion_bench_diagnose", "bench_calibrator") is True
    assert tool_allowed("parhelion_test", "bench_calibrator") is True

    # scout denied kb_record, test, submit_gate, suite_propose
    assert {"parhelion_kb_record", "parhelion_test", "parhelion_submit_gate", "parhelion_suite_propose"} <= SUBROLE_DENIED["scout"]
    assert tool_allowed("parhelion_note", "scout") is True
    assert tool_allowed("parhelion_kb_query", "scout") is True

    # legacy bench-author & calibration bus records map to bench_calibrator subrole
    store = AgentBusStore(ws)
    store.create_agent({"agent_id": "dsh-cal01", "driver": "deepseek", "role_label": "bench-author", "problem": "DemoOp"})
    store.create_agent({"agent_id": "dsh-cal02", "driver": "deepseek", "role_label": "calibration", "problem": "DemoOp"})
    assert worker_subrole(ws, "dsh-cal01") == "bench_calibrator"
    assert worker_subrole(ws, "dsh-cal02") == "bench_calibrator"


# =====================================================================
# WP-3: Gated Aux Loops (suite_propose, KB anti-poisoning, scout, caps)
# =====================================================================

def test_wp3_suite_propose_gates_caps_and_oracle_check(isolated_env: Path, tmp_path: Path) -> None:
    ws, _, _ = _make_workspace(tmp_path, with_reference=True)
    store = AgentBusStore(ws)
    store.create_agent({"agent_id": "dsh-cal1", "driver": "deepseek", "role_label": "bench_calibrator", "problem": "DemoOp"})

    # 1. Valid append-only local/* proposal passes oracle sanity check & stamps provenance
    res = call_tool(
        "parhelion_suite_propose",
        {
            "problem": "DemoOp",
            "rationale": "Add medium shape to close calibration coverage gap",
            "receipt_id": "rcpt-101",
            "variants": [
                {"id": "local/cal-01", "base": "01", "params": {"n": 32}},
                {"id": "local/cal-02", "base": "01", "params": {"n": 64}},
            ],
        },
        ws,
        role="bench_calibrator",
        agent_id="dsh-cal1",
    )
    assert res["ok"] is True and res["added"] == ["local/cal-01", "local/cal-02"]
    assert res["oracle_check"]["checked"] is True and res["oracle_check"]["variants_verified"] == 2
    from scheduler import suite as suites
    loaded = suites.load_suite(ws, "DemoOp")
    assert all(v["origin"] == "bench-calibrator" and v["perf"] is False and v["receipt"] == "rcpt-101"
               for v in loaded["variants"])

    # 2. Rejects non-local/* ID
    with pytest.raises(ValueError, match="local/"):
        call_tool(
            "parhelion_suite_propose",
            {"problem": "DemoOp", "rationale": "bad id", "variants": [{"id": "01", "base": "01"}]},
            ws, role="bench_calibrator", agent_id="dsh-cal1",
        )

    # 3. Rejects suite mutation fields (weights / repeats)
    with pytest.raises(ValueError, match="Append-only gate"):
        call_tool(
            "parhelion_suite_propose",
            {"problem": "DemoOp", "rationale": "hack weights",
             "variants": [{"id": "local/cal-bad", "base": "01", "weights": {"01": 99.0}}]},
            ws, role="bench_calibrator", agent_id="dsh-cal1",
        )

    # 4. Rejects >4 variants per call
    with pytest.raises(ValueError, match="At most 4"):
        call_tool(
            "parhelion_suite_propose",
            {"problem": "DemoOp", "rationale": "too many",
             "variants": [{"id": f"local/many-{i}", "base": "01", "params": {"n": 16 + i}} for i in range(5)]},
            ws, role="bench_calibrator", agent_id="dsh-cal1",
        )

    # 5. Rejects perf=True without residual justification
    with pytest.raises(ValueError, match="residual"):
        call_tool(
            "parhelion_suite_propose",
            {"problem": "DemoOp", "rationale": "just checking",
             "variants": [{"id": "local/cal-perf", "base": "01", "params": {"n": 24}, "perf": True}]},
            ws, role="bench_calibrator", agent_id="dsh-cal1",
        )

    # 6. Oracle sanity check rejects invalid/non-finite variant without bumping suite_version
    ver_before = suites.load_suite(ws, "DemoOp")["suite_version"]
    with pytest.raises(ValueError, match="Oracle sanity check"):
        call_tool(
            "parhelion_suite_propose",
            {"problem": "DemoOp", "rationale": "bad param",
             "variants": [{"id": "local/cal-oom", "base": "01", "params": {"n": -5}}]},
            ws, role="bench_calibrator", agent_id="dsh-cal1",
        )
    assert suites.load_suite(ws, "DemoOp")["suite_version"] == ver_before

    # 7. Enforces per-problem <=20 total local/* cap
    for batch in range(4):
        call_tool(
            "parhelion_suite_propose",
            {"problem": "DemoOp", "rationale": f"batch {batch}",
             "variants": [{"id": f"local/cap-{batch}-{i}", "base": "01", "params": {"n": 100 + batch * 4 + i}} for i in range(4)]},
            ws, role="bench_calibrator", agent_id="dsh-cal1",
        )
    # Now 2 + 16 = 18 local variants exist; proposing 3 more (>20) must fail
    with pytest.raises(ValueError, match="cap exceeded"):
        call_tool(
            "parhelion_suite_propose",
            {"problem": "DemoOp", "rationale": "over 20",
             "variants": [{"id": f"local/over-{i}", "base": "01", "params": {"n": 80 + i}} for i in range(3)]},
            ws, role="bench_calibrator", agent_id="dsh-cal1",
        )


def test_wp3_suite_propose_cap_excludes_other_origins(isolated_env: Path, tmp_path: Path) -> None:
    from scheduler import suite as suites

    ws, _, _ = _make_workspace(tmp_path, with_reference=True)
    store = AgentBusStore(ws)
    store.create_agent({"agent_id": "dsh-cal1", "driver": "deepseek", "role_label": "bench_calibrator", "problem": "DemoOp"})
    manual = [{"id": f"local/manual-{i}", "base": "01", "params": {"n": 100 + i}} for i in range(25)]
    manual[0]["origin"] = "scaffold"
    initial = suites.load_suite(ws, "DemoOp")
    suites.write_suite(ws, "DemoOp", {**initial, "variants": manual})
    proposed = [{"id": f"local/cal-{i}", "base": "01", "params": {"n": 200 + i}} for i in range(21)]

    for start in range(0, 20, 4):
        result = call_tool(
            "parhelion_suite_propose",
            {"problem": "DemoOp", "rationale": "Expand calibration coverage", "variants": proposed[start:start + 4]},
            ws, role="bench_calibrator", agent_id="dsh-cal1",
        )
        assert result["ok"] and result["count"] == 4

    with pytest.raises(ValueError, match=r"20 existing \+ 1 proposed > 20"):
        call_tool(
            "parhelion_suite_propose",
            {"problem": "DemoOp", "rationale": "Expand calibration coverage", "variants": proposed[20:]},
            ws, role="bench_calibrator", agent_id="dsh-cal1",
        )
    variants = suites.load_suite(ws, "DemoOp")["variants"]
    assert [v["id"] for v in variants] == [v["id"] for v in manual + proposed[:20]]
    assert sum(v.get("origin") == "bench-calibrator" for v in variants) == 20


def test_wp3_kb_anti_poisoning_quarantine_and_promotion_block(isolated_env: Path, tmp_path: Path) -> None:
    ws, _, real_sha = _make_workspace(tmp_path)
    store = AgentBusStore(ws)
    store.create_agent({
        "agent_id": "agy-kb1", "driver": "antigravity", "model": "gemini-4-hydrogen",
        "role_label": "knowledge", "problem": "DemoOp",
    })

    # 1. Fabricated SHA is rejected for knowledge harvester
    with pytest.raises(ValueError, match="anti-poisoning gate"):
        call_tool(
            "parhelion_kb_record",
            {
                "pillar": "community", "title": "Fake Win", "summary": "Hallucinated speedup",
                "problem": "DemoOp", "sha": "deadbeef1234567", "verdict": "win", "delta_raw": 12.0,
            },
            ws, role="knowledge", agent_id="agy-kb1",
        )

    # 2. Claimed online_receipt not present in submit-queue-outcome.jsonl is rejected even if git SHA exists
    with pytest.raises(ValueError, match="online_receipt"):
        call_tool(
            "parhelion_kb_record",
            {
                "pillar": "hardware", "title": "Fake Receipt Law", "summary": "Not in outcome ledger",
                "problem": "DemoOp", "sha": real_sha, "verdict": "win", "delta_raw": 8.0,
                "evidence_class": "online_receipt",
            },
            ws, role="knowledge", agent_id="agy-kb1",
        )

    # 3. Real git SHA succeeds, forced to status="unverified", stamped with author_role/author_model
    rec = call_tool(
        "parhelion_kb_record",
        {
            "pillar": "community", "title": "Verified Real Draft", "summary": "Extracted from real commit",
            "problem": "DemoOp", "sha": real_sha, "verdict": "win", "delta_raw": 9.5,
        },
        ws, role="knowledge", agent_id="agy-kb1",
    )
    assert rec["ok"] is True
    entry = rec["entry"]
    assert entry["status"] == "unverified"
    assert entry.get("author_role") == "kb_harvester"
    assert entry.get("author_model") == "gemini-4-hydrogen"
    # Never citable in guide cards while unverified
    assert dossier.citable(entry) is False

    # 4. Knowledge worker is BLOCKED from promoting unverified -> verified via parhelion_kb_feedback
    with pytest.raises(PermissionError, match="cannot promote"):
        call_tool(
            "parhelion_kb_feedback",
            {
                "entry_id": entry["id"], "problem": "DemoOp", "sha": real_sha,
                "verdict": "win", "delta_raw": 6.0,
            },
            ws, role="knowledge", agent_id="agy-kb1",
        )

    # 5. Orchestrator CAN promote it to verified
    promoted = call_tool(
        "parhelion_kb_feedback",
        {
            "entry_id": entry["id"], "problem": "DemoOp", "sha": real_sha,
            "verdict": "win", "delta_raw": 6.0,
        },
        ws, role="orchestrator",
    )
    assert promoted["ok"] is True and promoted["entry"]["status"] == "verified"


def test_wp3_doc_scout_citation_gate_and_daily_cap(isolated_env: Path, tmp_path: Path) -> None:
    ws, repo, _ = _make_workspace(tmp_path)
    store = AgentBusStore(ws)
    store.create_agent({"agent_id": "dsh-sc1", "driver": "deepseek", "role_label": "scout", "problem": "DemoOp"})

    # 1. Missing citation rejected
    bad_cite = call_tool(
        "parhelion_note",
        {"type": "insight", "claim": "Use DataCopyPad", "why": "general memory", "actionable_next": "try 32B align"},
        ws, role="scout", agent_id="dsh-sc1",
    )
    assert bad_cite["ok"] is False and "cite" in bad_cite["error"].lower()

    # 2. Missing actionable_next rejected
    bad_next = call_tool(
        "parhelion_note",
        {"type": "insight", "claim": "Use DataCopyPad", "why": "https://www.hiascend.com/doc/datacopypad"},
        ws, role="scout", agent_id="dsh-sc1",
    )
    assert bad_next["ok"] is False and "actionable_next" in bad_next["error"]

    # 3. Verifiable https:// URL accepted
    ok_url = call_tool(
        "parhelion_note",
        {
            "type": "insight", "claim": "DataCopyPad supports non-32B tail",
            "why": "Official guide https://www.hiascend.com/doc/datacopypad section 2.1",
            "actionable_next": "Replace scalar tail copy with DataCopyPad; expect -15% on case 01",
        },
        ws, role="scout", agent_id="dsh-sc1",
    )
    assert ok_url["ok"] is True and ok_url["written"] is True

    # 4. Verifiable local disk file accepted
    doc_file = repo / "ascend_guide.md"
    doc_file.write_text("# guide\n", encoding="utf-8")
    ok_file = call_tool(
        "parhelion_note",
        {
            "type": "insight", "claim": "Static UB avoids TPipe overhead",
            "why": f"See {doc_file}:1",
            "actionable_next": "Remove TPipe ctor on S_SMALL_CORE; verify cold3 spread drops",
        },
        ws, role="scout", agent_id="dsh-sc1",
    )
    assert ok_file["ok"] is True and ok_file["written"] is True

    # 5. Daily cap (max_per_problem_per_day) enforced in guidance.scout.due
    now = datetime.datetime(2026, 11, 30, 12, 0, tzinfo=datetime.timezone.utc)
    s_cfg = {"scout": {"enabled": True, "min_interval_minutes": 10, "max_per_problem_per_day": 2}}
    stuck = {"class": "scale_mismatch", "signal": "400x"}
    log_path = guid_scout._log_path(ws)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text(
        "\n".join([
            json.dumps({"event": "requested", "problem": "DemoOp", "key": "k1",
                        "ts": (now - datetime.timedelta(hours=3)).isoformat()}),
            json.dumps({"event": "requested", "problem": "DemoOp", "key": "k2",
                        "ts": (now - datetime.timedelta(hours=1)).isoformat()}),
        ]) + "\n",
        encoding="utf-8",
    )
    assert guid_scout.due(ws, "DemoOp", stuck, None, "k3", now, s_cfg) == ""
    s_cfg["scout"]["max_per_problem_per_day"] = 3
    assert guid_scout.due(ws, "DemoOp", stuck, None, "k3", now, s_cfg) == "scale_mismatch"


def test_wp3_aux_concurrency_cap_idle_reaper_and_calibrator_trigger(isolated_env: Path, tmp_path: Path) -> None:
    ws, _, _ = _make_workspace(tmp_path)
    availability.set_available(["deepseek", "antigravity"])
    registry.select_active_driver("antigravity")
    cfg = _cfg.ConfigRepository.load()
    cfg["agents"] = {**(cfg.get("agents") or {}), "max_aux_workers": 2}
    cfg["guidance"] = {
        **(cfg.get("guidance") or {}),
        "scout": {"idle_ttl_minutes": 10},
        "calibrator": {"enabled": True, "auto_spawn": False, "trigger_residual_pts": 3.0, "idle_ttl_minutes": 15},
    }
    _cfg.ConfigRepository.save(cfg)

    mgr = AgentMeshManager(adapter_factory=_FakeAdapter)
    try:
        r1 = mgr.spawn_agent(ws, driver="deepseek", role_label="scout", problem="DemoOp", worktree_mode="readonly", task="s1")
        r2 = mgr.spawn_agent(ws, driver="deepseek", role_label="bench_calibrator", problem="DemoOp", worktree_mode="readonly", task="c1")
        # 3rd aux worker hits max_aux_workers=2
        with pytest.raises(RuntimeError, match="Auxiliary worker limit reached"):
            mgr.spawn_agent(ws, driver="deepseek", role_label="knowledge", problem="DemoOp", worktree_mode="readonly", task="k1")

        # Idle TTL reaper stops idle scout past 10m TTL, leaving fresh calibrator alive
        store = mgr._store(ws)
        ids = [r["agent"]["agent_id"] for r in (r1, r2)]
        deadline = time.monotonic() + 3
        while any(store.get_agent(agent)["status"] != "idle" for agent in ids) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert all(store.get_agent(agent)["status"] == "idle" for agent in ids)
        now = time.time()
        store.update_agent(r1["agent"]["agent_id"], status="idle", last_active_epoch=now - 700)
        store.update_agent(r2["agent"]["agent_id"], status="idle", last_active_epoch=now - 60)
        reaped = mgr.reap_idle_aux_workers(ws, now_epoch=now, cfg=cfg)
        assert reaped == [r1["agent"]["agent_id"]]
        assert store.get_agent(r1["agent"]["agent_id"])["status"] == "stopped"
        assert store.get_agent(r2["agent"]["agent_id"])["status"] == "idle"

        # Now slot freed -> 3rd aux spawn succeeds
        r3 = mgr.spawn_agent(ws, driver="deepseek", role_label="knowledge", problem="DemoOp", worktree_mode="readonly", task="k1")
        assert r3["ok"] is True

        # Calibrator trigger detects residual >= 3.0 and escape_lock, does NOT auto-spawn when auto_spawn=False
        cal_path = ws / "results" / "DemoOp" / "calibration.json"
        cal_path.parent.mkdir(parents=True, exist_ok=True)
        cal_path.write_text(json.dumps({"escape_lock": True, "last_residual_pts": -4.2, "unpaired_bucket_count": 2}))
        step_res = guid_calibrator.step(mgr, ws, "DemoOp", cfg=cfg)
        assert step_res["triggered"] is True
        assert "escape_lock" in step_res["reasons"]
        assert step_res["spawned"] == []  # auto_spawn is False by default
        # Immediate repeat blocked by cooldown
        step_again = guid_calibrator.step(mgr, ws, "DemoOp", cfg=cfg)
        assert step_again["triggered"] is False and step_again["skipped"] == "cooldown"
    finally:
        mgr.stop_all()


# =====================================================================
# WP-4: Two Live Production Bug Fixes
# =====================================================================

def test_wp4_dedicated_seat_branch_accepts_agent_spawn_branches(tmp_path: Path) -> None:
    # Direct helper checks
    for good in ("sprint-solo", "exp/foo", "codex-architect-95ee", "codex-worker-af71", "antigravity-solo-12ab", "deepseek-scout-1a2b"):
        assert is_dedicated_seat_branch(good) is True
    assert is_dedicated_seat_branch("custom-seat-track", assigned_branch="custom-seat-track") is True
    for bad in ("main", "master", "HEAD", "develop", "release", "", "refs/heads/codex-architect-95ee"):
        assert is_dedicated_seat_branch(bad) is False
        assert is_dedicated_seat_branch(bad, assigned_branch=bad) is False

    # End-to-end publish_candidate with `codex-architect-95ee` branch
    origin, contest, guest = tmp_path / "origin.git", tmp_path / "contest", tmp_path / "guest"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _git(tmp_path, "init", "-q", "-b", "main", str(contest))
    (contest / "kernel.asc").write_text("base\n", encoding="utf-8")
    _git(contest, "add", "kernel.asc")
    _git(contest, "commit", "-qm", "base")
    _git(contest, "remote", "add", "origin", str(origin))
    _git(contest, "push", "-q", "origin", "main")
    base = _git(contest, "rev-parse", "HEAD")

    _git(tmp_path, "clone", "-q", "--no-local", str(contest), str(guest))
    _git(guest, "switch", "-qc", "codex-architect-95ee")
    (guest / "kernel.asc").write_text("improved\n", encoding="utf-8")
    _git(guest, "commit", "-qam", "arch change")
    cand = _git(guest, "rev-parse", "HEAD")
    bundle = tmp_path / "cand.bundle"
    _git(guest, "bundle", "create", str(bundle), "refs/heads/codex-architect-95ee", "^" + base)

    out = publish_candidate(
        contest, bundle, branch="codex-architect-95ee", base_sha=base, candidate_sha=cand,
        editable=lambda p: p == "kernel.asc", assigned_branch="codex-architect-95ee",
    )
    assert out["sha"] == cand and out["branch"] == "codex-architect-95ee"
    assert _git(origin, "rev-parse", "refs/heads/codex-architect-95ee") == cand


def test_wp4_escape_lock_2_of_2_auto_cold_and_retest_bypass(isolated_env: Path, tmp_path: Path) -> None:
    from scheduler import case_bench, wa_repro

    ws, repo, bad_sha = _make_workspace(tmp_path, problem="NeighborListPbcFixedK", with_reference=True)
    # Seed an official formal report so wa_repro.apply can plan variants
    sid = "sub-neighbor-001"
    seed_dir = ws / "results" / "NeighborListPbcFixedK" / bad_sha / "bench-runs" / "seed0"
    seed_dir.mkdir(parents=True)
    (seed_dir / "report.json").write_text(json.dumps({
        "run_id": "seed0", "title": "NeighborListPbcFixedK", "sha": bad_sha,
        "formal": True, "level": "standard", "finished_at": "2026-11-30T01:00:00+00:00",
        "cases": [{"id": "01", "source": "official", "status": "PASS", "min_us": 12.0,
                   "seed": 1, "params": {"n": 16, "scale": 1.0}}],
    }))
    receipt = {
        "title": "NeighborListPbcFixedK", "submission_id": sid, "sha": bad_sha,
        "status": "Wrong Answer", "score": 0, "submitted_at": "2026-11-30T02:00:00+00:00",
    }
    applied = wa_repro.apply(ws, "NeighborListPbcFixedK", receipt, like={"id": "01"}, repo=repo)
    assert applied["applied"] is True
    vids = applied["entry"]["variants"]
    assert len(vids) == wa_repro.SEEDS

    def _write_final_run(run_id: str, finished_at: str, *, reuse_session: bool) -> None:
        rdir = ws / "results" / "NeighborListPbcFixedK" / bad_sha / "bench-runs" / run_id
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "report.json").write_text(json.dumps({
            "run_id": run_id, "title": "NeighborListPbcFixedK", "sha": bad_sha,
            "formal": True, "level": "final", "finished_at": finished_at,
            "settings": {"reuse_session": reuse_session},
            "cases": [{"id": vid, "source": "variant", "status": "PASS", "key": f"k-{vid}"} for vid in vids],
        }))

    # Reproduce the exact production bug: 2/2 warm formal final runs (reuse_session=True)
    _write_final_run("r1", "2026-11-30T03:00:00+00:00", reuse_session=True)
    _write_final_run("r2", "2026-11-30T04:00:00+00:00", reuse_session=True)
    view = wa_repro.status(ws, "NeighborListPbcFixedK", sid, bad_sha)
    assert view["state"] == "pending" and view["pass_runs"] == 2 and not view["session_reuse_off"]
    step_txt = wa_repro.next_step(view)
    assert "2/2 formal final runs passed every variant" in step_txt
    assert "reuse_session=false" in step_txt

    # 1. wa_repro signals both needs_repro_run & needs_cold_repro
    assert wa_repro.needs_repro_run(ws, "NeighborListPbcFixedK", bad_sha) is True
    assert wa_repro.needs_cold_repro(ws, "NeighborListPbcFixedK", bad_sha) is True

    # 2. retest.intercept MUST NOT cache-hit a pending escape-lock final run!
    tr_dir = _cfg.workspace_state_dir(ws) / "test_runs"
    tr_dir.mkdir(parents=True, exist_ok=True)
    from scheduler import suite as suites
    sv = suites.load_suite(ws, "NeighborListPbcFixedK")["suite_version"]
    (tr_dir / "req-prev.json").write_text(json.dumps({
        "request_id": "req-prev", "problem": "NeighborListPbcFixedK", "sha": bad_sha,
        "level": "final", "status": "finished", "exit_code": 0, "formal": True,
        "finished_at": "2026-11-30T04:00:00+00:00",
        "digest": {"formal": True, "suite_version": sv, "summary": {"counts": {"PASS": 7}}},
    }))
    assert retest.intercept(ws, "NeighborListPbcFixedK", bad_sha, "final") is None

    # 3. case_bench.run(..., level="final", dry_run=True) AUTOMATICALLY forces cold (reuse_session=False)!
    plan = case_bench.run(ws, "NeighborListPbcFixedK", repo, bad_sha, "npu", level="final", dry_run=True)
    assert plan["settings"]["reuse_session"] is False

    # 4. Once that auto-cold formal final run passes, lock transitions cleanly to `unreproduced`!
    _write_final_run("r3", "2026-11-30T05:00:00+00:00", reuse_session=False)
    settled = wa_repro.status(ws, "NeighborListPbcFixedK", sid, bad_sha)
    assert settled["state"] == "unreproduced" and settled["session_reuse_off"] is True
    assert wa_repro.needs_cold_repro(ws, "NeighborListPbcFixedK", bad_sha) is False
    assert wa_repro.needs_repro_run(ws, "NeighborListPbcFixedK", bad_sha) is False
