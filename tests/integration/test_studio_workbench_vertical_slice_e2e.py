"""End-to-end vertical slice: Project -> ... -> Decision (Wave 6).

Drives the full Stage 5 slice in process: storyboard delivery, rational
timeline compile, revision comparison, workbench orchestration with
idempotent replay, and counterfactual inference — asserting the sealed
artifacts agree at every stage.
"""

from __future__ import annotations

import dataclasses
import hashlib
from fractions import Fraction

import numpy as np

from nexus_ai_agent.creative.studio_workbench.revision_comparator import (
    DiffOp,
    compare_timelines,
    compute_audio_revision_delta,
    compute_visual_revision_delta,
)
from nexus_ai_agent.creative.studio_workbench.scientific_engine_bridge import ScientificEngineBridge
from nexus_ai_agent.creative.studio_workbench.storyboard_delivery_bridge import (
    StoryboardDeliveryBridge,
)
from nexus_ai_agent.creative.studio_workbench.timeline_calculus import (
    CrossfadeLaw,
    RationalTime,
    RationalTimeline,
    RationalTimeSpan,
    TimelineClip,
    TrackKind,
)
from nexus_ai_agent.creative.studio_workbench.workbench_orchestrator import WorkbenchOrchestrator
from nexus_ai_agent.memory.causal_graph import CausalDAG
from nexus_ai_agent.memory.counterfactual_engine import (
    CounterfactualEngine,
    CounterfactualVerdict,
    LinearGaussianSCM,
)


def _clip(clip_id: str, start: Fraction, duration: Fraction = Fraction(2)) -> TimelineClip:
    return TimelineClip(
        clip_id=clip_id,
        asset_id=f"asset-{clip_id}",
        track_kind=TrackKind.VIDEO,
        source_span=RationalTimeSpan(
            RationalTime(Fraction(0), Fraction(24)), RationalTime(duration * 24, Fraction(24))
        ),
        timeline_start=RationalTime(start * 24, Fraction(24)),
        audio_offset_j_l=RationalTime(Fraction(0), Fraction(24)),
        fade_in=RationalTime(Fraction(0), Fraction(24)),
        fade_out=RationalTime(Fraction(0), Fraction(24)),
        crossfade_law=CrossfadeLaw.LINEAR_AMPLITUDE,
        sha256_digest=hashlib.sha256(clip_id.encode()).hexdigest(),
    )


def test_vertical_slice_e2e(tmp_path) -> None:  # type: ignore[no-untyped-def]
    # 1. Storyboard delivery compiles and seals.
    delivery = StoryboardDeliveryBridge(b"e2e-storyboard-signing-key-01").deliver_storyboard(
        "proj-e2e", (("asset-a", Fraction(1)), ("asset-b", Fraction(1)))
    )
    assert delivery.is_valid
    assert delivery.clip_count == 2

    # 2. RationalTimeline compile + revision comparison.
    reference = RationalTimeline((_clip("c1", Fraction(0)), _clip("c2", Fraction(2))))
    candidate = RationalTimeline((_clip("c1", Fraction(0)), _clip("c2", Fraction(3))))
    ops = compare_timelines(reference, candidate)
    assert {op.clip_id: op.op for op in ops}["c2"] is DiffOp.MODIFIED_TIMING
    assert reference.verify_timeline_invariants().is_valid

    # 3. Workbench orchestration with idempotent replay.
    orchestrator = WorkbenchOrchestrator(tmp_path / "e2e.db")
    try:
        first = orchestrator.execute_vertical_slice(
            "proj-e2e", {"plan": "e2e"}, reference.clips, "e2e-key"
        )
        second = orchestrator.execute_vertical_slice(
            "proj-e2e", {"plan": "e2e"}, reference.clips, "e2e-key"
        )
        assert dataclasses.replace(second, idempotent_replay=False) == first
        assert second.idempotent_replay is True
        assert first.decision == "accept"
        assert first.timeline_digest == reference.digest()
    finally:
        orchestrator.close()

    # 4. Visual + audio revision deltas.
    frame = np.full((8, 8, 3), 128, dtype=np.uint8)
    visual = compute_visual_revision_delta(frame, frame.copy())
    assert visual.mse == 0.0
    audio = np.sin(np.linspace(0, 2 * np.pi, 480))
    audio_delta = compute_audio_revision_delta(audio, audio.copy(), 48000.0)
    assert audio_delta.lufs_delta == 0.0

    # 5. Scientific engine reachability.
    report = ScientificEngineBridge().diagnose()
    assert len(report.probes) == 5

    # 6. Counterfactual inference over the same project graph.
    dag = CausalDAG(("X", "Y"), (("X", "Y"),))
    scm = LinearGaussianSCM(
        nodes=("X", "Y"),
        coefficients={"X": {}, "Y": {"X": 2.0}},
        noise_variances={"X": 1.0, "Y": 1.0},
        topological_order=("X", "Y"),
    )
    result = CounterfactualEngine(scm, dag).infer_counterfactual(
        {"X": 1.0, "Y": 2.0}, {"X": 3.0}, "Y", 100
    )
    assert result.verdict is CounterfactualVerdict.ESTIMATED
