"""Prepare the same committed descriptor runner build for every arm of a device job."""
from __future__ import annotations

import base64
import io
import subprocess
import tarfile

from runtime.npu_runtime.reference_cases import generate

from . import compile_offload as cpu


def committed_sources(repo, sha):
    archive = subprocess.check_output(["git", "-C", repo, "archive", "--format=tar", sha])
    sources, modes = {}, {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        for entry in tar:
            if entry.isfile():
                sources[entry.name] = tar.extractfile(entry).read()
                modes[entry.name] = entry.mode
            elif not entry.isdir():
                raise ValueError(f"Unsupported build file type: {entry.name}")
    return sources, modes


def is_cpu_host(host: str) -> bool:
    from opsb_core.config import ConfigRepository
    from opsb_core.device_hosts import cpu_hosts

    return host in cpu_hosts(ConfigRepository.load())


def require_execution_host(host: str) -> None:
    if is_cpu_host(host):
        raise ValueError("NPU timing requires an NPU execution host")


def prepare(repo, cfg, npu_host):
    from opsb_core.config import ConfigRepository
    from opsb_core.device_hosts import cpu_host_for

    deployment = ConfigRepository.load()
    mode = deployment.get("cpu_compile_offload", "auto")
    host = cpu_host_for(deployment, problem=cfg["title"])
    if not host or mode == "off":
        return {}
    compatible, reason = cpu.check_offload_compatible(host, npu_host, mode=mode)
    if not compatible:
        return {"fallback": reason}

    payload, metrics = {}, []
    contract = None
    for key, name, sha in (("prebuilt_sample", "repo", cfg["sha"]),
                           ("prebuilt_base_sample", "base", cfg.get("compare"))):
        if not sha:
            continue
        sources, modes = committed_sources(repo, sha)
        try:
            generated, groups, attrs = generate(sources["main.asc"].decode(), sources["sample.py"].decode())
        except (SyntaxError, StopIteration) as exc:
            raise ValueError(f"Could not generate the reference sample for {sha[:7]}") from exc
        if contract is not None and contract != (groups, attrs):
            raise ValueError("the baseline's kernel inputs, outputs or attributes differ from the candidate's")
        contract = groups, attrs
        sources["main.asc"] = generated.encode()
        result = cpu.build_sample_on_cpu(host, sources, arch=cfg["arch"], source_modes=modes,
                                         title=cfg["title"], sha=sha, run_id=cfg["run_id"])
        if result.get("compile_failed"):
            return {"host": host, "compile_error": result.get("error_summary") or "CPU compilation failed",
                    "compile_log": result.get("log", "")}
        if result.get("infra_error"):
            reason = result.get("error_summary") or "CPU build transport failed"
            return {"fallback": reason}

        if metrics and metrics[0]["compiler_toolchain"] != result["compiler_toolchain"]:
            return {"fallback": "CPU toolchain changed between paired builds"}
        payload[key] = base64.b64encode(result["sample"]).decode("ascii")
        metrics.append({"tree": name, "candidate": name == "repo", "compile_sec": result["build_sec"],
                        "template_source": "source_scan",
                        **{k: v for k, v in result.items()
                           if k.startswith("kernel_o_") or k in ("template_instantiations", "compiler_toolchain")}})
    payload["prebuilt_build_metrics"] = metrics
    return {"host": host, "payload": payload, "compiler_toolchain": metrics[0]["compiler_toolchain"]}


def loader_error(text):
    text = str(text).lower()
    return any(marker in text for marker in (
        "error while loading shared libraries", "exec format error", "symbol lookup error",
        "cannot execute binary file", "cannot open shared object file", "version `glibc_",
    ))
