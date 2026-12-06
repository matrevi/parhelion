"""Session worktree preparation and lean (worker <= 1.5 KB + state card) brief composition."""
from __future__ import annotations

import fcntl
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from .. import config as _cfg
from ..device_env import device_text
from ..services.contest_service import index_submission_history, load_slim_boards, resolve_workspace_meta

MAX_BRIEF_BYTES = 1500  # worker briefs; the appended state card is not counted
MAX_ORCHESTRATOR_BRIEF_BYTES = 2950
GOAL_MAX_BYTES = 1500


def resolve_problem_repo(workspace: Path, problem: str) -> tuple[str, Path, dict[str, Any] | None]:
    ws = workspace.expanduser().resolve()
    meta = resolve_workspace_meta(ws)
    probs = meta.get("problems") or []
    matched = next((p for p in probs if str(p.get("title", "")).lower() == problem.lower()), None)
    if matched:
        title = str(matched["title"])
        rel = str(matched.get("path") or title)
        return title, (ws / rel).resolve(), matched
    for cand in (ws / problem, ws / device_text("work_prefix") / problem):
        if cand.is_dir():
            return cand.name, cand.resolve(), None
    return problem, (ws / problem).resolve(), None


def validate_base_commit(repo: Path, base_sha: str) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        raise ValueError("base_sha must be a full Git commit SHA")
    obj = subprocess.run(["git", "--no-replace-objects", "-C", str(repo), "cat-file", "-t", base_sha],
                         capture_output=True, text=True, timeout=5, env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})
    if obj.returncode or obj.stdout.strip() != "commit":
        raise ValueError(f"Requested base commit {base_sha} is unavailable in {repo.name}")


def unused_base_track(repo: Path, preferred: str, base_sha: str) -> str:
    """Select a fresh path/ref without touching existing worktrees, branches or local changes."""
    if (repo / ".worktrees").is_symlink():
        raise ValueError("Isolated checkout root cannot be a symlink")
    known = subprocess.run(["git", "-C", str(repo), "worktree", "list", "--porcelain", "-z"],
                           capture_output=True, check=True, timeout=5).stdout
    registered = {os.fsdecode(entry[9:]) for entry in known.split(b"\0") if entry.startswith(b"worktree ")}
    track = preferred
    suffix = 0
    while True:
        path = repo / ".worktrees" / track
        ref = subprocess.run(["git", "-C", str(repo), "show-ref", "--verify", "--quiet", "refs/heads/" + track],
                             capture_output=True, timeout=5)
        if ref.returncode not in (0, 1):
            raise RuntimeError("Unable to inspect seat branch")
        if str(path) not in registered and not path.exists() and not path.is_symlink() and ref.returncode == 1:
            return track
        suffix += 1
        track = f"{preferred}-{base_sha[:12]}" + (f"-{suffix}" if suffix > 1 else "")


