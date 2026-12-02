"""Dispatch one independent worker per contest problem, seat and optimization direction.

Seat identity is ``(problem, seat name)``: the bus record carries the seat name and every seat owns
``.worktrees/sprint-<seat>`` and the branch of the same name. ``solo``/``dual``/``full`` keep the 4.2
layout; ``race`` opens N tracks on one goal and ``pipeline`` splits the work into recon, K
implementation seats, an integrator and a harness seat. An explicit sprint start is also where a
stagnant problem gets replaced: the old seats are asked for a handoff and a new seat starts in an
orthogonal direction, idempotently per stagnation event.
"""
from __future__ import annotations

import json
from pathlib import Path
from subprocess import SubprocessError
from typing import Any

from ..config import ConfigRepository
from ..drivers import availability
from ..drivers.brief import unused_base_track, validate_base_commit
from ..drivers.registry import get_active_driver_kind, resolve_role_target
from ..services.contest_service import resolve_workspace_meta
from . import seat_plan
from .seat_plan import DEVICE_HINT, MODES, expand_seats, normalize_specs, orthogonal_direction, replace_handover
from .seat_plan import seat_is_live, worker_lifecycle
from .seat_plan import seat_of, sprint_seats, track_name

HANDOFF_DIRECTIVE = (
    "{reason} "
    "Write your handoff now, in at most 1500 characters, under exactly these five headings on their own lines: "
    "## Where I am / ## In the middle of / ## Uncommitted changes and paths / ## Next experiment / "
    "## Not yet in the ledger. Commit and push any work in progress, name real SHAs and paths, then stop at the "
    "next turn boundary. A replacement seat starts in the orthogonal '{direction}' direction and reads your "
    "handoff; do not start a new experiment after writing it."
)
REPLACE_TASK = ("Explore the orthogonal '{direction}' direction for {title}. " + seat_plan.TASKS["solo"])


def _ready(manager, driver: str) -> bool:
    diagnostics = manager._cached_doctor()["diagnostics"]
    ready = any(d.get("kind") == driver and d.get("installed") and d.get("binary_path")
                and d.get("auth_ok") for d in diagnostics)
    from .manager import claude_workers_allowed
    return ready and (driver != "claude" or claude_workers_allowed())


def _select(problems: list[dict[str, Any]], specs: list[dict[str, Any]], mode: str,
            role: str) -> tuple[list[tuple[dict[str, Any], dict[str, Any]]], list[dict[str, Any]]]:
    """``(bound specs in manifest order, unbound knowledge specs)``; unknown titles raise."""
    by_name = {p["title"].lower(): p for p in problems}
    unknown = [s["title"] for s in specs if s["title"] and s["title"].lower() not in by_name]
    if unknown:
        raise ValueError(f"Unknown problems {unknown}; choose from: {', '.join(p['title'] for p in problems)}")
    chosen: dict[str, dict[str, Any]] = {}
    unbound: list[dict[str, Any]] = []
    for spec in specs:
        if not spec["title"]:
            unbound.append({**spec, "role": spec.get("role") or "knowledge", "mode": mode})
            continue
        title = by_name[spec["title"].lower()]["title"]
        chosen[title.lower()] = {**spec, "title": title,
                                 "role": spec.get("role") or role or "worker"}
    return [(chosen[p["title"].lower()], p) for p in problems if p["title"].lower() in chosen], unbound


def scout_seat(ws: Path, title: str, occupied: dict[tuple[str, str], dict[str, Any]]) -> dict[str, Any]:
    """The scout seat of one problem: ``scout`` while it is live, else the next free ``scout-N``.

    Its task is the scout contract goal plus the platform's latest question for the problem.
    """
    name, n = "scout", 1
    while (title, name) in occupied and not seat_is_live(occupied[(title, name)]):
        n += 1
        name = f"scout-{n}"
    try:
        from ..guidance import scout as _scout
        question = _scout.pending_question(ws, title)
    except Exception:
        question = ""
    task = seat_plan.TASKS["scout"] + ("\n\nQuestion from the platform:\n" + question if question else "")
    return {"seat": name, "role": "scout", "task": task, "collab": "solo", "track": track_name(name),
            "mode": "scout"}


