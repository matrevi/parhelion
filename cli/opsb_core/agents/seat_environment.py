"""Trusted controller lifecycle for one offline Codex exec-server in the local Colima VM.

Only the typed app-server connection crosses into the seat. Docker, MCP, model/provider
access and the shared Git repository stay with the controller.
"""
from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import json
import os
import re
import secrets
import subprocess
import threading
from pathlib import Path

from ..config import ConfigRepository
from ..drivers.base import resolve_parhelion_home, resolve_workspace_state_dir
from ..services.workspace_meta import resolve_problem_repo
from .seat_checkout import Snapshot, snapshot, snapshot_refs

VERSION = "0.173.0-alpha.4.1"
EXEC_SHA256 = b"83d8080d5e9ee7653cd0f7c582d758353da1ad4f0d9424920019e8abb17c8f63"
IMAGE = f"parhelion-local/codex-seat:{VERSION}"
INGRESS = "haproxy@sha256:7816a9801a6846b912bc37e48529808e2fa87c3c47992441940f68e393ebcfeb"
OWNER = "io.parhelion.codex-seat"
CHECKOUT = "/workspace"
SDK_MOUNT = "/opt/parhelion-sdk"
_SENSITIVE_FILES = frozenset({"cj_accounts.json", "config.json", "id_rsa", "id_ed25519"})


def _is_sensitive_sdk_path(resolved: Path, ph: Path) -> bool:
    home = Path.home().resolve()
    exact_denied = {Path("/").resolve(), home, ph}
    if resolved in exact_denied:
        return True
    denied_trees = (
        ph / "sessions",
        ph / "workspaces",
        ph / "logs",
        ph / "cache",
        home / ".ssh",
        home / ".gnupg",
        home / ".aws",
        home / ".kube",
        home / ".codex",
        home / ".claude",
        home / ".config",
        Path("/etc"),
        Path("/private/etc"),
        Path("/root"),
    )
    for denied in denied_trees:
        try:
            dres = denied.resolve()
        except OSError:
            dres = denied
        if resolved == dres or resolved.is_relative_to(dres):
            return True
    for marker in _SENSITIVE_FILES:
        if (resolved / marker).exists():
            return True
    return False


def _dir_has_file(root: Path) -> bool:
    try:
        for dirpath, _, filenames in os.walk(root, followlinks=False):
            dp = Path(dirpath)
            for name in filenames:
                fp = dp / name
                if not fp.is_symlink() and fp.is_file():
                    return True
    except OSError:
        return False
    return False


def _resolve_sdk_mirror_dir() -> Path | None:
    """Resolve optional read-only SDK/docs mirror directory for seat mount & X-Ray inspection."""
    ph = resolve_parhelion_home().resolve()
    configured = ""
    try:
        cfg = ConfigRepository.load()
        seat_cfg = cfg.get("seat") if isinstance(cfg, dict) else None
        if isinstance(seat_cfg, dict):
            configured = str(seat_cfg.get("sdk_mirror_dir") or "").strip()
    except Exception:
        configured = ""

    raw_str = configured or str(os.environ.get("PARHELION_SDK_MIRROR") or "").strip()
    candidate = Path(raw_str).expanduser() if raw_str else (ph / "docs-mirror")
    if candidate.is_symlink() or not candidate.is_dir():
        return None
    try:
        resolved = candidate.resolve(strict=True)
    except OSError:
        return None
    if not resolved.is_dir() or _is_sensitive_sdk_path(resolved, ph):
        return None
    if not _dir_has_file(resolved):
        return None
    return resolved


def _bind_mount_is_readonly(mount: dict) -> bool:
    if "ReadOnly" in mount:
        if mount.get("ReadOnly") is not True:
            return False
        if "RW" in mount and mount.get("RW") is not False:
            return False
        return True
    if "RW" in mount:
        return mount.get("RW") is False
    return False


def docker(*args: str, data: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", "--context", "colima", *args], input=data, capture_output=True,
                          check=check, timeout=60)


def inspect(kind: str, name: str) -> dict | None:
    result = docker(kind, "inspect", name, check=False)
    if result.returncode:
        message = result.stderr.decode(errors="replace").lower()
        if "no such" in message or "not found" in message:
            return None
        raise RuntimeError(f"Unable to inspect local Colima {kind} {name}: {message.strip()}")
    return json.loads(result.stdout)[0]


def mapped_worktree(workspace: Path, tree: Path) -> bool:
    if tree.parent.name != ".worktrees":
        return False
    problem = tree.parent.parent
    if not problem.is_relative_to(workspace) or tree == workspace or len(tree.relative_to(workspace).parts) < 3:
        raise ValueError("Isolated Codex checkout is outside the workspace")
    _, repo, entry = resolve_problem_repo(workspace, problem.name)
    if not entry or repo != problem:
        raise ValueError("Isolated Codex checkout is outside its registered problem")
    return True