def _local_commit_sha(repo: Path, raw: Any) -> str:
    """Resolve ``raw`` to a 40-hex local commit SHA in ``repo`` without fetching, else empty string."""
    s = str(raw or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{7,40}", s):
        return ""
    try:
        proc = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(repo), "rev-parse", "--verify", f"{s}^{{commit}}"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5.0,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1"},
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    resolved = proc.stdout.strip().lower()
    return resolved if re.fullmatch(r"[0-9a-f]{40}", resolved) else ""


def _finite_score(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    f = float(value)
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def resolve_board_champion_sha(workspace: Path, title: str, repo_dir: Path) -> str:
    """Best verified passing board SHA for ``title`` that exists locally in ``repo_dir``, else ``""``.

    Checks ``results/score-snapshot.json`` (direct SHA or matched ``submission_id``) and
    ``results/submit-queue-outcome.jsonl`` (highest-scoring Pass receipt whose commit object lives in
    ``repo_dir``'s shared git object store, e.g. from another worktree branch). Falls back cleanly to
    ``""`` so callers can default to ``HEAD``.
    """
    ws = workspace.expanduser().resolve()
    title_low = str(title or "").strip().lower()
    if not title_low or not (repo_dir / ".git").exists():
        return ""

    snap_sid = ""
    snap_score: float | None = None
    snap_direct_sha = ""
    snapshot = _cfg.read_json(ws / "results" / "score-snapshot.json", {})
    if isinstance(snapshot, dict):
        snap_row = snapshot.get(title)
        if not isinstance(snap_row, dict):
            snap_row = next(
                (v for k, v in snapshot.items() if isinstance(v, dict) and str(k).lower() == title_low),
                None,
            )
        if isinstance(snap_row, dict):
            status = str(snap_row.get("status") or "").strip()
            if status in ("", "Pass", "Accepted"):
                snap_sid = str(snap_row.get("submission_id") or "").strip()
                snap_score = _finite_score(snap_row.get("score"))
                for key in ("sha", "board_sha", "best_sha", "commit_sha"):
                    found = _local_commit_sha(repo_dir, snap_row.get(key))
                    if found:
                        snap_direct_sha = found
                        break

    raw_rows = _cfg.read_jsonl(ws / "results" / "submit-queue-outcome.jsonl")
    rows: list[dict[str, Any]]
    try:
        from ..services.judge_score_fetch import receipts_module
        rows = [r for r in receipts_module().canonical(raw_rows) if isinstance(r, dict)]
    except Exception:
        rows = [r for r in raw_rows if isinstance(r, dict)]

    snap_matched_sha = ""
    candidates: list[tuple[float, int, str, str]] = []
    for row in rows:
        if str(row.get("title") or "").strip().lower() != title_low:
            continue
        if str(row.get("status") or "").strip() not in ("Pass", "Accepted"):
            continue
        commit = _local_commit_sha(repo_dir, row.get("canonical_sha") or row.get("sha"))
        if not commit:
            continue
        if snap_sid and str(row.get("submission_id") or "").strip() == snap_sid:
            snap_matched_sha = commit
        timing_score = row.get("timing_score") if isinstance(row.get("timing_score"), dict) else {}
        score = None
        for val in (row.get("official_score"), row.get("score"), timing_score.get("score")):
            score = _finite_score(val)
            if score is not None:
                break
        beat = 1 if (row.get("beat_board") is True or _finite_score(row.get("score")) is not None) else 0
        stamp = str(row.get("submitted_at") or row.get("finished_at") or "")
        candidates.append((score if score is not None else -1.0, beat, stamp, commit))

    snap_sha = snap_matched_sha or snap_direct_sha
    best_receipt = max(candidates, key=lambda item: (item[0], item[1], item[2])) if candidates else None
    if snap_sha and best_receipt is not None:
        if best_receipt[0] >= 0 and (snap_score is None or best_receipt[0] > snap_score):
            return best_receipt[3]
        return snap_sha
    if snap_sha:
        return snap_sha
    if best_receipt is not None:
        return best_receipt[3]
    return ""


def _ensure_attached_branch(repo_dir: Path, wt_dir: Path, safe_track: str) -> None:
    def git(tree: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(tree), *args],
                              capture_output=True, timeout=10, check=check)

    attached = git(wt_dir, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    if attached.returncode == 0:
        return
    if attached.returncode != 1:
        attached.check_returncode()

    worktrees = git(repo_dir, "worktree", "list", "--porcelain", "-z").stdout.split(b"\0")
    if wt_dir.resolve() != wt_dir or os.fsencode(f"worktree {wt_dir}") not in worktrees:
        raise ValueError("Cannot reattach a worktree outside the registered seat checkout")

    def exists(name: str) -> bool:
        result = git(repo_dir, "show-ref", "--verify", "--quiet", f"refs/heads/{name}", check=False)
        if result.returncode not in (0, 1):
            result.check_returncode()
        return result.returncode == 0

    branch = safe_track
    flag = "-b"
    if exists(branch):
        if os.fsencode(f"branch refs/heads/{branch}") in worktrees:
            suffix = 1
            while exists(f"{safe_track}-reattach-{suffix}"):
                suffix += 1
            branch = f"{safe_track}-reattach-{suffix}"
        else:
            flag = "-B"
    git(wt_dir, "checkout", flag, branch, "HEAD")


def prepare_session_worktree(
    workspace: Path,
    problem: str,
    track_name: str = "",
    use_main: bool = False,
    base_sha: str = "",
) -> Path:
    """Create or reuse `<problem_repo>/.worktrees/<track>` safely (no-op if `use_main=True`)."""
    ws = workspace.expanduser().resolve()
    title, repo_dir, _ = resolve_problem_repo(ws, problem)
    if base_sha:
        if use_main or not repo_dir.is_relative_to(ws) or repo_dir == ws:
            raise ValueError("An explicit baseline requires an isolated problem checkout")
        if (repo_dir / ".worktrees").is_symlink():
            raise ValueError("Isolated checkout root cannot be a symlink")
        validate_base_commit(repo_dir, base_sha)
    if use_main or not repo_dir.is_dir() or not (repo_dir / ".git").exists():
        return repo_dir

    head_chk = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--verify", base_sha or "HEAD"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5.0,
    )
    if head_chk.returncode != 0:
        return repo_dir

    raw_track = track_name.strip() if track_name else f"tune-{_cfg.utc_now().strftime('%Y%m%d-%H%M%S')}"
    safe_track = re.sub(r"[^A-Za-z0-9._-]+", "-", raw_track).strip("-.") or "tune"
    wt_dir = repo_dir / ".worktrees" / safe_track
    wt_dir.parent.mkdir(parents=True, exist_ok=True)
    lock_path = (repo_dir / ".git" / ".parhelion-worktree.lock") if (repo_dir / ".git").is_dir() else (wt_dir.parent / ".parhelion-worktree.lock")
    with lock_path.open("a", encoding="utf-8") as lfh:
        fcntl.flock(lfh, fcntl.LOCK_EX)
        try:
            if base_sha:
                safe_track = unused_base_track(repo_dir, safe_track, base_sha)
                wt_dir = repo_dir / ".worktrees" / safe_track
            elif wt_dir.exists() and (wt_dir / ".git").exists():
                _ensure_attached_branch(repo_dir, wt_dir, safe_track)
                return wt_dir.resolve()
            branch_chk = subprocess.run(
                ["git", "-C", str(repo_dir), "rev-parse", "--verify", f"refs/heads/{safe_track}"],
                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5.0,
            )
            if not base_sha and branch_chk.returncode == 0:
                cmd = ["git", "-C", str(repo_dir), "worktree", "add", str(wt_dir), safe_track]
            else:
                seed_ref = base_sha or resolve_board_champion_sha(ws, title, repo_dir) or "HEAD"
                cmd = ["git", "-C", str(repo_dir), "worktree", "add", "-b", safe_track, str(wt_dir), seed_ref]
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15.0)
            if proc.returncode != 0:
                raise RuntimeError(f"Failed to prepare worktree for {title} at {wt_dir}: {(proc.stderr or proc.stdout).strip()}")
            if base_sha:
                actual = subprocess.run(["git", "-C", str(wt_dir), "rev-parse", "--verify", "HEAD"],
                                        capture_output=True, text=True, check=True, timeout=5)
                if actual.stdout.strip() != base_sha:
                    raise RuntimeError("New seat HEAD differs from the requested base commit")
        finally:
            fcntl.flock(lfh, fcntl.LOCK_UN)
    return wt_dir.resolve()


