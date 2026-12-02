"""Device host routing (4.3.2): each problem is pinned to one device host."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from opsb_core import device_hosts  # noqa: E402

TITLES = ["Alpha", "Beta", "Gamma", "Delta"]


def _ws(tmp_path):
    (tmp_path / "opsb.workspace.json").write_text(json.dumps({
        "layout": "clean-agents-first", "problems": [{"title": t, "path": t, "difficulty": 2} for t in TITLES]}))
    return tmp_path


def test_one_host_runs_everything(tmp_path):
    ws = _ws(tmp_path)
    assert device_hosts.device_hosts({}) == ["npu"]
    assert device_hosts.device_hosts({"npu_ssh_host": "npu", "npu_ssh_hosts": []}) == ["npu"]
    assert {device_hosts.host_for({"npu_ssh_host": "npu"}, ws, t) for t in TITLES} == {"npu"}


def test_problems_alternate_over_the_roster_and_stay_pinned(tmp_path):
    ws = _ws(tmp_path)
    cfg = {"npu_ssh_host": "npu", "npu_ssh_hosts": ["npu", "npu2", "npu2", ""]}
    assert device_hosts.device_hosts(cfg) == ["npu", "npu2"]
    assert device_hosts.assignment(cfg, ws) == {"Alpha": "npu", "Beta": "npu2", "Gamma": "npu", "Delta": "npu2"}
    # the same problem always lands on the same host, whatever the case of its name
    assert device_hosts.host_for(cfg, ws, "beta") == device_hosts.host_for(cfg, ws, "Beta") == "npu2"


def test_choosing_another_primary_keeps_every_problem_on_its_device(tmp_path):
    ws = _ws(tmp_path)
    before = device_hosts.assignment({"npu_ssh_host": "npu", "npu_ssh_hosts": ["npu", "npu2"]}, ws)
    after = device_hosts.assignment({"npu_ssh_host": "npu2", "npu_ssh_hosts": ["npu", "npu2"]}, ws)
    assert before == after
    # a primary outside the pool still runs tests, in front of it
    assert device_hosts.device_hosts({"npu_ssh_host": "npu3", "npu_ssh_hosts": ["npu", "npu2"]}) == ["npu3", "npu", "npu2"]


def test_set_pool_keeps_the_primary_and_clears_a_single_host_pool():
    cfg = {"npu_ssh_host": "npu"}
    assert device_hosts.set_pool(cfg, ["npu2", "npu2", ""]) == ["npu", "npu2"]
    assert cfg["npu_ssh_hosts"] == ["npu", "npu2"]
    assert device_hosts.set_pool(cfg, []) == ["npu"]
    assert cfg["npu_ssh_hosts"] == []


def test_a_pin_overrides_the_roster_order_only_for_a_known_host(tmp_path):
    ws = _ws(tmp_path)
    cfg = {"npu_ssh_host": "npu", "npu_ssh_hosts": ["npu2"], "npu_host_by_problem": {"Alpha": "npu2", "Beta": "gone"}}
    assert device_hosts.host_for(cfg, ws, "Alpha") == "npu2"
    assert device_hosts.host_for(cfg, ws, "Beta") == "npu2"  # unknown pin: back to the roster order
    assert device_hosts.host_for(cfg, ws, "NotInRoster") in ("npu", "npu2")


def test_cold_host_routing_reads_legacy_metadata_without_loading_board_services(tmp_path):
    legacy = tmp_path / "fixture"
    legacy.mkdir()
    (legacy / "problems.json").write_text(json.dumps([{"title": title} for title in TITLES]))
    script = """
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from opsb_core import device_hosts

workspace = Path(sys.argv[2])
cfg = {"npu_ssh_hosts": ["npu", "npu2"]}
assert device_hosts.host_for(cfg, workspace, "Beta") == "npu2"
assert "opsb_core.services.contest_service" not in sys.modules

from opsb_core.services import contest_service, workspace_meta
assert contest_service.resolve_workspace_meta is workspace_meta.resolve_workspace_meta
assert contest_service.default_contest_title is workspace_meta.default_contest_title
"""
    cli_dir = str(Path(__file__).resolve().parents[1])
    env = dict(os.environ, PARHELION_HOME=str(tmp_path), OPSB_DEVICE_ISOLATED="0",
               OPSB_DEVICE_WORK_PREFIX="fixture")
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, cli_dir, str(tmp_path)],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
