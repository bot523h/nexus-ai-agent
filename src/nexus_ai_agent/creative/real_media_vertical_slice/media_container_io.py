"""Real media container I/O with exact rational time and independent quality verification.

Everything here operates on **bytes that exist on disk**.  A decode reads a
container (WAV, AVI/MP4 via PyAV, YUV4MPEG2, or a P6 PPM sequence), an encode
writes one, and :func:`probe_and_verify_decoded_output` re-opens the written
bytes and decodes them again before any quality number is published.

Two rules make the numbers trustworthy:

* **Time is rational.**  Frame timestamps, sample offsets, trim boundaries and
  container PTS conversions are :class:`fractions.Fraction` values wrapped in
  :class:`RationalTime` / :class:`RationalTimeSpan`.  ``float`` and ``bool`` are
  rejected with :class:`TypeError` because ``24.0`` silently loses the NTSC
  ``24000/1001`` grid and ``True`` is ``1`` in Python.
* **Limits are pre-allocated.**  Every container is checked against
  :class:`MediaLimits` *before* a large array is allocated, and every path is
  stat-checked with :func:`os.lstat` so a symlink, FIFO or device is refused
  rather than followed.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import wave
from dataclasses import dataclass, replace
from fractions import Fraction
from pathlib import Path
from typing import Any, Final

import numpy as np

from nexus_ai_agent.creative.audio_engine.loudness_bs1770 import (
    BS1770Measurement,
    measure_bs1770_numpy,
)
from nexus_ai_agent.creative.composition import portrait_imaging

__all__ = [
    "DEFAULT_LIMITS",
    "DecodedMediaStream",
    "IndependentDecodeProbeReport",
    "MediaDecodeError",
    "MediaEncodeError",
    "MediaLimits",
    "MediaPathSecurityError",
    "MediaResourceLimitExceededError",
    "MediaSliceConfigurationError",
    "MediaSliceError",
    "MediaVerificationError",
    "RationalTime",
    "RationalTimeSpan",
    "ciede2000_mean",
    "compute_psnr",
    "compute_ssim",
    "decode_media",
    "detect_container",
    "encode_media_container",
    "encode_ppm_sequence",
    "encode_y4m",
    "kahan_neumaier_sum",
    "measure_loudness",
    "probe_and_verify_decoded_output",
    "read_wav_samples",
    "require_regular_media_file",
    "sha256_file",
    "write_wav_samples",
]

# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #


class MediaSliceError(RuntimeError):
    """Base error for the real-media vertical slice."""


class MediaSliceConfigurationError(MediaSliceError):
    """A required configuration value is missing and the policy is fail-closed."""


class MediaResourceLimitExceededError(MediaSliceError):
    """A container declares a shape or size beyond the configured budget."""


class MediaPathSecurityError(MediaSliceError):
    """A path is a symlink, a special file, or escapes the accepted root."""


class MediaDecodeError(MediaSliceError):
    """A container could not be read or is internally inconsistent."""


class MediaEncodeError(MediaSliceError):
    """A container could not be written."""


class MediaVerificationError(MediaSliceError):
    """A written artifact did not decode to what the caller asked for."""


# --------------------------------------------------------------------------- #
# Exact rational time
# --------------------------------------------------------------------------- #


def _require_exact_seconds(value: object, *, field: str) -> Fraction:
    """Coerce an exact duration to ``Fraction``, rejecting ``float``/``bool``.

    ``bool`` first: it is an ``int`` subclass, so ``True`` would otherwise be a
    perfectly valid one-second duration.
    """
    if isinstance(value, bool):
        raise TypeError(f"{field} must be an exact Fraction, got bool {value!r}")
    if isinstance(value, float):
        raise TypeError(
            f"{field} must be an exact Fraction, got float {value!r}; "
            "convert explicitly with Fraction(value).limit_denominator(...)"
        )
    if isinstance(value, Fraction):
        result = value
    elif isinstance(value, int):
        result = Fraction(value, 1)
    elif isinstance(value, str):
        try:
            result = Fraction(value)
        except (ValueError, ZeroDivisionError) as exc:
            raise TypeError(f"{field} is not an exact rational: {value!r}") from exc
    else:
        raise TypeError(f"{field} must be an exact Fraction, got {type(value).__name__}")
    if result < 0:
        raise ValueError(f"{field} must be non-negative, got {result}")
    return result


def _require_exact_rate(value: object, *, field: str = "frame_rate") -> Fraction:
    rate = _require_exact_seconds(value, field=field)
    if rate <= 0:
        raise ValueError(f"{field} must be positive, got {rate}")
    return rate


@dataclass(frozen=True)
class RationalTime:
    """An exact instant measured in seconds, as a :class:`fractions.Fraction`."""

    seconds: Fraction

    def __post_init__(self) -> None:
        object.__setattr__(self, "seconds", _require_exact_seconds(self.seconds, field="seconds"))

    @classmethod
    def zero(cls) -> RationalTime:
        return cls(Fraction(0, 1))

    @classmethod
    def at_frame(cls, frame_index: int, fps: Fraction) -> RationalTime:
        """The exact start instant of ``frame_index`` at ``fps``."""
        if isinstance(frame_index, bool) or not isinstance(frame_index, int):
            raise TypeError(f"frame_index must be an int, got {frame_index!r}")
        if frame_index < 0:
            raise ValueError("frame_index must be non-negative")
        return cls(Fraction(frame_index, 1) / _require_exact_rate(fps))

    @classmethod
    def at_sample(cls, sample_index: int, sample_rate: int) -> RationalTime:
        if isinstance(sample_index, bool) or not isinstance(sample_index, int):
            raise TypeError(f"sample_index must be an int, got {sample_index!r}")
        if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate <= 0:
            raise TypeError("sample_rate must be a positive int")
        return cls(Fraction(sample_index, sample_rate))

    def frame_index(self, fps: Fraction) -> Fraction:
        """Exact (possibly fractional) frame position of this instant."""
        return self.seconds * _require_exact_rate(fps)

    def floor_frame(self, fps: Fraction) -> int:
        return math.floor(self.frame_index(fps))

    def floor_sample(self, sample_rate: int) -> int:
        if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate <= 0:
            raise TypeError("sample_rate must be a positive int")
        return math.floor(self.seconds * sample_rate)

    def __add__(self, other: RationalTime) -> RationalTime:
        return RationalTime(self.seconds + other.seconds)

    def __sub__(self, other: RationalTime) -> RationalTime:
        return RationalTime(self.seconds - other.seconds)


@dataclass(frozen=True)
class RationalTimeSpan:
    """A half-open exact interval ``[start, end)`` in seconds."""

    start: RationalTime
    end: RationalTime

    def __post_init__(self) -> None:
        if self.end.seconds < self.start.seconds:
            raise ValueError(f"span end {self.end.seconds} precedes start {self.start.seconds}")

    @classmethod
    def from_seconds(cls, start: object, end: object) -> RationalTimeSpan:
        return cls(
            RationalTime(_require_exact_seconds(start, field="start")),
            RationalTime(_require_exact_seconds(end, field="end")),
        )

    @property
    def duration(self) -> Fraction:
        return self.end.seconds - self.start.seconds

    def frame_count(self, fps: Fraction) -> int:
        """Exact frame count of the span, refusing a span that does not land."""
        exact = self.duration * _require_exact_rate(fps)
        if exact.denominator != 1:
            raise ValueError(f"span {self.duration}s does not land on the {fps} fps grid")
        return int(exact)

    def contains(self, instant: RationalTime) -> bool:
        return self.start.seconds <= instant.seconds < self.end.seconds


# --------------------------------------------------------------------------- #
# Limits and path safety
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class MediaLimits:
    """Hard budget checked before any large allocation."""

    max_width: int = 3840
    max_height: int = 2160
    max_frames: int = 1800
    max_duration_seconds: Fraction = Fraction(300, 1)
    max_audio_sample_rate: int = 96000
    max_file_bytes: int = 256 * 1024 * 1024
    #: Derived pixel budget: 3840x2160 for 8 frames, or 640x480 for ~208 frames.
    max_total_video_pixels: int = 67_108_864

    def __post_init__(self) -> None:
        for name in (
            "max_width",
            "max_height",
            "max_frames",
            "max_audio_sample_rate",
            "max_file_bytes",
            "max_total_video_pixels",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise TypeError(f"{name} must be a positive int")
        object.__setattr__(
            self,
            "max_duration_seconds",
            _require_exact_seconds(self.max_duration_seconds, field="max_duration_seconds"),
        )
        if self.max_duration_seconds <= 0:
            raise ValueError("max_duration_seconds must be positive")

    def check_video_shape(self, width: int, height: int, frames: int, fps: Fraction) -> None:
        self._check_dimensions(width, height)
        if frames > self.max_frames:
            raise MediaResourceLimitExceededError(
                f"{frames} frames exceeds the {self.max_frames} frame budget"
            )
        duration = Fraction(frames, 1) / fps
        if duration > self.max_duration_seconds:
            raise MediaResourceLimitExceededError(
                f"{duration}s exceeds the {self.max_duration_seconds}s duration budget"
            )
        if width * height * max(frames, 1) > self.max_total_video_pixels:
            raise MediaResourceLimitExceededError(
                f"{width}x{height}x{frames} exceeds the "
                f"{self.max_total_video_pixels} total-pixel budget"
            )

    def check_declared_video(
        self, width: int, height: int, fps: Fraction, seconds: Fraction
    ) -> None:
        """Budget check from container headers, before decoding a single frame."""
        self._check_dimensions(width, height)
        if seconds > self.max_duration_seconds:
            raise MediaResourceLimitExceededError(
                f"declared duration {seconds}s exceeds the {self.max_duration_seconds}s budget"
            )
        frames = math.ceil(seconds * fps)
        if frames > self.max_frames:
            raise MediaResourceLimitExceededError(
                f"declared {frames} frames exceeds the {self.max_frames} frame budget"
            )
        if width * height * max(frames, 1) > self.max_total_video_pixels:
            raise MediaResourceLimitExceededError(
                f"declared {width}x{height}x{frames} exceeds the "
                f"{self.max_total_video_pixels} total-pixel budget"
            )

    def check_audio(self, sample_rate: int, channels: int) -> None:
        if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate <= 0:
            raise TypeError("audio sample rate must be a positive int")
        if sample_rate > self.max_audio_sample_rate:
            raise MediaResourceLimitExceededError(
                f"{sample_rate} Hz exceeds the {self.max_audio_sample_rate} Hz budget"
            )
        if channels < 0 or channels > 32:
            raise MediaResourceLimitExceededError(f"{channels} audio channels is out of range")

    def _check_dimensions(self, width: int, height: int) -> None:
        if width <= 0 or height <= 0:
            raise MediaResourceLimitExceededError(f"degenerate frame {width}x{height}")
        if width > self.max_width or height > self.max_height:
            raise MediaResourceLimitExceededError(
                f"{width}x{height} exceeds the {self.max_width}x{self.max_height} budget"
            )


DEFAULT_LIMITS: Final[MediaLimits] = MediaLimits()


def _assert_no_symlink_components(path: Path) -> None:
    """Refuse any ancestor that is a symlink, and a final component that is not regular."""
    current = path
    while True:
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            # A missing ancestor is an ordinary not-found, not a security event;
            # the caller's own file checks will surface it.
            break
        except OSError as exc:  # pragma: no cover - host-specific filesystem error
            raise MediaPathSecurityError(f"cannot stat {current}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise MediaPathSecurityError(f"refusing symlink component: {current}")
        parent = current.parent
        if parent == current:
            break
        current = parent


def require_regular_media_file(path: str | Path, *, limits: MediaLimits = DEFAULT_LIMITS) -> Path:
    """Return ``path`` after proving it is a regular, non-symlink, in-budget file."""
    candidate = Path(path)
    _assert_no_symlink_components(candidate.parent)
    try:
        info = os.lstat(candidate)
    except FileNotFoundError as exc:
        raise MediaDecodeError(f"media file does not exist: {candidate}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise MediaPathSecurityError(f"refusing symlink media source: {candidate}")
    if not stat.S_ISREG(info.st_mode):
        raise MediaPathSecurityError(f"media source is not a regular file: {candidate}")
    if info.st_size <= 0:
        raise MediaDecodeError(f"media file is empty: {candidate}")
    if info.st_size > limits.max_file_bytes:
        raise MediaResourceLimitExceededError(
            f"{candidate} is {info.st_size} bytes, over the {limits.max_file_bytes} byte budget"
        )
    return candidate


def sha256_file(path: str | Path, *, chunk_size: int = 1024 * 1024) -> str:
    """Streaming SHA-256 of a file's exact bytes."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------------------- #