def _truncate_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    suffix = "\n...(truncated)"
    budget = max(64, max_bytes - len(suffix.encode("utf-8")))
    return raw[:budget].decode("utf-8", errors="ignore").rstrip() + suffix




def _template_layout(repo: Path) -> bool:
    """Official judge template: CMake project + run.sh, no legacy build.sh."""
    try:
        return (
            (repo / "CMakeLists.txt").is_file()
            and (repo / "run.sh").is_file()
            and not (repo / "build.sh").is_file()
        )
    except OSError:
        return False


def _board_line(ws: Path, title: str, weight: int | None = None) -> str:
    snapshot = _cfg.read_json(ws / "results" / "score-snapshot.json", {})
    row = snapshot.get(title) if isinstance(snapshot, dict) else None
    score: float | None = None
    leader: float | None = None
    rank = ""
    status = "-"
    if isinstance(row, dict):
        if isinstance(row.get("score"), (int, float)) and not isinstance(row.get("score"), bool):
            score = float(row["score"])
        for key in ("leader_score", "leader", "frontier_top1"):
            val = row.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                leader = float(val)
                break
        if row.get("rank"):
            rank = f", rank #{row['rank']}"
        status = str(row.get("status") or "-")
    w = int(weight if weight is not None else _cfg.DEFAULT_DIFFICULTIES.get(title, 2))
    if leader is None or score is None:
        try:
            from ..services import state_card_ext
            stand = state_card_ext.standing(ws, title, w)
            if leader is None and isinstance(stand.get("leader"), (int, float)):
                leader = float(stand["leader"])
            if score is None and isinstance(stand.get("board"), (int, float)):
                score = float(stand["board"])
        except Exception:
            pass
    if score is None and leader is None:
        return ""
    if score is not None and leader is not None:
        gap_w = max(0.0, leader - score) * w
        return (f"Board: score {score:.2f} vs leader {leader:.2f} "
                f"(weighted headroom {gap_w:.1f} pts; status {status}{rank}).")
    if score is not None:
        return f"Board: score {score:.2f} (status {status}{rank})."
    return f"Board: leader {leader:.2f} (weighted headroom {leader * w:.1f} pts)."


def _escape_line(ws: Path, title: str) -> str:
    cal = _cfg.read_json(ws / "results" / title / "calibration.json", {})
    if not (isinstance(cal, dict) and cal.get("escape_lock")):
        return ""
    step = (cal.get("escape_repro") or {}).get("next_step") if isinstance(cal.get("escape_repro"), dict) else ""
    if step:
        return f"ESCAPE_LOCK on {str(cal.get('escape_sha') or '?')[:12]}: {step}."
    return (f"ESCAPE_LOCK on {str(cal.get('escape_sha') or '?')[:12]}: reproduce the failure, run level=final on "
            "the fix, then `opsb bench verify-escape`.")


DATA_CHANNEL = ("Platform data (board, tbest, receipts, env) via report views only "
                "(no ~/.parhelion files, opsb_core internals, or ssh/flock).")


def _memory_prefix(workspace: Path, problem: str = "") -> str:
    from ..memory_v6 import redlines, war_room

    cards = [redlines.read_redlines(workspace)]
    if problem:
        cards.append(war_room.read_war_room(workspace, problem))
    return "".join(card + ("\n" if card.endswith("\n") else "\n\n") for card in cards if card)