READONLY_SEAT_ROLES = frozenset({"scout", "recon", "bench_calibrator", "bench-author", "bench_reviewer"})


def calibrator_seat(title: str, occupied: dict[tuple[str, str], dict[str, Any]],
                    *, role: str = "bench_calibrator") -> dict[str, Any]:
    """Read-only bench calibrator seat of one problem: ``calibrator`` while live, else ``calibrator-N``."""
    stem = "reviewer" if role == "bench_reviewer" else "calibrator"
    name, n = stem, 1
    while (title, name) in occupied and not seat_is_live(occupied[(title, name)]):
        n += 1
        name = f"{stem}-{n}"
    return {
        "seat": name,
        "role": role,
        "task": seat_plan.TASKS["calibration"] + DEVICE_HINT,
        "collab": "solo",
        "track": track_name(name),
        "mode": role,
        "testable": True,
        "lifecycle_mode": worker_lifecycle(role),
    }


def architect_seat(title: str, occupied: dict[tuple[str, str], dict[str, Any]]) -> dict[str, Any]:
    """The first-principles architect seat of one problem: ``architect`` while live, else next ``architect-N``."""
    name, n = "architect", 1
    while (title, name) in occupied and not seat_is_live(occupied[(title, name)]):
        n += 1
        name = f"architect-{n}"
    return {
        "seat": name,
        "role": "architect",
        "task": seat_plan.TASKS["architect"] + DEVICE_HINT,
        "collab": "orthogonal",
        "track": track_name(name),
        "mode": "architect",
        "testable": True,
        "lifecycle_mode": worker_lifecycle("architect"),
    }


def _has_inflight_test(ws: Path, agent_id: str) -> bool:
    """True when ``test_runs`` records an active (queued or running) test owned by ``agent_id``."""
    if not agent_id:
        return False
    try:
        from ..services import test_runs
        for rec in test_runs._all_records(ws):
            if str(rec.get("agent_id") or "") == agent_id and rec.get("status") in ("queued", "running"):
                return True
    except Exception:
        return False
    return False


def _stop_seats(manager, ws: Path, names: list[str], *, preview: bool,
                force: bool = False, reason: str = "") -> list[dict[str, Any]]:
    store = manager._store(ws)
    workers = store.list_agents(limit=-1)
    clean_reason = str(reason or "").strip()
    out: list[dict[str, Any]] = []
    for raw in names:
        name = str(raw or "").strip()
        if not name:
            continue
        title, _, seat = name.rpartition("/")
        hits = [w for w in workers if seat_of(w) == (seat or name)
                and (not title or str(w["problem"]).lower() == title.lower())]
        if not hits:
            raise ValueError(f"Unknown seat {name!r}; name a seat as '<seat>' or '<title>/<seat>'")
        if not title and len({w["problem"] for w in hits}) > 1:
            raise ValueError(f"Seat {name!r} exists on several problems; name it as '<title>/<seat>'")
        for worker in hits:
            live = seat_is_live(worker)
            slot: dict[str, Any] = {
                "problem": worker["problem"],
                "seat": seat_of(worker),
                "agent_id": worker["agent_id"],
            }
            if not live:
                slot["state"] = "already_stopped"
            elif preview:
                slot["state"] = "planned"
            elif not force and worker.get("status") == "compacting":
                slot["state"] = "protected"
                slot["reason"] = "seat is compacting; wait for compaction to finish or pass force_stop=true with stop_reason"
            elif not force and _has_inflight_test(ws, worker["agent_id"]):
                slot["state"] = "protected"
                slot["reason"] = "seat has an in-flight test run; pass force_stop=true with stop_reason to override"
            else:
                slot["state"] = "stopped"
                manager.stop_agent(ws, worker["agent_id"])
                if force:
                    slot["forced"] = True
                    if clean_reason:
                        slot["stop_reason"] = clean_reason
                    body = (f"Force-stopped seat {seat_of(worker)} ({worker['agent_id']}): {clean_reason}"
                            if clean_reason else f"Force-stopped seat {seat_of(worker)} ({worker['agent_id']}).")
                    store.append_message(worker["agent_id"], "system", "lifecycle", body,
                                         problem=str(worker.get("problem") or ""))
            out.append(slot)
    return out


