import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from opsb_core.memory import distiller

LOGISTICS = ("Integration awaits measured branch heads and Git objects. "
             "Only sprint-integrator is present locally and GitCode DNS lookup failed.")
PROBE = "8be82e6 probe: better (4.021x vs 3f33362)"


@pytest.mark.parametrize(("kind", "event"), [
    ("explicit_insight", {"type": "insight", "claim": LOGISTICS}),
    ("experiment", {"outcome": "better", "actual_outcome": {"level": "probe", "speedup": 4.021}, "claim": PROBE}),
    ("experiment", {"outcome": "better", "level": "probe", "speedup": 4.021}),
])
def test_bare_notes_and_probes_are_not_inflections(tmp_path, kind, event):
    assert distiller.detect_inflection(kind, event) is None
    assert distiller.distill_event(tmp_path, event, event_type=kind)["action"] == "NOOP"


@pytest.mark.parametrize("text", [LOGISTICS, PROBE, "receipt Pass score=50 gain=2"])
def test_deterministic_fallback_filters_already_queued_summaries(text):
    result = distiller.deterministic_distill({"claim": text}, {"trigger": "speedup_jump"})
    assert result["action"] == "NOOP" and result["reason"]


def test_probe_summary_recognizes_measurements_and_preserves_explanations():
    assert distiller._is_hollow_probe_text("8be82e6 standard: pass (12/12 passed, 3.42us)")
    assert not distiller._is_hollow_probe_text("8be82e6 smoke: better (cached row offsets)")


@pytest.mark.parametrize(("kind", "event"), [
    ("explicit_insight", {"type": "insight", "claim": LOGISTICS + " Reuse one UB tile across iterations."}),
    ("experiment", {"outcome": "better", "level": "probe", "speedup": 4.021, "claim": PROBE,
                    "approach": "Overlap DMA and vector reductions."}),
])
def test_mechanism_survives_summary_filter(tmp_path, kind, event):
    result = distiller.distill_event(tmp_path, event, event_type=kind, verify_evidence=False)
    assert result["action"] == "ADD"
    assert "UB tile" in result["crystal"]["thought_template"] or "Overlap DMA" in result["crystal"]["thought_template"]
