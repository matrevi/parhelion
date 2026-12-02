"""Regression tests for Parhelion v6.0.1 bugfixes."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from opsb_core.agents import manager as mgr_mod
from opsb_core.agents import outbox, seat_environment
from opsb_core.memory_v6 import dreamer, war_room
from opsb_core.services import cannlab_tunnels, ssh_service


def test_pareto_canonicalizes_legacy_positional_keys_and_drops_unmapped_local(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    old_sha, fast_sha, wa_sha, local_sha = "1" * 40, "2" * 40, "4" * 40, "3" * 40
    journal = ws / "results" / "submit-queue-outcome.jsonl"
    journal.parent.mkdir(parents=True)
    rows = [
        {
            "title": "FFT3D", "sha": old_sha, "submission_id": "s1", "status": "Pass", "score": 13.9,
            "time_by_case": {"#01": 8000.0, "#02": 4000.0},
            "tbest_by_case": {"#01": 20.0, "#02": 10.0},
        },
        {
            "title": "FFT3D", "sha": fast_sha, "submission_id": "s2", "status": "Pass", "score": 41.0,
            "time_by_case": {"6aec0001": 60.0, "6aec0002": 30.0},
            "tbest_by_case": {"6aec0001": 20.0, "6aec0002": 10.0},
        },
        {
            "title": "FFT3D", "sha": wa_sha, "submission_id": "s3", "status": "Wrong Answer", "score": 0,
            "case_results": [
                {"testcase_id": "6aec0001", "status": "Pass", "time_us": 5.0, "tbest_us": 20.0},
                {"testcase_id": "6aec0002", "status": "Wrong Answer", "time_us": 5.0, "tbest_us": 10.0},
            ],
        },
    ]
    journal.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    report = ws / "results" / "FFT3D" / local_sha / "bench-runs" / "r1" / "report.json"
    report.parent.mkdir(parents=True)
    report.write_text(json.dumps({
        "title": "FFT3D", "sha": local_sha, "formal": True, "verified": True,
        "cases": [{"id": "05", "status": "PASS", "min_us": 9470.0}],
    }), encoding="utf-8")

    env = war_room.build_pareto_envelope(ws, "FFT3D")
    assert [c["case"] for c in env["cases"]] == ["6aec0001", "6aec0002"]
    assert all(c["best_sha"] == fast_sha for c in env["cases"])
    assert old_sha not in env["unique_winners"]
    assert wa_sha not in env["unique_winners"]
    assert local_sha not in env["unique_winners"]


def test_dreamer_purges_score_log_spam_and_limits_breakthrough_facts(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    journal = ws / "results" / "submit-queue-outcome.jsonl"
    journal.parent.mkdir(parents=True)
    rows = [
        {"title": "Op", "sha": f"{i + 1:040x}", "submission_id": f"s{i}", "status": "Pass",
         "score": 20.0 + i, "beat_board": True, "submitted_at": f"2026-12-01T00:{i:02d}:00Z"}
        for i in range(15)
    ]
    journal.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    war_room.refresh_war_room(ws, "Op", verified_facts=[
        "[ONLINE] " + ("a" * 40) + " refreshed the official best to 25.0 (receipt:old).",
        "[LOCAL] Keep tiling stride aligned to 32B",
    ])
    res = dreamer.run_dream(ws, "Op", reason="manual")
    assert res["ok"]
    text = war_room.read_war_room(ws, "Op")
    assert "refreshed the official best to" not in text
    assert "[ONLINE] Top Pass " not in text
    assert "Keep tiling stride aligned to 32B" in text
    assert "## Refuted Dead Ends" in text


def test_sleep_wake_reviewers_do_not_hit_aux_worker_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg_path = tmp_path / "home" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({
        "agents": {
            "max_aux_workers": 2,
            "available_drivers": ["codex"],
            "role_models": {"bench_reviewer": {"driver": "codex", "model": "gpt-6.2-astra"}},
        },
        "always_on": {"reviewer_sleep_wake": True},
    }), encoding="utf-8")
    probs = [f"Op{i}" for i in range(6)]
    for p in probs:
        (ws / p).mkdir()
    (ws / "opsb.workspace.json").write_text(
        json.dumps({"problems": [{"title": p, "path": p} for p in probs]}), encoding="utf-8",
    )
    manager = mgr_mod.AgentMeshManager()
    spawned = []
    for p in probs:
        res = manager.spawn_agent(
            ws, driver="codex", model="gpt-6.2-astra", role_label="bench_reviewer",
            problem=p, worktree_mode="readonly", task="Review submissions.",
        )
        assert res["ok"]
        assert res["agent"]["lifecycle_mode"] == "sleep_wake"
        assert res["agent"]["status"] == "sleeping"
        spawned.append(res["agent"]["agent_id"])
    assert len(spawned) == 6


def test_deliver_judgements_skips_historical_receipt_and_resolved_escape_tsunami(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    journal = ws / "results" / "submit-queue-outcome.jsonl"
    journal.parent.mkdir(parents=True)
    rows = []
    for day in range(1, 5):
        sha = f"{day:040x}"
        local = ws / "results" / "Op" / sha
        local.mkdir(parents=True)
        (local / "result.json").write_text('{"exit_code": 0}', encoding="utf-8")
        (local / "validation.log").write_text("VERIFY OK\n", encoding="utf-8")
        rows.append({
            "title": "Op", "sha": sha, "submission_id": f"old-wa-{day}",
            "submitted_at": f"2026-11-{20 + day:02d}T10:00:00Z",
            "status": "Wrong Answer", "score": 0,
        })
    # Recent resolved failure 10 minutes before latest Pass (should NOT fire ESCAPE)
    sha_rec_wa = "e" * 40
    local = ws / "results" / "Op" / sha_rec_wa
    local.mkdir(parents=True)
    (local / "result.json").write_text('{"exit_code": 0}', encoding="utf-8")
    (local / "validation.log").write_text("VERIFY OK\n", encoding="utf-8")
    rows.append({
        "title": "Op", "sha": sha_rec_wa, "submission_id": "rec-wa",
        "submitted_at": "2026-12-02T10:00:00Z", "status": "Wrong Answer", "score": 0,
    })
    rows.append({
        "title": "Op", "sha": "f" * 40, "submission_id": "latest-pass",
        "submitted_at": "2026-12-02T10:10:00Z", "status": "Pass", "score": 88.5,
    })
    journal.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    manager = mgr_mod.AgentMeshManager()
    manager.deliver_judgements(ws, 5.0)
    store = manager._store(ws)
    board_cards = store.list_board_messages(scope="Op", include_global=False, limit=100)
    assert [c["tag"] for c in board_cards].count("ESCAPE") == 0
    assert [c["tag"] for c in board_cards].count("RECEIPT") == 2
    outbox_rows = outbox.list_outbox(store, limit=100)
    assert [e["category"] for e in outbox_rows].count("ESCAPE_DETECTED") == 0
    assert len(outbox_rows) == 2
    assert all("Official receipt for" not in e["title"] for e in outbox_rows)


def test_quiet_outbox_skips_unscored_pass_and_never_replays_stale_history(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    journal = ws / "results" / "submit-queue-outcome.jsonl"
    journal.parent.mkdir(parents=True)
    # 10 old receipts from 3 days ago, all within 10 minutes of each other:
    # wall-clock age > 1h with > 8 receipts must suppress Outbox completely.
    rows = [
        {
            "title": "OldOp", "sha": f"{i:040x}", "submission_id": f"old-{i}",
            "submitted_at": f"2026-11-28T10:{i:02d}:00Z",
            "status": "Pass", "score": 40.0 + i * 0.1,
        }
        for i in range(10)
    ]
    # Fresh unscored Pass (score=None) on LiveOp must NOT spam Quiet Outbox.
    rows.append({
        "title": "LiveOp", "sha": "a" * 40, "submission_id": "live-unscored",
        "submitted_at": "2026-12-02T12:00:00Z", "status": "Pass", "score": None,
    })
    journal.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    manager = mgr_mod.AgentMeshManager()
    manager.deliver_judgements(ws, 5.0)
    store = manager._store(ws)
    assert outbox.list_outbox(store, limit=100) == []


def test_allow_same_harness_workers_unlocks_spawn_pool_and_hot_mesh(tmp_path, monkeypatch):
    from opsb_core import config as cfg_mod
    from opsb_core.drivers import availability, registry

    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PARHELION_ALLOW_SAME_HARNESS_WORKERS", raising=False)
    ws = tmp_path / "ws"
    (ws / "Op").mkdir(parents=True)
    (ws / "opsb.workspace.json").write_text(
        json.dumps({"problems": [{"title": "Op", "path": "Op"}]}), encoding="utf-8",
    )
    cfg = cfg_mod.ConfigRepository.load()
    cfg["active_driver"] = "antigravity"
    cfg.setdefault("worker_models", {})["antigravity"] = "gemini-4-neon-high"
    cfg["agents"] = {
        **cfg.get("agents", {}),
        "available_drivers": ["antigravity", "codex"],
        "allow_same_harness_workers": False,
        "role_models": {"bench_reviewer": {"driver": "antigravity", "model": "gemini-4-neon-high"}},
    }
    cfg_mod.ConfigRepository.save(cfg)

    fake_doc = {
        "active_driver": "antigravity",
        "diagnostics": [
            {"kind": "antigravity", "display_name": "Antigravity", "installed": True,
             "auth_ok": True, "binary_path": "/usr/local/bin/agy", "protocol": "acp"},
            {"kind": "codex", "display_name": "Codex", "installed": True,
             "auth_ok": True, "binary_path": "/usr/local/bin/codex", "protocol": "app-server"},
        ],
    }
    manager = mgr_mod.AgentMeshManager()
    monkeypatch.setattr(manager, "_cached_doctor", lambda: fake_doc)

    # Default off: self-dispatch blocked and active driver excluded from ready_drivers / eligible_external_drivers
    assert availability.same_harness_allowed() is False
    assert "antigravity" not in {d["kind"] for d in manager.get_harness_pool(ws)["eligible_external_drivers"]}
    assert "antigravity" not in {d["kind"] for d in manager.build_hot_mesh(ws)["ready_drivers"]}
    with pytest.raises(ValueError, match="Self-dispatch blocked"):
        manager.spawn_agent(ws, driver="antigravity", role_label="bench_reviewer", problem="Op", task="review")

    # Turn on via availability.set_same_harness(True)
    res = availability.set_same_harness(True)
    assert res == {"ok": True, "allow_same_harness_workers": True}
    assert availability.same_harness_allowed() is True
    pool = manager.get_harness_pool(ws)
    assert pool["disabled_self_driver"] == ""
    assert pool["dispatch_policy"]["same_harness_workers_allowed"] is True
    assert "antigravity" in {d["kind"] for d in pool["eligible_external_drivers"]}
    assert "antigravity" in {d["kind"] for d in manager.build_hot_mesh(ws)["ready_drivers"]}
    assert registry.doctor_drivers()["allow_same_harness_workers"] is True

    # Spawning agy Neon bench_reviewer on the active antigravity harness succeeds!
    spawned = manager.spawn_agent(ws, role_label="bench_reviewer", problem="Op", task="")
    assert spawned["ok"] is True
    assert spawned["agent"]["driver"] == "antigravity"
    assert spawned["agent"]["model"] == "gemini-4-neon-high"
    assert spawned["agent"]["lifecycle_mode"] == "sleep_wake"


def test_cannlab_multi_key_symlinks_and_ssh_keygen_sync(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / ".parhelion"))
    acct = {"id": "acct-3", "use_system_home": False}
    keys_dir = cannlab_tunnels.account_cannlab_dir(acct) / "keys"
    keys_dir.mkdir(parents=True)
    k1 = keys_dir / "account-v1-11111111aaaaaaaa"
    k2 = keys_dir / "account-v1-22222222bbbbbbbb"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(k1)], check=True)
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(k2)], check=True)
    # CANNLab does not store .pub files next to account-v1-* private keys.
    k1.with_suffix(".pub").unlink()
    k2.with_suffix(".pub").unlink()

    refs = cannlab_tunnels.ensure_account_key_symlinks(acct)
    assert refs == ["~/.ssh/cannlab_key_acct-3", "~/.ssh/cannlab_key_acct-3_bbbbbbbb"]
    assert cannlab_tunnels.ensure_account_key_symlink(acct) == "~/.ssh/cannlab_key_acct-3"

    ssh_service.upsert_ssh_config_block({
        "alias": "cpu2", "hostname": "127.0.0.1", "port": 22042, "user": "developer",
        "identity_files": refs, "identities_only": True,
    })
    cfg_text = (tmp_path / ".ssh" / "config").read_text(encoding="utf-8")
    assert "IdentityFile ~/.ssh/cannlab_key_acct-3\n" in cfg_text
    assert "IdentityFile ~/.ssh/cannlab_key_acct-3_bbbbbbbb\n" in cfg_text

    captured = {}

    def fake_runner(_acct, args, timeout=15.0):
        captured["args"] = args
        return {"ok": True}

    assert cannlab_tunnels.sync_account_authorized_keys(acct, "env-1", runner=fake_runner)
    script = captured["args"][-1]
    assert script.count("ssh-ed25519 ") == 2


def test_codex_seat_version_is_pinned_to_0_173():
    assert seat_environment.VERSION == "0.173.0-alpha.4.1"


def test_dream_inbox_stays_quiet_when_unchanged_even_with_split_opportunity(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()
    a, b = "a" * 40, "b" * 40
    journal = ws / "results" / "submit-queue-outcome.jsonl"
    journal.parent.mkdir(parents=True)
    rows = [
        {"title": "Op", "sha": a, "submission_id": "s1", "status": "Pass", "score": 50,
         "time_by_case": {"j1": 10.0, "j2": 30.0}, "tbest_by_case": {"j1": 5.0, "j2": 5.0}},
        {"title": "Op", "sha": b, "submission_id": "s2", "status": "Pass", "score": 50,
         "time_by_case": {"j1": 30.0, "j2": 10.0}, "tbest_by_case": {"j1": 5.0, "j2": 5.0}},
    ]
    journal.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    # Seed initial dream so WAR_ROOM and pareto_winners are already recorded
    seed = dreamer.run_dream(ws, "Op", reason="seed")
    assert seed["split_opportunity"] is True
    manager = mgr_mod.AgentMeshManager()
    import threading
    manager._dream_inbox(ws, "Op", [{"id": 1, "event_type": "NO_GAIN", "payload": {}}], threading.Event())
    assert manager._store(ws).list_board_messages(scope="Op", tags=["INSIGHT"], include_global=False) == []


def test_reviewer_wake_includes_recently_reported_block_and_readonly_hides_diff_stat(tmp_path, monkeypatch):
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    (ws / "Op").mkdir(parents=True)
    (ws / "opsb.workspace.json").write_text(json.dumps({"problems": [{"title": "Op", "path": "Op"}]}), encoding="utf-8")
    cfg_path = tmp_path / "home" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps({
        "agents": {
            "available_drivers": ["codex"],
            "role_models": {"bench_reviewer": {"driver": "codex", "model": "gpt-6.2-astra"}},
        },
        "always_on": {"reviewer_sleep_wake": True},
    }), encoding="utf-8")

    captured = {}

    class DummyAdapter:
        def __init__(self, *args, **kwargs):
            self.model = kwargs.get("model") or ""
            self.on_spawn = None

        def send_turn(self, prompt):
            captured["prompt"] = prompt
            return ""

        def stop(self):
            pass

    manager = mgr_mod.AgentMeshManager(adapter_factory=DummyAdapter)
    res = manager.spawn_agent(
        ws, driver="codex", model="gpt-6.2-astra", role_label="bench_reviewer",
        problem="Op", worktree_mode="readonly", task="Review.",
    )
    aid = res["agent"]["agent_id"]
    store = manager._store(ws)
    manager.board_post(ws, dispatch_inboxes=False, scope="Op", author_id=aid, author_role="bench_reviewer",
                       tag="BENCH_UPDATE", body="Suite v4 updated with case 09 weight 2.0.")
    rec = store.get_agent(aid)
    wake = mgr_mod._InboxWake(aid)
    manager._review_inbox(store, rec, wake, [{"id": 9, "event_type": "JUDGE_RECEIPT", "payload": {"body": "Receipt s9"}}])
    assert "[RECENTLY REPORTED BY YOU — DO NOT REPEAT]" in captured["prompt"]
    assert "Suite v4 updated" in captured["prompt"]
    assert "Quiet-run rule" in captured["prompt"]
    # Readonly seats must not display host repo uncommitted diff_stat
    msg_view = manager.read_messages(ws, agent_id=aid, ack=False)
    assert msg_view["diff_stat"] == ""
