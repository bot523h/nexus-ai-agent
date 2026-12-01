"""Internal coverage for the Stage 5 remediation surface.

The audit added a real media pipeline, an ordered effect stack, a three-phase
execution protocol and a link-by-link passport verification.  Each of those has
fail-closed branches that a happy-path vertical slice never reaches (a FIFO
where a file should be, an 8-bit WAV, a stale ledger schema, a key file written
by a concurrent process, ...).  Those branches are exactly the ones that must
never be dead code: they are the difference between refusing a bad input and
silently rendering something else.  This module drives them directly.
"""

from __future__ import annotations

import dataclasses
import hashlib
import hmac
import io
import json
import os
import sqlite3
import wave
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from nexus_ai_agent.creative.studio_workbench.timeline_calculus import (
    CrossfadeLaw,
    RationalTime,
    RationalTimeSpan,
    TimelineClip,
    TrackKind,
)
from nexus_ai_agent.creative.studio_workbench.workbench_orchestrator import (
    MAX_AUDIO_SAMPLE_RATE,
    MAX_FRAMES,
    MAX_RENDER_BYTES,
    Actor,
    ArtifactIntegrityError,
    IdempotencyConflictError,
    IdempotencyInFlightError,
    MediaDecodeError,
    StaleReservationError,
    WorkbenchConfigurationError,
    WorkbenchOrchestrator,
    WorkbenchValidationError,
    _apply_effects,
    _audio_from_array,
    _box_blur,
    _canonical_clip_fingerprint,
    _canonical_sorted,
    _clip_audio_block,
    _clip_frame_stack,
    _decode_container,
    _decode_media_file,
    _effect_float,
    _effect_kind,
    _effect_radius,
    _image_from_array,
    _key_file_path,
    _law_curve,
    _load_or_create_key_file,
    _media_from_npy,
    _media_from_png,
    _media_from_pnm,
    _media_from_wav,
    _normalise_effects,
    _pnm_header,
    _read_media_bytes,
    _render_clip,
    _RenderClip,
    _resample_audio,
    _resample_video,
    _resolve_render_frames,
    _validate_render_budget,
    _wav_frame_count,
)

KEY = b"stage5-internal-coverage-signing-key-0001"
DIGEST = hashlib.sha256(b"clip").hexdigest()


def _clip(clip_id: str = "c1", *, duration: Fraction = Fraction(2)) -> TimelineClip:
    return TimelineClip(
        clip_id=clip_id,
        asset_id=f"asset-{clip_id}",
        track_kind=TrackKind.VIDEO,
        source_span=RationalTimeSpan(
            RationalTime(Fraction(0), Fraction(24)), RationalTime(duration * 24, Fraction(24))
        ),
        timeline_start=RationalTime(Fraction(0), Fraction(24)),
        audio_offset_j_l=RationalTime(Fraction(0), Fraction(24)),
        fade_in=RationalTime(Fraction(0), Fraction(24)),
        fade_out=RationalTime(Fraction(0), Fraction(24)),
        crossfade_law=CrossfadeLaw.LINEAR_AMPLITUDE,
        sha256_digest=DIGEST,
    )


def _wav_bytes(*, channels: int = 2, width: int = 2, rate: int = 48000, frames: int = 8) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(width)
        handle.setframerate(rate)
        handle.writeframes(b"\x00" * (frames * channels * width))
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# Canonical projection
# --------------------------------------------------------------------------- #
class TestCanonicalProjection:
    def test_metadata_order_cannot_change_the_fingerprint(self) -> None:
        @dataclasses.dataclass(frozen=True)
        class Tagged:
            clip_id: str
            metadata: Any

        first = _canonical_clip_fingerprint(Tagged("c1", ["b", "a", "c"]))
        second = _canonical_clip_fingerprint(Tagged("c1", ["c", "b", "a"]))
        assert first == second
        assert first["metadata"] == ["a", "b", "c"]
        # A mapping is already key-sorted by the canonical projection.
        assert _canonical_sorted({"b": 1, "a": 2}, "t") == {"a": 2, "b": 1}
        assert _canonical_sorted("scalar", "t") == "scalar"

    def test_effects_order_is_preserved(self) -> None:
        first = _canonical_clip_fingerprint(
            dataclasses.replace(_clip(), effects=("blur", "invert"))
        )
        second = _canonical_clip_fingerprint(
            dataclasses.replace(_clip(), effects=("invert", "blur"))
        )
        assert first["effects"] == ["blur", "invert"]
        assert second["effects"] == ["invert", "blur"]
        assert first != second


# --------------------------------------------------------------------------- #
# Resource bounds, driven directly
# --------------------------------------------------------------------------- #
class TestBoundsDirectly:
    def test_frames_follow_the_full_rational_duration(self) -> None:
        assert _resolve_render_frames({}, Fraction(2), Fraction(24)) == 48
        assert _resolve_render_frames({"frames": 60}, Fraction(2), Fraction(24)) == 60

    def test_a_zero_duration_timeline_is_refused(self) -> None:
        with pytest.raises(WorkbenchValidationError, match="zero duration"):
            _resolve_render_frames({}, Fraction(0), Fraction(24))

    def test_an_explicit_budget_above_the_cap_is_refused(self) -> None:
        with pytest.raises(WorkbenchValidationError, match="frame budget 2000"):
            _resolve_render_frames({"frames": 2000}, Fraction(1), Fraction(24))

    def test_a_required_budget_above_the_cap_is_refused(self) -> None:
        with pytest.raises(WorkbenchValidationError, match=f"frame budget {MAX_FRAMES + 120}"):
            _resolve_render_frames({}, Fraction(80), Fraction(24))

    def test_every_budget_dimension_is_bounded(self) -> None:
        with pytest.raises(WorkbenchValidationError, match="clip count 0"):
            _validate_render_budget(0, 8, 8, 10, 48000, Fraction(24))
        with pytest.raises(WorkbenchValidationError, match="frame count 0"):
            _validate_render_budget(1, 8, 8, 0, 48000, Fraction(24))
        with pytest.raises(WorkbenchValidationError, match="sample rate 4000"):
            _validate_render_budget(1, 8, 8, 10, 4000, Fraction(24))
        with pytest.raises(WorkbenchValidationError, match="sample rate 99999"):
            _validate_render_budget(1, 8, 8, 10, 99999, Fraction(24))
        # A legal request allocates nothing and raises nothing.
        _validate_render_budget(1, 8, 8, 10, 48000, Fraction(24))
        assert MAX_RENDER_BYTES > 0 and MAX_AUDIO_SAMPLE_RATE == 96_000


