import json
from unittest.mock import Mock

import pytest

from opsb_core.services import board_refresh_service as board
from opsb_core.services import ranking_service as ranking


def test_workspace_rebind_rejects_other_boards(tmp_path, monkeypatch):
    manifest = tmp_path / "opsb.workspace.json"
    manifest.write_text(json.dumps({"contest_id": "chem", "contest_url": "https://judge.invalid/public/chem"}))
    cache = ranking._cache_path(tmp_path)
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"contest_id": "f" * 24, "team_name": "old team",
                                 "score": 1683.80, "rank": 3, "total": 801}))
    assert ranking.team_ranking(tmp_path, allow_fetch=False) is None
    get = Mock(side_effect=[{"_id": "g"}, [{"name": "chem", "_id": "e" * 24,
                                             "signup_status": {"team_name": "new team"}}],
                            [{"team": {"team_name": "new team"}, "score": 73}]])
    monkeypatch.setattr(ranking, "_get_json", get)
    result = ranking.team_ranking(tmp_path, force=True)
    assert (result["rank"], result["total"], result["score"]) == (1, 1, 73)
    assert get.call_args.args == ("/api/submissions/contest/" + "e" * 24 + "/stats",)
    get.side_effect = OSError("offline")
    assert ranking.team_ranking(tmp_path, force=True)["score"] == 73
    for target in ({"contest_id": "chem", "team_name": "different team"},
                   {"contest_id": "different-contest"},
                   {"contest_url": "https://judge.invalid/another-group/chem"}):
        manifest.write_text(json.dumps(target))
        assert ranking.team_ranking(tmp_path, force=True) is None


def test_late_result_does_not_overwrite_rebound_workspace(tmp_path, monkeypatch):
    manifest = tmp_path / "opsb.workspace.json"
    manifest.write_text(json.dumps({"contest_id": "a" * 24, "team_name": "one"}))
    def finish_after_switch(path):
        assert path.endswith("/" + "a" * 24 + "/stats")
        manifest.write_text(json.dumps({"contest_id": "b" * 24, "team_name": "two"}))
        return [{"team": {"team_name": "one"}, "score": 24}]
    monkeypatch.setattr(ranking, "_get_json", finish_after_switch)
    assert ranking.team_ranking(tmp_path) is None
    assert not ranking._cache_path(tmp_path).exists()


def test_team_scoped_board_drives_dashboard_and_restore_gate(tmp_path):
    from opsb_core.services.contest_service import build_problem_models, index_submission_history, resolve_workspace_meta
    from scheduler.estimator import ScoreEstimator

    scope = {"target": ["public", "chem", "", "captain", "user"], "team_id": "new", "team_name": "New"}
    problems = [{"title": t, "path": t, "slug": t, "repo_slug": t, "problem_id": t}
                for t in ("Absent", "Zero", "Other", "NoScore", "Ranked")]
    (tmp_path / "opsb.workspace.json").write_text(json.dumps({"contest_id": "chem", "problems": problems}))
    ev = tmp_path / "results/scoring-evidence"
    ev.mkdir(parents=True)
    (ev / "ranking-captain.json").write_text(json.dumps({"contest": ["public", "chem"], "account_id": "captain", "user_id": "user"}))
    (ev / "team-ranking.json").write_text(json.dumps({**scope, "contest_id": "a"*24}))
    (tmp_path / "results/score-snapshot.json").write_text(json.dumps({p["title"]: {"score": 70, "status": "Pass"} for p in problems}))
    (tmp_path / "results/submit-queue-outcome.jsonl").write_text("".join(json.dumps({
        "title": p["title"], "sha": "1"*40, "status": "Pass", "score": 25,
        "submission_id": p["title"], "submitted_at": "2026-11-25T08:00:00Z"})+"\n" for p in problems))
    rows = {"Absent": {"listed": False}, "Zero": {"listed": True, "our_score": 0},
            "Other": {"listed": True, "our_score": 50, "problem_id": "other"},
            "NoScore": {"listed": True, "our_score": None},
            "Ranked": {"listed": True, "our_score": 24, "board_submission_id": "Ranked"}}
    (ev / "live-board-tbest.json").write_text(json.dumps({"scope": scope, "problems": rows}))
    models, _ = build_problem_models(tmp_path, resolve_workspace_meta(tmp_path), index_submission_history(tmp_path), 1, 5)
    model = {p["title"]: p for p in models}
    estimator = ScoreEstimator(tmp_path)
    for t in rows:
        ledger = estimator.get_problem_ledger(t)
        assert ledger.confirmed_board_zero == model[t]["critical_restore"] == (t == "Zero")
        assert ledger.current_score == model[t]["current_score"]
    assert model["Absent"]["wspt_tag"] == "TEAM UNRANKED"
    assert model["Other"]["wspt_tag"] == model["NoScore"]["wspt_tag"] == "BOARD UNKNOWN"
    assert model["Ranked"]["board_score"] == 24 and model["Ranked"]["latest_score"] == 25