class SeatEnvironment:
    def __init__(self, workspace: Path, tree: Path, agent_id: str):
        self.tree = tree
        self.owner = hashlib.sha256(f"{workspace}\0{tree}\0{agent_id}".encode()).hexdigest()[:24]
        self.name = "parhelion-seat-" + self.owner
        self.ingress = self.name + "-in"
        self.private = self.name + "-net"
        self.workspace = workspace
        self.front_owner = hashlib.sha256(str(workspace).encode()).hexdigest()[:24]
        self.front = "parhelion-management-" + self.front_owner
        self.volume = self.name + "-repo"
        self.label = f"{OWNER}={self.owner}"
        self._lock = threading.RLock()
        self._opened = False
        self.token = ""
        self.url = ""

    def _owned(self, kind: str, name: str) -> dict | None:
        resource = inspect(kind, name)
        if resource:
            labels = (resource.get("Config", resource).get("Labels") or {})
            if labels.get(OWNER) != self.owner:
                raise RuntimeError(f"Refusing to adopt foreign {kind} {name}")
        return resource

    def stop(self) -> None:
        with self._lock:
            if self._opened:
                self._remove_runtime()
                self._opened = False

    def _remove_runtime(self) -> None:
        # Retain the seat-owned repository volume on stop/restart for candidate review or resume.
        for kind, names in (("container", (self.ingress, self.name)), ("network", (self.private,))):
            for name in names:
                if self._owned(kind, name):
                    args = ("-f",) if kind == "container" else ()
                    docker(kind, "rm", *args, name)
        self.url = self.token = ""

    def _prepare_management_network(self) -> None:
        # Only trusted, non-routing TCP sidecars join this frontend. Every workload
        # still has its own private bridge. One frontend leaves room for a full sprint.
        state = resolve_workspace_state_dir(self.workspace)
        state.mkdir(parents=True, exist_ok=True)
        with (state / "codex-ingress.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            label = "io.parhelion.management"
            front = inspect("network", self.front)
            if front is None:
                docker("network", "create", "--label", label + "=" + self.front_owner, self.front)
                front = inspect("network", self.front)
            if (front["Driver"] != "bridge" or front["Labels"].get(label) != self.front_owner
                    or front["Internal"] or front["EnableIPv6"]):
                raise RuntimeError("Unexpected Colima management ingress network")

    def _exec(self, *args: str, data: bytes | None = None) -> bytes:
        return docker("exec", "-i", self.name, *args, data=data).stdout

    def _import_pack(self, pack: bytes, boundaries: list[str]) -> None:
        self._exec("git", "index-pack", "--stdin", "--promisor", data=pack)
        self._exec(
            "sh", "-ec",
            'for oid do '
            'if git cat-file -p "$oid" | sed "/^$/q" | grep -q "^parent " && '
            '! grep -Fxq "$oid" .git/shallow 2>/dev/null; then '
            'printf "%s\\n" "$oid" >> .git/shallow; fi; done',
            "sh", *boundaries,
        )

    def head(self) -> str:
        return self._exec("git", "rev-parse", "--verify", "HEAD").strip().decode("ascii")

    def sync_refs(self, repo_dir: Path, refs: dict[str, str]) -> list[str]:
        with self._lock:
            if not self._opened or not refs:
                return []
            bundle = snapshot_refs(repo_dir, refs)
            self._import_pack(bundle.pack, bundle.shallow_boundaries)
            updates = "".join(f"update refs/remotes/squad/{name} {sha}\n" for name, sha in bundle.refs.items())
            self._exec("git", "update-ref", "--stdin", data=updates.encode("ascii"))
            return [f"squad/{name}" for name in bundle.refs]

    def _seed(self, snap: Snapshot) -> None:
        # The missing blobs have no promisor URL. Git can keep them in the unchanged
        # parent tree, while bounded public history stays traversable via git log/diff.
        self._exec("git", "init", "-q", "-b", snap.branch)
        self._import_pack(snap.pack, [snap.shallow_boundary or snap.base])
        for key, value in (("core.repositoryformatversion", "1"), ("extensions.partialclone", "offline"),
                           ("remote.offline.promisor", "true"), ("user.name", "Parhelion seat"),
                           ("user.email", "seat@localhost")):
            self._exec("git", "config", key, value)
        self._exec("git", "update-ref", "refs/heads/" + snap.branch, snap.base)
        self._exec("git", "read-tree", "HEAD")
        if snap.hidden_paths:
            self._exec("git", "update-index", "-z", "--skip-worktree", "--stdin", data=snap.hidden_paths)
        self._exec("git", "checkout-index", "-z", "--stdin",
                   data=b"".join(file.encode() + b"\x00" for file in snap.files))

    def start(self, binary: str) -> None:
        with self._lock:
            self._start(binary)

    def _start(self, binary: str) -> None:
        version = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=8, check=True)
        if version.stdout.strip().split()[-1] != VERSION:
            raise RuntimeError(f"Provision a matching seat executor for local Codex {version.stdout.strip()}")
        endpoint = docker("context", "inspect", "colima", "--format", "{{.Endpoints.docker.Host}}").stdout.strip()
        if not endpoint.startswith(b"unix://"):
            raise RuntimeError("The seat requires a local Colima Unix socket")
        image = inspect("image", IMAGE)
        if not image or not inspect("image", INGRESS):
            raise RuntimeError(f"Build the matching isolated runner with tools/codex-seat/build.py ({IMAGE})")
        snap = snapshot(self.tree)
        self._remove_runtime()
        self._opened = True
        self.token = secrets.token_urlsafe(32)
        fresh = self._owned("volume", self.volume) is None
        try:
            if fresh:
                docker("volume", "create", "--label", self.label, "--label", f"io.parhelion.base={snap.base}",
                       "--label", f"io.parhelion.branch={snap.branch}", self.volume)
            volume = self._owned("volume", self.volume)
            if not volume or volume["Driver"] != "local" or volume.get("Options") or volume["Labels"].get("io.parhelion.branch") != snap.branch:
                raise RuntimeError("Unexpected seat repository volume or branch")
            docker("network", "create", "--label", self.label, "--internal", "--opt",
                   "com.docker.network.bridge.gateway_mode_ipv4=isolated", self.private)
            self._prepare_management_network()
            shared = ["--label", self.label, "--read-only", "--cap-drop", "ALL", "--security-opt",
                      "no-new-privileges", "--dns", "127.0.0.1", "--cpus", "1"]
            sdk_dir = _resolve_sdk_mirror_dir()
            run_mounts = ["--mount", f"type=volume,src={self.volume},dst={CHECKOUT}"]
            if sdk_dir is not None:
                run_mounts.extend(["--mount", f"type=bind,src={sdk_dir},dst={SDK_MOUNT},readonly"])
            docker("run", "-d", "--name", self.name, *shared, "--network", self.private,
                   "--user", "10001:10001", "--memory", "512m", "--pids-limit", "96",
                   *run_mounts,
                   "--tmpfs", "/tmp:rw,nosuid,nodev,size=32m",
                   "--tmpfs", "/home/seat:rw,nosuid,nodev,size=16m,uid=10001,gid=10001,mode=0700",
                   "--workdir", CHECKOUT, image["Id"], "--listen", "ws://0.0.0.0:9890",
                   "--ws-auth", "capability-token", "--ws-token-sha256", hashlib.sha256(self.token.encode()).hexdigest())
            guest = self._owned("container", self.name)
            config = guest["HostConfig"]
            networks = guest["NetworkSettings"]["Networks"]
            raw_mounts = [m for m in guest["Mounts"] if m["Type"] != "tmpfs"]
            mounts = [(m["Type"], m.get("Name") if m["Type"] == "volume" else m.get("Source"), m["Destination"])
                      for m in raw_mounts]
            expected_mounts = [("volume", self.volume, CHECKOUT)]
            if sdk_dir is not None:
                expected_mounts.append(("bind", str(sdk_dir), SDK_MOUNT))
            mounts_match = len(mounts) == len(expected_mounts) and set(mounts) == set(expected_mounts)
            bind_mounts_ro = all(_bind_mount_is_readonly(m) for m in raw_mounts if m["Type"] == "bind")
            if (not guest["State"]["Running"] or not config["ReadonlyRootfs"] or config["Privileged"] or
                    config["CapDrop"] != ["ALL"] or "no-new-privileges" not in config["SecurityOpt"] or
                    guest["Config"]["User"] != "10001:10001" or set(networks) != {self.private} or
                    not mounts_match or not bind_mounts_ro):
                raise RuntimeError("Isolated execution boundary did not match the requested configuration")
            digest = self._exec("sha256sum", "/usr/local/bin/codex-exec-server").split()[0]
            if digest != EXEC_SHA256:
                raise RuntimeError("Seat executable does not match the verified official release")
            private = self._owned("network", self.private)
            if not private["Internal"] or private["EnableIPv6"] or private["Options"].get(
                    "com.docker.network.bridge.gateway_mode_ipv4") != "isolated":
                raise RuntimeError("Unexpected private seat network")
            lines = self._exec("cat", "/proc/net/route").splitlines()[1:]
            if any(row.split()[1] == b"00000000" for row in lines):
                raise RuntimeError("Seat has an unexpected outbound route")
            if fresh:
                self._seed(snap)
            branch = self._exec("git", "symbolic-ref", "--short", "HEAD").strip().decode()
            self._exec("git", "merge-base", "--is-ancestor", snap.base, "HEAD")
            if branch != snap.branch:
                raise RuntimeError("Private seat checkout no longer points at the assigned branch")
            # The only bridge between the networks is a fixed TCP frontend with IP forwarding off.
            backend = ipaddress.IPv4Address(networks[self.private]["IPAddress"])
            cfg = ("global\n  maxconn 16\ndefaults\n  mode tcp\n  timeout connect 5s\n"
                   "  timeout client 24h\n  timeout server 24h\nfrontend control\n  bind *:19890\n"
                   f"  default_backend executor\nbackend executor\n  server seat {backend}:9890\n")
            docker("create", "--name", self.ingress, *shared, "--user", "65534:65534", "--memory", "48m",
                   "--pids-limit", "32", "--network", self.front, "--sysctl", "net.ipv4.ip_forward=0",
                   "--publish", "127.0.0.1::19890", "--tmpfs", "/tmp:rw,nosuid,nodev,size=4m",
                   "--env", "SEAT_INGRESS_CONFIG=" + cfg, "--entrypoint", "sh", INGRESS, "-ec",
                   'printf "%s" "$SEAT_INGRESS_CONFIG" > /tmp/seat.cfg && exec haproxy -db -f /tmp/seat.cfg')
            docker("network", "connect", self.private, self.ingress)
            docker("start", self.ingress)
            port = docker("port", self.ingress, "19890/tcp").stdout.decode().strip()
            if not re.fullmatch(r"127\.0\.0\.1:[1-9][0-9]{0,4}", port):
                raise RuntimeError("Executor ingress is not bound exclusively to loopback")
            self.url = "ws://" + port
        except BaseException:
            self.stop()
            if fresh and self._owned("volume", self.volume):
                docker("volume", "rm", self.volume)
            raise


