"""Worker worktrees share their contest's platform state."""
from cli.opsb_core import config
from scheduler import parhelion_paths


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
