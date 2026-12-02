"""The app's test registry, on-demand run detail and driver-suspension release (4.1 route #4)."""
from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

CLI_DIR = Path(__file__).resolve().parents[1]
if str(CLI_DIR) not in sys.path:
    sys.path.insert(0, str(CLI_DIR))

from opsb_core.agents.manager import SUSPENDED_ERROR, AgentMeshManager  # noqa: E402
from opsb_core.daemon import server  # noqa: E402
from opsb_core.daemon.server import _ThreadingHTTPServer, _make_handler  # noqa: E402
from opsb_core.drivers.session_store import resolve_workspace_state_dir  # noqa: E402
from opsb_core.services import test_runs  # noqa: E402


def _record(ws: Path, rid: str, **fields) -> dict:
    rec = {"request_id": rid, "problem": "Op", "sha": "a" * 40, "level": "standard", "status": "finished",
           "created_at": "2026-11-26T08:00:00+00:00", "finished_at": "2026-11-26T08:01:00+00:00",
           "run_id": "r" * 32, "exit_code": 0, "digest": {"summary": {"total": 3, "passed": 3}},
           "progress": {"phase": "finish", "cases_done": 3, "selected": 3, "wait_sec": 0.5, "hold_sec": 4.0}}
    rec.update(fields)
    test_runs._write(ws, rec)
    return rec


class RegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.ws = Path(tmp.name)

    def test_rows_are_compact_newest_first_and_carry_their_own_timings(self) -> None:
        _record(self.ws, "1" * 32)
        events = self.ws / "run"
        events.mkdir()
        (events / "events.jsonl").write_text("\n".join(json.dumps(e) for e in (
            {"event": "launch"}, {"event": "device_batch", "wait_sec": 2.0, "hold_sec": 3.5}, {"event": "case"})))
        log = self.ws / "run.log"
        log.write_text("OPSB_RUN_STARTED " + json.dumps({"run_id": "s" * 32, "dir": str(events), "selected": 15}) + "\n")
        _record(self.ws, "2" * 32, status="running", created_at="2026-11-26T08:05:00+00:00", finished_at=None,
                digest=None, log=str(log), pid=None, progress=None, compare="b" * 40)
        rows = test_runs.registry_view(self.ws)
        self.assertEqual([r["request_id"] for r in rows], ["2" * 32, "1" * 32])
        running, done = rows
        self.assertEqual((running["cases_done"], running["cases"], running["wait_sec"], running["hold_sec"]),
                         (1, 15, 2.0, 3.5))
        self.assertEqual(running["compare"], "b" * 7)
        self.assertEqual(done["e2e_sec"], 60.0)
        self.assertTrue(done["has_digest"] and not running["has_digest"])
        self.assertNotIn("digest", done)  # digests are fetched on demand
        self.assertEqual(len(test_runs.registry_view(self.ws, limit=1)), 1)

    def test_many_records_read_only_the_recent_window_and_keep_known_active_runs(self) -> None:
        start = datetime(2026, 11, 26, tzinfo=timezone.utc)
        ids = [f"{i:032x}" for i in range(200)]
        # The newest 64 files tie by mtime and their created_at order is reversed.
        order = range(136, 200)[::-1]
        for i in [*range(136), *order]:
            status = {199: "running", 198: "queued"}.get(i, "finished")
            _record(self.ws, ids[i], status=status, created_at=(start + timedelta(minutes=i)).isoformat())
            mtime = 10**18 + min(i, 136) * 10**9
            os.utime(test_runs._record_path(self.ws, ids[i]), ns=(mtime, mtime))
        expected = ids[-12:][::-1]
        with mock.patch.object(test_runs, "_read_record", wraps=test_runs._read_record) as read:
            self.assertEqual([r["request_id"] for r in test_runs.registry_view(self.ws)], expected)
            self.assertEqual(read.call_count, 64)
            self.assertEqual([r["request_id"] for r in test_runs.registry_view(self.ws)], expected)
            self.assertEqual(read.call_count, 64)

            for request_id in ids[-2:]:
                os.utime(test_runs._record_path(self.ws, request_id), ns=(1, 1))
            rows = test_runs.registry_view(self.ws)
            self.assertEqual([r["request_id"] for r in rows], expected)
            self.assertEqual([r["status"] for r in rows[:2]], ["running", "queued"])
            self.assertEqual(read.call_count, 68)  # two changed files and two entering the window

    def test_registry_cache_refreshes_on_atomic_same_mtime_and_size_replacement(self) -> None:
        request_id = "a" * 32
        record = _record(self.ws, request_id, status="queued")
        path = test_runs._record_path(self.ws, request_id)
        original = path.stat()
        self.assertEqual(test_runs.registry_view(self.ws)[0]["status"], "queued")
        test_runs._write(self.ws, {**record, "status": "failed"})
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
        self.assertEqual(path.stat().st_size, original.st_size)
        self.assertEqual(test_runs.registry_view(self.ws)[0]["status"], "failed")

    def test_hot_registry_shares_rows_per_workspace_until_ttl_expires(self) -> None:
        clock = mock.Mock(return_value=10.0)
        rows = [{"request_id": "test"}]
        with mock.patch.object(server, "time", types.SimpleNamespace(monotonic=clock)), \
                mock.patch.object(server, "_TEST_REGISTRY_CACHE", {}), \
                mock.patch.object(test_runs, "registry_view", return_value=rows) as view, \
                ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(server._test_registry, [self.ws, self.ws])), [rows, rows])
            view.assert_called_once_with(self.ws)
            server._test_registry(self.ws / "other")
            self.assertEqual(view.call_count, 2)
            clock.return_value += 1.0
            self.assertEqual(server._test_registry(self.ws), rows)
            self.assertEqual(view.call_count, 3)


