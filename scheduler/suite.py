"""Platform-owned test suite per problem: case tiers, timing marks and the three levels.

The suite is the measuring stick. Workers choose a level (smoke, standard, final);
they never assemble profiles, timing modes or repeat counts themselves. Cases are the
smallest unit; buckets are labels on cases. A legacy `case-profile.json` (version 1)
is converted in memory with `suite_version` 0 and is never rewritten implicitly.
"""

from __future__ import annotations

import datetime
import fcntl
import json
import math
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

from .case_reference import VARIANT_FIELDS, VARIANT_TIERS, catalog, committed, has_reference
from .parhelion_paths import atomic_write_json, canonical_workspace, read_json_object, workspace_bench_specs_dir

LEVELS = ("smoke", "standard", "final")
LEGACY_SUITES = {"adaptive": "smoke", "all": "standard"}
TIERS = {"smoke": 2, "standard": 1, "final": 1}
WORKER_FORBIDDEN = ("profile", "experiment", "timing", "repeats", "runner", "bucket")
WORKER_MESSAGE = "Workers select a level (smoke|standard|final); the platform owns the suite"
SUITE_FIELDS = {
    "version", "suite_version", "updated_at", "strict_fp32", "warmup", "repeats",
    "case_timeout", "reuse_session", "variants", "buckets", "timed", "weights", "timing_scope", "judge_roster_aligned",
}
TIMING_SCOPES = ("official", "perf")
PROFILE_FIELDS = ("version", "variants", "buckets", "timing", "repeats", "case_timeout", "strict_fp32", "reuse_session")
DEFAULTS = {"warmup": 1, "repeats": 3, "case_timeout": 15, "reuse_session": True}
FAST_CASE_US = 100.0
#: Even repeat count (8 = 4 even + 4 odd) prevents odd-parity lock-in under period-2 AIV-pair wakeup oscillation.
FAST_CASE_REPEATS = 8
RANGES = {"warmup": (0, 10), "repeats": (1, 50), "case_timeout": (1, 600)}
CORRECTNESS_ONLY_ORIGINS = frozenset({"wa-repro", "hidden-final", "hidden_final"})
CORRECTNESS_ONLY_PREFIXES = ("local/wa-", "local/hf-")
MAX_PROPOSE_PER_CALL = 4
MAX_LOCAL_VARIANTS = 20
_FORBIDDEN_VARIANT_SUITE_KEYS = frozenset({
    "weights", "repeats", "warmup", "strict_fp32", "case_timeout",
    "reuse_session", "timed", "buckets", "timing_scope",
})
_RESIDUAL_JUSTIFICATION_RE = re.compile(
    r"residual|unexplained|eps|gap|calibrat|mae|spearman|[+-]?\d+(?:\.\d+)?\s*(?:pts|pt|%)", re.I,
)


def is_worker() -> bool:
    return os.getenv("PARHELION_MCP_ROLE") == "worker"


def suite_path(ws, title) -> Path:
    return workspace_bench_specs_dir(ws) / title / "suite.json"


def legacy_path(ws, title) -> Path:
    return workspace_bench_specs_dir(ws) / title / "case-profile.json"


def _read(path: Path) -> dict:
    doc = json.loads(Path(path).read_text())
    if not isinstance(doc, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return doc


def _strict_default(ws) -> bool:
    try:
        value = _read(Path(ws) / "opsb.workspace.json").get("bench_strict_fp32", False)
    except (OSError, ValueError):
        return False
    if not isinstance(value, bool):
        raise ValueError("strict_fp32 must be true or false")
    return value


def _integer(doc, field):
    value = doc.get(field, DEFAULTS[field])
    low, high = RANGES[field]
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"suite.{field} must be an integer in {low}..{high}")
    return value


def _id_list(value, field):
    if not isinstance(value, list) or not all(isinstance(k, str) and k for k in value):
        raise ValueError(f"suite.{field} must be a list of case IDs")
    return list(dict.fromkeys(value))


