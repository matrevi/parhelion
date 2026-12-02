"""Read immutable reference templates and derive their case and input identities."""
from __future__ import annotations

import ast
import hashlib
import json
import re
import subprocess
from copy import deepcopy
from pathlib import Path

from .parhelion_paths import problem_path

VARIANT_TIERS = ("standard", "final")
# Provenance of platform-generated variants (scheduler.wa_repro, scheduler.hidden_final); never part
# of the input digest. ``transform`` is input: a platform-side value scaling applied by the runner.
VARIANT_ORIGIN_FIELDS = {"origin", "receipt", "judge_testcase_id", "mapped", "hidden_class"}
VARIANT_FIELDS = {"id", "base", "params", "seed", "name", "perf", "tier", "transform"} | VARIANT_ORIGIN_FIELDS
_CATALOG_CACHE: dict[tuple[str, str, str], tuple[str, list[dict]]] = {}


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def committed(repo, rev, name=None):
    args = (
        ["show", f"{rev}:{name}"]
        if name
        else ["rev-parse", "--verify", "--end-of-options", rev + "^{commit}"]
    )
    return subprocess.check_output(
        ["git", "-C", repo, *args], text=True, stderr=subprocess.DEVNULL
    ).strip()


def has_reference(repo, rev=None):
    if rev:
        try:
            return bool(
                re.search(
                    r"^CASES\s*=", committed(repo, rev, "reference.py"), re.MULTILINE
                )
            )
        except subprocess.CalledProcessError:
            return False
    path = repo / "reference.py"
    return (
        (repo / "main.asc").is_file()
        and path.is_file()
        and bool(
            re.search(r"^CASES\s*=", path.read_text(errors="replace"), re.MULTILINE)
        )
    )


def catalog(repo, sha, profile):
    cache_key = None
    if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha):
        cache_key = (str(Path(repo).resolve()), sha, json.dumps(profile, sort_keys=True))
        if cache_key in _CATALOG_CACHE:
            oracle, rows = _CATALOG_CACHE[cache_key]
            return oracle, deepcopy(rows)
    ref, sample, main = [
        committed(repo, sha, n) for n in ("reference.py", "sample.py", "main.asc")
    ]
    oracle = digest([ref, sample, main])
    tree = ast.parse(ref)
    definitions = {
        t.id: n.value
        for n in tree.body
        if isinstance(n, ast.Assign)
        for t in n.targets
        if isinstance(t, ast.Name)
    }
    perf = (
        ast.literal_eval(definitions["PERF_CASES"])
        if "PERF_CASES" in definitions
        else []
    )
    single = (
        ast.literal_eval(definitions["PERF_CASE_ID"])
        if "PERF_CASE_ID" in definitions
        else None
    )
    rows = []
    for node in definitions["CASES"].elts:
        fields = {k.value: v for k, v in zip(node.keys, node.values)}
        key = ast.literal_eval(fields["id"])
        if not isinstance(key, str) or not key or key.startswith("local/"):
            raise ValueError("Unsupported reference case ID")
        row = {
            "id": key,
            "base": key,
            "name": ast.literal_eval(fields.get("name", fields["id"])),
            "source": "official",
            "perf": key in perf or key == single,
        }
        for field in ("seed", "params", "dtype"):
            if field in fields:
                try:
                    row[field] = ast.literal_eval(fields[field])
                except (ValueError, TypeError):
                    pass  # Computed defaults are pinned by the oracle digest.
        row["perf"] |= "性能" in row["name"] or str(
            row.get("params", {}).get("mode", "")
        ).startswith("perf")
        rows.append(row)
    by_id = {c["id"]: c for c in rows}
    if not rows or len(by_id) != len(rows):
        raise ValueError("Empty or duplicate official case IDs")
    if (
        set(profile)
        - {"version", "variants", "buckets", "timing", "repeats", "case_timeout", "strict_fp32", "reuse_session"}
        or profile.get("version", 1) != 1
    ):
        raise ValueError("Unsupported bench profile fields or version")
    for variant in profile.get("variants", []):
        key = variant["id"]
        if (
            not re.fullmatch(r"local/[\w.-]+", key)
            or key in by_id
            or variant["base"] not in by_id
            or by_id[variant["base"]]["source"] != "official"
            or set(variant) - VARIANT_FIELDS
            or variant.get("tier", "final") not in VARIANT_TIERS
        ):
            raise ValueError(f"Invalid local variant: {key}")
        row = {**by_id[variant["base"]], **variant, "source": "local"}
        row["params"] = {
            **by_id[variant["base"]].get("params", {}),
            **variant.get("params", {}),
        }
        rows.append(row)
        by_id[key] = row
    buckets = profile.get("buckets", {})
    for label, ids in buckets.items():
        if not label or not isinstance(ids, list) or set(ids) - by_id.keys():
            raise ValueError(f"Unknown case or invalid membership in bucket {label}")
    for row in rows:
        # A platform value transform (scheduler.hidden_final) changes the input; official keys
        # and every earlier key stay as they were.
        row["key"] = digest(
            [oracle, row["base"], row.get("params", {}), row.get("seed")]
            + ([row["transform"]] if row.get("transform") else [])
        )
        labels = [row["source"]]
        if row["perf"]:
            labels.append("performance")
        row["buckets"] = sorted(
            set(labels + [b for b, ids in buckets.items() if row["id"] in ids])
        )
    if len({c["key"] for c in rows}) != len(rows):
        raise ValueError(
            "Two case IDs describe the same input; use overlapping buckets instead"
        )
    if cache_key is not None:
        _CATALOG_CACHE[cache_key] = (oracle, deepcopy(rows))
    return oracle, rows


def problem_repo(ws, title):
    repo = problem_path(ws, title)
    if repo is None:
        raise ValueError(f"Unknown problem: {title}")
    return repo
