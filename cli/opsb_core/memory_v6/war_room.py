"""Build one bounded per-problem card from judge and local benchmark evidence."""

from __future__ import annotations

import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .. import config as _cfg
from . import _atomic_text, _ignore_memory_files, _line_budget, _locked, _problem_location

MAX_LINES = 60
REPO_PATH = ".parhelion/WAR_ROOM.md"
TRACKS = "## Active Tracks"
FACTS = "## Verified Facts"
REFUTED = "## Refuted Dead Ends"
_FAILURES = {"WA": "Wrong Answer", "RE": "Runtime Error", "TLE": "Time Limit Exceeded",
             "CE": "Compile Error", "FAIL": "Fail"}
_PASS = {"PASS", "ACCEPTED"}


def _fallback(ws: Path, title: str) -> Path:
    return _cfg.workspace_state_dir(ws) / "war_rooms" / f"{title}.md"


def war_room_path(workspace: Path | str, problem: str) -> Path:
    ws, title, directory = _problem_location(workspace, problem)
    return directory / "WAR_ROOM.md" if directory else _fallback(ws, title)


def _positive(value: Any) -> float | None:
    return float(value) if type(value) in (int, float) and value > 0 and math.isfinite(value) else None


def _official_rows(ws: Path, title: str) -> list[dict[str, Any]]:
    _cfg.ensure_scheduler_path()
    from scheduler import receipts

    rows = [r for r in receipts.read_rows(receipts.ledger_path(ws)) if r.get("title") == title]
    for row in rows:
        status = str(row.get("status") or "").upper()
        row["status"] = _FAILURES.get(status, ("Pass" if status == "PASS" else "Accepted")
                                      if status in _PASS else row.get("status"))
    rows = [receipts.normalize(r) for r in receipts.canonical(rows) if receipts.judged(r)]
    dated = [(_cfg.parse_iso(r.get("submitted_at") or r.get("finished_at")), r) for r in rows]
    if dated and all(stamp is not None and stamp.tzinfo is not None for stamp, _ in dated):
        rows = [r for _, r in sorted(dated, key=lambda item: item[0])]
    return rows


def _formal_reports(ws: Path, title: str) -> Iterator[tuple[Path, dict[str, Any]]]:
    from scheduler import case_map

    root = ws / "results" / title
    paths = {*root.glob("*/bench-runs/*/report.json"), *root.glob("bench-runs/**/report.json")}
    for path in sorted(paths):
        doc = case_map._report(path)
        if (isinstance(doc, dict) and doc.get("formal") is True and doc.get("sha")
                and doc.get("title", title) == title and isinstance(doc.get("cases"), list)):
            yield path, doc


def _case_min(doc: dict[str, Any], row: dict[str, Any]) -> float | None:
    from scheduler import timing

    source = row.get("timing_source") or doc.get("timing_source") or "event"
    if source == "profiler":
        if timing.profiler_trusted(doc):
            return timing.case_value(row, source) or _positive(row.get("min_us"))
        # In an untrusted profile, only the separately recorded event timer applies.
        return _positive(row.get("event_min_us"))
    value = _positive(row.get("min_us")) or timing.case_value(row, "event")
    if value is not None:
        return value
    samples = row.get("device_us")
    if isinstance(samples, list):
        return min((value for item in samples if (value := _positive(item))), default=None)
    return _positive(samples)


def _canonical_case_id(case: str, roster: list[str]) -> str | None:
    if case.startswith("#") and case[1:].isdigit():
        if not roster:
            return case
        idx = int(case[1:]) - 1
        return roster[idx] if 0 <= idx < len(roster) else None
    return case


