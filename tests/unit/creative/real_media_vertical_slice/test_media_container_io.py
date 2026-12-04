"""Real container I/O, exact rational time, and independent quality metrics."""

from __future__ import annotations

import math
import os
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
    DEFAULT_LIMITS,
    DecodedMediaStream,
    MediaDecodeError,
    MediaEncodeError,
    MediaLimits,
    MediaPathSecurityError,
    MediaResourceLimitExceededError,
    MediaVerificationError,
    RationalTime,
    RationalTimeSpan,
    ciede2000_mean,
    compute_psnr,
    compute_ssim,
    decode_media,
    detect_container,
    encode_media_container,
    encode_ppm_sequence,
    encode_y4m,
    kahan_neumaier_sum,
    measure_loudness,
    probe_and_verify_decoded_output,
    read_wav_samples,
    require_regular_media_file,
    sha256_file,
    write_wav_samples,
)

FPS = Fraction(24, 1)
NTSC = Fraction(24000, 1001)


def _frames(count: int = 3, height: int = 16, width: int = 24) -> np.ndarray:
    rng = np.random.default_rng(11)
    return rng.integers(0, 256, (count, height, width, 3), dtype=np.uint8)


def _pcm(count: int = 4800) -> np.ndarray:
    time = np.arange(count) / 48000
    return np.stack(
        [0.3 * np.sin(2 * np.pi * 440 * time), 0.2 * np.cos(2 * np.pi * 660 * time)], axis=1
    )


# --------------------------------------------------------------------------- #
# Rational time
# --------------------------------------------------------------------------- #


def test_rational_time_is_exact_and_rejects_float_and_bool() -> None:
    moment = RationalTime(Fraction(1, 3))
    assert moment.seconds == Fraction(1, 3)
    for bad in (0.5, True, False):
        with pytest.raises(TypeError):
            RationalTime(bad)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        RationalTime("not-a-fraction")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        RationalTime(Fraction(-1, 1))


def test_rational_time_frame_and_sample_helpers() -> None:
    assert RationalTime.at_frame(24, FPS).seconds == Fraction(1, 1)
    assert RationalTime.at_frame(0, NTSC).seconds == Fraction(0, 1)
    with pytest.raises(TypeError):
        RationalTime.at_frame(1.0, FPS)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        RationalTime.at_frame(-1, FPS)
    with pytest.raises(TypeError):
        RationalTime.at_sample(1, True)
    with pytest.raises(TypeError):
        RationalTime.at_sample(1, 0)
    moment = RationalTime(Fraction(1, 24))
    assert moment.floor_frame(FPS) == 1
    assert moment.floor_sample(48000) == 2000
    with pytest.raises(TypeError):
        moment.floor_sample(True)
    assert (moment + moment).seconds == Fraction(1, 12)
    assert (moment - RationalTime(Fraction(0, 1))).seconds == Fraction(1, 24)


def test_rational_time_span() -> None:
    span = RationalTimeSpan.from_seconds(Fraction(0, 1), Fraction(1, 2))
    assert span.duration == Fraction(1, 2)
    assert span.frame_count(FPS) == 12
    assert span.contains(RationalTime(Fraction(1, 4)))
    assert not span.contains(RationalTime(Fraction(1, 2)))
    with pytest.raises(ValueError):
        RationalTimeSpan.from_seconds(Fraction(1, 1), Fraction(0, 1))
    with pytest.raises(ValueError):
        RationalTimeSpan.from_seconds(Fraction(0, 1), Fraction(1, 5)).frame_count(FPS)
    with pytest.raises(TypeError):
        RationalTimeSpan.from_seconds(0.0, 1.0)


# --------------------------------------------------------------------------- #
# Limits and path safety
# --------------------------------------------------------------------------- #


