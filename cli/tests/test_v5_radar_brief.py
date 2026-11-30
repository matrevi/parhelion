"""Parhelion v5.0 WP3: Diagnostic Radar cards, objective adoption, scout highlights,
exploration-friendly dossier index, intelligence-first brief, and capability state card.

Temporary workspaces only; no daemon, device, model, or network.
"""
from __future__ import annotations

import datetime
import json
import sys
from pathlib import Path

import pytest

CLI_DIR = Path(__file__).resolve().parents[1]
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from opsb_core.drivers import availability, brief  # noqa: E402
from opsb_core.guidance import cards, dossier, gap, monitor, scout, settings  # noqa: E402
from opsb_core.ledger import store as lstore  # noqa: E402
from opsb_core.services import state_card  # noqa: E402

S = settings({})
AGENT = "dee-aaaaaa"
NOW = datetime.datetime(2026, 11, 30, 12, 0, tzinfo=datetime.timezone.utc)


@pytest.fixture()
def ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "ph"))
    root = (tmp_path / "contest").resolve()
    root.mkdir()
    (root / "opsb.workspace.json").write_text(
        json.dumps({"problems": [{"title": "DemoOp", "path": "DemoOp", "difficulty": 4}]}),
        encoding="utf-8",
    )
    op = root / "DemoOp"
    op.mkdir()
    for name in ("CMakeLists.txt", "run.sh", "kernel.asc", "main.asc", "reference.py"):
        (op / name).write_text("// stub\n", encoding="utf-8")
    return root


def _triage() -> dict:
    rows = [
        {"case": "#01", "ours_us": 4000.0, "tbest_us": 10.0},
        {"case": "#02", "ours_us": 3000.0, "tbest_us": 10.0},
        {"case": "#03", "ours_us": 80.0, "tbest_us": 10.0},
        {"case": "#04", "ours_us": 21.0, "tbest_us": 10.0},
    ]
    return gap.triage(rows, 5, S)


STUCK_CASES = {
    "build_loop": {
        "signal": "2 builds in a row failed with the same compiler error",
        "evidence": {
            "same_error": True,
            "signature": "sigdeadbeef",
            "error": "kernel.asc:#:#: error: no member SecretInternalApi",
            "last_ok_sha": "abcdef1234567890",
        },
    },
    "wa_loop": {
        "signal": "case 05 failed (WA/RE) in 4 runs in a row",
        "evidence": {
            "case": "05",
            "detail": "case 05 WA: missing or unexpected output files",
            "last_pass_sha": "1122334455667788",
        },
    },
    "scale_mismatch": {
        "signal": "2 of the top 3 gap cases are >= 50x tbest while last 3 runs moved < 5%",
        "evidence": {"worst": "#01", "ratio": 400.0},
    },
    "plateau": {
        "signal": "last 8 timed runs within ±3% of the local best 1.050x",
        "evidence": {"best": 1.05},
    },
    "scout": {
        "signal": "doc scout answer",
        "evidence": {
            "reason": "scale_mismatch",
            "refs": ["dee-scout1/L-0001", "dee-scout1/L-0002"],
            "highlights": [
                "Use Cube unit matmul path for N>=256 to bypass scalar bottleneck",
                "Zero-TPipe direct UB buffers avoid queue sync overhead on small shapes",
            ],
        },
    },
    "no_candidate": {
        "signal": "65 min without a submittable candidate",
        "evidence": {"last_pass_sha": "9988776655443322"},
    },
}


@pytest.mark.parametrize("cls", sorted(STUCK_CASES))
def test_radar_cards_within_800_bytes_and_zero_micromanagement(cls: str) -> None:
    lead = {"ref": f"{AGENT}/L-0007", "claim": "NeverLeakFreeFormApiCall() " * 6}
    text, meta = cards.build(
        cls,
        "FFT3DBatchComplex",
        STUCK_CASES[cls],
        _triage(),
        lead=lead,
        kb=["prior-art.md#2 (Radial, online_receipt)"],
    )
    assert len(text.encode("utf-8")) <= 800
    assert text.startswith(f"[guide G-? · {cls} · FFT3DBatchComplex]")
    assert "Sources:" in text and ".parhelion/dossier/index.md" in text
    # Prescriptive v4.4 micromanagement phrases are completely gone
    for forbidden in (
        "Change one thing",
        "Cite G-",
        "run the first finding's suggested experiment exactly as written",
        "NeverLeakFreeFormApiCall",
    ):
        assert forbidden not in text
    assert f"Untested lead of yours: {AGENT}/L-0007 (findings.md)." in text
    assert isinstance(meta.get("sources"), list)