def _live_replacement(occupied: dict[tuple[str, str], dict[str, Any]], title: str,
                      existing: dict[str, Any] | None) -> dict[str, Any] | None:
    """The live ``replace-N`` seat that took over a stopped seat of ``title``, if any.

    ``replace`` stops every seat of a problem and opens one replacement seat. A later plain sprint
    start looked the old seat name up, found the stopped row and reported the problem blocked although
    its replacement was working, which invited a second ``replace`` that would restart it (4.3 run 2).
    """
    if not existing or seat_is_live(existing):
        return None
    live = [w for (problem, seat), w in occupied.items()
            if problem == title and seat.startswith("replace-") and seat_is_live(w)
            and str(w.get("created_at") or "") > str(existing.get("created_at") or "")]
    return max(live, key=lambda w: str(w.get("created_at") or ""), default=None)


def _bound_slot(repo: Path, track: str, base: str) -> dict:
    if not base:
        return {}
    planned = unused_base_track(repo, track, base)
    return {"base_sha": base, "branch": planned, "worktree": str(repo / ".worktrees" / planned)}


def _live_binding(agent: dict, requested: str) -> dict:
    # A running seat may already have advanced; report its registered checkout separately.
    if not requested:
        return {}
    return {"requested_base_sha": requested, "branch": agent.get("branch"),
            "worktree": agent.get("worktree")}


