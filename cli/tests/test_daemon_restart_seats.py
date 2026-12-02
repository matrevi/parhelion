"""Explicit stops survive concurrent lifecycle updates. Daemon shutdown keeps other seats resumable."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from opsb_core.agents import manager as mesh
from opsb_core.agents.adapters import BaseWorkerAdapter


class _Adapter(BaseWorkerAdapter):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.entered = Event()
        self.finish = Event()

    def send_turn(self, prompt, on_event=None):
        self.entered.set()
        assert self.finish.wait(10)
        return "fake worker result"

    def stop(self):
        self.finish.set()


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PARHELION_HOME", str(tmp_path / "ph"))
    monkeypatch.setenv("OPSB_HOME", str(tmp_path / "ph"))
    monkeypatch.setattr(mesh, "owned_groups", lambda _: {})
    monkeypatch.setattr(mesh, "_git_branch_and_sha", lambda _: ("", ""))
    ws = tmp_path / "contest"
    ws.mkdir()
    manager = mesh.AgentMeshManager(adapter_factory=_Adapter)
    yield manager, ws, manager._store(ws)
    manager.stop_all()


def _spawn(manager, ws):
    result = manager.spawn_agent(ws, driver="deepseek", task="work", _sprint=True)
    return result["agent"]["agent_id"]


def test_shutdown_keeps_a_live_turn_resumable_and_admin_stop_stopped(runtime):
    manager, ws, store = runtime
    stopped = _spawn(manager, ws)
    running = _spawn(manager, ws)
    idle = _spawn(manager, ws)
    assert manager._runners[running].adapter.entered.wait(10)
    idle_runner = manager._runners[idle]
    assert idle_runner.adapter.entered.wait(10)
    idle_turn_finished = Event()
    idle_runner.on_turn_end = idle_turn_finished.set
    idle_runner.adapter.finish.set()
    assert idle_turn_finished.wait(10)
    stopped_runner = manager._runners[stopped]
    assert stopped_runner.adapter.entered.wait(10)

    assert manager.stop_agent(ws, stopped)["agent"]["status"] == "stopped"
    assert not stopped_runner._thread.is_alive() and stopped not in manager._runners
    manager.stop_all()

    assert store.get_agent(stopped)["status"] == "stopped"
    assert store.get_agent(running)["status"] == "error"
    assert store.get_agent(running)["error"] == mesh.DAEMON_STOPPED
    assert store.get_agent(idle)["status"] == "error"
    assert store.get_agent(idle)["error"] == mesh.DAEMON_STOPPED
    with pytest.raises(RuntimeError, match="is stopped"):
        manager.send_message(ws, stopped, "continue")


def test_stop_of_visible_spawning_seat_prevents_its_initial_turn(runtime, monkeypatch):
    manager, ws, store = runtime
    visible, proceed = Event(), Event()
    append_message = store.append_message

    def gated_append(agent_id, direction, kind, body, **fields):
        if kind == "task":
            visible.set()
            assert proceed.wait(10)
        return append_message(agent_id, direction, kind, body, **fields)

    monkeypatch.setattr(store, "append_message", gated_append)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(_spawn, manager, ws)
        try:
            assert visible.wait(10)
            seat, = store.list_agents()
            assert seat["status"] == "spawning"
            agent_id = seat["agent_id"]
            assert manager.stop_agent(ws, agent_id)["agent"]["status"] == "stopped"
        finally:
            proceed.set()
        with pytest.raises(RuntimeError, match="Worker seat is inactive"):
            pending.result(timeout=10)

    assert agent_id not in manager._runners
    assert store.get_agent(agent_id)["status"] == "stopped"
    assert store.get_agent(agent_id)["turn_count"] == 0


@pytest.mark.parametrize("later_update", ["question", "shutdown", "provider fault"])
def test_explicit_stop_wins_over_delayed_lifecycle_update(runtime, monkeypatch, later_update):
    manager, ws, store = runtime
    agent_id = _spawn(manager, ws)
    runner = manager._runners[agent_id]
    assert runner.adapter.entered.wait(10)
    pending_write, proceed = Event(), Event()
    update_agent = store.update_agent
    desired_status = "waiting_input" if later_update == "question" else "error"

    def gated_update(aid, **fields):
        if aid == agent_id and fields.get("status") == desired_status:
            pending_write.set()
            assert proceed.wait(10)
        return update_agent(aid, **fields)

    monkeypatch.setattr(store, "update_agent", gated_update)
    with ThreadPoolExecutor(max_workers=1) as pool:
        if later_update == "question":
            pending = pool.submit(manager.worker_report, ws, agent_id, kind="question", summary="What next?")
        elif later_update == "shutdown":
            pending = pool.submit(manager.stop_all)
        else:
            pending = pool.submit(manager.suspend_driver, ws, "deepseek", "Insufficient balance")
        try:
            assert pending_write.wait(10)
            assert manager.stop_agent(ws, agent_id)["agent"]["status"] == "stopped"
        finally:
            proceed.set()
        result = pending.result(timeout=10)

    row = store.get_agent(agent_id)
    assert row["status"] == "stopped" and row["error"] == ""
    assert row["pid"] is None and row["pgid"] is None
    assert not runner._thread.is_alive()
    if later_update == "question":
        assert result["ok"]
        assert store.list_messages(agent_id=agent_id, direction="worker_to_orch")[0]["kind"] == "question"
    elif later_update == "provider fault":
        assert result["stopped"] == []