def test_limits_reject_oversized_shapes_before_allocation() -> None:
    limits = MediaLimits(max_width=10, max_height=10, max_frames=2, max_total_video_pixels=1000)
    with pytest.raises(MediaResourceLimitExceededError):
        limits.check_video_shape(11, 10, 1, FPS)
    with pytest.raises(MediaResourceLimitExceededError):
        limits.check_video_shape(10, 10, 3, FPS)
    with pytest.raises(MediaResourceLimitExceededError):
        limits.check_video_shape(10, 10, 1, Fraction(1, 1000))
    with pytest.raises(MediaResourceLimitExceededError):
        limits.check_video_shape(10, 10, 20, FPS)
    with pytest.raises(MediaResourceLimitExceededError):
        limits.check_declared_video(100, 100, FPS, Fraction(1, 1))
    with pytest.raises(MediaResourceLimitExceededError):
        limits.check_declared_video(10, 10, FPS, Fraction(400, 1))
    with pytest.raises(MediaResourceLimitExceededError):
        limits.check_audio(96001, 2)
    with pytest.raises(MediaResourceLimitExceededError):
        limits.check_audio(48000, 99)
    with pytest.raises(TypeError):
        limits.check_audio(True, 2)
    with pytest.raises(TypeError):
        MediaLimits(max_width=True)
    with pytest.raises(ValueError):
        MediaLimits(max_duration_seconds=Fraction(0, 1))
    assert DEFAULT_LIMITS.max_frames == 1800


def test_media_and_frames_roundtrip(tmp_path: Path) -> None:
    frames = _frames()
    path = encode_media_container(
        tmp_path / "ok.avi", frames, frame_rate=FPS, audio_pcm=_pcm(), audio_sample_rate=48000
    )
    assert require_regular_media_file(path) == path
    assert detect_container(path) == "avi"
    assert sha256_file(path) == sha256_file(path)
    with pytest.raises(MediaDecodeError):
        require_regular_media_file(tmp_path / "missing.avi")


def test_symlink_fifo_and_device_are_refused(tmp_path: Path) -> None:
    target = tmp_path / "real.avi"
    target.write_bytes(b"x" * 16)
    link = tmp_path / "link.avi"
    link.symlink_to(target)
    with pytest.raises(MediaPathSecurityError):
        require_regular_media_file(link)
    fifo = tmp_path / "pipe.avi"
    os.mkfifo(fifo)
    with pytest.raises(MediaPathSecurityError):
        require_regular_media_file(fifo)
    ancestor = tmp_path / "nested"
    ancestor.mkdir()
    (ancestor / "file.avi").write_bytes(b"y" * 16)
    link_dir = tmp_path / "linked_dir"
    link_dir.symlink_to(ancestor, target_is_directory=True)
    with pytest.raises(MediaPathSecurityError):
        require_regular_media_file(link_dir / "file.avi")


def test_empty_and_oversized_files_are_refused(tmp_path: Path) -> None:
    empty = tmp_path / "empty.avi"
    empty.write_bytes(b"")
    with pytest.raises(MediaDecodeError):
        require_regular_media_file(empty)
    big = tmp_path / "big.avi"
    big.write_bytes(b"z" * 64)
    with pytest.raises(MediaResourceLimitExceededError):
        require_regular_media_file(big, limits=MediaLimits(max_file_bytes=32))


# --------------------------------------------------------------------------- #
# Decode / encode round trips
# --------------------------------------------------------------------------- #


def test_avi_roundtrip_is_lossless_and_measures_real_quality(tmp_path: Path) -> None:
    frames = _frames(24, 24, 32)
    audio = _pcm(48000)
    path = encode_media_container(
        tmp_path / "a.avi",
        frames,
        frame_rate=NTSC,
        audio_pcm=audio,
        audio_sample_rate=48000,
    )
    stream = decode_media(path)
    assert stream.frame_count == 24
    assert stream.frame_rate == NTSC
    assert stream.container_format == "avi"
    assert stream.rational_duration == Fraction(24, 1) / NTSC
    assert stream.audio_sample_rate == 48000
    assert stream.audio_channels == 2
    assert np.array_equal(stream.video_frames_rgb, frames)
    assert stream.audio_duration > Fraction(0, 1)
    report = probe_and_verify_decoded_output(
        path,
        sha256_file(path),
        24,
        32,
        24,
        NTSC,
        reference_frames=frames,
        expected_audio_sample_rate=48000,
    )
    assert report.verified
    assert report.header_matches
    assert report.sha256_matched
    assert math.isinf(report.psnr_db)
    assert report.ssim == pytest.approx(1.0)
    assert report.delta_e_2000 == pytest.approx(0.0)
    assert report.lufs is not None
    assert math.isfinite(report.lufs)
    assert report.true_peak_dbtp is not None
    assert "verified" in report.as_dict()


