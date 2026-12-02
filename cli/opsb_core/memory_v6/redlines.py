"""Stable global prompt rules shared by all contest seats."""

from pathlib import Path

from ..config import canonical_workspace
from . import _atomic_text, _line_budget

MAX_LINES = 25
_DEFAULT = """# REDLINES
- Keep the judge templates main.asc, sample.py, reference.py and CMakeLists.txt read-only.
- Rule-12: no multi-core launch on a single run_kernel path. No static global device pointers.
- Follow the target toolchain's forbidden operators and type conversions. Never enable 10-core DVFS.
- Never hardcode shapes or exploit inputs. Preserve numerical correctness before optimizing.
- Commit each candidate on its isolated branch. Give the exact SHA to platform test and board_post.
"""


def read_redlines(workspace: Path | str) -> str:
    path = canonical_workspace(workspace) / ".parhelion" / "REDLINES.md"
    try:
        text = path.read_bytes().decode("utf-8", errors="replace")
    except FileNotFoundError:
        text = _DEFAULT
    return _line_budget(text, MAX_LINES)


def ensure_redlines_file(workspace: Path | str) -> Path:
    path = canonical_workspace(workspace) / ".parhelion" / "REDLINES.md"
    _atomic_text(path, _DEFAULT, create_only=True)
    return path