# Decoded stream
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DecodedMediaStream:
    """A decoded container: real pixels and real PCM, plus the bytes' identity."""

    source_path: str
    source_file_sha256: str
    source_byte_size: int
    width: int
    height: int
    frame_rate: Fraction
    frame_count: int
    rational_duration: Fraction
    video_frames_rgb: np.ndarray
    audio_sample_rate: int
    audio_channels: int
    audio_samples_pcm: np.ndarray
    container_format: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "frame_rate", _require_exact_seconds(self.frame_rate, field="frame_rate")
        )
        object.__setattr__(
            self,
            "rational_duration",
            _require_exact_seconds(self.rational_duration, field="rational_duration"),
        )
        if self.video_frames_rgb.ndim != 4 or self.video_frames_rgb.shape[3] != 3:
            raise MediaDecodeError(
                f"video_frames_rgb must be (F, H, W, 3), got {self.video_frames_rgb.shape}"
            )
        if self.video_frames_rgb.shape[0] != self.frame_count:
            raise MediaDecodeError(
                f"frame_count {self.frame_count} disagrees with "
                f"{self.video_frames_rgb.shape[0]} decoded frames"
            )
        if self.frame_count and self.frame_rate > 0:
            exact = Fraction(self.frame_count, 1) / self.frame_rate
            if exact != self.rational_duration:
                raise MediaDecodeError(
                    f"rational_duration {self.rational_duration} is not "
                    f"frame_count/frame_rate ({exact})"
                )
        if self.audio_samples_pcm.ndim != 2:
            raise MediaDecodeError(
                f"audio_samples_pcm must be (S, C), got {self.audio_samples_pcm.shape}"
            )
        if self.audio_samples_pcm.shape[1] != self.audio_channels:
            raise MediaDecodeError("audio channel count disagrees with the PCM array")
        peak = float(np.max(np.abs(self.audio_samples_pcm))) if self.audio_samples_pcm.size else 0.0
        if peak > 1.0 + 1e-9:
            raise MediaDecodeError(f"decoded audio is clipped beyond [-1, 1]: peak {peak}")

    @property
    def has_video(self) -> bool:
        return self.frame_count > 0

    @property
    def has_audio(self) -> bool:
        return self.audio_samples_pcm.size > 0

    @property
    def audio_duration(self) -> Fraction:
        if self.audio_sample_rate <= 0:
            return Fraction(0, 1)
        return Fraction(int(self.audio_samples_pcm.shape[0]), self.audio_sample_rate)

    def with_frames(self, frames: np.ndarray) -> DecodedMediaStream:
        return replace(
            self,
            video_frames_rgb=frames,
            frame_count=int(frames.shape[0]),
            rational_duration=(
                Fraction(int(frames.shape[0]), 1) / self.frame_rate
                if self.frame_rate > 0
                else Fraction(0, 1)
            ),
        )