# --------------------------------------------------------------------------- #
# Effects
# --------------------------------------------------------------------------- #
class TestEffectsInternals:
    def test_effect_kind_accepts_the_three_spellings(self) -> None:
        assert _effect_kind("blur") == "blur"
        assert _effect_kind({"kind": "blur"}) == "blur"
        assert _effect_kind({"name": "blur"}) == "blur"
        assert _effect_kind({"type": "blur"}) == "blur"
        for bad in (5, {"kind": ""}, {}, {"kind": 7}):
            with pytest.raises(WorkbenchValidationError, match="must be a string or a mapping"):
                _effect_kind(bad)

    def test_effects_must_be_a_sequence(self) -> None:
        assert _normalise_effects(None) == ()
        for bad in ("blur", {"kind": "blur"}, 5):
            with pytest.raises(WorkbenchValidationError, match="sequence of effects"):
                _normalise_effects(bad)
        normalised = _normalise_effects(["blur", {"kind": "gain", "db": -3.0}])
        assert [dict(effect) for effect in normalised] == [
            {"kind": "blur"},
            {"kind": "gain", "db": -3.0},
        ]

    def test_effect_parameters_are_validated(self) -> None:
        assert _effect_float({}, ("db",), -1.5) == -1.5
        with pytest.raises(WorkbenchValidationError, match="must be a number"):
            _effect_float({"db": True}, ("db",), 0.0)
        with pytest.raises(WorkbenchValidationError, match="must be a number"):
            _effect_float({"db": "loud"}, ("db",), 0.0)
        with pytest.raises(WorkbenchValidationError, match="must be finite"):
            _effect_float({"db": float("inf")}, ("db",), 0.0)

    def test_blur_radius_is_bounded(self) -> None:
        assert _effect_radius({}) == 1
        assert _effect_radius({"sigma": 2}) == 2
        assert _effect_radius({"radius": 4}) == 4
        for bad in ({"radius": 0}, {"radius": 33}, {"radius": True}, {"radius": "3"}):
            with pytest.raises(WorkbenchValidationError, match="blur radius"):
                _effect_radius(bad)

    def test_box_blur_averages_and_preserves_shape(self) -> None:
        image = np.zeros((5, 5, 3), dtype=np.float64)
        image[:, :] = 0.5
        image[2, 2] = 1.0
        blurred = _box_blur(image, 1)
        assert blurred.shape == image.shape
        assert float(blurred[2, 2, 0]) < 1.0
        assert float(blurred[0, 0, 0]) == pytest.approx(0.5, abs=1e-12)
        # Edge replication: a constant image is unchanged by the blur.
        constant = np.full((3, 3), 0.25)
        assert float(_box_blur(constant, 2).mean()) == pytest.approx(0.25)

    def test_each_effect_is_applied_in_order(self) -> None:
        video = np.full((2, 3, 3), 0.05)
        audio = np.full((4, 2), 0.05)
        gained, gained_audio = _apply_effects(
            video, audio, _normalise_effects([{"kind": "gain", "db": 20.0}])
        )
        assert float(gained[0, 0, 0]) == pytest.approx(0.5)
        assert float(gained_audio[0, 0]) == pytest.approx(0.5)

        lifted, _ = _apply_effects(
            video, None, _normalise_effects([{"kind": "exposure", "stops": 1.0}])
        )
        assert float(lifted[0, 0, 0]) == pytest.approx(0.05 + 0.05)
        lifted_alias, _ = _apply_effects(
            video, None, _normalise_effects([{"kind": "luma_lift", "lift": -1.0}])
        )
        assert float(lifted_alias[0, 0, 0]) == pytest.approx(0.0)

        blurred, _ = _apply_effects(video, None, _normalise_effects([{"kind": "blur"}]))
        assert blurred.shape == video.shape

        desaturated, _ = _apply_effects(
            np.full((2, 2, 3), 0.5), None, _normalise_effects([{"kind": "chroma_scale"}])
        )
        assert float(desaturated.mean()) == pytest.approx(0.5)
        grey, _ = _apply_effects(
            np.full((2, 2, 3), 0.25),
            None,
            _normalise_effects([{"kind": "saturation", "factor": 0.0}]),
        )
        assert float(grey.max()) == pytest.approx(0.25)

        inverted, inverted_audio = _apply_effects(
            np.full((2, 2, 3), 0.75), np.full((2, 2), 0.5), _normalise_effects(["invert"])
        )
        assert float(inverted[0, 0, 0]) == pytest.approx(0.25)
        assert float(inverted_audio[0, 0]) == pytest.approx(-0.5)

        # Order matters: gain-then-invert is not invert-then-gain.
        forward, _ = _apply_effects(
            np.full((1, 1, 3), 0.2),
            None,
            _normalise_effects([{"kind": "gain", "db": 6.0}, "invert"]),
        )
        backward, _ = _apply_effects(
            np.full((1, 1, 3), 0.2),
            None,
            _normalise_effects(["invert", {"kind": "gain", "db": 6.0}]),
        )
        assert float(forward[0, 0, 0]) != pytest.approx(float(backward[0, 0, 0]))

    def test_an_unknown_effect_is_refused(self) -> None:
        with pytest.raises(WorkbenchValidationError, match="unknown effect 'sepia'"):
            _apply_effects(None, None, _normalise_effects(["sepia"]))

    def test_audio_only_and_video_only_stacks(self) -> None:
        _, audio = _apply_effects(None, np.full((2, 2), 0.5), _normalise_effects(["gain"]))
        assert audio is not None
        video, _ = _apply_effects(np.full((1, 1, 3), 0.5), None, _normalise_effects(["gain"]))
        assert video is not None

    def test_equal_power_law_is_a_quarter_sine(self) -> None:
        assert _law_curve("equal_power_constant_loudness", 0.5) == pytest.approx(
            float(np.sin(np.pi / 4))
        )
        assert _law_curve("linear_amplitude", 0.5) == 0.5
        assert _law_curve("linear_amplitude", -1.0) == 0.0
        assert _law_curve("linear_amplitude", 2.0) == 1.0


# --------------------------------------------------------------------------- #
# Media array decoding
# --------------------------------------------------------------------------- #
class TestImageAndAudioArrays:
    def test_grayscale_stack_and_alpha_are_normalised(self) -> None:
        assert _image_from_array(np.zeros((4, 5)), "grey").shape == (1, 4, 5, 3)
        assert _image_from_array(np.zeros((4, 5, 1)), "grey").shape == (1, 4, 5, 3)
        assert _image_from_array(np.zeros((4, 5, 3)), "colour").shape == (1, 4, 5, 3)
        assert _image_from_array(np.zeros((4, 5, 4)), "alpha").shape == (1, 4, 5, 3)
        assert _image_from_array(np.zeros((2, 4, 5, 3)), "stack").shape == (2, 4, 5, 3)
        # A single-channel 3-D array is one grey frame, not a one-pixel stack.
        assert _image_from_array(np.zeros((4, 5, 1)), "grey").shape == (1, 4, 5, 3)

    def test_integer_and_wide_float_arrays_are_scaled(self) -> None:
        assert (
            float(_image_from_array(np.full((2, 2, 3), 255, dtype=np.uint8), "u8")[0, 0, 0, 0])
            == 1.0
        )
        # A float image above 1.5 is an 8-bit image; it is scaled and clipped.
        assert float(_image_from_array(np.full((2, 2, 3), 510.0), "f")[0, 0, 0, 0]) == 1.0
        assert float(_image_from_array(np.full((2, 2, 3), -1.0), "f")[0, 0, 0, 0]) == 0.0

    def test_malformed_images_are_refused(self) -> None:
        with pytest.raises(MediaDecodeError, match="not an image"):
            _image_from_array(np.zeros((1, 2, 3, 4, 5)), "bad")
        with pytest.raises(MediaDecodeError, match="1, 3 or 4 channels"):
            _image_from_array(np.zeros((2, 2, 2, 2)), "bad")
        with pytest.raises(MediaDecodeError, match="empty image dimension"):
            _image_from_array(np.zeros((0, 2, 3)), "bad")

    def test_mono_audio_is_duplicated_and_ints_are_scaled(self) -> None:
        mono = _audio_from_array(np.zeros(5), "mono")
        assert mono.shape == (5, 2)
        ints = _audio_from_array(np.full((4, 2), 32767, dtype=np.int16), "ints")
        assert float(ints[0, 0]) == pytest.approx(32767 / 32768)

    def test_malformed_audio_is_refused(self) -> None:
        with pytest.raises(MediaDecodeError, match="not a mono or stereo"):
            _audio_from_array(np.zeros((4, 3)), "bad")
        with pytest.raises(MediaDecodeError, match="not a mono or stereo"):
            _audio_from_array(np.zeros((4, 2, 2)), "bad")
        with pytest.raises(MediaDecodeError, match="no audio samples"):
            _audio_from_array(np.zeros((0, 2)), "bad")