def _pareto(ws: Path, title: str, rows: list[dict[str, Any]],
            reports: list[tuple[Path, dict[str, Any]]]) -> dict[str, Any]:
    from scheduler import case_map, receipts

    winners: dict[str, tuple[float, bool, str]] = {}
    tbest: dict[str, tuple[str, float]] = {}
    local_tbest: dict[str, float] = {}
    verdicts: dict[str, bool] = {}

    roster: list[str] = []
    seen_roster: set[str] = set()
    for row in rows:
        for key in (*receipts.case_times(row).keys(), *receipts.case_tbest(row).keys()):
            if key and not (key.startswith("#") and key[1:].isdigit()) and key not in seen_roster:
                seen_roster.add(key)
                roster.append(key)

    def record(case: str, time: Any, sha: str, *, local: bool) -> None:
        value = _positive(time)
        if value is not None and sha:
            candidate = (value, local, sha)
            winners[case] = min(winners.get(case, candidate), candidate)

    for row in rows:
        sha = str(row.get("sha") or "")
        verdicts[sha] = passed = receipts.is_pass(row)
        stamp = receipts.tbest_observed_at(row) or ""
        times, best = receipts.case_times(row), receipts.case_tbest(row)
        if not times and passed:
            times = {f"#{i:02d}": v for i, v in enumerate(receipts.public_times(row)[0], 1)}
            best = best or dict(zip(times, receipts.public_times(row)[1]))
        for raw_case, value in best.items():
            case = _canonical_case_id(str(raw_case), roster)
            if case and (number := _positive(value)) and (case not in tbest or stamp >= tbest[case][0]):
                tbest[case] = stamp, number
        if not passed:
            continue
        per_case = {r["testcase_id"]: r.get("status") for r in receipts.case_results(row)}
        for raw_case, value in times.items():
            case = _canonical_case_id(str(raw_case), roster)
            if not case:
                continue
            status = per_case.get(raw_case) or per_case.get(case)
            if str(status).upper() in _PASS or (not status and passed):
                record(case, value, sha, local=False)

    mapping = case_map.mapped_pairs(_cfg.read_json(case_map.map_path(ws, title), {}))
    for _, doc in reports:
        sha = str(doc["sha"])
        if verdicts.get(sha) is False or doc.get("verified") is False or doc.get("timing_score_eligible") is False:
            continue
        for row in doc["cases"]:
            if (not isinstance(row, dict) or str(row.get("status")).upper() not in _PASS
                    or row.get("source", "official") != "official"):
                continue
            local_id = str(row.get("id") or row.get("case") or "")
            mapped = str(row.get("judge_testcase_id") or mapping.get(local_id) or "")
            if roster:
                case = mapped if mapped in seen_roster else (local_id if local_id in seen_roster else "")
            else:
                case = mapped or local_id
            if case:
                if (value := _positive(row.get("tbest_us"))) is not None:
                    local_tbest[case] = min(local_tbest.get(case, value), value)
                record(case, _case_min(doc, row), sha, local=True)

    cases = []
    for case, (time, _, sha) in sorted(winners.items()):
        best = tbest[case][1] if case in tbest else local_tbest.get(case)
        cases.append({"case": case, "best_sha": sha, "best_us": time, "tbest_us": best,
                      "ratio": time / best if best else None})
    unique = sorted({row["best_sha"] for row in cases})
    return {"problem": title, "cases": cases, "unique_winners": unique, "split_opportunity": len(unique) >= 2}


def build_pareto_envelope(workspace: Path | str, problem: str) -> dict[str, Any]:
    ws, title, _ = _problem_location(workspace, problem)
    return _pareto(ws, title, _official_rows(ws, title), list(_formal_reports(ws, title)))


def _read_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return ""


def _sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {head: [] for head in (TRACKS, FACTS, REFUTED)}
    head = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            head = stripped
        elif stripped and head in sections:
            sections[head].append(stripped.removeprefix("- "))
    return sections


def _section_lines(items: list[str], limit: int, *, tag: str = "") -> list[str]:
    out = []
    for item in items:
        item = " ".join(item.strip().removeprefix("- ").split())
        if item and tag and not item.startswith(("[ONLINE]", "[LOCAL]", "[REFUTED")):
            item = f"{tag} {item}"
        if item:
            out.append(item)
    return [f"- {item[:240]}" for item in list(dict.fromkeys(out))[:limit]] or ["- None recorded."]


def _sha_subject(ws: Path, title: str, sha: str, cache: dict[str, str]) -> str:
    short = sha[:7]
    if short in cache:
        return cache[short]
    from ..ledger import gitref
    repo = gitref.problem_repo(ws, title)
    subj = gitref.subject(repo, sha) if repo else ""
    cache[short] = subj[:56] if subj else ""
    return cache[short]


def _short_case(case: str, roster: list[str]) -> str:
    if len(case) == 24 and all(c in "0123456789abcdefABCDEF" for c in case):
        try:
            return f"#{roster.index(case) + 1:02d}"
        except ValueError:
            return case[-6:]
    return case