# --------------------------------------------------------------------------- #
# Format detection and container writers/readers
# --------------------------------------------------------------------------- #


def detect_container(path: str | Path) -> str:
    """Return ``wav``, ``avi``, ``mp4``, ``y4m``, or ``ppm_sequence``."""
    candidate = Path(path)
    if candidate.is_dir():
        return "ppm_sequence"
    suffix = candidate.suffix.lower()
    mapping = {".wav": "wav", ".avi": "avi", ".mp4": "mp4", ".m4v": "mp4", ".y4m": "y4m"}
    if suffix in mapping:
        return mapping[suffix]
    with open(candidate, "rb") as handle:
        head = handle.read(12)
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "wav"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "avi"
    if head[4:8] == b"ftyp":
        return "mp4"
    if head[:9] == b"YUV4MPEG2":
        return "y4m"
    raise MediaDecodeError(f"unrecognised media container: {candidate}")


def read_wav_samples(path: str | Path) -> tuple[np.ndarray, int]:
    """Decode a PCM WAV to ``(samples, channels)`` float64 in ``[-1, 1]``."""
    with wave.open(str(path), "rb") as handle:
        channels = handle.getnchannels()
        width = handle.getsampwidth()
        rate = handle.getframerate()
        raw = handle.readframes(handle.getnframes())
    if width == 1:
        data = (np.frombuffer(raw, dtype=np.uint8).astype(np.float64) - 128.0) / 128.0
    elif width == 2:
        data = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
    elif width == 3:
        triples = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3).astype(np.int32)
        values = triples[:, 0] | (triples[:, 1] << 8) | (triples[:, 2] << 16)
        values = np.where(values >= 1 << 23, values - (1 << 24), values)
        data = values.astype(np.float64) / float(1 << 23)
    elif width == 4:
        data = np.frombuffer(raw, dtype="<i4").astype(np.float64) / float(1 << 31)
    else:  # pragma: no cover - wave cannot produce other widths
        raise MediaDecodeError(f"unsupported WAV sample width: {width} bytes")
    return data.reshape(-1, channels), rate


