"""Run the committed template's CPU twin without entering the device queue."""
from __future__ import annotations

import re
import shlex
import subprocess
import time
import uuid
from pathlib import Path

from .parhelion_paths import atomic_write_json

NO_CPU_HOST = "No CPU host configured in cpu_ssh_hosts; add one via opsb ssh pool --cpu --add <alias>"
SSH_OPTIONS = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=10")
REMOTE_SIM = r"""
set -e
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
trap 'exit 124' HUP INT TERM
tar -xf - -C "$work"
slots="$HOME/.opsb/sim_slots"
mkdir -p "$slots"
deadline=$((SECONDS + 120))
while ((SECONDS < deadline)); do
    for index in 0 1 2 3; do
        exec 9>"$slots/slot-$index.lock"
        if flock -n 9; then
            cd "$work"
            rc=0
            BUILD_JOBS=8 timeout -k 2s "$((deadline - SECONDS + 1))s" bash run.sh cpu || rc=$?
            set +e
            exit "$rc"
        fi
        exec 9>&-
    done
    sleep 0.2
done
echo 'Timed out waiting for a CPU simulation slot' >&2
set +e
exit 124
"""
_MISMATCH = re.compile(r"\b(?:[1-9]\d*\s+mismatches?\b|mismatch(?:es|ed)?\s*[:=]\s*[1-9]\d*\b|"
                       r"\[mismatch\]|verification failed\b|verify failed\b|wrong answer\s*:|"
                       r"\bmismatch(?:ed)?\s+at\b)", re.I)
_ERROR = re.compile(r"^\s*(?:fatal error:|error:|Traceback|\w+Error:|\[ERROR\]|"
                    r"SIG(?:SEGV|ABRT|BUS|ILL|FPE)\b|Segmentation fault\b)|"
                    r":\d+(?::\d+)?: (?:fatal )?error:", re.I)
_NPU_ONLY_SIM = re.compile(
    r"__(?:schedmode|mix|aicore)__|"
    r"GetPhyAddr|static_cast from '[^']*LocalTensor[^']*PrimType \*'|"
    r"__CCE_KT_TEST__|alignas.*cannot be applied",
    re.I,
)
_TMSIM_UB_CRASH = re.compile(
    r"SIG(?:SEGV|BUS)\b[\s\S]{0,1200}?"
    r"(?:LocalTensor|CreateTensor|DataCopyPad|RunKernelFunctionOnCpu|AscendC::)",
    re.I,
)
SIM_INCOMPAT_HINT = (
    "CPU TmSim does not support NPU-only attrs (__schedmode__/__mix__) or zero-TPipe static UB offsets. "
    "Do not add #ifdef __CCE_KT_TEST__ shims; use build_only=true + probe/smoke on NPU instead."
)


def _sim_incompat_hint(output: str) -> str | None:
    if _NPU_ONLY_SIM.search(output) or _TMSIM_UB_CRASH.search(output):
        return SIM_INCOMPAT_HINT
    return None


def _extract_error(lines: list[str], output: str, errors: list[str], mismatches: list[str]) -> str:
    picked: list[str] = []
    for idx, line in enumerate(lines):
        if _ERROR.search(line):
            picked.append(line[:300])
            if "SIGSEGV" in line or "SIGBUS" in line:
                frames = [ln.strip()[:300] for ln in lines[idx + 1:idx + 8] if ln.strip().startswith("[#")]
                picked.extend(frames[:4])
    picked.extend(mismatches)
    if picked:
        return "\n".join(picked[:10])
    return output[-1500:]


def run(ws: Path, title: str, repo: Path, rev: str | None, *, cfg: dict,
        dry_run: bool = False, timeout: float = 120.0) -> dict:
    from cli.opsb_core.device_hosts import cpu_host_for
    from .case_bench import announce, committed

    host = cpu_host_for(cfg, problem=title)
    if not host:
        raise RuntimeError(NO_CPU_HOST)
    sha = committed(repo, rev or "HEAD")
    run_id = uuid.uuid4().hex
    report = {"schema_version": 1, "formal": False, "level": "sim", "timing_source": "cpu_sim",
              "host": host, "compile_host": host, "sha": sha, "title": title,
              "run_id": run_id, "cases": []}
    if dry_run:
        return {**report, "dry_run": True, "exit_code": 0}

    dest = Path(ws) / "results" / title / sha / "sim-runs" / run_id
    dest.mkdir(parents=True)
    announce(run_id, dest, "sim", 0)
    started = time.monotonic()
    try:
        archive = subprocess.check_output(["git", "-C", repo, "archive", "--format=tar", sha])
        proc = subprocess.run(["ssh", *SSH_OPTIONS, "--", host, "bash -lc " + shlex.quote(REMOTE_SIM)],
                              input=archive, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        code, output = proc.returncode, proc.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired as exc:
        output = (exc.output or b"").decode("utf-8", "replace") + "\nCPU simulation timed out"
        code = 124
    except (OSError, subprocess.CalledProcessError) as exc:
        output, code = str(exc), 1
    lines = output.splitlines()
    mismatches = [line[:300] for line in lines if _MISMATCH.search(line)]
    errors = [line[:300] for line in lines if _ERROR.search(line)]
    passed = code == 0 and not mismatches and not errors
    elapsed = round(time.monotonic() - started, 3)
    hint = None if passed else _sim_incompat_hint(output)
    summary: dict[str, object] = {"status": "PASS" if passed else "FAIL", "elapsed_sec": elapsed, "host": host}
    if hint:
        summary["incompat"] = True
    digest: dict[str, object] = {"formal": False, "summary": summary}
    if hint:
        digest["hint"] = hint
    report.update(passed=passed, exit_code=0 if passed else code or 2, elapsed_sec=elapsed,
                  summary=summary, error=None if passed else _extract_error(lines, output, errors, mismatches),
                  digest=digest)
    (dest / "validation.log").write_text(output, encoding="utf-8")
    path = dest / "report.json"
    atomic_write_json(path, report)
    return {**report, "report": str(path)}
