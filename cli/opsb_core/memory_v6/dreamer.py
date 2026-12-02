"""Reconcile hot memory with settled evidence using local files only."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from .. import config as _cfg
from ..ledger import gitref
from . import _locked, _problem_location, notes, war_room

_SHA = re.compile(r"(?<![\w])[0-9a-f]{7,40}(?![\w])", re.IGNORECASE)
_REGRESSION = 0.05
_FAILURES = frozenset(war_room._FAILURES.values())


def _journal(ws: Path, title: str) -> Path:
    return _cfg.workspace_state_dir(ws) / "dreams" / f"{title}.jsonl"


def _records(path: Path) -> list[dict[str, Any]]:
    return [row for row in _cfg.read_jsonl(path) if isinstance(row, dict)]


def last_dream_meta(workspace: Path | str, problem: str) -> dict[str, Any] | None:
    ws, title, _ = _problem_location(workspace, problem)
    rows = _records(_journal(ws, title))
    return rows[-1] if rows else None


def _number(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and math.isfinite(value) else None


def _online_comparison(row: dict[str, Any], history: list[dict[str, Any]]) -> tuple[float, float] | None:
    from scheduler import receipts
    from scheduler.estimator import ScoreEstimator

    times = receipts.case_times(row)
    tbest = receipts.case_tbest(row)
    current = receipts.judge_score(times, tbest)
    if current is not None:
        scored = [receipts.judge_score(receipts.case_times(old), tbest) for old in history]
        comparable = [score for score in scored if score is not None]
        if comparable:
            return current, max(comparable)

    current = receipts.official_score(row)
    if current is None:
        return None
    if (before := _number(row.get("score_before"))) is not None:
        return current, before
    stamp = _cfg.parse_iso(row.get("finished_at") or row.get("submitted_at"))
    if stamp is None or stamp.tzinfo is None:
        return None
    prior = []
    for old in history:
        score = receipts.official_score(old)
        old_stamp = _cfg.parse_iso(old.get("finished_at") or old.get("submitted_at"))
        if score is not None and old_stamp and old_stamp.tzinfo and old_stamp <= stamp:
            prior.append(ScoreEstimator.discount_draw_to_contemporary(score, old_stamp, 1.0, stamp))
    return (current, max(prior)) if prior else None


_DIARY_NOISE = re.compile(
    r"(?:\bseq=\d+\b|coverage audit|\bpasses\s+\d+/\d+|formal profiler|verified:\s*\d+/\d+|"
    r"^[0-9a-f]{7,}\s+\([^)]+\)\s+(?:passes|formal|improved|regressed))",
    re.I,
)


def _short_id(raw: str) -> str:
    return raw[:8] if len(raw) > 12 else raw


def _commit_hint(ws: Path, title: str, sha: str, cache: dict[str, str]) -> str:
    short = sha[:7]
    if not short:
        return ""
    if short not in cache:
        repo = gitref.problem_repo(ws, title)
        subj = gitref.subject(repo, sha) if repo else ""
        cache[short] = subj[:80] if subj else ""
    return cache[short]


def _online_truth(
    ws: Path, title: str, rows: list[dict[str, Any]], drift_sids: set[str],
) -> tuple[dict[str, str], list[tuple[str, str]], list[tuple[dict[str, Any], float]]]:
    from scheduler import receipts

    prior_passes: list[dict[str, Any]] = []
    refutations: dict[str, str] = {}
    drift_facts: list[tuple[str, str]] = []
    seen_drift_sha: set[str] = set()
    wins: list[tuple[dict[str, Any], float]] = []
    subj_cache: dict[str, str] = {}

    for row in rows:
        sha, sid = str(row.get("sha") or "").lower(), str(row["submission_id"])
        short, sid_tag = sha[:7], _short_id(sid)
        hint = _commit_hint(ws, title, sha, subj_cache)
        mech = str(row.get("mechanism") or "").strip()[:80] or hint
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        if sid in drift_sids or any(row.get(k) or meta.get(k) for k in ("drift_alert", "drift_alerts")) or (
                row.get("event_type") == "DRIFT_ALERT"):
            if short not in seen_drift_sha:
                seen_drift_sha.add(short)
                drift_facts.append((
                    "",
                    f"[ONLINE] DRIFT_ALERT (receipt:{sid_tag}): local/online timing diverged on {short}; "
                    "calibrate with same-device profiler before trusting local gains.",
                ))
        status = row["status"]
        if status in _FAILURES:
            if sha:
                label = f"{mech} ({short})" if mech else short
                refutations[sha] = f"[REFUTED @ {sid_tag}] {label} -> {status} online."
            continue
        if not receipts.is_pass(row):
            continue
        refutations.pop(sha, None)
        comparison = _online_comparison(row, prior_passes)
        if comparison:
            score, baseline = comparison
            if baseline > 0 and score < baseline * (1 - _REGRESSION) and sha:
                label = f"{mech} ({short})" if mech else short
                refutations[sha] = f"[REFUTED @ {sid_tag}] {label} regressed online ({score:.2f} vs {baseline:.2f})."
            if baseline > 0 and score > baseline:
                wins.append((row, score - baseline))
        prior_passes.append(row)

    # Conclusion-first: do NOT dump historical score logs into Verified Facts; keep at most 1 latest drift warning.
    facts = drift_facts[-1:]
    return refutations, facts, wins


def _drift_receipts(ws: Path, title: str) -> set[str]:
    from ..agents.bus_store import AgentBusStore, agent_bus_db_path

    if not agent_bus_db_path(ws).is_file():
        return set()
    try:
        messages = AgentBusStore(ws).list_board_messages(scope=title, tags="RECEIPT",
                                                        include_global=False, limit=None)
        return {str(row["meta"]["submission_id"]) for row in messages if row["author_role"] == "platform"
                and row["meta"].get("submission_id") and row["meta"].get("drift_alerts")}
    except (KeyError, OSError, ValueError, sqlite3.Error):
        return set()


def _local_truth(ws: Path, reports: list[tuple[Path, dict[str, Any]]], online_passes: set[str]) -> dict[str, str]:
    from scheduler import paired_timing

    latest: dict[tuple[str, str], tuple[Path, dict[str, Any]]] = {}
    for path, report in sorted(reports, key=lambda item: (item[1].get("finished_at") or "", item[0])):
        compare = report.get("compare")
        sha = str(report["sha"]).lower()
        if (sha in online_passes or report.get("verified") is False or report.get("timing_score_eligible") is False
                or report.get("exit_code", 0) != 0 or not isinstance(compare, dict) or not compare.get("base_sha")):
            continue
        latest[sha, str(compare["base_sha"])] = path, report
    refutations = {}
    for (sha, base), (path, report) in latest.items():
        ratios = paired_timing.ratios(report)
        limit = 1 / (1 + _REGRESSION)
        effect = _number(report["compare"].get("geomean_ratio"))
        if effect and 0 < effect < limit and any(0 < (_number(r.get("hi")) or math.inf) < limit
                                                  for r in ratios.values()):
            refutations[sha] = (f"[REFUTED @ {sha}] {1 / effect - 1:.1%} slower than {base} in a paired run "
                                 f"({path.relative_to(ws)}).")
    return refutations


def _reconcile(ws: Path, title: str, sections: dict[str, list[str]], refutations: dict[str, str],
               facts: list[tuple[str, str]], known: set[str]) -> tuple[list[str], list[str], bool, int]:
    aliases: dict[str, set[str]] = defaultdict(set)
    for sha in known:
        for end in range(7, len(sha) + 1):
            aliases[sha[:end]].add(sha)

    def matches(text: str) -> set[str]:
        found = set()
        for token in _SHA.findall(text.lower()):
            candidates = aliases.get(token, set())
            if len(candidates) == 1:
                found.update(candidates & refutations.keys())
        return found

    existing = set(sections[war_room.REFUTED])
    used = {sha for sha, correction in refutations.items() if correction[:240] in existing}
    verified = []
    for fact in sections[war_room.FACTS]:
        # Purge raw score-log / SHA-diary spam from earlier War Rooms.
        if (
            "refreshed the official best to " in fact
            or fact.startswith(("[ONLINE] DRIFT_ALERT ", "[ONLINE] Top Pass "))
            or _DIARY_NOISE.search(fact.removeprefix("[LOCAL] ").removeprefix("[ONLINE] "))
        ):
            continue
        bad = matches(fact)
        used.update(bad)
        if not bad and fact != "None recorded.":
            verified.append(fact)
    # Surface distilled hardware/algorithmic constraints & insights (skip raw SHA/receipt play-by-play logs).
    try:
        from ..ledger import store as ledger_store, view as ledger_view
        ledger_claims = ledger_view.current(ledger_store.read_problem(ws, title))
        constraints, insights = [], []
        for item in reversed(ledger_claims):
            if item.get("source") != "worker" or item.get("type") not in ("insight", "constraint"):
                continue
            claim = " ".join(str(item.get("claim") or "").split())[:150]
            if not claim or matches(claim) or _DIARY_NOISE.search(claim):
                continue
            (constraints if item.get("type") == "constraint" else insights).append(f"[LOCAL] {claim}")
        verified.extend([*constraints[:5], *insights[:5]])
    except Exception:
        pass
    changed = False
    for note in notes.read_notes(ws, title):
        for sha in sorted(matches(note["text"])):
            used.add(sha)
            changed |= notes._append(Path(note["path"]), refutations[sha], "dreamer", once=True)

    # Preserve historical corrections (dropping legacy 40-char-SHA duplicates) and surface recent failure conclusions.
    kept_refuted = [
        line for line in sections[war_room.REFUTED]
        if line != "None recorded." and not re.search(r"\[REFUTED @ [0-9a-f]{24}\]", line)
    ]
    corrections = [refutations[sha] for sha in sorted(used) if refutations[sha][:240] not in existing]
    recent_failures = [msg for sha, msg in list(refutations.items())[-4:] if msg[:240] not in existing and sha not in used]
    dead_ends = list(dict.fromkeys([*corrections, *kept_refuted, *recent_failures]))
    verified = list(dict.fromkeys([*(fact for sha, fact in reversed(facts) if sha not in refutations), *verified]))
    return verified, dead_ends, changed, len(used)


def _draft(ws: Path, title: str, wins: list[tuple[dict[str, Any], float]], refuted: dict[str, str]) -> int:
    from ..knowledge.evolution import record_kb_entry, verify_workspace_evidence
    from ..knowledge.query import list_kb_entries
    from ..ledger import store, view

    try:
        threshold = _cfg.ConfigRepository.load()["scheduler"]["breakthrough_threshold"]
        candidates = [(r, gain) for r, gain in reversed(wins)
                      if gain > threshold and str(r.get("sha") or "").lower() not in refuted]
        if not candidates:
            return 0
        claims = view.current(store.read_problem(ws, title))
        for row, gain in candidates:
            sha = str(row.get("sha") or "").lower()
            if not gitref.valid_sha(sha):
                continue
            mechanism = str(row.get("mechanism") or "").strip()
            if not mechanism:
                mechanism = next((str(c["claim"]) for c in reversed(claims)
                                  if c.get("source") == "worker" and c.get("sha") == sha and c.get("claim")
                                  and c.get("type") in ("hypothesis", "insight", "decision")), "")
            if not mechanism or not verify_workspace_evidence(ws, title, sha, evidence_class="online_receipt")[0]:
                continue
            key = "COM-dream-" + hashlib.sha256(" ".join(mechanism.lower().split()).encode()).hexdigest()[:16]
            existing = list_kb_entries(auto_seed=False).get("entries") or []
            if any(entry.get("id") == key or entry.get("summary") == mechanism or any(
                    ev.get("problem") == title and ev.get("sha") == sha for ev in entry.get("evidence") or [])
                   for entry in existing):
                return 0
            saved = record_kb_entry("community", {
                "id": key, "title": f"{title}: {mechanism[:90]}", "summary": mechanism,
                "force_unverified": True, "author_role": "dreamer", "applicable_problems": [title],
                "evidence": {"workspace": str(ws), "problem": title, "sha": sha, "verdict": "win",
                             "delta_raw": gain, "evidence_class": "online_receipt",
                             "note": f"Official Pass, receipt:{row['submission_id']}"},
            })
            return int(bool(saved.get("ok")))
    except Exception:
        return 0  # Knowledge drafts are optional and must not block reconciliation.
    return 0


def run_dream(workspace: Path | str, problem: str, *, reason: str = "manual",
              trigger_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    ws, title, _ = _problem_location(workspace, problem)
    path = _journal(ws, title)
    meta = trigger_meta or {}
    with _locked(path.with_suffix(".lock")):
        if key := meta.get("dedup_key"):
            for old in reversed(_records(path)):
                if old.get("reason") == reason and old.get("trigger_meta", {}).get("dedup_key") == key:
                    return {**old["result"], "changed": False, "kb_drafts_created": 0}
        rows = war_room._official_rows(ws, title)
        reports = list(war_room._formal_reports(ws, title))
        drift = _drift_receipts(ws, title)
        if meta.get("submission_id") and (meta.get("drift_alerts") or meta.get("drift_alert")):
            drift.add(str(meta["submission_id"]))
        online, facts, wins = _online_truth(ws, title, rows, drift)
        passes = {str(row.get("sha") or "").lower() for row in rows if row["status"] in ("Pass", "Accepted")}
        refutations = {**_local_truth(ws, reports, passes), **online}
        known = {str(row["sha"]).lower() for row in rows + [doc for _, doc in reports] if row.get("sha")}
        sections = war_room._sections(war_room._read_text(war_room.war_room_path(ws, title)))
        verified, dead_ends, notes_changed, count = _reconcile(ws, title, sections, refutations, facts, known)
        hot = war_room.refresh_war_room(ws, title, verified_facts=verified, refuted=dead_ends)
        drafts = _draft(ws, title, wins, refutations)
        pareto = hot["pareto"]
        parts: list[str] = []
        if count > 0:
            parts.append(f"{count} refuted SHA(s)")
        if pareto["unique_winners"]:
            short_winners = ", ".join(sha[:7] for sha in pareto["unique_winners"][:3])
            parts.append(f"{len(pareto['unique_winners'])} Pareto winner(s) ({short_winners})")
        if drafts > 0:
            parts.append(f"{drafts} KB draft(s)")
        summary = f"{title}: " + (", ".join(parts) if parts else "WAR_ROOM reconciled (no new changes)") + "."
        result = {"ok": True, "problem": title, "reason": reason, "refuted_count": count,
                  "pareto_winners": pareto["unique_winners"], "split_opportunity": pareto["split_opportunity"],
                  "war_room_lines": hot["line_count"], "kb_drafts_created": drafts,
                  "changed": hot["updated"] or notes_changed or bool(drafts), "summary": summary}
        entry = {"ts": _cfg.utc_now().isoformat(), **result, "trigger_meta": meta, "result": result}
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return result