def normalize_variant(variant, index=0) -> dict:
    where = f"suite.variants[{index}]"
    if not isinstance(variant, dict):
        raise ValueError(f"{where} must be an object")
    unknown = set(variant) - VARIANT_FIELDS
    if unknown:
        raise ValueError(f"{where}.{sorted(unknown)[0]} is not a variant field")
    key = variant.get("id")
    if isinstance(key, str) and (key.startswith("local/local/") or "//" in key):
        raise ValueError(f"{where}.id has a duplicate local/ prefix or slash")
    if not isinstance(key, str) or not re.fullmatch(r"local/[\w.-]+", key):
        raise ValueError(f"{where}.id must look like local/<name>")
    if not isinstance(variant.get("base"), str) or not variant["base"]:
        raise ValueError(f"{where}.base must name an official case")
    if "params" in variant and not isinstance(variant["params"], dict):
        raise ValueError(f"{where}.params must be an object")
    if "seed" in variant and type(variant["seed"]) is not int:
        raise ValueError(f"{where}.seed must be an integer")
    if "name" in variant and not isinstance(variant["name"], str):
        raise ValueError(f"{where}.name must be a string")
    if "perf" in variant and not isinstance(variant["perf"], bool):
        raise ValueError(f"{where}.perf must be true or false")
    if "transform" in variant:
        transform = variant["transform"]
        scale = transform.get("scale") if isinstance(transform, dict) else None
        if (not isinstance(transform, dict) or set(transform) != {"scale"} or type(scale) not in (int, float)
                or not math.isfinite(scale) or scale == 0):
            raise ValueError(f"{where}.transform must be {{\"scale\": <finite non-zero number>}}")
    for field in ("origin", "receipt", "hidden_class"):
        if field in variant and not isinstance(variant[field], str):
            raise ValueError(f"{where}.{field} must be a string")
    if variant.get("judge_testcase_id") is not None and not isinstance(variant["judge_testcase_id"], str):
        raise ValueError(f"{where}.judge_testcase_id must be a string or null")
    if "mapped" in variant and not isinstance(variant["mapped"], bool):
        raise ValueError(f"{where}.mapped must be true or false")
    tier = variant.get("tier", "final")
    if tier not in VARIANT_TIERS:
        raise ValueError(f"{where}.tier must be standard or final")
    return {**variant, "tier": tier}


def normalize(doc, *, strict_default=False) -> dict:
    """Validate a version 2 suite document and fill every field."""
    if not isinstance(doc, dict):
        raise ValueError("suite must be a JSON object")
    unknown = set(doc) - SUITE_FIELDS
    if unknown:
        raise ValueError(f"suite.{sorted(unknown)[0]} is not a suite field")
    if doc.get("version") != 2:
        raise ValueError("suite.version must be 2")
    version = doc.get("suite_version", 0)
    if type(version) is not int or version < 0:
        raise ValueError("suite.suite_version must be a non-negative integer")
    updated = doc.get("updated_at")
    if updated is not None and not isinstance(updated, str):
        raise ValueError("suite.updated_at must be an ISO-8601 string")
    strict = doc.get("strict_fp32", strict_default)
    if not isinstance(strict, bool):
        raise ValueError("suite.strict_fp32 must be true or false")
    reuse = doc.get("reuse_session", True)
    if not isinstance(reuse, bool):
        raise ValueError("suite.reuse_session must be true or false")
    variants = doc.get("variants", [])
    if not isinstance(variants, list):
        raise ValueError("suite.variants must be a list")
    variants = [normalize_variant(v, i) for i, v in enumerate(variants)]
    if len({v["id"] for v in variants}) != len(variants):
        raise ValueError("suite.variants contains a duplicate id")
    buckets = doc.get("buckets", {})
    if not isinstance(buckets, dict) or not all(isinstance(k, str) and k for k in buckets):
        raise ValueError("suite.buckets must map labels to case ID lists")
    buckets = {label: _id_list(ids, f"buckets.{label}") for label, ids in buckets.items()}
    aligned = doc.get("judge_roster_aligned")
    if "judge_roster_aligned" in doc and not isinstance(aligned, bool):
        raise ValueError("suite.judge_roster_aligned must be true or false")
    weights = doc.get("weights", {})
    if not isinstance(weights, dict) or not all(
        isinstance(k, str) and type(w) in (int, float) and math.isfinite(w) and w >= 0 for k, w in weights.items()
    ):
        raise ValueError("suite.weights must map case IDs to non-negative numbers")
    return {
        "version": 2,
        "suite_version": version,
        "updated_at": updated,
        "strict_fp32": strict,
        "warmup": _integer(doc, "warmup"),
        "repeats": _integer(doc, "repeats"),
        "case_timeout": _integer(doc, "case_timeout"),
        "reuse_session": reuse,
        "variants": variants,
        "buckets": buckets,
        "timed": _id_list(doc.get("timed", []), "timed"),
        "weights": {k: float(w) for k, w in weights.items()},
        "timing_scope": _timing_scope(doc),
        **({"judge_roster_aligned": aligned} if aligned is not None else {}),
    }


