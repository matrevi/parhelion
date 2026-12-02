"""Submission modes, defaults, and configuration parsing shared by the gate and CLI."""
from __future__ import annotations

import dataclasses
from typing import Any

from .probes import OPENING_PROBES


DAILY_HARD_LIMIT = 50
MIN_SUBMIT_GAP_SEC = 190
DEFAULT_EXCLUDE_FORCED = True
SUBMIT_MODES = ("stats_gate", "reviewer_gate", "orchestrator_direct")


def parse_problem_budgets(options):
    budgets = {}
    for text in options or []:
        title, sep, raw = str(text).partition("=")
        if not sep or not title.strip() or not raw.strip().isdecimal():
            raise ValueError("Each problem budget must be <Op>=<nonnegative integer>")
        budgets[title.strip()] = int(raw)
    return budgets


@dataclasses.dataclass
class GateConfig:
    submit_mode: str = "stats_gate"
    problem_budgets: dict[str, int] = dataclasses.field(default_factory=dict)
    noise_floor_pts: float = 2.5
    # The board keeps each problem's best score, so a shot whose expected improvement
    # E[max(0, gain)] clears the floor is worth taking even when the point estimate does not.
    keep_best_board: bool = True
    min_prob_positive: float = 0.2
    # Floor of the displayed closing-restore count; it never gates, holds or ranks a candidate.
    min_closing_reserve: int = 2
    circuit_limit_shots: int = 6
    circuit_window_hours: float = 12.0
    rate_limit_gap_sec: int = MIN_SUBMIT_GAP_SEC
    daily_limit: int = DAILY_HARD_LIMIT
    q0_quantum_sec: int = 180
    aging_tau_sec: float = 600.0
    # Only judge-acknowledged attempts consume the opening window.
    probe_submissions_per_problem: int = OPENING_PROBES
    # 4.2.1 (docs/v4.3/research/antigravity/00-SUMMARY.md §4.1/4.3/4.4/4.9). Each switch restores the
    # 4.2.0 behaviour when flipped.
    # Read each problem's `ranking_submission_mode`; under `latest` the board shows the last submission,
    # so neither E[max(0, gain)] nor "must beat the historical best" applies.
    board_mode_from_rules: bool = True
    # A TLE arms the escape lock (4.2.0). No reproducer can clear a timing verdict, so it froze the problem.
    tle_arms_escape_lock: bool = False
    # An open breaker refuses (4.2.0). Advisory: approve at half priority and say why.
    circuit_blocks: bool = False
    # Noise floor from measured judge noise: clamp(sigma_hat, noise_floor_pts, 2 * noise_floor_pts).
    noise_floor_from_judge_sigma: bool = True
    # Below the floor but more likely to gain than lose: approve at low priority instead of holding.
    approve_low_gain_positive: bool = True
    low_gain_min_prob: float = 0.5
    # 5.6.0: minimum weighted expected gain (difficulty * delta_expected) required for
    # LOW_GAIN_POSITIVE approval. Zero preserves exact prior behavior for all weights.
    low_gain_min_weighted_delta: float = 0.0
    # 4.3 P23 submission intents (`intent=exploit|probe|restore`). Each switch on its own restores
    # the 4.2.1 behaviour: `submit_intents=false` judges every intent as exploit.
    submit_intents: bool = True
    # Opening exemption runs until the problem's first scored Pass, at most `opening_max_probes`
    # judged receipts (D1). Off: the 4.2.1 fixed `probe_submissions_per_problem` window.
    opening_until_first_score: bool = True
    opening_max_probes: int = 8
    # A probe is a trial, not a quota spend: `probe_per_window` probes per `probe_window_hours`.
    probe_per_window: int = 2
    probe_window_hours: float = 12.0
    probe_min_prob: float = 0.3
    # Forced and overridden receipts stay out of the estimator residuals and the per-case calibration
    # table (R5 §7). Off: they count again, as in 4.2.1.
    calibration_excludes_forced: bool = DEFAULT_EXCLUDE_FORCED
    # 4.3 P24 (docs/v4.3/P24-escape-health.md). Each switch restores the 4.2.1 behaviour when flipped.
    # A WA/RE whose reproducer variants pass on the bad SHA's own formal final runs releases the lock
    # for every other SHA (EXPLORE, half priority) and only keeps the bad SHA itself out.
    escape_unreproduced_releases: bool = True
    # Formal final runs that must pass every variant before the failure counts as unreproduced.
    unrepro_runs: int = 2
    # Suspend auto-release at this many unresolved online failures. Zero disables the cap.
    max_unrepro_streak: int = 2
    # S1 mechanical health: compile seconds, template instantiations, kernel object bytes, cold ratio.
    health_checks: bool = True
    # An approved candidate with health warnings ranks at this factor (hint only, never a hold).
    health_penalty: float = 0.8
    # Judge time risk holds an exploit submission; false reports it as a hint and lets it through.
    health_time_risk_holds: bool = True
    # 5.6.0: blocking static source pre-flight rules hold an exploit in S1; false reports as hint only.
    health_preflight_holds: bool = True
    # Share of the judge's time limit at which compile + predicted run counts as risky (00-PLAN D3).
    health_time_margin: float = 0.8
    # The judge compiles on its own machine; the device host's seconds are scaled by this factor.
    judge_compile_factor: float = 1.0
    # 4.3 P29 prediction tiers. `jitter_sigma_from_judge_noise` (on) replaces the estimator's
    # constant same-source jitter with the problem's measured judge noise; off restores 2.70.
    # `ranking_v2` (off) additionally puts a cross-generation change through the saturation
    # transform and the shrink fitted on the problem's receipts. Both move only the predicted gain
    # and the priority it feeds, never a hold reason.
    jitter_sigma_from_judge_noise: bool = True
    ranking_v2: bool = False
    # Weight approved queue entries by the remaining score gap to the top five.
    headroom_roi_weighting: bool = True

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def set_switch(self, text: str) -> tuple[str, Any]:
        """Apply one ``name=value`` gate switch (``opsb queue config --gate``); unknown names raise."""
        name, sep, raw = str(text).partition("=")
        name, raw = name.strip(), raw.strip().lower()
        kind = GATE_SWITCHES.get(name)
        if not sep or kind is None:
            raise ValueError(f"unknown gate switch {text!r}; use one of {', '.join(sorted(GATE_SWITCHES))}")
        if kind is bool:
            if raw not in ("1", "0", "true", "false", "on", "off", "yes", "no"):
                raise ValueError(f"{name} takes true or false, not {raw!r}")
            value: Any = raw in ("1", "true", "on", "yes")
        else:
            try:
                parsed = float(raw) if kind is float else int(float(raw))
            except ValueError:
                raise ValueError(f"{name} takes a {'number' if kind is float else 'whole number'}, not {raw!r}")
            low, high = GATE_SWITCH_BOUNDS.get(name, (0.0, 1.0) if kind is float else (0, None))
            value = kind(parsed)
            value = max(low, value) if low is not None else value
            value = min(high, value) if high is not None else value
        setattr(self, name, value)
        return name, value

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GateConfig:
        valid = {f.name for f in dataclasses.fields(cls)}
        filtered = {k: v for k, v in data.items() if k in valid and v is not None}
        return cls(**filtered)