# --------------------------------------------------------------------------- #
# Media files
# --------------------------------------------------------------------------- #
class TestMediaFiles:
    def _write(self, path: Path, payload: bytes) -> Path:
        path.write_bytes(payload)
        return path

    def test_wav_widths_and_channel_counts(self) -> None:
        eight_bit = _media_from_wav(_wav_bytes(width=1, channels=1), "d1")
        assert eight_bit.audio is not None and eight_bit.audio.shape[1] == 2
        assert eight_bit.mode.endswith("REAL_MEDIA_FILE")
        thirty_two = _media_from_wav(_wav_bytes(width=4), "d2")
        assert thirty_two.audio is not None
        with pytest.raises(MediaDecodeError, match="channel count 3"):
            _media_from_wav(_wav_bytes(channels=3), "d3")
        with pytest.raises(MediaDecodeError, match="carries no samples"):
            _media_from_wav(_wav_bytes(frames=0), "d4")
        # sampwidth 3 is legal RIFF but not a width this pipeline decodes.
        with pytest.raises(MediaDecodeError, match="sample width 3"):
            _media_from_wav(_wav_bytes(width=3), "d5")
        with pytest.raises(MediaDecodeError, match="not decodable"):
            _media_from_wav(b"RIFF0000WAVEjunk", "d6")

    def test_pnm_grayscale_and_odd_maxval(self) -> None:
        grey = b"P5\n2 2\n255\n" + bytes([0, 64, 128, 255])
        asset = _media_from_pnm(grey, "d")
        assert asset.frames is not None and asset.frames.shape == (1, 2, 2, 3)
        scaled = b"P5\n1 1\n100\n" + bytes([100])
        assert float(_media_from_pnm(scaled, "d").frames[0, 0, 0, 0]) == pytest.approx(1.0)

    def test_pnm_header_failures(self) -> None:
        with pytest.raises(MediaDecodeError, match="truncated"):
            _pnm_header(b"P6\n")
        with pytest.raises(MediaDecodeError, match="not supported"):
            _pnm_header(b"P3\n1 1\n255\n")
        with pytest.raises(MediaDecodeError, match="non-integer"):
            _pnm_header(b"P6\nx 1\n255\n")
        with pytest.raises(MediaDecodeError, match="unsupported dimension"):
            _pnm_header(b"P6\n0 1\n255\n")
        with pytest.raises(MediaDecodeError, match="unsupported dimension"):
            _pnm_header(b"P6\n1 1\n256\n")
        with pytest.raises(MediaDecodeError, match="raster is truncated"):
            _media_from_pnm(b"P6\n2 2\n255\n\x00\x00", "d")

    def test_pnm_header_comments_are_skipped(self) -> None:
        payload = b"P5\n# a comment\n1 1\n255\n" + bytes([7])
        assert _media_from_pnm(payload, "d").frames is not None

    def test_npy_audio_and_video(self) -> None:
        audio_buffer = io.BytesIO()
        np.save(audio_buffer, np.zeros((10, 2), dtype=np.float32))
        audio = _media_from_npy(audio_buffer.getvalue(), "d")
        assert audio.frames is None and audio.audio is not None
        mono_buffer = io.BytesIO()
        np.save(mono_buffer, np.zeros(10, dtype=np.float32))
        assert _media_from_npy(mono_buffer.getvalue(), "d").audio is not None
        video_buffer = io.BytesIO()
        np.save(video_buffer, np.zeros((2, 4, 4, 3), dtype=np.uint8))
        assert _media_from_npy(video_buffer.getvalue(), "d").frames is not None
        with pytest.raises(MediaDecodeError, match="not decodable"):
            _media_from_npy(b"not an array", "d")

    def test_png_decoding(self) -> None:
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (3, 2), (10, 20, 30)).save(buffer, format="PNG")
        asset = _media_from_png(buffer.getvalue(), "d")
        assert asset.frames is not None and asset.frames.shape == (1, 2, 3, 3)
        with pytest.raises(MediaDecodeError, match="not decodable"):
            _media_from_png(b"not a png", "d")

    def test_decode_media_file_validates_the_path(self, tmp_path: Path) -> None:
        with pytest.raises(TypeError, match="pathlib.Path"):
            _decode_media_file(str(tmp_path / "x.wav"))  # type: ignore[arg-type]
        with pytest.raises(MediaDecodeError, match="does not exist"):
            _decode_media_file(tmp_path / "absent.wav")
        directory = tmp_path / "directory.wav"
        directory.mkdir()
        with pytest.raises(MediaDecodeError, match="not a regular file"):
            _decode_media_file(directory)
        target = self._write(tmp_path / "target.wav", _wav_bytes())
        link = tmp_path / "link.wav"
        link.symlink_to(target)
        with pytest.raises(MediaDecodeError, match="symlink"):
            _decode_media_file(link)
        with pytest.raises(MediaDecodeError, match="unsupported extension"):
            _decode_media_file(self._write(tmp_path / "clip.txt", b"text"))

    def test_container_round_trip_decodes_as_real_media(self, tmp_path: Path) -> None:
        from nexus_ai_agent.creative.studio_workbench.workbench_orchestrator import (
            _encode_container,
        )

        frames = np.zeros((2, 2, 2, 3), dtype=np.uint8)
        audio = np.zeros((4, 2), dtype=np.float64)
        blob = _encode_container(
            {
                "audio_sample_rate": "48000",
                "channels": 2,
                "frame_rate": "24",
                "frames": 2,
                "height": 2,
                "samples_per_channel": 4,
                "version": 1,
                "width": 2,
            },
            frames,
            audio,
        )
        header, decoded_frames, decoded_audio = _decode_container(blob)
        assert header["frames"] == 2
        assert decoded_frames.shape == (2, 2, 2, 3)
        assert decoded_audio.shape == (4, 2)
        path = self._write(tmp_path / "artifact.wbx", blob)
        asset = _decode_media_file(path)
        assert asset.mode.endswith("REAL_MEDIA_FILE")

    def test_a_fifo_is_not_a_media_file(self, tmp_path: Path) -> None:
        # Opening a FIFO for reading blocks until a writer appears, so the
        # regular-file check must happen on ``lstat`` before any open.
        fifo = tmp_path / "pipe.wav"
        os.mkfifo(fifo)
        with pytest.raises(MediaDecodeError, match="not a regular file"):
            _decode_media_file(fifo)

    def test_an_oversized_media_file_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        payload = self._write(tmp_path / "big.wav", _wav_bytes())
        monkeypatch.setattr(
            "nexus_ai_agent.creative.studio_workbench.workbench_orchestrator.MAX_MEDIA_BYTES", 4
        )
        with pytest.raises(WorkbenchValidationError, match="the cap is 4"):
            _read_media_bytes(payload)

    def test_wav_frame_count_fails_closed(self) -> None:
        assert _wav_frame_count(_wav_bytes(frames=6)) == 6
        with pytest.raises(ArtifactIntegrityError, match="not decodable"):
            _wav_frame_count(b"not a wav")


