"""Unit tests for the exact rational timeline calculus (Wave 1)."""

from __future__ import annotations

import hashlib
from fractions import Fraction

import pytest

from nexus_ai_agent.creative.studio_workbench.timeline_calculus import (
    CrossfadeLaw,
    RationalTime,
    RationalTimeline,
    RationalTimeSpan,
    TimelineClip,
    TrackKind,
    crossfade_gains,
)


def _digest(seed: str) -> str:
    return hashlib.sha256(seed.encode()).hexdigest()


def _time(seconds: Fraction, rate: Fraction = Fraction(24)) -> RationalTime:
    return RationalTime(seconds * rate, rate)


def _clip(
    clip_id: str,
    start: Fraction = Fraction(0),
    duration: Fraction = Fraction(2),
    kind: TrackKind = TrackKind.VIDEO,
    offset: Fraction = Fraction(0),
    source_start: Fraction = Fraction(0),
) -> TimelineClip:
    return TimelineClip(
        clip_id=clip_id,
        asset_id=f"asset-{clip_id}",
        track_kind=kind,
        source_span=RationalTimeSpan(_time(source_start), _time(duration)),
        timeline_start=_time(start),
        audio_offset_j_l=_time(offset),
        fade_in=_time(Fraction(0)),
        fade_out=_time(Fraction(0)),
        crossfade_law=CrossfadeLaw.LINEAR_AMPLITUDE,
        sha256_digest=_digest(clip_id),
    )


class TestRationalTime:
    def test_seconds_and_frame_index(self) -> None:
        t = RationalTime(Fraction(48), Fraction(24))
        assert t.seconds == Fraction(2)
        assert t.is_frame_aligned(Fraction(24))
        assert t.to_frame_index(Fraction(24)) == 48

    def test_rejects_bool_and_float(self) -> None:
        with pytest.raises(TypeError):
            RationalTime(True, Fraction(24))  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            RationalTime(1.5, Fraction(24))  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            RationalTime(Fraction(1), 24.0)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            RationalTime("x", Fraction(24))  # type: ignore[arg-type]

    def test_rejects_non_positive_rate(self) -> None:
        with pytest.raises(ValueError):
            RationalTime(Fraction(1), Fraction(0))
        with pytest.raises(ValueError):
            RationalTime(Fraction(1), Fraction(-24))

    def test_accepts_int_and_converts(self) -> None:
        t = RationalTime(48, 24)
        assert t.value == Fraction(48)
        assert t.rate == Fraction(24)

    def test_unaligned_round_half_even(self) -> None:
        # 1.5 frames at 24fps -> 2 (even), 2.5 -> 2 (even), 3.5 -> 4 (even)
        assert RationalTime(Fraction(3, 2), Fraction(24)).to_frame_index(Fraction(24)) == 2
        assert RationalTime(Fraction(5, 2), Fraction(24)).to_frame_index(Fraction(24)) == 2
        assert RationalTime(Fraction(7, 2), Fraction(24)).to_frame_index(Fraction(24)) == 4
        # 1.25 frames -> 1, 1.75 -> 2
        assert RationalTime(Fraction(5, 4), Fraction(24)).to_frame_index(Fraction(24)) == 1
        assert RationalTime(Fraction(7, 4), Fraction(24)).to_frame_index(Fraction(24)) == 2
        assert not RationalTime(Fraction(1, 2), Fraction(24)).is_frame_aligned(Fraction(24))

    def test_rate_validation_in_frame_methods(self) -> None:
        t = RationalTime(Fraction(1), Fraction(24))
        with pytest.raises(TypeError):
            t.is_frame_aligned(24.0)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            t.to_frame_index(Fraction(0))
        with pytest.raises(TypeError):
            t.to_frame_index(True)  # type: ignore[arg-type]

    def test_exact_arithmetic_and_ordering(self) -> None:
        a = RationalTime(Fraction(1, 3), Fraction(1))
        b = RationalTime(Fraction(1, 6), Fraction(1))
        assert (a + b).seconds == Fraction(1, 2)
        assert (a - b).seconds == Fraction(1, 6)
        assert (-a).seconds == Fraction(-1, 3)
        assert a > b
        assert b < a
        assert a >= a
        assert a <= a
        assert a == RationalTime(Fraction(2, 6), Fraction(1))
        assert hash(a) == hash(RationalTime(Fraction(2, 6), Fraction(1)))
        assert a != b
        with pytest.raises(TypeError):
            _ = a + 1  # type: ignore[operator]
        with pytest.raises(TypeError):
            _ = a < 1  # type: ignore[operator]

    def test_common_rate_rescale(self) -> None:
        a = RationalTime(Fraction(1), Fraction(24))
        b = RationalTime(Fraction(1), Fraction(25))
        total = a + b
        assert total.seconds == Fraction(1, 24) + Fraction(1, 25)