# The gate switches `opsb queue config --gate name=value` may set.
GATE_SWITCHES: dict[str, type] = {
    "board_mode_from_rules": bool,
    "tle_arms_escape_lock": bool,
    "circuit_blocks": bool,
    "noise_floor_from_judge_sigma": bool,
    "approve_low_gain_positive": bool,
    "low_gain_min_prob": float,
    "low_gain_min_weighted_delta": float,
    "submit_intents": bool,
    "opening_until_first_score": bool,
    "opening_max_probes": int,
    "probe_per_window": int,
    "probe_window_hours": float,
    "probe_min_prob": float,
    "calibration_excludes_forced": bool,
    # 4.3 P24
    "escape_unreproduced_releases": bool,
    "unrepro_runs": int,
    "max_unrepro_streak": int,
    "health_checks": bool,
    "health_penalty": float,
    "health_time_risk_holds": bool,
    "health_preflight_holds": bool,
    "health_time_margin": float,
    "judge_compile_factor": float,
    # 4.3 P29
    "jitter_sigma_from_judge_noise": bool,
    "ranking_v2": bool,
    "headroom_roi_weighting": bool,
}

#: Clamp per switch; a float not listed here keeps the 4.2.1 ``[0, 1]`` clamp (a probability).
GATE_SWITCH_BOUNDS: dict[str, tuple[Any, Any]] = {
    "probe_window_hours": (0.0, 168.0),
    "opening_max_probes": (0, 64),
    "probe_per_window": (0, 64),
    # The judge compiles on its own machine, which may be slower than the device host.
    "judge_compile_factor": (0.1, 4.0),
    "unrepro_runs": (1, 16),
    "low_gain_min_weighted_delta": (0.0, 100.0),
}
