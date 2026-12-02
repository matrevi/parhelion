"""Fast checks for the release version shared by the bundle and DMG scripts."""

import os
import shutil
import subprocess
from pathlib import Path


def test_bundle_version_query_is_read_only_and_uses_package_version(tmp_path):
    repo = tmp_path / "source tree"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    package = repo / "cli" / "opsb_core"
    package.mkdir(parents=True)
    version_file = package / "__init__.py"
    bundle = scripts / "bundle_app.sh"
    shutil.copy2(Path(__file__).resolve().parents[2] / "scripts" / bundle.name, bundle)
    home = tmp_path / "home"
    output = tmp_path / "output"
    env = dict(os.environ, HOME=str(home), PARHELION_BUILD_DIR=str(output), INSTALL_TO_APPLICATIONS="0")
    cmd = ["bash", str(bundle), "--print-version"]

    version_file.write_text('__version__ = "7.8.9"\n', encoding="utf-8")
    result = subprocess.run(cmd, env=env, cwd=tmp_path, check=True, capture_output=True, text=True, timeout=10)
    assert result.stdout == "7.8.9\n"

    version_file.write_text('__version__ = "invalid"\n', encoding="utf-8")
    invalid = subprocess.run(cmd, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert invalid.returncode != 0
    assert "invalid opsb_core version" in invalid.stderr
    assert not home.exists()
    assert not output.exists()