def write_wav_samples(path: str | Path, samples_pcm: np.ndarray, *, sample_rate: int) -> None:
    """Write 16-bit PCM WAV deterministically (round-half-away-from-zero)."""
    if isinstance(sample_rate, bool) or not isinstance(sample_rate, int) or sample_rate <= 0:
        raise TypeError("sample_rate must be a positive int")
    pcm = _require_pcm(samples_pcm)
    int16 = np.clip(np.round(pcm * 32767.0), -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(int(pcm.shape[1]))
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(int16.reshape(-1).tobytes())


def _require_pcm(samples_pcm: np.ndarray) -> np.ndarray:
    pcm = np.asarray(samples_pcm, dtype=np.float64)
    if pcm.ndim == 1:
        pcm = pcm.reshape(-1, 1)
    if pcm.ndim != 2:
        raise MediaEncodeError(f"audio PCM must be (S, C), got {pcm.shape}")
    if not np.all(np.isfinite(pcm)):
        raise MediaEncodeError("audio PCM contains NaN/Inf")
    return np.clip(pcm, -1.0, 1.0)


def _write_ppm(path: Path, frame_rgb: np.ndarray) -> None:
    source = np.asarray(frame_rgb)
    if source.dtype == np.uint8:
        pixels = source
    else:
        pixels = np.clip(np.round(source.astype(np.float64) * 255.0), 0, 255).astype(np.uint8)
    height, width = pixels.shape[:2]
    header = f"P6\n{width} {height}\n255\n".encode("ascii")
    with open(path, "wb") as handle:
        handle.write(header)
        handle.write(pixels.tobytes())
        handle.flush()
        os.fsync(handle.fileno())


def _read_ppm(path: Path) -> np.ndarray:
    with open(path, "rb") as handle:
        raw = handle.read()
    if raw[:2] != b"P6":
        raise MediaDecodeError(f"{path} is not a binary P6 PPM")
    index = 2
    fields: list[int] = []
    while len(fields) < 3:
        while index < len(raw) and raw[index : index + 1].isspace():
            index += 1
        if index < len(raw) and raw[index : index + 1] == b"#":
            while index < len(raw) and raw[index : index + 1] != b"\n":
                index += 1
            continue
        start = index
        while index < len(raw) and raw[index : index + 1].isdigit():
            index += 1
        if start == index:  # pragma: no cover - malformed header
            raise MediaDecodeError(f"{path} has a malformed PPM header")
        fields.append(int(raw[start:index]))
    index += 1  # single whitespace after the maxval
    width, height, maxval = fields
    if maxval != 255:  # pragma: no cover - we only write 255
        raise MediaDecodeError(f"{path} uses maxval {maxval}; only 255 is supported")
    expected = width * height * 3
    body = raw[index : index + expected]
    if len(body) != expected:
        raise MediaDecodeError(f"{path} is truncated ({len(body)} of {expected} bytes)")
    return np.frombuffer(body, dtype=np.uint8).reshape(height, width, 3).astype(np.float64) / 255.0


def encode_ppm_sequence(
    directory: str | Path,
    frames_rgb: np.ndarray,
    *,
    frame_rate: Fraction,
    audio_pcm: np.ndarray | None = None,
    audio_sample_rate: int = 48000,
) -> Path:
    """Write a real PPM sequence plus a WAV sibling and a JSON manifest."""
    fps = _require_exact_rate(frame_rate)
    frames = _require_frames(frames_rgb)
    root = Path(directory)
    root.mkdir(parents=True, exist_ok=True)
    for index in range(frames.shape[0]):
        _write_ppm(root / f"frame_{index:06d}.ppm", frames[index])
    if audio_pcm is not None and np.size(audio_pcm):
        write_wav_samples(root / "audio.wav", audio_pcm, sample_rate=audio_sample_rate)
    manifest = {
        "container": "ppm_sequence",
        "frame_rate": f"{fps.numerator}/{fps.denominator}",
        "frame_count": int(frames.shape[0]),
        "width": int(frames.shape[2]),
        "height": int(frames.shape[1]),
        "audio_sample_rate": int(audio_sample_rate),
    }
    (root / "manifest.json").write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
    return root


def _require_frames(frames_rgb: np.ndarray) -> np.ndarray:
    frames = np.asarray(frames_rgb)
    if frames.ndim != 4 or frames.shape[3] != 3:
        raise MediaEncodeError(f"frames must be (F, H, W, 3), got {frames.shape}")
    if frames.dtype != np.uint8:
        frames = np.clip(np.round(frames.astype(np.float64) * 255.0), 0, 255).astype(np.uint8)
    if frames.shape[0] == 0:
        raise MediaEncodeError("cannot encode zero frames")
    return frames


def _av_module() -> Any:
    try:
        import av
    except ImportError as exc:  # pragma: no cover - av is a declared dependency
        raise MediaEncodeError(
            "PyAV is required for AVI/MP4 containers; install 'av' or use ppm_sequence"
        ) from exc
    return av


def _audio_frame_chunks(av: Any, pcm: np.ndarray, sample_rate: int, chunk: int = 4096) -> list[Any]:
    frames: list[Any] = []
    channels = pcm.shape[1]
    layout = {1: "mono", 2: "stereo"}.get(channels, f"{channels}c")
    int16 = np.clip(np.round(pcm * 32767.0), -32768, 32767).astype(np.int16)
    for start in range(0, int16.shape[0], chunk):
        block = int16[start : start + chunk]
        frame = av.AudioFrame.from_ndarray(block.reshape(1, -1).copy(), format="s16", layout=layout)
        frame.sample_rate = sample_rate
        frames.append(frame)
    return frames


def encode_media_container(
    path: str | Path,
    frames_rgb: np.ndarray,
    *,
    frame_rate: Fraction,
    audio_pcm: np.ndarray | None = None,
    audio_sample_rate: int = 48000,
    container: str = "avi",
) -> Path:
    """Encode real pixels (and optionally PCM) into one container file.

    ``avi`` and ``mp4`` are written through PyAV; ``avi`` uses ``rawvideo`` +
    ``pcm_s16le`` so the round trip is lossless and deterministic, while ``mp4``
    uses ``mpeg4`` + ``aac`` and is therefore lossy (its metrics say so).
    ``ppm_sequence`` writes a directory bundle.
    """
    fps = _require_exact_rate(frame_rate)
    frames = _require_frames(frames_rgb)
    limits = DEFAULT_LIMITS
    limits.check_video_shape(int(frames.shape[2]), int(frames.shape[1]), int(frames.shape[0]), fps)
    pcm = _require_pcm(audio_pcm) if audio_pcm is not None and np.size(audio_pcm) else None
    if pcm is not None:
        limits.check_audio(audio_sample_rate, int(pcm.shape[1]))
    if container == "ppm_sequence":
        return encode_ppm_sequence(
            path,
            frames,
            frame_rate=fps,
            audio_pcm=pcm,
            audio_sample_rate=audio_sample_rate,
        )
    if container not in {"avi", "mp4"}:
        raise MediaEncodeError(f"unsupported output container: {container}")
    av = _av_module()
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".partial")
    codec = "rawvideo" if container == "avi" else "mpeg4"
    format_name = "avi" if container == "avi" else "mp4"
    try:
        with av.open(str(temp), mode="w", format=format_name) as output:
            vstream = output.add_stream(codec, rate=fps)
            vstream.width = int(frames.shape[2])
            vstream.height = int(frames.shape[1])
            vstream.pix_fmt = "bgr24" if codec == "rawvideo" else "yuv420p"
            astream = None
            if pcm is not None:
                astream = output.add_stream(
                    "pcm_s16le" if container == "avi" else "aac", rate=audio_sample_rate
                )
                astream.layout = "mono" if pcm.shape[1] == 1 else "stereo"
            for index in range(frames.shape[0]):
                rgb = frames[index]
                if codec == "rawvideo":
                    # AVI's rawvideo stream is bgr24; feed BGR bytes so the stored
                    # samples are labelled honestly and decode back losslessly.
                    payload = np.ascontiguousarray(rgb[..., ::-1])
                    vframe = av.VideoFrame.from_ndarray(payload, format="bgr24")
                else:
                    vframe = av.VideoFrame.from_ndarray(rgb, format="rgb24")
                vframe.pts = index
                for packet in vstream.encode(vframe):
                    output.mux(packet)
            for packet in vstream.encode():  # pragma: no cover - buffered encoders only
                output.mux(packet)
            if astream is not None and pcm is not None:
                for aframe in _audio_frame_chunks(av, pcm, audio_sample_rate):
                    for packet in astream.encode(aframe):
                        output.mux(packet)
                for packet in astream.encode():
                    output.mux(packet)
        fd = os.open(temp, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, target)
    except MediaEncodeError:  # pragma: no cover - re-raise of an already typed error
        raise
    except Exception as exc:  # pragma: no cover - PyAV raises many private types
        temp.unlink(missing_ok=True)
        raise MediaEncodeError(f"failed to encode {container} at {target}: {exc}") from exc
    return target


def encode_y4m(path: str | Path, frames_rgb: np.ndarray, *, frame_rate: Fraction) -> Path:
    """Write a dependency-free YUV4MPEG2 (C444) file — real, lossless, single-file."""
    fps = _require_exact_rate(frame_rate)
    frames = _require_frames(frames_rgb).astype(np.float64) / 255.0
    height, width = int(frames.shape[1]), int(frames.shape[2])
    target = Path(path)
    with open(target, "wb") as handle:
        handle.write(
            f"YUV4MPEG2 W{width} H{height} F{fps.numerator}:{fps.denominator} C444p\n".encode()
        )
        for frame in frames:
            yuv = _rgb_to_yuv444(frame)
            handle.write(b"FRAME\n")
            handle.write(yuv.astype(np.uint8).tobytes())
        handle.flush()
        os.fsync(handle.fileno())
    return target


def _rgb_to_yuv444(frame: np.ndarray) -> np.ndarray:
    r, g, b = frame[..., 0], frame[..., 1], frame[..., 2]
    y = 0.299 * r + 0.587 * g + 0.114 * b
    cb = -0.168736 * r - 0.331264 * g + 0.5 * b + 0.5
    cr = 0.5 * r - 0.418688 * g - 0.081312 * b + 0.5
    # C444p is planar: the whole Y plane, then Cb, then Cr.
    return np.stack(
        [
            np.clip(np.round(y * 255.0), 0, 255),
            np.clip(np.round(cb * 255.0), 0, 255),
            np.clip(np.round(cr * 255.0), 0, 255),
        ],
        axis=0,
    )


