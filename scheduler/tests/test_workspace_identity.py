"""Worker worktrees share their contest's platform state."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scheduler import parhelion_paths
from opsb_core import config


def test_worktree_paths_map_to_the_contest_workspace(tmp_path):
    contest = tmp_path / "contest"
    worktree = contest / "Op" / ".worktrees" / "sprint-solo"
    worktree.mkdir(parents=True)
    (contest / "opsb.workspace.json").write_text("{}")
    for module in (config, parhelion_paths):
        assert module.workspace_id(worktree) == module.workspace_id(contest)
        assert module.canonical_workspace(worktree) == contest.resolve()
    stray = tmp_path / "other" / ".worktrees" / "x"
    stray.mkdir(parents=True)
    assert parhelion_paths.canonical_workspace(stray) == stray.resolve()


def test_scheduler_entrypoints_share_workspace_discovery(tmp_path, monkeypatch):
    from scheduler import backfill_status, cli_bridge

    detect = parhelion_paths.detect_default_workspace
    assert cli_bridge.detect_default_workspace is backfill_status.detect_default_workspace is detect

    contest = tmp_path / "contest"
    nested = contest / "bench" / "Op"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    monkeypatch.delenv("OPSB_WORKSPACE", raising=False)
    monkeypatch.setattr(parhelion_paths, "device_setting", lambda _: "bench")
    assert detect() == nested.resolve()

    (contest / "bench" / "problems.json").write_text("[]")
    assert detect() == contest.resolve()
    (contest / "opsb.workspace.json").write_text("{}")
    (contest / "bench" / "problems.json").unlink()
    assert detect() == contest.resolve()

    override = tmp_path / "selected"
    monkeypatch.setenv("OPSB_WORKSPACE", str(override))
    assert detect() == override.resolve()


@pytest.mark.parametrize("scheduler_first", [True, False])
def test_scheduler_and_cli_share_active_config_modules(tmp_path, scheduler_first):
    root = Path(__file__).resolve().parents[2]
    env = dict(os.environ, PARHELION_HOME=str(tmp_path), OPSB_VENV_BOOTSTRAPPED="1")
    env.pop("PYTHONPATH", None)
    probe = """
import runpy
import sys
from unittest.mock import patch

if sys.argv[1] == "True":
    import scheduler
runpy.run_path("cli/opsb")

from opsb_core import config, device_env
from scheduler import health, judge_compile, offload_plan, parhelion_paths

with patch.object(config.ConfigRepository, "load", return_value={"cpu_ssh_hosts": ["fixture-cpu"]}):
    assert judge_compile._cpu_host() == "fixture-cpu"
    assert offload_plan.is_cpu_host("fixture-cpu")
with patch.object(device_env, "device_text", return_value="fixture-arch"):
    assert parhelion_paths.device_setting("arch") == "fixture-arch"
assert health._cli("device_env", "device_text") is device_env.device_text
assert not any(name == "cli.opsb_core" or name.startswith("cli.opsb_core.") for name in sys.modules)
"""
    subprocess.run([sys.executable, "-c", probe, str(scheduler_first)], env=env, cwd=root,
                   check=True, capture_output=True, text=True, timeout=15)