def _replace_seats(manager, ws: Path, titles: list[str], *, preview: bool, driver: str,
                   suspended: bool, bases: dict[str, str]) -> list[dict[str, Any]]:
    """Ask the live seats of each title to hand off, then start one orthogonal replacement seat.

    The replacement is idempotent per stagnation event: the bus message that records it has the event
    in its key, so replaying the same receipts never replaces a problem twice while the new seat lives.
    """
    store = manager._store(ws)
    workers = store.list_agents(limit=-1)
    meta = {p["title"].lower(): p for p in resolve_workspace_meta(ws)["problems"]}
    out: list[dict[str, Any]] = []
    for raw in titles:
        title = str(raw or "").strip()
        if not title:
            continue
        problem = meta.get(title.lower())
        if problem is None:
            raise ValueError(f"Unknown problem {title!r}")
        title = problem["title"]
        base = bases.get(title, "")
        repo = (ws / (problem.get("path") or title)).resolve()
        live = [w for w in workers if str(w["problem"]).lower() == title.lower()
                and seat_is_live(w)]
        # The replacement continues the harness of the seats it replaces; an explicit driver wins when
        # its CLI is ready here.
        drv = driver or get_active_driver_kind()
        if not _ready(manager, drv) and live:
            drv = str(live[0]["driver"] or drv)
        ready = _ready(manager, drv)
        trigger = str(store.latest_event_key(title, "stagnation") or "manual")
        key_base = f"seat-replace:{title.lower()}:{trigger}"
        key, retry, prior = key_base, 0, None
        while True:
            row = store.message_by_event(key)
            if row is None:
                break
            prior = store.get_agent(str(row.get("agent_id") or ""))
            if seat_is_live(prior):
                break
            prior = None
            retry += 1
            key = f"{key_base}:retry-{retry}"
        if prior is not None:
            out.append({"problem": title, "seat": seat_of(prior), "agent_id": prior["agent_id"],
                        "state": "existing", "handoff_to": [w["agent_id"] for w in live],
                        **_live_binding(prior, base)})
            continue
        resume_solo = not live and trigger == "manual"
        direction = "open" if resume_solo else orthogonal_direction({seat_of(w) or w.get("axis") for w in live})
        reason = ("The orchestrator requested a fresh seat." if trigger == "manual" else
                  "A stagnation event records six paid attempts without a threshold gain.")
        used = {seat_of(w) for w in workers if str(w["problem"]).lower() == title.lower()}
        round_no = 1
        while f"replace-{round_no}" in used:
            round_no += 1
        seat = f"replace-{round_no}"
        slot = {"problem": title, "seat": seat, "state": "planned" if preview else "blocked",
                "handoff_to": [w["agent_id"] for w in live], "direction": direction, "trigger": trigger,
                **_bound_slot(repo, track_name(seat), base)}
        if preview:
            out.append(slot)
            continue
        for worker in live:
            try:
                manager.send_message(ws, worker["agent_id"], HANDOFF_DIRECTIVE.format(direction=direction, reason=reason))
            except (KeyError, RuntimeError, OSError) as exc:
                slot.setdefault("warnings", []).append(f"{worker['agent_id']}: {exc}")
        if suspended or not ready:
            slot["reason"] = "driver suspended" if suspended else "Harness CLI, authentication or worker permission unavailable"
            out.append(slot)
            continue
        try:
            manager.run_dream(ws, title, reason="seat_replacement", trigger_meta={"dedup_key": key, "trigger": trigger})
            result = manager.spawn_agent(
                ws, driver=drv, problem=title, axis=seat, seat=seat, role_label="worker",
                task=seat_plan.TASKS["solo"] if resume_solo else REPLACE_TASK.format(title=title, direction=direction),
                track=track_name(seat), collab_mode="solo" if resume_solo else "orthogonal",
                **({"base_sha": base} if base else {}),
                handover=replace_handover(ws, title, [w["agent_id"] for w in live], reason),
                _sprint=True)
        except (OSError, ValueError, RuntimeError, SubprocessError) as exc:
            slot["reason"] = str(exc)
            out.append(slot)
            continue
        if result.get("blocked"):
            slot["reason"] = result.get("reason") or "driver suspended"
            out.append(slot)
            continue
        agent = result["agent"]
        if base:
            slot.update(branch=agent["branch"], worktree=agent["worktree"])
        store.append_message(agent["agent_id"], "system", "seat_replace",
                             json.dumps({"title": title, "seat": seat, "direction": direction,
                                         "trigger": trigger, "replaced": [w["agent_id"] for w in live]}),
                             problem=title, event_key=key)
        slot.update(state="blocked" if agent["status"] == "error" else
                    "existing" if result.get("reused") else "started", agent_id=agent["agent_id"])
        workers.append(agent)
        out.append(slot)
    return out