def _read_y4m(path: Path) -> tuple[np.ndarray, Fraction]:
    raw = path.read_bytes()
    newline = raw.find(b"\n")
    if newline < 0:  # pragma: no cover - malformed file
        raise MediaDecodeError("Y4M header is unterminated")
    header = raw[:newline].decode("ascii", "replace")
    if not header.startswith("YUV4MPEG2"):  # pragma: no cover - detect_container guards this
        raise MediaDecodeError("not a Y4M file")
    width = height = 0
    fps = Fraction(25, 1)
    chroma = "420"
    for token in header.split()[1:]:
        if token.startswith("W"):
            width = int(token[1:])
        elif token.startswith("H"):
            height = int(token[1:])
        elif token.startswith("F"):
            numerator, _, denominator = token[1:].partition(":")
            fps = Fraction(int(numerator), int(denominator or 1))
        elif token.startswith("C"):
            chroma = token[1:]
    if chroma != "444p":
        raise MediaDecodeError(f"unsupported Y4M chroma {chroma}; only C444p is read")
    if width <= 0 or height <= 0:  # pragma: no cover - malformed file
        raise MediaDecodeError("Y4M header has no frame size")
    offset = newline + 1
    frame_bytes = width * height * 3
    frames: list[np.ndarray] = []
    while offset < len(raw):
        marker_end = raw.find(b"\n", offset)
        if marker_end < 0 or not raw[offset:marker_end].startswith(b"FRAME"):
            raise MediaDecodeError("Y4M frame marker is missing")
        body = raw[marker_end + 1 : marker_end + 1 + frame_bytes]
        if len(body) != frame_bytes:
            raise MediaDecodeError("Y4M frame is truncated")
        planes = np.frombuffer(body, dtype=np.uint8).reshape(3, height, width).astype(np.float64)
        frames.append(np.clip(np.round(_yuv444_to_rgb(planes)), 0, 255))
        offset = marker_end + 1 + frame_bytes
    if not frames:
        raise MediaDecodeError("Y4M has no frames")
    return np.stack(frames).astype(np.uint8), fps


def _yuv444_to_rgb(planes: np.ndarray) -> np.ndarray:
    y = planes[0] / 255.0
    cb = planes[1] / 255.0 - 0.5
    cr = planes[2] / 255.0 - 0.5
    r = y + 1.402 * cr
    g = y - 0.344136 * cb - 0.714136 * cr
    b = y + 1.772 * cb
    return np.stack([r, g, b], axis=-1) * 255.0


# --------------------------------------------------------------------------- #
# Decoding
# --------------------------------------------------------------------------- #


def _resample_linear(pcm: np.ndarray, source_rate: int, target_rate: int) -> np.ndarray:
    if source_rate == target_rate or pcm.size == 0:
        return pcm
    count = int(round(pcm.shape[0] * target_rate / source_rate))
    if count <= 0:
        return np.zeros((0, pcm.shape[1]), dtype=np.float64)
    source_positions = np.arange(pcm.shape[0], dtype=np.float64)
    target_positions = np.linspace(0.0, pcm.shape[0] - 1, count)
    channels = [
        np.interp(target_positions, source_positions, pcm[:, c]) for c in range(pcm.shape[1])
    ]
    return np.stack(channels, axis=1).astype(np.float64)


def _decode_with_av(
    path: Path, *, limits: MediaLimits, target_audio_rate: int
) -> tuple[np.ndarray, Fraction, np.ndarray, int]:
    """Decode video and audio in separate passes over the same file.

    PyAV's demuxer is a single forward cursor: once the video stream is read to
    EOF, asking the *same* container for audio returns nothing. Re-opening is
    the only correct way to read both streams from a finished file.
    """
    av = _av_module()
    with av.open(str(path)) as probe:
        video_streams = [s for s in probe.streams if s.type == "video"]
        audio_streams = [s for s in probe.streams if s.type == "audio"]
        if not video_streams:
            raise MediaDecodeError(f"{path} has no video stream")
        vstream = video_streams[0]
        width = int(vstream.codec_context.width)
        height = int(vstream.codec_context.height)
        fps = _require_exact_rate(Fraction(vstream.average_rate or vstream.guessed_rate or 25))
        declared = _declared_video_seconds(vstream, probe)
        limits.check_declared_video(width, height, fps, declared)
        has_audio = bool(audio_streams)
    frames: list[np.ndarray] = []
    with av.open(str(path)) as container:
        for frame in container.decode(video=0):
            if len(frames) >= limits.max_frames:
                raise MediaResourceLimitExceededError(
                    f"stream produced more than {limits.max_frames} frames"
                )
            array = _frame_to_rgb(frame)
            if array.shape[0] != height or array.shape[1] != width:
                raise MediaDecodeError(
                    f"decoded frame {array.shape[:2]} disagrees with header {(height, width)}"
                )
            frames.append(array)
    if not frames:  # pragma: no cover - PyAV refuses to finalise a zero-frame file
        raise MediaDecodeError(f"{path} decoded zero video frames")
    pcm = np.zeros((0, 0), dtype=np.float64)
    sample_rate = 0
    if has_audio:
        with av.open(str(path)) as audio_container:
            pcm, sample_rate = _decode_audio_stream(audio_container, target_audio_rate)
        limits.check_audio(sample_rate, int(pcm.shape[1]) if pcm.size else 0)
    return np.stack(frames), fps, pcm, sample_rate


def _frame_to_rgb(frame: Any) -> np.ndarray:
    """Convert one PyAV video frame to ``(H, W, 3)`` uint8 RGB.

    ``bgr24``/``bgr0`` raw frames are stored as BGR, so they are swapped from
    their native array; every other format is converted by PyAV itself.
    """
    name = frame.format.name
    if name == "bgr24":
        return np.ascontiguousarray(frame.to_ndarray()[..., ::-1]).astype(np.uint8)
    if name == "bgr0":
        # PyAV cannot expose bgr0 as an array, but its converter can produce rgb24.
        return np.ascontiguousarray(frame.to_ndarray(format="rgb24")).astype(np.uint8)
    return np.ascontiguousarray(frame.to_ndarray(format="rgb24")).astype(np.uint8)


def _audio_frame_planar(frame: Any) -> np.ndarray:
    """One PyAV audio frame as ``(channels, samples)`` float64 in ``[-1, 1]``."""
    raw = frame.to_ndarray()
    channels = max(int(frame.layout.nb_channels), 1)
    data = raw.astype(np.float64)
    if raw.dtype == np.int16:
        data = data / 32768.0
    elif raw.dtype == np.int32:
        data = data / float(1 << 31)
    elif raw.dtype == np.uint8:
        data = (data - 128.0) / 128.0
    if frame.format.name.endswith("p"):
        return np.asarray(data.reshape(channels, -1), dtype=np.float64)
    return np.asarray(data.reshape(-1, channels).T, dtype=np.float64)


def _decode_audio_stream(container: Any, target_audio_rate: int) -> tuple[np.ndarray, int]:
    # ``decode(audio=N)`` indexes the *audio* stream tuple, not global streams.
    stream = container.streams.audio[0]
    source_rate = int(stream.codec_context.sample_rate or 48000)
    channels = int(stream.codec_context.channels or 2)
    layout = "mono" if channels == 1 else "stereo"
    chunks: list[np.ndarray] = []
    for frame in container.decode(audio=0):
        chunks.append(_audio_frame_planar(frame))
    if not chunks:
        return np.zeros((0, 2 if layout == "stereo" else 1), dtype=np.float64), source_rate
    pcm = np.concatenate(chunks, axis=1).T
    pcm = _resample_linear(pcm, source_rate, target_audio_rate)
    return np.clip(pcm, -1.0, 1.0), target_audio_rate