class TestRationalTimeSpan:
    def test_end_overlaps_intersection(self) -> None:
        span = RationalTimeSpan(_time(Fraction(0)), _time(Fraction(4)))
        assert span.end.seconds == Fraction(4)
        other = RationalTimeSpan(_time(Fraction(2)), _time(Fraction(4)))
        assert span.overlaps(other)
        assert span.intersection(other) is not None
        assert span.intersection(other).duration.seconds == Fraction(2)
        disjoint = RationalTimeSpan(_time(Fraction(4)), _time(Fraction(2)))
        assert not span.overlaps(disjoint)
        assert span.intersection(disjoint) is None

    def test_validation(self) -> None:
        with pytest.raises(TypeError):
            RationalTimeSpan("x", _time(Fraction(1)))  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            RationalTimeSpan(_time(Fraction(0)), "x")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            RationalTimeSpan(RationalTime(Fraction(-1), Fraction(24)), _time(Fraction(1)))
        with pytest.raises(ValueError):
            RationalTimeSpan(_time(Fraction(0)), RationalTime(Fraction(0), Fraction(24)))
        with pytest.raises(TypeError):
            RationalTimeSpan(_time(Fraction(0)), _time(Fraction(1))).overlaps("x")  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            RationalTimeSpan(_time(Fraction(0)), _time(Fraction(1))).intersection("x")  # type: ignore[arg-type]


