"""Provision the approved ARM64 guest image in the local Colima Docker context."""
import hashlib
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path

VERSION = "0.171.0-alpha.13.2"
ASSET = "codex-exec-server-aarch64-unknown-linux-musl.zst"
SHA256 = "1dd83c7dd1461044b59243d289fde7270a7e4c5084d6e4a6a9023d7b32e42636"
INGRESS = "haproxy@sha256:7816a9801a6846b912bc37e48529808e2fa87c3c47992441940f68e393ebcfeb"


def main():
    docker = ["docker", "--context", "colima"]
    with tempfile.TemporaryDirectory() as directory:
        build = Path(directory)
        archive = build / ASSET
        url = f"https://github.com/openai/codex/releases/download/rust-v{VERSION}/{ASSET}"
        with urllib.request.urlopen(url, timeout=120) as src, archive.open("wb") as out:
            shutil.copyfileobj(src, out)
        with archive.open("rb") as src:
            if hashlib.file_digest(src, "sha256").hexdigest() != SHA256:
                raise SystemExit("Codex execution server digest does not match the pinned release")
        executable = build / "codex-exec-server"
        subprocess.run(["zstd", "-q", "-d", str(archive), "-o", str(executable)], check=True)
        archive.unlink()
        executable.chmod(0o755)
        shutil.copyfile(Path(__file__).with_name("Dockerfile"), build / "Dockerfile")
        subprocess.run([*docker, "build", "--platform", "linux/arm64", "-t",
                        f"parhelion-local/codex-seat:{VERSION}", str(build)], check=True)
        subprocess.run([*docker, "pull", "--platform", "linux/arm64", INGRESS], check=True)


if __name__ == "__main__":
    main()