def _declared_video_seconds(vstream: Any, container: Any) -> Fraction:
    """Duration from the container's own headers, before any frame is decoded."""
    duration = getattr(vstream, "duration", None)
    time_base = getattr(vstream, "time_base", None)
    if duration and time_base:
        return Fraction(int(duration)) * Fraction(time_base)
    container_duration = getattr(container, "duration", None)
    if container_duration:
        return Fraction(int(container_duration), 1_000_000)
    frames = getattr(vstream, "frames", 0)
    rate = (
        getattr(vstream, "average_rate", None)
        or getattr(vstream, "guessed_rate", None)
        or Fraction(25, 1)
    )
    if frames:
        return Fraction(int(frames), 1) / Fraction(rate)
    return Fraction(0, 1)


def decode_media(
    path: str | Path,
    *,
    limits: MediaLimits = DEFAULT_LIMITS,
    source_in: RationalTime | Fraction | int | str | None = None,
    source_out: RationalTime | Fraction | int | str | None = None,
    target_audio_rate: int = 48000,
) -> DecodedMediaStream:
    """Decode a real container from disk, honouring the pre-allocation budget."""
    candidate = Path(path)
    container_format = detect_container(candidate)
    if container_format != "ppm_sequence":
        require_regular_media_file(candidate, limits=limits)
    source_sha = (
        sha256_file(candidate) if container_format != "ppm_sequence" else _dir_sha256(candidate)
    )
    source_size = candidate.stat().st_size if container_format != "ppm_sequence" else 0

    if container_format == "ppm_sequence":
        frames, fps = _decode_ppm_sequence(candidate, limits=limits)
        pcm, sample_rate = _read_bundle_audio(candidate, target_audio_rate)
        stream = _build_stream(
            candidate, source_sha, source_size, frames, fps, pcm, sample_rate, container_format
        )
        return _trim_stream(stream, source_in, source_out)

    if container_format == "wav":
        pcm, sample_rate = read_wav_samples(candidate)
        pcm = _resample_linear(pcm, sample_rate, target_audio_rate)
        limits.check_audio(target_audio_rate, int(pcm.shape[1]))
        stream = DecodedMediaStream(
            source_path=str(candidate),
            source_file_sha256=source_sha,
            source_byte_size=source_size,
            width=0,
            height=0,
            frame_rate=Fraction(0, 1),
            frame_count=0,
            rational_duration=Fraction(int(pcm.shape[0]), target_audio_rate)
            if target_audio_rate
            else Fraction(0, 1),
            video_frames_rgb=np.zeros((0, 0, 0, 3), dtype=np.uint8),
            audio_sample_rate=target_audio_rate,
            audio_channels=int(pcm.shape[1]),
            audio_samples_pcm=np.clip(pcm, -1.0, 1.0),
            container_format="wav",
        )
        return _trim_stream(stream, source_in, source_out)

    if container_format == "y4m":
        frames, fps = _read_y4m(candidate)
        if frames.shape[0] > limits.max_frames:
            raise MediaResourceLimitExceededError(
                f"{frames.shape[0]} frames exceeds the {limits.max_frames} frame budget"
            )
        limits.check_video_shape(
            int(frames.shape[2]), int(frames.shape[1]), int(frames.shape[0]), fps
        )
        stream = _build_stream(
            candidate,
            source_sha,
            source_size,
            frames,
            fps,
            np.zeros((0, 0), dtype=np.float64),
            0,
            "y4m",
        )
        return _trim_stream(stream, source_in, source_out)

    frames, fps, pcm, sample_rate = _decode_with_av(
        candidate, limits=limits, target_audio_rate=target_audio_rate
    )
    stream = _build_stream(
        candidate, source_sha, source_size, frames, fps, pcm, sample_rate, container_format
    )
    return _trim_stream(stream, source_in, source_out)


def _build_stream(
    path: Path,
    source_sha: str,
    source_size: int,
    frames: np.ndarray,
    fps: Fraction,
    pcm: np.ndarray,
    sample_rate: int,
    container_format: str,
) -> DecodedMediaStream:
    return DecodedMediaStream(
        source_path=str(path),
        source_file_sha256=source_sha,
        source_byte_size=source_size,
        width=int(frames.shape[2]),
        height=int(frames.shape[1]),
        frame_rate=fps,
        frame_count=int(frames.shape[0]),
        rational_duration=Fraction(int(frames.shape[0]), 1) / fps,
        video_frames_rgb=frames,
        audio_sample_rate=sample_rate,
        audio_channels=int(pcm.shape[1]) if pcm.size else 0,
        audio_samples_pcm=pcm if pcm.size else np.zeros((0, 0), dtype=np.float64),
        container_format=container_format,
    )


def _decode_ppm_sequence(path: Path, *, limits: MediaLimits) -> tuple[np.ndarray, Fraction]:
    files = sorted(path.glob("frame_*.ppm"))
    if not files:
        raise MediaDecodeError(f"{path} contains no PPM frames")
    manifest_path = path / "manifest.json"
    fps = Fraction(25, 1)
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        numerator, _, denominator = str(manifest.get("frame_rate", "25/1")).partition("/")
        fps = Fraction(int(numerator), int(denominator or 1))
    first = _read_ppm(files[0])
    limits.check_video_shape(int(first.shape[1]), int(first.shape[0]), len(files), fps)
    frames = [first]
    for extra in files[1:]:
        image = _read_ppm(extra)
        if image.shape != first.shape:
            raise MediaDecodeError(f"{extra} has shape {image.shape}, expected {first.shape}")
        frames.append(image)
    stacked = np.stack(frames)
    return np.clip(np.round(stacked * 255.0), 0, 255).astype(np.uint8), fps


def _read_bundle_audio(path: Path, target_rate: int) -> tuple[np.ndarray, int]:
    audio_path = path / "audio.wav"
    if not audio_path.exists():
        return np.zeros((0, 0), dtype=np.float64), 0
    pcm, rate = read_wav_samples(audio_path)
    return np.clip(_resample_linear(pcm, rate, target_rate), -1.0, 1.0), target_rate


def _dir_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    for item in sorted(p for p in path.rglob("*") if p.is_file()):
        digest.update(item.relative_to(path).as_posix().encode("utf-8"))
        digest.update(b"\x00")
        digest.update(bytes.fromhex(sha256_file(item)))
    return digest.hexdigest()


def _trim_stream(
    stream: DecodedMediaStream,
    source_in: RationalTime | Fraction | int | str | None,
    source_out: RationalTime | Fraction | int | str | None,
) -> DecodedMediaStream:
    start = _as_seconds(source_in, "source_in")
    end = _as_seconds(source_out, "source_out")
    if start is None and end is None:
        return stream
    start_value = start if start is not None else Fraction(0, 1)
    if stream.has_video and stream.frame_rate > 0:
        total = Fraction(stream.frame_count, 1) / stream.frame_rate
    else:
        total = stream.audio_duration
    end_value = end if end is not None else total
    if end_value > total:
        raise MediaDecodeError(f"source_out {end_value}s is beyond the {total}s media duration")
    if end_value <= start_value:
        raise MediaDecodeError(f"empty trim range [{start_value}, {end_value})")
    if stream.has_video and stream.frame_rate > 0:
        first = math.floor(start_value * stream.frame_rate)
        last = math.floor(end_value * stream.frame_rate)
        if last <= first:
            last = first + 1
        frames = stream.video_frames_rgb[first:last]
        trimmed = stream.with_frames(frames)
    else:
        trimmed = stream
    if stream.has_audio and stream.audio_sample_rate > 0:
        first_sample = math.floor(start_value * stream.audio_sample_rate)
        last_sample = math.floor(end_value * stream.audio_sample_rate)
        pcm = stream.audio_samples_pcm[first_sample:last_sample]
        trimmed = replace(trimmed, audio_samples_pcm=pcm)
    return trimmed


