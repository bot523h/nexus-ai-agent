"""Unit tests for the revision comparator (Wave 3)."""

from __future__ import annotations

import hashlib
from fractions import Fraction

import numpy as np
import pytest

from nexus_ai_agent.creative.studio_workbench.revision_comparator import (
    DiffOp,
    compare_clip_sequences,
    compare_timelines,
    compute_audio_revision_delta,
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


class TestMyersDiff:
    def test_identical(self) -> None:
        ops = compare_clip_sequences(("a", "b"), ("a", "b"))
        assert [op.op for op in ops] == [DiffOp.UNCHANGED, DiffOp.UNCHANGED]

    def test_added_removed(self) -> None:
        ops = compare_clip_sequences(("a", "b", "c"), ("a", "c", "d"))
        by_id = {op.clip_id: op.op for op in ops}
        assert by_id["a"] is DiffOp.UNCHANGED
        assert by_id["b"] is DiffOp.REMOVED
        assert by_id["c"] is DiffOp.UNCHANGED
        assert by_id["d"] is DiffOp.ADDED

    def test_empty_sequences(self) -> None:
        assert compare_clip_sequences((), ()) == ()
        assert compare_clip_sequences(("a",), ())[0].op is DiffOp.REMOVED
        assert compare_clip_sequences((), ("a",))[0].op is DiffOp.ADDED

    def test_compare_timelines_modified_timing(self) -> None:
        ref = RationalTimeline((_clip("c1", Fraction(0)), _clip("c2", Fraction(2))))
        cand = RationalTimeline((_clip("c1", Fraction(0)), _clip("c2", Fraction(3))))
        ops = compare_timelines(ref, cand)
        by_id = {op.clip_id: op.op for op in ops}
        assert by_id["c1"] is DiffOp.UNCHANGED
        assert by_id["c2"] is DiffOp.MODIFIED_TIMING

    def test_compare_timelines_type_validation(self) -> None:
        with pytest.raises(TypeError):
            compare_timelines("x", RationalTimeline())  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            compare_timelines(RationalTimeline(), "x")  # type: ignore[arg-type]


class TestVisualDelta:
    def test_identical_frames(self) -> None:
        frame = np.full((4, 4, 3), 128, dtype=np.uint8)
        delta = compute_visual_revision_delta(frame, frame.copy())
        assert delta.mse == 0.0
        assert delta.psnr_db == float("inf")
        assert delta.ssim == pytest.approx(1.0)
        assert delta.mean_delta_e00 == pytest.approx(0.0)

    def test_different_frames(self) -> None:
        ref = np.zeros((4, 4, 3), dtype=np.uint8)
        cand = np.full((4, 4, 3), 255, dtype=np.uint8)
        delta = compute_visual_revision_delta(ref, cand)
        assert delta.mse > 0.0
        assert delta.psnr_db < float("inf")
        assert delta.mean_delta_e00 > 0.0

    def test_psnr_is_the_documented_ten_log10_form(self) -> None:
        # A half-scale step gives MSE = 0.25, i.e. PSNR = 10*log10(4) = 6.0206
        # dB.  20*log10 (an amplitude ratio) would report 12.04 dB instead.
        ref = np.ones((2, 2, 3), dtype=np.float64)
        cand = np.full((2, 2, 3), 0.5, dtype=np.float64)
        delta = compute_visual_revision_delta(ref, cand)
        assert delta.mse == pytest.approx(0.25)
        assert delta.psnr_db == pytest.approx(6.020599913279624, rel=1e-9)

    def test_validation(self) -> None:
        frame = np.zeros((4, 4, 3), dtype=np.uint8)
        with pytest.raises(TypeError):
            compute_visual_revision_delta("x", frame)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            compute_visual_revision_delta(np.zeros((4, 4), dtype=np.uint8), frame)
        with pytest.raises(ValueError):
            compute_visual_revision_delta(np.zeros((0, 0, 3), dtype=np.uint8), frame)
        with pytest.raises(ValueError):
            compute_visual_revision_delta(frame, np.zeros((2, 2, 3), dtype=np.uint8))
        bad = np.zeros((2, 2, 3), dtype=np.float64)
        bad[0, 0, 0] = float("inf")
        with pytest.raises(ValueError):
            compute_visual_revision_delta(bad, np.zeros((2, 2, 3), dtype=np.float64))


class TestAudioDelta:
    def test_identical_audio(self) -> None:
        audio = np.sin(np.linspace(0, 2 * np.pi, 480))
        delta = compute_audio_revision_delta(audio, audio.copy(), 48000.0)
        assert delta.lufs_delta == pytest.approx(0.0)
        assert delta.true_peak_delta == pytest.approx(0.0)
        assert delta.centroid_shift_hz == pytest.approx(0.0)

    def test_different_audio(self) -> None:
        ref = np.sin(np.linspace(0, 2 * np.pi, 480))
        cand = np.sin(np.linspace(0, 4 * np.pi, 480)) * 0.5
        delta = compute_audio_revision_delta(ref, cand, 48000.0)
        assert delta.lufs_delta != pytest.approx(0.0)

    def test_thousand_hertz_tone_centroid_is_one_kilohertz(self) -> None:
        sample_rate = 48000.0
        samples = np.arange(4800)
        tone = np.sin(2.0 * np.pi * 1000.0 * samples / sample_rate)
        delta = compute_audio_revision_delta(tone, tone.copy(), sample_rate)
        assert delta.ref_centroid_hz == pytest.approx(1000.0, abs=5.0)

    def test_silence(self) -> None:
        delta = compute_audio_revision_delta(np.zeros(100), np.zeros(100), 48000.0)
        assert delta.ref_centroid_hz == 0.0

    def test_validation(self) -> None:
        audio = np.zeros(100)
        with pytest.raises(ValueError):
            compute_audio_revision_delta(audio, audio, 0.0)
        with pytest.raises(ValueError):
            compute_audio_revision_delta(audio, audio, True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            compute_audio_revision_delta("x", audio, 48000.0)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            compute_audio_revision_delta(np.zeros(0), audio, 48000.0)
        bad = np.zeros(10)
        bad[0] = float("inf")
        with pytest.raises(ValueError):
            compute_audio_revision_delta(bad, audio, 48000.0)