@pytest.mark.parametrize("cached_team,matches", [
    ({}, True),
    ({"team_id": "team"}, True),
    ({"team_name": "Team"}, True),
    ({"team_id": "other"}, False),
    ({"team_name": "Other"}, False),
    ({"team_id": "", "team_name": ""}, False),
])
def test_current_board_matches_incomplete_captain_team_only_without_conflict(tmp_path, cached_team, matches):
    (tmp_path / "opsb.workspace.json").write_text(json.dumps({"contest_id": "chem"}))
    cache = ranking._cache_path(tmp_path)
    cache.parent.mkdir(parents=True)
    captain = {"contest": ["public", "chem"], "account_id": "captain", "user_id": "user"}
    marker = cache.with_name("ranking-captain.json")
    marker.write_text(json.dumps(captain))
    target = ["public", "chem", "", "captain", "user"]
    cache.write_text(json.dumps({"target": target, **cached_team}))
    scope = {"target": target, "team_id": "team", "team_name": "Team"}
    rows = {"Op": {"listed": True, "our_score": 24}}
    board.live_board_path(tmp_path).write_text(json.dumps({"scope": scope, "problems": rows}))

    snapshot, live, _ = board.current_board(tmp_path, {"Op": {}})
    assert live == (rows if matches else {})
    assert snapshot.get("Op", {}).get("score") == (24 if matches else None)

    marker.write_text(json.dumps({**captain, "account_id": "other-captain"}))
    assert board.current_board(tmp_path, {"Op": {}})[:2] == ({}, {})


def test_captain_switch_and_registration_changes(tmp_path, monkeypatch):
    cid = "a" * 24
    (tmp_path / "opsb.workspace.json").write_text(json.dumps({"contest_id": cid, "team_name": "old"}))
    accounts = []
    for slot in ("one", "two"):
        session = tmp_path / slot
        session.write_text(json.dumps({"user_id": slot, "cookies": [{"name": "sid", "value": slot}]}))
        accounts.append({"id": slot, "logged_in": True, "enabled": False, "user_id": slot,
                         "session_file": str(session), "base_url": "https://example.test"})
    monkeypatch.setattr(ranking, "list_judge_accounts", lambda: accounts)
    monkeypatch.setattr(ranking, "refresh_async", Mock())
    teams = {"one": "old-id", "two": "new-id"}

    def fetch(base, cookie, path):
        if path == f"/api/contests/{cid}/registration":
            team_id = teams[cookie.removeprefix("sid=")]
            return {"application": {"team_name": "same", "team_id": team_id, "status": "active"} if team_id else None}
        assert path == f"/api/submissions/contest/{cid}/stats"
        return [{"team": {"_id": team_id, "team_name": "same"}, "score": score}
                for team_id, score in [("old-id", 70), ("new-id", 40)]]

    monkeypatch.setattr(ranking, "fetch_json_with_cookie", fetch)
    ranking.set_captain(tmp_path, "one")
    assert ranking.team_ranking(tmp_path, force=True)["rank"] == 1
    old_scope = board.board_scope(tmp_path)
    ranking.set_captain(tmp_path, "two")
    assert ranking.team_ranking(tmp_path, allow_fetch=False) is None
    assert ranking.team_ranking(tmp_path, force=True)["rank"] == 2
    assert board.board_scope(tmp_path) != old_scope
    teams["two"] = "old-id"
    assert ranking.team_ranking(tmp_path, force=True)["rank"] == 1
    teams["two"] = None
    assert ranking.team_ranking(tmp_path, force=True)["ranking_state"] == "no_team"
    accounts[1]["logged_in"] = False
    assert ranking.team_ranking(tmp_path, force=True)["ranking_state"] == "unavailable"


