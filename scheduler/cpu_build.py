"""Lock-free, archive-based Phase A for template build-only requests."""
from __future__ import annotations

import os
import time

from .compile_offload import build_sample_on_cpu
from .offload_plan import committed_sources
from .parhelion_paths import atomic_write_json


def run(ws, title, repo, sha, host, *, arch, env_script="", flags=(), check="", stream=True):
    try:
        sources, modes = committed_sources(repo, sha)
    except ValueError:
        return None  # use the legacy checkout when the tree contains unsupported members
    if not {"CMakeLists.txt", "run.sh", "kernel.asc"} <= sources.keys() or "build.sh" in sources:
        return None  # legacy projects use their existing SSH build pipeline
    started = time.monotonic()
    result = build_sample_on_cpu(host, sources, arch=arch, source_modes=modes, title=title, sha=sha,
                                 env_script=env_script, flags=flags, jobs=int(os.getenv("OPSB_BUILD_JOBS") or 8))
    code = 255 if result.get("infra_error") else 2 if result.get("compile_failed") else 0
    out = {"title": title, "sha": sha, "exit_code": code, "layout": "template", "build_only": True,
           "mlfq_level": "CPU", "compile_host": host, "wall_sec": round(time.monotonic() - started, 2)}
    dest = ws / "results" / title / sha
    stem = f"{check}-build" if check else "build"
    if code:
        output = result.get("log") or result.get("error_summary") or "CPU build failed"
        if result.get("compile_failed"):
            output += "\n[TEMPLATE] command failed (2): cmake --build build"
        out["error"] = result.get("error_summary")
    else:
        output = f"Built sample on {host} in {result['build_sec']}s"
        out.update(phase_a_cpu_sec=result["build_sec"], **{
            k: v for k, v in result.items() if k.startswith("kernel_o_") or
            k in ("compiler_toolchain", "template_instantiations")
        })
    dest.mkdir(parents=True, exist_ok=True)
    (dest / (stem + ".log")).write_text(output + "\n", encoding="utf-8")
    atomic_write_json(dest / f"result-{stem}.json", out)
    if stream:
        print(output, flush=True)
    return out
