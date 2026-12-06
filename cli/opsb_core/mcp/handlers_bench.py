"""MCP tool handlers for status, benchmark diagnosis, fast-feedback cards, test planning & submit gate."""
from __future__ import annotations

import hashlib
import importlib
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .. import config as _cfg
from ..drivers.base import load_parhelion_config
from ..ipc_bridge import invoke_bridge, merge_bridge_enrichment
from ..services import gate_view, judge_rules, test_runs
from ..services.queue_service import compute_workspace_snapshot
from ..services.sync_reconciler import has_pending_sync_error_for_commit
from ..services.test_runs import _find_problem, _problem_commit

STATUS_PROBLEM_COLUMNS = ("title", "status", "current_score", "best_score", "leader_score", "rank", "head_sha", "best_sha")
STATUS_QUEUE_KEYS = ("title", "sha7", "status", "estimated_score", "delta_expected")
WORKER_LEVEL_ONLY = "Workers select a level (sim|probe|smoke|standard|final); the platform owns the suite"
EXPERIMENT_ARGS = ("profile", "experiment", "timing", "repeats", "bucket")


def _latest_result_dir(workspace: Path, title: str, sha: str | None = None) -> Path | None:
    res_root = workspace / "results" / title
    if not res_root.is_dir():
        return None
    if sha:
        return next((c for c in res_root.iterdir() if c.is_dir() and c.name.startswith(sha[:7])), None)
    dirs = [d for d in res_root.iterdir() if d.is_dir() and (d / "result.json").is_file()]
    if not dirs:
        return None
    dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)
    return dirs[0]


def _round_score(value: Any) -> Any:
    return round(value, 2) if isinstance(value, float) else value


def _compact_queue_item(item: dict[str, Any]) -> dict[str, Any]:
    est = item.get("estimate") if isinstance(item.get("estimate"), dict) else {}
    out = {
        "title": item.get("title"), "sha7": str(item.get("sha") or "")[:7], "status": item.get("status") or item.get("kind"),
        "estimated_score": item.get("estimated_score", est.get("estimated_score")),
        "delta_expected": item.get("delta_expected", est.get("delta_expected")),
    }
    return {k: _round_score(out[k]) for k in STATUS_QUEUE_KEYS}