def test_mp4_roundtrip_is_lossy_but_decodes(tmp_path: Path) -> None:
    frames = _frames(3, 16, 16)
    path = encode_media_container(
        tmp_path / "v.mp4", frames, frame_rate=FPS, audio_pcm=_pcm(4800), container="mp4"
    )
    stream = decode_media(path)
    assert stream.frame_count == 3
    report = probe_and_verify_decoded_output(
        path, sha256_file(path), 3, 16, 16, FPS, reference_frames=frames
    )
    assert report.verified
    assert math.isfinite(report.psnr_db)
    assert 0.0 < report.ssim <= 1.0


def test_ppm_sequence_roundtrip(tmp_path: Path) -> None:
    frames = _frames()
    bundle = encode_ppm_sequence(
        tmp_path / "bundle", frames, frame_rate=FPS, audio_pcm=_pcm(), audio_sample_rate=48000
    )
    stream = decode_media(bundle, source_in=Fraction(1, 24), source_out=Fraction(3, 24))
    assert stream.container_format == "ppm_sequence"
    assert stream.frame_count == 2
    assert np.array_equal(stream.video_frames_rgb, frames[1:3])
    assert stream.audio_samples_pcm.shape[1] == 2
    report = probe_and_verify_decoded_output(
        bundle, "0" * 64, 3, 24, 16, FPS, reference_frames=frames
    )
    assert not report.verified
    assert not report.sha256_matched


def test_y4m_roundtrip_is_near_lossless(tmp_path: Path) -> None:
    frames = _frames()
    path = encode_y4m(tmp_path / "v.y4m", frames, frame_rate=NTSC)
    stream = decode_media(path)
    assert stream.container_format == "y4m"
    assert stream.frame_count == 3
    assert stream.frame_rate == NTSC
    assert int(np.max(np.abs(stream.video_frames_rgb.astype(int) - frames.astype(int)))) <= 2


def test_wav_roundtrip_and_trims(tmp_path: Path) -> None:
    audio = _pcm(4800)
    path = tmp_path / "a.wav"
    write_wav_samples(path, audio, sample_rate=48000)
    back, rate = read_wav_samples(path)
    assert rate == 48000
    assert back.shape == audio.shape
    assert float(np.max(np.abs(back - audio))) < 1e-4
    stream = decode_media(path, source_in=Fraction(0, 1), source_out=Fraction(1, 48))
    assert stream.frame_count == 0
    assert stream.audio_samples_pcm.shape[0] == 1000
    assert stream.rational_duration == Fraction(4800, 48000)
    with pytest.raises(MediaDecodeError):
        decode_media(path, source_in=Fraction(1, 1))


def test_decode_rejects_beyond_duration_and_empty_span(tmp_path: Path) -> None:
    path = encode_media_container(tmp_path / "a.avi", _frames(2), frame_rate=FPS)
    with pytest.raises(MediaDecodeError):
        decode_media(path, source_in=Fraction(0, 1), source_out=Fraction(10, 1))
    with pytest.raises(MediaDecodeError):
        decode_media(path, source_in=Fraction(1, 24), source_out=Fraction(1, 24))


def test_detect_container_magic_fallbacks(tmp_path: Path) -> None:
    riff_wave = tmp_path / "mystery.bin"
    riff_wave.write_bytes(b"RIFF" + b"\x00" * 4 + b"WAVE" + b"\x00" * 32)
    assert detect_container(riff_wave) == "wav"
    riff_avi = tmp_path / "mystery2.bin"
    riff_avi.write_bytes(b"RIFF" + b"\x00" * 4 + b"AVI " + b"\x00" * 32)
    assert detect_container(riff_avi) == "avi"
    mp4 = tmp_path / "mystery3.bin"
    mp4.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 32)
    assert detect_container(mp4) == "mp4"
    y4m = tmp_path / "mystery4.bin"
    y4m.write_bytes(b"YUV4MPEG2 W2 H2 F25:1 C444p\n")
    assert detect_container(y4m) == "y4m"
    unknowable = tmp_path / "mystery5.bin"
    unknowable.write_bytes(b"????")
    with pytest.raises(MediaDecodeError):
        detect_container(unknowable)