def test_radar_card_specific_diagnostics_and_green_light() -> None:
    scale, meta = cards.build("scale_mismatch", "DemoOp", STUCK_CASES["scale_mismatch"], _triage())
    assert "algorithm tier" in scale and "headroom" in scale and "100x = +" in scale
    assert "Current architecture is likely ceiling-bound" in scale
    assert "parhelion_inspect" in scale and "level='probe'" in scale
    assert meta["targets"]["cases"][:2] == ["#01", "#02"]

    plateau, _ = cards.build("plateau", "DemoOp", STUCK_CASES["plateau"], _triage())
    assert "local ceiling 1.050x" in plateau
    assert "parhelion_inspect" in plateau and "level='probe'" in plateau

    bld, _ = cards.build("build_loop", "DemoOp", STUCK_CASES["build_loop"], None)
    assert "signature sigdeadbeef" in bld and "SecretInternalApi" not in bld
    assert "abcdef1" in bld and 'level="probe"' in bld

    wa, _ = cards.build("wa_loop", "DemoOp", STUCK_CASES["wa_loop"], None)
    assert "produces no output" in wa and "1122334" in wa and 'cases=["05"]' in wa and 'level="probe"' in wa

    sc, _ = cards.build("scout", "DemoOp", STUCK_CASES["scout"], _triage())
    assert "Scout leads for your evaluation (adopt, adapt, or discard)" in sc
    assert "Use Cube unit matmul path" in sc and "dee-scout1/L-0001" in sc

    nc, _ = cards.build("no_candidate", "DemoOp", STUCK_CASES["no_candidate"], None)
    assert "9988776" in nc and "level='probe'" in nc


class _Mgr:
    def __init__(self, ws: Path) -> None:
        from opsb_core.agents.bus_store import AgentBusStore

        self.store = AgentBusStore(ws)
        self.woken: list[str] = []

    def _store(self, ws: Path):
        return self.store

    def _enqueue_to_worker(self, ws: Path, rec: dict, message: str, **kw) -> dict:
        self.woken.append(message)
        return {"ok": True}


def test_objective_adoption_without_gn_citation_prevents_not_adopted(
    ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mgr = _Mgr(ws)
    mgr.store.create_agent({"agent_id": AGENT, "driver": "deepseek", "problem": "DemoOp", "worktree": str(ws)})
    mgr.store.update_agent(AGENT, status="idle")
    monkeypatch.setattr(monitor, "settings", lambda: dict(S))
    monkeypatch.setattr(monitor, "kb_entries", lambda: [])

    led = lstore.Ledger(ws, "DemoOp", AGENT)
    for i in range(3):
        led.append(
            "experiment",
            {
                "claim": f"wa {i}",
                "outcome": "WA",
                "scope": {"cases": ["05"]},
                "why": "case 05 WA: mismatch",
                "actual_outcome": {"level": "standard"},
                "test_run_id": f"r{i}",
            },
        )
    # Issue and deliver card G-1
    monitor.tick(mgr, ws, force=True)
    card = cards.read_seats(ws)[AGENT]["card"]
    assert card["card_id"] == "G-1" and card["status"] == "delivered"

    # Worker runs a better experiment WITHOUT mentioning G-1 in any note
    led.append(
        "experiment",
        {
            "claim": "redesigned dataflow",
            "outcome": "better",
            "base_sha": "b" * 40,
            "actual_outcome": {"level": "standard", "speedup": 1.35},
            "per_case_us": {"05": 4.2},
        },
    )
    monitor.tick(mgr, ws, force=True)
    updated = cards.read_seats(ws)[AGENT]["card"]
    assert updated["status"] == "adopted"
    assert updated["adopted_by"] == f"{AGENT}/L-0004"
    assert updated["next_best"]["speedup"] == 1.35

    # Even well past outcome_window_minutes, follow() keeps G-1 adopted (never flipped to not_adopted)
    later = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=5)
    ctx_later = monitor.Context(ws, S, later)
    own = [r for r in lstore.read_problem(ws, "DemoOp") if r.get("worker") == AGENT]
    exps = [r for r in own if r.get("type") == "experiment"]
    monitor.follow(ctx_later, AGENT, updated, own, exps)
    assert cards.read_seats(ws)[AGENT]["card"]["card_id"] == "G-1"
    assert cards.read_seats(ws)[AGENT]["card"]["status"] == "adopted"