def from_profile(profile, *, strict_default=False) -> dict:
    """Convert a legacy version 1 bench profile; its numeric limits are clamped to the suite ranges."""
    if not isinstance(profile, dict) or profile.get("version", 1) != 1:
        raise ValueError("Unsupported bench profile version")
    unknown = set(profile) - set(PROFILE_FIELDS)
    if unknown:
        raise ValueError(f"profile.{sorted(unknown)[0]} is not a profile field")
    doc = {"version": 2, "suite_version": 0}
    for key in ("strict_fp32", "reuse_session", "variants", "buckets"):
        if key in profile:
            doc[key] = profile[key]
    for key in ("repeats", "case_timeout"):
        if key in profile:
            value = profile[key]
            low, high = RANGES[key]
            doc[key] = min(max(value, low), high) if type(value) is int else value
    return normalize(doc, strict_default=strict_default)


def load_document(doc, *, strict_default=False) -> dict:
    """Normalize either suite format: version 2 directly, version 1 through `from_profile`."""
    if isinstance(doc, dict) and doc.get("version") == 2:
        return normalize(doc, strict_default=strict_default)
    return from_profile(doc, strict_default=strict_default)


def load_suite(ws, title, path=None) -> dict:
    """Return the normalized suite: an explicit file, `suite.json`, the legacy profile, or the empty suite."""
    strict = _strict_default(canonical_workspace(ws))
    if path:
        return load_document(_read(Path(path)), strict_default=strict)
    current = suite_path(ws, title)
    if current.exists():
        return normalize(_read(current), strict_default=strict)
    legacy = legacy_path(ws, title)
    if legacy.exists():
        return from_profile(_read(legacy), strict_default=strict)
    return normalize({"version": 2}, strict_default=strict)


def to_profile(suite) -> dict:
    """Project the suite onto the profile shape accepted by `case_reference.catalog`."""
    return {
        "version": 1,
        "variants": [dict(v) for v in suite["variants"]],
        "buckets": {k: list(v) for k, v in suite["buckets"].items()},
        "timing": "perf",
        "repeats": suite["repeats"],
        "case_timeout": suite["case_timeout"],
        "strict_fp32": suite["strict_fp32"],
        "reuse_session": suite["reuse_session"],
    }


def requested_level(level=None, suite=None):
    """Resolve `level`, falling back to the deprecated `suite` values; None when neither is set."""
    for value in (level, suite):
        if value is None:
            continue
        value = LEGACY_SUITES.get(value, value)
        if value not in LEVELS:
            raise ValueError(f"Unknown level: {value}")
        return value
    return None


def _timing_scope(doc):
    scope = doc.get("timing_scope", "official")
    if scope not in TIMING_SCOPES:
        raise ValueError("suite.timing_scope must be official or perf")
    return scope


def _correctness_only(case) -> bool:
    """Platform-generated correctness variants (wa-repro, hidden-final) never inherit perf timing."""
    return (case.get("origin") in CORRECTNESS_ONLY_ORIGINS
            or str(case.get("id", "")).startswith(CORRECTNESS_ONLY_PREFIXES))


def timed_ids(cases, suite) -> set:
    """Cases whose device time is measured.

    The judge times and scores every official case, so by default every official case is
    timed (scope ``official``), together with performance-marked cases and the suite's
    explicit list. Correctness-only platform variants (``wa-repro``, ``hidden-final``)
    do not inherit ``perf`` timing unless explicitly listed in ``suite["timed"]``.
    Scope ``perf`` restricts timing to the marked and listed cases; with nothing marked
    it still falls back to every official case.
    """
    known = {c["id"] for c in cases}
    official = {c["id"] for c in cases if c["source"] == "official"}
    explicit = set(suite.get("timed", [])) & known
    timed = {c["id"] for c in cases if c.get("perf") and not _correctness_only(c)} | explicit
    if suite.get("timing_scope", "official") == "official":
        return timed | official
    return timed or official


def load_profile(ws, title, path=None):
    """Catalog profile of the platform suite, of an explicit file, or of the legacy profile."""
    if not path and suite_path(ws, title).exists():
        return to_profile(load_suite(ws, title))
    if path and read_json_object(Path(path)).get("version") == 2:
        return to_profile(load_suite(ws, title, path))
    file = Path(path) if path else legacy_path(ws, title)
    profile = json.loads(file.read_text()) if path or file.exists() else {}
    strict = profile.get("strict_fp32", read_json_object(ws / "opsb.workspace.json").get("bench_strict_fp32", False))
    if not isinstance(strict, bool):
        raise ValueError("strict_fp32 must be true or false")
    if strict:
        profile["strict_fp32"] = True
    return profile


