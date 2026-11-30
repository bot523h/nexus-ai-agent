"""Studio Workbench defensive-path tests (Wave 6 coverage closure).

These exercise the fail-closed branches that a happy-path suite never
reaches: canonical-JSON fallbacks, singular-matrix guards, degenerate
geometry input, and unavailable scientific engines.  Each case encodes a
property the workbench must hold under degradation — never a bare "line
touched" assertion.
"""

from __future__ import annotations

import hashlib
import math
import sys
from fractions import Fraction

import numpy as np
import pytest

from nexus_ai_agent.creative.studio_workbench import media_viewer_geometry as geometry
from nexus_ai_agent.creative.studio_workbench import workbench_orchestrator as orchestrator_mod
from nexus_ai_agent.creative.studio_workbench.media_viewer_geometry import (
    GamutStatus,
    ViewerViewportTransform,
    compute_vectorscope_cbcr,
    verify_cie1976_gamut_compliance,
)
from nexus_ai_agent.creative.studio_workbench.revision_comparator import (
    compute_visual_revision_delta,
)
from nexus_ai_agent.creative.studio_workbench.timeline_calculus import (
    CrossfadeLaw,
    RationalTime,
    RationalTimeline,
    RationalTimeSpan,
    TimelineClip,
    TrackKind,
)

DIGEST = hashlib.sha256(b"edge").hexdigest()


class _BrokenCanonicalJson:
    """Stands in for a missing/broken ``rfc8785`` module."""

    @staticmethod
    def dumps(payload: object) -> bytes:  # pragma: no cover - always raises
        raise RuntimeError("rfc8785 unavailable")


def _clip(
    clip_id: str,
    start: Fraction,
    duration: Fraction = Fraction(2),
    track: TrackKind = TrackKind.VIDEO,
) -> TimelineClip:
    return TimelineClip(
        clip_id=clip_id,
        asset_id=f"asset-{clip_id}",
        track_kind=track,
        source_span=RationalTimeSpan(
            RationalTime(Fraction(0), Fraction(24)),
            RationalTime(duration * 24, Fraction(24)),
        ),
        timeline_start=RationalTime(start * 24, Fraction(24)),
        audio_offset_j_l=RationalTime(Fraction(0), Fraction(24)),
        fade_in=RationalTime(Fraction(0), Fraction(24)),
        fade_out=RationalTime(Fraction(0), Fraction(24)),
        crossfade_law=CrossfadeLaw.LINEAR_AMPLITUDE,
        sha256_digest=DIGEST,
    )


class TestCanonicalJsonFallback:
    def test_timeline_digest_falls_back_to_stdlib_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "rfc8785", _BrokenCanonicalJson())
        timeline = RationalTimeline((_clip("c1", Fraction(0)),))
        # The fallback is still deterministic and 64 hex chars wide.
        assert timeline.digest() == timeline.digest()
        assert len(timeline.digest()) == 64

    def test_orchestrator_payload_hash_falls_back(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: pytest.TempPathFactory
    ) -> None:
        monkeypatch.setitem(sys.modules, "rfc8785", _BrokenCanonicalJson())
        payload = {"plan": "fallback"}
        first = orchestrator_mod.canonical_hash(payload)
        second = orchestrator_mod.canonical_hash(dict(payload))
        assert first == second
        assert len(first) == 64


class TestRationalTimeComparisonProtocol:
    def test_cross_type_comparison_returns_not_implemented(self) -> None:
        time = RationalTime(Fraction(1), Fraction(24))
        # Equality defers to identity (False) without raising ...
        assert (time == 1) is False
        assert (time != 1) is True
        # ... while ordering raises, because no total order exists.
        for probe in (
            lambda: time < 1,
            lambda: time <= 1,
            lambda: time > 1,
            lambda: time >= 1,
        ):
            with pytest.raises(TypeError):
                probe()

    def test_subtraction_with_foreign_type_raises(self) -> None:
        time = RationalTime(Fraction(1), Fraction(24))
        with pytest.raises(TypeError):
            time - 3  # type: ignore[operator]


