"""Compile an isolated ASC build tree on a CPU host and cache cross-host ABI decisions."""
from __future__ import annotations

import fcntl
import functools
import io
import json
import os
import re
import shlex
import subprocess
import tarfile
import time
from pathlib import Path, PurePosixPath
from typing import Any

from .cpu_sim import SSH_OPTIONS
from .parhelion_paths import atomic_write_json, get_parhelion_home

TTL = 24 * 3600
RUNTIME = Path(__file__).resolve().parents[1] / "runtime" / "npu_runtime"
ABI_MARKER = "OPSB_HOST_ABI "
ARTIFACT = b"OPSB_BUILD_ARTIFACT "
FAILURE = "OPSB_BUILD_COMPILER_FAILED"
_RECENT_ABIS: dict[tuple[str, str], tuple[tuple[str, str, str], tuple[str, str, str]]] = {}
TOOLCHAIN = '${ASCEND_HOME_PATH:-${ASCEND_TOOLKIT_HOME:-${TOOLCHAIN_HOME:-}}}'


def _ssh(host: str, script: str) -> list[str]:
    return ["ssh", *SSH_OPTIONS, "--", host, "bash -lc " + shlex.quote(script)]


def probe_host_abi(host: str) -> tuple[str, str, str]:
    """Return architecture, GLIBC version, and the resolved CANN installation."""
    return _probe(host, int(time.time()) // 900)


@functools.lru_cache(maxsize=32)
def _probe(host: str, window: int) -> tuple[str, str, str]:
    from cli.opsb_core.config import ConfigRepository
    from cli.opsb_core.device_hosts import host_role

    cfg = ConfigRepository.load()
    device = cfg.get("device") or {}
    env = ""
    if host_role(cfg, host) == "npu":
        env = os.getenv("OPSB_TOOLCHAIN_ENV", device.get("toolchain_env") or "")
        if not env and device.get("toolchain_dir"):
            env = device["toolchain_dir"].rstrip("/") + "/set_env.sh"
    source = f"set -e\nsource {shlex.quote(env)} >/dev/null\n" if env else ""
    script = (source + f'cann="{TOOLCHAIN}"\n'
              f'printf "{ABI_MARKER}%s\\t%s\\t%s\\n" "$(uname -m)" '
              '"$(getconf GNU_LIBC_VERSION)" "$(test -z "$cann" || readlink -f -- "$cann")"')
    raw = subprocess.check_output(_ssh(host, script), timeout=15, text=True, stderr=subprocess.PIPE)
    line = next((line for line in raw.splitlines() if line.startswith(ABI_MARKER)), "")
    fields = line[len(ABI_MARKER):].split("\t")
    if len(fields) != 3 or not fields[0] or not re.search(r"\d+\.\d+", fields[1]):
        raise ValueError("host ABI probe returned incomplete data")
    return fields[0], fields[1].split()[-1], fields[2]


def _key(cpu_host, npu_host, cpu_abi, npu_abi):
    return json.dumps([cpu_host, npu_host, cpu_abi[2], npu_abi[2]], separators=(",", ":"))


def _cache(key, cache_dir, verdict=None):
    path = Path(cache_dir or get_parhelion_home() / "cache") / "compile_offload_abi.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            data = {}
        cutoff = time.time() - TTL
        records = {
            k: v for k, v in (data.items() if isinstance(data, dict) else ())
            if isinstance(v, dict) and isinstance(v.get("checked_at"), (float, int))
            and v["checked_at"] >= cutoff and isinstance(v.get("compatible"), bool)
            and isinstance(v.get("reason"), str)
        }
        if verdict is not None:
            existing = records.get(key)
            # A concurrently observed loader/transport failure takes precedence over a static match.
            if existing and existing.get("abi") == verdict[2] and not existing["compatible"] and verdict[0]:
                return existing
            records[key] = dict(checked_at=time.time(), compatible=verdict[0], reason=verdict[1], abi=verdict[2])
            atomic_write_json(path, records)
        return records.get(key)


def check_offload_compatible(cpu_host, npu_host, *, mode="auto", cache_dir=None) -> tuple[bool, str]:
    if mode not in ("auto", "on") or cpu_host == npu_host:
        return False, "disabled"
    try:
        cpu, npu = probe_host_abi(cpu_host), probe_host_abi(npu_host)
        _RECENT_ABIS[cpu_host, npu_host] = cpu, npu
        key = _key(cpu_host, npu_host, cpu, npu)
        abi = [list(cpu[:2]), list(npu[:2])]
        value = _cache(key, cache_dir)
        if value and value.get("abi") == abi:
            return value["compatible"], value["reason"]
        if cpu[0] != npu[0]:
            verdict = False, "architecture mismatch"
        elif _version(cpu[1]) > _version(npu[1]):
            verdict = False, "CPU GLIBC is newer than NPU GLIBC"
        else:
            verdict = True, "architecture and GLIBC compatible"
        value = _cache(key, cache_dir, (*verdict, abi))
        return value["compatible"], value["reason"]
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return False, f"ABI probe unavailable: {exc}"


def mark_incompatible(cpu_host, npu_host, reason, *, cache_dir=None):
    try:
        cpu, npu = _RECENT_ABIS.get((cpu_host, npu_host)) or (probe_host_abi(cpu_host), probe_host_abi(npu_host))
        _cache(_key(cpu_host, npu_host, cpu, npu), cache_dir, (False, reason, [list(cpu[:2]), list(npu[:2])]))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # failure to persist a cache entry must not block the NPU fallback


def _version(value):
    match = re.search(r"(\d+)\.(\d+)", value)
    if match is None:
        raise ValueError("unrecognized GLIBC release")
    return tuple(map(int, match.groups()))


REMOTE_BUILD = r"""
import json, os, pathlib, subprocess, sys, time
from lanes import compile_lane
from reference_cases import object_bytes, template_instantiations
cfg = json.loads(sys.argv[1])
tree = pathlib.Path('src').resolve()
started = time.monotonic()
with compile_lane(cfg) as jobs:
    subprocess.run(['cmake', '-S', '.', '-B', 'build', '-DCMAKE_ASC_RUN_MODE=npu',
                    '-DCMAKE_ASC_ARCHITECTURES=' + cfg['arch'], *cfg['flags']],
                   cwd=tree, check=True, stdout=sys.stderr)
    built = subprocess.run(['cmake', '--build', 'build', '--parallel', str(jobs)], cwd=tree, stdout=sys.stderr)
    if built.returncode:
        print('OPSB_BUILD_COMPILER_FAILED', file=sys.stderr)
        sys.exit(42)
binary = (tree / 'build/sample').read_bytes()
metrics = object_bytes(tree / 'build')
metrics.update(build_sec=round(time.monotonic() - started, 3), template_instantiations=template_instantiations(tree),
               compiler_toolchain=os.path.realpath(os.environ.get('ASCEND_HOME_PATH') or
                   os.environ.get('ASCEND_TOOLKIT_HOME') or os.environ.get('TOOLCHAIN_HOME') or '') if
                   any(os.environ.get(k) for k in ('ASCEND_HOME_PATH', 'ASCEND_TOOLKIT_HOME', 'TOOLCHAIN_HOME')) else 'login')
print('OPSB_BUILD_ARTIFACT ' + json.dumps(metrics), flush=True)
sys.stdout.buffer.write(binary)
"""


def _tar_sources(files, modes):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name in ("lanes.py", "reference_cases.py"):
            archive.add(RUNTIME / name, arcname=name)
        for name, payload in files.items():
            path = PurePosixPath(name)
            if path.is_absolute() or ".." in path.parts or not path.parts:
                raise ValueError(f"Unsupported build file: {name}")
            entry = tarfile.TarInfo(str(PurePosixPath("src") / path))
            entry.size = len(payload)
            entry.mode = modes.get(name, 0o644) & 0o777
            archive.addfile(entry, io.BytesIO(payload))
    return buffer.getvalue()


def build_sample_on_cpu(cpu_host: str, source_files: dict[str, bytes], *, arch: str, jobs: int = 8,
                        timeout: float = 180.0, source_modes=None, title="", sha="", run_id=None,
                        env_script="", flags=()) -> dict[str, Any]:
    """Ship source over stdin; return the executable and Phase A metrics or a typed failure."""
    cfg = dict(arch=arch, jobs=jobs, title=title, sha=sha, run_id=run_id, flags=list(flags))
    launch = "python3 -u -c " + shlex.quote(REMOTE_BUILD) + " " + shlex.quote(json.dumps(cfg))
    source = f"source {shlex.quote(env_script)} >&2\n" if env_script else ""
    script = ("set -e\nwork=$(mktemp -d)\ntrap 'rm -rf -- \"$work\"' EXIT\ntrap 'exit 124' HUP INT TERM\n"
              'cd "$work"\ntar -xzf -\n' + source
              + f"timeout -k 2s {max(1, int(timeout - 4))}s {launch}")
    try:
        proc = subprocess.run(_ssh(cpu_host, script), input=_tar_sources(source_files, source_modes or {}),
                              capture_output=True, timeout=timeout)
        log = proc.stderr.decode("utf-8", "replace")
        if proc.returncode:
            if proc.returncode == 42 and FAILURE in log:
                from .judge_compile import error_summary
                return {"compile_failed": True, "error_summary": error_summary(log.replace(FAILURE, "")), "log": log}
            return {"infra_error": True, "error_summary": log[-1500:] or f"CPU build exit {proc.returncode}"}
        _, marker, artifact = proc.stdout.partition(ARTIFACT)
        header, _, sample = artifact.partition(b"\n")
        if not marker or not sample.startswith(b"\x7fELF"):
            return {"infra_error": True, "error_summary": "CPU build did not return a sample executable"}
        metrics = json.loads(header)
        return {**metrics, "kernel_o_bytes": metrics["kernel_o_sum_bytes"], "sample": sample}
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return {"infra_error": True, "error_summary": str(exc)}
