"""Unit tests for the orchestrator, delivery bridge, and engine bridge (Wave 3)."""

from __future__ import annotations

import dataclasses
import hashlib
from fractions import Fraction

import pytest

from nexus_ai_agent.creative.studio_workbench.scientific_engine_bridge import (
    ScientificEngineBridge,
    reachable_modules,
)
from nexus_ai_agent.creative.studio_workbench.storyboard_delivery_bridge import (
    DeliveryReport,
    StoryboardDeliveryBridge,
    storyboard_to_timeline,
)
from nexus_ai_agent.creative.studio_workbench.timeline_calculus import (
    CrossfadeLaw,
    RationalTime,
    RationalTimeSpan,
    TimelineClip,
    TrackKind,
)
from nexus_ai_agent.creative.studio_workbench.workbench_orchestrator import (
    IdempotencyConflictError,
    WorkbenchOrchestrator,
)


def _clip(
    clip_id: str, start: Fraction = Fraction(0), duration: Fraction = Fraction(2)
) -> TimelineClip:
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


class TestWorkbenchOrchestrator:
    def test_vertical_slice_accepts(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        orchestrator = WorkbenchOrchestrator(tmp_path / "ledger.db")
        try:
            report = orchestrator.execute_vertical_slice(
                "proj-1", {"steps": 3}, (_clip("c1"),), "key-1"
            )
            assert report.decision == "accept"
            assert report.is_valid
            assert report.steps == (
                "project",
                "plan",
                "revision_pin",
                "compile",
                "render_verify",
                "passport_seal",
                "decision",
            )
            assert len(report.revision_pin) == 64
        finally:
            orchestrator.close()

    def test_idempotent_replay(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        orchestrator = WorkbenchOrchestrator(tmp_path / "ledger.db")
        try:
            first = orchestrator.execute_vertical_slice("proj-1", {"a": 1}, (_clip("c1"),), "key-1")
            second = orchestrator.execute_vertical_slice(
                "proj-1", {"a": 1}, (_clip("c1"),), "key-1"
            )
            # A replay is byte-identical except for the replay marker itself.
            assert dataclasses.replace(second, idempotent_replay=False) == first
            assert second.idempotent_replay is True
            assert orchestrator.get_report("key-1") == first
            assert orchestrator.get_report("missing") is None
        finally:
            orchestrator.close()

    def test_idempotency_conflict(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        orchestrator = WorkbenchOrchestrator(tmp_path / "ledger.db")
        try:
            orchestrator.execute_vertical_slice("proj-1", {"a": 1}, (_clip("c1"),), "key-1")
            with pytest.raises(IdempotencyConflictError):
                orchestrator.execute_vertical_slice("proj-1", {"a": 2}, (_clip("c1"),), "key-1")
        finally:
            orchestrator.close()

    def test_validation(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        orchestrator = WorkbenchOrchestrator(tmp_path / "ledger.db")
        try:
            with pytest.raises(ValueError):
                orchestrator.execute_vertical_slice("", {}, (), "key")
            with pytest.raises(ValueError):
                orchestrator.execute_vertical_slice("p", {}, (), "")
            with pytest.raises(TypeError):
                orchestrator.execute_vertical_slice("p", "x", (), "key")  # type: ignore[arg-type]
        finally:
            orchestrator.close()

    def test_context_manager(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        with WorkbenchOrchestrator(tmp_path / "ledger.db") as orchestrator:
            report = orchestrator.execute_vertical_slice("p", {}, (_clip("c1"),), "k")
            assert report.decision == "accept"

    def test_reject_on_invalid_timeline(self, tmp_path) -> None:  # type: ignore[no-untyped-def]
        overlapping = (
            _clip("c1", start=Fraction(0), duration=Fraction(3)),
            _clip("c2", start=Fraction(1), duration=Fraction(2)),
        )
        orchestrator = WorkbenchOrchestrator(tmp_path / "ledger.db")
        try:
            report = orchestrator.execute_vertical_slice("p", {}, overlapping, "k")
            assert report.decision == "reject"
            assert not report.is_valid
        finally:
            orchestrator.close()


KEY = b"storyboard-delivery-signing-key-00000001"


class TestStoryboardDeliveryBridge:
    def test_deliver(self) -> None:
        bridge = StoryboardDeliveryBridge(KEY)
        report = bridge.deliver_storyboard(
            "proj-1", (("asset-a", Fraction(1)), ("asset-b", Fraction(2)))
        )
        assert report.clip_count == 2
        assert report.is_valid
        assert len(report.passport) == 64

    def test_empty_storyboard(self) -> None:
        bridge = StoryboardDeliveryBridge(KEY)
        report = bridge.deliver_storyboard("proj-1", ())
        assert report.clip_count == 0
        assert report.is_valid

    def test_validation(self) -> None:
        bridge = StoryboardDeliveryBridge(KEY)
        with pytest.raises(ValueError):
            bridge.deliver_storyboard("", (("a", Fraction(1)),))
        with pytest.raises(ValueError):
            storyboard_to_timeline((("", Fraction(1)),))
        with pytest.raises(TypeError):
            storyboard_to_timeline((("a", 1.5),))  # type: ignore[arg-type]
        # ``bool`` is an ``int`` subclass: True must not become a 1-second clip.
        with pytest.raises(TypeError):
            storyboard_to_timeline((("a", True),))  # type: ignore[arg-type]

    def test_receipt_is_signed_and_content_digests_are_bound(self) -> None:
        bridge = StoryboardDeliveryBridge(KEY)
        digest_a = hashlib.sha256(b"asset-a-bytes").hexdigest()
        digest_b = hashlib.sha256(b"asset-b-bytes").hexdigest()
        report = bridge.deliver_storyboard(
            "proj-1",
            (
                ("asset-a", Fraction(1), digest_a),
                ("asset-b", Fraction(1), digest_b),
            ),
        )
        assert report.asset_digests == (digest_a, digest_b)
        assert bridge.verify_receipt(report) is True
        tampered = DeliveryReport(
            project_id=report.project_id,
            clip_count=report.clip_count,
            timeline_digest=report.timeline_digest,
            is_valid=report.is_valid,
            passport=report.passport,
            signature=report.signature,
            asset_digests=(digest_b, digest_a),
        )
        assert bridge.verify_receipt(tampered) is False
        assert (
            StoryboardDeliveryBridge(b"another-delivery-key-00002").verify_receipt(report) is False
        )
        with pytest.raises(TypeError):
            bridge.verify_receipt("report")  # type: ignore[arg-type]

    def test_signing_key_is_required_and_length_checked(self) -> None:
        with pytest.raises(ValueError, match="signing_key is required"):
            StoryboardDeliveryBridge()
        with pytest.raises(ValueError, match="at least 16 bytes"):
            StoryboardDeliveryBridge(b"short")
        with pytest.raises(ValueError, match="must be bytes"):
            StoryboardDeliveryBridge("key")  # type: ignore[arg-type]

    def test_panel_digest_validation(self) -> None:
        with pytest.raises(ValueError, match="64 hex characters"):
            storyboard_to_timeline((("a", Fraction(1), "short"),))
        with pytest.raises(ValueError, match="64 hex characters"):
            storyboard_to_timeline((("a", Fraction(1), "z" * 64),))
        with pytest.raises(TypeError, match="storyboard panel must be"):
            storyboard_to_timeline((("a",),))  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="storyboard panel must be"):
            storyboard_to_timeline((("a", Fraction(1), "0" * 64, "extra"),))  # type: ignore[arg-type]

    def test_timeline_compiles(self) -> None:
        timeline = storyboard_to_timeline((("a", Fraction(1)), ("b", Fraction(1))))
        assert len(timeline.clips) == 2
        assert timeline.total_duration.seconds == Fraction(2)


class TestScientificEngineBridge:
    def test_reachable_modules(self) -> None:
        modules = reachable_modules()
        assert len(modules) == 5
        assert any("portrait_ops" in module for module in modules)
        assert any("scene_ops" in module for module in modules)
        assert any("cinema_kernels" in module for module in modules)
        assert any("ambisonics_binaural_fdn" in module for module in modules)
        assert any("studio_render_adapter" in module for module in modules)

    def test_diagnose_probes_all_engines(self) -> None:
        report = ScientificEngineBridge().diagnose()
        assert len(report.probes) == 5
        for probe in report.probes:
            assert probe.module
            assert isinstance(probe.available, bool)
            assert probe.detail

    def test_individual_probes(self) -> None:
        bridge = ScientificEngineBridge()
        assert bridge.check_portrait_ops().module.endswith("portrait_ops")
        assert bridge.check_scene_ops().module.endswith("scene_ops")
        assert bridge.check_cinema_kernels().module.endswith("cinema_kernels")
        assert bridge.check_ambisonics().module.endswith("ambisonics_binaural_fdn")
        assert bridge.check_atlas_adapter().module.endswith("studio_render_adapter")