class TestTimelineEdgeCases:
    def test_non_hex_digest_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            _clip("bad", Fraction(0)).__class__(
                clip_id="bad",
                asset_id="asset",
                track_kind=TrackKind.VIDEO,
                source_span=RationalTimeSpan(
                    RationalTime(Fraction(0), Fraction(24)),
                    RationalTime(Fraction(24), Fraction(24)),
                ),
                timeline_start=RationalTime(Fraction(0), Fraction(24)),
                audio_offset_j_l=RationalTime(Fraction(0), Fraction(24)),
                fade_in=RationalTime(Fraction(0), Fraction(24)),
                fade_out=RationalTime(Fraction(0), Fraction(24)),
                crossfade_law=CrossfadeLaw.LINEAR_AMPLITUDE,
                sha256_digest="z" * 64,
            )

    def test_ripple_insert_leaves_other_tracks_untouched(self) -> None:
        video = _clip("v1", Fraction(4), Fraction(2), TrackKind.VIDEO)
        audio = _clip("a1", Fraction(0), Fraction(1), TrackKind.AUDIO)
        timeline = RationalTimeline((audio, video))
        inserted = timeline.ripple_insert(_clip("v2", Fraction(0), Fraction(2), TrackKind.VIDEO))
        audio_after = next(clip for clip in inserted.clips if clip.clip_id == "a1")
        video_after = next(clip for clip in inserted.clips if clip.clip_id == "v1")
        assert audio_after.timeline_start == audio.timeline_start
        assert video_after.timeline_start.seconds == Fraction(6)

    def test_multi_track_total_duration_uses_longest_track(self) -> None:
        video = (
            _clip("v1", Fraction(0), Fraction(2), TrackKind.VIDEO),
            _clip("v2", Fraction(2), Fraction(2), TrackKind.VIDEO),
        )
        audio = (_clip("a1", Fraction(0), Fraction(6), TrackKind.AUDIO),)
        timeline = RationalTimeline(video + audio)
        report = timeline.verify_timeline_invariants()
        assert report.is_valid
        assert report.total_duration.seconds == Fraction(6)
        assert report.computed_duration == report.total_duration

    def test_shorter_later_track_does_not_shrink_the_total(self) -> None:
        clips = (
            _clip("v1", Fraction(0), Fraction(2), TrackKind.VIDEO),
            _clip("v2", Fraction(2), Fraction(2), TrackKind.VIDEO),
            _clip("a1", Fraction(0), Fraction(6), TrackKind.AUDIO),
            _clip("s1", Fraction(0), Fraction(1), TrackKind.SUBTITLE),
        )
        report = RationalTimeline(clips).verify_timeline_invariants()
        assert report.is_valid
        assert report.total_duration.seconds == Fraction(6)

    def test_overlap_is_reported_as_negative_gap(self) -> None:
        timeline = RationalTimeline(
            (_clip("c1", Fraction(0), Fraction(4)), _clip("c2", Fraction(2), Fraction(4)))
        )
        report = timeline.verify_timeline_invariants()
        assert not report.is_valid
        assert report.overlap_count >= 1
        assert any("overlap" in message for message in report.errors)


def _unit_frame(*, value: np.ndarray | None = None) -> np.ndarray:
    frame = np.zeros((2, 2, 3), dtype=np.float64)
    if value is not None:
        frame[0, 0] = value
    return frame