def test_encode_refusals(tmp_path: Path) -> None:
    with pytest.raises(MediaEncodeError):
        encode_media_container(tmp_path / "x.avi", np.zeros((0, 4, 4, 3)), frame_rate=FPS)
    with pytest.raises(MediaEncodeError):
        encode_media_container(tmp_path / "x.avi", np.zeros((1, 4, 4)), frame_rate=FPS)
    with pytest.raises(MediaEncodeError):
        encode_media_container(tmp_path / "x.avi", _frames(1), frame_rate=FPS, container="mkv")
    with pytest.raises(ValueError):
        encode_media_container(tmp_path / "x.avi", _frames(1), frame_rate=Fraction(0, 1))
    with pytest.raises(MediaResourceLimitExceededError):
        encode_media_container(tmp_path / "wide.avi", _frames(1, 10, 4000), frame_rate=FPS)
    with pytest.raises(MediaEncodeError):
        write_wav_samples(tmp_path / "bad.wav", np.array([[np.nan]]), sample_rate=48000)
    with pytest.raises(TypeError):
        write_wav_samples(tmp_path / "bad2.wav", np.zeros((10, 1)), sample_rate=True)


def test_ppm_reader_refuses_corrupt_headers(tmp_path: Path) -> None:
    good = tmp_path / "frame_000000.ppm"
    good.write_bytes(b"P6\n2 2\n255\n" + b"\x00" * 12)
    assert decode_media(tmp_path).frame_count == 1
    truncated = tmp_path / "truncated"
    truncated.mkdir()
    (truncated / "frame_000000.ppm").write_bytes(b"P6\n2 2\n255\n\x00")
    with pytest.raises(MediaDecodeError):
        decode_media(truncated)
    wrong_header = tmp_path / "wrong"
    wrong_header.mkdir()
    (wrong_header / "frame_000000.ppm").write_bytes(b"P5\n2 2\n255\n" + b"\x00" * 4)
    with pytest.raises(MediaDecodeError):
        decode_media(wrong_header)
    empty = tmp_path / "empty_bundle"
    empty.mkdir()
    with pytest.raises(MediaDecodeError):
        decode_media(empty)


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #


def test_psnr_matches_the_analytic_definition() -> None:
    reference = np.zeros((2, 2, 3))
    candidate = np.full((2, 2, 3), 0.1)
    mse = 0.01
    assert compute_psnr(reference, candidate) == pytest.approx(10 * math.log10(1 / mse))
    assert math.isinf(compute_psnr(reference, reference))
    with pytest.raises(MediaVerificationError):
        compute_psnr(np.zeros((2, 2, 3)), np.zeros((3, 2, 3)))


def test_kahan_neumaier_rescues_a_cancelling_sum() -> None:
    values = np.array([1e16, 1.0, -1e16])
    assert kahan_neumaier_sum(values) == pytest.approx(1.0)


def test_ssim_bounds_and_shapes() -> None:
    image = np.linspace(0, 1, 8 * 8 * 3).reshape(8, 8, 3)
    assert compute_ssim(image, image) == pytest.approx(1.0)
    noisy = np.clip(image + 0.1, 0, 1)
    value = compute_ssim(image, noisy)
    assert 0.0 < value < 1.0
    stack = np.stack([image, image])
    assert compute_ssim(stack, stack) == pytest.approx(1.0)
    with pytest.raises(MediaVerificationError):
        compute_ssim(image, np.zeros((9, 9, 3)))


def test_ciede2000_is_zero_for_identical_and_grows_for_a_shift() -> None:
    rng = np.random.default_rng(5)
    image = rng.random((8, 8, 3))
    assert ciede2000_mean(image, image) == pytest.approx(0.0, abs=1e-6)
    shifted = np.clip(image + 0.2, 0, 1)
    assert ciede2000_mean(image, shifted) > 1.0


def test_loudness_is_measured_from_real_pcm() -> None:
    pcm = _pcm(48000)
    measurement = measure_loudness(pcm, 48000)
    assert measurement.lufs is not None
    assert measurement.true_peak_dbtp is not None
    empty = measure_loudness(np.zeros((0, 2)), 48000)
    assert empty.lufs is None
    with pytest.raises(MediaVerificationError):
        measure_loudness(np.zeros(10), 48000)


def test_probe_without_reference_is_self_referential(tmp_path: Path) -> None:
    frames = _frames()
    path = encode_media_container(tmp_path / "a.avi", frames, frame_rate=FPS)
    report = probe_and_verify_decoded_output(path, sha256_file(path), 3, 24, 16, FPS)
    assert math.isinf(report.psnr_db)
    assert report.ssim == pytest.approx(1.0)
    assert report.delta_e_2000 == pytest.approx(0.0)
    assert report.verified
    bad = probe_and_verify_decoded_output(path, "0" * 64, 3, 24, 16, FPS)
    assert not bad.sha256_matched
    assert not bad.verified