def in_level(case, level) -> bool:
    if level == "final":
        return True
    return case["source"] == "official" or case.get("tier", "final") == "standard"


def _adaptive_cases(folder, cases, timed=None):
    """Retest a known failure first; otherwise probe one correctness anchor and one timed case."""
    by_id = {case["id"]: case for case in cases}
    timed = {c["id"] for c in cases if c["perf"]} if timed is None else set(timed)
    # Profiles can change the input behind a local ID. Only reuse failure identity
    # when the catalog also matches, and let a later pass supersede that failure.
    seen = set()
    reports = sorted((folder / "bench-runs").glob("*/report.json"),
                     key=lambda p: p.stat().st_mtime_ns, reverse=True) if folder else []
    for path in reports:
        report = read_json_object(path)
        keys = {c["id"]: c.get("key") for c in report.get("catalog", [])}
        for result in report.get("cases", []):
            cid = result.get("id")
            if cid not in by_id or cid in seen or keys.get(cid) != by_id[cid]["key"]:
                continue
            if result.get("status") in ("TLE", "WA", "RE"):
                return [by_id[cid]], "retest_failure"
            if result.get("status") == "PASS":
                seen.add(cid)
    anchor = next((c for c in cases if c["source"] == "official" and c["id"] not in timed),
                  next((c for c in cases if c["source"] == "official"), cases[0]))
    # Prefer a performance-marked case for the timed probe; any other timed case otherwise.
    perf = next((c for c in cases if c.get("perf") and c["id"] in timed and c["id"] != anchor["id"]),
                next((c for c in cases if c["id"] in timed and c["id"] != anchor["id"]), None))
    return [anchor] + ([perf] if perf else []), "anchor_and_performance"


def select(cases, suite, level, ids=None, folder=None):
    """Return `(selected, selection_label, formal)` for a level or an explicit ID list."""
    if ids:
        unknown = set(ids) - {c["id"] for c in cases}
        if unknown:
            raise ValueError("Unknown case ID for this commit")
        return [c for c in cases if c["id"] in ids], "explicit", False
    if level == "smoke":
        selected, label = _adaptive_cases(folder, cases, timed_ids(cases, suite))
        return selected, label, False
    if level not in ("standard", "final"):
        raise ValueError(f"Unknown level: {level}")
    return [c for c in cases if in_level(c, level)], level, True


def formal_evidence(folder, repo, record):
    """Bind the published pointer to a complete execution and the current required case set."""
    rid = record.get("run_id")
    if (
        record.get("scheme") != "reference"
        or not isinstance(rid, str)
        or not re.fullmatch("[0-9a-f]{32}", rid)
    ):
        return {}
    report = read_json_object(folder / "bench-runs" / rid / "report.json")
    if not (
        report.get("formal") is True
        and report.get("verified") is True
        and report.get("exit_code") == 0
        and report.get("run_id") == rid
        and report.get("sha") == folder.name == record.get("sha")
        and report.get("title") == folder.parent.name
        and report.get("scheme") == "reference"
    ):
        return {}
    try:
        # The required set is what `standard` selects under the current suite; final-tier
        # variants are optional, and unselected catalog rows appear as NOT_RUN.
        spec = load_suite(folder.parents[2], folder.parent.name)
        oracle, cases = catalog(repo, folder.name, to_profile(spec))
        standard, _, _ = select(cases, spec, "standard")
        required = {c["id"]: c["key"] for c in standard}
        rows = report["cases"]
        if (
            report["oracle"] == oracle
            and bool(report.get("settings", {}).get("strict_fp32")) == bool(spec["strict_fp32"])
            and {r["id"]: r["key"] for r in rows if r["id"] in required and r["status"] == "PASS"} == required
        ):
            return report
    except (KeyError, OSError, TypeError, ValueError, subprocess.CalledProcessError):
        pass
    return {}


def protocol(suite, level) -> dict:
    """Timing protocol and device priority of a level."""
    if level == "smoke":
        return {"warmup": 1, "repeats": 3, "timeout": min(suite["case_timeout"], 8), "tier": TIERS[level]}
    if level not in ("standard", "final"):
        raise ValueError(f"Unknown level: {level}")
    repeats = max(suite["repeats"], 3) if level == "final" else suite["repeats"]
    return {"warmup": suite["warmup"], "repeats": repeats, "timeout": suite["case_timeout"], "tier": TIERS[level]}