def status_rev(out: dict[str, Any], args: dict[str, Any]) -> str:
    """Content revision of a status reply: same arguments and same data give the same rev.

    The sample time and the ticking cooldown counter are left out (``rate_ready`` still flips),
    so an unchanged contest answers ``if_rev`` with ``not_modified``.
    """
    body = {k: v for k, v in out.items() if k != "sampled_at"}
    if isinstance(body.get("scheduler"), dict):
        body["scheduler"] = {k: v for k, v in body["scheduler"].items() if k != "cooldown_remaining_sec"}
    scope = {k: args.get(k) for k in ("problem", "include_npu", "include_queue", "verbose", "detail")}
    raw = json.dumps([scope, body], ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return "s1:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _format(args: dict[str, Any]) -> str:
    """``brief`` (default) or ``full``; an absent ``format`` keeps the older arguments in charge."""
    raw = args.get("format")
    if raw is None:
        return "brief"
    mode = str(raw).strip().lower()
    if mode not in ("brief", "full"):
        raise ValueError("format must be brief or full")
    return mode


def _status_args(args: dict[str, Any]) -> dict[str, Any]:
    """``format`` is the preferred spelling of ``verbose``; the rev scope sees the normalised call."""
    call = dict(args)
    if args.get("format") is not None:
        call["verbose"] = _format(args) == "full"
    return call


def tool_status(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    call = _status_args(args)
    out = _status_payload(call, workspace)
    rev = status_rev(out, call)
    if str(args.get("if_rev") or "") == rev:
        return {"not_modified": True, "rev": rev}
    out["rev"] = rev
    return out


def _case_detail(workspace: Path, problems: list[dict[str, Any]], agent_id: str | None = None,
                 limit: int = 3) -> list[dict[str, Any]]:
    """The extended state card of up to ``limit`` problems, as text plus a compact per-case table."""
    from ..services import state_card_ext
    out = []
    for problem in problems[:limit]:
        title = str(problem.get("title") or "")
        if not title:
            continue
        doc = state_card_ext.data(workspace, title, agent_id)
        out.append({
            "title": title, "card": state_card_ext.render(doc),
            "columns": ["case", "speedup", "confidence", "ours_us", "tbest_us", "gap_pct", "points"],
            "rows": [[c.get("case"), c.get("speedup"), c.get("confidence"), c.get("ours_us"), c.get("tbest_us"),
                      c.get("gap_pct"), c.get("points")] for c in doc.get("cases") or []],
            "targets": doc.get("targets") or [], "receipts": doc.get("receipts") or [],
            "worktree": doc.get("worktree"),
        })
    return out


def _status_payload(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    cfg = load_parhelion_config()
    snap = compute_workspace_snapshot(workspace, cfg)
    try:
        bridge = invoke_bridge(workspace, "status", ["--offline"], use_cache=True)
        if isinstance(bridge, dict):
            merge_bridge_enrichment(snap, bridge)
    except Exception:
        pass
    prob_filter = str(args.get("problem") or "").strip().lower()
    include_npu = bool(args.get("include_npu", False))
    verbose = bool(args.get("verbose", False))
    detail = bool(args.get("detail", False))
    include_queue = bool(args.get("include_queue", verbose))

    problems = snap.get("problems") or []
    if prob_filter:
        problems = [p for p in problems if str(p.get("title", "")).lower() == prob_filter]

    npu_state: dict[str, Any] = {"online": False, "skipped": True}
    if include_npu:
        try:
            from ..services.npu_service import poll_npu_telemetry

            ssh_host = cfg.get("npu_ssh_host") or snap["contest"].get("npu_ssh_host") or "npu"
            npu_state = poll_npu_telemetry(ssh_host, {p["title"]: p for p in (snap.get("problems") or [])})
        except Exception as exc:
            npu_state = {"online": False, "error": str(exc)}

    sched = snap.get("scheduler") or {}
    out: dict[str, Any] = {
        "sampled_at": snap.get("sampled_at"),
        "contest": {k: snap["contest"].get(k) for k in ("title", "workspace", "weighted_score", "max_weighted_score", "raw_score", "passing_count", "problem_count")},
        "scheduler": {k: sched.get(k) for k in ("rate_ready", "cooldown_remaining_sec", "used_today_24h", "daily_quota_limit", "closing_reserve", "available_normal_shots", "noise_floor_delta", "actionable_count", "slot_hint")},
        "npu": npu_state,
    }
    q_items = snap.get("submission_queue") or []
    if prob_filter:
        q_items = [q for q in q_items if str(q.get("title", "")).lower() == prob_filter]

    if verbose:
        out["problems"] = [
            {
                "title": p.get("title"), "difficulty": p.get("difficulty"), "status": p.get("status"),
                "current_score": p.get("current_score"), "best_score": p.get("best_score"),
                "leader_score": p.get("leader_score"), "rank": p.get("rank"), "wspt_tag": p.get("wspt_tag"),
                "head_sha": str(p.get("head_sha") or "")[:12], "best_sha": str(p.get("best_sha") or "")[:12],
                "escape_lock": bool((p.get("calibration") or {}).get("escape_lock")),
            }
            for p in problems
        ]
        if include_queue:
            out["queue_preview"] = q_items[:12]
        if detail:
            out["case_detail"] = _case_detail(workspace, problems, args.get("_caller_agent_id"))
        return out

    # Compact default: one row per problem under shared column names keeps 14+ problems under 2KB.
    rows = []
    for p in problems:
        row = {**p, "head_sha": str(p.get("head_sha") or "")[:7] or None, "best_sha": str(p.get("best_sha") or "")[:7] or None}
        rows.append([_round_score(row.get(col)) for col in STATUS_PROBLEM_COLUMNS])
    out["problems"] = {"columns": list(STATUS_PROBLEM_COLUMNS), "rows": rows}
    # 4.3 P22: the board mode decides whether a new submission replaces the score, and sigma_hat is
    # the noise the gate prices it against; both belong on the brief, in one line.
    judge_line = judge_rules.status_line(workspace, problems)
    if judge_line:
        out["judge"] = judge_line
    if include_queue:
        out["queue_preview"] = [_compact_queue_item(q) for q in q_items[:5] if isinstance(q, dict)]
    if detail:  # 4.1 #14: the orchestrator gets the per-case table instead of computing the ratios itself
        out["case_detail"] = _case_detail(workspace, problems, args.get("_caller_agent_id"))
    return out


def tool_bench_diagnose(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    snap = compute_workspace_snapshot(workspace, load_parhelion_config())
    prob_q = str(args.get("problem") or "").strip()
    targets = snap.get("problems") or []
    if prob_q:
        matched = _find_problem(targets, prob_q)
        if matched is None:
            raise ValueError(f"Unknown problem '{prob_q}' in workspace {workspace}")
        targets = [matched]

    verbose = bool(args.get("verbose", False))
    diag_items: list[dict[str, Any]] = []
    observations = _cfg.read_json(workspace / "opsb.workspace.json", {}).get("bench_observations", {})
    for p in targets:
        cal = dict(p.get("calibration") or {})
        strata = sorted(cal.get("strata") or [], key=lambda s: float(s.get("headroom_pts") or 0.0), reverse=True)
        diag_items.append({
            "measurement_notes": observations.get(p["title"], []),
            "title": str(p["title"]), "current_score": p.get("current_score"), "best_score": p.get("best_score"),
            "mae_pts": cal.get("mae_pts"), "loocv_mae_pts": cal.get("loocv_mae_pts"),
            "loocv_spearman": cal.get("loocv_spearman"), "calibration_trust": cal.get("calibration_trust"),
            "last_residual_pts": cal.get("last_residual_pts"), "escape_lock": bool(cal.get("escape_lock")),
            "escape_sha": cal.get("escape_sha"), "top_headroom_strata": strata[:3],
            "strong_positive_buckets": cal.get("strong_positive_buckets") or [],
            "misleading_anti_corr_buckets": cal.get("misleading_anti_corr_buckets") or [],
            "high_residual_events": (cal.get("high_residual_events") or [])[-3:],
            **({"coverage_grid": cal.get("coverage_grid")} if verbose else {}),
        })
    return diag_items[0] if (prob_q and diag_items) else {"workspace": str(workspace), "problem_count": len(diag_items), "problems": diag_items}


def tool_pmu_card(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    problem = str(args.get("problem") or "").strip()
    if not problem:
        raise ValueError("'problem' is required for pmu_card")
    sha, top_n = args.get("sha"), int(args.get("top_n") or 5)

    try:
        ff_mod = importlib.import_module("opsb_core.services.fast_feedback_service")
        fn = getattr(ff_mod, "build_pmu_torch_card", None)
        if callable(fn) and isinstance(res := fn(workspace, problem, sha=sha, top_n=top_n), dict):
            return {"available": True, **res}
    except ImportError:
        pass

    r_dir = _latest_result_dir(workspace, problem, sha=sha)
    return {
        "available": False, "title": problem, "sha": sha or (r_dir.name if r_dir else None),
        "dominant_bottleneck": "unknown", "reason": "fast_feedback_service unavailable",
        "local_result": _cfg.read_json(r_dir / "result.json", {}) if r_dir else {},
    }


def tool_elf_cold3_check(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    problem = str(args.get("problem") or "").strip()
    if not problem:
        raise ValueError("'problem' is required for elf_cold3_check")
    sha = args.get("sha")

    try:
        ff_mod = importlib.import_module("opsb_core.services.fast_feedback_service")
        elf_fn = getattr(ff_mod, "evaluate_elf_guard", None)
        cold_fn = getattr(ff_mod, "evaluate_cold3_probe", None)
        if callable(elf_fn) and callable(cold_fn):
            elf = elf_fn(workspace, problem, sha=sha)
            cold = cold_fn(workspace, problem, sha=sha)
            rank = {"ok": 0, "warn": 1, "redline": 2}
            s_elf, s_cold = str((elf or {}).get("status") or "ok"), str((cold or {}).get("status") or "ok")
            worst = s_elf if rank.get(s_elf, 0) >= rank.get(s_cold, 0) else s_cold
            return {
                "available": True, "title": problem,
                "sha": sha or (elf or {}).get("sha") or (cold or {}).get("sha"),
                "status": worst, "elf_guard": elf, "cold3_probe": cold,
            }
    except ImportError:
        pass

    r_dir = _latest_result_dir(workspace, problem, sha=sha)
    return {
        "available": False, "title": problem, "sha": sha or (r_dir.name if r_dir else None),
        "status": "unknown", "reason": "fast_feedback_service unavailable",
        "local_result": _cfg.read_json(r_dir / "result.json", {}) if r_dir else {},
    }


def _caller(args: dict[str, Any]) -> tuple[str, str | None]:
    """(role, agent_id) for the calling session; orchestrator calls carry no agent_id."""
    if args.get("_worker_request"):
        return "worker", (str(args.get("_caller_agent_id") or "").strip() or None)
    return "orchestrator", None


def _plan_level(args: dict[str, Any], mode: str) -> str:
    if args.get("level") is not None:
        level = str(args["level"]).strip().lower()
        if level not in test_runs.LEVELS:
            raise ValueError("level must be sim, probe, smoke, standard or final")
        return level
    if args.get("suite") is not None:
        suite = str(args["suite"]).strip().lower()
        if suite not in ("adaptive", "all"):
            raise ValueError("suite must be adaptive or all")
        return {"adaptive": "smoke", "all": "standard"}[suite]
    return {"build-only": "standard", "fast": "smoke", "full": "standard"}[mode]


def _ledger_warnings(workspace: Path, title: str, agent_id: str | None) -> list[dict[str, Any]]:
    """Research R5/R8 notes for a tool reply: repeated dead ends and a plateau (warns, never blocks)."""
    from ..ledger import auto, budget
    try:
        rows = auto._ledger(workspace, title, agent_id).rows()
        return budget.warnings(rows)
    except Exception:
        return []


def _retest_reply(workspace: Path, title: str, sha: str, level: str, args: dict[str, Any],
                  agent_id: str | None) -> dict[str, Any] | None:
    """The reply of an exact formal-cache retest, or None to spend the device time (v5 WP2)."""
    from ..ledger import retest
    if args.get("build_only") or str(level or "").strip().lower() in ("sim", "probe"):
        return None
    reason = str(args.get("reason") or "").strip()
    force = bool(args.get("force_rerun") or args.get("remeasure"))
    hit = retest.intercept(workspace, title, sha, level, cases=args.get("cases") or [],
                           force_rerun=force, reason=reason, agent_id=agent_id or "")
    if hit is not None:
        from ..drivers.availability import is_minimal_problem
        if is_minimal_problem(title):
            return hit
        return {**hit, "warnings": _ledger_warnings(workspace, title, agent_id)}
    return None


def _near_duplicate_advisory(workspace: Path, title: str, sha: str, level: str, args: dict[str, Any],
                             agent_id: str | None) -> dict[str, Any] | None:
    """Non-blocking near-duplicate reminder attached to a queued test reply (v5 WP2)."""
    from ..ledger import auto, retest
    if args.get("build_only") or str(level or "").strip().lower() in ("sim", "probe"):
        return None
    if str(args.get("reason") or "").strip():
        return None
    try:
        rows = auto._ledger(workspace, title, agent_id).rows()
        return retest.duplicate_note(retest.near_duplicate(workspace, title, sha, rows, agent_id or ""))
    except Exception:
        return None


def _parse_inline_wait_sec(raw: Any) -> float | None:
    """Optional inline wait budget for ``test``: None/<=0 stays async, >0 capped at WAIT_MAX_SEC."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("wait_sec must be a non-negative number")
    try:
        sec = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("wait_sec must be a non-negative number") from exc
    if sec <= 0:
        return None
    return min(float(test_runs.WAIT_MAX_SEC), sec)


def _wait_for_run(workspace: Path, request_id: str, wait_sec: Any, *, full: bool,
                  agent_id: str | None) -> dict[str, Any]:
    """Wait for a run and attach any pending seat guidance card."""
    from ..guidance import monitor as guidance
    from .handlers_agents import _proxy_daemon, daemon_hub

    hub = daemon_hub(workspace)
    if hub is not None:  # inside the daemon: sleep on the run's state changes
        reply = test_runs.wait(workspace, request_id, wait_sec, block=hub.test_blocker(request_id), full=full)
    else:
        try:
            budget = min(float(test_runs.WAIT_MAX_SEC), max(1.0, float(wait_sec)))
        except (TypeError, ValueError):
            budget = 30.0
        reply = _proxy_daemon("POST", "/v1/events/test_wait", workspace,
                              {"request_id": request_id, "wait_sec": budget, "full": full},
                              timeout=budget + 6.0, missing_ok=True)
        if reply is None:
            reply = test_runs.wait(workspace, request_id, wait_sec, full=full)
    return guidance.attach(reply, workspace, agent_id)


def _test_commit(workspace: Path, problem: str, revision: str, agent_id: str | None) -> tuple[str, str]:
    """A registered Codex seat hands off its exact private commit when it asks to test it."""
    if not agent_id or not re.fullmatch(r"[0-9a-f]{40}", revision):
        return _problem_commit(workspace, problem, revision)
    from ..agents.candidate_publish import publication_pending, publish_candidate
    from ..drivers.brief import _template_layout, resolve_problem_repo
    from .peek import agent_row

    title, repo, registered = resolve_problem_repo(workspace, problem)
    if not registered or not repo.is_relative_to(workspace):
        raise ValueError("Unknown problem repository")
    row = agent_row(workspace, agent_id, isolation=True)
    if not row or row.get("driver") != "codex" or row.get("worktree_mode") != "isolated":
        return _problem_commit(workspace, title, revision)
    tree = Path(row["worktree"])
    if (row["status"] not in {"working", "idle"} or row["problem"] != title or
            Path(row["workspace"]) != workspace or tree.parent != repo / ".worktrees" or tree.resolve() != tree):
        raise PermissionError("Candidate delivery requires the active seat assigned to this problem")
    try:
        existing = _problem_commit(workspace, title, revision)
    except ValueError:
        existing = None
    if existing and not publication_pending(repo, revision):
        return existing
    if not _template_layout(repo):
        raise ValueError("No publication file policy for this problem template")

    from ..agents.seat_environment import export_candidate
    from ..agents.seat_checkout import public_file
    branch, base_sha, data = export_candidate(workspace, tree, agent_id, revision)
    if branch != row["branch"]:
        raise ValueError("Exported candidate branch does not match the seat assignment")

    def editable(path: str) -> bool:
        return (path == "kernel.asc" or
                (public_file(path) and Path(path).suffix in {".asc", ".h"} and path != "main.asc"))

    with TemporaryDirectory(prefix="parhelion-seat-delivery-") as tmp:
        archive = Path(tmp) / "candidate.bundle"
        archive.write_bytes(data)
        publish_candidate(
            repo, archive, branch=branch, base_sha=base_sha, candidate_sha=revision,
            editable=editable, assigned_branch=str(row.get("branch") or ""),
        )
    return title, revision


def tool_suite_update(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    from scheduler import suite as suites

    from ..drivers.brief import resolve_problem_repo
    from .handlers_board import bound_problem, post_board

    problem, worker = bound_problem(args, workspace, args.get("problem"))
    title, repo, registered = resolve_problem_repo(workspace, problem)
    if not problem or not registered:
        raise ValueError("A registered problem is required")
    ops, reason = args.get("ops"), args.get("reason")
    doc = suites.update_suite(workspace, title, ops, reason, repo=repo)
    version = doc["suite_version"]
    post = post_board(workspace, scope=title, tag="BENCH_UPDATE",
                      author_id=worker["agent_id"] if worker else "orchestrator",
                      author_role=worker["role_label"] if worker else "orchestrator",
                      body=f"Benchmark suite v{version} · {reason.strip()}",
                      mentions=[f"@{title}:architects", "@orchestrator"],
                      meta={"suite_version": version, "ops_count": len(ops), "reason": reason.strip()})
    return {"ok": True, "problem": title, "suite_version": version, "suite": doc, "board_seq": post["seq"]}


def tool_suite_propose(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    """Append-only gated calibration variant proposal (v5.1 ``bench_calibrator`` / ``orchestrator``)."""
    problem = str(args.get("problem") or "").strip()
    if not problem:
        raise ValueError("'problem' is required for suite_propose")
    variants = args.get("variants")
    rationale = str(args.get("rationale") or "").strip()
    receipt_id = str(args.get("receipt_id") or "").strip()

    from ..drivers.brief import resolve_problem_repo
    title, repo, _ = resolve_problem_repo(workspace, problem)

    from .handlers_board import bound_problem
    bound_problem(args, workspace, title)

    cfg = load_parhelion_config()
    cal_cfg = ((cfg.get("guidance") or {}).get("calibrator") or {}) if isinstance(cfg.get("guidance"), dict) else {}
    max_per_call = int(cal_cfg.get("max_variants_per_receipt", 4) or 4)

    _cfg.ensure_scheduler_path()
    from scheduler import suite as suites

    return suites.propose_variants(
        workspace,
        title,
        variants,
        rationale=rationale,
        receipt_id=receipt_id,
        repo=repo if repo.is_dir() else None,
        max_per_call=max_per_call,
        origin="bench-calibrator",
    )


def tool_test(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    problem = str(args.get("problem") or "").strip()
    if not problem:
        raise ValueError("'problem' is required for test")
    role, agent_id = _caller(args)
    level = str(args.get("level") or "standard").strip().lower()
    result_format = _format(args)  # brief (default) or the full delivered result message
    if level not in test_runs.LEVELS:
        raise ValueError("level must be sim, probe, smoke, standard or final")
    test_runs._normalize_cases(args.get("cases"), level=level)
    inline_wait = _parse_inline_wait_sec(args.get("wait_sec"))
    title, sha = _test_commit(workspace, problem, str(args.get("sha") or "HEAD"), agent_id)
    reused = _retest_reply(workspace, title, sha, level, args, agent_id)
    if reused is not None:
        return reused
    from ..drivers.availability import is_minimal_problem
    is_minimal = is_minimal_problem(title)
    advisory = None if is_minimal else _near_duplicate_advisory(workspace, title, sha, level, args, agent_id)
    remeasure = bool(args.get("remeasure", False)) or (
        bool(args.get("force_rerun", False)) and bool(str(args.get("reason") or "").strip())
    )
    view = test_runs.submit(
        workspace, problem=title, sha=sha, level=level,
        cases=args.get("cases") or [], remeasure=remeasure,
        build_only=bool(args.get("build_only", False)), agent_id=agent_id, role=role,
        compare=str(args.get("compare") or "").strip() or None,
        result_format=result_format,
    )
    if inline_wait is not None:
        flags = {k: view[k] for k in ("joined", "reused") if view.get(k)}
        if view.get("status") not in test_runs.TERMINAL and view.get("request_id"):
            view = _wait_for_run(workspace, str(view["request_id"]), inline_wait,
                                 full=(result_format == "full"), agent_id=agent_id)
            if flags:
                view = {**view, **flags}
        elif not is_minimal:
            from ..guidance import monitor as guidance
            view = guidance.attach(view, workspace, agent_id)
    if advisory is not None:
        view = {**view, "advisory_near_duplicate": advisory}
    if is_minimal:
        return view
    warnings = _ledger_warnings(workspace, title, agent_id)
    return {**view, "warnings": warnings} if warnings else view


def tool_test_wait(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    request_id = str(args.get("request_id") or "").strip()
    if not request_id:
        raise ValueError("'request_id' is required for test_wait")
    wait_sec = 30 if args.get("wait_sec") is None else args.get("wait_sec")
    full = _format(args) == "full"
    _, agent_id = _caller(args)  # 4.4 P32: a worker's undelivered guide card rides on this reply
    return _wait_for_run(workspace, request_id, wait_sec, full=full, agent_id=agent_id)


def tool_test_cancel(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    request_id = str(args.get("request_id") or "").strip()
    if not request_id:
        raise ValueError("'request_id' is required for test_cancel")
    role, agent_id = _caller(args)
    if role == "worker":
        owner = test_runs.refresh(workspace, request_id).get("agent_id")
        if not agent_id or owner != agent_id:
            raise PermissionError("Workers can cancel only their own test requests")
    return test_runs.cancel(workspace, request_id)


def tool_test_plan(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    problem = str(args.get("problem") or "").strip()
    if not problem:
        raise ValueError("'problem' is required for test_plan")
    mode = str(args.get("mode") or "full").strip().lower()
    if mode not in ("build-only", "fast", "full"):
        raise ValueError("Invalid 'mode': must be 'build-only', 'fast', or 'full'.")
    execute = bool(args.get("execute", False))
    role, agent_id = _caller(args)
    experiment_args = [name for name in EXPERIMENT_ARGS if args.get(name) not in (None, "")]
    if role == "worker" and experiment_args:
        raise ValueError(WORKER_LEVEL_ONLY)
    if execute and experiment_args:
        raise ValueError("Experiment parameters are preview-only through MCP; execute=true selects a level only")

    level = _plan_level(args, mode)
    build_only = mode == "build-only"
    case_ids = args.get("cases") or []
    if not isinstance(case_ids, list) or not all(isinstance(k, str) and k for k in case_ids):
        raise ValueError("cases must contain nonempty case IDs")
    if level == "sim" and (mode != "full" or case_ids or experiment_args):
        raise ValueError("level=sim runs the template CPU check without device options")
    if level == "probe":
        case_ids = test_runs._normalize_cases(case_ids, level=level)

    title, sha = _test_commit(workspace, problem, str(args.get("sha") or "HEAD"), agent_id if execute else None)
    if execute:
        view = test_runs.submit(workspace, problem=title, sha=sha, level=level, cases=case_ids,
                                remeasure=bool(args.get("remeasure")), build_only=build_only,
                                agent_id=agent_id, role=role)
        flags = {k: True for k in ("joined", "reused") if view.get(k)}
        if view.get("status") not in test_runs.TERMINAL:
            view = test_runs.wait(workspace, view["request_id"], 40)
        return {**view, **flags, "deprecated": "use test + test_wait"}

    lane = {
        "build-only": {"phase": "Phase A CPU Compile", "queue": "CPU", "estimated_die_lock_sec": 0, "flag": "--build-only"},
        "fast": {"phase": "Fast validation", "queue": "Q0", "estimated_die_lock_sec": None, "flag": None},
        "full": {"phase": "Full validation", "queue": "Q1", "estimated_die_lock_sec": None, "flag": None},
    }[mode]
    if level == "sim":
        lane = {"phase": "CPU simulation", "queue": "CPU", "estimated_die_lock_sec": 0, "flag": None}
    opsb_cmd = [_cfg.resolve_python_exe(workspace), str(_cfg.CLI_DIR / "opsb"), "test", title, "--workspace", str(workspace)]
    if sha and sha != "HEAD":
        opsb_cmd.extend(["--sha", sha])
    opsb_cmd.extend(["--level", "smoke" if level == "probe" else level])
    if lane["flag"]:
        opsb_cmd.append(str(lane["flag"]))
    if args.get("remeasure"):
        opsb_cmd.append("--remeasure")
    for case_id in case_ids:
        opsb_cmd.extend(["--case", case_id])
    for name in ("bucket", "experiment", "timing", "repeats"):
        if args.get(name) is not None:
            opsb_cmd.extend(["--" + name, str(args[name])])
    if args.get("profile"):
        profile = (workspace / str(args["profile"])).resolve()
        bench_specs = (_cfg.workspace_bench_specs_dir(workspace) / title).resolve()
        if not profile.is_file() or not (profile.is_relative_to(workspace.resolve()) or profile.is_relative_to(bench_specs)):
            raise ValueError("Choose a profile in this contest workspace or this problem's bench specs")
        opsb_cmd.extend(["--profile", str(profile)])

    return {"ok": True, "title": title, "sha": sha, "mode": mode, "level": level, "lane": lane,
            "executed": False, "command": opsb_cmd}


def _best_online_pass_sha(workspace: Path, title: str) -> str | None:
    """Highest-scoring online Pass SHA for ``title`` from outcome receipts, or None."""
    best_sha: str | None = None
    best_score = -1.0
    for row in _cfg.read_jsonl(workspace / "results" / "submit-queue-outcome.jsonl"):
        if str(row.get("title") or "") != title or row.get("status") != "Pass":
            continue
        raw_score = row.get("official_score")
        if raw_score is None:
            raw_score = row.get("score")
        try:
            score = float(raw_score)
        except (TypeError, ValueError):
            continue
        if score <= 0:
            continue
        cand = str(row.get("canonical_sha") or row.get("sha") or "").strip()
        if cand and score > best_score:
            best_score = score
            best_sha = cand
    return best_sha


def _probe_safety(workspace: Path, title: str, verdict: dict[str, Any]) -> dict[str, Any]:
    """Explicit rollback safety summary for ``intent=probe`` submissions (v5 WP2)."""
    s2_metrics: dict[str, Any] = {}
    for stage in verdict.get("stages") or []:
        if isinstance(stage, dict) and stage.get("stage") == "NOISE_FLOOR" and isinstance(stage.get("metrics"), dict):
            s2_metrics = stage["metrics"]
            break
    undo = verdict.get("undo") if isinstance(verdict.get("undo"), dict) else {}
    if not undo and isinstance(s2_metrics.get("undo"), dict):
        undo = s2_metrics["undo"]

    targets = [t for t in (undo.get("targets") or []) if isinstance(t, dict) and t.get("sha")]
    kind = str(undo.get("kind") or "")
    target_sha: str | None = None
    rollback_ready = False

    if targets:
        target_sha = str(targets[0]["sha"])
        rollback_ready = True
        kind = kind or "proven_sha_at_or_above_board"
    elif kind in ("best_board_keeps_its_score", "board_open"):
        target_sha = _best_online_pass_sha(workspace, title)
        rollback_ready = True
    elif undo.get("exists") is False:
        target_sha = None
        rollback_ready = False
        kind = kind or "none"
    else:
        target_sha = _best_online_pass_sha(workspace, title)
        rollback_ready = bool(target_sha)
        kind = kind or ("online_pass" if target_sha else "none")

    safety: dict[str, Any] = {
        "rollback_target_sha": target_sha,
        "rollback_ready": rollback_ready,
        "undo_kind": kind,
    }
    if isinstance(s2_metrics.get("budget"), dict):
        safety["budget"] = s2_metrics["budget"]
    restore_cmd = str(s2_metrics.get("restore_command") or "").strip()
    if not restore_cmd and target_sha:
        restore_cmd = f'opsb submit {title} {target_sha[:7]} --intent restore --note "undo a failed probe"'
    if restore_cmd:
        safety["restore_command"] = restore_cmd
    return safety


def tool_submit_gate(args: dict[str, Any], workspace: Path) -> dict[str, Any]:
    problem = str(args.get("problem") or "").strip()
    if not problem:
        raise ValueError("'problem' is required for submit_gate")
    note, enqueue, force = str(args.get("note") or "").strip(), bool(args.get("enqueue", False)), bool(args.get("force", False))
    _cfg.ensure_scheduler_path()
    from scheduler.submit_intent import normalize_intent

    intent = normalize_intent(args.get("intent"))  # 4.3 P23: exploit (default), probe or restore

    title, sha = _problem_commit(workspace, problem, str(args.get("sha") or "HEAD"))
    from scheduler.parhelion_paths import read_parhelion_scheduler_config

    from ..drivers.availability import is_minimal_problem
    is_minimal = is_minimal_problem(title)
    submit_mode = read_parhelion_scheduler_config().get("submit_mode", "stats_gate")
    board_request = (not is_minimal) and enqueue and args.get("_worker_request") and submit_mode != "stats_gate"
    if board_request:
        from .handlers_board import bound_problem, post_board

        _, author = bound_problem(args, workspace, title)
        requested = post_board(workspace, scope=title, tag="SUBMIT_REQ",
                               author_id=author["agent_id"], author_role=author["role_label"],
                               body=f"Review {sha[:7]} · {note or 'submission requested'}",
                               mentions=([f"@{title}:reviewer"] if submit_mode == "reviewer_gate" else [])
                               + ["@orchestrator"],
                               meta={"sha": sha, "intent": intent},
                               event_key=f"submit-request:{title}:{sha}:{author['agent_id']}:{intent}")
        enqueue = False
    options = ["--title", title, "--sha", sha, "--note", note]
    if intent != "exploit":
        options.extend(["--intent", intent])
    if force:
        options.append("--force")
    if enqueue and not force:
        rows = _cfg.read_jsonl(workspace / "results/submit-queue-outcome.jsonl")
        if has_pending_sync_error_for_commit(rows, title, sha):
            return {"title": title, "sha": sha, "enqueued": False, "duplicate_sync_error": True,
                    "reason": "Submission already accepted and awaiting reconciliation"}
    if enqueue and args.get("_caller_agent_id"):
        options.extend(["--agent-id", args["_caller_agent_id"]])
    reply = invoke_bridge(workspace, "submit" if enqueue else "evaluate", options) or {}
    verdict = reply.get("verdict", {}) if enqueue else reply
    if not verdict.get("stages"):
        return {"title": title, "sha": sha, "enqueued": False, "gates": {"all_pass": False},
                "reason": "Submission gate unavailable", "estimated_score": None}
    estimate = verdict["estimate"]
    anchored = estimate.get("estimation_method") == "anchor_fallback" or "no perf telemetry" in str(estimate.get("detail", "")).lower()
    if anchored:
        estimate = {**estimate, "estimated_score": None, "delta_expected": None}
    # Lamps and reasons come from the verdict through the same view as the queue card (4.1 #9):
    # the dispatch stage (submission slots) is reported as dispatch_ok, never as a gate reason.
    view = gate_view.card_fields(verdict)
    gates = {k: view["gates"][k] for k in ("safety_ok", "noise_ok", "circuit_ok", "all_pass", "dispatch_ok")}
    reasons = [s["reason"] for s in verdict["stages"] if not s["passed"] and s["stage"] != gate_view.DISPATCH_STAGE]
    result = {**verdict, "estimate": estimate, "gates": gates, "badge": view["badge"], "next_step": view["next_step"],
              "estimated_score": estimate.get("estimated_score"), "current_score": estimate.get("current_score"),
              "delta_expected": estimate.get("delta_expected"), "wspt_priority": verdict["priority_score"],
              "health": view["health"],  # 4.3 P24: the S1 mechanical health of this SHA
              "reasons": reasons or ([view["detail"]] if view["badge"] == gate_view.WAITING else []),
              "enqueued": bool(reply.get("enqueued")), "dry_run": not enqueue}
    if intent == "probe" or str(verdict.get("intent") or "").strip().lower() == "probe":
        result["probe_safety"] = _probe_safety(workspace, title, verdict)
    # A request, not a preview: it names its hypothesis, or the platform generates the one P05 wrote from
    # the submission note and says which id it created (4.2 C #3). A ledger fault never fails a submission.
    from ..ledger import auto
    link = auto.guard(auto.on_gate_link, workspace, title, sha, args.get("_caller_agent_id"), note=note,
                      estimate=estimate, enqueued=result["enqueued"], write=enqueue,
                      hypothesis_id=str(args.get("hypothesis_id") or "").strip(),
                      predicted_effect=args.get("predicted_effect"),
                      intent=str(verdict.get("intent") or "exploit"))
    if isinstance(link, dict):
        result["ledger"] = link
    if not is_minimal:
        result["warnings"] = _ledger_warnings(workspace, title, args.get("_caller_agent_id"))
        # 4.3 P28: advisory anti-pattern/bug hints. Matching lives in knowledge/hints.py and the lines
        # are appended after every verdict field, so they can never feed a stage, a priority or approval.
        from ..knowledge.hints import gate_hints

        hints = gate_hints(workspace, title, sha, note)
        if hints:
            result["knowledge_hints"] = hints
    if board_request:
        result.update(board_seq=requested["seq"], awaiting_approval=True, dry_run=False)
    return result