def test_probe_rejects_bad_expectations(tmp_path: Path) -> None:
    path = encode_media_container(tmp_path / "a.avi", _frames(), frame_rate=FPS)
    digest = sha256_file(path)
    with pytest.raises(TypeError):
        probe_and_verify_decoded_output(path, digest, True, 24, 16, FPS)
    with pytest.raises(TypeError):
        probe_and_verify_decoded_output(path, digest, 3, 24.0, 16, FPS)  # type: ignore[arg-type]
    with pytest.raises(MediaVerificationError):
        probe_and_verify_decoded_output(path, "too-short", 3, 24, 16, FPS)
    mismatched = probe_and_verify_decoded_output(path, digest, 2, 24, 16, FPS)
    assert not mismatched.header_matches
    assert not mismatched.verified


def test_decoded_stream_validation() -> None:
    empty_audio = np.zeros((0, 0))
    with pytest.raises(MediaDecodeError):
        DecodedMediaStream(
            source_path="x",
            source_file_sha256="0" * 64,
            source_byte_size=1,
            width=2,
            height=2,
            frame_rate=FPS,
            frame_count=1,
            rational_duration=Fraction(1, 24),
            video_frames_rgb=np.zeros((1, 2, 2, 4)),
            audio_sample_rate=0,
            audio_channels=0,
            audio_samples_pcm=empty_audio,
            container_format="avi",
        )
    with pytest.raises(MediaDecodeError):
        DecodedMediaStream(
            source_path="x",
            source_file_sha256="0" * 64,
            source_byte_size=1,
            width=2,
            height=2,
            frame_rate=FPS,
            frame_count=2,
            rational_duration=Fraction(2, 24),
            video_frames_rgb=np.zeros((1, 2, 2, 3)),
            audio_sample_rate=0,
            audio_channels=0,
            audio_samples_pcm=empty_audio,
            container_format="avi",
        )
    with pytest.raises(MediaDecodeError):
        DecodedMediaStream(
            source_path="x",
            source_file_sha256="0" * 64,
            source_byte_size=1,
            width=2,
            height=2,
            frame_rate=FPS,
            frame_count=1,
            rational_duration=Fraction(2, 24),
            video_frames_rgb=np.zeros((1, 2, 2, 3), dtype=np.uint8),
            audio_sample_rate=0,
            audio_channels=0,
            audio_samples_pcm=empty_audio,
            container_format="avi",
        )
    with pytest.raises(MediaDecodeError):
        DecodedMediaStream(
            source_path="x",
            source_file_sha256="0" * 64,
            source_byte_size=1,
            width=2,
            height=2,
            frame_rate=FPS,
            frame_count=0,
            rational_duration=Fraction(0, 1),
            video_frames_rgb=np.zeros((0, 2, 2, 3), dtype=np.uint8),
            audio_sample_rate=48000,
            audio_channels=3,
            audio_samples_pcm=np.zeros((10, 2)),
            container_format="wav",
        )
    with pytest.raises(MediaDecodeError):
        DecodedMediaStream(
            source_path="x",
            source_file_sha256="0" * 64,
            source_byte_size=1,
            width=2,
            height=2,
            frame_rate=FPS,
            frame_count=0,
            rational_duration=Fraction(0, 1),
            video_frames_rgb=np.zeros((0, 2, 2, 3), dtype=np.uint8),
            audio_sample_rate=48000,
            audio_channels=2,
            audio_samples_pcm=np.full((10, 2), 2.0),
            container_format="wav",
        )
    stream = DecodedMediaStream(
        source_path="x",
        source_file_sha256="0" * 64,
        source_byte_size=1,
        width=2,
        height=2,
        frame_rate=FPS,
        frame_count=1,
        rational_duration=Fraction(1, 24),
        video_frames_rgb=np.zeros((1, 2, 2, 3), dtype=np.uint8),
        audio_sample_rate=48000,
        audio_channels=0,
        audio_samples_pcm=empty_audio,
        container_format="avi",
    )
    assert stream.has_video and not stream.has_audio
    assert stream.with_frames(np.zeros((2, 2, 2, 3), dtype=np.uint8)).frame_count == 2
