"""Read one workspace's scoring evidence and reconstruct live and historical problem ledgers."""
from __future__ import annotations

import dataclasses
import datetime
import json
import pathlib
import statistics
from typing import Any

from . import receipts
from .candidate_revision import resolve_sha
from .parhelion_paths import device_setting, load_problem_manifest
from .receipts import parse_timestamp as _parse_iso


# Difficulty weights (sum = 23, max contest total = 2300)
PROBLEM_DIFFICULTY: dict[str, int] = {
    "ConcatD": 3,
    "ConfusionTransposeD": 3,
    "CTCLossV2": 2,
    "LayerNormV3": 2,
    "MultilabelMarginLoss": 2,
    "PadV3Grad": 3,
    "PReluGradUpdate": 1,
    "QuantUpdateScatter": 2,
    "StridedSliceGrad": 3,
    "SyncBatchNormGatherStats": 2,
}

# Frozen public-case site-wide tbest (us) per problem (5 visible cases each)
PUBLIC_TBEST_FALLBACK: dict[str, list[float]] = {
    "ConcatD": [3.523333, 3.490000, 3.693333, 3.593333, 3.496667],
    "ConfusionTransposeD": [3.663333, 3.450000, 3.453333, 3.496667, 3.430000],
    "CTCLossV2": [4.920000, 4.603333, 4.543333, 5.400000, 5.313333],
    "LayerNormV3": [4.040000, 3.956667, 5.993333, 3.990000, 6.050000],
    "MultilabelMarginLoss": [4.270000, 4.230000, 4.463333, 4.496667, 4.866667],
    "PadV3Grad": [3.996667, 3.943500, 3.890167, 4.166667, 3.963333],
    "PReluGradUpdate": [3.783333, 3.750000, 3.760000, 3.713333, 3.726667],
    "QuantUpdateScatter": [3.740000, 3.970000, 4.200000, 3.836667, 4.260000],
    "StridedSliceGrad": [3.960000, 3.813333, 3.756667, 3.726667, 3.836667],
    "SyncBatchNormGatherStats": [3.936667, 3.890000, 3.916667, 3.933333, 3.980000],
}

# Site-wide rank-1 and rank-5 scores (measured in scoring-evidence/board-summary.json)
FRONTIER_FALLBACK: dict[str, tuple[float, float]] = {
    "ConcatD": (86.48, 73.29),
    "ConfusionTransposeD": (85.96, 77.16),
    "CTCLossV2": (80.44, 65.02),
    "LayerNormV3": (72.79, 66.55),
    "MultilabelMarginLoss": (65.55, 61.80),
    "PadV3Grad": (73.99, 57.17),
    "PReluGradUpdate": (84.68, 78.63),
    "QuantUpdateScatter": (90.11, 81.03),
    "StridedSliceGrad": (89.50, 69.68),
    "SyncBatchNormGatherStats": (92.19, 76.73),
}

# Verified closing-checklist fallback SHAs (used only if outcome history is absent)
VERIFIED_BEST_FALLBACK: dict[str, tuple[str, float]] = {
    "ConcatD": ("899a2dc6a824a519c73b0686c69ee9b9f916fb12", 52.87),
    "ConfusionTransposeD": ("fa81ef9b64c2e6abf66f0115f7c1be37b45dd3ce", 43.55),
    "CTCLossV2": ("0d5125cd90baa4e421abfa72a042a021a1eaba50", 52.85),
    "LayerNormV3": ("af0807c2c6001fdcfd870ebb05b8262864556033", 43.66),
    "MultilabelMarginLoss": ("59f80657c0fc0dcf1fbd1e735cf36b2c34651bb3", 56.64),
    "PadV3Grad": ("0fc367de124f4cd43c729b34437daa67a0bc2069", 30.38),
    "PReluGradUpdate": ("33363f0417074ae62c0a5705a6f48539958e5eae", 56.84),
    "QuantUpdateScatter": ("d5244737fa3a3232b4ca899faa1a121a1fba0f82", 49.04),
    "StridedSliceGrad": ("45eb08f088780645c7309a923029119ada0454e5", 48.96),
    "SyncBatchNormGatherStats": ("544439ed46c30a2252aa5769a4818352005dd4bb", 57.45),
}