def fast_case_policy(repeats: int) -> dict:
    """Adaptive repeat boost ONLY for ultra-fast (<FAST_CASE_US) timed cases."""
    return {
        "fast_case_us": FAST_CASE_US,
        "fast_case_repeats": max(int(repeats), FAST_CASE_REPEATS),
    }


@contextmanager
def _suite_lock(ws, title):
    path = suite_path(ws, title)
    path.parent.mkdir(parents=True, exist_ok=True)
    with (path.parent / ".suite.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield path


def _write_version(path, doc, previous):
    doc["suite_version"] = max(doc["suite_version"], previous) + 1
    doc["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    atomic_write_json(path, doc)
    return doc


def write_suite(ws, title, suite) -> dict:
    """Validate and atomically write a new revision of the suite."""
    doc = normalize(suite, strict_default=bool(suite.get("strict_fp32", False)))
    with _suite_lock(ws, title) as path:
        current = int(_read(path).get("suite_version", 0)) if path.exists() else 0
        return _write_version(path, doc, current)


_UPDATE_FIELDS = {
    "upsert_variant": {"variant"},
    "replace_timed": {"raw_id", "variant_id"},
    "move_to_guard": {"id"},
    "set_weight": {"id", "weight"},
    "remove_variant": {"id"},
}


def _update_case_id(op, key):
    value = op.get(key)
    if not isinstance(value, str) or not value or value.startswith("local/local/") or "//" in value:
        raise ValueError(f"Invalid case ID for {key}")
    return value


def update_suite(ws, title, ops, reason, repo=None) -> dict:
    """Validate and apply all reviewer operations under one suite revision lock."""
    if not isinstance(reason, str) or not reason.strip() or not isinstance(ops, list) or not ops:
        raise ValueError("A nonempty list of suite operations and a reason are required")
    with _suite_lock(ws, title) as path:
        doc = load_suite(ws, title)
        variants = {variant["id"]: variant for variant in doc["variants"]}
        timed, weights, buckets = doc["timed"], doc["weights"], doc["buckets"]
        for op in ops:
            kind = op.get("op") if isinstance(op, dict) else None
            if not isinstance(kind, str) or kind not in _UPDATE_FIELDS:
                raise ValueError(f"Unknown suite operation {kind!r}")
            unknown = set(op) - _UPDATE_FIELDS[kind] - {"op", "judge_roster_aligned"}
            if unknown:
                raise ValueError(f"Unknown {kind} field {sorted(unknown)[0]}")
            if "judge_roster_aligned" in op:
                doc["judge_roster_aligned"] = op["judge_roster_aligned"]

            if kind == "upsert_variant":
                variant = normalize_variant(op.get("variant"))
                variants[variant["id"]] = variant
                continue
            if kind == "replace_timed":
                raw_id = _update_case_id(op, "raw_id")
                variant_id = _update_case_id(op, "variant_id")
                if variant_id not in variants:
                    raise ValueError(f"Unknown variant {variant_id}")
                if raw_id in timed:
                    timed[:] = [variant_id if cid == raw_id else cid for cid in timed]
                else:
                    timed.append(variant_id)
                if raw_id in weights:
                    weights[variant_id] = weights.pop(raw_id)
                for label, ids in buckets.items():
                    buckets[label] = [variant_id if cid == raw_id else cid for cid in ids]
                continue

            case_id = _update_case_id(op, "id")
            if kind == "set_weight":
                weights[case_id] = op.get("weight")
                continue
            timed[:] = [cid for cid in timed if cid != case_id]
            if kind == "remove_variant":
                if case_id not in variants:
                    raise ValueError(f"Unknown variant {case_id}")
                del variants[case_id]
                weights.pop(case_id, None)
                for label, ids in buckets.items():
                    buckets[label] = [cid for cid in ids if cid != case_id]
            elif case_id in variants:
                variants[case_id].update(perf=False, tier="final")

        doc["variants"] = list(variants.values())
        for case_id in set(timed) | set(weights) | {cid for ids in buckets.values() for cid in ids}:
            if case_id.startswith("local/") and case_id not in variants:
                raise ValueError(f"Suite references unknown local variant {case_id}")
        updated = normalize(doc)
        if repo is not None and (Path(repo) / "reference.py").is_file():
            catalog(repo, committed(repo, "HEAD"), to_profile(updated))
        return _write_version(path, updated, doc["suite_version"])


def describe(ws, title, repo=None, rev="HEAD") -> dict:
    """The normalized suite with each case's level membership and timing mark."""
    suite = load_suite(ws, title)
    doc = {
        "title": title,
        "path": str(suite_path(ws, title)),
        "source": "suite" if suite_path(ws, title).exists() else
                  "legacy" if legacy_path(ws, title).exists() else "empty",
        "suite": suite,
        "cases": None,
    }
    if repo is None:
        return doc

    _, cases = catalog(repo, committed(repo, rev), to_profile(suite))
    timed = timed_ids(cases, suite)
    doc["cases"] = [
        {
            "id": c["id"],
            "source": c["source"],
            "levels": [lv for lv in ("standard", "final") if in_level(c, lv)],
            "timed": c["id"] in timed,
            "weight": suite["weights"].get(c["id"], 1.0 if c["source"] == "official" else 0.0),
            "buckets": c["buckets"],
        }
        for c in cases
    ]
    return doc


def migrate(ws, title) -> dict:
    """Write `suite.json` (version 1) from the legacy profile; the legacy file is left untouched."""
    if suite_path(ws, title).exists():
        raise ValueError(f"{suite_path(ws, title)} already exists")
    legacy = legacy_path(ws, title)
    suite = from_profile(_read(legacy), strict_default=_strict_default(ws)) if legacy.exists() else \
        normalize({"version": 2}, strict_default=_strict_default(ws))
    return write_suite(ws, title, {**suite, "suite_version": 0})


def add_variant(ws, title, variant, repo=None, rev="HEAD") -> dict:
    """Append one validated local variant and bump the suite version."""
    return add_variants(ws, title, [variant], repo, rev)


def extend(suite, variants) -> dict:
    """The suite with validated variants appended, in memory: duplicates and bad fields raise.

    ``add_variants`` writes the result; scheduler.hidden_final keeps it for one run only.
    """
    entries = [normalize_variant(v, len(suite["variants"]) + i) for i, v in enumerate(variants)]
    known = {v["id"] for v in suite["variants"]}
    for entry in entries:
        if entry["id"] in known:
            raise ValueError(f"Variant {entry['id']} already exists")
        known.add(entry["id"])
    return {**suite, "variants": [*suite["variants"], *entries]}


def add_variants(ws, title, variants, repo=None, rev="HEAD") -> dict:
    """Append validated local variants in one write: one suite version bump for the batch."""
    with _suite_lock(ws, title) as path:
        trial = extend(load_suite(ws, title), variants)
        if repo is not None:
            catalog(repo, committed(repo, rev), to_profile(trial))
        return _write_version(path, normalize(trial), trial["suite_version"])


_ORACLE_CHECK_SCRIPT = r"""
import importlib.util, inspect, json, math, os, sys, tempfile
from copy import deepcopy
from pathlib import Path

repo = Path(sys.argv[1])
variants = json.loads(sys.argv[2])
ref_path = repo / "reference.py"
if not ref_path.is_file():
    print(json.dumps({"checked": False, "reason": "no reference.py"}))
    sys.exit(0)

sys.path.insert(0, str(repo))
spec = importlib.util.spec_from_file_location("_parhelion_ref_check", str(ref_path))
if spec is None or spec.loader is None:
    print(json.dumps({"checked": False, "reason": "unimportable reference.py"}))
    sys.exit(0)
try:
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
except (ImportError, ModuleNotFoundError) as exc:
    print(json.dumps({"checked": False, "reason": f"skipped import ({exc})"}))
    sys.exit(0)

cases_raw = getattr(mod, "CASES", None)
by_id = {}
if isinstance(cases_raw, (list, tuple)):
    for idx, c in enumerate(cases_raw):
        if isinstance(c, dict):
            cid = str(c.get("id") if c.get("id") is not None else f"{idx + 1:02d}")
            by_id[cid] = c
elif isinstance(cases_raw, dict):
    for k, c in cases_raw.items():
        if isinstance(c, dict):
            by_id[str(k)] = c

def _is_finite_obj(obj):
    if obj is None or isinstance(obj, (bool, str, bytes)):
        return True
    if isinstance(obj, (int, float)):
        return math.isfinite(float(obj))
    if isinstance(obj, (list, tuple)):
        return all(_is_finite_obj(x) for x in obj)
    if isinstance(obj, dict):
        return all(_is_finite_obj(v) for v in obj.values())
    # numpy / torch tensor duck typing
    try:
        import numpy as np
        if isinstance(obj, np.ndarray):
            return bool(np.all(np.isfinite(obj))) if np.issubdtype(obj.dtype, np.floating) else True
    except Exception:
        pass
    try:
        if hasattr(obj, "isfinite") and callable(obj.isfinite):
            return bool(obj.isfinite().all().item())
    except Exception:
        pass
    return True

make_fn = getattr(mod, "make_inputs", None) or getattr(mod, "generate_inputs", None)
ref_fn = getattr(mod, "reference", None) or getattr(mod, "ref_impl", None)
run_fn = getattr(mod, "run", None)

checked = 0
for v in variants:
    base_id = str(v.get("base") or "")
    if by_id and base_id not in by_id:
        raise ValueError(f"Variant {v['id']} base {base_id!r} not found in reference.py CASES")
    base_case = by_id.get(base_id) or {}
    base_params = dict(base_case.get("params") or {}) if isinstance(base_case.get("params"), dict) else {}
    merged = {**base_params, **(v.get("params") or {})}
    if base_params:
        unknown = set(v.get("params") or {}) - set(base_params)
        if unknown:
            raise ValueError(f"Variant {v['id']} has unknown param key(s) for base {base_id}: {sorted(unknown)}")
    if callable(make_fn):
        seed = v.get("seed", base_case.get("seed", 0))
        try:
            inputs = make_fn(merged, seed)
        except TypeError:
            inputs = make_fn(merged)
        if not _is_finite_obj(inputs):
            raise ValueError(f"Variant {v['id']} produced non-finite inputs")
        if callable(ref_fn):
            out = ref_fn(*inputs) if isinstance(inputs, tuple) else ref_fn(inputs)
            if not _is_finite_obj(out):
                raise ValueError(f"Variant {v['id']} reference output is non-finite")
        checked += 1
    elif callable(run_fn) and base_case:
        signature = inspect.signature(run_fn)
        params = [p for p in signature.parameters.values()
                  if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
        case_param = params[0] if params else None
        # The official runner patches CASES in place and calls run with the base ID.
        uses_case_id = callable(getattr(mod, "build_case", None)) or (
            case_param is not None and case_param.name in ("case_id", "cid", "id"))
        case = deepcopy({**base_case, "params": merged,
                         **{k: v[k] for k in ("seed", "dtype", "shape", "values") if k in v}})
        if uses_case_id:
            case.setdefault("seed", None)
        original = base_case.copy()
        cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as directory:
            try:
                os.chdir(directory)
                base_case.update(case)
                case_arg = (case.get("id") or base_id) if uses_case_id else case
                args, kwargs = [], {}
                if not params:
                    if any(p.kind == p.VAR_POSITIONAL for p in signature.parameters.values()):
                        args.append(case_arg)
                    else:
                        kwargs["case"] = case_arg
                for param, value in zip(params, (case_arg, Path(directory))):
                    if param.kind == param.KEYWORD_ONLY:
                        kwargs[param.name] = value
                    else:
                        args.append(value)
                out = run_fn(*args, **kwargs)
            except Exception as exc:
                raise ValueError(f"Variant {v['id']} reference run failed: {exc}") from exc
            finally:
                base_case.clear()
                base_case.update(original)
                os.chdir(cwd)
        if not _is_finite_obj(out):
            raise ValueError(f"Variant {v['id']} reference output is non-finite")
        checked += 1

print(json.dumps({"checked": True, "variants_verified": checked, "cases_known": len(by_id)}))
"""


def _oracle_sanity_check(repo: Path, variants: list[dict], *, timeout_sec: float = 10.0) -> dict:
    """CPU-only bounded reference.py sanity check before committing proposed local/* variants."""
    ref = Path(repo) / "reference.py"
    if not ref.is_file():
        return {"checked": False, "reason": "no reference.py"}
    env = {
        **os.environ,
        "OMP_NUM_THREADS": "1",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "CUDA_VISIBLE_DEVICES": "",
        "ASCEND_RT_VISIBLE_DEVICES": "",
    }
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _ORACLE_CHECK_SCRIPT, str(Path(repo).resolve()), json.dumps(variants)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=max(1.0, min(10.0, float(timeout_sec))),
            env=env,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(f"Oracle sanity check timed out after {timeout_sec:g}s (likely OOM or oversized shape)") from None
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        msg = detail[-1] if detail else f"exit code {proc.returncode}"
        raise ValueError(f"Oracle sanity check rejected variant: {msg}")
    try:
        return json.loads((proc.stdout or "").strip().splitlines()[-1])
    except Exception:
        return {"checked": True}


def propose_variants(
    ws,
    title: str,
    variants: list[dict],
    *,
    rationale: str = "",
    receipt_id: str = "",
    repo: Path | None = None,
    rev: str = "HEAD",
    max_per_call: int = MAX_PROPOSE_PER_CALL,
    max_total_local: int = MAX_LOCAL_VARIANTS,
    origin: str = "bench-calibrator",
    oracle_timeout_sec: float = 10.0,
) -> dict:
    """Append-only gated calibration variant proposal (v5.1 ``suite_propose``).

    Enforces ``local/*`` IDs, immutable suite settings, per-call (<=4) and per-origin per-problem (<=20) caps,
    ``origin="bench-calibrator"`` provenance, default ``perf=False``, ``normalize_variant()``
    validation, catalog check, and CPU-only ``reference.py`` oracle sanity check.
    """
    rationale_s = str(rationale or "").strip()
    if not rationale_s:
        raise ValueError("rationale must be non-empty")
    if not isinstance(variants, list) or not variants:
        raise ValueError("variants must be a non-empty list of local/* variant objects")
    cap_call = max(1, min(MAX_PROPOSE_PER_CALL, int(max_per_call)))
    if len(variants) > cap_call:
        raise ValueError(f"At most {cap_call} variants may be proposed per call (got {len(variants)})")

    current_suite = load_suite(ws, title)
    existing_local = [v for v in current_suite["variants"]
                      if str(v.get("id") or "").startswith("local/") and str(v.get("origin") or "") == origin]
    cap_total = max(1, int(max_total_local))
    if len(existing_local) + len(variants) > cap_total:
        raise ValueError(
            f"Per-problem local/* variant cap exceeded ({len(existing_local)} existing + {len(variants)} proposed > {cap_total})"
        )

    prepared: list[dict] = []
    for idx, raw in enumerate(variants):
        if not isinstance(raw, dict):
            raise ValueError(f"variants[{idx}] must be an object")
        forbidden = set(raw) & _FORBIDDEN_VARIANT_SUITE_KEYS
        if forbidden:
            raise ValueError(f"Append-only gate rejected suite mutation field(s): {sorted(forbidden)}")
        vid = raw.get("id")
        if not isinstance(vid, str) or not vid.startswith("local/"):
            raise ValueError(f"variants[{idx}].id must start with 'local/' (got {vid!r})")
        item = dict(raw)
        item["origin"] = origin
        if str(receipt_id or "").strip():
            item["receipt"] = str(receipt_id).strip()
        if "perf" not in item:
            item["perf"] = False
        elif item["perf"] is True and not _RESIDUAL_JUSTIFICATION_RE.search(rationale_s):
            raise ValueError(
                f"variants[{idx}] sets perf=true without unexplained residual justification in rationale"
            )
        prepared.append(normalize_variant(item, len(current_suite["variants"]) + idx))

    trial = extend(current_suite, prepared)
    oracle_info: dict = {"checked": False, "reason": "no repo"}
    if repo is not None and Path(repo).is_dir():
        repo_path = Path(repo)
        if (repo_path / ".git").exists() and (repo_path / "sample.py").is_file() and (repo_path / "main.asc").is_file():
            if has_reference(repo_path, rev):
                catalog(repo_path, committed(repo_path, rev), to_profile(trial))
        oracle_info = _oracle_sanity_check(repo_path, prepared, timeout_sec=oracle_timeout_sec)

    written = write_suite(ws, title, trial)
    return {
        "ok": True,
        "title": title,
        "added": [v["id"] for v in prepared],
        "count": len(prepared),
        "total_local": len(existing_local) + len(prepared),
        "suite_version": written["suite_version"],
        "origin": origin,
        "receipt_id": str(receipt_id or "").strip() or None,
        "rationale": rationale_s,
        "oracle_check": oracle_info,
    }


def manage(ws, title, op, variant_json=None, repo=None) -> dict:
    """Entry point of `opsb bench suite <show|migrate|add-variant>`."""
    if is_worker():
        raise PermissionError("Workers cannot edit or inspect the suite; the platform owns it")
    if op == "show":
        return describe(ws, title, repo)
    if op == "migrate":
        return {"title": title, "path": str(suite_path(ws, title)), "suite": migrate(ws, title)}
    if op == "add-variant":
        if not variant_json:
            raise ValueError("add-variant requires --json '<variant>'")
        try:
            variant = json.loads(variant_json)
        except ValueError as exc:
            raise ValueError(f"--json is not valid JSON: {exc}") from exc
        return {"title": title, "path": str(suite_path(ws, title)),
                "suite": add_variant(ws, title, variant, repo)}
    raise ValueError(f"Unknown suite operation: {op}")