def compose_minimal_worker_brief(
    workspace: Path,
    problem: str,
    goal: str = "",
    *,
    worktree: Path | None = None,
    branch: str = "",
    driver: str = "",
) -> str:
    """Ultra-lean 1-sentence worker prompt for minimal_mode (unified NPU/CPU test + submit MCP only)."""
    ws = workspace.expanduser().resolve()
    title, repo_dir, _ = resolve_problem_repo(ws, problem)
    wt = Path(worktree) if worktree else repo_dir
    commit_hint = (
        "commit in `/workspace`"
        if driver == "codex" and wt.parent.name == ".worktrees"
        else "commit & push your branch"
    )
    branch_part = f" ({branch})" if branch else ""
    goal_text = " ".join(goal.split()) or f"Optimize `{title}` for maximum official score."
    return (
        f"Problem: {title} | Worktree: `{wt}`{branch_part}\n"
        f"{goal_text}\n"
        f"Use `test` (pass full SHA after {commit_hint}) for unified NPU/CPU build & benchmark; "
        f"when you have a verified breakthrough, send the commit SHA and submission summary to the orchestrator via `agent_report` "
        f"(or check/enqueue via `submit_gate`)."
    )


def compose_minimal_orchestrator_brief(
    workspace: Path,
    probs: list[dict[str, Any]],
    goal: str = "",
) -> str:
    """Ultra-lean orchestrator prompt for minimal_mode."""
    ws = workspace.expanduser().resolve()
    ranked = sorted(
        (p for p in probs if p.get("title")),
        key=lambda p: (-int(p.get("difficulty") or 2), str(p.get("title"))),
    )
    roster = ", ".join(f"{p['title']}(x{p.get('difficulty') or 2})" for p in ranked)
    lines = [
        f"# Parhelion Minimal Orchestrator · `{ws}`",
        "Minimal MCP mode is active: Parhelion acts only as a unified NPU/CPU test scheduler + submitter.",
        "Use `agent_spawn` to give workers a concise 1-sentence task, `wait`/`agent_messages` to receive breakthrough reports (SHA + evidence), and `submit_gate` to submit verified winners.",
    ]
    if goal.strip():
        lines.append(f"Goal: {' '.join(goal.split())}")
    if roster:
        lines.append(f"Problems: {roster}")
    return "\n".join(lines)


def compose_session_brief(
    workspace: Path,
    problem: str,
    goal: str = "",
    *,
    worktree: Path | None = None,
    branch: str = "",
    role: str = "worker",
    agent_id: str | None = None,
    include_state_card: bool = True,
    include_startup_pack: bool = False,
    driver: str = "",
    startup_pack_tokens: int | None = None,
    handover: str = "",
) -> str:
    """Pinned memory followed by the worker contract (<= MAX_BRIEF_BYTES) and state card.

    The state card is appended after the budgeted part and does not count toward it.
    ``include_startup_pack`` appends the 4.2 G start-up pack (``startup_pack.build``) instead: its
    section 1 is this same contract under the 1.5 KB cap, and its section 5 already carries the
    per-case evidence, so the small state card is not repeated.
    """
    ws = workspace.expanduser().resolve()
    title, repo_dir, p_meta = resolve_problem_repo(ws, problem)
    from .availability import is_minimal_problem
    if is_minimal_problem(title):
        return compose_minimal_worker_brief(
            ws, title, goal=goal, worktree=worktree, branch=branch, driver=driver,
        )
    diff = int((p_meta or {}).get("difficulty") or _cfg.DEFAULT_DIFFICULTIES.get(title, 2))
    wt = Path(worktree) if worktree else repo_dir
    commit_part = (
        "commit in /workspace, pass full SHA"
        if driver == "codex" and wt.parent.name == ".worktrees"
        else "commit & `git push origin HEAD`, pass full SHA"
    )
    edit_part = (
        "Edit `kernel.asc` (new *.asc/*.h ok, no new main()); template files read-only."
        if _template_layout(repo_dir)
        else "Keep `bench/reference.py` frozen, `bench/cases_perf.json` append-only."
    )
    wt_line = f"Worktree `{wt}`" + (f" ({branch})" if branch else "") + f": {commit_part}. {edit_part}"
    goal_text = " ".join(goal.split()) or "Raise this problem’s official score with measured, gated candidates."

    top = [
        f"# {title} · {role or 'worker'} (weight x{diff})",
        f"Goal: {goal_text}",
    ]
    top.extend(x for x in (_board_line(ws, title, diff), _escape_line(ws, title)) if x)
    top.extend([
        "You own the architecture: bold algorithmic/dataflow redesigns and multi-part rewrites are encouraged; "
        "validate fast with probe runs.",
        wt_line,
    ])
    lab_lines = [
        "Lab: inspect (elf/sdk/history_diff/stage_breakdown) -> "
        "test (level=probe|smoke|standard|final, optional wait_sec) -> test_wait -> "
        "submit_gate (intent=exploit|probe|restore).",
        "Peers: squad (share designs/data freely; platform auto-tags evidence: "
        "local/paired/online_receipt; all reaches same-problem mates only); kb_query when needed.",
        DATA_CHANNEL,
        f"CLI: `opsb test {title} --sha <sha>`, `opsb submit {title} <sha> --note \"<evidence>\"`.",
    ]
    lines = [*top, *lab_lines]
    if len("\n".join(lines).encode("utf-8")) > MAX_BRIEF_BYTES:
        lines = [*top, *lab_lines[:-1]]  # CLI fallback is the first thing to give way
    if len("\n".join(lines).encode("utf-8")) > MAX_BRIEF_BYTES:
        # Preserve the architecture mandate and bottom lab/data-channel rules by trimming a long goal first.
        overflow = len("\n".join(lines).encode("utf-8")) - MAX_BRIEF_BYTES
        trimmed = max(40, len(top[1].encode("utf-8")) - overflow - 4)
        top[1] = top[1].encode("utf-8")[:trimmed].decode("utf-8", errors="ignore").rstrip() + "…"
        lines = [*top, *lab_lines[:-1]]
    body = _truncate_utf8("\n".join(lines), MAX_BRIEF_BYTES)
    if include_startup_pack:
        from . import startup_pack
        pack = startup_pack.build(
            ws, title, contract=body, worktree=wt, branch=branch, role=role, agent_id=agent_id,
            driver=driver, tokens=startup_pack_tokens, handover=handover,
        )
        # P03's meter records the pack size so `opsb replay metrics` counts it (never raises).
        startup_pack.record_size(ws, pack, agent_id=agent_id, role=role)
        return pack["text"]
    if not include_state_card:
        return body
    from ..services import state_card
    return body + "\n\n" + state_card.build(ws, title, agent_id)