class TestCrossfade:
    def test_linear(self) -> None:
        assert crossfade_gains(CrossfadeLaw.LINEAR_AMPLITUDE, 0.0) == (1.0, 0.0)
        assert crossfade_gains(CrossfadeLaw.LINEAR_AMPLITUDE, 1.0) == (0.0, 1.0)
        assert crossfade_gains(CrossfadeLaw.LINEAR_AMPLITUDE, 0.5) == (0.5, 0.5)

    def test_equal_power_preserves_energy(self) -> None:
        for u in (0.0, 0.25, 0.5, 0.75, 1.0):
            g_out, g_in = crossfade_gains(CrossfadeLaw.EQUAL_POWER_CONSTANT_LOUDNESS, u)
            assert abs(g_out**2 + g_in**2 - 1.0) < 1e-12

    def test_validation(self) -> None:
        with pytest.raises(TypeError):
            crossfade_gains("linear", 0.5)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            crossfade_gains(CrossfadeLaw.LINEAR_AMPLITUDE, True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            crossfade_gains(CrossfadeLaw.LINEAR_AMPLITUDE, 1.5)
        with pytest.raises(ValueError):
            crossfade_gains(CrossfadeLaw.LINEAR_AMPLITUDE, -0.1)


class TestTimelineClip:
    def test_properties(self) -> None:
        clip = _clip("c1", start=Fraction(2), duration=Fraction(3), offset=Fraction(-1))
        assert clip.duration.seconds == Fraction(3)
        assert clip.timeline_end.seconds == Fraction(5)
        assert clip.audio_start.seconds == Fraction(1)

    def test_validation(self) -> None:
        base = _clip("c1")
        with pytest.raises(ValueError):
            TimelineClip(
                "",
                "a",
                TrackKind.VIDEO,
                base.source_span,
                base.timeline_start,
                base.audio_offset_j_l,
                base.fade_in,
                base.fade_out,
                CrossfadeLaw.LINEAR_AMPLITUDE,
                base.sha256_digest,
            )
        with pytest.raises(ValueError):
            TimelineClip(
                "c",
                "",
                TrackKind.VIDEO,
                base.source_span,
                base.timeline_start,
                base.audio_offset_j_l,
                base.fade_in,
                base.fade_out,
                CrossfadeLaw.LINEAR_AMPLITUDE,
                base.sha256_digest,
            )
        with pytest.raises(TypeError):
            TimelineClip(
                "c",
                "a",
                "video",
                base.source_span,
                base.timeline_start,
                base.audio_offset_j_l,
                base.fade_in,
                base.fade_out,
                CrossfadeLaw.LINEAR_AMPLITUDE,
                base.sha256_digest,
            )  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            TimelineClip(
                "c",
                "a",
                TrackKind.VIDEO,
                "x",
                base.timeline_start,
                base.audio_offset_j_l,
                base.fade_in,
                base.fade_out,
                CrossfadeLaw.LINEAR_AMPLITUDE,
                base.sha256_digest,
            )  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            TimelineClip(
                "c",
                "a",
                TrackKind.VIDEO,
                base.source_span,
                "x",
                base.audio_offset_j_l,
                base.fade_in,
                base.fade_out,
                CrossfadeLaw.LINEAR_AMPLITUDE,
                base.sha256_digest,
            )  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            TimelineClip(
                "c",
                "a",
                TrackKind.VIDEO,
                base.source_span,
                RationalTime(Fraction(-1), Fraction(24)),
                base.audio_offset_j_l,
                base.fade_in,
                base.fade_out,
                CrossfadeLaw.LINEAR_AMPLITUDE,
                base.sha256_digest,
            )
        with pytest.raises(TypeError):
            TimelineClip(
                "c",
                "a",
                TrackKind.VIDEO,
                base.source_span,
                base.timeline_start,
                "x",
                base.fade_in,
                base.fade_out,
                CrossfadeLaw.LINEAR_AMPLITUDE,
                base.sha256_digest,
            )  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            TimelineClip(
                "c",
                "a",
                TrackKind.VIDEO,
                base.source_span,
                base.timeline_start,
                base.audio_offset_j_l,
                "x",
                base.fade_out,
                CrossfadeLaw.LINEAR_AMPLITUDE,
                base.sha256_digest,
            )  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            TimelineClip(
                "c",
                "a",
                TrackKind.VIDEO,
                base.source_span,
                base.timeline_start,
                base.audio_offset_j_l,
                base.fade_in,
                "x",
                CrossfadeLaw.LINEAR_AMPLITUDE,
                base.sha256_digest,
            )  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            TimelineClip(
                "c",
                "a",
                TrackKind.VIDEO,
                base.source_span,
                base.timeline_start,
                base.audio_offset_j_l,
                RationalTime(Fraction(-1), Fraction(24)),
                base.fade_out,
                CrossfadeLaw.LINEAR_AMPLITUDE,
                base.sha256_digest,
            )
        with pytest.raises(ValueError):
            TimelineClip(
                "c",
                "a",
                TrackKind.VIDEO,
                base.source_span,
                base.timeline_start,
                base.audio_offset_j_l,
                base.fade_in,
                RationalTime(Fraction(-1), Fraction(24)),
                CrossfadeLaw.LINEAR_AMPLITUDE,
                base.sha256_digest,
            )
        with pytest.raises(TypeError):
            TimelineClip(
                "c",
                "a",
                TrackKind.VIDEO,
                base.source_span,
                base.timeline_start,
                base.audio_offset_j_l,
                base.fade_in,
                base.fade_out,
                "linear",
                base.sha256_digest,
            )  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            TimelineClip(
                "c",
                "a",
                TrackKind.VIDEO,
                base.source_span,
                base.timeline_start,
                base.audio_offset_j_l,
                base.fade_in,
                base.fade_out,
                CrossfadeLaw.LINEAR_AMPLITUDE,
                "short",
            )


class TestRationalTimeline:
    def test_empty_timeline(self) -> None:
        timeline = RationalTimeline()
        assert timeline.total_duration.seconds == Fraction(0)
        report = timeline.verify_timeline_invariants()
        assert report.is_valid
        assert report.overlap_count == 0
        assert len(report.digest) == 64

    def test_canonical_order_is_time_first(self) -> None:
        # Insertion order and identifier order both disagree with time order:
        # the canonical form must sort by (track, start, id) so that a later
        # ``clips`` read is deterministic regardless of construction order.
        timeline = RationalTimeline(
            (
                _clip("a-late", start=Fraction(4), duration=Fraction(2)),
                _clip("z-early", start=Fraction(0), duration=Fraction(2)),
            )
        )
        assert [clip.clip_id for clip in timeline.clips] == ["z-early", "a-late"]

    def test_duplicate_ids_rejected(self) -> None:
        with pytest.raises(ValueError):
            RationalTimeline((_clip("c1"), _clip("c1", start=Fraction(5))))

    def test_non_clip_rejected(self) -> None:
        with pytest.raises(TypeError):
            RationalTimeline(("x",))  # type: ignore[arg-type]

    def test_clips_on_track_validation(self) -> None:
        timeline = RationalTimeline((_clip("c1"),))
        with pytest.raises(TypeError):
            timeline.clips_on_track("video")  # type: ignore[arg-type]
        assert len(timeline.clips_on_track(TrackKind.VIDEO)) == 1
        assert len(timeline.clips_on_track(TrackKind.AUDIO)) == 0

    def test_ripple_insert_shifts_downstream(self) -> None:
        timeline = RationalTimeline(
            (
                _clip("c1", start=Fraction(0), duration=Fraction(2)),
                _clip("c2", start=Fraction(2), duration=Fraction(2)),
            )
        )
        updated = timeline.ripple_insert(_clip("c0", start=Fraction(0), duration=Fraction(1)))
        starts = {clip.clip_id: clip.timeline_start.seconds for clip in updated.clips}
        assert starts["c0"] == Fraction(0)
        assert starts["c1"] == Fraction(1)
        assert starts["c2"] == Fraction(3)
        # Original is unchanged (immutability).
        assert {clip.clip_id: clip.timeline_start.seconds for clip in timeline.clips}[
            "c1"
        ] == Fraction(0)

    def test_ripple_insert_duplicate_rejected(self) -> None:
        timeline = RationalTimeline((_clip("c1"),))
        with pytest.raises(ValueError):
            timeline.ripple_insert(_clip("c1", start=Fraction(5)))
        with pytest.raises(TypeError):
            timeline.ripple_insert("x")  # type: ignore[arg-type]

    def test_ripple_delete_closes_gap(self) -> None:
        timeline = RationalTimeline(
            (
                _clip("c1", start=Fraction(0), duration=Fraction(2)),
                _clip("c2", start=Fraction(2), duration=Fraction(2)),
                _clip("c3", start=Fraction(4), duration=Fraction(2)),
            )
        )
        updated = timeline.ripple_delete("c2")
        starts = {clip.clip_id: clip.timeline_start.seconds for clip in updated.clips}
        assert starts == {"c1": Fraction(0), "c3": Fraction(2)}
        with pytest.raises(ValueError):
            timeline.ripple_delete("missing")

    def test_roll_edit_preserves_total(self) -> None:
        timeline = RationalTimeline(
            (
                _clip("c1", start=Fraction(0), duration=Fraction(2)),
                _clip("c2", start=Fraction(2), duration=Fraction(2)),
            )
        )
        updated = timeline.roll_edit("c1", "c2", _time(Fraction(1)))
        by_id = {clip.clip_id: clip for clip in updated.clips}
        assert by_id["c1"].duration.seconds == Fraction(3)
        assert by_id["c2"].timeline_start.seconds == Fraction(3)
        assert by_id["c2"].duration.seconds == Fraction(1)
        assert updated.total_duration.seconds == timeline.total_duration.seconds

    def test_roll_edit_validation(self) -> None:
        timeline = RationalTimeline(
            (
                _clip("c1", start=Fraction(0), duration=Fraction(2)),
                _clip("c2", start=Fraction(2), duration=Fraction(2)),
            )
        )
        with pytest.raises(TypeError):
            timeline.roll_edit("c1", "c2", "x")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            timeline.roll_edit("c1", "missing", _time(Fraction(1)))
        with pytest.raises(ValueError):
            timeline.roll_edit("c1", "c2", _time(Fraction(5)))
        gapped = RationalTimeline(
            (
                _clip("c1", start=Fraction(0), duration=Fraction(2)),
                _clip("c2", start=Fraction(3), duration=Fraction(2)),
            )
        )
        with pytest.raises(ValueError):
            gapped.roll_edit("c1", "c2", _time(Fraction(1)))
        mixed = RationalTimeline(
            (
                _clip("c1", start=Fraction(0), duration=Fraction(2)),
                _clip("c2", start=Fraction(2), duration=Fraction(2), kind=TrackKind.AUDIO),
            )
        )
        with pytest.raises(ValueError):
            mixed.roll_edit("c1", "c2", _time(Fraction(1)))

    def test_roll_edit_that_empties_a_clip_is_refused(self) -> None:
        timeline = RationalTimeline(
            (
                _clip("c1", start=Fraction(0), duration=Fraction(2)),
                _clip("c2", start=Fraction(2), duration=Fraction(2)),
            )
        )
        with pytest.raises(ValueError):
            timeline.roll_edit("c1", "c2", _time(Fraction(2)))
        with pytest.raises(ValueError):
            timeline.roll_edit("c1", "c2", _time(Fraction(3)))

    def test_slip_edit(self) -> None:
        timeline = RationalTimeline(
            (_clip("c1", start=Fraction(0), duration=Fraction(2), source_start=Fraction(1)),)
        )
        updated = timeline.slip_edit("c1", _time(Fraction(1)), _time(Fraction(10)))
        clip = updated.clips[0]
        assert clip.source_span.start.seconds == Fraction(2)
        assert clip.timeline_start.seconds == Fraction(0)
        assert clip.duration.seconds == Fraction(2)

    def test_slip_edit_validation(self) -> None:
        timeline = RationalTimeline(
            (_clip("c1", start=Fraction(0), duration=Fraction(2), source_start=Fraction(1)),)
        )
        with pytest.raises(TypeError):
            timeline.slip_edit("c1", "x", _time(Fraction(10)))  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            timeline.slip_edit("c1", _time(Fraction(1)), "x")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            timeline.slip_edit("c1", _time(Fraction(-5)), _time(Fraction(10)))
        with pytest.raises(ValueError):
            timeline.slip_edit("c1", _time(Fraction(9)), _time(Fraction(10)))
        with pytest.raises(ValueError):
            timeline.slip_edit("missing", _time(Fraction(1)), _time(Fraction(10)))

    def test_slide_edit(self) -> None:
        timeline = RationalTimeline(
            (
                _clip("c1", start=Fraction(0), duration=Fraction(2)),
                _clip("c2", start=Fraction(2), duration=Fraction(2)),
                _clip("c3", start=Fraction(4), duration=Fraction(2)),
            )
        )
        updated = timeline.slide_edit("c2", _time(Fraction(1)))
        by_id = {clip.clip_id: clip for clip in updated.clips}
        assert by_id["c1"].duration.seconds == Fraction(3)
        assert by_id["c2"].timeline_start.seconds == Fraction(3)
        assert by_id["c3"].timeline_start.seconds == Fraction(5)
        assert by_id["c3"].duration.seconds == Fraction(1)
        assert updated.total_duration.seconds == timeline.total_duration.seconds

    def test_slide_edit_validation(self) -> None:
        timeline = RationalTimeline(
            (
                _clip("c1", start=Fraction(0), duration=Fraction(2)),
                _clip("c2", start=Fraction(2), duration=Fraction(2)),
            )
        )
        with pytest.raises(TypeError):
            timeline.slide_edit("c1", "x")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            timeline.slide_edit("c1", _time(Fraction(1)))
        with pytest.raises(ValueError):
            timeline.slide_edit("missing", _time(Fraction(1)))
        three = RationalTimeline(
            (
                _clip("c1", start=Fraction(0), duration=Fraction(2)),
                _clip("c2", start=Fraction(2), duration=Fraction(2)),
                _clip("c3", start=Fraction(4), duration=Fraction(2)),
            )
        )
        with pytest.raises(ValueError):
            three.slide_edit("c2", _time(Fraction(5)))
        gapped = RationalTimeline(
            (
                _clip("c1", start=Fraction(0), duration=Fraction(2)),
                _clip("c2", start=Fraction(3), duration=Fraction(2)),
                _clip("c3", start=Fraction(5), duration=Fraction(2)),
            )
        )
        with pytest.raises(ValueError):
            gapped.slide_edit("c2", _time(Fraction(1)))

    def test_verify_detects_overlap(self) -> None:
        timeline = RationalTimeline(
            (
                _clip("c1", start=Fraction(0), duration=Fraction(3)),
                _clip("c2", start=Fraction(1), duration=Fraction(2)),
            )
        )
        report = timeline.verify_timeline_invariants()
        assert report.overlap_count == 1
        assert not report.is_valid
        assert report.errors

    def test_verify_detects_j_l_violation(self) -> None:
        timeline = RationalTimeline(
            (_clip("c1", start=Fraction(0), duration=Fraction(2), offset=Fraction(5)),)
        )
        report = timeline.verify_timeline_invariants()
        assert report.j_l_cut_violations == ("c1",)
        assert not report.is_valid

    def test_digest_stable_and_sensitive(self) -> None:
        a = RationalTimeline((_clip("c1", start=Fraction(0), duration=Fraction(2)),))
        b = RationalTimeline((_clip("c1", start=Fraction(0), duration=Fraction(2)),))
        c = RationalTimeline((_clip("c1", start=Fraction(0), duration=Fraction(3)),))
        assert a.digest() == b.digest()
        assert a.digest() != c.digest()