def _render(ws: Path, title: str, rows: list[dict[str, Any]], pareto: dict[str, Any],
            sections: dict[str, list[str]]) -> str:
    from collections import Counter
    from scheduler import receipts

    from ..drivers.brief import _board_line
    from ..guidance import gap
    from ..services import state_card_ext as ext

    roster = [c["case"] for c in pareto["cases"]]
    passes = [r for r in rows if receipts.is_pass(r)]
    snapshot = _cfg.read_json(ws / "results" / "score-snapshot.json", {}) or {}
    active = snapshot.get(title) if isinstance(snapshot, dict) else None
    sid = str(active.get("submission_id") or "") if isinstance(active, dict) else ""
    current = [r for r in passes if sid and str(r["submission_id"]) == sid]
    board_rows = current or [r for r in passes if receipts.beat_board(r)] or passes
    receipt = ext.receipt_cases(board_rows)
    weight = ext.weight_of(ws, title)
    triage = gap.triage([{"case": case, "ours_us": v["ours"], "tbest_us": v["tbest"]}
                         for case, v in (receipt.get("cases") or {}).items()], weight)
    top = ", ".join(f"{_short_case(r['case'], roster)} ({gap.fmt_ratio(r['ratio'])}× tbest)"
                    for r in triage["cases"][:3])
    subj_cache: dict[str, str] = {}
    winner_counts = Counter(row["best_sha"] for row in pareto["cases"])
    top_winners = ", ".join(
        f"{s or sha[:7]} ({cnt}c, {sha[:7]})"
        for sha, cnt in winner_counts.most_common(3)
        for s in (_sha_subject(ws, title, sha, subj_cache)[:36],)
    )
    split_detail = f" — {top_winners}" if top_winners else ""
    lines = [f"# WAR ROOM: {title}", _board_line(ws, title, weight) or "Board: no official standing.",
             f"Weighted space to tbest: {triage['headroom_w']:.1f} pts. Top bottlenecks: {top}."
             if top else "Weighted space and top bottlenecks: awaiting official case times.",
             "## Pareto Envelope",
             f"- split_opportunity={'true' if pareto['split_opportunity'] else 'false'}"
             f" ({len(pareto['unique_winners'])} winning approaches{split_detail})."]
    shown = sorted(pareto["cases"], key=lambda row: (-(row["ratio"] or 0), row["case"]))[:4]
    for case in shown:
        baseline = f" / {case['tbest_us']:g} us ({case['ratio']:.2f}×)" if case["ratio"] is not None else ""
        subj = _sha_subject(ws, title, case["best_sha"], subj_cache)
        mech = f"{subj} ({case['best_sha'][:7]})" if subj else case["best_sha"][:7]
        lines.append(f"- {_short_case(case['case'], roster)}: {case['best_us']:g} us{baseline} — {mech}")
    for head, cap, tag in ((TRACKS, 4, ""), (FACTS, 8, "[LOCAL]"), (REFUTED, 8, "[REFUTED @ unknown]")):
        lines.extend([head, *_section_lines(sections[head], cap, tag=tag)])
    return _line_budget("\n".join(lines) + "\n", MAX_LINES)


def refresh_war_room(workspace: Path | str, problem: str, *, active_tracks: list[str] | None = None,
                     verified_facts: list[str] | None = None, refuted: list[str] | None = None) -> dict[str, Any]:
    ws, title, directory = _problem_location(workspace, problem)
    path = war_room_path(ws, title)
    with _locked(_fallback(ws, title).with_suffix(".lock")):
        rows = _official_rows(ws, title)
        pareto = build_pareto_envelope(ws, title)
        sections = _sections(_read_text(path) or _read_text(_fallback(ws, title)))
        for head, items in ((TRACKS, active_tracks), (FACTS, verified_facts), (REFUTED, refuted)):
            if items is not None:
                sections[head] = items
            else:
                sections[head] = [line for line in sections[head] if line != "None recorded."]
        text = _render(ws, title, rows, pareto, sections)
        if directory is not None:
            _ignore_memory_files(directory)
        updated = _atomic_text(path, text)
    return {"path": str(path), "text": text, "line_count": len(text.splitlines()), "pareto": pareto, "updated": updated}


def read_war_room(workspace: Path | str, problem: str) -> str:
    ws, title, _ = _problem_location(workspace, problem)
    text = _read_text(war_room_path(ws, title)) or _read_text(_fallback(ws, title))
    if text:
        return _line_budget(text, MAX_LINES)
    rows = _official_rows(ws, title)
    pareto = _pareto(ws, title, rows, list(_formal_reports(ws, title)))
    return _render(ws, title, rows, pareto, _sections(""))