# --------------------------------------------------------------------------- #
# Render helpers
# --------------------------------------------------------------------------- #
class TestRenderHelpers:
    def test_resampling_is_nearest_neighbour(self) -> None:
        video = np.arange(2 * 4 * 4 * 3, dtype=np.float64).reshape(2, 4, 4, 3)
        assert _resample_video(video, 2, 2).shape == (2, 2, 2, 3)
        audio = np.arange(20, dtype=np.float64).reshape(10, 2)
        assert _resample_audio(audio, 5).shape == (5, 2)
        assert _resample_audio(audio, 10).shape == (10, 2)

    def test_a_media_clip_frame_stack_uses_the_source_frames(self, tmp_path: Path) -> None:
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (4, 4), (255, 0, 0)).save(buffer, format="PNG")
        source = tmp_path / "source.png"
        source.write_bytes(buffer.getvalue())
        fingerprint = _canonical_clip_fingerprint(
            dataclasses.replace(
                _clip(),
                source_path=str(source),
                # The clip declares the digest of the media it names, and the
                # decoder re-hashes the file: a fixture may not lie about it.
                sha256_digest=hashlib.sha256(source.read_bytes()).hexdigest(),
            )
        )
        clip = _render_clip(fingerprint)
        assert clip.media is not None
        xx = np.zeros((1, 8))
        yy = np.zeros((8, 1))
        stack = _clip_frame_stack(
            clip, xx, yy, width=8, height=8, frame_rate=Fraction(24), frames=3
        )
        assert stack.shape == (3, 8, 8, 3)
        assert float(stack[0, 0, 0, 0]) == pytest.approx(1.0)
        assert float(stack[0, 0, 0, 1]) == pytest.approx(0.0)

    def test_a_media_clip_audio_block_reads_the_source(self, tmp_path: Path) -> None:
        source = tmp_path / "source.wav"
        source.write_bytes(_wav_bytes(frames=100))
        clip = _render_clip(
            _canonical_clip_fingerprint(
                dataclasses.replace(
                    _clip(),
                    source_path=str(source),
                    sha256_digest=hashlib.sha256(source.read_bytes()).hexdigest(),
                )
            )
        )
        block = _clip_audio_block(clip, 0, 10, Fraction(48000))
        assert block.shape == (10, 2)

    def test_a_source_outside_the_asset_roots_is_refused(self, tmp_path: Path) -> None:
        source = tmp_path / "media" / "source.wav"
        source.parent.mkdir()
        source.write_bytes(_wav_bytes(frames=100))
        fingerprint = _canonical_clip_fingerprint(
            dataclasses.replace(
                _clip(),
                source_path=str(source),
                sha256_digest=hashlib.sha256(source.read_bytes()).hexdigest(),
            )
        )
        with pytest.raises(PermissionError, match="outside allowed asset roots"):
            _render_clip(fingerprint, allowed_asset_roots=(tmp_path / "elsewhere",))

    def test_a_source_that_is_its_own_root_is_allowed(self, tmp_path: Path) -> None:
        source = tmp_path / "media" / "source.wav"
        source.parent.mkdir()
        source.write_bytes(_wav_bytes(frames=100))
        fingerprint = _canonical_clip_fingerprint(
            dataclasses.replace(
                _clip(),
                source_path=str(source),
                sha256_digest=hashlib.sha256(source.read_bytes()).hexdigest(),
            )
        )
        clip = _render_clip(fingerprint, allowed_asset_roots=(source,))
        assert clip.media is not None

    def test_a_declared_media_digest_mismatch_is_refused(self, tmp_path: Path) -> None:
        source = tmp_path / "source.wav"
        source.write_bytes(_wav_bytes(frames=100))
        fingerprint = _canonical_clip_fingerprint(
            dataclasses.replace(_clip(), source_path=str(source), sha256_digest="0" * 64)
        )
        with pytest.raises(ArtifactIntegrityError, match="does not match declared"):
            _render_clip(fingerprint)

    def test_a_media_clip_without_a_declared_digest_is_rendered(self, tmp_path: Path) -> None:
        source = tmp_path / "source.wav"
        source.write_bytes(_wav_bytes(frames=100))
        fingerprint = dict(
            _canonical_clip_fingerprint(dataclasses.replace(_clip(), source_path=str(source)))
        )
        fingerprint.pop("asset_sha256", None)
        clip = _render_clip(fingerprint)
        assert clip.media is not None

    def test_a_media_clip_keeps_its_chroma_scale(self, tmp_path: Path) -> None:
        from PIL import Image

        buffer = io.BytesIO()
        Image.new("RGB", (2, 2), (0, 255, 0)).save(buffer, format="PNG")
        source = tmp_path / "source.png"
        source.write_bytes(buffer.getvalue())
        clip = _render_clip(
            _canonical_clip_fingerprint(
                dataclasses.replace(_clip(), effects=({"kind": "chroma_scale", "factor": 0.0},))
            )
        )
        assert clip.effects[0]["factor"] == 0.0

    def test_an_audio_only_clip_still_renders_a_preview(self) -> None:
        clip = _RenderClip(
            start=Fraction(0),
            duration=Fraction(1),
            fade_in=Fraction(0),
            fade_out=Fraction(0),
            gain=1.0,
            tone_hz=440.0,
            tint=(1.0, 1.0, 1.0),
        )
        stack = _clip_frame_stack(
            clip,
            np.zeros((1, 2)),
            np.zeros((2, 1)),
            width=2,
            height=2,
            frame_rate=Fraction(24),
            frames=2,
        )
        assert stack.shape == (2, 2, 2, 3)
        block = _clip_audio_block(clip, 0, 4, Fraction(48000))
        assert block.shape == (4, 2)


# --------------------------------------------------------------------------- #
# Signing key durability
# --------------------------------------------------------------------------- #
class TestSigningKeyFiles:
    def test_a_concurrent_key_creation_is_adopted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "ledger.db"
        real_open = os.open
        material = b"k" * 32

        def racing_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if flags & os.O_CREAT:
                Path(path).write_bytes(material)
                raise FileExistsError
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", racing_open)
        assert _load_or_create_key_file(db_path) == material
        monkeypatch.undo()
        assert _key_file_path(db_path) == db_path.with_suffix(".signing.key")

    def test_a_wrong_length_key_file_is_refused(self, tmp_path: Path) -> None:
        db_path = tmp_path / "ledger.db"
        _key_file_path(db_path).write_bytes(b"short")
        with pytest.raises(WorkbenchConfigurationError, match="expected 32"):
            _load_or_create_key_file(db_path)

    def test_the_key_file_is_owner_only_and_durable(self, tmp_path: Path) -> None:
        db_path = tmp_path / "ledger.db"
        material = _load_or_create_key_file(db_path)
        path = _key_file_path(db_path)
        assert path.read_bytes() == material
        assert (path.stat().st_mode & 0o777) == 0o600
        # A second call is a read, not a rewrite.
        assert _load_or_create_key_file(db_path) == material