#: Seat roles with their own contract; ``race``/``recon``/``integrator``/``knowledge`` ship in 4.3 (P26).
SEAT_CONTRACTS = ("race", "recon", "integrator", "knowledge", "scout")


def compose_seat_contract(workspace: Path, role: str, *, problem: str = "", worktree: Path | str | None = None,
                          branch: str = "", goal: str = "") -> str:
    """One role contract under the 1.5 KB cap; every contract names the five required fields.

    The five fields are the one of research R2 §1.2: an exclusive directory and branch, the commands,
    the deliverable, the recipient, and the condition that makes the seat stop. The data-channel line
    stays last so a shorter contract never drops where platform facts come from.
    """
    ws = workspace.expanduser().resolve()
    role = str(role or "").strip().lower()
    if role not in SEAT_CONTRACTS:
        raise ValueError(f"Unknown seat contract {role!r}: choose one of {', '.join(SEAT_CONTRACTS)}")
    if role == "knowledge":
        title = problem or ws.name
        # A knowledge seat may be unbound (no problem): it then works in the shared workspace and has no branch.
        wt = Path(worktree).expanduser().resolve() if worktree else ws
        where = (f"Worktree `{wt}`" + (f" on branch `{branch}`" if branch else "") +
                 "; write the documents you name there and commit only there.")
        commands = ("kb_query / kb_record / kb_feedback; evidence reads through "
                    "report views history/per_case/board. You cannot run test and cannot enqueue "
                    "a submission.")
        deliverable = ("reusable KB entries (mechanism, trigger conditions, cost, applicable problems, evidence) "
                       "plus the document paths you wrote. Your deliverable is not a score.")
        recipient = "the problem owners via squad (recipient all) and the orchestrator via agent_report."
        stop = ("the entries are recorded with their evidence, or the evidence is too thin to promote: report that "
                "as a follow-up instead of guessing.")
    else:
        title, repo_dir, _ = resolve_problem_repo(ws, problem or ws.name)
        wt = Path(worktree).expanduser().resolve() if worktree else repo_dir
        where = (f"Worktree `{wt}`" + (f" on branch `{branch}`" if branch else "") +
                 "; commit there and hand over full SHAs.")
        if role == "race":
            commands = ("test (level smoke|standard|final, explicit sha) -> test_wait "
                        "request_id=... -> compare the digest with its baseline -> submit_gate (preview, "
                        "then enqueue=true). Levels: smoke self-check, standard correctness+warm timing, final once "
                        f"per candidate. CLI fallback: `opsb test {title} --sha <sha>`.")
            deliverable = ("a measured candidate SHA through the gate, plus the mechanism and its numbers with "
                           "note. You are one of N tracks on this goal and a rival seat works the same "
                           "objective; there is no separate winner rule: the gate and the platform candidate "
                           "archive (top-3) keep the best track.")
            recipient = "the orchestrator (agent_report kind=result) and your rivals via squad."
            stop = ("three measured rounds on one mechanism show no gain, the gate holds the candidate, or the "
                    "orchestrator sends a handoff directive. No ssh, flock or direct device access.")
        elif role == "scout":
            from ..commands.docs_cmd import SAVE_HINT, status as _mirror
            mirror_doc = _mirror()
            mirror = (f"the local docs mirror `{mirror_doc['docs_dir']}` first (read and grep it), the web only "
                      "for pages it lacks" if mirror_doc["files"]
                      else "the official documentation on the web (the local mirror is still empty)")
            mirror += "; " + SAVE_HINT.format(dir=mirror_doc["docs_dir"])
            commands = (f"read {mirror}; report views per_case/history/board and kb_query for "
                        "context. The WAR ROOM above states the gap. You cannot run "
                        "tests or enqueue a submission, and you do not edit the kernel.")
            deliverable = ("at most three findings, each one note type=insight: claim (what the docs "
                           "say that applies here), why (document and section or URL), actionable_next (one "
                           "experiment: the single change, expected effect, how to judge it), cases.")
            recipient = ("the problem's seats via squad (recipient all reaches same-problem teammates only); "
                         "the platform turns your first finding into a guide card for the stuck seat.")
            stop = ("the findings are recorded, or the docs say nothing that applies: record one insight that names "
                    "what you searched, then stop.")
        elif role == "recon":
            commands = ("report views board/per_case/bottleneck/history, kb_query and "
                        "bench_diagnose. You cannot run test; submit_gate is preview-only "
                        "for you.")
            deliverable = ("one blueprint: the measured bottleneck split, 2-3 candidate mechanisms with the "
                           "evidence that names them, and the implementation seat each one belongs to. Record it with "
                           "note and name the document path.")
            recipient = ("this problem's implementation seats (squad recipient impl-1..K, or all for "
                         "same-problem teammates) and the integrator; the orchestrator gets it via agent_report.")
            stop = ("the blueprint is delivered, the evidence you need does not exist locally (name the missing "
                    "receipt), or the orchestrator stops the seat.")
        else:  # integrator
            commands = ("merge the implementation branches (`sprint-impl-*`) into your branch, test "
                        "level=final on the merged SHA, then submit_gate (preview, then enqueue=true). "
                        "Never use --force or --now.")
            deliverable = ("one merged candidate SHA with its digest and merge order; report it with "
                           "note and agent_report.")
            recipient = ("the orchestrator (result) and the implementation seats (squad: which branch was kept and "
                         "why).")
            stop = ("the merged candidate is submitted and judged, the gate holds it, or a conflict needs an owner "
                    "decision: ask the owning implementation seat, then the orchestrator.")
    lines = [f"# {title} · {role}", f"Goal: {' '.join(goal.split()) or 'Raise the measured official score.'}", where]
    lines.extend(["Commands: " + commands, "Deliverable: " + deliverable, "Recipient: " + recipient,
                  "Stop when: " + stop, DATA_CHANNEL])
    return _truncate_utf8("\n".join(lines), MAX_BRIEF_BYTES)


