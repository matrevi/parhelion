"""Exercise the independently executable ELF telemetry in both SSH build programs."""
from __future__ import annotations

import importlib.util
import json
import os
import shlex
import struct
import subprocess
import sys
from pathlib import Path

import pytest

RUNTIME = Path(__file__).resolve().parents[1]
SHA = "1" * 40
ORIGIN = "https://git.example.invalid/Demo.git"

FAKE_TOOLS = """
import os
import shlex
import shutil
import sys
from pathlib import Path

tool, *args = sys.argv[1:]
if tool == 'ssh':
    command = shlex.split(args[-1])
    assert command[:2] == ['python3', '-c']
    os.execv(sys.executable, [sys.executable, *command[1:]])
elif tool == 'git':
    if 'get-url' in args:
        print(os.environ['ELF_TEST_ORIGIN'])
    elif 'rev-parse' in args:
        print(os.environ['ELF_TEST_SHA'])
elif tool == 'cmake':
    if '--build' in args:
        shutil.copytree(os.environ['ELF_TEST_OBJECTS'], args[args.index('--build') + 1], dirs_exist_ok=True)
elif tool == 'size':
    print('.text 33 0' if Path(args[-1]).parent.name == 'a' else '.text 55 0')
    print('.text.hot 99 0')
elif os.environ['ELF_TEST_SCAN_SOURCE'] != '1':
    first = Path(args[-1]).parent.name == 'a'
    if tool == 'nm' and '--size-sort' in args:
        if first:
            print('00000024 T kernel<int>\\n00000010 t ordinary')
        else:
            print('00000000 W kernel<float>\\ninvalid T kernel<bad>')
    elif tool == 'nm':
        if first:
            print('00000000 T kernel<int>')
        else:
            raise SystemExit(1)
    elif tool == 'readelf':
        print('1: 00000000 41 FUNC GLOBAL DEFAULT 2 fallback_fn')
        print('2: 00000000 99 FUNC GLOBAL DEFAULT UND ignore_me')
        print('3: 00000000 16 FUNC GLOBAL DEFAULT 2 tied')
    elif tool == 'objdump':
        print('00000000 g F .text 00000010 kernel_fallback')
"""