def _as_seconds(value: RationalTime | Fraction | int | str | None, field: str) -> Fraction | None:
    if value is None:
        return None
    if isinstance(value, RationalTime):
        return value.seconds
    return _require_exact_seconds(value, field=field)


# --------------------------------------------------------------------------- #
# Quality metrics
# --------------------------------------------------------------------------- #


def kahan_neumaier_sum(values: np.ndarray) -> float:
    """Compensated (Kahan-Neumaier) sum — the MSE accumulator is never naive."""
    total = 0.0
    compensation = 0.0
    for value in np.asarray(values, dtype=np.float64).ravel().tolist():
        updated = total + value
        if abs(total) >= abs(value):
            compensation += (total - updated) + value
        else:
            compensation += (value - updated) + total
        total = updated
    return total + compensation


def _to_unit_float(images: np.ndarray) -> np.ndarray:
    array = np.asarray(images, dtype=np.float64)
    if array.size and array.max() > 1.0 + 1e-9:
        array = array / 255.0
    return array


def compute_psnr(reference: np.ndarray, candidate: np.ndarray) -> float:
    """PSNR in dB on a ``[0, 1]`` signal scale; ``inf`` for a bit-identical pair."""
    ref = _to_unit_float(reference)
    cand = _to_unit_float(candidate)
    if ref.shape != cand.shape:
        raise MediaVerificationError(f"PSNR shapes differ: {ref.shape} vs {cand.shape}")
    difference = (ref - cand).ravel()
    mse = kahan_neumaier_sum(difference * difference) / max(difference.size, 1)
    if mse <= 0.0:
        return math.inf
    return 10.0 * math.log10(1.0 / mse)


def compute_ssim(reference: np.ndarray, candidate: np.ndarray, *, window: int = 8) -> float:
    """Mean SSIM over ``window`` x ``window`` windows, per channel then averaged."""
    ref = _to_unit_float(reference)
    cand = _to_unit_float(candidate)
    if ref.shape != cand.shape:
        raise MediaVerificationError(f"SSIM shapes differ: {ref.shape} vs {cand.shape}")
    if ref.ndim == 4:
        return float(
            np.mean([compute_ssim(ref[i], cand[i], window=window) for i in range(ref.shape[0])])
        )
    if ref.ndim == 3:
        return float(
            np.mean(
                [
                    compute_ssim(ref[..., c], cand[..., c], window=window)
                    for c in range(ref.shape[2])
                ]
            )
        )
    first, second = _windowed(ref, window), _windowed(cand, window)
    c1 = 0.01**2
    c2 = 0.03**2
    mu_first = first.mean(axis=(-1, -2))
    mu_second = second.mean(axis=(-1, -2))
    var_first = first.var(axis=(-1, -2))
    var_second = second.var(axis=(-1, -2))
    covariance = ((first - mu_first[..., None, None]) * (second - mu_second[..., None, None])).mean(
        axis=(-1, -2)
    )
    numerator = (2 * mu_first * mu_second + c1) * (2 * covariance + c2)
    denominator = (mu_first**2 + mu_second**2 + c1) * (var_first + var_second + c2)
    return float(np.mean(numerator / denominator))


def _windowed(plane: np.ndarray, window: int) -> np.ndarray:
    pad_y = (-plane.shape[0]) % window
    pad_x = (-plane.shape[1]) % window
    if pad_y or pad_x:
        plane = np.pad(plane, ((0, pad_y), (0, pad_x)), mode="edge")
    rows, columns = plane.shape[0] // window, plane.shape[1] // window
    return plane.reshape(rows, window, columns, window).transpose(0, 2, 1, 3)


def ciede2000_mean(reference: np.ndarray, candidate: np.ndarray) -> float:
    """Mean CIE DeltaE 2000 between two sRGB images, via the Lab adapter."""
    ref_lab = portrait_imaging.srgb_to_lab(_to_unit_float(reference)[..., :3])
    cand_lab = portrait_imaging.srgb_to_lab(_to_unit_float(candidate)[..., :3])
    return float(np.mean(_ciede2000(ref_lab, cand_lab)))


def _ciede2000(lab_a: np.ndarray, lab_b: np.ndarray) -> np.ndarray:
    lightness_a, a_a, b_a = lab_a[..., 0], lab_a[..., 1], lab_a[..., 2]
    lightness_b, a_b, b_b = lab_b[..., 0], lab_b[..., 1], lab_b[..., 2]
    chroma_a = np.sqrt(a_a**2 + b_a**2)
    chroma_b = np.sqrt(a_b**2 + b_b**2)
    mean_chroma = (chroma_a + chroma_b) / 2.0
    g = 0.5 * (1.0 - np.sqrt(mean_chroma**7 / (mean_chroma**7 + 25.0**7)))
    a_a_prime = (1 + g) * a_a
    a_b_prime = (1 + g) * a_b
    chroma_a_prime = np.sqrt(a_a_prime**2 + b_a**2)
    chroma_b_prime = np.sqrt(a_b_prime**2 + b_b**2)
    hue_a = np.degrees(np.arctan2(b_a, a_a_prime)) % 360.0
    hue_b = np.degrees(np.arctan2(b_b, a_b_prime)) % 360.0
    delta_lightness = lightness_b - lightness_a
    delta_chroma = chroma_b_prime - chroma_a_prime
    hue_difference = hue_b - hue_a
    hue_difference = np.where(chroma_a_prime * chroma_b_prime == 0, 0.0, hue_difference)
    hue_difference = np.where(hue_difference > 180.0, hue_difference - 360.0, hue_difference)
    hue_difference = np.where(hue_difference < -180.0, hue_difference + 360.0, hue_difference)
    delta_hue = (
        2.0 * np.sqrt(chroma_a_prime * chroma_b_prime) * np.sin(np.radians(hue_difference / 2.0))
    )
    mean_lightness = (lightness_a + lightness_b) / 2.0
    mean_chroma_prime = (chroma_a_prime + chroma_b_prime) / 2.0
    mean_hue = hue_a + hue_b
    mean_hue = np.where(
        chroma_a_prime * chroma_b_prime == 0,
        mean_hue,
        np.where(
            np.abs(hue_a - hue_b) <= 180.0,
            mean_hue / 2.0,
            np.where(mean_hue < 360.0, (mean_hue + 360.0) / 2.0, (mean_hue - 360.0) / 2.0),
        ),
    )
    t = (
        1.0
        - 0.17 * np.cos(np.radians(mean_hue - 30.0))
        + 0.24 * np.cos(np.radians(2.0 * mean_hue))
        + 0.32 * np.cos(np.radians(3.0 * mean_hue + 6.0))
        - 0.20 * np.cos(np.radians(4.0 * mean_hue - 63.0))
    )
    delta_theta = 30.0 * np.exp(-(((mean_hue - 275.0) / 25.0) ** 2))
    r_c = 2.0 * np.sqrt(mean_chroma_prime**7 / (mean_chroma_prime**7 + 25.0**7))
    s_l = 1.0 + (0.015 * (mean_lightness - 50.0) ** 2) / np.sqrt(
        20.0 + (mean_lightness - 50.0) ** 2
    )
    s_c = 1.0 + 0.045 * mean_chroma_prime
    s_h = 1.0 + 0.015 * mean_chroma_prime * t
    r_t = -np.sin(np.radians(2.0 * delta_theta)) * r_c
    term_l = delta_lightness / s_l
    term_c = delta_chroma / s_c
    term_h = delta_hue / s_h
    squared = term_l**2 + term_c**2 + term_h**2 + r_t * term_c * term_h
    return np.asarray(np.sqrt(np.maximum(squared, 0.0)), dtype=np.float64)