@dataclasses.dataclass
class ProblemLedger:
    title: str
    difficulty: int
    board_status: str
    current_score: float
    weighted_current_score: float
    public_score: float
    hidden_score: float
    implied_hidden_r: float
    public_r_list: list[float]
    frontier_top1: float
    frontier_top5: float
    target_score: float
    recoverable_headroom: float
    theoretical_headroom: float
    active_board_sha: str | None
    active_judged_score: float | None
    active_judged_at: str | None
    decay_factor_gamma: float
    raw_historical_best_score: float
    contemporary_best_score: float
    historical_best_score: float
    historical_best_mean: float
    historical_best_sha: str | None
    true_restore_gain: float
    restore_gap: float

    @property
    def confirmed_board_zero(self) -> bool:
        return self.current_score == 0 and self.board_status not in ("board-unknown", "unranked", "no-submission", "")

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class ScoreState:
    """Share the same board, timing anchors and receipt ledger across scoring consumers."""

    def __init__(self, workspace: pathlib.Path) -> None:
        self.workspace = workspace.resolve()
        self.problems_meta = self._load_problems()
        self.public_tbest = self._load_public_tbest()
        self.frontier = self._load_frontier()
        self.outcomes = self._load_outcomes()
        self.snapshot = self._load_snapshot()

    def _load_problems(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        # Clean-agents-first workspaces carry the roster in opsb.workspace.json; the legacy
        # `<work-prefix>/problems.json` path is only the fallback. Reading a single hard-coded
        # path made every newly scraped contest fall back to the old 10-problem roster.
        for item in load_problem_manifest(self.workspace):
            title = str(item.get("title") or "")
            if not title:
                continue
            out[title] = dict(item)
            out[title].setdefault("difficulty", PROBLEM_DIFFICULTY.get(title, 2))
        # 4.3 P22: `results/<title>/.judge-rule.json` is the freshest statement of the board mode,
        # because the reconciler refreshes it whenever it reads a receipt. The scraped evidence and
        # the manifest are only fallbacks, so a `latest` contest no longer waits for a new crawl.
        snapshot_modes: dict[str, str] = {}
        for entry in sorted((self.workspace / "results").glob("*/.judge-rule.json")):
            try:
                mode = str(json.loads(entry.read_text(encoding="utf-8"))["ranking_submission_mode"]).strip().lower()
            except (OSError, ValueError, KeyError, TypeError):
                continue
            snapshot_modes[entry.parent.name] = mode
        ev_file = self.workspace / "results" / "scoring-evidence" / "problems-all.json"
        if ev_file.is_file():
            try:
                ev = json.loads(ev_file.read_text())
                items = ev.values() if isinstance(ev, dict) else ev
                for v in items:
                    if not isinstance(v, dict) or v.get("title") not in out:
                        continue
                    if v.get("difficulty"):
                        out[v["title"]]["difficulty"] = int(v["difficulty"])
                    # 4.2.1: "best" keeps a problem's best score on the board, "latest" shows the
                    # last submission; the gate reads this per problem.
                    if v.get("ranking_submission_mode") and v["title"] not in snapshot_modes:
                        out[v["title"]]["ranking_submission_mode"] = str(v["ranking_submission_mode"])
            except Exception:
                pass
        if not out:
            for title, diff in PROBLEM_DIFFICULTY.items():
                out[title] = {"title": title, "difficulty": diff, "path": f"{device_setting('work_prefix')}/{title}"}
        # The snapshot wins over both fallbacks; a workspace with no manifest still carries one.
        for title, mode in snapshot_modes.items():
            out.setdefault(title, {"title": title, "difficulty": PROBLEM_DIFFICULTY.get(title, 2)})
            out[title]["ranking_submission_mode"] = mode
        return out

    def _load_public_tbest(self) -> dict[str, list[float]]:
        tbest = {k: list(v) for k, v in PUBLIC_TBEST_FALLBACK.items()}
        snap2 = self.workspace / "results" / "scoring-evidence" / "ranking-snapshot-2.json"
        if snap2.is_file():
            try:
                data = json.loads(snap2.read_text()).get("problems", {})
                for title, pdata in data.items():
                    vals = list((pdata.get("tbest") or {}).values())
                    if len(vals) == 5:
                        tbest[title] = [float(x) for x in vals]
            except Exception:
                pass
        # Live 24h auto-refreshed tbest(t) overrides historical snapshot
        live_bt = self.workspace / "results" / "scoring-evidence" / "live-board-tbest.json"
        if live_bt.is_file():
            try:
                data = json.loads(live_bt.read_text()).get("problems", {})
                for title, pdata in data.items():
                    vals = pdata.get("tbest") or []
                    if len(vals) == 5 and all(float(x) > 0 for x in vals):
                        tbest[title] = [float(x) for x in vals]
            except Exception:
                pass
        return tbest

    def _load_frontier(self) -> dict[str, tuple[float, float]]:
        front = dict(FRONTIER_FALLBACK)
        bsum = self.workspace / "results" / "scoring-evidence" / "board-summary.json"
        if bsum.is_file():
            try:
                boards = json.loads(bsum.read_text()).get("boards", {})
                for title, bdata in boards.items():
                    rows = bdata.get("rows") or []
                    if rows:
                        top1 = float(rows[0]["score"])
                        top5 = float(rows[min(4, len(rows) - 1)]["score"])
                        front[title] = (top1, top5)
            except Exception:
                pass
        # Live 24h auto-refreshed frontier Top1/Top5 overrides historical snapshot
        live_bt = self.workspace / "results" / "scoring-evidence" / "live-board-tbest.json"
        if live_bt.is_file():
            try:
                data = json.loads(live_bt.read_text()).get("problems", {})
                for title, pdata in data.items():
                    t1 = pdata.get("frontier_top1")
                    t5 = pdata.get("frontier_top5")
                    if t1 is not None and t5 is not None and float(t1) > 0:
                        front[title] = (float(t1), float(t5))
            except Exception:
                pass
        return front

    def _load_outcomes(self) -> list[dict[str, Any]]:
        def preference(row: dict[str, Any]) -> tuple[int, ...]:
            # Estimation prefers a non-sync row even when a terminal verdict has yet to arrive.
            return (
                int(row.get("status") not in ("sync_error", "rejected")),
                int(receipts.effective_source(row) != "judge-reconcile"),
                *receipts.score_rank(row),
            )

        records = receipts.canonical(receipts.read_rows(receipts.ledger_path(self.workspace)), preference=preference)
        for row in records:
            sha = row.get("sha")
            row["canonical_sha"] = resolve_sha(self.workspace, row.get("title", ""), sha) if sha else ""
        return records

    def _load_snapshot(self) -> dict[str, dict[str, Any]]:
        from opsb_core.services.board_refresh_service import current_board
        snap, matched, scope = current_board(self.workspace, self.problems_meta)
        self._board_scope = scope
        self._board_matched = bool(matched)
        return snap

    def _filtered_outcomes(self, title: str, as_of: datetime.datetime | None = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for r in self.outcomes:
            if r.get("title") != title:
                continue
            if as_of is not None:
                ts = receipts.receipt_timestamp(r)
                if ts is None or ts >= as_of:
                    continue
            rows.append(r)
        return rows

    def _match_active_submission(
        self,
        title: str,
        rows: list[dict[str, Any]],
        as_of: datetime.datetime | None,
        current_score: float,
    ) -> tuple[str | None, float | None, datetime.datetime | None]:
        """Match live board row (`submission_id` / `submission_time`) to `(active_sha, S_judged, t_active)`."""
        live_rows = [
            r for r in rows
            if str(r.get("status", "")) not in ("rejected", "skipped", "duplicate")
        ]
        if as_of is not None:
            if not live_rows:
                return None, None, None
            last = live_rows[-1]
            csha = last.get("canonical_sha") or last.get("sha")
            sc = float(last["score"]) if isinstance(last.get("score"), (int, float)) and last.get("status") == "Pass" else None
            ts = receipts.receipt_timestamp(last)
            return csha, sc, ts

        snap_row = self.snapshot.get(title) or {}
        snap_id = snap_row.get("submission_id")
        snap_ts = _parse_iso(snap_row.get("submission_time"))

        # 1. Exact ID or timestamp match (<60s) against submit-queue-outcome.jsonl
        best_match: dict[str, Any] | None = None
        best_dt = 60.0
        for r in live_rows:
            if snap_id is not None and str(r.get("submission_id", "")) == str(snap_id):
                best_match = r
                break
            if snap_ts is not None and r.get("status") == "Pass":
                rts = _parse_iso(r.get("submitted_at") or r.get("finished_at"))
                if rts is not None:
                    dt = abs((rts - snap_ts).total_seconds())
                    if dt <= best_dt:
                        best_dt = dt
                        best_match = r

        if best_match is not None:
            csha = best_match.get("canonical_sha") or best_match.get("sha")
            sc = float(best_match["score"]) if isinstance(best_match.get("score"), (int, float)) else None
            ts = _parse_iso(best_match.get("submitted_at") or best_match.get("finished_at")) or snap_ts
            return csha, sc, ts

        # 2. Check results/<Title>/submissions.json if numeric ID matches
        sub_json = self.workspace / "results" / title / "submissions.json"
        if snap_id is not None and sub_json.is_file():
            try:
                for srec in json.loads(sub_json.read_text()):
                    if (srec.get("ID") == snap_id or srec.get("_id") == snap_id) and srec.get("validated_commit"):
                        csha = str(srec["validated_commit"]).lower()
                        ts = _parse_iso(srec.get("create_time")) or snap_ts
                        # Check if outcome has a matching SHA score
                        sha_sc = next(
                            (
                                float(r["score"])
                                for r in reversed(live_rows)
                                if (r.get("canonical_sha") or r.get("sha")) == csha
                                and r.get("status") == "Pass"
                                and isinstance(r.get("score"), (int, float))
                            ),
                            current_score if current_score > 0 else None,
                        )
                        return csha, sha_sc, ts
            except Exception:
                pass

        if snap_id or "listed" in snap_row:
            return None, None, snap_ts
        # 3. Fallback to latest Pass record in outcomes for legacy snapshots
        pass_rows = [
            r for r in live_rows
            if r.get("status") == "Pass" and isinstance(r.get("score"), (int, float)) and r["score"] > 0
        ]
        if pass_rows:
            last_p = pass_rows[-1]
            csha = last_p.get("canonical_sha") or last_p.get("sha")
            sc = float(last_p["score"])
            ts = _parse_iso(last_p.get("submitted_at") or last_p.get("finished_at")) or snap_ts
            return csha, sc, ts

        return None, None, snap_ts

    @staticmethod
    def discount_draw_to_contemporary(
        raw_score: float,
        cand_ts: datetime.datetime | None,
        gamma_p: float,
        anchor_ts: datetime.datetime | None,
    ) -> float:
        """Use the shared score conversion while retaining the estimator method."""
        return receipts.discount_draw_to_contemporary(raw_score, cand_ts, gamma_p, anchor_ts)

    def discount_historical_score(
        self,
        title: str,
        raw_score: float,
        cand_ts: datetime.datetime | None,
        as_of: datetime.datetime | None = None,
    ) -> float:
        """Public helper (used by CircuitBreaker) to discount any historical score to `as_of`/now."""
        ledger = self.get_problem_ledger(title, as_of=as_of)
        ref_now = as_of or datetime.datetime.now(datetime.timezone.utc)
        anchor_ts = _parse_iso(ledger.active_judged_at) if ledger.current_score > 0 else ref_now
        if anchor_ts is None:
            anchor_ts = ref_now
        return round(
            self.discount_draw_to_contemporary(raw_score, cand_ts, ledger.decay_factor_gamma, anchor_ts),
            2,
        )

    def get_problem_ledger(
        self,
        title: str,
        as_of: datetime.datetime | None = None,
        override_board_score: float | None = None,
        override_board_status: str | None = None,
    ) -> ProblemLedger:
        meta = self.problems_meta.get(title) or {}
        diff = int(meta.get("difficulty", PROBLEM_DIFFICULTY.get(title, 2)))
        board_mode = str(meta.get("board_mode") or meta.get("ranking_submission_mode") or "best").strip().lower()
        top1, top5 = self.frontier.get(title, (80.0, 65.0))
        rows = self._filtered_outcomes(title, as_of=as_of)
        ref_now = as_of or datetime.datetime.now(datetime.timezone.utc)

        # Collect historical passing (ts, score) draws grouped by canonical SHA
        draws_by_sha: dict[str, list[tuple[datetime.datetime | None, float]]] = {}
        replayed_score: float = 0.0
        replayed_status: str = "no-submission"
        replayed_best = None

        for r in rows:
            st = str(r.get("status", ""))
            if st in ("rejected", "skipped", "duplicate"):
                continue
            csha = r.get("canonical_sha") or r.get("sha")
            sc = receipts.official_score(r) or 0.0
            ts = receipts.receipt_timestamp(r)
            if st == "Pass" and sc > 0 and csha:
                draws_by_sha.setdefault(csha, []).append((ts, sc))
            if st == "Pass" and receipts.beat_board(r) is False:
                continue  # judged below the board: the replayed board keeps its entry
            if board_mode == "best":
                if replayed_status == "Pass" and (st != "Pass" or sc < replayed_score):
                    continue
                if st == "Pass" and sc > 0:
                    replayed_best = (csha, sc, ts)
            replayed_status = st
            replayed_score = sc if st == "Pass" else 0.0

        # Determine live vs replayed board score
        active_from_replay = None
        if override_board_score is not None:
            current_score = float(override_board_score)
            board_status = override_board_status or ("Pass" if current_score > 0 else "no-submission")
        elif as_of is not None:
            current_score = replayed_score
            board_status = replayed_status
            active_from_replay = replayed_best
        else:
            snap_row = self.snapshot.get(title) or {}
            board_status = str(snap_row.get("status") or "board-unknown")
            raw_sc = snap_row.get("score")
            if raw_sc is None and board_status != "unranked":
                board_status = "board-unknown"
            current_score = float(raw_sc) if isinstance(raw_sc, (int, float)) and board_status == "Pass" else 0.0
            # Legacy unscoped snapshots may record the last failed receipt on a best board.
            legacy_row = not getattr(self, "_board_scope", None) and "listed" not in snap_row
            if (board_mode == "best" and current_score == 0.0 and replayed_score > 0.0
                    and (not snap_row or legacy_row) and not getattr(self, "_board_matched", False)):
                current_score = replayed_score
                board_status = "Pass"
                active_from_replay = replayed_best

        # Match active board submission and compute observed decay factor gamma_p
        active_sha, active_judged_sc, active_ts = active_from_replay or self._match_active_submission(
            title, rows, as_of=as_of, current_score=current_score
        )
        if current_score > 0.0 and active_judged_sc is not None and active_judged_sc > 0.0:
            gamma_p = round(max(0.5, min(1.0, current_score / active_judged_sc)), 4)
            anchor_ts = active_ts or ref_now
        else:
            gamma_p = 1.0
            anchor_ts = ref_now

        # Evaluate raw & contemporary-equivalent scores across all candidate SHAs
        best_sha: str | None = None
        raw_best_peak: float = 0.0
        best_contemp_peak: float = -1.0
        contemp_draws_map: dict[str, list[float]] = {}

        if draws_by_sha:
            for sha_k, sha_draws in draws_by_sha.items():
                raw_mx = max(s for _, s in sha_draws)
                if raw_mx > raw_best_peak:
                    raw_best_peak = raw_mx

                discounted = [
                    self.discount_draw_to_contemporary(s, t_k, gamma_p, anchor_ts)
                    for t_k, s in sha_draws
                ]
                contemp_draws_map[sha_k] = discounted
                sha_peak_c = max(discounted)
                if best_sha is None or sha_peak_c > best_contemp_peak + 1e-6 or (
                    abs(sha_peak_c - best_contemp_peak) <= 1e-6 and sha_k == active_sha
                ):
                    best_contemp_peak = sha_peak_c
                    best_sha = sha_k

        if best_sha is not None and best_sha in contemp_draws_map:
            # Identity Rule: if best_sha IS the active board SHA (in live mode), its contemporary
            # equivalent score is identically S_live(t_now) (true_restore_gain = 0.0).
            if as_of is None and override_board_score is None and best_sha == active_sha and current_score > 0.0:
                contemp_best_score = current_score
            else:
                contemp_best_score = float(statistics.median(contemp_draws_map[best_sha]))
        else:
            contemp_best_score = current_score if current_score > 0.0 else 0.0

        if best_sha is None and as_of is None and title in VERIFIED_BEST_FALLBACK:
            fb_sha, fb_sc = VERIFIED_BEST_FALLBACK[title]
            if (self.workspace / "results" / title / fb_sha / "result.json").is_file():
                best_sha = fb_sha
                raw_best_peak = max(raw_best_peak, fb_sc)
                if fb_sha == active_sha and current_score > 0.0:
                    contemp_best_score = current_score
                else:
                    contemp_best_score = round(fb_sc * gamma_p, 2)

        if current_score > raw_best_peak:
            raw_best_peak = current_score
        if current_score > contemp_best_score:
            contemp_best_score = current_score
            if active_sha:
                best_sha = active_sha

        contemp_best_score = round(contemp_best_score, 2)
        raw_best_peak = round(raw_best_peak, 2)
        true_restore_gain = (
            0.0
            if (best_sha is None or (best_sha == active_sha and current_score > 0.0))
            else round(max(0.0, contemp_best_score - current_score), 2)
        )

        # Decompose public vs hidden score
        pub_tbest = self.public_tbest.get(title, [4.0] * 5)
        snap_times = ((self.snapshot.get(title) or {}).get("public_times_us")
                      if as_of is None and active_from_replay is None else None)
        public_r_list: list[float] = []
        if current_score > 0 and isinstance(snap_times, list) and len(snap_times) == 5:
            for b_us, t_us in zip(pub_tbest, snap_times):
                r_i = min(1.0, float(b_us) / float(t_us)) if t_us and t_us > 0 else 0.0
                public_r_list.append(round(r_i, 4))
            public_score = round(2.0 * sum(public_r_list), 2)
            hidden_score = round(max(0.0, current_score - public_score), 2)
        elif current_score > 0:
            public_score = round(min(9.0, current_score * 0.13), 2)
            hidden_score = round(max(0.0, current_score - public_score), 2)
            public_r_list = [round(public_score / 10.0, 4)] * 5
        else:
            public_score = 0.0
            hidden_score = 0.0
            public_r_list = [0.0] * 5

        implied_hidden_r = round(hidden_score / 90.0, 4) if hidden_score > 0 else 0.0
        target_score = round(current_score + 20.0 if current_score >= 40.0 else 60.0, 1)

        effective_ceiling = max(top1, contemp_best_score, current_score)
        recoverable_headroom = round(max(0.0, effective_ceiling - current_score), 2)
        theoretical_headroom = round(max(0.0, 100.0 - current_score), 2)

        return ProblemLedger(
            title=title,
            difficulty=diff,
            board_status=board_status,
            current_score=round(current_score, 2),
            weighted_current_score=round(diff * current_score, 2),
            public_score=public_score,
            hidden_score=hidden_score,
            implied_hidden_r=implied_hidden_r,
            public_r_list=public_r_list,
            frontier_top1=top1,
            frontier_top5=top5,
            target_score=target_score,
            recoverable_headroom=recoverable_headroom,
            theoretical_headroom=theoretical_headroom,
            active_board_sha=active_sha,
            active_judged_score=round(active_judged_sc, 2) if active_judged_sc is not None else None,
            active_judged_at=active_ts.isoformat() if active_ts is not None else None,
            decay_factor_gamma=gamma_p,
            raw_historical_best_score=raw_best_peak,
            contemporary_best_score=contemp_best_score,
            historical_best_score=raw_best_peak,
            historical_best_mean=contemp_best_score,
            historical_best_sha=best_sha,
            true_restore_gain=true_restore_gain,
            restore_gap=true_restore_gain,
        )