def _load_runtime():
    spec = importlib.util.spec_from_file_location("npu_test_elf", RUNTIME / "npu-test.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("template", [False, True], ids=["legacy", "template"])
@pytest.mark.parametrize("scan_source", [False, True], ids=["symbols", "source-fallback"])
def test_remote_build_elf_report(tmp_path, template, scan_source):
    module = _load_runtime()
    home = tmp_path / "home"
    home.mkdir()
    work_root = tmp_path / "remote"
    remote_checkout = work_root / "fixture" / "Demo"
    (remote_checkout / ".git").mkdir(parents=True)
    source_dir = remote_checkout / "op_kernel"
    source_dir.mkdir()
    (source_dir / "op.hpp").write_text(
        "/* IMPL_OP(ignored) */\nTILING_KEY_IS(7)\nMY_TPL_TAG(11)\n"
        "LEGACY_TPL_DECL(Test)\ntemplate class Buffer<int>;\n",
        encoding="utf-8",
    )
    (remote_checkout / "kernel.asc").write_text(
        "REGISTER_TILING_KEY(9)\ntemplate struct Steps<int>;\n", encoding="utf-8",
    )
    generated = remote_checkout / "build-generated"
    generated.mkdir()
    (generated / "stale.asc").write_text("IMPL_OP(ignored)\n", encoding="utf-8")

    objects = tmp_path / "objects"
    elf_header = b"\x7fELF\x02\x01\x01" + bytes(9) + struct.pack("<HHIQQQIHHHHHH", 1, 183, 1, 0, 0, 0, 0, 64, 0, 0, 0, 0, 0)
    for directory, size in (("a", 512), ("b", 256)):
        obj = objects / directory / "duplicate.o"
        obj.parent.mkdir(parents=True)
        obj.write_bytes(elf_header.ljust(size, b"\0"))

    # Exercise vendor selection for the symbol run and the op_kernel fallback for the source run.
    legacy_output = "build/op_kernel" if scan_source else "build/packages/vendors/demo_custom/op_impl/ai_core/tbe/kernel"
    legacy_build = f'mkdir -p "{legacy_output}"\ncp -R "$ELF_TEST_OBJECTS"/. "{legacy_output}/"\n'
    if not scan_source:
        legacy_build += 'mkdir -p build/op_kernel\ncp "$ELF_TEST_OBJECTS/a/duplicate.o" build/op_kernel/ignored.o\n'
    (remote_checkout / "build.sh").write_text(legacy_build, encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "tool.py"
    fake.write_text(FAKE_TOOLS, encoding="utf-8")
    for name in ("ssh", "git", "cmake", "size", "nm", "readelf", "objdump"):
        executable = bin_dir / name
        executable.write_text(
            f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fake))} {name} "$@"\n',
            encoding="utf-8",
        )
        executable.chmod(0o700)
    env_script = tmp_path / "toolchain.sh"
    env_script.write_text(f"export PATH={shlex.quote(str(bin_dir))}:$PATH\n", encoding="utf-8")

    lock_path = work_root / "fixture-device0.lock"
    cfg = {
        "title": "Demo", "sha": SHA, "url": ORIGIN, "username": "fixture", "password": "fixture",
        "build_only": True, "compile_only": True, "remote_root": str(remote_checkout.parent),
        "accel_env": shlex.quote(str(env_script)), "lock": str(lock_path),
        "device": {"work_root": str(work_root), "work_prefix": "fixture",
                   "tpl_env": "MY_TPL", "tpl_prefix": "LEGACY_TPL_"},
        "lanes_source": (RUNTIME / "npu_runtime/lanes.py").read_text(encoding="utf-8"),
    }
    env = {
        "HOME": str(home), "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
        "ELF_TEST_OBJECTS": str(objects), "ELF_TEST_SHA": SHA, "ELF_TEST_ORIGIN": ORIGIN,
        "ELF_TEST_SCAN_SOURCE": str(int(scan_source)),
    }
    script = module.REMOTE_TEMPLATE if template else module.REMOTE_3PHASE
    proc = subprocess.run(
        module._ssh_command("fixture-host", script), input=json.dumps(cfg), text=True,
        cwd=tmp_path, env=env, capture_output=True, timeout=20, check=True,
    )
    markers = {}
    for line in proc.stdout.splitlines():
        if line.startswith(("KERNEL_BINARY_STATS ", "OPSB_PHASE_METRICS ")):
            name, payload = line.split(" ", 1)
            assert name not in markers
            markers[name] = json.loads(payload)
    assert list(markers) == ["KERNEL_BINARY_STATS", "OPSB_PHASE_METRICS"]
    stats, result = markers.values()
    assert stats["count"] == 2
    assert stats["max_bytes"] == 512 and stats["sum_bytes"] == 768
    assert stats["max_text_bytes"] == 55
    assert stats["files"] == {"duplicate.o": 512 if template else 256}
    expected_symbols = [
        {"symbol": "fallback_fn", "bytes": 41, "file": "duplicate.o"},
        {"symbol": "kernel<int>", "bytes": 36, "file": "duplicate.o"},
        {"symbol": "ordinary", "bytes": 16, "file": "duplicate.o"},
        {"symbol": "tied", "bytes": 16, "file": "duplicate.o"},
    ]
    assert stats["top_symbols"] == ([] if scan_source else expected_symbols)
    assert stats["max_hot_symbol_bytes"] == (0 if scan_source else 41)
    assert stats["template_source"] == ("source_scan" if scan_source else ("nm" if template else "objdump"))
    assert stats["template_instantiations"] == ((4 if template else 3) if scan_source else 2)
    assert result["build_only"]
    metric_mapping = {
        "kernel_o_count": "count", "kernel_o_max_bytes": "max_bytes",
        "kernel_o_sum_bytes": "sum_bytes", "kernel_o_max_text_bytes": "max_text_bytes",
        "kernel_o_files": "files", "max_hot_symbol_bytes": "max_hot_symbol_bytes",
        "top_symbols": "top_symbols", "template_instantiations": "template_instantiations",
    }
    assert [key for key in result if key in metric_mapping] == list(metric_mapping)
    assert {key: result[key] for key in metric_mapping} == {key: stats[value] for key, value in metric_mapping.items()}
    if not template:
        stored = work_root / "fixture-results" / "Demo" / SHA / "result-build.json"
        assert json.loads(stored.read_text(encoding="utf-8")) == result
    assert not lock_path.exists()