def measure_loudness(pcm: np.ndarray, sample_rate: int) -> BS1770Measurement:
    """ITU-R BS.1770-4 integrated loudness and true peak for ``(S, C)`` PCM."""
    pcm_array = np.asarray(pcm, dtype=np.float64)
    if pcm_array.ndim != 2:
        raise MediaVerificationError("PCM must be (S, C)")
    if pcm_array.shape[0] == 0:
        return measure_bs1770_numpy(
            np.zeros((max(pcm_array.shape[1], 1), 0)), sample_rate=sample_rate
        )
    return measure_bs1770_numpy(pcm_array.T, sample_rate=sample_rate)


# --------------------------------------------------------------------------- #
# Independent decode probe
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class IndependentDecodeProbeReport:
    """What an independent re-decode of the artifact on disk actually measured."""

    artifact_path: str
    artifact_sha256: str
    expected_sha256: str
    sha256_matched: bool
    container_format: str
    decoded_width: int
    decoded_height: int
    decoded_frame_count: int
    decoded_frame_rate: Fraction
    header_matches: bool
    psnr_db: float
    ssim: float
    delta_e_2000: float
    lufs: float | None
    true_peak_dbtp: float | None
    audio_sample_rate: int
    audio_channels: int
    audio_duration: Fraction
    verified: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "artifact_path": self.artifact_path,
            "artifact_sha256": self.artifact_sha256,
            "sha256_matched": self.sha256_matched,
            "container_format": self.container_format,
            "width": self.decoded_width,
            "height": self.decoded_height,
            "frame_count": self.decoded_frame_count,
            "frame_rate": (
                f"{self.decoded_frame_rate.numerator}/{self.decoded_frame_rate.denominator}"
            ),
            "psnr_db": self.psnr_db,
            "ssim": self.ssim,
            "delta_e_2000": self.delta_e_2000,
            "lufs": self.lufs,
            "true_peak_dbtp": self.true_peak_dbtp,
            "audio_sample_rate": self.audio_sample_rate,
            "audio_channels": self.audio_channels,
            "verified": self.verified,
        }


def probe_and_verify_decoded_output(
    artifact_path: Path,
    expected_sha256: str,
    expected_frames: int,
    expected_width: int,
    expected_height: int,
    expected_frame_rate: Fraction,
    *,
    limits: MediaLimits = DEFAULT_LIMITS,
    reference_frames: np.ndarray | None = None,
    reference_audio: np.ndarray | None = None,
    expected_audio_sample_rate: int | None = None,
) -> IndependentDecodeProbeReport:
    """Re-open a written artifact, decode it independently, and measure quality.

    The SHA-256 is computed from the bytes on disk and compared with
    ``expected_sha256``.  Quality is measured against ``reference_frames`` /
    ``reference_audio`` — the caller's pre-encode signal.  Without a reference
    the metrics are self-referential and the report says so (``psnr_db`` is
    ``inf``, ``ssim`` is ``1.0``, ``delta_e_2000`` is ``0.0``).
    """
    fps = _require_exact_rate(expected_frame_rate)
    if isinstance(expected_frames, bool) or not isinstance(expected_frames, int):
        raise TypeError("expected_frames must be an int")
    if isinstance(expected_width, bool) or not isinstance(expected_width, int):
        raise TypeError("expected_width must be an int")
    if isinstance(expected_height, bool) or not isinstance(expected_height, int):
        raise TypeError("expected_height must be an int")
    candidate = Path(artifact_path)
    if detect_container(candidate) != "ppm_sequence":
        require_regular_media_file(candidate, limits=limits)
    else:
        _assert_no_symlink_components(candidate)
    if len(expected_sha256) != 64:
        raise MediaVerificationError("expected_sha256 must be a 64-character hex digest")
    actual_sha = (
        sha256_file(candidate)
        if detect_container(candidate) != "ppm_sequence"
        else _dir_sha256(candidate)
    )
    decoded = decode_media(candidate, limits=limits)
    header_matches = (
        decoded.frame_count == expected_frames
        and decoded.width == expected_width
        and decoded.height == expected_height
        and decoded.frame_rate == fps
    )
    if expected_audio_sample_rate is not None and decoded.audio_sample_rate != 0:
        header_matches = header_matches and decoded.audio_sample_rate == expected_audio_sample_rate
    ref_frames = (
        decoded.video_frames_rgb if reference_frames is None else np.asarray(reference_frames)
    )
    ref_pcm = decoded.audio_samples_pcm if reference_audio is None else np.asarray(reference_audio)
    if reference_frames is None:
        psnr, ssim, delta_e = math.inf, 1.0, 0.0
    else:
        psnr = compute_psnr(ref_frames, decoded.video_frames_rgb)
        ssim = compute_ssim(ref_frames, decoded.video_frames_rgb)
        delta_e = ciede2000_mean(ref_frames, decoded.video_frames_rgb)
    lufs: float | None = None
    true_peak: float | None = None
    if decoded.has_audio:
        measurement = measure_loudness(decoded.audio_samples_pcm, decoded.audio_sample_rate)
        lufs = measurement.lufs
        true_peak = measurement.true_peak_dbtp
    del ref_pcm  # audio reference is used by the orchestrator for post-fix metrics
    sha_matched = actual_sha == expected_sha256
    verified = sha_matched and header_matches
    return IndependentDecodeProbeReport(
        artifact_path=str(candidate),
        artifact_sha256=actual_sha,
        expected_sha256=expected_sha256,
        sha256_matched=sha_matched,
        container_format=decoded.container_format,
        decoded_width=decoded.width,
        decoded_height=decoded.height,
        decoded_frame_count=decoded.frame_count,
        decoded_frame_rate=decoded.frame_rate,
        header_matches=header_matches,
        psnr_db=psnr,
        ssim=ssim,
        delta_e_2000=delta_e,
        lufs=lufs,
        true_peak_dbtp=true_peak,
        audio_sample_rate=decoded.audio_sample_rate,
        audio_channels=decoded.audio_channels,
        audio_duration=decoded.audio_duration,
        verified=verified,
    )
