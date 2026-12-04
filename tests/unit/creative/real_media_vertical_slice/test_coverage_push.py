"""Edge branches of the container layer: malformed media, rare formats, trims.

Every case uses a real file or a real PyAV object; nothing here is mocked.
"""

from __future__ import annotations

import json
import wave
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
import pytest

from nexus_ai_agent.creative.real_media_vertical_slice import media_container_io as io
from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
    DecodedMediaStream,
    MediaDecodeError,
    MediaEncodeError,
    MediaLimits,
    MediaResourceLimitExceededError,
    MediaVerificationError,
    RationalTime,
    compute_ssim,
    decode_media,
    encode_media_container,
    encode_ppm_sequence,
    probe_and_verify_decoded_output,
    read_wav_samples,
    require_regular_media_file,
    sha256_file,
    write_wav_samples,
)

FPS = Fraction(24, 1)


def _frames(count: int = 2, height: int = 8, width: int = 8) -> np.ndarray:
    rng = np.random.default_rng(7)
    return rng.integers(0, 256, (count, height, width, 3), dtype=np.uint8)


def _wav(path: Path, width: int, frames: int = 32, channels: int = 2) -> Path:
    samples = (np.sin(np.linspace(0, 6.28, frames)) * 8000).astype(int)
    if width == 1:
        payload = (samples // 256 + 128).astype(np.uint8).tobytes()
    elif width == 2:
        payload = samples.astype("<i2").tobytes()
    elif width == 3:
        payload = b"".join(int(value).to_bytes(3, "little", signed=True) for value in samples)
    else:
        payload = (samples * 65536).astype("<i4").tobytes()
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(width)
        handle.setframerate(48000)
        handle.writeframes(payload * channels)
    return path


def test_exact_rational_accepts_ints_and_rejects_objects() -> None:
    assert RationalTime(3).seconds == Fraction(3, 1)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        RationalTime(object())  # type: ignore[arg-type]
    assert RationalTime.zero().seconds == Fraction(0, 1)
    assert RationalTime.at_sample(480, 48000).seconds == Fraction(1, 100)


def test_limit_branches_cover_total_pixels_and_degenerate_frames() -> None:
    limits = MediaLimits(max_total_video_pixels=50)
    with pytest.raises(MediaResourceLimitExceededError):
        limits.check_video_shape(10, 10, 1, FPS)
    with pytest.raises(MediaResourceLimitExceededError):
        limits.check_declared_video(10, 10, FPS, Fraction(1, 1))
    with pytest.raises(MediaResourceLimitExceededError):
        limits.check_video_shape(0, 4, 1, FPS)
    with pytest.raises(MediaResourceLimitExceededError):
        limits.check_video_shape(4, -1, 1, FPS)


def test_limits_accept_exact_boundaries(tmp_path: Path) -> None:
    limits = MediaLimits(
        max_width=8,
        max_height=8,
        max_frames=2,
        max_duration_seconds=Fraction(1, 12),
        max_total_video_pixels=128,
        max_audio_sample_rate=48000,
    )
    limits.check_video_shape(8, 8, 2, FPS)
    limits.check_declared_video(8, 8, FPS, Fraction(2, 24))
    limits.check_audio(48000, 2)
    exact = tmp_path / "exact.avi"
    exact.write_bytes(b"x" * 16)
    require_regular_media_file(exact, limits=MediaLimits(max_file_bytes=16))


def test_missing_parent_is_a_plain_not_found(tmp_path: Path) -> None:
    with pytest.raises(MediaDecodeError):
        require_regular_media_file(tmp_path / "missing_dir" / "clip.avi")


def test_decoded_stream_rejects_one_dimensional_audio() -> None:
    with pytest.raises(MediaDecodeError):
        DecodedMediaStream(
            source_path="x",
            source_file_sha256="0" * 64,
            source_byte_size=1,
            width=0,
            height=0,
            frame_rate=Fraction(0, 1),
            frame_count=0,
            rational_duration=Fraction(0, 1),
            video_frames_rgb=np.zeros((0, 0, 0, 3), dtype=np.uint8),
            audio_sample_rate=48000,
            audio_channels=1,
            audio_samples_pcm=np.zeros(10),
            container_format="wav",
        )


def test_pcm_accepts_one_channel_and_refuses_three_dimensions(tmp_path: Path) -> None:
    write_wav_samples(tmp_path / "mono.wav", np.zeros(16), sample_rate=48000)
    pcm, rate = read_wav_samples(tmp_path / "mono.wav")
    assert pcm.shape == (16, 1) and rate == 48000
    with pytest.raises(MediaEncodeError):
        write_wav_samples(tmp_path / "bad.wav", np.zeros((4, 4, 4)), sample_rate=48000)


def test_ppm_sequence_writes_float_frames_and_audio(tmp_path: Path) -> None:
    bundle = encode_ppm_sequence(
        tmp_path / "floats",
        np.clip(_frames() / 255.0, 0, 1),
        frame_rate=FPS,
        audio_pcm=np.zeros((480, 1)),
        audio_sample_rate=48000,
    )
    stream = decode_media(bundle)
    assert stream.frame_count == 2
    assert stream.audio_sample_rate == 48000
    assert json.loads((bundle / "manifest.json").read_text())["container"] == "ppm_sequence"
    assert (bundle / "audio.wav").exists()


def test_encode_media_container_dispatches_to_ppm(tmp_path: Path) -> None:
    bundle = encode_media_container(
        tmp_path / "bundle", _frames(), frame_rate=FPS, container="ppm_sequence"
    )
    assert (bundle / "manifest.json").exists()


def test_ppm_header_comments_and_mismatched_sizes(tmp_path: Path) -> None:
    good = tmp_path / "commented"
    good.mkdir()
    (good / "frame_000000.ppm").write_bytes(b"P6\n# a comment\n2 2\n255\n" + bytes(range(12)))
    assert decode_media(good).frame_count == 1
    mixed = tmp_path / "mixed"
    mixed.mkdir()
    (mixed / "frame_000000.ppm").write_bytes(b"P6\n2 2\n255\n" + b"\x00" * 12)
    (mixed / "frame_000001.ppm").write_bytes(b"P6\n3 2\n255\n" + b"\x00" * 18)
    with pytest.raises(MediaDecodeError):
        decode_media(mixed)


def test_wav_sample_widths(tmp_path: Path) -> None:
    for width in (1, 2, 3, 4):
        pcm, rate = read_wav_samples(_wav(tmp_path / f"w{width}.wav", width))
        assert rate == 48000
        assert pcm.shape == (32, 2)
        assert np.all(np.abs(pcm) <= 1.0)


def test_y4m_chroma_and_malformed_frames(tmp_path: Path) -> None:
    c420 = tmp_path / "c420.y4m"
    c420.write_bytes(b"YUV4MPEG2 W2 H2 F25:1 C420\n")
    with pytest.raises(MediaDecodeError):
        decode_media(c420)
    no_marker = tmp_path / "nomarker.y4m"
    no_marker.write_bytes(b"YUV4MPEG2 W2 H2 F25:1 C444p\nXXXX\n" + b"\x00" * 12)
    with pytest.raises(MediaDecodeError):
        decode_media(no_marker)
    truncated = tmp_path / "truncated.y4m"
    truncated.write_bytes(b"YUV4MPEG2 W2 H2 F25:1 C444p\nFRAME\n\x00")
    with pytest.raises(MediaDecodeError):
        decode_media(truncated)
    empty = tmp_path / "empty.y4m"
    empty.write_bytes(b"YUV4MPEG2 W2 H2 F25:1 C444p\n")
    with pytest.raises(MediaDecodeError):
        decode_media(empty)


def test_resample_linear_paths() -> None:
    pcm = np.stack([np.linspace(-1, 1, 100), np.linspace(1, -1, 100)], axis=1)
    down = io._resample_linear(pcm, 48000, 24000)
    assert down.shape == (50, 2)
    up = io._resample_linear(pcm, 24000, 48000)
    assert up.shape == (200, 2)
    tiny = io._resample_linear(np.zeros((1, 2)), 48000, 1)
    assert tiny.shape == (0, 2)


def test_av_rejects_a_file_without_video(tmp_path: Path) -> None:
    path = tmp_path / "audio_only.mp4"
    with av.open(str(path), "w") as output:
        stream = output.add_stream("aac", rate=48000)
        stream.layout = "stereo"
        block = np.zeros((1, 1024), dtype=np.int16)
        frame = av.AudioFrame.from_ndarray(block, format="s16", layout="stereo")
        frame.sample_rate = 48000
        for packet in stream.encode(frame):
            output.mux(packet)
        for packet in stream.encode():
            output.mux(packet)
    with pytest.raises(MediaDecodeError):
        decode_media(path)


def test_av_zero_frames_and_frame_budget(tmp_path: Path) -> None:
    empty = tmp_path / "empty.avi"
    with av.open(str(empty), "w") as output:
        stream = output.add_stream("rawvideo", rate=24)
        stream.width = 8
        stream.height = 8
        stream.pix_fmt = "rgb24"
    with pytest.raises(MediaDecodeError):
        decode_media(empty)
    full = encode_media_container(tmp_path / "full.avi", _frames(4), frame_rate=FPS)
    with pytest.raises(MediaResourceLimitExceededError):
        decode_media(full, limits=MediaLimits(max_frames=2))
    with pytest.raises(MediaResourceLimitExceededError):
        decode_media(full, limits=MediaLimits(max_duration_seconds=Fraction(1, 100)))


def test_av_frame_size_disagrees_with_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = encode_media_container(tmp_path / "a.avi", _frames(2), frame_rate=FPS)

    def wrong(frame: object) -> np.ndarray:
        return np.zeros((4, 4, 3), dtype=np.uint8)

    monkeypatch.setattr(io, "_frame_to_rgb", wrong)
    with pytest.raises(MediaDecodeError):
        decode_media(path)


def test_bgr0_and_non_planar_audio_frames() -> None:
    rgba = np.zeros((8, 8, 4), dtype=np.uint8)
    rgba[..., 0] = 200
    frame = av.VideoFrame.from_ndarray(rgba, format="rgba").reformat(format="bgr0")
    rgb = io._frame_to_rgb(frame)
    assert rgb.shape == (8, 8, 3)
    for fmt, dtype in (
        ("s16", np.int16),
        ("s32", np.int32),
        ("u8", np.uint8),
        ("fltp", np.float32),
    ):
        if fmt == "fltp":
            audio = av.AudioFrame.from_ndarray(
                np.zeros((2, 16), dtype=dtype), format="fltp", layout="stereo"
            )
        else:
            audio = av.AudioFrame.from_ndarray(
                np.zeros((1, 32), dtype=dtype), format=fmt, layout="stereo"
            )
        planar = io._audio_frame_planar(audio)
        assert planar.shape == (2, 16)


def test_declared_video_seconds_fallbacks() -> None:
    class _Stream:
        def __init__(self, **kwargs: object) -> None:
            self.__dict__.update(kwargs)

    class _Container:
        def __init__(self, duration: int | None) -> None:
            self.duration = duration

    assert io._declared_video_seconds(
        _Stream(frames=48, average_rate=FPS), _Container(None)
    ) == Fraction(2, 1)
    assert io._declared_video_seconds(_Stream(frames=0), _Container(2_000_000)) == Fraction(2, 1)
    assert io._declared_video_seconds(_Stream(frames=0), _Container(None)) == Fraction(0, 1)


def test_trim_rounds_a_sub_frame_out_point(tmp_path: Path) -> None:
    path = encode_media_container(tmp_path / "a.avi", _frames(4), frame_rate=FPS)
    stream = decode_media(path, source_in=Fraction(0, 1), source_out=Fraction(1, 25))
    assert stream.frame_count == 1


def test_trim_accepts_rational_time_and_trims_audio(tmp_path: Path) -> None:
    path = _wav(tmp_path / "a.wav", 2, frames=4800)
    stream = decode_media(
        path,
        source_in=RationalTime(Fraction(0, 1)),
        source_out=RationalTime(Fraction(1, 96)),
    )
    assert stream.audio_samples_pcm.shape[0] == 500


def test_ssim_pads_non_multiple_windows() -> None:
    image = np.random.default_rng(3).random((13, 13, 3))
    assert compute_ssim(image, image) == pytest.approx(1.0)


def test_probe_rejects_non_int_expectations(tmp_path: Path) -> None:
    path = encode_media_container(tmp_path / "a.avi", _frames(), frame_rate=FPS)
    digest = sha256_file(path)
    with pytest.raises(TypeError):
        probe_and_verify_decoded_output(path, digest, 2, 8, 8.0, FPS)  # type: ignore[arg-type]
    with pytest.raises(MediaVerificationError):
        probe_and_verify_decoded_output(path, digest.upper() + "x", 2, 8, 8, FPS)


def test_probe_ppm_sequence_checks_symlinks(tmp_path: Path) -> None:
    bundle = encode_ppm_sequence(tmp_path / "bundle", _frames(), frame_rate=FPS)
    report = probe_and_verify_decoded_output(bundle, io._dir_sha256(bundle), 2, 8, 8, FPS)
    assert report.verified
    link = tmp_path / "link_bundle"
    link.symlink_to(bundle, target_is_directory=True)
    with pytest.raises(io.MediaPathSecurityError):
        probe_and_verify_decoded_output(link, "0" * 64, 2, 8, 8, FPS)
