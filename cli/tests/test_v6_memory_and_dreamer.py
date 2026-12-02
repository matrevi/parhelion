"""WP2 memory contracts and the offline reconciliation path."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opsb_core import config
from opsb_core.cli_app import main
from opsb_core.drivers import base, brief, startup_pack
from opsb_core.ledger import handoff, note, store
from opsb_core.memory_v6 import dreamer, notes, redlines, war_room

A, B, C, D, E = ("a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40)


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    path = tmp_path / "workspace"
    path.mkdir()
    return path


def _json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _receipts(ws, *rows):
    path = ws / "results" / "submit-queue-outcome.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _receipt(sha, sid, status="Pass", **evidence):
    return {"title": "Op", "sha": sha, "submission_id": sid, "status": status, **evidence}


def _report(ws, sha, cases, **fields):
    path = ws / "results" / "Op" / sha / "bench-runs" / "run1" / "report.json"
    _json(path, {"title": "Op", "sha": sha, "formal": True, "verified": True, "cases": cases, **fields})
    return path


def test_redlines_default_and_existing_are_byte_stable(ws):
    default = redlines.read_redlines(str(ws))
    assert default.startswith("# REDLINES\n")
    assert redlines.MAX_LINES == 25
    for term in ("main.asc", "sample.py", "reference.py", "CMakeLists.txt", "Rule-12", "10-core DVFS", "exact SHA"):
        assert term in default
    path = redlines.ensure_redlines_file(ws)
    assert path == ws / ".parhelion" / "REDLINES.md"
    assert path.read_bytes() == default.encode()
    original = "".join(f"Rule {i}\r\n" for i in range(30)).encode()
    path.write_bytes(original)
    stamp = path.stat().st_mtime_ns
    for _ in range(2):
        assert redlines.ensure_redlines_file(ws) == path
        assert redlines.read_redlines(ws).encode() == b"".join(original.splitlines(keepends=True)[:25])
    assert path.read_bytes() == original and path.stat().st_mtime_ns == stamp


def test_pareto_combines_formal_and_official_cases_and_caps_card(ws):
    repo = ws / "relocated"
    repo.mkdir()
    _json(ws / "opsb.workspace.json", {"problems": [{"title": "Op", "path": "relocated", "difficulty": 3}]})
    _json(ws / "results" / "score-snapshot.json", {"Op": {"score": 60, "leader_score": 90, "submission_id": "s1"}})
    _receipts(ws, _receipt(A, "s1", score=60, case_results=[
        {"testcase_id": "j1", "status": "Pass", "time_us": 20, "tbest_us": 10},
        {"testcase_id": "j2", "status": "Pass", "time_us": 50, "tbest_us": 10},
    ]), _receipt(C, "bad", "WA", case_results=[
        {"testcase_id": "j2", "status": "WA", "time_us": 1, "tbest_us": 10},
    ]))
    _report(ws, B, [{"id": "local1", "judge_testcase_id": "j1", "status": "PASS", "min_us": 40},
                    {"id": "local2", "judge_testcase_id": "j2", "status": "PASS", "device_us": [12, 11]}])
    _report(ws, C, [{"id": "j2", "status": "PASS", "min_us": 2}])
    _report(ws, D, [{"id": "j2", "status": "PASS", "min_us": 3}], formal=False)
    expected = {"problem": "Op", "cases": [
        {"case": "j1", "best_sha": A, "best_us": 20, "tbest_us": 10, "ratio": 2},
        {"case": "j2", "best_sha": B, "best_us": 11, "tbest_us": 10, "ratio": 1.1},
    ], "unique_winners": [A, B], "split_opportunity": True}
    assert war_room.build_pareto_envelope(ws, "op") == expected
    hot = war_room.refresh_war_room(ws, "Op", active_tracks=[f"Track {i}" for i in range(100)],
                                    verified_facts=[f"Fact {i}" for i in range(100)],
                                    refuted=[f"[REFUTED @ old] Lead {i}" for i in range(100)])
    path = repo / ".parhelion" / "WAR_ROOM.md"
    assert set(hot) == {"path", "text", "line_count", "pareto", "updated"}
    assert hot["path"] == str(path) and hot["updated"]
    assert hot["line_count"] == len(hot["text"].splitlines()) <= war_room.MAX_LINES == 60
    assert "weighted headroom 90.0 pts" in hot["text"]
    assert "Top bottlenecks: j2" in hot["text"]
    assert "split_opportunity=true" in hot["text"]
    assert "[LOCAL] Fact 0" in hot["text"] and "[REFUTED @ old] Lead 0" in hot["text"]
    assert (path.parent / ".gitignore").read_text() == "*\n"
    stamp = path.stat().st_mtime_ns
    assert not war_room.refresh_war_room(ws, "Op")["updated"]
    assert path.stat().st_mtime_ns == stamp
    path.write_text("long\n" * 90)
    assert len(war_room.read_war_room(ws, "Op").splitlines()) == 60


def test_free_notes_follow_seats_and_mirror_legacy_ledger(ws):
    fallback = notes.append_note(ws, "Op", "solo", "Plain language.\n\n- No required headings.", tag="plan")
    assert fallback == config.workspace_state_dir(ws) / "notes" / "Op" / "solo.md"
    assert "[plan]" in fallback.read_text()
    assert war_room.war_room_path(ws, "Op") == config.workspace_state_dir(ws) / "war_rooms" / "Op.md"
    with pytest.raises(ValueError):
        notes.append_note(ws, "Op", "../solo", "Invalid seat name")
    (ws / "Op").mkdir()
    narrative = "Try a different loop ordering.\n\n" + "Long context for the next seat. " * 40
    row = note.write(store.Ledger(ws, "Op", "solver"), narrative)
    assert row["type"] == "insight" and row["claim"].startswith("Try a different loop ordering.")
    newest, old = notes.read_notes(ws, "Op")
    assert newest["seat"] == "solver" and narrative.rstrip() in newest["text"]
    assert old["seat"] == "solo" and "No required headings." in old["text"]
    assert len(notes.read_notes(ws, "Op", max_bytes=14)[0]["text"].encode()) <= 14
    assert notes.read_notes(ws, "Op", max_bytes=0) == []


def test_free_form_handoff_does_not_request_a_repair(ws):
    def no_repair(_):
        pytest.fail("A free-form handoff should never be sent for heading repair")
    session = handoff.HandoffSession(ws, "Op", "solo", ws)
    result = session.build_seed("The tiled pass is still pending.", "Review the result", repair=no_repair)
    assert result.status == "ok"
    assert "The tiled pass is still pending." in result.text


def test_dreamer_reconciles_online_and_local_evidence_and_is_idempotent(ws):
    _receipts(ws,
              _receipt(A, "s1", score=100, time_by_case={"j1": 10}, tbest_by_case={"j1": 10}),
              _receipt(B, "s2", "Wrong Answer"),
              _receipt(C, "s3", timing_score={"score": 70}, time_by_case={"j1": 12}, tbest_by_case={"j1": 10}),
              _receipt(D, "s4", score=100, drift_alerts=["j1"]))
    _report(ws, E, [{"id": "j1", "source": "official", "status": "PASS", "base_status": "PASS",
                     "min_us": 11, "pair": {"ratio": 0.9, "hi": 0.93}}],
            compare={"base_sha": A, "geomean_ratio": 0.90})
    note_path = notes.append_note(ws, "Op", "solo", f"The {B[:7]} variant was thought correct.\n{E[:7]} was thought faster.")
    war_room.refresh_war_room(ws, "Op", verified_facts=[
        f"[LOCAL] {B} stale correctness claim", f"[LOCAL] {C[:7]} stale performance claim",
        "[LOCAL] Keep the baseline as control",
    ])
    assert dreamer.last_dream_meta(ws, "Op") is None
    result = dreamer.run_dream(ws, "Op", reason="stagnation", trigger_meta={"dedup_key": "stuck-1"})
    assert set(result) == {"ok", "problem", "reason", "refuted_count", "pareto_winners", "split_opportunity",
                           "war_room_lines", "kb_drafts_created", "changed", "summary"}
    assert result["ok"] and result["changed"] and result["refuted_count"] == 3
    text = war_room.read_war_room(ws, "Op")
    assert "stale correctness" not in text and "stale performance" not in text
    assert "[REFUTED @ s2]" in text and "[REFUTED @ s3]" in text and f"[REFUTED @ {E}]" in text
    assert "[ONLINE] DRIFT_ALERT" in text and "receipt:s4" in text and "baseline as control" in text
    assert note_path.read_text().count("[REFUTED @ s2]") == 1
    assert dreamer.run_dream(ws, "Op", reason="stagnation", trigger_meta={"dedup_key": "stuck-1"})["changed"] is False
    journal = config.workspace_state_dir(ws) / "dreams" / "Op.jsonl"
    assert len(journal.read_text().splitlines()) == 1
    assert dreamer.last_dream_meta(ws, "Op")["result"] == result
    assert not dreamer.run_dream(ws, "Op")["changed"]


def test_dreamer_drafts_only_evidence_backed_breakthrough_once(ws):
    from opsb_core.knowledge.query import list_kb_entries

    _receipts(ws, _receipt(A, "s1", score=50, time_by_case={"j1": 20}, tbest_by_case={"j1": 10}),
              _receipt(B, "s2", score=100, time_by_case={"j1": 10}, tbest_by_case={"j1": 10},
                       mechanism="Hoist row offsets out of the compute loop."))
    assert dreamer.run_dream(ws, "Op")["kb_drafts_created"] == 1
    assert dreamer.run_dream(ws, "Op")["kb_drafts_created"] == 0
    [entry] = [e for e in list_kb_entries(auto_seed=False)["entries"] if e.get("author_role") == "dreamer"]
    assert entry["status"] == "unverified" and entry["evidence"][0]["evidence_class"] == "online_receipt"
    assert entry["evidence"][0]["sha"] == B


def test_startup_pack_and_brief_pin_both_cards_before_dynamic_content(ws):
    redlines.ensure_redlines_file(ws)
    hot = war_room.refresh_war_room(ws, "Op", active_tracks=["solo"])["text"]
    prefix = redlines.read_redlines(ws) + "\n" + hot + "\n"
    one = startup_pack.build(ws, "Op", contract="First goal", tokens=1200)
    two = startup_pack.build(ws, "Op", contract="Second goal", tokens=2400)
    for pack in (one, two):
        assert pack["text"].startswith(prefix)
        assert pack["bytes"] <= pack["budget_bytes"]
        assert pack["text"].index("## 1. Task contract") < pack["text"].index("## 2. Worktree")
    assert brief.compose_session_brief(ws, "Op", include_startup_pack=True).startswith(prefix)


def test_legacy_config_is_ignored_and_v6_partial_defaults_merge(ws, monkeypatch):
    home = ws.parent / "config-home"
    _json(home / "config.json", {"collective_memory": {"enabled": True}, "always_on": {"aimd_recovery_sec": 100}})
    monkeypatch.setenv("PARHELION_HOME", str(home))
    for cfg in (config.ConfigRepository.load(), base.load_parhelion_config()):
        assert "collective_memory" not in cfg
        assert cfg["always_on"]["aimd_recovery_sec"] == 100
        assert cfg["always_on"]["dreamer_no_gain_threshold"] == 3
        assert cfg["memory_v6"] == {"redlines_max_lines": 25, "war_room_max_lines": 60}


def test_cli_json_and_wp2_legacy_import_removal(ws, capsys):
    for name in ("dream", "war-room"):
        assert main([name, "--workspace", str(ws), "--problem", "Op", "--json"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["ok"] and result["problem"] == "Op"
    assert result["war_room_lines"] <= 60 and result["last_dream_at"]
    root = Path(__file__).resolve().parents[2]
    core = root / "cli" / "opsb_core"
    for name in ("memory", "commands/memory_cmd.py", "guidance/dossier.py"):
        assert not (core / name).exists()
    matches = subprocess.run(
        ["git", "grep", "-nE", r"from (\.\.)?memory(\.| import)|from opsb_core\.memory( |\.)|guidance\.dossier",
         "--", "cli/opsb_core", ":!cli/opsb_core/mcp/handlers_ledger.py", ":!cli/opsb_core/daemon/server.py"],
        cwd=root, check=False, capture_output=True, text=True,
    )
    assert matches.returncode == 1, matches.stdout + matches.stderr