# --------------------------------------------------------------------------- #
# Execution protocol failures
# --------------------------------------------------------------------------- #
class TestExecutionProtocol:
    def _orchestrator(self, tmp_path: Path, **kwargs: Any) -> WorkbenchOrchestrator:
        return WorkbenchOrchestrator(
            tmp_path / "ledger.db", cas_dir=tmp_path / "cas", signing_key=KEY, **kwargs
        )

    def test_a_stale_ledger_is_migrated_in_place(self, tmp_path: Path) -> None:
        db_path = tmp_path / "ledger.db"
        legacy = sqlite3.connect(db_path)
        legacy.execute(
            "CREATE TABLE workbench_runs_v2 (project_id TEXT NOT NULL, idempotency_key TEXT NOT "
            "NULL, payload_hash TEXT NOT NULL, parent_revision_id TEXT NOT NULL, revision_pin "
            "TEXT NOT NULL, report_json TEXT NOT NULL, created_at TEXT NOT NULL, "
            "PRIMARY KEY (project_id, idempotency_key))"
        )
        legacy.execute("INSERT INTO workbench_runs_v2 VALUES ('p','legacy','h','','r','{}','now')")
        legacy.commit()
        legacy.close()
        orchestrator = self._orchestrator(tmp_path)
        try:
            report = orchestrator.execute_vertical_slice("p", {}, (_clip(),), "fresh")
            assert report.decision == "accept"
            conn = orchestrator._connect()
            statuses = {
                str(row[0]): str(row[1])
                for row in conn.execute("SELECT idempotency_key, status FROM workbench_runs_v2")
            }
            assert statuses["legacy"] == "COMPLETED"
            assert statuses["fresh"] == "COMPLETED"
        finally:
            orchestrator.close()

    def test_an_in_flight_reservation_is_refused(self, tmp_path: Path) -> None:
        orchestrator = self._orchestrator(tmp_path)
        try:
            orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k")
            conn = orchestrator._connect()
            conn.execute(
                "UPDATE workbench_runs_v2 SET status = 'IN_PROGRESS' WHERE idempotency_key = 'k'"
            )
            conn.commit()
            with pytest.raises(IdempotencyInFlightError, match="already executing"):
                orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k")
        finally:
            orchestrator.close()

    def test_a_phase_three_failure_discards_the_artifact_and_the_reservation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        orchestrator = self._orchestrator(tmp_path)
        try:

            def explode(*args: Any, **kwargs: Any) -> None:
                raise RuntimeError("seal failed")

            monkeypatch.setattr(WorkbenchOrchestrator, "_store_passport", explode)
            with pytest.raises(RuntimeError, match="seal failed"):
                orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k")
            monkeypatch.undo()
            # Fail-closed: no completed row, no orphan blob, and the key is free.
            assert orchestrator.get_report("k", "p") is None
            assert not list((tmp_path / "cas").glob("*.wbx"))
            report = orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k")
            assert report.decision == "accept"
        finally:
            orchestrator.close()

    def test_a_truncated_wav_export_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        orchestrator = self._orchestrator(tmp_path)
        try:
            monkeypatch.setattr(
                "nexus_ai_agent.creative.studio_workbench.workbench_orchestrator._encode_wav",
                lambda rate, audio: _wav_bytes(frames=1),
            )
            with pytest.raises(
                ArtifactIntegrityError, match="does not carry every rendered sample"
            ):
                orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k")
        finally:
            orchestrator.close()

    def test_a_failed_discard_is_tolerated(self, tmp_path: Path) -> None:
        orchestrator = self._orchestrator(tmp_path)
        try:
            # A digest that is not a CAS name makes ``_cas_path`` raise; the
            # cleanup path must still release the reservation.
            orchestrator._discard_artifact("not-a-digest")
            orchestrator._fsync_directory(tmp_path)
        finally:
            orchestrator.close()

    def test_only_a_sealing_role_may_write(self, tmp_path: Path) -> None:
        from nexus_ai_agent.creative.studio_workbench.workbench_orchestrator import (
            SealRejectedError,
        )

        orchestrator = self._orchestrator(tmp_path)
        try:
            with pytest.raises(SealRejectedError, match="may not seal"):
                orchestrator.execute_vertical_slice(
                    "p", {}, (_clip(),), "k", actor=Actor(actor_id="viewer", role="viewer")
                )
        finally:
            orchestrator.close()

    def test_reports_round_trip_through_the_ledger(self, tmp_path: Path) -> None:
        orchestrator = self._orchestrator(tmp_path)
        try:
            report = orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k")
            stored = orchestrator.get_report("k", "p")
            assert stored is not None and stored.timeline_digest == report.timeline_digest
            assert orchestrator.get_report("absent") is None
            with pytest.raises(ValueError, match="idempotency_key"):
                orchestrator.get_report("")
        finally:
            orchestrator.close()


# --------------------------------------------------------------------------- #
# Scientific engine diagnostics
# --------------------------------------------------------------------------- #
class TestEngineProbesAnswer:
    def test_every_probe_hashes_a_real_measurement(self) -> None:
        from nexus_ai_agent.creative.studio_workbench.scientific_engine_bridge import (
            ScientificEngineBridge,
        )

        report = ScientificEngineBridge().execute_diagnostic_probe()
        assert report.all_available is True
        digests = {probe.measurement_sha256 for probe in report.probes}
        assert len(digests) == 5
        details = " ".join(probe.detail for probe in report.probes)
        assert "operation=atlas.render.governed" in details
        assert "channels=4" in details

        # Importability is a *weaker* claim than answering.
        import_report = ScientificEngineBridge().diagnose()
        assert import_report.all_available is True
        assert all(probe.measurement_sha256 == "" for probe in import_report.probes)

    def test_a_probe_that_cannot_compute_fails_closed(self) -> None:
        from nexus_ai_agent.creative.studio_workbench.scientific_engine_bridge import (
            ScientificEngineBridge,
        )

        def boom() -> tuple[str, str]:
            raise RuntimeError("engine refused")

        probe = ScientificEngineBridge._measured("engine.x", boom)
        assert probe.available is False
        assert probe.measurement_sha256 == ""
        assert "engine refused" in probe.detail


# --------------------------------------------------------------------------- #
# Clip validation surface
# --------------------------------------------------------------------------- #
class TestClipValidation:
    def test_effects_and_source_path_are_typed(self) -> None:
        with pytest.raises(TypeError, match="effects must be a tuple"):
            dataclasses.replace(_clip(), effects=["blur"])  # type: ignore[arg-type]
        with pytest.raises(TypeError, match="each effect must be a string or a mapping"):
            dataclasses.replace(_clip(), effects=(5,))  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="source_path must be a non-empty string or None"):
            dataclasses.replace(_clip(), source_path="")
        with pytest.raises(ValueError, match="source_path must be a non-empty string or None"):
            dataclasses.replace(_clip(), source_path=5)  # type: ignore[arg-type]
        assert dataclasses.replace(_clip(), effects=({"kind": "blur"},)).effects


