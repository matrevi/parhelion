"""SSH transport for reference runs and their private remote checkouts."""
from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import tarfile
import tempfile
from collections.abc import Sequence
from contextlib import contextmanager
from pathlib import Path

# The source archive contains exactly the named commit. The remote process owns and
# removes its scratch directory; even concurrent runs of the same SHA never share files.
BOOTSTRAP = """
import base64, json, pathlib, subprocess, sys, tarfile, tempfile
cfg = json.loads(sys.stdin.buffer.readline())
tmp_parent = cfg.get('case_tmp_dir') or None
if tmp_parent:
    pathlib.Path(tmp_parent).mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(prefix='opsb-case-', dir=tmp_parent) as temp:
    root = pathlib.Path(temp).resolve()
    repo = root/'repo'
    repo.mkdir()
    # A paired run ships both commits, under cand/ (the candidate) and base/ (the baseline).
    trees = {'cand/': repo, 'base/': root/'base'} if cfg.get('compare') else {'': repo}
    with tarfile.open(fileobj=sys.stdin.buffer,mode='r|gz') as archive:
        for member in archive:
            prefix = next((p for p in trees if member.name.startswith(p) or member.name == p.rstrip('/')), None)
            if prefix is None:
                raise ValueError('Unsupported archive member: '+member.name)
            target = trees[prefix]
            target.mkdir(exist_ok=True)
            member.name = member.name[len(prefix):]
            if not member.name:
                continue  # the prefix directory itself
            dest = (target/member.name).resolve()
            if not dest.is_relative_to(target) or not (member.isdir() or member.isfile()):
                raise ValueError('Unsupported archive member: '+member.name)
            archive.extract(member,target)
    engine = root/'reference_cases.py'
    engine.write_text(cfg.pop('engine'))
    for name in ('lanes','case_batch','case_cache','device_broker','profiler_capture','case_pairs','early_abort'):
        source = cfg.pop(name, None)
        if source is not None:
            (root/(name+'.py')).write_text(source)
    for name in ('prebuilt_sample', 'prebuilt_base_sample'):
        if name in cfg:
            sample = root/name
            sample.write_bytes(base64.b64decode(cfg[name], validate=True))
            sample.chmod(0o700)
            cfg[name] = str(sample)
    (root/'config.json').write_text(json.dumps(cfg))
    # 4.3.1: a cancelled run or a dropped link ends the ssh session, and this process is re-parented.
    # Stop the engine then: closing its broker connection cancels the job and frees the device,
    # instead of the device finishing every case of a run nobody is waiting for.
    import os, signal, threading, time
    parent = os.getppid()
    proc = subprocess.Popen([sys.executable,'-u',str(engine)],cwd=repo,start_new_session=True)
    def _watch():
        while proc.poll() is None:
            if os.getppid() != parent:
                for sig, grace in ((signal.SIGTERM, 5.0), (signal.SIGKILL, 0.0)):
                    try:
                        os.killpg(proc.pid, sig)
                    except OSError:
                        return
                    end = time.monotonic() + grace
                    while proc.poll() is None and time.monotonic() < end:
                        time.sleep(0.1)
                return
            time.sleep(1)
    threading.Thread(target=_watch, daemon=True).start()
    sys.exit(proc.wait())
"""


def announce(run_id, folder, level, selected):
    """The `OPSB_RUN_STARTED` line of the `opsb test` stdout protocol."""
    print("OPSB_RUN_STARTED " + json.dumps(
        {"run_id": run_id, "dir": str(Path(folder).resolve()), "level": level, "selected": selected}),
        flush=True)


def ssh_command(host: str, script: str, *, connect_timeout: int = 10,
                options: Sequence[str] = ()) -> list[str]:
    return ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect_timeout}",
            *options, "--", host, "bash -lc " + shlex.quote(script)]


def write_archive(out, repo, sha, base_sha=None):
    """``git archive`` of ``sha``; a paired run also carries ``base_sha``, both under a prefix."""
    if not base_sha:
        subprocess.run(["git", "-C", repo, "archive", "--format=tar.gz", sha], stdout=out, check=True)
        return
    with tarfile.open(fileobj=out, mode="w|gz") as merged:
        for prefix, rev in (("cand/", sha), ("base/", base_sha)):
            tree = subprocess.run(["git", "-C", repo, "archive", "--format=tar", f"--prefix={prefix}", rev],
                                  stdout=subprocess.PIPE, check=True).stdout
            with tarfile.open(fileobj=io.BytesIO(tree), mode="r:") as part:
                for member in part:
                    merged.addfile(member, part.extractfile(member) if member.isfile() else None)


@contextmanager
def remote_case_process(repo, sha, host, cfg, env_script):
    shell = (f"source {shlex.quote(env_script)} >/dev/null && " if env_script else "")
    shell += "exec python3 -u -c " + shlex.quote(BOOTSTRAP)
    with tempfile.TemporaryFile() as payload:
        payload.write((json.dumps(cfg) + "\n").encode())
        payload.flush()
        write_archive(payload, repo, sha, cfg.get("compare"))
        payload.seek(0)
        multiplex = [] if os.environ.get("OPSB_SSH_MULTIPLEX") == "0" else [
            "-o", "ControlMaster=auto", "-o", "ControlPersist=120", "-o", "ControlPath=/tmp/opsb-ssh-%C",
        ]
        cmd = ssh_command(host, shell, connect_timeout=15, options=multiplex)
        with subprocess.Popen(cmd, stdin=payload, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, errors="replace") as proc:
            yield proc