def _clean_sprint_brief(ws: Path, probs: list[dict[str, Any]], goal: str) -> str:
    """English first turn for a contest orchestrator, including before template sync."""
    ranked = sorted(
        (p for p in probs if p.get("title")),
        key=lambda p: (-int(p.get("difficulty") or 2), str(p.get("title"))),
    )
    brief = """# Parhelion Contest Orchestrator
Read opsb.workspace.json. Use opsb --workspace with the launch root. Refresh team rank, quota and queues. Prioritize high-weight zeros and same-era gains.

On start, call sprint_start. Set enable_auto_submit=true when requested. Inspect the returned switch and blocked slots. By default it starts or reuses one solo worker per problem; mode=dual adds algorithm and dataflow seats, mode=full also a bench-author. Workers address squad by agent_id, role name or all. Monitor strategic events.

Each problem has one platform-versioned suite (opsb bench cases <op>); suite changes go through opsb bench suite add-variant. Buckets group case IDs. Preserve measured ICT strata: PUBLIC, S_SMALL_CORE, M_MID_UB, L_HBM_TILED and X_EXTREME.

Each worker directly queues validation with test (level smoke, standard or final) and test_wait; finished results also reach its inbox. Parhelion schedules CPU and device time; nobody uses ssh or flock. Diagnose, fix and retest independently. Escalate only unresolved decisions.

Workers enqueue their own candidates via opsb submit <op> <sha> --note "<evidence>". Parhelion dispatches every upload. Respect manual holds and in-flight work. Quota is not a gate: S4 only decides dispatch timing, so a missing slot delays an approved candidate. Never use --force, --now or a direct uploader. Per problem, distinct judge submission IDs are opening probes until the first scored Pass, at most 8, even after an early AC. Remote compile evidence suffices. Local rejections and HTTP 429 without a judge ID consume no probe. After that, apply the safety, gain and circuit gates; quota never blocks them. A speculative but reversible shot uses intent=probe (per-problem budget, needs a rollback); restoring a proven SHA uses intent=restore.

Before changing a kernel, query opsb kb query --pillar bugs --text <problem> and inspect relevant receipts and prevention notes. Keep predictions separate from judged scores. Follow each queued SHA through its receipt and final verdict. Reproduce WA/TLE/RE and verify the fix before retrying an escape-locked candidate. Reprioritize after each verdict. Report official rank and weighted score changes, quota used, confirmed breakthroughs, pending and held SHAs, and the next experiment."""
    brief += ("\n\nMonitor strategic events. For an escape, ask the owner for a failure review and delegate a reusable "
              "bug entry. For a breakthrough, delegate an evidence-backed KB entry. After six paid attempts without a "
              "threshold gain, collect the failure summary and give a fresh worker an orthogonal direction. Relay "
              "admin directives to affected owners. A provider fault suspends its driver; after the provider "
              "recovers, rerun sprint_start.")
    brief += f"\n\nLaunch workspace: {ws}"
    if goal.strip():
        tail = f"\n\nUser goal: {goal.strip()}"
        if len((brief + tail).encode("utf-8")) > MAX_ORCHESTRATOR_BRIEF_BYTES:
            # 4.4.3: a long goal used to be cut after ~100 bytes (it came last). It now follows the title,
            # capped at GOAL_MAX_BYTES, and the cap trims the generic guidance instead.
            head, _, rest = brief.partition("\n")
            goal_block = _truncate_utf8(f"User goal: {goal.strip()}", GOAL_MAX_BYTES)
            return _truncate_utf8(f"{head}\n{goal_block}\n\n{rest}", MAX_ORCHESTRATOR_BRIEF_BYTES)
        brief += tail
    if ranked:
        roster = ", ".join(f"{p['title']} (x{p.get('difficulty') or 2})" for p in ranked)
        with_roster = f"{brief}\n\nManifest problems: {roster}"
        if len(with_roster.encode("utf-8")) <= MAX_ORCHESTRATOR_BRIEF_BYTES:
            return with_roster
    return _truncate_utf8(brief, MAX_ORCHESTRATOR_BRIEF_BYTES)