def start_sprint(manager, workspace: Path, *, driver: str = "", preview: bool = False,
                 enable_auto_submit: bool = False, mode: str = "solo",
                 problems: list | None = None, seats: int | None = None, role: str = "",
                 adjust: bool = False, stop: list | None = None, replace: list | None = None,
                 force_stop: bool = False, stop_reason: str = "") -> dict:
    ws = workspace.expanduser().resolve()
    mode = str(mode or "solo").strip().lower()
    if mode not in MODES:
        raise ValueError(f"Unknown sprint mode '{mode}'. Choose one of: {', '.join(MODES)}")
    role = str(role or "").strip().lower()
    if role in ("bench-author", "calibration"):
        role = "bench_calibrator"
    if role == "bench-reviewer":
        role = "bench_reviewer"
    if role not in ("", "worker", "knowledge", "scout", "architect", "bench_calibrator", "bench_reviewer"):
        raise ValueError("role must be worker, knowledge, scout, architect, bench_calibrator or bench_reviewer")
    if role == "scout" and not problems:
        raise ValueError("role=scout needs the problems to scout (the platform's scout request names them)")
    # 4.4 P34 / 5.1: seats use only the Harnesses the user ticked; without an explicit driver,
    # consult agents.role_models[role] first, then the orchestrator's own driver when ticked.
    explicit_driver = str(driver or "").strip().lower()
    if explicit_driver and availability.refusal(explicit_driver):
        raise ValueError(availability.refusal(explicit_driver))
    avail_list = availability.available()
    avail_set = set(avail_list)
    if explicit_driver:
        driver = explicit_driver
    else:
        if not avail_list:
            raise ValueError("No Harness is available: tick at least one in Settings > Drivers")
        resolved_drv, _ = resolve_role_target(
            role or "worker",
            suspended=manager.suspended_keys(ws) if hasattr(manager, "suspended_keys") else None,
            available_drivers=avail_set,
        )
        driver = resolved_drv if resolved_drv in avail_set else availability.choose(get_active_driver_kind())
    if not driver:
        raise ValueError("No Harness is available: tick at least one in Settings > Drivers")
    catalogue = resolve_workspace_meta(ws)["problems"]
    if not catalogue:
        raise ValueError("No problems discovered in the selected contest")
    specs = normalize_specs(problems, mode=mode, tracks=seats)
    if adjust and not specs:
        raise ValueError("adjust=true needs the problems whose seats should grow")
    # `stop`/`replace` alone change seats; they do not re-expand the contest behind the caller's back.
    seat_change_only = bool(stop or replace) and not adjust and not specs
    if not specs and not seat_change_only:
        # No selection is a whole-contest sprint; a knowledge seat on its own needs no problem.
        specs = ([{"title": "", "mode": mode, "seats": None, "role": "knowledge"}] if role == "knowledge"
                 else [{"title": p["title"], "mode": mode, "seats": seats, "role": role} for p in catalogue])
    rows, unbound = _select(catalogue, specs, mode, role)
    problem_count = len(rows)
    bases = {}
    for spec, problem in rows:
        if spec.get("base_sha"):
            repo = (ws / (problem.get("path") or problem["title"])).resolve()
            if repo == ws or not repo.is_relative_to(ws) or not (repo / ".git").exists():
                raise ValueError("An explicit baseline requires a registered problem repository")
            validate_base_commit(repo, spec["base_sha"])
            bases[problem["title"]] = spec["base_sha"]
    replacing = {str(title).strip().lower() for title in replace or []}
    # A baseline supplied for replace configures that replacement, not an additional solo launch.
    rows = [(spec, problem) for spec, problem in rows
            if not (spec.get("base_sha") and problem["title"].lower() in replacing)]
    ready = _ready(manager, driver)
    assignments: list[dict[str, Any]] = []
    stopped: list[dict[str, Any]] = []
    replaced: list[dict[str, Any]] = []
    # All write calls run on the daemon. A replay after a partial launch reuses live slots.
    with manager.sprint_lock:
        config = ConfigRepository.load()
        active_workspace = config.get("active_workspace")
        selected = bool(active_workspace and Path(active_workspace).expanduser().resolve() == ws)
        if enable_auto_submit and not selected and not (adjust or stop or replace):
            raise ValueError("Select this contest in Parhelion before enabling automatic submission")
        occupied = sprint_seats(manager._store(ws).list_agents(limit=-1))
        # An explicit sprint start is the administrator confirming the provider has recovered.
        suspended = manager.driver_suspended(ws, driver)
        if suspended and not preview:
            manager.clear_driver_suspension(ws, driver)
            suspended = False
        if stop:
            stopped = _stop_seats(manager, ws, [str(s) for s in stop], preview=preview,
                                  force=bool(force_stop), reason=str(stop_reason or ""))
            occupied = sprint_seats(manager._store(ws).list_agents(limit=-1))
        if replace:
            replaced = _replace_seats(manager, ws, [str(t) for t in replace], preview=preview,
                                      driver=driver, suspended=suspended, bases=bases)
            occupied = sprint_seats(manager._store(ws).list_agents(limit=-1))
        plans: list[tuple[dict[str, Any], dict[str, Any]]] = []
        for spec, problem in rows:
            if spec.get("role") == "scout":  # 4.4 P34: one read-only doc scout per problem and request
                plans.append((spec, {**scout_seat(ws, problem["title"], occupied), "problem": problem}))
                continue
            if spec.get("role") in ("bench_calibrator", "bench_reviewer"):
                plans.append((spec, {**calibrator_seat(problem["title"], occupied, role=spec["role"]), "problem": problem}))
                continue
            if spec.get("role") == "architect":  # 5.0 WP4: first-principles architect seat per problem
                plans.append((spec, {**architect_seat(problem["title"], occupied), "problem": problem}))
                continue
            for seat in expand_seats(spec["mode"], spec.get("seats")):
                if spec.get("role") == "knowledge":
                    seat = {"seat": "knowledge", "role": "knowledge", "task": seat_plan.TASKS["knowledge"],
                            "collab": "solo", "track": track_name("knowledge"), "mode": "knowledge"}
                plans.append((spec, {**seat, "problem": problem}))
        for _spec, plan in plans:
            title = plan["problem"]["title"]
            repo = (ws / (plan["problem"].get("path") or title)).resolve()
            seat = plan["seat"]
            lifecycle = worker_lifecycle(plan["role"], reviewer_sleep_wake=bool(
                config.get("always_on", {}).get("reviewer_sleep_wake", True)))
            slot = dict(problem=title, seat=seat, axis=seat, branch=plan["track"], role=plan["role"],
                        mode=plan["mode"], lifecycle_mode=lifecycle)
            assignments.append(slot)
            existing = occupied.get((title, seat))
            if existing:
                slot["lifecycle_mode"] = existing.get("lifecycle_mode", lifecycle)
            successor = _live_replacement(occupied, title, existing)
            base = bases.get(title, "")
            if base:
                live = successor or (existing if seat_is_live(existing) else None)
                slot.update(_live_binding(live, base) if live else _bound_slot(repo, plan["track"], base))
            if plan["role"] == "scout" and seat_is_live(existing):
                # A live scout takes the new question as a follow-up instead of a second seat.
                if not preview:
                    manager.send_message(ws, existing["agent_id"], plan["task"])
                slot.update(state="existing", agent_id=existing["agent_id"], asked=not preview)
            elif successor:
                slot.update(state="existing", agent_id=successor["agent_id"], live_seat=seat_of(successor),
                            replaces=existing["agent_id"])
            elif existing and not seat_is_live(existing):
                slot.update(state="blocked", agent_id=existing["agent_id"],
                            reason=existing.get("error") or "Worker explicitly stopped")
            elif existing:
                slot.update(state="existing", agent_id=existing["agent_id"])
            elif suspended:
                slot.update(state="blocked", reason="driver suspended")
            elif not ready:
                slot.update(state="blocked", reason="Harness CLI, authentication or worker permission unavailable")
            elif not repo.is_relative_to(ws) or not (repo / ".git").exists():
                slot.update(state="blocked", reason="Problem repository unavailable")
            elif preview:
                slot.update(state="planned")
            else:
                try:
                    seat_wt_mode = "readonly" if plan["role"] in READONLY_SEAT_ROLES else "isolated"
                    seat_drv = driver
                    seat_model = ""
                    if not explicit_driver:
                        cand_drv, cand_mod = resolve_role_target(
                            plan["role"],
                            suspended=manager.suspended_keys(ws) if hasattr(manager, "suspended_keys") else None,
                            available_drivers=avail_set,
                        )
                        if cand_drv in avail_set and _ready(manager, cand_drv):
                            seat_drv = cand_drv
                            seat_model = cand_mod or ""
                    result = manager.spawn_agent(ws, driver=seat_drv, model=seat_model, problem=title, axis=seat, seat=seat,
                        role_label=plan["role"], task=plan["task"], track=plan["track"],
                        worktree_mode=seat_wt_mode,
                        collab_mode=plan["collab"], _sprint=True, **({"base_sha": base} if base else {}))
                    if result.get("blocked"):
                        slot.update(state="blocked", reason=result.get("reason") or "driver suspended")
                        continue
                    agent = result["agent"]
                    slot["lifecycle_mode"] = agent.get("lifecycle_mode", lifecycle)
                    occupied[(title, seat)] = agent
                    if base:
                        slot.update(branch=agent["branch"], worktree=agent["worktree"])
                    slot.update(state="blocked" if agent["status"] == "error" else
                                "existing" if result.get("reused") else "started", agent_id=agent["agent_id"])
                except (OSError, ValueError, RuntimeError, SubprocessError) as exc:
                    slot.update(state="blocked", reason=str(exc))
        for spec in unbound:
            title = ""
            seat = "knowledge"
            slot = dict(problem=title, seat=seat, axis=seat, branch=track_name(seat), role="knowledge",
                        mode="knowledge")
            assignments.append(slot)
            existing = occupied.get((ws.name, seat))
            if seat_is_live(existing):
                slot.update(state="existing", agent_id=existing["agent_id"])
            elif suspended:
                slot.update(state="blocked", reason="driver suspended")
            elif not ready:
                slot.update(state="blocked", reason="Harness CLI, authentication or worker permission unavailable")
            elif preview:
                slot.update(state="planned")
            else:
                try:
                    result = manager.spawn_agent(ws, driver=driver, problem="", axis=seat, seat=seat,
                                                 role_label="knowledge", task=seat_plan.TASKS["knowledge"],
                                                 worktree_mode="readonly",
                                                 track=track_name(seat), collab_mode="solo", _sprint=True)
                    if result.get("blocked"):
                        slot.update(state="blocked", reason=result.get("reason") or "driver suspended")
                        continue
                    agent = result["agent"]
                    occupied[(ws.name, seat)] = agent
                    slot.update(state="blocked" if agent["status"] == "error" else
                                "existing" if result.get("reused") else "started", agent_id=agent["agent_id"])
                except (OSError, ValueError, RuntimeError, SubprocessError) as exc:
                    slot.update(state="blocked", reason=str(exc))
        if (enable_auto_submit and not preview and not (adjust or stop or replace)
                and any(s["state"] in ("existing", "started") for s in assignments)):
            config = ConfigRepository.load()
            if str(ws) != str(Path(config.get("active_workspace") or ".").expanduser().resolve()):
                raise ValueError("Active contest changed during startup; automatic submission was not enabled")
            config["scheduler"]["auto_consumer_enabled"] = True
            ConfigRepository.save(config)
    blocked = [s for s in assignments + replaced if s["state"] == "blocked"]
    return {"ok": not blocked, "driver": driver,
            "auto_submit_enabled": selected and bool(config["scheduler"]["auto_consumer_enabled"]),
            "preview": preview, "mode": mode, "adjust": adjust, "problems": problem_count,
            "assignments": assignments, "stopped": stopped, "replaced": replaced}


__all__ = ["DEVICE_HINT", "HANDOFF_DIRECTIVE", "MODES", "architect_seat", "calibrator_seat", "expand_seats",
           "scout_seat", "seat_plan", "seat_role", "sprint_seats", "start_sprint", "track_name"]


def seat_role(seat: str) -> str:
    return seat_plan.seat_role(seat)