def test_monitor_scouting_attaches_newest_highlights_clipped_to_90_chars(
    ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    availability.set_available(["deepseek"])
    mgr = _Mgr(ws)
    mgr.store.create_agent({"agent_id": AGENT, "driver": "deepseek", "problem": "DemoOp", "worktree": str(ws)})
    mgr.store.create_agent(
        {"agent_id": "dee-scout1", "driver": "deepseek", "problem": "DemoOp", "role_label": "scout", "worktree": str(ws)}
    )
    rec = mgr.store.get_agent(AGENT)

    # Seed an open scout request
    key = scout.key_of("DemoOp", "scale_mismatch", _triage(), "abc1234")
    scout.request(mgr, ws, "DemoOp", AGENT, "scale_mismatch", "Q", key, S, now=NOW)

    # Scout writes 4 insights; oldest should be dropped, newest 3 included with <= 90-char clipping
    sled = lstore.Ledger(ws, "DemoOp", "dee-scout1")
    sled.append("insight", {"claim": "OLDEST-CLAIM-SHOULD-BE-SKIPPED"}, source="worker")
    sled.append("insight", {"claim": "Second finding: coalesce MTE2 burst transfers"}, source="worker")
    sled.append("insight", {"claim": "Third finding: unroll inner vector loop by 4"}, source="worker")
    long_claim = "Fourth finding: " + ("X" * 130)
    sled.append("insight", {"claim": long_claim}, source="worker")

    rows = lstore.read_problem(ws, "DemoOp")
    ctx = monitor.Context(ws, S, NOW + datetime.timedelta(seconds=5))
    ctx.scouts = {"dee-scout1"}
    ctx.live = {AGENT, "dee-scout1"}

    made = monitor.scouting(
        mgr,
        ctx,
        rec,
        {"class": "scale_mismatch", "signal": "outliers >= 50x"},
        _triage(),
        [{"type": "experiment", "sha": "abc1234", "ts": NOW.isoformat()}],
        rows,
        None,
    )
    assert made is not None and made["class"] == "scout"
    assert len(made["text"].encode("utf-8")) <= 800
    assert "Scout leads for your evaluation (adopt, adapt, or discard)" in made["text"]
    assert "Second finding: coalesce MTE2 burst transfers" in made["text"]
    assert "Third finding: unroll inner vector loop by 4" in made["text"]
    assert "Fourth finding: " in made["text"]
    assert "OLDEST-CLAIM-SHOULD-BE-SKIPPED" not in made["text"]
    assert "X" * 100 not in made["text"]  # clipped to <= 90 chars
    # Request was marked answered, so a second call does not reissue
    assert scout.open_request(ws, "DemoOp", AGENT, ctx.live) is None


def test_dossier_render_index_has_xray_and_probe_hints_under_1kb() -> None:
    mirror = {"docs_dir": "/tmp/" + ("long-mirror-dir/" * 4) + "docs-mirror", "files": 12}
    idx = dossier.render_index("DemoOp", "gap summary " * 80, "2026-11-30T12:00:00+00:00", mirror)
    assert len(idx.encode("utf-8")) <= dossier.INDEX_MAX == 1024
    for needle in (
        "parhelion_inspect",
        "elf/sdk/history_diff/stage_breakdown",
        'level="probe"',
        "gap.md",
        "findings.md",
        "dead-ends.md",
        "hardware.md",
        "prior-art.md",
        "cards.md",
        f"`{mirror['docs_dir']}` (12 files)",
    ):
        assert needle in idx


def test_intelligence_first_brief_layout_board_headroom_and_budget(ws: Path) -> None:
    (ws / "results").mkdir(parents=True, exist_ok=True)
    (ws / "results" / "score-snapshot.json").write_text(
        json.dumps({"DemoOp": {"score": 60.0, "leader_score": 95.0, "status": "Pass", "rank": 3}}),
        encoding="utf-8",
    )
    wt = ws / "DemoOp" / ".worktrees" / "sprint-solo"
    text = brief.compose_session_brief(
        ws,
        "DemoOp",
        goal="Crush the 400x outlier cases",
        worktree=wt,
        branch="sprint-solo",
        role="worker",
    )
    body, card = text.split("\n\nSTATE ", 1)
    assert len(body.encode("utf-8")) <= brief.MAX_BRIEF_BYTES == 1500
    assert "(truncated)" not in body

    # Board line carries score, leader, and weighted headroom: (95 - 60) * 4 = 140.0 pts
    assert "60.00" in body and "leader 95.00" in body and "140.0 pts" in body

    # Exact innovation mandate at top, BEFORE Lab/Peers/Data rules
    mandate = (
        "You own the architecture: bold algorithmic/dataflow redesigns and multi-part rewrites are encouraged; "
        "validate fast with probe runs."
    )
    assert mandate in body
    assert body.index("Board:") < body.index(mandate) < body.index("Lab:") < body.index("Peers:") < body.index(brief.DATA_CHANNEL)

    # Lab & Peers lines reflect v5 capabilities
    assert "parhelion_inspect (elf/sdk/history_diff/stage_breakdown)" in body
    assert "level=probe|smoke|standard|final, optional wait_sec" in body
    assert "parhelion_submit_gate (intent=exploit|probe|restore)" in body
    assert "parhelion_squad (share designs/data freely; platform auto-tags evidence" in body
    assert "parhelion_kb_query" in body

    # Even with an extreme goal + escape lock, DATA_CHANNEL & mandate survive under 1500 bytes
    (ws / "results" / "DemoOp").mkdir(parents=True, exist_ok=True)
    (ws / "results" / "DemoOp" / "calibration.json").write_text(
        json.dumps({"escape_lock": True, "escape_sha": "deadbeef12345678"}),
        encoding="utf-8",
    )
    stress = brief.compose_session_brief(
        ws,
        "DemoOp",
        goal="Very verbose goal statement " * 40,
        worktree=wt,
        branch="sprint-solo",
        include_state_card=False,
    )
    assert len(stress.encode("utf-8")) <= brief.MAX_BRIEF_BYTES
    assert mandate in stress
    assert brief.DATA_CHANNEL in stress
    assert "ESCAPE_LOCK" in stress


def test_board_line_reads_leader_from_board_summary_cache(ws: Path) -> None:
    (ws / "results" / "scoring-evidence").mkdir(parents=True, exist_ok=True)
    (ws / "results" / "score-snapshot.json").write_text(
        json.dumps({"DemoOp": {"score": 50.0, "status": "Pass"}}),
        encoding="utf-8",
    )
    (ws / "results" / "scoring-evidence" / "board-summary.json").write_text(
        json.dumps({"boards": {"DemoOp": {"rows": [{"team": "top", "score": 88.0}]}}}),
        encoding="utf-8",
    )
    line = brief._board_line(ws, "DemoOp", weight=4)
    assert "50.00" in line and "leader 88.00" in line and "152.0 pts" in line


def test_state_card_rules_line_is_capability_oriented(ws: Path) -> None:
    assert "parhelion_inspect" in state_card.RULES_LINE
    assert "parhelion_test" in state_card.RULES_LINE
    assert "parhelion_submit_gate" in state_card.RULES_LINE
    assert "no ssh/flock" not in state_card.RULES_LINE
    assert "only via" not in state_card.RULES_LINE

    card = state_card.build(ws, "DemoOp")
    assert len(card.encode("utf-8")) <= state_card.MAX_CARD_BYTES == 2000
    assert card.rstrip().endswith(state_card.RULES_LINE)