def test_latest_pass_only_uses_its_own_live_ranking():
    from opsb_core.services.contest_service import latest_score_evidence

    latest = {"status": "Pass", "submission_id": "new"}
    row = {"listed": True, "board_submission_id": "old", "our_score": 37.71}
    assert latest_score_evidence(latest, row) == (None, "other_submission_ranked")
    assert latest_score_evidence(latest, {}) == (None, "unpublished")
    assert latest_score_evidence(latest, {**row, "listed": False}) == (None, "unpublished")
    assert latest_score_evidence({**latest, "submission_id": None}, row) == (None, "unpublished")
    row["board_submission_id"] = "new"
    assert latest_score_evidence(latest, row) == (37.71, "matching_board")
    assert latest_score_evidence({**latest, "score": 38}, row) == (38, "submission")
    assert latest_score_evidence(latest, {**row, "our_score": 0}) == (0, "matching_board")
    assert latest_score_evidence(latest, {**row, "our_score": None}) == (None, "unpublished")


def test_history_preserves_distinct_receipts_and_missing_scores(tmp_path):
    from opsb_core.services.contest_service import index_submission_history

    ev = tmp_path / "results/scoring-evidence"
    ev.mkdir(parents=True)
    run = {"title": "Op", "sha": "1" * 40, "status": "Pass"}
    first, second = "2026-11-25T08:00:03Z", "2026-11-25T08:00:45Z"
    (ev / "my-score-table.json").write_text(json.dumps([
        {**run, "at": first, "score": 37.71, "submission_id": "old"},
        {**run, "at": second},  # Legacy record awaiting an official receipt.
    ]))
    journal = ev.parent / "submit-queue-outcome.jsonl"
    journal.write_text("\n".join(json.dumps({**run, "submitted_at": at, "submission_id": sid})
                                 for at, sid in [(first, "old"), (second, "new")]) + "\n")
    history = index_submission_history(tmp_path)
    assert [(h["submission_id"], h["score"]) for h in history["history_by_prob"]["Op"]] == [
        ("old", 37.71), ("new", None)]
    assert history["latest_sub_by_prob"]["Op"]["delta"] is None
    with journal.open("a") as handle:
        handle.write(json.dumps({**run, "submitted_at": second, "submission_id": "new", "score": 0}) + "\n")
    assert index_submission_history(tmp_path)["latest_sub_by_prob"]["Op"]["score"] == 0


def test_captain_ranking_falls_back_to_contest_signup_status_on_http_422(tmp_path, monkeypatch):
    import urllib.error

    cid = "6a9e2d04bf41025d60f21804"
    (tmp_path / "opsb.workspace.json").write_text(json.dumps({"contest_id": cid, "team_name": "old"}))
    accounts = []
    for slot in ("captain", "unsigned"):
        session = tmp_path / f"{slot}.json"
        session.write_text(json.dumps({"user_id": slot, "cookies": [{"name": "sid", "value": slot}]}))
        accounts.append({"id": slot, "logged_in": True, "enabled": True, "user_id": slot,
                         "session_file": str(session), "base_url": "https://example.test"})
    monkeypatch.setattr(ranking, "list_judge_accounts", lambda: accounts)
    monkeypatch.setattr(ranking, "refresh_async", Mock())

    def fetch(base, cookie, path):
        if path == f"/api/contests/{cid}/registration":
            raise urllib.error.HTTPError(base + path, 422, "Unprocessable Entity", {}, None)
        if path == f"/api/contests/{cid}":
            if cookie == "sid=captain":
                return {"_id": cid, "signup_status": {"signed_up": True, "team_name": "XJU第二少年团"}}
            return {"_id": cid, "signup_status": {"signed_up": False}}
        assert path == f"/api/submissions/contest/{cid}/stats"
        return [
            {"team": {"_id": "top-id", "team_name": "Leader"}, "score": 2005.03, "passCount": 10, "submissionCount": 100},
            {"team": {"_id": "xju-id", "team_name": "XJU第二少年团"}, "score": 1572.6, "passCount": 10, "submissionCount": 286},
        ]

    monkeypatch.setattr(ranking, "fetch_json_with_cookie", fetch)
    ranking.set_captain(tmp_path, "captain")
    res = ranking.team_ranking(tmp_path, force=True)
    assert (res["rank"], res["total"], res["team_name"], res["team_id"], res["score"]) == (
        2, 2, "XJU第二少年团", "xju-id", 1572.6,
    )
    ranking.set_captain(tmp_path, "unsigned")
    assert ranking.team_ranking(tmp_path, force=True)["ranking_state"] == "no_team"
