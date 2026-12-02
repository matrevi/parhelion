"""Bind a managed worker to its own loopback MCP route and keep SSH in the daemon."""
from __future__ import annotations

import hmac
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from . import config
from . import worker_sandbox
from .drivers.base import resolve_workspace_state_dir


def relay_file(workspace, agent_id):
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", agent_id):
        raise ValueError("Invalid worker identity")
    return resolve_workspace_state_dir(workspace).parent / "agents" / agent_id / "relay.json"


def worker_token(secret, workspace, agent_id):
    identity = json.dumps(["mcp/worker", str(workspace.resolve()), agent_id]).encode()
    return hmac.digest(secret.encode(), identity, "sha256").hex()


REVIEWER_ROLES = frozenset({"bench_reviewer", "bench-reviewer", "bench_calibrator",
                            "bench-author", "bench_author", "calibration", "harness"})
READONLY_ROLES = REVIEWER_ROLES | {"scout", "knowledge"}


def _canon(path: Path | str) -> str:
    try:
        return str(Path(path).expanduser().resolve())
    except OSError:
        return str(path)


def readonly_seatbelt_rules(
    workspace: Path | str,
    *,
    worktree_mode: str = "isolated",
    role_label: str = "worker",
    repo_dir: Path | str | None = None,
    docs_mirror: Path | str | None = None,
    parhelion: Path | None = None,
    runtime_dir: Path | str | None = None,
) -> list[str]:
    """macOS Seatbelt ``(deny file-write* ...)`` rules for read-only / auxiliary worker seats.

    Protect source even in a temporary checkout, then allow the seat's specific runtime paths.
    """
    norm_role = str(role_label or "worker").strip().lower()
    is_ro = str(worktree_mode or "isolated").strip().lower() == "readonly" or norm_role in READONLY_ROLES
    if not is_ro:
        return []
    ws_canon = _canon(workspace)
    ws_data = _canon(config.workspace_data_dir(workspace))
    bench_specs = _canon(Path(ws_data) / "bench-specs")
    agents_dir = _canon(Path(ws_canon) / ".agents")
    ph = _canon(parhelion if parhelion is not None else worker_sandbox.parhelion_home())
    rules = [f'(allow file-write* (subpath {json.dumps(path)}))'
             for path in ("/tmp", "/private/tmp", "/private/var/folders")]

    if norm_role == "scout":
        rules.append(f'(deny file-write* (subpath {json.dumps(ws_canon)}))')
        if repo_dir is not None:
            repo_c = _canon(repo_dir)
            if repo_c != ws_canon:
                rules.append(f'(deny file-write* (subpath {json.dumps(repo_c)}))')
        rules.append(f'(deny file-write* (subpath {json.dumps(bench_specs)}))')
        rules.append(f'(deny file-write* (subpath {json.dumps(agents_dir)}))')
        mirror = docs_mirror
        if mirror is None:
            try:
                from .commands.docs_cmd import mirror_dir
                mirror = mirror_dir()
            except Exception:
                mirror = None
        if mirror is not None:
            rules.append(f'(allow file-write* (subpath {json.dumps(_canon(Path(mirror) / "web"))}))')
    elif norm_role == "knowledge":
        rules.append(f'(deny file-write* (subpath {json.dumps(ws_canon)}))')
        if repo_dir is not None:
            repo_c = _canon(repo_dir)
            if repo_c != ws_canon:
                rules.append(f'(deny file-write* (subpath {json.dumps(repo_c)}))')
        rules.append(f'(deny file-write* (subpath {json.dumps(agents_dir)}))')
        rules.append(f'(deny file-write* (subpath {json.dumps(bench_specs)}))')
        for pillar in ("hardware", "snippets", "bugs", "community"):
            rules.append(f'(deny file-write* (subpath {json.dumps(_canon(Path(ph) / pillar))}))')
        staging = _canon(Path(ws_data) / "staging" / "knowledge")
        rules.append(f'(allow file-write* (subpath {json.dumps(staging)}))')
    else:
        target_repo = _canon(repo_dir if repo_dir is not None else workspace)
        rules.append(f'(deny file-write* (subpath {json.dumps(target_repo)}))')
        rules.append(f'(deny file-write* (subpath {json.dumps(_canon(Path(target_repo) / ".worktrees"))}))')
        rules.append(f'(deny file-write* (subpath {json.dumps(bench_specs)}))')
        rules.append(f'(deny file-write* (subpath {json.dumps(agents_dir)}))')

    if runtime_dir is not None:
        rules.append(f'(allow file-write* (subpath {json.dumps(_canon(runtime_dir))}))')
    return rules


def prepare_worker_command(
    cmd,
    env,
    workspace,
    agent_id,
    *,
    worktree_mode: str = "isolated",
    role_label: str = "worker",
    repo_dir: Path | str | None = None,
    docs_mirror: Path | str | None = None,
    runtime_dir: Path | str | None = None,
):
    """Bind one worker to its own route and wrap its process in the worker sandbox profile.

    The relay carries the *scoped* token, which only authenticates ``/v1/mcp/worker/<id>`` for
    this workspace, so a worker cannot reach another seat's route or the orchestrator route.
    The profile adds the judge credential stores to the SSH and daemon-token denies
    (``worker_sandbox.read_deny_paths``) for the whole process tree, the MCP server included,
    and OS-enforced ``file-write*`` denies for read-only / auxiliary seats.
    """
    state = json.loads(config.DAEMON_STATE_PATH.read_text())
    path = relay_file(workspace, agent_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), "w") as file:
        json.dump({"port": state["port"], "token": worker_token(state["token"], workspace, agent_id)}, file)
    if sys.platform != "darwin":
        raise RuntimeError("Managed worker SSH isolation requires macOS")
    extra = [("subpath", str(Path.home() / ".ssh")),
             ("literal", str(config.DAEMON_STATE_PATH.resolve()))]
    profile = worker_sandbox.seatbelt_profile(extra=extra)
    profile += readonly_seatbelt_rules(
        workspace,
        worktree_mode=worktree_mode,
        role_label=role_label,
        repo_dir=repo_dir,
        docs_mirror=docs_mirror,
        runtime_dir=runtime_dir,
    )
    profile += ['(deny network-outbound (remote tcp "*:22"))', '(deny process-exec (regex #"/(ssh|scp|sftp)$"))']
    env.pop("SSH_AUTH_SOCK", None)
    return [worker_sandbox.SANDBOX_EXEC, "-p", "\n".join(profile), *cmd]


def forward_worker_request(workspace, agent_id, payload):
    state = json.loads(relay_file(workspace, agent_id).read_text())
    query = urllib.parse.urlencode({"workspace": str(workspace)})
    url = f"http://127.0.0.1:{int(state['port'])}/v1/mcp/worker/{agent_id}?{query}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={
        "Content-Type": "application/json", "X-Opsb-Token": state["token"]})
    with urllib.request.urlopen(req, timeout=None) as response:
        body = response.read()
    return json.loads(body) if body else None
