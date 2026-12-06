"""Submit plumbing for clean-agents-first layout: manifest preference and source matching."""
from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

SUP_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _submit_module():
    spec = importlib.util.spec_from_file_location("submit_validated", SUP_ROOT / "runtime" / "submit-validated.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


class SubmitManifestTests(unittest.TestCase):
    def test_load_problems_prefers_clean_manifest(self) -> None:
        mod = _submit_module()
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            (ws / "opsb.workspace.json").write_text(
                json.dumps({"problems": [{"title": "RevINNorm", "path": "RevINNorm", "problem_id": "pid-1"}]}),
                encoding="utf-8",
            )
            (ws / "bench").mkdir()
            (ws / "bench" / "problems.json").write_text(
                json.dumps([{"title": "LegacyOp", "path": "bench/LegacyOp"}]), encoding="utf-8"
            )
            rows = mod._load_problems(ws)
        self.assertEqual([r["title"] for r in rows], ["RevINNorm"])
        self.assertEqual(rows[0]["path"], "RevINNorm")

    def test_legacy_manifest_still_supported(self) -> None:
        mod = _submit_module()
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            (ws / "bench").mkdir()
            (ws / "bench" / "problems.json").write_text(
                json.dumps([{"title": "ConcatD", "path": "bench/ConcatD"}]), encoding="utf-8"
            )
            rows = mod._load_problems(ws)
        self.assertEqual(rows[0]["title"], "ConcatD")

    def test_legacy_multi_repo_subdir_manifest_supported(self) -> None:
        mod = _submit_module()
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td)
            (ws / "ict-cann-nov").mkdir()
            (ws / "ict-cann-nov" / "problems.json").write_text(
                json.dumps([{"title": "LayerNormV3", "path": "ict-cann-nov/LayerNormV3", "problem_id": "pid-ln"}]),
                encoding="utf-8",
            )
            rows = mod._load_problems(ws)
        self.assertEqual([r["title"] for r in rows], ["LayerNormV3"])
        self.assertEqual(rows[0]["path"], "ict-cann-nov/LayerNormV3")
        self.assertEqual(rows[0]["problem_id"], "pid-ln")

    def test_collect_ict_and_kernel_files_accept_legacy_cannjudge_manifest(self) -> None:
        judge_dir = str(SUP_ROOT / "runtime" / "judge")
        if judge_dir not in sys.path:
            sys.path.insert(0, judge_dir)
        import ict_cli  # type: ignore[import-not-found]
        import project_files  # type: ignore[import-not-found]

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "op_kernel").mkdir()
            (root / "op_kernel" / "foo.cpp").write_text("// editable\n", encoding="utf-8")
            (root / "CMakeLists.txt").write_text("# readonly\n", encoding="utf-8")
            (root / ".cannjudge-project.json").write_text(
                json.dumps({"version": 1, "problem_id": "pid-legacy"}), encoding="utf-8"
            )
            template = {
                "files": [
                    {"path": "op_kernel/foo.cpp", "content": "// orig\n", "editable": True},
                    {"path": "CMakeLists.txt", "content": "# readonly\n", "editable": False},
                ]
            }
            files = ict_cli.collect_ict_files(str(root), template, "pid-legacy")
            self.assertEqual(files, [{"path": "op_kernel/foo.cpp", "content": "// editable\n"}])
            with self.assertRaises(ValueError):
                ict_cli.collect_ict_files(str(root), template, "pid-other")

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "kernel.asc").write_text("// kernel\n", encoding="utf-8")
            (root / ".cannjudge-project.json").write_text(
                json.dumps({"version": 1, "problem_id": "pid-k"}), encoding="utf-8"
            )
            template = {"files": [{"path": "kernel.asc", "content": "// orig\n", "editable": True}]}
            files = project_files.collect_kernel_files(str(root), template, "pid-k")
            self.assertEqual(files, [{"path": "kernel.asc", "content": "// kernel\n"}])
            with self.assertRaises(ValueError):
                project_files.collect_kernel_files(str(root), template, "pid-wrong")

    def test_source_matches_requires_editable_files_and_identical_bytes(self) -> None:
        mod = _submit_module()
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
            (repo / "kernel.asc").write_text("KERNEL\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(
                ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"], cwd=repo, check=True
            )
            sha = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True
            ).stdout.strip()
            files = [{"path": "kernel.asc", "content": "KERNEL\n", "editable": True}]
            self.assertTrue(mod.source_matches(repo, sha, files))
            self.assertFalse(mod.source_matches(repo, sha, [{"path": "kernel.asc", "content": "OTHER\n", "editable": True}]))
            self.assertFalse(mod.source_matches(repo, sha, [{"path": "kernel.asc", "content": "KERNEL\n", "editable": False}]))


if __name__ == "__main__":
    unittest.main()