# --------------------------------------------------------------------------- #
# Counterfactual baseline branch
# --------------------------------------------------------------------------- #
class TestCounterfactualBaseline:
    def test_an_explicit_baseline_intervention_is_used(self) -> None:
        from nexus_ai_agent.memory.causal_graph import CausalDAG
        from nexus_ai_agent.memory.counterfactual_engine import (
            CounterfactualEngine,
            CounterfactualVerdict,
            LinearGaussianSCM,
        )

        dag = CausalDAG(("X", "Y"), (("X", "Y"),))
        scm = LinearGaussianSCM(
            nodes=("X", "Y"),
            coefficients={"X": {}, "Y": {"X": 2.0}},
            noise_variances={"X": 1.0, "Y": 1.0},
            topological_order=("X", "Y"),
        )
        engine = CounterfactualEngine(scm, dag)
        result = engine.infer_counterfactual(
            {},
            {"X": 3.0},
            "Y",
            500,
            baseline_intervention={"X": 1.0},
            threshold=1.0,
        )
        assert result.verdict is CounterfactualVerdict.ESTIMATED
        assert result.mu_y == pytest.approx(6.0)
        assert result.mu_y_baseline == pytest.approx(2.0)
        assert result.pns_lower < result.pns_upper


class TestEngineProbeFailures:
    """Each probe must fail closed when the engine stops answering."""

    def _bridge(self) -> Any:
        from nexus_ai_agent.creative.studio_workbench.scientific_engine_bridge import (
            ScientificEngineBridge,
        )

        return ScientificEngineBridge()

    def test_an_empty_handler_table_is_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import nexus_ai_agent.creative.composition.portrait_ops as portrait_ops

        monkeypatch.setattr(portrait_ops, "PORTRAIT_HANDLERS", {})
        probe = self._bridge().probe_portrait_computation()
        assert probe.available is False and "empty" in probe.detail

    def test_a_non_mapping_scene_table_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import nexus_ai_agent.creative.composition.scene_ops as scene_ops

        monkeypatch.setattr(scene_ops, "SCENE_HANDLERS", ["not", "a", "mapping"])
        probe = self._bridge().probe_scene_computation()
        assert probe.available is False

    def test_a_non_monotone_bark_mapping_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import nexus_ai_agent.creative.audio_engine.cinema_kernels as kernels

        monkeypatch.setattr(kernels, "zwicker_bark_hz", lambda hz: 10.0 - hz / 1000.0)
        probe = self._bridge().probe_cinema_computation()
        assert probe.available is False and "not monotone" in probe.detail

    def test_a_wrong_first_order_layout_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import nexus_ai_agent.creative.audio_engine.ambisonics_binaural_fdn as ambisonics

        monkeypatch.setattr(ambisonics, "sn3d_harmonics", lambda *a, **k: np.zeros((3, 1)))
        probe = self._bridge().probe_ambisonics_computation()
        assert probe.available is False and "4 channels" in probe.detail

    def test_a_mis_normalised_w_channel_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import nexus_ai_agent.creative.audio_engine.ambisonics_binaural_fdn as ambisonics

        monkeypatch.setattr(ambisonics, "sn3d_harmonics", lambda *a, **k: np.zeros((4, 1)))
        probe = self._bridge().probe_ambisonics_computation()
        assert probe.available is False and "SN3D W channel" in probe.detail

    def test_an_atlas_adapter_without_an_operation_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import nexus_ai_agent.creative.atlas.studio_render_adapter as adapter

        monkeypatch.setattr(adapter, "STUDIO_RENDER_OPERATION", "")
        probe = self._bridge().probe_atlas_computation()
        assert probe.available is False and "no operation" in probe.detail

    def test_an_atlas_adapter_without_an_authorizer_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import nexus_ai_agent.creative.atlas.studio_render_adapter as adapter

        monkeypatch.delattr(adapter, "studio_authorizer")
        probe = self._bridge().probe_atlas_computation()
        assert probe.available is False and "no authorizer" in probe.detail


