"""Persist completed B0 baseline measurements independently of device scheduling."""
from __future__ import annotations

import datetime
import fcntl
import pathlib
from typing import Any

from .parhelion_paths import atomic_write_json, read_json_safe


class BackfillTimings:
    """Cached read and locked merge of the workspace's baseline timings."""

    def __init__(self, state_dir: pathlib.Path) -> None:
        self.path = state_dir / "backfill_timings.json"
        self._cache: tuple[tuple[int, int, int, int], dict[str, Any]] | None = None

    def _stamp(self) -> tuple[int, int, int, int] | None:
        try:
            stat = self.path.stat()
        except OSError:
            return None
        return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size

    def _load(self, *, strict: bool = False) -> dict[str, Any]:
        stamp = self._stamp()
        cached = self._cache
        if not strict and cached is not None and stamp == cached[0]:
            return cached[1]
        data, ok = read_json_safe(self.path)
        if not ok or (data is not None and not isinstance(data, dict)):
            if strict:
                raise RuntimeError(f"Refusing to overwrite corrupt backfill timings store: {self.path}")
            return {"version": 1, "entries": {}}
        doc = data if data is not None else {"version": 1, "entries": {}}
        if not isinstance(doc.get("entries"), dict):
            doc["entries"] = {}
        if not strict:
            self._cache = (stamp, doc) if stamp is not None else None
        return doc

    def entry_count(self) -> int:
        return len(self._load()["entries"])


    def store_timings(
        self,
        title: str,
        sha: str,
        cases: dict[str, float],
        *,
        runtime_soc: str | None = None,
        modality: str = "profiler",
        source: str = "backfill",
        profiler_regime: str | None = None,
    ) -> dict[str, Any]:
        """Merge measured bucket timings into `<state>/backfill_timings.json` (idempotent, locked, atomic)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = self.path.with_name(".backfill_timings.lock")
        with lock_file.open("a", encoding="utf-8") as lk:
            fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
            try:
                doc = self._load(strict=True)
                key = f"{title}|{sha}"
                entry = dict(doc["entries"].get(key) or {"title": title, "sha": sha, "cases": {}})
                merged = dict(entry.get("cases") or {})
                added = 0
                for bid, us in cases.items():
                    if not isinstance(us, (int, float)) or us <= 0:
                        continue
                    if bid not in merged:
                        added += 1
                    merged[bid] = round(float(us), 4)
                upd = {
                    "title": title,
                    "sha": sha,
                    "cases": merged,
                    "source": source,
                    "modality": modality,
                    "runtime_soc": runtime_soc or entry.get("runtime_soc"),
                    "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                }
                if profiler_regime:
                    upd["profiler_regime"] = profiler_regime
                entry.update(upd)
                doc["entries"][key] = entry
                atomic_write_json(self.path, doc, indent=2, sort_keys=True)
                stamp = self._stamp()
                self._cache = (stamp, doc) if stamp is not None else None
                return {"added": added, "total": len(merged)}
            finally:
                fcntl.flock(lk.fileno(), fcntl.LOCK_UN)

    def timings_for(self, title: str, sha: str | None) -> dict[str, Any] | None:
        """Return `{cases: {bucket: us}, runtime_soc}` for a pinned baseline, else `None`."""
        if not sha:
            return None
        entry = self._load()["entries"].get(f"{title}|{sha}")
        if not entry or not entry.get("cases"):
            return None
        return {
            "cases": dict(entry["cases"]),
            "runtime_soc": entry.get("runtime_soc"),
            "modality": entry.get("modality") or "profiler",
            "profiler_regime": entry.get("profiler_regime"),
            "updated_at": entry.get("updated_at"),
        }
