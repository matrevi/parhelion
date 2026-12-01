import datetime as dt
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from opsb_core import config
from opsb_core.guidance import monitor
from opsb_core.memory import stigmergy, whisper
from opsb_core.services import test_runs

DELIVERY = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
RID = "a" * 32


def row(speedup, lag, **extra):
    return {"ts": (DELIVERY + dt.timedelta(seconds=lag)).isoformat(), "id": f"L-{lag}",
            "outcome": "better" if speedup > 1 else "worse", "actual_outcome": {"speedup": speedup}, **extra}


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    ctx = monitor.Context(tmp_path, {"outcome_window_minutes": 2}, DELIVERY + dt.timedelta(seconds=60))
    active = {"delivered_at": DELIVERY.isoformat(), "whisper_id": "W-3", "crystal_ids": ["TC-1"]}
    credit, mark = Mock(), Mock()
    monkeypatch.setattr(whisper, "get_active_whisper", lambda *_: active)
    monkeypatch.setattr(whisper, "mark_whisper_attributed", mark)
    monkeypatch.setattr(stigmergy, "on_outcome", credit)
    return ctx, credit, mark


@pytest.mark.parametrize(("speedup", "lag"), [(0.6966, 4), (0.6966, 20), (0.9987, 15), (1.18, 4)])
def test_whisper_stays_open_for_regressions_and_immediate_finishes(delivery, speedup, lag):
    ctx, credit, mark = delivery
    exps = [row(speedup, lag)]
    monitor.follow_whisper(ctx, "seat", "Op", exps)
    credit.assert_not_called()
    mark.assert_not_called()
    monitor.follow_whisper(ctx, "seat", "Op", exps + [row(1.30, 40)])
    assert credit.call_args.kwargs["exp_ref"] == "seat/L-40"
    assert mark.call_args.kwargs["outcome"] == "next_best"


@pytest.mark.parametrize("key", ["request_id", "test_request_id", "test_run_id"])
@pytest.mark.parametrize("timestamp", ["created_at", "started_at"])
def test_whisper_checks_registered_test_start(delivery, key, timestamp):
    ctx, credit, mark = delivery
    exps = [row(1.18, 20, **{key: RID})]
    record = {"request_id": RID, timestamp: (DELIVERY - dt.timedelta(seconds=1)).isoformat()}
    test_runs._write(ctx.ws, record)
    monitor.follow_whisper(ctx, "seat", "Op", exps)
    credit.assert_not_called()
    mark.assert_not_called()
    test_runs._write(ctx.ws, {**record, timestamp: DELIVERY.isoformat()})
    monitor.follow_whisper(ctx, "seat", "Op", exps)
    assert credit.call_args.kwargs["speedup"] == 1.18
    assert mark.call_args.kwargs["outcome"] == "next_best"


def test_whisper_expires_without_qualifying_win(delivery):
    ctx, credit, mark = delivery
    ctx.now = DELIVERY + dt.timedelta(minutes=3)
    monitor.follow_whisper(ctx, "seat", "Op", [row(0.9987, 15), row(1.18, 180)])
    assert credit.call_args.kwargs["outcome"] == mark.call_args.kwargs["outcome"] == "not_adopted"


@pytest.mark.parametrize("seed", [True, False])
def test_memory_guide_waits_for_configured_win(delivery, monkeypatch, seed):
    ctx, credit, _ = delivery
    monkeypatch.setattr(config.ConfigRepository, "load", lambda: {"collective_memory": {"whisper_win_speedup_min": 1.1}})
    ctx = monitor.Context(ctx.ws, ctx.s, ctx.now)
    card = {"card_id": "G-1", "status": "delivered", "delivered_at": DELIVERY.isoformat(),
            "crystal_ids": ["TC-1"], "memory_seed": seed}
    monkeypatch.setattr(monitor, "_guide_memory_outcome", credit)
    monitor.follow(ctx, "seat", card, [], [row(1.05, 20)])
    credit.assert_not_called()
    monitor.follow(ctx, "seat", card, [], [row(1.05, 20), row(1.18, 30)])
    credit.assert_called_once()
    if seed:
        assert credit.call_args.args[-2:] == ("next_best", {"speedup": 1.18, "minutes": 0.5, "ref": "L-30"})
    else:
        assert credit.call_args.kwargs["speedup"] == 1.18
