"""SQLite WAL projection of ThoughtCrystals, temporal relations and delivered cards."""
from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from ..drivers.base import resolve_workspace_state_dir
from .crystals import memory_root
from .schema import ThoughtCrystal, utc_iso

_SCHEMA = """
CREATE TABLE IF NOT EXISTS thought_crystals (
    crystal_id TEXT PRIMARY KEY, kind TEXT NOT NULL, problem TEXT NOT NULL,
    model_family TEXT NOT NULL, status TEXT NOT NULL, evidence_tier TEXT NOT NULL,
    pheromone_weight REAL NOT NULL, cold_pool INTEGER NOT NULL, created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL, payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_crystals_status_kind ON thought_crystals (status, kind);
CREATE INDEX IF NOT EXISTS idx_crystals_problem ON thought_crystals (problem);
CREATE TABLE IF NOT EXISTS crystal_edges (
    edge_id INTEGER PRIMARY KEY AUTOINCREMENT, src_id TEXT NOT NULL, dst_id TEXT NOT NULL,
    edge_type TEXT NOT NULL CHECK (edge_type IN
        ('analog_of', 'refutes', 'specializes', 'derived_from', 'co_adopted')),
    weight REAL NOT NULL, valid_at TEXT NOT NULL, invalid_at TEXT, evidence_ref TEXT, note TEXT,
    UNIQUE (src_id, dst_id, edge_type, valid_at)
);
CREATE INDEX IF NOT EXISTS idx_crystal_edges_src ON crystal_edges (src_id, edge_type, invalid_at);
CREATE INDEX IF NOT EXISTS idx_crystal_edges_dst ON crystal_edges (dst_id, edge_type, invalid_at);
CREATE TABLE IF NOT EXISTS whisper_deliveries (
    whisper_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, problem TEXT NOT NULL,
    worker_model TEXT NOT NULL, stuck_class TEXT NOT NULL, crystal_ids_json TEXT NOT NULL,
    source_models_json TEXT NOT NULL, exec_shifts_json TEXT NOT NULL, tokens_est INTEGER NOT NULL,
    delivered_at TEXT NOT NULL, outcome TEXT, speedup REAL, attributed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_whisper_delivered ON whisper_deliveries (delivered_at);
"""


def graph_db_path(ws: Path | str) -> Path:
    return memory_root(ws) / "graph.db"


@contextlib.contextmanager
def _writer(ws):
    path = graph_db_path(ws)
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path, timeout=5.0)) as db:
        db.execute("PRAGMA busy_timeout=5000")
        db.execute("PRAGMA synchronous=NORMAL")
        mode = db.execute("PRAGMA journal_mode").fetchone()
        if not mode or str(mode[0]).lower() != "wal":
            db.execute("PRAGMA journal_mode=WAL")
        if not table_exists(db, "whisper_deliveries"):
            db.executescript(_SCHEMA)
        with db:
            yield db