def compose_bench_author_brief(workspace: Path, problem: str) -> str:
    """Lean brief for an explicit calibration (bench-author) seat."""
    ws = workspace.expanduser().resolve()
    title, repo_dir, p_meta = resolve_problem_repo(ws, problem)
    diff = int((p_meta or {}).get("difficulty") or 2)
    if (repo_dir/"reference.py").is_file() and (repo_dir/"main.asc").is_file():
        return _truncate_utf8("\n".join([
            f"# {title} · bench-author (weight x{diff})",
            f"Own case coverage for {title}. Inspect `opsb bench cases {title}` and compare it with official "
            "receipts and their matching local reports.",
            "Calibrate with test level=final, then test_wait; compare the digest with the "
            "receipt on identical inputs. Reuse matching evidence instead of re-running.",
            f"The suite is platform-owned: propose variants to the orchestrator (agent_report "
            f"kind=question), which runs `opsb bench suite add-variant {title} --json '<variant>'`.",
            "Share run IDs and findings with same-problem teammates via squad (agent_id, role name or all).",
            "Do not edit kernels, submit, or touch the device directly (no ssh/flock).",
        ]), MAX_BRIEF_BYTES)
    spec = _cfg.workspace_bench_specs_dir(ws) / title / "cases_perf.json"
    lines = [
        f"# Bench Bucket Author · {title} (Tier x{diff})",
        f"- 产物: `{spec}`（只写 bench-specs 目录，**不要改 kernel.asc**）",
        "1. 依据 `reference.py` / `sample.py` 的语义列出形状族：小/中/大、空张量、单元素、非对齐尾块、极端属性；不猜隐藏用例",
        "2. 写 8–14 个 case，含 gate 样例形状、接近 UB 上限的大形状和一个尾块不对齐形状",
        "3. 超出 UB 或编译失败的形状标注 `skip_reason`；未测耗时留空",
        "4. 校准用 test level=final 和 test_wait；不 submit、不直连设备",
        "- 最后用 5 行说明覆盖范围与隐藏集风险",
    ]
    return _truncate_utf8("\n".join(lines), MAX_BRIEF_BYTES)

