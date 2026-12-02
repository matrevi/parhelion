"""Initialize missing knowledge base files from templates."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import SUPERVISOR_ROOT, read_json
from .store import (
    WRITABLE_PILLARS,
    _copy_if_missing,
    _with_index_lock,
    triad_kb_dirs,
)


def ensure_triad_kb_seeded(
    parhelion_home: Path | None = None,
    templates_root: Path | None = None,
) -> dict[str, Any]:
    """Non-destructively seed snippets/ and community/ from templates/ if missing."""
    dirs = triad_kb_dirs(parhelion_home)
    home = dirs["home"]
    tpl_root = Path(templates_root).expanduser().resolve() if templates_root is not None else (SUPERVISOR_ROOT / "templates")

    home.mkdir(parents=True, exist_ok=True)
    copied_files: list[str] = []
    seeded_pillars: list[str] = []
    skipped_pillars: list[str] = []

    for pillar in WRITABLE_PILLARS:
        src_dir, dst_dir = tpl_root / pillar, dirs[pillar]
        (dst_dir / ("code" if pillar == "snippets" else "entries")).mkdir(parents=True, exist_ok=True)
        src_idx, dst_idx = src_dir / "index.json", dst_dir / "index.json"

        if dst_idx.is_file():
            skipped_pillars.append(pillar)
        else:
            has_template = src_idx.is_file()

            def _seed_idx(cur: dict[str, Any]) -> tuple[dict[str, Any], bool]:
                if not has_template:
                    return cur, True
                loaded = read_json(src_idx, {"schema_version": 1, "entries": []})
                if isinstance(loaded, dict) and isinstance(loaded.get("entries"), list):
                    return loaded, True
                return cur, False

            seeded = _with_index_lock(dst_idx, _seed_idx, only_if_missing=True)
            if seeded is None:
                skipped_pillars.append(pillar)
            elif seeded:
                seeded_pillars.append(pillar)
                if has_template:
                    copied_files.append(str(dst_idx))

        if src_dir.is_dir():
            for sub_name in ("code", "entries"):
                src_sub = src_dir / sub_name
                if src_sub.is_dir():
                    for src_file in sorted(src_sub.iterdir()):
                        if src_file.is_file() and _copy_if_missing(src_file, dst_dir / sub_name / src_file.name):
                            copied_files.append(str(dst_dir / sub_name / src_file.name))
            for src_file in sorted(src_dir.iterdir()):
                if src_file.is_file() and src_file.suffix in (".h", ".md"):
                    dst_file = dst_dir / src_file.name
                    if _copy_if_missing(src_file, dst_file):
                        copied_files.append(str(dst_file))

    return {
        "ok": True,
        "parhelion_home": str(home),
        "templates_root": str(tpl_root),
        "seeded_pillars": seeded_pillars,
        "skipped_pillars": skipped_pillars,
        "copied_files": copied_files,
        "copied_count": len(copied_files),
    }