def _file_stamp(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_ctime_ns


def _wal_in_use(shm: Path) -> bool:
    # SQLite holds a POSIX lock on the WAL index while it is in use. Probe from
    # a child: closing a raw descriptor here could drop our own SQLite locks.
    probe = """import os, sys
try:
    with open(sys.argv[1], 'rb') as shm:
        os.lockf(shm.fileno(), os.F_TEST, 0)
except BlockingIOError:
    sys.exit(75)
except FileNotFoundError:
    pass
"""
    return subprocess.run([sys.executable, "-I", "-S", "-B", "-c", probe, shm]).returncode == 75


@contextlib.contextmanager
def _read_path(path: Path):
    wal = path.with_name(path.name + "-wal")
    shm = path.with_name(path.name + "-shm")
    journal = path.with_name(path.name + "-journal")
    # Opening an idle WAL database with mode=ro creates sidecars or rewrites
    # an abandoned WAL index. Let SQLite build that index on a private copy.
    # An active WAL stays on SQLite's ordinary locked, read-only path.
    deadline = time.monotonic() + 5
    while not journal.exists() and not (shm.is_file() and _wal_in_use(shm)):
        with tempfile.TemporaryDirectory() as temp:
            copy = ["cp", "-c"] if sys.platform == "darwin" else ["cp"]
            before = (_file_stamp(path), _file_stamp(wal))
            sources = [path, wal] if before[1] else [path]
            copied = subprocess.run([*copy, *sources, temp], capture_output=True)
            if copied.returncode and sys.platform == "darwin":
                copied = subprocess.run(["cp", *sources, temp], capture_output=True)
            if before == (_file_stamp(path), _file_stamp(wal)) and not journal.exists():
                if copied.returncode:
                    raise OSError(copied.stderr.decode(errors="replace").strip())
                yield Path(temp) / path.name
                return
        if time.monotonic() >= deadline:
            raise sqlite3.OperationalError("database changed while taking a read-only snapshot")
    yield path


@contextlib.contextmanager
def _read_only(path: Path):
    with _read_path(path) as source:
        uri = f"{source.as_uri()}?mode=ro"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as db:
            db.execute("PRAGMA busy_timeout=5000")
            db.row_factory = sqlite3.Row
            yield db


@contextlib.contextmanager
def reader(ws):
    """Prefer the graph projection and fall back to a legacy bus before migration."""
    path = graph_db_path(ws)
    if not path.is_file():
        path = resolve_workspace_state_dir(ws) / "agent_bus.db"
    if not path.is_file():
        yield None
        return
    with _read_only(path) as db:
        yield db


def table_exists(db: sqlite3.Connection | None, name: str) -> bool:
    return db is not None and db.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def crystal_edges(crystals: list[ThoughtCrystal]):
    """Project links from the JSONL, including the edges created by Phase 1 refutations."""
    by_id = {c.crystal_id: c for c in crystals}
    for c in crystals:
        typed = dict(c.relations)
        if "refutes" not in typed and "refuted-derived" in c.tags and c.links:
            typed["refutes"] = c.links[:1]
        typed_ids = {cid for ids in typed.values() for cid in ids}
        for kind, ids in {**typed, "analog_of": [cid for cid in c.links if cid not in typed_ids]}.items():
            for cid in ids:
                other = by_id.get(cid)
                if other is None or cid == c.crystal_id:
                    continue
                invalid_at = None
                if kind == "analog_of":
                    invalid_at = min(
                        (t.valid_until or t.updated_at for t in (c.temporal, other.temporal)
                         if t.status != "active"), default=None,
                    )
                valid_at = max(c.temporal.created_at, other.temporal.created_at)
                yield (
                    c.crystal_id, cid, kind, 1.0, valid_at, invalid_at,
                    next(iter(c.origin.source_refs), ""), c.boundary_and_pitfall if kind != "analog_of" else "",
                )


def _sync(db: sqlite3.Connection, crystals: list[ThoughtCrystal]) -> None:
    db.executemany(
        """INSERT INTO thought_crystals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(crystal_id) DO UPDATE SET kind=excluded.kind, problem=excluded.problem,
        model_family=excluded.model_family, status=excluded.status, evidence_tier=excluded.evidence_tier,
        pheromone_weight=excluded.pheromone_weight, cold_pool=excluded.cold_pool,
        created_at=excluded.created_at, updated_at=excluded.updated_at, payload_json=excluded.payload_json
        WHERE thought_crystals.payload_json != excluded.payload_json""",
        ((c.crystal_id, c.kind, c.origin.problem, c.origin.model_family, c.temporal.status, c.evidence.tier,
          c.pheromone_weight, int(c.utility_stats.cold_pool), c.temporal.created_at, c.temporal.updated_at,
          json.dumps(c.to_dict(), ensure_ascii=False, separators=(",", ":"))) for c in crystals),
    )
    known = {tuple(row) for row in db.execute("SELECT src_id, dst_id, edge_type, valid_at FROM crystal_edges")}
    db.executemany(
        """INSERT INTO crystal_edges
        (src_id, dst_id, edge_type, weight, valid_at, invalid_at, evidence_ref, note)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(src_id, dst_id, edge_type, valid_at) DO NOTHING""",
        (edge for edge in crystal_edges(crystals) if (*edge[:3], edge[4]) not in known),
    )
    db.executemany(
        """UPDATE crystal_edges SET invalid_at = ?
        WHERE edge_type = 'analog_of' AND invalid_at IS NULL AND (src_id = ? OR dst_id = ?)""",
        ((c.temporal.valid_until or c.temporal.updated_at, c.crystal_id, c.crystal_id)
         for c in crystals if not c.is_active),
    )


def mirror_crystals(ws: Path | str, crystals: list[ThoughtCrystal]) -> None:
    """Reconcile the projection under the caller's JSONL write lock."""
    with _writer(ws) as db:
        _sync(db, crystals)


def migrate(ws: Path | str) -> None:
    """Backfill the JSONL projection and import legacy delivery history under its write lock."""
    from .crystals import _read_all_unlocked, locked

    legacy = resolve_workspace_state_dir(ws) / "agent_bus.db"
    with locked(ws) as base, _writer(ws) as db:
        _sync(db, _read_all_unlocked(base / "crystals.jsonl"))
        if legacy.is_file():
            with _read_only(legacy) as old:
                if table_exists(old, "whisper_deliveries"):
                    columns = ("whisper_id, agent_id, problem, worker_model, stuck_class, crystal_ids_json, "
                               "source_models_json, exec_shifts_json, tokens_est, delivered_at, outcome, "
                               "speedup, attributed_at")
                    db.executemany(
                        f"INSERT OR IGNORE INTO whisper_deliveries ({columns}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        old.execute(f"SELECT {columns} FROM whisper_deliveries"),
                    )


def safety_neighbors(ws: Path | str, crystal_id: str) -> set[str]:
    """Return the other end of active safety relations in either direction."""
    with reader(ws) as db:
        if table_exists(db, "crystal_edges"):
            result = {row[0] for row in db.execute(
                """SELECT src_id FROM crystal_edges
                    WHERE dst_id = ? AND edge_type IN ('refutes', 'specializes') AND invalid_at IS NULL
                UNION SELECT dst_id FROM crystal_edges
                    WHERE src_id = ? AND edge_type IN ('refutes', 'specializes') AND invalid_at IS NULL""",
                (crystal_id, crystal_id),
            )}
            if result:
                return result
    from .crystals import load_crystals
    return {dst if src == crystal_id else src
            for src, dst, kind, _, _, invalid_at, _, _ in crystal_edges(load_crystals(ws))
            if kind in ("refutes", "specializes") and invalid_at is None and crystal_id in (src, dst)}


def record_delivery(
    ws: Path | str, *, whisper_id: str, agent_id: str, problem: str, worker_model: str,
    stuck_class: str, crystal_ids: list[str], tokens_est: int, delivered_at: str,
    crystals: list[ThoughtCrystal],
) -> bool:
    sources = {c.crystal_id: c for c in crystals}
    crystals = [sources[cid] for cid in dict.fromkeys(crystal_ids) if cid in sources]
    with _writer(ws) as db:
        row = db.execute(
            """INSERT OR IGNORE INTO whisper_deliveries
            (whisper_id, agent_id, problem, worker_model, stuck_class, crystal_ids_json,
             source_models_json, exec_shifts_json, tokens_est, delivered_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (whisper_id, agent_id, problem, worker_model, stuck_class, json.dumps(crystal_ids),
             json.dumps([c.origin.model_family for c in crystals]),
             json.dumps([c.signature.exec_unit_shift for c in crystals]), tokens_est, delivered_at),
        )
        return row.rowcount == 1


def attribute_delivery(
    ws: Path | str, agent_id: str, whisper_id: str, *, outcome: str, speedup: float | None = None,
    attributed_at: str | None = None,
) -> bool:
    with _writer(ws) as db:
        row = db.execute(
            """UPDATE whisper_deliveries SET outcome = ?, speedup = ?, attributed_at = ?
            WHERE whisper_id = ? AND agent_id = ?
            AND (outcome IS NULL OR (outcome = 'adopted' AND ? = 'next_best'))""",
            (outcome, speedup, attributed_at or utc_iso(), whisper_id, agent_id, outcome),
        )
        return row.rowcount == 1