def export_candidate(workspace: Path, worktree: Path, agent_id: str, candidate_sha: str, *,
                     base_sha: str | None = None) -> tuple[str, str, bytes]:
    """Controller-only export of a reachable, exact private commit. No mount or Git writes on the host."""
    if not mapped_worktree(workspace, worktree) or not re.fullmatch(r"[0-9a-f]{40}", candidate_sha):
        raise ValueError("An isolated registered seat and an exact candidate SHA are required")
    seat = SeatEnvironment(workspace, worktree, agent_id)
    volume = seat._owned("volume", seat.volume)
    if not volume or volume.get("Driver") != "local" or volume.get("Options"):
        raise RuntimeError("The private seat repository is unavailable")
    labels = volume["Labels"]
    branch = labels["io.parhelion.branch"]
    base = base_sha or labels["io.parhelion.base"]
    if not re.fullmatch(r"[0-9a-f]{40}", base) or not re.fullmatch(r"[a-zA-Z0-9][\w./-]{0,180}", branch):
        raise ValueError("Unexpected trusted seat branch or parent")
    if candidate_sha == base:
        raise ValueError("The candidate equals the seat baseline and has no delta to export")
    # This helper has only the same seat's read-only volume. Build a fresh bare object
    # view so the producing seat cannot configure Git hooks, remotes or refs in the exporter.
    script = """
set -eu
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_NO_REPLACE_OBJECTS=1
ref=refs/heads/$1
head=$(/usr/bin/git --git-dir=/workspace/.git rev-parse --verify "$ref^{commit}")
export GIT_DIR=/tmp/export.git
/usr/bin/git init --bare -q "$GIT_DIR"
export GIT_ALTERNATE_OBJECT_DIRECTORIES=/workspace/.git/objects
printf '%s\\n' "$2" > "$GIT_DIR/shallow"
/usr/bin/git merge-base --is-ancestor "$2" "$3"
/usr/bin/git merge-base --is-ancestor "$3" "$head"
/usr/bin/git update-ref "$ref" "$3"
ulimit -f 32768
/usr/bin/git bundle create /tmp/candidate.bundle "$ref" "^$2"
/bin/cat /tmp/candidate.bundle
"""
    data = docker("run", "--rm", "--pull", "never", "--network", "none", "--read-only", "--cap-drop", "ALL",
                  "--security-opt", "no-new-privileges", "--user", "10001:10001", "--memory", "256m",
                  "--cpus", "1", "--pids-limit", "64", "--tmpfs", "/tmp:rw,nosuid,nodev,size=40m",
                  "--mount", "type=volume,src=" + seat.volume + ",dst=/workspace,readonly",
                  "--entrypoint", "/bin/sh", IMAGE, "-c", script, "sh", branch, base, candidate_sha).stdout
    if not data.startswith(b"# v2 git bundle") and not data.startswith(b"# v3 git bundle"):
        raise RuntimeError("The private seat did not produce a Git bundle")
    return branch, base, data