def compose_contest_subagent_brief(workspace: Path, goal: str = "") -> str:
    """Compose a workspace-wide orchestration brief for the active contest layout."""
    ws = workspace.expanduser().resolve()
    meta = resolve_workspace_meta(ws)
    probs = meta.get("problems") or []
    from .availability import minimal_mode_enabled, minimal_problems
    if minimal_mode_enabled():
        return compose_minimal_orchestrator_brief(ws, probs, goal=goal)
    min_probs = minimal_problems()
    if meta["layout"] == "clean-agents-first" or any(
        _template_layout(ws / str(p.get("path") or p.get("title"))) for p in probs
    ):
        base = _clean_sprint_brief(ws, probs, goal)
        if min_probs:
            note = (
                f"\n\n[A/B MINIMAL ARM] Minimal MCP problems ({len(min_probs)}): {', '.join(min_probs)}. "
                "Spawn those with a concise 1-sentence task via agent_spawn; receive breakthroughs via agent_messages and submit via submit_gate."
            )
            return _truncate_utf8(base + note, MAX_ORCHESTRATOR_BRIEF_BYTES + 400)
        return base
    snapshot = _cfg.read_json(ws / "results" / "score-snapshot.json", {})
    if not isinstance(snapshot, dict):
        snapshot = {}
    boards = load_slim_boards(ws / "results" / "scoring-evidence" / "board-summary.json")
    hist_idx = index_submission_history(ws)

    rows: list[tuple[float, int, str, float, float, float, str]] = []
    weighted_total = 0.0
    for p in probs:
        title = str(p.get("title") or "").strip()
        if not title:
            continue
        diff = int(p.get("difficulty") or _cfg.DEFAULT_DIFFICULTIES.get(title, 2))
        srow = snapshot.get(title) if isinstance(snapshot.get(title), dict) else {}
        cur = float(srow.get("score") or 0.0)
        weighted_total += diff * cur
        b_rows = (boards.get(title) or {}).get("rows") or [] if isinstance(boards, dict) else []
        leader = float((b_rows[0] or {}).get("score") or 0.0) if b_rows else 0.0
        best_sc = float((hist_idx["raw_best_by_prob"].get(title) or (cur, "", ""))[0] or cur)
        gap = max(0.0, leader - cur) if leader > 0 else max(0.0, 100.0 - cur)
        prio = diff * (gap + max(0.0, best_sc - cur) * 1.5)
        st = str(srow.get("status") or "—")
        rows.append((prio, diff, title, cur, best_sc, leader, st))

    rows.sort(key=lambda x: (-x[0], -x[1], x[2]))
    lines: list[str] = [
        f"# Parhelion {len(rows)}-Operator Subagent Sprint · {ws.name}",
        f"- Workspace: `{ws}` | Weighted Total: **{weighted_total:.2f}** ({len(rows)} ops)",
    ]
    if goal.strip():
        lines.append(f"- Goal: {goal.strip()}")

    lines.extend([
        "",
        "## Live Operator Priorities (Tier x Diff · Cur / Best / Leader)",
        "| Op | Tier | Score | Best | Leader | Status |",
        "|---|---:|---:|---:|---:|---|",
    ])
    for _prio, diff, title, cur, best_sc, leader, st in rows[:12]:
        lines.append(f"| `{title}` | x{diff} | {cur:.2f} | {best_sc:.2f} | {leader:.2f} | {st} |")

    lines.extend([
        "",
        "## Subagent Orchestration Protocol",
        "1. On start call sprint_start with enable_auto_submit=true when requested. Inspect the switch, blocked slots and worker errors. One solo worker covers each manifest problem by default (mode=dual or mode=full adds seats).",
        "2. **Fast-Feedback First**: Each subagent starts with `bench_diagnose` / `pmu_card` / `elf_cold3_check` and queries the 5-Pillar KB (`kb_query` — check `hardware` iron laws & anti-patterns before coding).",
        "3. **Platform-Owned Validation & Gated Submission**: Use `test` (level smoke/standard/final) and `test_wait`; never ssh or flock. Enqueue only gate-approved gains via `submit_gate` / `opsb submit`.",
        "4. **Shared Memory**: Record verified silicon findings into `pillar=hardware` and reusable blocks into `pillar=snippets` via `kb_record`.",
        "",
        "## Dispatch Policy (admin rules)",
        "5. **Prefer native subagents** of the active orchestrator; dispatch external Harness workers via `agent_spawn` only when an admin explicitly requests multi-Harness collaboration.",
        "6. **Never dispatch `claude` workers** unless an admin prompt explicitly allows it (`PARHELION_ALLOW_CLAUDE_WORKERS=1`); the pool hides them by default.",
    ])
    return _truncate_utf8("\n".join(lines), MAX_ORCHESTRATOR_BRIEF_BYTES)


HANDOFF_MAX_BYTES = 1200
HANDOFF_HEAD = ("Your previous orchestrator session could not be reloaded; this is a new session. "
                "The sprint is still running.")


def orchestrator_handoff(ws: Path) -> str:
    """4.4.8: what a fresh orchestrator needs when ``session/load`` failed — seat counts and open questions.

    Only counts and agent ids: ledger and message bodies stay on the bus for the orchestrator to read.
    """
    from collections import Counter

    lines = [HANDOFF_HEAD]
    try:
        from ..agents.bus_store import AgentBusStore

        store = AgentBusStore(ws)
        seats: dict[str, Counter] = {}
        for row in store.list_agents(limit=-1):
            if row.get("status") == "stopped" or row.get("role_label") == "orchestrator":
                continue
            seats.setdefault(str(row.get("problem") or "?"), Counter())[str(row.get("status") or "?")] += 1
        for problem in sorted(seats):
            counts = seats[problem]
            lines.append(f"{problem}: {sum(counts.values())} seats ("
                         + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())) + ")")
        asked = [m for m in store.list_messages(direction="worker_to_orch", limit=500)
                 if m.get("kind") == "question" and not m.get("acked_by_orch")]
        if asked:
            ids = list(dict.fromkeys(str(m.get("agent_id") or "") for m in asked))
            lines.append(f"Unacknowledged worker questions: {len(asked)} ({', '.join(ids[:6])})")
        lines.append("Read them with agent_messages before acting.")
    except Exception:
        return HANDOFF_HEAD
    out: list[str] = []
    for line in lines:
        if len("\n".join([*out, line]).encode("utf-8")) > HANDOFF_MAX_BYTES:
            break
        out.append(line)
    return "\n".join(out)