class TestScopesAndGamutDefensive:
    def test_kahan_mean_of_empty_array_is_zero(self) -> None:
        assert geometry._kahan_mean(np.array([])) == 0.0  # type: ignore[attr-defined]

    def test_vectorscope_wraps_negative_angle(self) -> None:
        frame = np.zeros((4, 4, 3), dtype=np.uint8)
        frame[:, :, 2] = 255  # pure blue: mean_cr below 0.5 -> negative atan2
        report = compute_vectorscope_cbcr(frame)
        assert 0.0 <= report.skin_tone_angle_deg < 360.0
        assert report.mean_cb > 0.5
        assert report.mean_cr < 0.5

    def test_degenerate_triangle_is_outside(self) -> None:
        degenerate = ((0.0, 0.0), (0.5, 0.5), (1.0, 1.0))
        assert geometry._barycentric_inside(0.2, 0.2, degenerate) is False  # type: ignore[attr-defined]

    def test_negative_denominator_counts_as_out_of_gamut(self) -> None:
        # HDR floats are never clipped: a strongly negative channel can drive
        # the chromaticity denominator negative, which is out of gamut by
        # construction rather than a divide-by-zero.
        frame = _unit_frame(value=np.array([0.0, -1.0, 1.0]))
        report = verify_cie1976_gamut_compliance(frame, "BT709")
        assert report.status is GamutStatus.OUT_OF_GAMUT
        assert report.out_of_gamut_pixels == 1

    def test_barycentric_outside_with_positive_denominator(self) -> None:
        # A wide-gamut color whose chromaticity lands outside the BT.709
        # triangle while the denominator stays positive: the barycentric
        # inclusion test — not the sign guard — must reject it.
        frame = _unit_frame(value=np.array([0.0, -0.05, 0.4]))
        report = verify_cie1976_gamut_compliance(frame, "BT709")
        assert report.status is GamutStatus.OUT_OF_GAMUT
        assert report.out_of_gamut_pixels == 1

    def test_condition_number_linear_algebra_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def explode(_matrix: np.ndarray) -> float:
            raise np.linalg.LinAlgError("synthetic")

        monkeypatch.setattr(np.linalg, "cond", explode)
        with pytest.raises(ValueError, match="singular"):
            ViewerViewportTransform.identity()

    def test_inverse_linear_algebra_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        transform = ViewerViewportTransform.identity()

        def explode(_matrix: np.ndarray) -> np.ndarray:
            raise np.linalg.LinAlgError("synthetic")

        monkeypatch.setattr(np.linalg, "inv", explode)
        with pytest.raises(ValueError, match="singular"):
            _ = transform.inverse

    def test_point_on_the_horizon_maps_to_infinity(self) -> None:
        keystone = ViewerViewportTransform.from_matrix(
            np.array([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 1e-3, 1.0]])
        )
        assert keystone.frame_to_canvas_coords(0.0, 10.0) == pytest.approx((0.0, 10.0 / 1.01))
        with pytest.raises(ValueError, match="infinity"):
            keystone.frame_to_canvas_coords(0.0, -1000.0)


class TestLazyWorkbenchExports:
    def test_lazy_attribute_resolves_through_the_package(self) -> None:
        import nexus_ai_agent.creative.studio_workbench as workbench_pkg

        assert workbench_pkg.RationalTimeline is RationalTimeline
        assert workbench_pkg.crossfade_gains is not None


class TestRevisionComparatorDefensive:
    def test_float_frames_are_clipped_to_unit_range(self) -> None:
        reference = np.full((2, 2, 3), 1.5, dtype=np.float64)
        candidate = np.zeros((2, 2, 3), dtype=np.float64)
        delta = compute_visual_revision_delta(reference, candidate)
        # The 1.5 reference is clipped to 1.0 before the PSNR, so the delta
        # reflects a full black-to-white step rather than an out-of-range image.
        assert delta.psnr_db == pytest.approx(0.0, abs=1e-6)
        assert math.isfinite(delta.ssim)

    def test_added_and_removed_clips_survive_timeline_comparison(self) -> None:
        from nexus_ai_agent.creative.studio_workbench.revision_comparator import (
            DiffOp,
            compare_timelines,
        )

        reference = RationalTimeline((_clip("keep", Fraction(0)), _clip("gone", Fraction(2))))
        candidate = RationalTimeline((_clip("keep", Fraction(0)), _clip("fresh", Fraction(2))))
        ops = compare_timelines(reference, candidate)
        ops_by_id = {op.clip_id: op.op for op in ops}
        assert ops_by_id["keep"] is DiffOp.UNCHANGED
        assert DiffOp.ADDED in ops_by_id.values()
        assert DiffOp.REMOVED in ops_by_id.values()

    def test_empty_sequence_alignment_on_either_side(self) -> None:
        from nexus_ai_agent.creative.studio_workbench.revision_comparator import (
            _myers_edit_script,
        )

        assert _myers_edit_script((), ("a",)) == ()
        assert _myers_edit_script(("a",), ()) == ()