class SuspensionRowsTest(unittest.TestCase):
    def test_rows_name_the_workers_the_fault_stopped(self) -> None:
        mgr = AgentMeshManager()
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            path = resolve_workspace_state_dir(ws) / "driver_suspensions.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"deepseek": {
                "since": "2026-11-26T04:00:00Z", "reason": "balance exhausted",
            }}), encoding="utf-8")
            workers = [{"agent_id": "w1", "driver": "deepseek", "error": SUSPENDED_ERROR},
                       {"agent_id": "w2", "driver": "deepseek", "error": ""},
                       {"agent_id": "w3", "driver": "codex", "error": SUSPENDED_ERROR}]
            rows = mgr.suspension_rows(ws, workers)
            self.assertEqual(rows, [{"driver": "deepseek", "since": "2026-11-26T04:00:00Z",
                                     "reason": "balance exhausted", "workers": ["w1"]}])
            self.assertTrue(mgr.clear_driver_suspension(ws, "DeepSeek"))
            self.assertEqual(mgr.suspension_rows(ws, workers), [])


class RouteTest(unittest.TestCase):
    def test_run_detail_and_resume_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _record(ws, "3" * 32)
            cleared = []
            runtime = types.SimpleNamespace(
                token="admin", resolve_ws=lambda _ws: ws,
                agent_mesh=types.SimpleNamespace(clear_driver_suspension=lambda w, d: cleared.append(d) or True),
            )
            server = _ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(runtime, threading.Event()))
            port = int(server.server_address[1])
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                def call(method, path, token="admin"):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request(method, path, body=b"{}" if method == "POST" else None, headers={"X-Opsb-Token": token})
                    resp = conn.getresponse()
                    status, body = resp.status, json.loads(resp.read() or b"{}")
                    conn.close()
                    return status, body

                status, detail = call("GET", "/v1/test-runs/" + "3" * 32)
                self.assertEqual((status, detail["run"]["digest"]["summary"]["passed"]), (200, 3))
                self.assertEqual(call("GET", "/v1/test-runs/" + "9" * 32)[0], 404)
                self.assertEqual(call("POST", "/v1/drivers/deepseek/resume"),
                                 (200, {"ok": True, "driver": "deepseek", "cleared": True,
                                        "resumed_seats": [], "orchestrator": ""}))
                self.assertEqual(cleared, ["deepseek"])
                self.assertEqual(call("POST", "/v1/drivers/deepseek/resume", token="worker")[0], 401)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