class TestPassportVerificationBranches:
    def _orchestrator(self, tmp_path: Path) -> WorkbenchOrchestrator:
        return WorkbenchOrchestrator(
            tmp_path / "ledger.db", cas_dir=tmp_path / "cas", signing_key=KEY
        )

    def test_a_two_run_chain_verifies_link_by_link(self, tmp_path: Path) -> None:
        orchestrator = self._orchestrator(tmp_path)
        try:
            orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k1")
            second = orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k2")
            report = orchestrator.verify_full_artifact_passport("p", "k2")
            assert report.valid is True
            assert dict(report.checks)["previous_passport"] is True
            assert second.passport.prev_passport_sha256 != "0" * 64
            assert json.loads(json.dumps(report.to_payload()))["valid"] is True
        finally:
            orchestrator.close()

    def test_an_unparseable_stored_passport_is_a_digest_mismatch(self, tmp_path: Path) -> None:
        orchestrator = self._orchestrator(tmp_path)
        try:
            orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k")
            conn = orchestrator._connect()
            conn.execute("UPDATE workbench_passports SET passport_json = '{}'")
            conn.commit()
            assert orchestrator.verify_full_artifact_passport("p", "k").reason == (
                "PASSPORT_DIGEST_MISMATCH"
            )
        finally:
            orchestrator.close()

    def test_a_missing_predecessor_is_reported(self, tmp_path: Path) -> None:
        orchestrator = self._orchestrator(tmp_path)
        try:
            orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k1")
            orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k2")
            conn = orchestrator._connect()
            conn.execute("DELETE FROM workbench_passports WHERE idempotency_key = 'k1'")
            conn.commit()
            assert orchestrator.verify_full_artifact_passport("p", "k2").reason == (
                "PREVIOUS_PASSPORT_MISSING"
            )
        finally:
            orchestrator.close()

    def test_a_predecessor_that_no_longer_verifies_is_reported(self, tmp_path: Path) -> None:
        orchestrator = self._orchestrator(tmp_path)
        try:
            orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k1")
            orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k2")
            # A key rotation leaves the predecessor in place but unverifiable:
            # the chain link must report that, not accept the chain.
            from nexus_ai_agent.creative.studio_workbench.workbench_orchestrator import (
                ArtifactPassport,
                _canonical_text,
            )

            conn = orchestrator._connect()
            rows = {
                str(row[0]): json.loads(str(row[1]))
                for row in conn.execute(
                    "SELECT idempotency_key, passport_json FROM workbench_passports"
                )
            }
            predecessor = ArtifactPassport.from_payload(rows["k1"])
            rotated_signature = hmac.new(
                b"a-rotated-signing-key-000001",
                _canonical_text(predecessor.unsigned_payload()).encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            rotated = ArtifactPassport.from_payload(
                {**rows["k1"], "hmac_sha256_signature": rotated_signature}
            )
            successor = ArtifactPassport.from_payload(
                {**rows["k2"], "prev_passport_sha256": rotated.sha256()}
            )
            successor = ArtifactPassport.from_payload(
                {**successor.to_payload(), "hmac_sha256_signature": orchestrator._sign(successor)}
            )
            for key, passport in (("k1", rotated), ("k2", successor)):
                conn.execute(
                    "UPDATE workbench_passports SET passport_json = ?, passport_sha256 = ? "
                    "WHERE idempotency_key = ?",
                    (json.dumps(passport.to_payload()), passport.sha256(), key),
                )
            conn.commit()
            assert orchestrator.verify_full_artifact_passport("p", "k2").reason == (
                "PREVIOUS_PASSPORT_INVALID"
            )
        finally:
            orchestrator.close()

    def test_a_broken_revision_binding_is_reported(self, tmp_path: Path) -> None:
        orchestrator = self._orchestrator(tmp_path)
        try:
            orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k")
            conn = orchestrator._connect()
            conn.execute(
                "UPDATE workbench_passports SET timeline_manifest_sha256 = 'f' * 64 "
                "WHERE idempotency_key = 'k'"
            )
            conn.commit()
            assert orchestrator.verify_full_artifact_passport("p", "k").reason == (
                "REVISION_BINDING_MISMATCH"
            )
        finally:
            orchestrator.close()

    def test_a_missing_run_row_is_reported(self, tmp_path: Path) -> None:
        orchestrator = self._orchestrator(tmp_path)
        try:
            orchestrator.execute_vertical_slice("p", {}, (_clip(),), "k")
            conn = orchestrator._connect()
            # Keep the passport and its receipts; drop only the run it binds to.
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("DELETE FROM workbench_runs_v2")
            conn.commit()
            assert orchestrator.verify_full_artifact_passport("p", "k").reason == "RUN_MISSING"
        finally:
            orchestrator.close()

    def test_release_failures_propagate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        orchestrator = self._orchestrator(tmp_path)

        class Exploding:
            """``BEGIN`` succeeds, the ``DELETE`` fails, ``ROLLBACK`` succeeds."""

            def __init__(self) -> None:
                self.calls: list[str] = []

            def execute(self, statement: str, *args: Any, **kwargs: Any) -> None:
                self.calls.append(statement)
                if "DELETE" in statement:
                    raise sqlite3.OperationalError("disk I/O error")
                return None

        try:
            monkeypatch.setattr(orchestrator, "_connect", lambda: Exploding())
            with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
                orchestrator._release_reservation("p", "k")
        finally:
            monkeypatch.undo()
            orchestrator.close()


class TestRemainingBranches:
    def test_the_render_byte_cap_is_enforced(self) -> None:
        with pytest.raises(WorkbenchValidationError, match="bytes; the cap is"):
            _validate_render_budget(1, 3840, 2160, 60, 96000, Fraction(24))

    def test_effects_on_an_audio_only_stack_are_skipped_for_video(self) -> None:
        audio = np.full((4, 2), 0.5)
        rendered, kept = _apply_effects(
            None,
            audio,
            _normalise_effects(
                [
                    {"kind": "exposure", "stops": 1.0},
                    {"kind": "blur"},
                    {"kind": "chroma_scale", "factor": 0.0},
                ]
            ),
        )
        assert rendered is None
        assert kept.shape == (4, 2)

    def test_the_fade_weight_covers_both_ramps(self) -> None:
        from nexus_ai_agent.creative.studio_workbench.workbench_orchestrator import (
            _fade_weight,
        )

        clip = _RenderClip(
            start=Fraction(0),
            duration=Fraction(2),
            fade_in=Fraction(1),
            fade_out=Fraction(1),
            gain=1.0,
            tone_hz=440.0,
            tint=(1.0, 1.0, 1.0),
        )
        assert _fade_weight(clip, Fraction(1, 2)) == pytest.approx(0.5)
        assert _fade_weight(clip, Fraction(3, 2)) == pytest.approx(0.5)
        assert _fade_weight(clip, Fraction(1)) == pytest.approx(1.0)

    def test_a_three_dimensional_array_without_a_channel_axis_is_a_stack(self) -> None:
        # ``(frames, height, width)``: the last axis is width, not a channel.
        assert _image_from_array(np.zeros((2, 2, 5)), "odd").shape == (2, 2, 5, 3)

    def test_media_open_failures_are_typed(self, tmp_path: Path) -> None:
        with pytest.raises(MediaDecodeError, match="cannot open media file"):
            _read_media_bytes(tmp_path / "absent.wav")
        directory = tmp_path / "dir.wav"
        directory.mkdir()
        with pytest.raises(MediaDecodeError, match="not a regular file"):
            _read_media_bytes(directory)

    def test_an_npz_archive_is_not_a_single_array(self) -> None:
        buffer = io.BytesIO()
        np.savez(buffer, a=np.zeros(2))
        with pytest.raises(MediaDecodeError, match="not a single array"):
            _media_from_npy(buffer.getvalue(), "d")

    def test_pnm_npy_and_png_paths_decode_through_the_file_loader(self, tmp_path: Path) -> None:
        ppm = tmp_path / "clip.ppm"
        ppm.write_bytes(b"P6\n1 1\n255\n" + bytes([1, 2, 3]))
        assert _decode_media_file(ppm).frames is not None
        from PIL import Image

        npy = tmp_path / "clip.npy"
        npy.write_bytes(io.BytesIO().getvalue() or b"")
        buffer = io.BytesIO()
        np.save(buffer, np.zeros((2, 2, 3), dtype=np.uint8))
        npy.write_bytes(buffer.getvalue())
        assert _decode_media_file(npy).frames is not None
        png = tmp_path / "clip.png"
        image_buffer = io.BytesIO()
        Image.new("RGB", (2, 2), (0, 0, 0)).save(image_buffer, format="PNG")
        png.write_bytes(image_buffer.getvalue())
        assert _decode_media_file(png).frames is not None


# --------------------------------------------------------------------------- #
# Reservation leases, fencing tokens and the asset-root fence (P1-3 / P1-4 / P1-5)
# --------------------------------------------------------------------------- #
class TestReservationLeaseAndFencing:
    def _orchestrator(self, tmp_path: Path, **kwargs: Any) -> WorkbenchOrchestrator:
        return WorkbenchOrchestrator(
            tmp_path / "ledger.db", cas_dir=tmp_path / "cas", signing_key=KEY, **kwargs
        )

    @staticmethod
    def _abandon_run(made: WorkbenchOrchestrator, project_id: str = "p", key: str = "k") -> None:
        """Leave the ledger exactly as a worker that died mid-render would.

        A real abandoned attempt owns an ``IN_PROGRESS`` row and nothing else:
        no step receipts and no passport.  Building the fixture that way (rather
        than flipping a completed run) keeps the takeover test honest -- a
        recovered attempt has to be able to seal from scratch.
        """
        made.execute_vertical_slice(project_id, {}, (_clip(),), key)
        conn = made._connect()
        conn.execute(
            "DELETE FROM workbench_steps_v2 WHERE project_id = ? AND idempotency_key = ?",
            (project_id, key),
        )
        conn.execute(
            "DELETE FROM workbench_passports WHERE project_id = ? AND idempotency_key = ?",
            (project_id, key),
        )
        conn.execute(
            "UPDATE workbench_runs_v2 SET status = 'IN_PROGRESS', report_json = '{}', "
            "revision_pin = '', lease_expires_at_ns = 1, attempt_fencing_token = 7 "
            "WHERE project_id = ? AND idempotency_key = ?",
            (project_id, key),
        )
        conn.commit()

    def test_the_lease_defaults_and_reads_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        made = self._orchestrator(tmp_path)
        try:
            assert made.reservation_lease_seconds == 900.0
            assert made.allowed_asset_roots == (tmp_path.resolve(),)
        finally:
            made.close()
        monkeypatch.setenv("NEXUS_WORKBENCH_LEASE_SECONDS", "2.5")
        monkeypatch.setenv(
            "NEXUS_WORKBENCH_ASSET_ROOTS",
            f"{tmp_path / 'a'}{os.pathsep}{tmp_path / 'b'}",
        )
        wide = self._orchestrator(tmp_path)
        try:
            assert wide.reservation_lease_seconds == 2.5
            assert wide.allowed_asset_roots == (
                (tmp_path / "a").resolve(),
                (tmp_path / "b").resolve(),
            )
        finally:
            wide.close()

    def test_explicit_configuration_wins_over_the_environment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_WORKBENCH_LEASE_SECONDS", "2.5")
        monkeypatch.setenv("NEXUS_WORKBENCH_ASSET_ROOTS", str(tmp_path / "env"))
        made = self._orchestrator(
            tmp_path, allowed_asset_roots=[tmp_path / "given"], reservation_lease_seconds=30
        )
        try:
            assert made.reservation_lease_seconds == 30.0
            assert made.allowed_asset_roots == ((tmp_path / "given").resolve(),)
        finally:
            made.close()

    def test_an_in_memory_ledger_falls_back_to_the_working_directory(self) -> None:
        made = WorkbenchOrchestrator(":memory:", signing_key=KEY)
        try:
            assert made.allowed_asset_roots == (Path.cwd().resolve(),)
        finally:
            made.close()

    @pytest.mark.parametrize(
        "lease",
        [True, "900", float("nan"), float("inf"), 0, -1.0],
        ids=["bool", "string", "nan", "inf", "zero", "negative"],
    )
    def test_a_bad_lease_is_refused(self, tmp_path: Path, lease: Any) -> None:
        with pytest.raises(WorkbenchConfigurationError, match="positive number"):
            self._orchestrator(tmp_path, reservation_lease_seconds=lease)  # type: ignore[arg-type]

    def test_a_non_positive_environment_lease_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_WORKBENCH_LEASE_SECONDS", "0")
        with pytest.raises(WorkbenchConfigurationError, match="positive number"):
            self._orchestrator(tmp_path)

    def test_an_expired_lease_is_taken_over_with_a_new_fencing_token(self, tmp_path: Path) -> None:
        made = self._orchestrator(tmp_path)
        try:
            self._abandon_run(made)
            conn = made._connect()
            report = made.execute_vertical_slice("p", {}, (_clip(),), "k")
            assert report.idempotent_replay is False
            row = conn.execute(
                "SELECT status, attempt_fencing_token, lease_expires_at_ns "
                "FROM workbench_runs_v2 WHERE idempotency_key = 'k'"
            ).fetchone()
            assert str(row[0]) == "COMPLETED"
            assert int(row[1]) == 8
            assert int(row[2]) > 1
        finally:
            made.close()

    def test_a_lost_reclaim_race_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        made = self._orchestrator(tmp_path)
        try:
            made.execute_vertical_slice("p", {}, (_clip(),), "k")
            conn = made._connect()
            conn.execute(
                "UPDATE workbench_runs_v2 SET status = 'IN_PROGRESS', lease_expires_at_ns = 1 "
                "WHERE idempotency_key = 'k'"
            )
            conn.commit()
            monkeypatch.setattr(
                WorkbenchOrchestrator,
                "_reclaim_expired_reservation",
                lambda *args, **kwargs: 0,
            )
            with pytest.raises(IdempotencyInFlightError, match="reclaimed concurrently"):
                made.execute_vertical_slice("p", {}, (_clip(),), "k")
        finally:
            made.close()

    def test_an_unknown_reservation_state_is_refused(self, tmp_path: Path) -> None:
        made = self._orchestrator(tmp_path)
        try:
            made.execute_vertical_slice("p", {}, (_clip(),), "k")
            conn = made._connect()
            conn.execute(
                "UPDATE workbench_runs_v2 SET status = 'HALF_WRITTEN' WHERE idempotency_key = 'k'"
            )
            conn.commit()
            with pytest.raises(IdempotencyConflictError, match="unknown state"):
                made.execute_vertical_slice("p", {}, (_clip(),), "k")
        finally:
            made.close()

    def test_a_superseded_worker_cannot_publish(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        made = self._orchestrator(tmp_path)
        real = WorkbenchOrchestrator._render_and_verify
        interleaved: list[int] = []

        def render_then_lose_the_lease(self: WorkbenchOrchestrator, *args: Any, **kwargs: Any):
            metrics = real(self, *args, **kwargs)
            if not interleaved:
                interleaved.append(1)
                conn = self._connect()
                conn.execute(
                    "UPDATE workbench_runs_v2 SET attempt_fencing_token = "
                    "attempt_fencing_token + 1, status = 'COMPLETED', report_json = '{}' "
                    "WHERE idempotency_key = 'k'"
                )
                conn.commit()
            return metrics

        monkeypatch.setattr(WorkbenchOrchestrator, "_render_and_verify", render_then_lose_the_lease)
        try:
            with pytest.raises(StaleReservationError, match="superseded by a newer attempt"):
                made.execute_vertical_slice("p", {}, (_clip(),), "k")
            # The zombie discarded its own artifact and never touched the row
            # that now belongs to the newer attempt.
            assert made._attempt_artifacts == []
            row = (
                made._connect()
                .execute(
                    "SELECT status, attempt_fencing_token FROM workbench_runs_v2 "
                    "WHERE idempotency_key = 'k'"
                )
                .fetchone()
            )
            assert str(row[0]) == "COMPLETED"
            assert int(row[1]) == 2
        finally:
            made.close()

    def test_a_slice_whose_clip_lives_outside_the_roots_is_refused(self, tmp_path: Path) -> None:
        assets = tmp_path / "assets"
        assets.mkdir()
        source = tmp_path / "source.wav"
        source.write_bytes(_wav_bytes(frames=100))
        made = self._orchestrator(tmp_path, allowed_asset_roots=[assets])
        try:
            clip = dataclasses.replace(
                _clip(),
                source_path=str(source),
                sha256_digest=hashlib.sha256(source.read_bytes()).hexdigest(),
            )
            with pytest.raises(PermissionError, match="outside allowed asset roots"):
                made.execute_vertical_slice("p", {}, (clip,), "k")
            assert made.get_report("k", "p") is None
        finally:
            made.close()

    def test_the_verified_media_digest_reaches_the_receipt(self, tmp_path: Path) -> None:
        assets = tmp_path / "assets"
        assets.mkdir()
        source = assets / "source.wav"
        source.write_bytes(_wav_bytes(frames=100))
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        made = self._orchestrator(tmp_path, allowed_asset_roots=[assets])
        try:
            clip = dataclasses.replace(_clip(), source_path=str(source), sha256_digest=digest)
            report = made.execute_vertical_slice("p", {}, (clip,), "k")
            assert report.render_verification.source_media_sha256 == (("c1", digest),)
            stored = made.get_report("k", "p")
            assert stored is not None
            assert stored.render_verification.source_media_sha256 == (("c1", digest),)
        finally:
            made.close()

    def test_a_fenced_release_leaves_a_newer_attempt_alone(self, tmp_path: Path) -> None:
        made = self._orchestrator(tmp_path)
        try:
            self._abandon_run(made)
            conn = made._connect()
            made._release_reservation("p", "k", 4)
            surviving = conn.execute(
                "SELECT attempt_fencing_token FROM workbench_runs_v2 WHERE idempotency_key = 'k'"
            ).fetchone()
            assert int(surviving[0]) == 7
            made._release_reservation("p", "k", 7)
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM workbench_runs_v2 WHERE idempotency_key = 'k'"
                ).fetchone()[0]
                == 0
            )
        finally:
            made.close()
