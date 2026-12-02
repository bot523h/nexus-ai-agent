"""Workbench orchestrator: the durable vertical slice (Wave 3).

Executes ``Project -> Plan -> Durable Revision Pin -> RationalTimeline
Compile -> Render/Verify -> ArtifactPassport Seal -> Accept/Reject Decision``
backed by a SQLite WAL ledger (``PRAGMA journal_mode=WAL; PRAGMA
synchronous=FULL; BEGIN IMMEDIATE``) with idempotent replay protection.

Idempotency is *content addressed*, never clip-id addressed: the request digest
binds a canonical per-clip fingerprint in which every semantically relevant
property (timeline in/out, duration, source in/out, asset digest, track, media
kind, playback rate, fades, gain, opacity, transform, effects, metadata) is
spelled exactly — ``Fraction`` / :class:`RationalTime` values become
``"<numerator>/<denominator>"`` strings, so a clip that is moved, trimmed,
re-sourced, re-tracked or re-faded changes the digest even when its ``clip_id``
does not.  The digest also binds the timeline manifest (frame rate, audio
sample rate, canvas), the plan, the actor and the render options.  Replaying an
``idempotency_key`` with an identical digest returns the stored report with
``idempotent_replay=True``; replaying it with *any* semantic change raises
:class:`IdempotencyConflictError` inside ``BEGIN IMMEDIATE`` (HTTP 409).

``render_verify`` is a render, not a hash of names.  A deterministic BT.709
preview tensor and a stereo PCM buffer are synthesized from the compiled
timeline's rational timings, fades and gains, serialized into a versioned
container, written atomically into a content-addressed store (temp file ->
``os.fsync`` -> ``os.replace``, ``os.lstat`` symlink refusal), read back from
disk, and *measured*: luma waveform, CIE 1976 gamut, PSNR/SSIM/CIEDE2000 against
the pre-quantization reference, and LUFS/true-peak/spectral centroid.  The
measured metrics are recorded in the report, carried inside the
``render_verify`` stage receipt (so the Merkle root binds the measurement, not
just a name) and bound into the passport as a metrics digest.

``passport_seal`` builds the chained :class:`ArtifactPassport`: passport id,
project, revision pin, manifest digest, artifact digest, metric digest, the
previous passport's digest (a per-project hash chain), an RFC 6962
domain-separated Merkle root (``0x00`` leaf / ``0x01`` node prefixes) over the
seven stage receipts, and an HMAC-SHA-256 signature verified with
``hmac.compare_digest``.

Every ``Fraction``/``RationalTime`` value that reaches a digest is exact; no
float ever stands in for media time.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import stat
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from enum import Enum
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any

__all__ = [
    "Actor",
    "StaleReservationError",
    "ArtifactIntegrityError",
    "ArtifactPassport",
    "FullPassportVerificationReport",
    "GENESIS_PASSPORT_SHA256",
    "IdempotencyConflictError",
    "IdempotencyInFlightError",
    "MediaDecodeError",
    "PIPELINE_STAGES",
    "RENDER_SOURCE_MODE_REAL",
    "RENDER_SOURCE_MODE_SYNTHETIC",
    "RenderVerification",
    "SealRejectedError",
    "TimelineManifest",
    "VerticalSliceReport",
    "WorkbenchConfigurationError",
    "WorkbenchOrchestrator",
    "WorkbenchValidationError",
    "canonical_hash",
    "rfc6962_merkle_root",
]

#: The seven stages every execution records, in order.  The Merkle tree in the
#: sealed passport has exactly these seven leaves.
PIPELINE_STAGES: tuple[str, ...] = (
    "project",
    "plan",
    "revision_pin",
    "compile",
    "render_verify",
    "passport_seal",
    "decision",
)

DEFAULT_FRAME_RATE = Fraction(24, 1)
DEFAULT_AUDIO_SAMPLE_RATE = Fraction(48000, 1)
DEFAULT_CANVAS_WIDTH = 96
DEFAULT_CANVAS_HEIGHT = 54
DEFAULT_RENDER_FRAMES = 6

#: First link of the per-project passport chain (no predecessor).
GENESIS_PASSPORT_SHA256 = "0" * 64

#: Roles that may seal a passport.  A read-only role must never be able to turn
#: a render into a durable, signed acceptance.
SEALING_ROLES = frozenset({"studio_operator", "studio_admin"})

MIN_PSNR_DB = 40.0
MIN_SSIM = 0.99
MAX_MEAN_DELTA_E00 = 2.0

#: Sentinels for strict-JSON receipts.  RFC 8259 has no ``Infinity``, so an
#: identical-frame PSNR and a silent LUFS are recorded as explicit sentinels
#: instead of floats a second parser could refuse.
IDENTICAL_PSNR_DB = 99.0
SILENCE_LOUDNESS = -120.0

_CONTAINER_MAGIC = b"NEXUS-WORKBENCH-CONTAINER-1\n"
_ARTIFACT_SUFFIX = ".wbx"
_WAV_SUFFIX = ".wav"
#: ``NEXUS_WORKBENCH_SIGNING_KEY`` is the documented name; the older
#: ``NEXUS_WORKBENCH_PASSPORT_KEY`` is still honoured so a deployment that
#: already sets it keeps verifying the passports it sealed.
_KEY_ENV = "NEXUS_WORKBENCH_SIGNING_KEY"
_LEGACY_KEY_ENV = "NEXUS_WORKBENCH_PASSPORT_KEY"
_KEY_DOMAIN = b"nexus-workbench-passport-v1:"
_ENV_NAME = "NEXUS_ENV"
_KEY_FILE_SUFFIX = ".signing.key"
#: Default reservation lease: long enough for a real render, short enough that a
#: crashed worker's key is reclaimable without operator intervention.
_DEFAULT_LEASE_SECONDS = 900.0
_KEY_BYTES = 32
#: A key shorter than this, or one built from fewer than ``_MIN_KEY_DISTINCT``
#: distinct byte values, is a guessable constant wearing a signature's clothes.
_MIN_KEY_BYTES = 32
_MIN_KEY_DISTINCT = 16

#: How the pixels/audio were produced.  Invariant 8: a synthetic test pattern
#: must never be reported as user media decoding.
RENDER_SOURCE_MODE_REAL = "REAL_MEDIA_FILE"
RENDER_SOURCE_MODE_SYNTHETIC = "SYNTHETIC_DETERMINISTIC_PATTERN"

#: Hard resource bounds, enforced before a single frame/audio array is
#: allocated.  A request that exceeds them is refused, never truncated.
MAX_CLIPS = 256
MAX_CANVAS_WIDTH = 3840
MAX_CANVAS_HEIGHT = 2160
MAX_CANVAS_PIXELS = 8_294_400
MAX_FRAMES = 1800
MAX_DURATION_SECONDS = 300
MIN_AUDIO_SAMPLE_RATE = 8_000
MAX_AUDIO_SAMPLE_RATE = 96_000
#: Frame/audio planes are ``float64``; 1 800 frames of 4K RGB is ~90 GB, so the
#: byte budget is the bound that actually protects the process.
MAX_RENDER_BYTES = 512 * 1024 * 1024
#: A single decoded source file may never exceed this size.
MAX_MEDIA_BYTES = 256 * 1024 * 1024

#: Crossfade law spellings (kept as strings so the render path never has to
#: import the timeline module at module scope).
_LINEAR_LAW = "linear_amplitude"
_EQUAL_POWER_LAW = "equal_power_constant_loudness"


class IdempotencyConflictError(ValueError):
    """An idempotency key was replayed with a different request digest."""


class ArtifactIntegrityError(ValueError):
    """A rendered artifact failed content addressing or container validation."""


class WorkbenchConfigurationError(RuntimeError):
    """The workbench cannot run safely with the configuration it was given."""


class WorkbenchValidationError(ValueError):
    """A request exceeded a hard resource bound; refused before allocation."""


class MediaDecodeError(ValueError):
    """A clip pointed at real media that could not be decoded exactly."""


class IdempotencyInFlightError(RuntimeError):
    """The same request is executing right now (reservation row IN_PROGRESS)."""


class StaleReservationError(IdempotencyInFlightError):
    """This worker's reservation was superseded by a newer, fenced attempt.

    A worker that stalled past its lease is allowed to finish its render, but it
    must never publish: the row (and its fenced token) now belongs to whoever
    took the lease over, so this attempt cleans up its own artifacts and stays
    silent instead of overwriting the newer attempt's passport.
    """


class SealRejectedError(PermissionError):
    """The actor may not seal a passport (Law R31: inactive or unauthorised)."""


def canonical_hash(payload: Any) -> str:
    """SHA-256 over canonical (sorted-key, compact) JSON bytes.

    These are new ledger digests, so the repository's canonical JSON spelling is
    the single basis: ``bytes`` here are byte-identical to
    ``provenance.canonical_bytes(payload, CanonicalizationScheme.LEGACY_JSON_V1)``
    (pinned by ``test_canonical_hash_matches_provenance_legacy_scheme``), and the
    RFC 8785 surface stays additive to ``provenance/`` (see
    ``tests/architecture/test_jcs_legacy_isolation.py``).
    """
    return hashlib.sha256(_canonical_text(payload).encode("utf-8")).hexdigest()


def _canonical_text(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _exact_rational_text(value: Any, name: str) -> str:
    """Spell exact media time as ``"<numerator>/<denominator>"``.

    ``float`` and ``bool`` are refused outright: a float cannot be exact, and
    ``bool`` is an ``int`` subclass that must never become a duration.
    """
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError(f"{name} must be exact rational time, got {type(value).__name__}")
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    if isinstance(value, int):
        return f"{value}/1"
    seconds = getattr(value, "seconds", None)
    if isinstance(seconds, Fraction):
        return f"{seconds.numerator}/{seconds.denominator}"
    raise TypeError(f"{name} must be exact rational time, got {type(value).__name__}")


def _canonical_value(value: Any, name: str) -> Any:
    """Canonical, JSON-safe projection of one clip/plan value.

    Rational values become exact ``"n/d"`` strings; ``float`` stays a float but
    must be finite (RFC 8259 has no NaN/Infinity, and a value that cannot be
    spelled is not a value a ledger may hash); mappings and sequences are walked
    so key order can never change a digest.
    """
    if isinstance(value, Enum):
        return _canonical_value(value.value, name)
    if value is None or isinstance(value, bool) or isinstance(value, str):
        return value
    if isinstance(value, Fraction):
        return f"{value.numerator}/{value.denominator}"
    if isinstance(value, int):
        return value
    seconds = getattr(value, "seconds", None)
    if isinstance(seconds, Fraction):
        return f"{seconds.numerator}/{seconds.denominator}"
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{name} must be finite, got {value!r}")
        return value
    if isinstance(value, Mapping):
        return {str(key): _canonical_value(value[key], name) for key in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [_canonical_value(item, name) for item in value]
    if isinstance(value, (set, frozenset)):
        projected = [_canonical_value(item, name) for item in value]
        return sorted(projected, key=_canonical_text)
    raise TypeError(f"{name} is not canonically serializable ({type(value).__name__})")


def _freeze(value: Any) -> Any:
    """Deep-immutable copy: mappings become ``MappingProxyType``, lists tuples."""
    if isinstance(value, Mapping):
        return MappingProxyType({str(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


_MISSING: Any = object()

#: ``(fingerprint key, attribute aliases)`` for every exact-rational clip field.
_CLIP_RATIONAL_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("timeline_in", ("timeline_in", "record_in", "start", "timeline_start")),
    ("timeline_out", ("timeline_out", "record_out", "end", "timeline_end")),
    ("duration", ("duration",)),
    ("source_in", ("source_in",)),
    ("source_out", ("source_out",)),
    ("playback_rate", ("playback_rate", "speed")),
    ("fade_in", ("fade_in",)),
    ("fade_out", ("fade_out",)),
    ("audio_offset", ("audio_offset", "audio_offset_j_l")),
)

#: ``(fingerprint key, attribute aliases)`` for every scalar clip field.
#:
#: ``crossfade_law`` belongs here: it is not a rendering detail.  Switching a
#: clip from ``LINEAR_AMPLITUDE`` to ``EQUAL_POWER_CONSTANT_LOUDNESS`` changes
#: every sample in the transition, so a replay of the same ``idempotency_key``
#: with the other law is a *different request* and must conflict, not replay.
#: ``source_path`` binds the identity of a real media file for the same reason.
_CLIP_SCALAR_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("asset_id", ("asset_id",)),
    ("asset_sha256", ("asset_sha256", "asset_digest", "source_digest", "sha256_digest")),
    ("track_kind", ("track_kind", "media_kind")),
    ("track_id", ("track_id",)),
    ("track_index", ("track_index",)),
    ("gain_db", ("gain_db",)),
    ("opacity", ("opacity",)),
    ("transform", ("transform",)),
    ("crossfade_law", ("crossfade_law",)),
    ("source_path", ("source_path", "media_path", "asset_path")),
)

#: ``(fingerprint key, attribute aliases)`` for order-insensitive collections.
_CLIP_SORTED_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (("metadata", ("metadata",)),)

#: ``(fingerprint key, attribute aliases)`` for *ordered* collections.
#:
#: Effect application order is not commutative: ``["blur", "color_grade"]``
#: blurs a graded image while ``["color_grade", "blur"]`` grades a blurred one.
#: The sequence is therefore preserved exactly (only the parameter dictionaries
#: *inside* an effect are key-sorted by ``_canonical_value``).
_CLIP_ORDERED_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (("effects", ("effects",)),)


def _canonical_sorted(value: Any, name: str) -> Any:
    """Canonical projection whose sequence order cannot change the digest."""
    projected = _canonical_value(value, name)
    if isinstance(projected, list):
        return sorted(projected, key=_canonical_text)
    return projected


def _first_present(source: Any, names: Sequence[str]) -> tuple[bool, Any]:
    for name in names:
        value = getattr(source, name, _MISSING)
        if value is not _MISSING:
            return True, value
    return False, None


def _canonical_clip_fingerprint(clip: Any) -> dict[str, Any]:
    """Every semantically relevant property of ``clip``, canonically spelled.

    Two clips that differ in timing, source range, asset, track, rate, fades,
    gain, opacity, transform, crossfade law, effects (including their *order*)
    or metadata therefore produce different fingerprints *even when their
    ``clip_id`` is identical* — which is exactly what stops a moved, trimmed,
    re-lawed or re-ordered clip from replaying as an identical request.
    """
    clip_id = getattr(clip, "clip_id", None)
    if not isinstance(clip_id, str) or not clip_id:
        raise TypeError("every clip must expose a non-empty string clip_id")
    fingerprint: dict[str, Any] = {"clip_id": clip_id}
    source_span = getattr(clip, "source_span", _MISSING)
    if source_span is not _MISSING:
        fingerprint["source_in"] = _exact_rational_text(
            source_span.start, f"{clip_id}.source_span.start"
        )
        fingerprint["source_out"] = _exact_rational_text(
            source_span.end, f"{clip_id}.source_span.end"
        )
    for name, aliases in _CLIP_RATIONAL_FIELDS:
        found, value = _first_present(clip, aliases)
        if found:
            fingerprint[name] = _exact_rational_text(value, f"{clip_id}.{name}")
    for name, aliases in _CLIP_SCALAR_FIELDS:
        found, value = _first_present(clip, aliases)
        if found and value is not None:
            fingerprint[name] = _canonical_value(value, f"{clip_id}.{name}")
    for name, aliases in _CLIP_ORDERED_FIELDS:
        found, value = _first_present(clip, aliases)
        if found and value is not None:
            fingerprint[name] = _canonical_value(value, f"{clip_id}.{name}")
    for name, aliases in _CLIP_SORTED_FIELDS:
        found, value = _first_present(clip, aliases)
        if found and value is not None:
            fingerprint[name] = _canonical_sorted(value, f"{clip_id}.{name}")
    return fingerprint


@dataclass(frozen=True)
class TimelineManifest:
    """The canonical, content-addressed description of what must be rendered."""

    project_id: str
    clip_fingerprints: tuple[Mapping[str, Any], ...]
    frame_rate: str
    audio_sample_rate: str
    canvas_width: int
    canvas_height: int

    def payload(self) -> dict[str, Any]:
        return {
            "audio_sample_rate": self.audio_sample_rate,
            "canvas": {"height": self.canvas_height, "width": self.canvas_width},
            # ``_freeze`` makes the stored fingerprints deeply immutable
            # (MappingProxyType); the payload is the JSON-native projection of
            # exactly the same values.
            "clips": [
                _canonical_value(dict(fingerprint), "clip")
                for fingerprint in self.clip_fingerprints
            ],
            "frame_rate": self.frame_rate,
            "project_id": self.project_id,
        }

    def sha256(self) -> str:
        return canonical_hash(self.payload())


def _plan_rational(plan: Mapping[str, Any], key: str, default: Fraction) -> str:
    value = plan[key] if key in plan else default
    text = _exact_rational_text(value, f"plan.{key}")
    if Fraction(text) <= 0:
        raise ValueError(f"plan.{key} must be > 0")
    return text


def _canvas_dimension(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if value <= 0:
        raise ValueError(f"{name} must be > 0")
    return value


def _plan_canvas(plan: Mapping[str, Any]) -> tuple[int, int]:
    raw = plan.get("resolution")
    if raw is None:
        return (DEFAULT_CANVAS_WIDTH, DEFAULT_CANVAS_HEIGHT)
    if isinstance(raw, Mapping):
        raw = (raw.get("width"), raw.get("height"))
    if not isinstance(raw, (list, tuple)) or len(raw) != 2:
        raise TypeError("plan.resolution must be [width, height]")
    return (
        _canvas_dimension(raw[0], "plan.resolution[0]"),
        _canvas_dimension(raw[1], "plan.resolution[1]"),
    )


def _resolve_render_frames(
    plan: Mapping[str, Any], duration: Fraction, frame_rate: Fraction
) -> int:
    """Frames needed to render the whole timeline, or a fail-closed refusal.

    The old default was a fixed six frames, which silently truncated anything
    longer than a quarter second.  The budget is now the timeline's full
    rational duration; an explicit ``plan["frames"]`` may raise it but never
    lower it below what the timeline needs.
    """
    if duration <= 0:
        raise WorkbenchValidationError("the compiled timeline has zero duration")
    if duration > MAX_DURATION_SECONDS:
        raise WorkbenchValidationError(
            f"timeline duration {float(duration):.3f}s exceeds the {MAX_DURATION_SECONDS}s cap"
        )
    required = _ceil_fraction(duration * frame_rate)
    requested = plan.get("frames")
    if requested is None:
        frames = required
    else:
        frames = _canvas_dimension(requested, "plan.frames")
        if frames < required:
            raise WorkbenchValidationError(
                f"plan.frames={frames} would truncate a timeline that needs {required} frames"
            )
    if frames < 1 or frames > MAX_FRAMES:
        raise WorkbenchValidationError(f"frame budget {frames} is outside 1..{MAX_FRAMES}")
    return frames


def _validate_render_budget(
    clip_count: int, width: int, height: int, frames: int, sample_rate: int, frame_rate: Fraction
) -> None:
    """Refuse any request that would allocate more than the hard caps allow."""
    if clip_count < 1 or clip_count > MAX_CLIPS:
        raise WorkbenchValidationError(f"clip count {clip_count} is outside 1..{MAX_CLIPS}")
    # The area bound is checked first: it is the memory bound, and it is the
    # one a request can exceed while each dimension is still legal.
    if width * height > MAX_CANVAS_PIXELS:
        raise WorkbenchValidationError(
            f"canvas {width}x{height} exceeds the {MAX_CANVAS_PIXELS}-pixel cap"
        )
    if width < 1 or width > MAX_CANVAS_WIDTH or height < 1 or height > MAX_CANVAS_HEIGHT:
        raise WorkbenchValidationError(
            f"canvas {width}x{height} is outside 1..{MAX_CANVAS_WIDTH} x 1..{MAX_CANVAS_HEIGHT}"
        )
    if frames < 1 or frames > MAX_FRAMES:
        raise WorkbenchValidationError(f"frame count {frames} is outside 1..{MAX_FRAMES}")
    if sample_rate < MIN_AUDIO_SAMPLE_RATE or sample_rate > MAX_AUDIO_SAMPLE_RATE:
        raise WorkbenchValidationError(
            f"sample rate {sample_rate} is outside {MIN_AUDIO_SAMPLE_RATE}..{MAX_AUDIO_SAMPLE_RATE}"
        )
    samples = _samples_per_frame(Fraction(sample_rate), frame_rate) * frames
    video_bytes = frames * height * width * 3 * 8
    audio_bytes = samples * 2 * 8
    if video_bytes + audio_bytes > MAX_RENDER_BYTES:
        raise WorkbenchValidationError(
            f"render would allocate {video_bytes + audio_bytes} bytes; "
            f"the cap is {MAX_RENDER_BYTES}"
        )


def _build_manifest(
    project_id: str, plan: Mapping[str, Any], clips: Sequence[Any]
) -> TimelineManifest:
    width, height = _plan_canvas(plan)
    return TimelineManifest(
        project_id=project_id,
        clip_fingerprints=tuple(_freeze(_canonical_clip_fingerprint(clip)) for clip in clips),
        frame_rate=_plan_rational(plan, "frame_rate", DEFAULT_FRAME_RATE),
        audio_sample_rate=_plan_rational(plan, "audio_sample_rate", DEFAULT_AUDIO_SAMPLE_RATE),
        canvas_width=width,
        canvas_height=height,
    )


def _merkle_leaf(payload: bytes) -> bytes:
    return hashlib.sha256(b"\x00" + payload).digest()


def _merkle_node(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


def _merkle_root(nodes: Sequence[bytes]) -> bytes:
    """RFC 6962 Merkle tree hash: split at the largest power of two below ``n``."""
    if len(nodes) == 1:
        return nodes[0]
    split = 1 << ((len(nodes) - 1).bit_length() - 1)
    return _merkle_node(_merkle_root(nodes[:split]), _merkle_root(nodes[split:]))


def rfc6962_merkle_root(leaves: Sequence[bytes]) -> str:
    """Domain-separated RFC 6962 Merkle root (hex) over ``leaves``."""
    encoded = tuple(leaves)
    if not encoded:
        raise ValueError("an RFC 6962 Merkle tree needs at least one leaf")
    return _merkle_root([_merkle_leaf(leaf) for leaf in encoded]).hex()


def _stage_receipt(stage: str, detail: str, **extra: Any) -> dict[str, Any]:
    """One Merkle leaf: the stage, its digest, and any measured evidence."""
    receipt: dict[str, Any] = {"detail": detail, "stage": stage}
    receipt.update(extra)
    return receipt


@dataclass(frozen=True)
class Actor:
    """The principal asking for a seal (Law R31: identity, role, status)."""

    actor_id: str
    role: str = "studio_operator"
    status: str = "ACTIVE"

    def __post_init__(self) -> None:
        for name in ("actor_id", "role", "status"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value:
                raise ValueError(f"{name} must be a non-empty string")

    @property
    def may_seal(self) -> bool:
        return self.status == "ACTIVE" and self.role in SEALING_ROLES


@dataclass(frozen=True)
class RenderVerification:
    """Measured quality of one rendered artifact."""

    rendered_artifact_sha256: str
    rendered_byte_size: int
    frame_count: int
    width: int
    height: int
    audio_sample_rate: int
    audio_sample_count: int
    luma_mean: float
    luma_max: float
    luma_peak_bin: int
    gamut_status: str
    gamut_out_of_gamut_fraction: float
    psnr_db: float
    ssim: float
    mean_delta_e00: float
    max_delta_e00: float
    lufs: float
    true_peak_dbtp: float
    spectral_centroid_hz: float
    quality_ok: bool
    render_source_mode: str
    real_media_clip_count: int
    synthetic_clip_count: int
    rendered_wav_sha256: str
    rendered_wav_byte_size: int
    #: ``(clip_id, verified_file_sha256)`` for every clip backed by real media.
    #: The declared digest is checked against the decoded bytes, and the value
    #: that was *actually* verified is what the metrics (and the passport) carry.
    source_media_sha256: tuple[tuple[str, str], ...] = ()

    def to_payload(self) -> dict[str, Any]:
        return {
            "audio_sample_count": self.audio_sample_count,
            "audio_sample_rate": self.audio_sample_rate,
            "frame_count": self.frame_count,
            "gamut_out_of_gamut_fraction": self.gamut_out_of_gamut_fraction,
            "gamut_status": self.gamut_status,
            "height": self.height,
            "lufs": self.lufs,
            "luma_max": self.luma_max,
            "luma_mean": self.luma_mean,
            "luma_peak_bin": self.luma_peak_bin,
            "max_delta_e00": self.max_delta_e00,
            "mean_delta_e00": self.mean_delta_e00,
            "psnr_db": self.psnr_db,
            "quality_ok": self.quality_ok,
            "real_media_clip_count": self.real_media_clip_count,
            "render_source_mode": self.render_source_mode,
            "rendered_artifact_sha256": self.rendered_artifact_sha256,
            "rendered_byte_size": self.rendered_byte_size,
            "rendered_wav_byte_size": self.rendered_wav_byte_size,
            "rendered_wav_sha256": self.rendered_wav_sha256,
            "source_media_sha256": [list(pair) for pair in self.source_media_sha256],
            "spectral_centroid_hz": self.spectral_centroid_hz,
            "ssim": self.ssim,
            "synthetic_clip_count": self.synthetic_clip_count,
            "true_peak_dbtp": self.true_peak_dbtp,
            "width": self.width,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> RenderVerification:
        fields = dict(payload)
        pairs = fields.get("source_media_sha256") or ()
        fields["source_media_sha256"] = tuple((str(clip), str(digest)) for clip, digest in pairs)
        return cls(**fields)


@dataclass(frozen=True)
class ArtifactPassport:
    """Chained, signed receipt binding a rendered artifact to its revision."""

    passport_id: str
    project_id: str
    revision_pin: str
    timeline_manifest_sha256: str
    rendered_artifact_sha256: str
    rendered_byte_size: int
    render_verification_metrics_sha256: str
    prev_passport_sha256: str
    merkle_root_sha256: str
    hmac_sha256_signature: str

    def unsigned_payload(self) -> dict[str, Any]:
        return {
            "hmac_sha256_signature": "",
            "merkle_root_sha256": self.merkle_root_sha256,
            "passport_id": self.passport_id,
            "prev_passport_sha256": self.prev_passport_sha256,
            "project_id": self.project_id,
            "render_verification_metrics_sha256": self.render_verification_metrics_sha256,
            "rendered_artifact_sha256": self.rendered_artifact_sha256,
            "rendered_byte_size": self.rendered_byte_size,
            "revision_pin": self.revision_pin,
            "timeline_manifest_sha256": self.timeline_manifest_sha256,
        }

    def to_payload(self) -> dict[str, Any]:
        payload = self.unsigned_payload()
        payload["hmac_sha256_signature"] = self.hmac_sha256_signature
        return payload

    def sha256(self) -> str:
        """Digest of the *signed* passport: the next passport's chain link."""
        return canonical_hash(self.to_payload())

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> ArtifactPassport:
        return cls(**dict(payload))


@dataclass(frozen=True)
class FullPassportVerificationReport:
    """Link-by-link verdict over a sealed artifact passport."""

    valid: bool
    reason: str
    checks: tuple[tuple[str, bool], ...]

    def to_payload(self) -> dict[str, Any]:
        return {
            "checks": [[name, ok] for name, ok in self.checks],
            "reason": self.reason,
            "valid": self.valid,
        }


@dataclass(frozen=True)
class VerticalSliceReport:
    """Result of one vertical-slice execution."""

    project_id: str
    idempotency_key: str
    revision_pin: str
    timeline_digest: str
    is_valid: bool
    decision: str
    steps: tuple[str, ...]
    payload_hash: str
    parent_revision_id: str
    timeline_manifest_sha256: str
    rendered_artifact_sha256: str
    rendered_byte_size: int
    render_verification: RenderVerification
    passport: ArtifactPassport
    idempotent_replay: bool = False


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _report_payload(report: VerticalSliceReport) -> dict[str, Any]:
    return {
        "decision": report.decision,
        "idempotency_key": report.idempotency_key,
        "is_valid": report.is_valid,
        "parent_revision_id": report.parent_revision_id,
        "passport": report.passport.to_payload(),
        "payload_hash": report.payload_hash,
        "project_id": report.project_id,
        "render_verification": report.render_verification.to_payload(),
        "rendered_artifact_sha256": report.rendered_artifact_sha256,
        "rendered_byte_size": report.rendered_byte_size,
        "revision_pin": report.revision_pin,
        "steps": list(report.steps),
        "timeline_digest": report.timeline_digest,
        "timeline_manifest_sha256": report.timeline_manifest_sha256,
    }


def _report_from_payload(
    payload: Mapping[str, Any], *, idempotent_replay: bool
) -> VerticalSliceReport:
    return VerticalSliceReport(
        project_id=payload["project_id"],
        idempotency_key=payload["idempotency_key"],
        revision_pin=payload["revision_pin"],
        timeline_digest=payload["timeline_digest"],
        is_valid=bool(payload["is_valid"]),
        decision=payload["decision"],
        steps=tuple(payload["steps"]),
        payload_hash=payload["payload_hash"],
        parent_revision_id=payload["parent_revision_id"],
        timeline_manifest_sha256=payload["timeline_manifest_sha256"],
        rendered_artifact_sha256=payload["rendered_artifact_sha256"],
        rendered_byte_size=int(payload["rendered_byte_size"]),
        render_verification=RenderVerification.from_payload(payload["render_verification"]),
        passport=ArtifactPassport.from_payload(payload["passport"]),
        idempotent_replay=idempotent_replay,
    )


@dataclass(frozen=True)
class _MediaAsset:
    """Decoded real media for one clip (frames, audio, or both).

    ``mode`` records what was actually decoded so the report can never claim a
    user media file when only a deterministic pattern was synthesized
    (Constitutional Invariant 8).
    """

    frames: Any
    audio: Any
    frame_rate: Fraction
    sample_rate: Fraction
    mode: str
    digest: str


@dataclass(frozen=True)
class _RenderClip:
    """One compiled clip projected onto the render/sample grid."""

    start: Fraction
    duration: Fraction
    fade_in: Fraction
    fade_out: Fraction
    gain: float
    tone_hz: float
    tint: tuple[float, float, float]
    crossfade_law: str = _LINEAR_LAW
    effects: tuple[Mapping[str, Any], ...] = ()
    source_in: Fraction = Fraction(0)
    media: _MediaAsset | None = None


def _fraction_field(fingerprint: Mapping[str, Any], key: str, default: str) -> Fraction:
    return Fraction(fingerprint.get(key, default))


def _digest_seed(fingerprint: Mapping[str, Any]) -> bytes:
    """Eight deterministic bytes derived from the clip's asset digest."""
    raw = fingerprint.get("asset_sha256")
    return hashlib.sha256(str(raw).encode("utf-8")).digest()[:8]


def _effect_kind(effect: Any) -> str:
    if isinstance(effect, str):
        return effect
    if isinstance(effect, Mapping):
        for key in ("kind", "name", "type"):
            value = effect.get(key)
            if isinstance(value, str) and value:
                return value
    raise WorkbenchValidationError("an effect must be a string or a mapping with a kind")


def _normalise_effects(value: Any) -> tuple[Mapping[str, Any], ...]:
    """Effects as an ordered tuple of frozen mappings (order is the semantics)."""
    if value is None:
        return ()
    if isinstance(value, (str, Mapping)):
        raise WorkbenchValidationError("effects must be a sequence of effects")
    if not isinstance(value, (list, tuple)):
        raise WorkbenchValidationError("effects must be a sequence of effects")
    normalised: list[Mapping[str, Any]] = []
    for effect in value:
        kind = _effect_kind(effect)
        params: dict[str, Any] = {}
        if isinstance(effect, Mapping):
            params = {
                str(key): item
                for key, item in effect.items()
                if key not in ("kind", "name", "type")
            }
        normalised.append(MappingProxyType({"kind": kind, **params}))
    return tuple(normalised)


def _effect_float(effect: Mapping[str, Any], names: Sequence[str], default: float) -> float:
    for name in names:
        if name in effect:
            value = effect[name]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise WorkbenchValidationError(f"effect parameter {name!r} must be a number")
            number = float(value)
            if not math.isfinite(number):
                raise WorkbenchValidationError(f"effect parameter {name!r} must be finite")
            return number
    return default


def _effect_radius(effect: Mapping[str, Any]) -> int:
    if "radius" in effect:
        value = effect["radius"]
    elif "sigma" in effect:
        value = effect["sigma"]
    else:
        value = 1
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise WorkbenchValidationError("blur radius must be a positive int")
    if value > 32:
        raise WorkbenchValidationError("blur radius must be <= 32")
    return value


def _box_blur(image: Any, radius: int) -> Any:
    """Separable box blur with edge replication (deterministic, O(N))."""
    import numpy as np

    width = 2 * radius + 1
    output = np.asarray(image, dtype=np.float64)
    for axis in (0, 1):
        pad = [(0, 0)] * output.ndim
        pad[axis] = (radius, radius)
        padded = np.pad(output, pad, mode="edge")
        cumulative = np.cumsum(padded, axis=axis)
        lead_shape = list(cumulative.shape)
        lead_shape[axis] = 1
        cumulative = np.concatenate([np.zeros(lead_shape, dtype=np.float64), cumulative], axis=axis)
        length = output.shape[axis]
        upper = np.take(cumulative, np.arange(width, width + length), axis=axis)
        lower = np.take(cumulative, np.arange(0, length), axis=axis)
        output = (upper - lower) / float(width)
    return output


def _apply_effects(
    frames: Any, audio: Any, effects: Sequence[Mapping[str, Any]]
) -> tuple[Any, Any]:
    """Apply the effect stack to ``frames``/``audio`` in the given order."""
    import numpy as np

    video = None if frames is None else np.array(frames, dtype=np.float64, copy=True)
    sound = None if audio is None else np.array(audio, dtype=np.float64, copy=True)
    for effect in effects:
        kind = str(effect["kind"])
        if kind == "gain":
            factor = 10.0 ** (_effect_float(effect, ("db", "gain_db", "value"), 0.0) / 20.0)
            if video is not None:
                video *= factor
            if sound is not None:
                sound *= factor
        elif kind in {"exposure", "luma_lift"}:
            if video is not None:
                video += _effect_float(effect, ("stops", "value", "lift"), 0.5) * 0.05
        elif kind == "blur":
            if video is not None:
                video = _box_blur(video, _effect_radius(effect))
        elif kind in {"saturation", "chroma_scale"}:
            if video is not None:
                factor = _effect_float(effect, ("factor", "value"), 1.0)
                luma = video.mean(axis=-1, keepdims=True)
                video = luma + factor * (video - luma)
        elif kind == "invert":
            if video is not None:
                video = 1.0 - video
            if sound is not None:
                sound = -sound
        else:
            raise WorkbenchValidationError(f"unknown effect {kind!r}")
    if video is not None:
        video = np.clip(video, 0.0, 1.0)
    if sound is not None:
        sound = np.clip(sound, -1.0, 1.0)
    return video, sound


def _law_curve(law: str, progress: float) -> float:
    """Gain curve for ``progress`` in [0, 1].

    ``EQUAL_POWER_CONSTANT_LOUDNESS`` is ``sin(pi/2 * u)`` for a fade-in and its
    complement ``cos(pi/2 * u)`` for a fade-out, so an overlapping pair sums to
    ``g_out^2 + g_in^2 == 1`` (ITU-R BS.1770 energy is preserved); the linear
    law ramps amplitude instead.
    """
    clamped = min(max(progress, 0.0), 1.0)
    if law == _EQUAL_POWER_LAW:
        return math.sin(0.5 * math.pi * clamped)
    return clamped


def _clip_layer(clip: _RenderClip, xx: Any, yy: Any) -> Any:
    """Deterministic RGB layer for one clip (asset-derived tint, linear ramps)."""
    import numpy as np

    red = clip.tint[0] * (0.35 + 0.65 * xx)
    green = clip.tint[1] * (0.35 + 0.65 * yy)
    blue = clip.tint[2] * (0.35 + 0.65 * (1.0 - xx))
    return np.stack(np.broadcast_arrays(red, green, blue), axis=-1)


def _ceil_fraction(value: Fraction) -> int:
    return -((-value.numerator) // value.denominator)


def _frame_window(clip: _RenderClip, frame_rate: Fraction, frames: int) -> tuple[int, int]:
    first = _ceil_fraction(clip.start * frame_rate)
    last = _ceil_fraction((clip.start + clip.duration) * frame_rate)
    return (max(first, 0), min(last, frames))


def _sample_window(clip: _RenderClip, sample_rate: Fraction, total: int) -> tuple[int, int]:
    first = int(clip.start * sample_rate)
    last = int((clip.start + clip.duration) * sample_rate)
    return (max(first, 0), min(last, total))


def _samples_per_frame(sample_rate: Fraction, frame_rate: Fraction) -> int:
    return max(int(sample_rate / frame_rate), 1)


def _law_curve_array(law: str, progress: Any) -> Any:
    """Vectorised :func:`_law_curve`."""
    import numpy as np

    clamped = np.clip(progress, 0.0, 1.0)
    if law == _EQUAL_POWER_LAW:
        return np.sin(0.5 * np.pi * clamped)
    return clamped


def _fade_weight(clip: _RenderClip, offset: Fraction) -> float:
    """Scalar fade weight at ``offset`` (the per-sample envelope's 1-D twin)."""
    weight = 1.0
    if clip.fade_in > 0 and offset < clip.fade_in:
        weight *= _law_curve(clip.crossfade_law, float(offset / clip.fade_in))
    remaining = clip.duration - offset
    if clip.fade_out > 0 and remaining < clip.fade_out:
        weight *= _law_curve(clip.crossfade_law, float(remaining / clip.fade_out))
    return weight * clip.gain


def _fade_envelope(clip: _RenderClip, offsets: Any) -> Any:
    """Per-sample/per-frame gain envelope (fade law, fades, static gain)."""
    import numpy as np

    weight = np.ones_like(offsets, dtype=np.float64)
    if clip.fade_in > 0:
        weight = weight * _law_curve_array(clip.crossfade_law, offsets / float(clip.fade_in))
    if clip.fade_out > 0:
        remaining = float(clip.duration) - offsets
        weight = weight * _law_curve_array(clip.crossfade_law, remaining / float(clip.fade_out))
    return weight * clip.gain


def _image_from_array(array: Any, name: str) -> Any:
    """Canonical ``(frames, height, width, 3)`` float64 image stack in [0, 1]."""
    import numpy as np

    data = np.asarray(array)
    if data.ndim == 2:
        data = data[np.newaxis, :, :, np.newaxis]
    elif data.ndim == 3:
        if data.shape[-1] in (1, 3, 4):
            data = data[np.newaxis, ...]
        else:
            data = data[..., np.newaxis]
    elif data.ndim != 4:
        raise MediaDecodeError(f"{name} is not an image or image stack")
    if data.shape[-1] == 1:
        data = np.repeat(data, 3, axis=-1)
    elif data.shape[-1] == 4:
        data = data[..., :3]
    elif data.shape[-1] != 3:
        raise MediaDecodeError(f"{name} does not have 1, 3 or 4 channels")
    if data.shape[0] < 1 or data.shape[1] < 1 or data.shape[2] < 1:
        raise MediaDecodeError(f"{name} has an empty image dimension")
    if np.issubdtype(data.dtype, np.integer):
        scale = float(np.iinfo(data.dtype).max)
        data = data.astype(np.float64) / scale
    else:
        data = data.astype(np.float64)
        peak = float(data.max()) if data.size else 0.0
        if peak > 1.5:
            data = data / 255.0
    return np.clip(data, 0.0, 1.0)


def _audio_from_array(array: Any, name: str) -> Any:
    """Canonical ``(samples, 2)`` float64 stereo buffer in [-1, 1]."""
    import numpy as np

    data = np.asarray(array)
    if data.ndim == 1:
        data = data[:, np.newaxis]
    elif data.ndim != 2 or data.shape[1] not in (1, 2):
        raise MediaDecodeError(f"{name} is not a mono or stereo audio buffer")
    if data.shape[0] < 1:
        raise MediaDecodeError(f"{name} has no audio samples")
    if np.issubdtype(data.dtype, np.integer):
        info = np.iinfo(data.dtype)
        data = data.astype(np.float64) / (float(info.max) + 1.0)
    else:
        data = data.astype(np.float64)
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    return np.clip(data, -1.0, 1.0)


def _read_media_bytes(path: Path) -> bytes:
    """Read a real media file without following symlinks, capped in size."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        raise MediaDecodeError(f"cannot open media file {path.name!r}: {exc.strerror}") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise MediaDecodeError(f"media file {path.name!r} is not a regular file")
        if info.st_size > MAX_MEDIA_BYTES:
            raise WorkbenchValidationError(
                f"media file {path.name!r} is {info.st_size} bytes; the cap is {MAX_MEDIA_BYTES}"
            )
        chunks: list[bytes] = []
        while True:
            chunk = os.read(descriptor, 1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _media_from_wav(payload: bytes, digest: str) -> _MediaAsset:
    import io
    import wave as wave_module

    import numpy as np

    try:
        with wave_module.open(io.BytesIO(payload), "rb") as handle:
            channels = handle.getnchannels()
            width = handle.getsampwidth()
            rate = handle.getframerate()
            frame_count = handle.getnframes()
            raw = handle.readframes(frame_count)
    except (wave_module.Error, EOFError) as exc:
        raise MediaDecodeError(f"WAV payload is not decodable: {exc}") from exc
    if width == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float64) - 128.0) / 128.0
    elif width == 2:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
    elif width == 4:
        samples = np.frombuffer(raw, dtype="<i4").astype(np.float64) / 2147483648.0
    else:
        raise MediaDecodeError(f"WAV sample width {width} bytes is not supported")
    if channels not in (1, 2) or samples.size % channels != 0:
        raise MediaDecodeError(f"WAV channel count {channels} is not supported")
    if samples.size == 0:
        raise MediaDecodeError("WAV payload carries no samples")
    audio = samples.reshape(-1, channels)
    return _MediaAsset(
        frames=None,
        audio=_audio_from_array(audio, "wav"),
        frame_rate=DEFAULT_FRAME_RATE,
        sample_rate=Fraction(rate),
        mode=RENDER_SOURCE_MODE_REAL,
        digest=digest,
    )


def _pnm_header(payload: bytes) -> tuple[bytes, int, int, int, int]:
    """Parse a binary PPM/PGM header, returning (magic, width, height, maxval, offset)."""
    offset = 0
    tokens: list[bytes] = []
    while len(tokens) < 4:
        while offset < len(payload) and payload[offset : offset + 1].isspace():
            offset += 1
        if offset < len(payload) and payload[offset : offset + 1] == b"#":
            while offset < len(payload) and payload[offset : offset + 1] != b"\n":
                offset += 1
            continue
        start = offset
        while offset < len(payload) and not payload[offset : offset + 1].isspace():
            offset += 1
        if start == offset:
            raise MediaDecodeError("PNM header is truncated")
        tokens.append(payload[start:offset])
    offset += 1  # exactly one whitespace byte precedes the raster
    magic = tokens[0]
    if magic not in (b"P5", b"P6"):
        raise MediaDecodeError(f"PNM magic {magic!r} is not supported")
    try:
        width = int(tokens[1])
        height = int(tokens[2])
        maxval = int(tokens[3])
    except ValueError as exc:
        raise MediaDecodeError("PNM header carries a non-integer dimension") from exc
    if width < 1 or height < 1 or maxval < 1 or maxval > 255:
        raise MediaDecodeError("PNM header carries an unsupported dimension or maxval")
    return magic, width, height, maxval, offset


def _media_from_pnm(payload: bytes, digest: str) -> _MediaAsset:
    import numpy as np

    magic, width, height, maxval, offset = _pnm_header(payload)
    channels = 3 if magic == b"P6" else 1
    expected = width * height * channels
    raster = payload[offset : offset + expected]
    if len(raster) != expected:
        raise MediaDecodeError("PNM raster is truncated")
    data = np.frombuffer(raster, dtype=np.uint8).reshape(height, width, channels)
    if maxval != 255:
        data = (data.astype(np.uint16) * 255 // maxval).astype(np.uint8)
    return _MediaAsset(
        frames=_image_from_array(data, "pnm"),
        audio=None,
        frame_rate=DEFAULT_FRAME_RATE,
        sample_rate=Fraction(DEFAULT_AUDIO_SAMPLE_RATE),
        mode=RENDER_SOURCE_MODE_REAL,
        digest=digest,
    )


def _media_from_npy(payload: bytes, digest: str) -> _MediaAsset:
    import io

    import numpy as np

    try:
        array = np.load(io.BytesIO(payload), allow_pickle=False)
    except (ValueError, OSError) as exc:
        raise MediaDecodeError(f"npy payload is not decodable: {exc}") from exc
    if not isinstance(array, np.ndarray):
        raise MediaDecodeError("npy payload is not a single array")
    looks_like_audio = array.ndim == 1 or (array.ndim == 2 and array.shape[1] in (1, 2))
    if looks_like_audio:
        return _MediaAsset(
            frames=None,
            audio=_audio_from_array(array, "npy"),
            frame_rate=DEFAULT_FRAME_RATE,
            sample_rate=Fraction(DEFAULT_AUDIO_SAMPLE_RATE),
            mode=RENDER_SOURCE_MODE_REAL,
            digest=digest,
        )
    return _MediaAsset(
        frames=_image_from_array(array, "npy"),
        audio=None,
        frame_rate=DEFAULT_FRAME_RATE,
        sample_rate=Fraction(DEFAULT_AUDIO_SAMPLE_RATE),
        mode=RENDER_SOURCE_MODE_REAL,
        digest=digest,
    )


def _media_from_png(payload: bytes, digest: str) -> _MediaAsset:
    import io

    import numpy as np

    try:
        from PIL import Image
    except ModuleNotFoundError as exc:  # pragma: no cover - Pillow is a declared dependency
        raise MediaDecodeError("PNG decoding needs Pillow, which is not installed") from exc
    try:
        with Image.open(io.BytesIO(payload)) as image:
            array = np.array(image.convert("RGB"))
    except (OSError, ValueError) as exc:
        raise MediaDecodeError(f"PNG payload is not decodable: {exc}") from exc
    return _MediaAsset(
        frames=_image_from_array(array, "png"),
        audio=None,
        frame_rate=DEFAULT_FRAME_RATE,
        sample_rate=Fraction(DEFAULT_AUDIO_SAMPLE_RATE),
        mode=RENDER_SOURCE_MODE_REAL,
        digest=digest,
    )


def _media_from_container(payload: bytes, digest: str) -> _MediaAsset:
    import numpy as np

    header, frames, audio = _decode_container(payload)
    return _MediaAsset(
        frames=_image_from_array(frames.astype(np.uint8), "workbench container"),
        audio=_audio_from_array(audio, "workbench container"),
        frame_rate=Fraction(int(header["frame_rate"])),
        sample_rate=Fraction(int(header["audio_sample_rate"])),
        mode=RENDER_SOURCE_MODE_REAL,
        digest=digest,
    )


def _decode_media_file(path: Path) -> _MediaAsset:
    """Decode a real media file exactly, or fail closed with the reason."""
    if not isinstance(path, Path):
        raise TypeError("media path must be a pathlib.Path")
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise MediaDecodeError(f"media file {path.name!r} does not exist") from exc
    if stat.S_ISLNK(info.st_mode):
        raise MediaDecodeError(f"media file {path.name!r} is a symlink; refusing to follow it")
    if not stat.S_ISREG(info.st_mode):
        raise MediaDecodeError(f"media file {path.name!r} is not a regular file")
    payload = _read_media_bytes(path)
    digest = hashlib.sha256(payload).hexdigest()
    suffix = path.suffix.lower()
    if suffix == ".wav":
        return _media_from_wav(payload, digest)
    if suffix in {".ppm", ".pgm", ".pnm"}:
        return _media_from_pnm(payload, digest)
    if suffix == ".npy":
        return _media_from_npy(payload, digest)
    if suffix == ".png":
        return _media_from_png(payload, digest)
    if suffix == _ARTIFACT_SUFFIX:
        return _media_from_container(payload, digest)
    raise MediaDecodeError(f"media file {path.name!r} has an unsupported extension {suffix!r}")


def _assert_inside_asset_roots(path: Path, roots: Sequence[Path]) -> Path:
    """Refuse a ``source_path`` that resolves outside the allowed roots (P1-4)."""
    resolved = path.resolve(strict=True)
    for root in roots:
        candidate = Path(root).resolve()
        if resolved == candidate or resolved.is_relative_to(candidate):
            return resolved
    raise PermissionError(
        f"source_path {str(path)!r} is outside allowed asset roots "
        f"({', '.join(str(root) for root in roots)})"
    )


def _render_clip(
    fingerprint: Mapping[str, Any],
    *,
    allowed_asset_roots: Sequence[Path] | None = None,
) -> _RenderClip:
    seed = _digest_seed(fingerprint)
    gain_db = float(fingerprint.get("gain_db", 0.0))
    source_path = fingerprint.get("source_path")
    media = None
    if isinstance(source_path, str) and source_path:
        path = Path(source_path)
        if allowed_asset_roots is not None:
            _assert_inside_asset_roots(path, allowed_asset_roots)
        media = _decode_media_file(path)
        # The clip *declares* the digest of the media it names.  Decoding the
        # file tells us its actual digest, so the two must agree: otherwise a
        # caller could seal a passport that attests to bytes nobody rendered.
        declared = fingerprint.get("asset_sha256")
        if isinstance(declared, str) and declared:
            if not hmac.compare_digest(media.digest.lower(), declared.lower()):
                raise ArtifactIntegrityError(
                    "Source media file SHA-256 digest does not match declared clip sha256_digest"
                )
    return _RenderClip(
        start=_fraction_field(fingerprint, "timeline_in", "0/1"),
        duration=_fraction_field(fingerprint, "duration", "0/1"),
        fade_in=_fraction_field(fingerprint, "fade_in", "0/1"),
        fade_out=_fraction_field(fingerprint, "fade_out", "0/1"),
        gain=10.0 ** (gain_db / 20.0),
        tone_hz=180.0 + 12.0 * (seed[3] % 12),
        tint=(
            0.35 + 0.6 * seed[0] / 255.0,
            0.35 + 0.6 * seed[1] / 255.0,
            0.35 + 0.6 * seed[2] / 255.0,
        ),
        crossfade_law=str(fingerprint.get("crossfade_law", _LINEAR_LAW)),
        effects=_normalise_effects(fingerprint.get("effects")),
        source_in=_fraction_field(fingerprint, "source_in", "0/1"),
        media=media,
    )


def _render_clips(
    manifest: TimelineManifest,
    *,
    allowed_asset_roots: Sequence[Path] | None = None,
) -> tuple[_RenderClip, ...]:
    clips = []
    for fingerprint in manifest.clip_fingerprints:
        clip = _render_clip(fingerprint, allowed_asset_roots=allowed_asset_roots)
        if clip.duration > 0:
            clips.append(clip)
    return tuple(clips)


def _resample_video(frames: Any, width: int, height: int) -> Any:
    """Nearest-neighbour resample of ``(n, h, w, c)`` to ``(n, height, width, c)``."""
    import numpy as np

    stack = np.asarray(frames)
    source_h, source_w = stack.shape[1], stack.shape[2]
    rows = (np.arange(height) * source_h // height).astype(int)
    columns = (np.arange(width) * source_w // width).astype(int)
    return stack[:, rows][:, :, columns]


def _resample_audio(audio: Any, target: int) -> Any:
    """Nearest-neighbour resample of ``(n, c)`` audio to ``target`` samples."""
    import numpy as np

    source = np.asarray(audio)
    if source.shape[0] == target:
        return source
    indexes = (np.arange(target) * source.shape[0] // target).astype(int)
    return source[indexes]


def _clip_frame_stack(
    clip: _RenderClip,
    xx: Any,
    yy: Any,
    *,
    width: int,
    height: int,
    frame_rate: Fraction,
    frames: int,
) -> Any:
    """``(frames, height, width, 3)`` layer for one clip with its effects applied."""
    import numpy as np

    if clip.media is not None and clip.media.frames is not None:
        source = _resample_video(clip.media.frames, width, height)
        positions = (
            float(clip.source_in)
            + np.arange(frames, dtype=np.float64) / float(frame_rate)
            - float(clip.start)
        ) * float(clip.media.frame_rate)
        indexes = np.floor(positions).astype(int) % source.shape[0]
        stack = source[indexes]
    elif clip.media is not None:
        # An audio-only clip still contributes its deterministic luma preview.
        stack = np.broadcast_to(
            _clip_layer(clip, xx, yy).astype(np.float64), (frames, height, width, 3)
        )
    else:
        stack = np.broadcast_to(
            _clip_layer(clip, xx, yy).astype(np.float64), (frames, height, width, 3)
        ).copy()
    rendered, _ = _apply_effects(stack, None, clip.effects)
    return rendered


def _clip_audio_block(clip: _RenderClip, first: int, last: int, sample_rate: Fraction) -> Any:
    """``(last-first, 2)`` audio block for one clip with its effects applied."""
    import numpy as np

    count = last - first
    rate = float(sample_rate)
    local = np.arange(first, last, dtype=np.float64) / rate - float(clip.start)
    if clip.media is not None and clip.media.audio is not None:
        source = clip.media.audio
        offset = int(clip.source_in * clip.media.sample_rate)
        positions = (offset + np.arange(count, dtype=np.int64)) % source.shape[0]
        block = source[positions]
    else:
        block = np.stack(
            [
                0.35 * np.sin(2.0 * np.pi * clip.tone_hz * local),
                0.35 * np.sin(2.0 * np.pi * clip.tone_hz * 1.005 * local),
            ],
            axis=1,
        )
    _, rendered = _apply_effects(None, block, clip.effects)
    return rendered


def _synthesize_frames(
    clips: Sequence[_RenderClip],
    *,
    width: int,
    height: int,
    frame_rate: Fraction,
    frames: int,
) -> Any:
    """Deterministic ``(frames, height, width, 3)`` float64 BT.709 preview."""
    import numpy as np

    yy = np.arange(height, dtype=np.float64).reshape(height, 1) / float(height)
    xx = np.arange(width, dtype=np.float64).reshape(1, width) / float(width)
    output = np.zeros((frames, height, width, 3), dtype=np.float64)
    for clip in clips:
        first, last = _frame_window(clip, frame_rate, frames)
        if last <= first:
            continue
        stack = _clip_frame_stack(
            clip, xx, yy, width=width, height=height, frame_rate=frame_rate, frames=frames
        )
        offsets = np.arange(frames, dtype=np.float64) / float(frame_rate) - float(clip.start)
        weights = _fade_envelope(clip, offsets).reshape(frames, 1, 1, 1)
        output += weights * stack
    return np.clip(output, 0.0, 1.0)


def _synthesize_audio(
    clips: Sequence[_RenderClip],
    *,
    sample_rate: Fraction,
    frame_rate: Fraction,
    frames: int,
) -> Any:
    """Deterministic ``(samples, 2)`` float64 stereo PCM buffer in ``[-1, 1]``."""
    import numpy as np

    total = _samples_per_frame(sample_rate, frame_rate) * frames
    rate = float(sample_rate)
    stereo = np.zeros((total, 2), dtype=np.float64)
    for clip in clips:
        first, last = _sample_window(clip, sample_rate, total)
        if last <= first:
            continue
        block = _clip_audio_block(clip, first, last, sample_rate)
        offsets = np.arange(first, last, dtype=np.float64) / rate - float(clip.start)
        stereo[first:last] += _fade_envelope(clip, offsets).reshape(-1, 1) * block
    return np.clip(stereo, -1.0, 1.0)


def _encode_wav(sample_rate: int, audio: Any) -> bytes:
    """Standard RIFF/WAVE bytes for the rendered audio (``wave``/ffmpeg readable)."""
    import io
    import wave as wave_module

    import numpy as np

    pcm = np.round(np.asarray(audio, dtype=np.float64) * 32767.0).astype("<i2")
    buffer = io.BytesIO()
    with wave_module.open(buffer, "wb") as handle:
        handle.setnchannels(int(pcm.shape[1]))
        handle.setsampwidth(2)
        handle.setframerate(int(sample_rate))
        handle.setnframes(int(pcm.shape[0]))
        handle.writeframes(pcm.tobytes(order="C"))
    return buffer.getvalue()


def _wav_frame_count(payload: bytes) -> int:
    """Re-open a WAV payload with the standard reader and count its frames."""
    import io
    import wave as wave_module

    try:
        with wave_module.open(io.BytesIO(payload), "rb") as handle:
            return int(handle.getnframes())
    except (wave_module.Error, EOFError) as exc:
        raise ArtifactIntegrityError(f"the WAV export is not decodable: {exc}") from exc


def _encode_container(header: Mapping[str, Any], frames: Any, audio: Any) -> bytes:
    """Serialize a render into the versioned workbench container."""
    import numpy as np

    header_bytes = _canonical_text(dict(header)).encode("utf-8")
    pcm = np.round(np.asarray(audio, dtype=np.float64) * 32767.0).astype("<i2")
    return (
        _CONTAINER_MAGIC
        + len(header_bytes).to_bytes(8, "big")
        + header_bytes
        + np.asarray(frames, dtype=np.uint8).tobytes(order="C")
        + pcm.tobytes(order="C")
    )


def _container_shape(header: Mapping[str, Any]) -> tuple[int, int, int, int, int]:
    def _positive_int(key: str) -> int:
        value = header.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ArtifactIntegrityError(f"container header field {key!r} is not a positive int")
        return value

    return (
        _positive_int("width"),
        _positive_int("height"),
        _positive_int("frames"),
        _positive_int("samples_per_channel"),
        _positive_int("channels"),
    )


def _decode_container(blob: bytes) -> tuple[dict[str, Any], Any, Any]:
    """Parse a container, refusing anything that is not exactly well formed."""
    import numpy as np

    if not blob.startswith(_CONTAINER_MAGIC):
        raise ArtifactIntegrityError("rendered artifact is not a workbench container")
    offset = len(_CONTAINER_MAGIC)
    if len(blob) < offset + 8:
        raise ArtifactIntegrityError("rendered artifact is missing its header length")
    header_length = int.from_bytes(blob[offset : offset + 8], "big")
    offset += 8
    try:
        header = json.loads(blob[offset : offset + header_length].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ArtifactIntegrityError(
            f"rendered artifact header is not canonical JSON: {exc}"
        ) from exc
    if not isinstance(header, dict):
        raise ArtifactIntegrityError("rendered artifact header is not an object")
    width, height, frames, samples, channels = _container_shape(header)
    offset += header_length
    frame_bytes = width * height * 3 * frames
    audio_bytes = samples * channels * 2
    if len(blob) != offset + frame_bytes + audio_bytes:
        raise ArtifactIntegrityError("rendered artifact length does not match its header")
    decoded_frames = np.frombuffer(blob[offset : offset + frame_bytes], dtype=np.uint8).reshape(
        (frames, height, width, 3)
    )
    decoded_audio = np.frombuffer(blob[offset + frame_bytes :], dtype="<i2").reshape(
        (samples, channels)
    )
    return header, decoded_frames, decoded_audio


def _strict_float(value: Any, *, sentinel: float, name: str) -> float:
    number = float(value)
    if math.isnan(number):
        raise ValueError(f"{name} is not a number")
    if math.isinf(number):
        return sentinel
    return number


def _require_key_entropy(material: bytes) -> bytes:
    """Refuse a short or trivial key instead of silently hashing it (P1-6).

    ``hashlib.sha256("abc")`` produces 32 uniform bytes, which looks like a
    strong key but carries the entropy of ``"abc"``: the digest launders a weak
    secret into a signature that is as forgeable as the secret is guessable.
    """
    if len(material) < _MIN_KEY_BYTES:
        raise WorkbenchConfigurationError(
            f"Workbench signing key must be at least {_MIN_KEY_BYTES} high-entropy bytes"
        )
    if len(set(material)) < _MIN_KEY_DISTINCT:
        raise WorkbenchConfigurationError(
            "Workbench signing key must be at least "
            f"{_MIN_KEY_BYTES} high-entropy bytes ({len(set(material))} distinct byte "
            f"values; at least {_MIN_KEY_DISTINCT} required)"
        )
    return material


def _normalise_signing_key(signing_key: Any) -> bytes:
    """Normalise an explicit or configured key to signing bytes."""
    if isinstance(signing_key, str):
        text = signing_key.strip()
        if not text:
            raise WorkbenchConfigurationError("signing key must not be empty")
        # A 64-character hex string is a 32-byte key written down, not a
        # passphrase: decode it rather than hashing its ASCII spelling.
        if len(text) == _KEY_BYTES * 2:
            try:
                decoded = bytes.fromhex(text)
            except ValueError:
                decoded = b""
            if len(decoded) == _KEY_BYTES:
                return _require_key_entropy(decoded)
        raw = text.encode("utf-8")
        _require_key_entropy(raw)
        return hashlib.sha256(_KEY_DOMAIN + raw).digest()
    if isinstance(signing_key, (bytes, bytearray)):
        return _require_key_entropy(bytes(signing_key))
    raise TypeError("signing key must be str, bytes, or None")


def _key_file_path(db_path: Path) -> Path:
    return db_path.with_suffix(_KEY_FILE_SUFFIX)


def _load_or_create_key_file(db_path: Path) -> bytes:
    """Load (or atomically create) the durable per-ledger signing key.

    A random per-instance key would make every ``verify_sealed_passport`` after
    a restart fail, so a local ledger keeps its key beside itself.  The file is
    created ``O_CREAT | O_EXCL`` with mode ``0o600`` and ``fsync``-ed, so two
    processes racing to open the same fresh ledger end up sharing one key
    instead of silently sealing half the passports with a key the other half
    cannot verify.
    """
    if str(db_path) == ":memory:":
        # An in-memory ledger cannot outlive the process, so there is nothing to
        # persist; the key still never comes from a constant.
        return secrets.token_bytes(_KEY_BYTES)
    key_path = _key_file_path(db_path)
    try:
        existing = key_path.read_bytes()
    except FileNotFoundError:
        existing = None
    if existing is not None:
        return _validated_key_file(key_path, existing)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    material = secrets.token_bytes(_KEY_BYTES)
    try:
        descriptor = os.open(key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return _validated_key_file(key_path, key_path.read_bytes())
    try:
        os.write(descriptor, material)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.chmod(key_path, 0o600)
    return material


def _validated_key_file(key_path: Path, payload: bytes) -> bytes:
    if len(payload) != _KEY_BYTES:
        raise WorkbenchConfigurationError(
            f"signing key file {key_path.name!r} carries {len(payload)} bytes; "
            f"expected {_KEY_BYTES}"
        )
    return payload


class WorkbenchOrchestrator:
    """Durable vertical-slice executor over a SQLite WAL ledger."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        cas_dir: str | Path | None = None,
        signing_key: str | bytes | None = None,
        require_configured_key: bool = False,
        allowed_asset_roots: Sequence[str | Path] | None = None,
        reservation_lease_seconds: float | None = None,
    ) -> None:
        self._db_path = str(db_path)
        self._cas_dir = None if cas_dir is None else str(cas_dir)
        self._conn: sqlite3.Connection | None = None
        self._attempt_artifacts: list[str] = []
        self._signing_key = self._resolve_signing_key(
            signing_key,
            Path(self._db_path),
            require_configured_key=require_configured_key,
        )
        self._allowed_asset_roots = self._resolve_asset_roots(allowed_asset_roots)
        self._lease_seconds = self._resolve_lease_seconds(reservation_lease_seconds)

    # ------------------------------------------------------ configuration --

    def _resolve_asset_roots(
        self, allowed_asset_roots: Sequence[str | Path] | None
    ) -> tuple[Path, ...]:
        """Directories a clip's ``source_path`` may live in (P1-4).

        Without this, ``source_path`` is an arbitrary local-file read primitive:
        a caller with a valid token could point a clip at any file the process
        can open and get its content hashed into a "verified" artifact.  The
        default is the ledger's own directory (the deployment's storage root),
        which callers must widen explicitly — via the constructor or
        ``NEXUS_WORKBENCH_ASSET_ROOTS`` — to read anything else.
        """
        candidates: list[str | Path] = []
        if allowed_asset_roots is not None:
            candidates.extend(allowed_asset_roots)
        else:
            configured = os.environ.get("NEXUS_WORKBENCH_ASSET_ROOTS", "").strip()
            if configured:
                candidates.extend(part for part in configured.split(os.pathsep) if part.strip())
        if not candidates:
            ledger = Path(self._db_path)
            candidates.append(ledger.parent if str(ledger) != ":memory:" else Path.cwd())
        roots = tuple(Path(candidate).expanduser().resolve() for candidate in candidates)
        return roots

    @staticmethod
    def _resolve_lease_seconds(reservation_lease_seconds: float | None) -> float:
        """How long an ``IN_PROGRESS`` reservation is considered alive."""
        if reservation_lease_seconds is None:
            configured = os.environ.get("NEXUS_WORKBENCH_LEASE_SECONDS", "").strip()
            lease = float(configured) if configured else _DEFAULT_LEASE_SECONDS
        else:
            if (
                isinstance(reservation_lease_seconds, bool)
                or not isinstance(reservation_lease_seconds, (int, float))
                or not math.isfinite(float(reservation_lease_seconds))
                or float(reservation_lease_seconds) <= 0.0
            ):
                raise WorkbenchConfigurationError("reservation lease must be a positive number")
            lease = float(reservation_lease_seconds)
        if lease <= 0.0:
            raise WorkbenchConfigurationError("reservation lease must be a positive number")
        return lease

    @property
    def allowed_asset_roots(self) -> tuple[Path, ...]:
        return self._allowed_asset_roots

    @property
    def reservation_lease_seconds(self) -> float:
        return self._lease_seconds

    def _resolve_signing_key(
        self,
        signing_key: bytes | str | None,
        db_path: Path,
        *,
        require_configured_key: bool = False,
    ) -> bytes:
        """Resolve the passport signing key, fail-closed in production.

        Order: an explicitly supplied key, then the environment
        (``NEXUS_WORKBENCH_SIGNING_KEY``, then the legacy
        ``NEXUS_WORKBENCH_PASSPORT_KEY``), then -- unless production or
        ``require_configured_key`` demands a real secret -- the durable per-ledger
        key file.  A key that silently changes between two ``db_path`` instances
        would make every sealed passport unverifiable after a restart, which is
        exactly the bug this ordering closes.
        """
        if signing_key is not None:
            return _normalise_signing_key(signing_key)
        for name in (_KEY_ENV, _LEGACY_KEY_ENV):
            configured = os.environ.get(name)
            if configured:
                return _normalise_signing_key(configured)
        if require_configured_key or os.environ.get(_ENV_NAME) == "production":
            raise WorkbenchConfigurationError(
                f"{_KEY_ENV} is required in production (no signing key was supplied)"
            )
        return _load_or_create_key_file(db_path)

    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        path = Path(self._db_path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS workbench_runs_v2 ("
            "project_id TEXT NOT NULL, "
            "idempotency_key TEXT NOT NULL, "
            "payload_hash TEXT NOT NULL, "
            "parent_revision_id TEXT NOT NULL, "
            "revision_pin TEXT NOT NULL, "
            "report_json TEXT NOT NULL, "
            "created_at TEXT NOT NULL, "
            "status TEXT NOT NULL DEFAULT 'COMPLETED', "
            "lease_expires_at_ns INTEGER NOT NULL DEFAULT 0, "
            "attempt_fencing_token INTEGER NOT NULL DEFAULT 0, "
            "PRIMARY KEY (project_id, idempotency_key))"
        )
        # A ledger created before reservations existed keeps working: the column
        # is added in place and every pre-existing row is a completed run.
        columns = {row[1] for row in conn.execute("PRAGMA table_info(workbench_runs_v2)")}
        if "status" not in columns:
            conn.execute(
                "ALTER TABLE workbench_runs_v2 ADD COLUMN status TEXT NOT NULL DEFAULT 'COMPLETED'"
            )
        # Same in-place migration for the lease/fencing pair: a ledger written by
        # an older build keeps working, and its rows read as "lease long expired,
        # attempt 0", which the recovery path reclaims on the next execution.
        if "lease_expires_at_ns" not in columns:
            conn.execute(
                "ALTER TABLE workbench_runs_v2 ADD COLUMN lease_expires_at_ns INTEGER "
                "NOT NULL DEFAULT 0"
            )
        if "attempt_fencing_token" not in columns:
            conn.execute(
                "ALTER TABLE workbench_runs_v2 ADD COLUMN attempt_fencing_token INTEGER "
                "NOT NULL DEFAULT 0"
            )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS workbench_steps_v2 ("
            "project_id TEXT NOT NULL, "
            "idempotency_key TEXT NOT NULL, "
            "stage TEXT NOT NULL, "
            "receipt_json TEXT NOT NULL, "
            "FOREIGN KEY (project_id, idempotency_key) "
            "REFERENCES workbench_runs_v2(project_id, idempotency_key))"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS workbench_passports ("
            "passport_id TEXT PRIMARY KEY, "
            "project_id TEXT NOT NULL, "
            "idempotency_key TEXT NOT NULL, "
            "revision_pin TEXT NOT NULL, "
            "timeline_manifest_sha256 TEXT NOT NULL, "
            "rendered_artifact_sha256 TEXT NOT NULL, "
            "prev_passport_sha256 TEXT NOT NULL, "
            "merkle_root_sha256 TEXT NOT NULL, "
            "passport_sha256 TEXT NOT NULL, "
            "passport_json TEXT NOT NULL, "
            "created_at TEXT NOT NULL, "
            "UNIQUE (project_id, idempotency_key), "
            "FOREIGN KEY (project_id, idempotency_key) "
            "REFERENCES workbench_runs_v2(project_id, idempotency_key))"
        )
        conn.commit()
        self._conn = conn
        return conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> WorkbenchOrchestrator:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---------------------------------------------------------------- CAS --

    def _cas_directory(self) -> Path:
        if self._cas_dir is None:
            # The CAS lives beside its ledger, not in a fresh temp directory:
            # a restarted orchestrator must still find (and re-verify) the
            # artifacts its own passports name.
            self._cas_dir = (
                tempfile.mkdtemp(prefix="nexus-workbench-cas-")
                if self._db_path == ":memory:"
                else str(Path(self._db_path).with_suffix(".cas"))
            )
        directory = Path(self._cas_dir)
        directory.mkdir(parents=True, exist_ok=True)
        if directory.is_symlink():
            raise ArtifactIntegrityError("CAS directory must not be a symlink")
        return directory

    def _cas_path(self, digest: str, suffix: str) -> Path:
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or not all(character in "0123456789abcdef" for character in digest)
        ):
            raise ValueError("digest must be 64 lowercase hex characters")
        return self._cas_directory() / f"{digest}{suffix}"

    def cas_path_for(self, digest: str) -> Path:
        """The CAS location of ``digest`` (whether or not it has been written)."""
        return self._cas_path(digest, _ARTIFACT_SUFFIX)

    def wav_path_for(self, digest: str) -> Path:
        """The CAS location of the standard WAV export of ``digest``."""
        return self._cas_path(digest, _WAV_SUFFIX)

    def _store_blob(self, digest: str, payload: bytes, *, suffix: str) -> Path:
        """Atomically store ``payload`` under ``digest``, re-verifying any peer."""
        destination = self._cas_path(digest, suffix)
        if os.path.lexists(destination):
            info = os.lstat(destination)
            if not stat.S_ISREG(info.st_mode):
                raise ArtifactIntegrityError(f"CAS entry {destination.name} is not a regular file")
            if hashlib.sha256(destination.read_bytes()).hexdigest() != digest:
                raise ArtifactIntegrityError(
                    f"CAS entry {destination.name} does not match its content address"
                )
            return destination
        descriptor, temporary = tempfile.mkstemp(
            dir=str(destination.parent), prefix=".workbench-", suffix=".tmp"
        )
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, destination)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        self._fsync_directory(destination.parent)
        return destination

    def _store_artifact(self, digest: str, payload: bytes) -> Path:
        return self._store_blob(digest, payload, suffix=_ARTIFACT_SUFFIX)

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        """``fsync`` a directory so a rename survives a crash.

        ``os.replace`` is atomic, but the *directory entry* is only durable once
        the directory itself is flushed; without this a power loss can leave the
        database pointing at a CAS path that no longer exists.
        """
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _discard_artifact(self, digest: str) -> None:
        """Remove a CAS entry written by a failed attempt (best effort)."""
        for suffix in (_ARTIFACT_SUFFIX, _WAV_SUFFIX):
            try:
                self._cas_path(digest, suffix).unlink(missing_ok=True)
            except (OSError, ValueError):
                continue

    # ------------------------------------------------------------- render --

    def _render_and_verify(self, manifest: TimelineManifest, frames: int) -> RenderVerification:
        """Synthesize, persist, re-read, and measure the rendered artifact."""
        import numpy as np

        from nexus_ai_agent.creative.studio_workbench.media_viewer_geometry import (
            compute_luma_waveform,
            verify_cie1976_gamut_compliance,
        )
        from nexus_ai_agent.creative.studio_workbench.revision_comparator import (
            compute_audio_revision_delta,
            compute_visual_revision_delta,
        )

        frame_rate = Fraction(manifest.frame_rate)
        sample_rate = Fraction(manifest.audio_sample_rate)
        clips = _render_clips(manifest, allowed_asset_roots=self._allowed_asset_roots)
        real_clips = sum(1 for clip in clips if clip.media is not None)
        _verified_media = [
            (
                str(fingerprint.get("clip_id")),
                str(clip.media.digest),
                str(fingerprint.get("source_path")),
            )
            for fingerprint, clip in zip(manifest.clip_fingerprints, clips, strict=False)
            if clip.media is not None
        ]
        reference = _synthesize_frames(
            clips,
            width=manifest.canvas_width,
            height=manifest.canvas_height,
            frame_rate=frame_rate,
            frames=frames,
        )
        audio_reference = _synthesize_audio(
            clips, sample_rate=sample_rate, frame_rate=frame_rate, frames=frames
        )
        samples = _samples_per_frame(sample_rate, frame_rate) * frames
        # The artifact also ships a *standard* export: the wbx container is the
        # content-addressed record, the WAV is what ffmpeg/``wave`` can read.
        wav_bytes = _encode_wav(int(sample_rate), audio_reference)
        wav_digest = hashlib.sha256(wav_bytes).hexdigest()
        if _wav_frame_count(wav_bytes) != samples:
            raise ArtifactIntegrityError(
                "the WAV export does not carry every rendered sample (truncation)"
            )
        self._store_blob(wav_digest, wav_bytes, suffix=_WAV_SUFFIX)
        header = {
            "audio_sample_rate": manifest.audio_sample_rate,
            "channels": 2,
            "frame_rate": manifest.frame_rate,
            "frames": frames,
            "height": manifest.canvas_height,
            "samples_per_channel": samples,
            "version": 1,
            "width": manifest.canvas_width,
        }
        container = _encode_container(
            header, np.round(reference * 255.0).astype(np.uint8), audio_reference
        )
        digest = hashlib.sha256(container).hexdigest()
        artifact_path = self._store_artifact(digest, container)
        self._attempt_artifacts.append(digest)
        stored = artifact_path.read_bytes()
        if hashlib.sha256(stored).hexdigest() != digest:
            raise ArtifactIntegrityError("stored artifact no longer matches its content address")
        _, stored_frames, stored_audio = _decode_container(stored)
        decoded = stored_frames.astype(np.float64) / 255.0
        decoded_audio = stored_audio.astype(np.float64) / 32768.0

        psnr_values: list[float] = []
        ssim_values: list[float] = []
        delta_e_means: list[float] = []
        delta_e_maxima: list[float] = []
        for index in range(frames):
            delta = compute_visual_revision_delta(reference[index], decoded[index])
            psnr_values.append(delta.psnr_db)
            ssim_values.append(delta.ssim)
            delta_e_means.append(delta.mean_delta_e00)
            delta_e_maxima.append(delta.max_delta_e00)
        audio_delta = compute_audio_revision_delta(
            audio_reference.reshape(-1), decoded_audio.reshape(-1), float(sample_rate)
        )
        mean_frame = decoded.mean(axis=0)
        waveform = compute_luma_waveform(mean_frame, "BT709")
        gamut = verify_cie1976_gamut_compliance(mean_frame, "BT709")

        psnr_db = _strict_float(
            sum(psnr_values) / len(psnr_values), sentinel=IDENTICAL_PSNR_DB, name="psnr_db"
        )
        ssim = _strict_float(sum(ssim_values) / len(ssim_values), sentinel=1.0, name="ssim")
        mean_delta_e00 = _strict_float(
            sum(delta_e_means) / len(delta_e_means), sentinel=0.0, name="mean_delta_e00"
        )
        quality_ok = (
            psnr_db >= MIN_PSNR_DB
            and ssim >= MIN_SSIM
            and mean_delta_e00 <= MAX_MEAN_DELTA_E00
            and gamut.status.value != "out_of_gamut"
        )
        return RenderVerification(
            rendered_artifact_sha256=digest,
            rendered_byte_size=len(container),
            frame_count=frames,
            width=manifest.canvas_width,
            height=manifest.canvas_height,
            audio_sample_rate=int(sample_rate),
            audio_sample_count=samples,
            luma_mean=_strict_float(waveform.mean_luma, sentinel=0.0, name="luma_mean"),
            luma_max=_strict_float(waveform.max_luma, sentinel=0.0, name="luma_max"),
            luma_peak_bin=int(waveform.peak_bin),
            gamut_status=gamut.status.value,
            gamut_out_of_gamut_fraction=_strict_float(
                gamut.out_of_gamut_fraction, sentinel=0.0, name="gamut_out_of_gamut_fraction"
            ),
            psnr_db=psnr_db,
            ssim=ssim,
            mean_delta_e00=mean_delta_e00,
            max_delta_e00=_strict_float(max(delta_e_maxima), sentinel=0.0, name="max_delta_e00"),
            lufs=_strict_float(audio_delta.cand_lufs, sentinel=SILENCE_LOUDNESS, name="lufs"),
            true_peak_dbtp=_strict_float(
                audio_delta.cand_true_peak_dbtp, sentinel=SILENCE_LOUDNESS, name="true_peak_dbtp"
            ),
            spectral_centroid_hz=_strict_float(
                audio_delta.cand_centroid_hz, sentinel=0.0, name="spectral_centroid_hz"
            ),
            quality_ok=quality_ok,
            render_source_mode=(
                RENDER_SOURCE_MODE_REAL
                if clips and real_clips == len(clips)
                else RENDER_SOURCE_MODE_SYNTHETIC
            ),
            real_media_clip_count=real_clips,
            synthetic_clip_count=len(clips) - real_clips,
            rendered_wav_sha256=wav_digest,
            rendered_wav_byte_size=len(wav_bytes),
            source_media_sha256=tuple(
                (clip_id, media_digest) for clip_id, media_digest, _path in _verified_media
            ),
        )

    # ----------------------------------------------------------- passport --

    def _merkle_root_for(self, receipts: Sequence[Mapping[str, Any]]) -> str:
        return rfc6962_merkle_root(
            tuple(_canonical_text(dict(receipt)).encode("utf-8") for receipt in receipts)
        )

    def _previous_passport(self, conn: sqlite3.Connection, project_id: str) -> str:
        row = conn.execute(
            "SELECT passport_sha256 FROM workbench_passports WHERE project_id = ? "
            "ORDER BY rowid DESC LIMIT 1",
            (project_id,),
        ).fetchone()
        return GENESIS_PASSPORT_SHA256 if row is None else str(row[0])

    def _sign(self, passport: ArtifactPassport) -> str:
        return hmac.new(
            self._signing_key,
            _canonical_text(passport.unsigned_payload()).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def _stage_receipts(
        self,
        *,
        project_id: str,
        plan_digest: str,
        revision_pin: str,
        timeline_digest: str,
        render: RenderVerification,
        decision: str,
        parent_revision_id: str,
        manifest_sha256: str,
    ) -> list[dict[str, Any]]:
        """The seven stage receipts, in :data:`PIPELINE_STAGES` order."""
        metrics_sha256 = canonical_hash(render.to_payload())
        return [
            _stage_receipt("project", canonical_hash({"project_id": project_id})),
            _stage_receipt("plan", plan_digest),
            _stage_receipt("revision_pin", revision_pin),
            _stage_receipt("compile", timeline_digest),
            _stage_receipt(
                "render_verify",
                render.rendered_artifact_sha256,
                metrics=render.to_payload(),
            ),
            _stage_receipt(
                "passport_seal",
                canonical_hash(
                    {
                        "metrics": metrics_sha256,
                        "parent_revision_id": parent_revision_id,
                        "timeline_manifest_sha256": manifest_sha256,
                    }
                ),
            ),
            _stage_receipt("decision", canonical_hash({"decision": decision})),
        ]

    def _seal(
        self,
        conn: sqlite3.Connection,
        *,
        project_id: str,
        revision_pin: str,
        manifest_sha256: str,
        artifact_sha256: str,
        artifact_byte_size: int,
        metrics_sha256: str,
        receipts: Sequence[Mapping[str, Any]],
    ) -> ArtifactPassport:
        previous = self._previous_passport(conn, project_id)
        passport_id = canonical_hash(
            {
                "prev_passport_sha256": previous,
                "project_id": project_id,
                "revision_pin": revision_pin,
            }
        )[:32]
        unsigned = ArtifactPassport(
            passport_id=passport_id,
            project_id=project_id,
            revision_pin=revision_pin,
            timeline_manifest_sha256=manifest_sha256,
            rendered_artifact_sha256=artifact_sha256,
            rendered_byte_size=artifact_byte_size,
            render_verification_metrics_sha256=metrics_sha256,
            prev_passport_sha256=previous,
            merkle_root_sha256=self._merkle_root_for(receipts),
            hmac_sha256_signature="",
        )
        return replace(unsigned, hmac_sha256_signature=self._sign(unsigned))

    def verify_passport(self, passport: ArtifactPassport) -> bool:
        """True iff the HMAC over the passport's unsigned payload verifies."""
        if not isinstance(passport, ArtifactPassport):
            raise TypeError("passport must be an ArtifactPassport")
        return hmac.compare_digest(self._sign(passport), passport.hmac_sha256_signature)

    def _passport_row(self, project_id: str, idempotency_key: str) -> sqlite3.Row | None:
        conn = self._connect()
        conn.row_factory = sqlite3.Row
        try:
            row: sqlite3.Row | None = conn.execute(
                "SELECT * FROM workbench_passports WHERE project_id = ? AND idempotency_key = ?",
                (project_id, idempotency_key),
            ).fetchone()
            return row
        finally:
            conn.row_factory = None

    def verify_full_artifact_passport(
        self, project_id: str, idempotency_key: str
    ) -> FullPassportVerificationReport:
        """Verify every link of a sealed passport, fail-closed.

        Seven checks, all of which must hold: the stored passport digest, the
        HMAC signature, the seven stage receipts and their RFC 6962 Merkle root,
        the predecessor passport and *its* signature, the CAS artifact's physical
        bytes (existence, no symlink, byte size, re-hashed content), and the
        revision/manifest binding against the run row.
        """
        if not isinstance(project_id, str) or not project_id:
            raise ValueError("project_id must be a non-empty string")
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ValueError("idempotency_key must be a non-empty string")
        checks: dict[str, bool] = dict.fromkeys(
            (
                "passport_recorded",
                "signature",
                "stage_receipts",
                "merkle_root",
                "previous_passport",
                "cas_artifact",
                "revision_binding",
            ),
            False,
        )
        reasons: dict[str, str] = {
            "passport_recorded": "PASSPORT_MISSING",
            "signature": "SIGNATURE_INVALID",
            "stage_receipts": "STAGE_RECEIPTS_INCOMPLETE",
            "merkle_root": "MERKLE_ROOT_MISMATCH",
            "previous_passport": "PREVIOUS_PASSPORT_INVALID",
            "cas_artifact": "CAS_ARTIFACT_MISSING",
            "revision_binding": "REVISION_BINDING_MISMATCH",
        }
        row = self._passport_row(project_id, idempotency_key)
        if row is None:
            return self._verification_report(checks, "PASSPORT_MISSING")

        def fail(name: str, reason: str | None = None) -> FullPassportVerificationReport:
            return self._verification_report(checks, reason or reasons[name])

        try:
            passport = ArtifactPassport.from_payload(json.loads(str(row["passport_json"])))
        except (TypeError, ValueError, KeyError):
            return self._verification_report(checks, "PASSPORT_DIGEST_MISMATCH")
        checks["passport_recorded"] = passport.sha256() == str(row["passport_sha256"])
        if not checks["passport_recorded"]:
            return fail("passport_recorded", "PASSPORT_DIGEST_MISMATCH")
        checks["signature"] = self.verify_passport(passport)
        if not checks["signature"]:
            return fail("signature")

        conn = self._connect()
        receipts = [
            json.loads(receipt_json)
            for (receipt_json,) in conn.execute(
                "SELECT receipt_json FROM workbench_steps_v2 "
                "WHERE project_id = ? AND idempotency_key = ? ORDER BY rowid",
                (project_id, idempotency_key),
            )
        ]
        checks["stage_receipts"] = [str(receipt.get("stage")) for receipt in receipts] == list(
            PIPELINE_STAGES
        )
        if not checks["stage_receipts"]:
            return fail("stage_receipts")
        checks["merkle_root"] = self._merkle_root_for(receipts) == passport.merkle_root_sha256
        if not checks["merkle_root"]:
            return fail("merkle_root")

        if passport.prev_passport_sha256 == GENESIS_PASSPORT_SHA256:
            checks["previous_passport"] = True
        else:
            previous_row = conn.execute(
                "SELECT passport_json FROM workbench_passports "
                "WHERE project_id = ? AND passport_sha256 = ?",
                (project_id, passport.prev_passport_sha256),
            ).fetchone()
            if previous_row is None:
                return fail("previous_passport", "PREVIOUS_PASSPORT_MISSING")
            try:
                previous = ArtifactPassport.from_payload(json.loads(str(previous_row[0])))
            except (TypeError, ValueError, KeyError):
                return fail("previous_passport", "PREVIOUS_PASSPORT_INVALID")
            checks["previous_passport"] = self.verify_passport(previous)
            if not checks["previous_passport"]:
                return fail("previous_passport")

        artifact = self.cas_path_for(passport.rendered_artifact_sha256)
        try:
            info = os.lstat(artifact)
        except OSError:
            return fail("cas_artifact", "CAS_ARTIFACT_MISSING")
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            return fail("cas_artifact", "CAS_ARTIFACT_CORRUPTED")
        if int(info.st_size) != passport.rendered_byte_size:
            return fail("cas_artifact", "CAS_ARTIFACT_SIZE_MISMATCH")
        if hashlib.sha256(artifact.read_bytes()).hexdigest() != passport.rendered_artifact_sha256:
            return fail("cas_artifact", "CAS_ARTIFACT_CORRUPTED")
        checks["cas_artifact"] = True

        run_row = conn.execute(
            "SELECT revision_pin, created_at FROM workbench_runs_v2 "
            "WHERE project_id = ? AND idempotency_key = ?",
            (project_id, idempotency_key),
        ).fetchone()
        if run_row is None:
            return fail("revision_binding", "RUN_MISSING")
        checks["revision_binding"] = (
            str(run_row[0]) == passport.revision_pin
            and str(row["revision_pin"]) == passport.revision_pin
            and str(row["timeline_manifest_sha256"]) == passport.timeline_manifest_sha256
        )
        if not checks["revision_binding"]:
            return fail("revision_binding")
        return self._verification_report(checks, "OK")

    @staticmethod
    def _verification_report(
        checks: Mapping[str, bool], reason: str
    ) -> FullPassportVerificationReport:
        ordered = tuple((name, bool(checks[name])) for name in checks)
        return FullPassportVerificationReport(
            valid=all(ok for _, ok in ordered),
            reason=reason,
            checks=ordered,
        )

    def verify_sealed_passport(self, project_id: str, idempotency_key: str) -> bool:
        """True iff :meth:`verify_full_artifact_passport` validates every link."""
        return self.verify_full_artifact_passport(project_id, idempotency_key).valid

    def _store_passport(
        self, conn: sqlite3.Connection, idempotency_key: str, passport: ArtifactPassport
    ) -> None:
        conn.execute(
            "INSERT INTO workbench_passports (passport_id, project_id, idempotency_key, "
            "revision_pin, timeline_manifest_sha256, rendered_artifact_sha256, "
            "prev_passport_sha256, merkle_root_sha256, passport_sha256, passport_json, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                passport.passport_id,
                passport.project_id,
                idempotency_key,
                passport.revision_pin,
                passport.timeline_manifest_sha256,
                passport.rendered_artifact_sha256,
                passport.prev_passport_sha256,
                passport.merkle_root_sha256,
                passport.sha256(),
                _canonical_text(passport.to_payload()),
                _utc_now(),
            ),
        )

    # --------------------------------------------------------- the slice --

    def execute_vertical_slice(
        self,
        project_id: str,
        plan: dict[str, Any],
        clips: tuple[Any, ...],
        idempotency_key: str,
        *,
        actor: Actor | None = None,
    ) -> VerticalSliceReport:
        """Run the full slice, or replay the stored report for a duplicate key.

        The work runs in **three phases** so the SQLite write lock never covers a
        render:

        1. ``BEGIN IMMEDIATE``: Law R31 authority, the replay/conflict lookup and
           an ``IN_PROGRESS`` reservation, then ``COMMIT``.
        2. outside any transaction: compile, render, CAS write (with directory
           ``fsync``) and measurement.  A failure discards the CAS entries this
           attempt wrote and drops the reservation.
        3. ``BEGIN IMMEDIATE``: authority again, chain the predecessor passport,
           store the receipts and the sealed passport, mark the reservation
           ``COMPLETED`` and ``COMMIT``.

        Raises :class:`IdempotencyConflictError` when the key is replayed with a
        different request digest, :class:`IdempotencyInFlightError` when the same
        request is still executing, and :class:`SealRejectedError` when the actor
        may not seal.
        """
        if not isinstance(project_id, str) or not project_id:
            raise ValueError("project_id must be a non-empty string")
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ValueError("idempotency_key must be a non-empty string")
        if not isinstance(plan, dict):
            raise TypeError("plan must be a dict")
        if not isinstance(clips, (tuple, list)):
            raise TypeError("clips must be a tuple or list of clips")
        resolved_actor = Actor(actor_id="system") if actor is None else actor
        if not isinstance(resolved_actor, Actor):
            raise TypeError("actor must be an Actor")

        from nexus_ai_agent.creative.studio_workbench.timeline_calculus import RationalTimeline

        timeline = RationalTimeline(tuple(clips))
        manifest = _build_manifest(project_id, plan, timeline.clips)
        frame_rate = Fraction(manifest.frame_rate)
        width, height = _plan_canvas(plan)
        render_options = {
            "frames": _resolve_render_frames(plan, timeline.total_duration.seconds, frame_rate)
        }
        _validate_render_budget(
            len(clips),
            width,
            height,
            render_options["frames"],
            int(Fraction(manifest.audio_sample_rate)),
            frame_rate,
        )
        # The whole canonical plan is bound, so every render/scientific option a
        # caller adds (gamut target, tone map, frame budget) is covered by the
        # digest without a per-option allow-list that could silently miss one.
        canonical_plan = _canonical_value(dict(plan), "plan")
        plan_digest = canonical_hash(canonical_plan)
        request_sha256 = canonical_hash(
            {
                "actor": {
                    "actor_id": resolved_actor.actor_id,
                    "role": resolved_actor.role,
                    "status": resolved_actor.status,
                },
                "plan": canonical_plan,
                "project_id": project_id,
                "render_options": render_options,
                "timeline_manifest": manifest.payload(),
                "timeline_manifest_sha256": manifest.sha256(),
            }
        )

        # ---- Phase 1: authority, replay/conflict, reservation -----------
        #
        # The reservation is a *lease* with a fencing token, not just a status
        # flag: a worker that dies mid-render would otherwise hold its
        # idempotency key forever (every retry answers 409), and a worker that
        # merely stalled would race the retry that recovered its lease.  The
        # token is monotonic per key, so phase 3 can tell "still mine" from
        # "someone took over while I was rendering".
        conn = self._connect()
        now_ns = time.time_ns()
        lease_ns = int(self._lease_seconds * 1_000_000_000)
        fencing_token = 1
        conn.execute("BEGIN IMMEDIATE")
        try:
            self._require_sealing_authority(resolved_actor)
            row = conn.execute(
                "SELECT payload_hash, report_json, status, attempt_fencing_token, "
                "lease_expires_at_ns FROM workbench_runs_v2 "
                "WHERE project_id = ? AND idempotency_key = ?",
                (project_id, idempotency_key),
            ).fetchone()
            if row is not None:
                if str(row[0]) != request_sha256:
                    raise IdempotencyConflictError(
                        f"idempotency key {idempotency_key!r} replayed with a different "
                        f"timeline manifest for project {project_id!r}"
                    )
                status = str(row[2])
                if status == "COMPLETED":
                    conn.execute("COMMIT")
                    return _report_from_payload(json.loads(str(row[1])), idempotent_replay=True)
                if status != "IN_PROGRESS":
                    raise IdempotencyConflictError(
                        f"idempotency key {idempotency_key!r} is in unknown state {status!r}"
                    )
                expires_at_ns = int(row[4] or 0)
                if now_ns < expires_at_ns:
                    raise IdempotencyInFlightError(
                        f"idempotency key {idempotency_key!r} is already executing for "
                        f"project {project_id!r}"
                    )
                # The previous attempt's lease expired: take it over atomically.
                # The UPDATE is guarded by the token we read, so two recoverers
                # cannot both mint attempt N+1.
                previous_token = int(row[3] or 0)
                fencing_token = previous_token + 1
                updated = self._reclaim_expired_reservation(
                    conn,
                    project_id,
                    idempotency_key,
                    expected_token=previous_token,
                    fencing_token=fencing_token,
                    expires_at_ns=now_ns + lease_ns,
                )
                if updated != 1:
                    raise IdempotencyInFlightError(
                        f"idempotency key {idempotency_key!r} was reclaimed concurrently for "
                        f"project {project_id!r}"
                    )
                conn.execute("COMMIT")
            else:
                reservation_parent = self._parent_revision_id(conn, project_id)
                conn.execute(
                    "INSERT INTO workbench_runs_v2 (project_id, idempotency_key, payload_hash, "
                    "parent_revision_id, revision_pin, report_json, created_at, status, "
                    "lease_expires_at_ns, attempt_fencing_token) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'IN_PROGRESS', ?, ?)",
                    (
                        project_id,
                        idempotency_key,
                        request_sha256,
                        reservation_parent,
                        "",
                        "{}",
                        _utc_now(),
                        now_ns + lease_ns,
                        fencing_token,
                    ),
                )
                conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        # ---- Phase 2: render outside the write lock ---------------------
        self._attempt_artifacts = []
        try:
            verification = timeline.verify_timeline_invariants()
            timeline_digest = verification.digest
            manifest_sha256 = manifest.sha256()
            render = self._render_and_verify(manifest, render_options["frames"])
            is_valid = verification.is_valid and render.quality_ok
            decision = "accept" if is_valid else "reject"
        except BaseException:
            for digest in self._attempt_artifacts:
                self._discard_artifact(digest)
            self._attempt_artifacts = []
            self._release_reservation(project_id, idempotency_key, fencing_token)
            raise

        # ---- Phase 3: authority again, chain, seal, persist -------------
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Fencing: only the attempt that still owns the row may publish.
            current = conn.execute(
                "SELECT status, attempt_fencing_token FROM workbench_runs_v2 "
                "WHERE project_id = ? AND idempotency_key = ?",
                (project_id, idempotency_key),
            ).fetchone()
            if (
                current is None
                or str(current[0]) != "IN_PROGRESS"
                or int(current[1] or 0) != fencing_token
            ):
                raise StaleReservationError(
                    f"idempotency key {idempotency_key!r} for project {project_id!r} was "
                    f"superseded by a newer attempt (fencing token {fencing_token}); refusing "
                    f"to overwrite it"
                )
            self._require_sealing_authority(resolved_actor)
            parent_revision_id = self._parent_revision_id(conn, project_id)
            revision_pin = canonical_hash(
                {
                    "parent_revision_id": parent_revision_id,
                    "plan_digest": plan_digest,
                    "project_id": project_id,
                    "timeline_manifest_sha256": manifest_sha256,
                }
            )
            receipts = self._stage_receipts(
                project_id=project_id,
                plan_digest=plan_digest,
                revision_pin=revision_pin,
                timeline_digest=timeline_digest,
                render=render,
                decision=decision,
                parent_revision_id=parent_revision_id,
                manifest_sha256=manifest_sha256,
            )
            passport = self._seal(
                conn,
                project_id=project_id,
                revision_pin=revision_pin,
                manifest_sha256=manifest_sha256,
                artifact_sha256=render.rendered_artifact_sha256,
                artifact_byte_size=render.rendered_byte_size,
                metrics_sha256=canonical_hash(render.to_payload()),
                receipts=receipts,
            )
            report = VerticalSliceReport(
                project_id=project_id,
                idempotency_key=idempotency_key,
                revision_pin=revision_pin,
                timeline_digest=timeline_digest,
                is_valid=is_valid,
                decision=decision,
                steps=PIPELINE_STAGES,
                payload_hash=request_sha256,
                parent_revision_id=parent_revision_id,
                timeline_manifest_sha256=manifest_sha256,
                rendered_artifact_sha256=render.rendered_artifact_sha256,
                rendered_byte_size=render.rendered_byte_size,
                render_verification=render,
                passport=passport,
            )
            conn.execute(
                "UPDATE workbench_runs_v2 SET parent_revision_id = ?, revision_pin = ?, "
                "report_json = ?, status = 'COMPLETED' "
                "WHERE project_id = ? AND idempotency_key = ?",
                (
                    parent_revision_id,
                    revision_pin,
                    _canonical_text(_report_payload(report)),
                    project_id,
                    idempotency_key,
                ),
            )
            for receipt in receipts:
                conn.execute(
                    "INSERT INTO workbench_steps_v2 (project_id, idempotency_key, stage, "
                    "receipt_json) VALUES (?, ?, ?, ?)",
                    (
                        project_id,
                        idempotency_key,
                        receipt["stage"],
                        _canonical_text(receipt),
                    ),
                )
            self._store_passport(conn, idempotency_key, passport)
            conn.execute("COMMIT")
        except StaleReservationError:
            # Never release the reservation here: it belongs to the attempt that
            # took the lease over.  Only this zombie's own artifacts are removed.
            conn.execute("ROLLBACK")
            for digest in self._attempt_artifacts:
                self._discard_artifact(digest)
            self._attempt_artifacts = []
            raise
        except Exception:
            conn.execute("ROLLBACK")
            for digest in self._attempt_artifacts:
                self._discard_artifact(digest)
            self._attempt_artifacts = []
            self._release_reservation(project_id, idempotency_key, fencing_token)
            raise
        self._attempt_artifacts = []
        return report

    def _require_sealing_authority(self, actor: Actor) -> None:
        """Law R31: only an ACTIVE, sealing role may publish a passport."""
        if not actor.may_seal:
            raise SealRejectedError(
                f"actor {actor.actor_id!r} ({actor.role}, {actor.status}) may not seal a passport"
            )

    def _parent_revision_id(self, conn: sqlite3.Connection, project_id: str) -> str:
        row = conn.execute(
            "SELECT revision_pin FROM workbench_runs_v2 "
            "WHERE project_id = ? AND status = 'COMPLETED' ORDER BY rowid DESC LIMIT 1",
            (project_id,),
        ).fetchone()
        return GENESIS_PASSPORT_SHA256 if row is None else str(row[0])

    @staticmethod
    def _reclaim_expired_reservation(
        conn: sqlite3.Connection,
        project_id: str,
        idempotency_key: str,
        *,
        expected_token: int,
        fencing_token: int,
        expires_at_ns: int,
    ) -> int:
        """Atomically adopt an expired lease, minting ``fencing_token``.

        The ``attempt_fencing_token = ?`` predicate is the compare-and-swap: two
        workers that both observed the expiry race here, and exactly one wins.
        Returns the number of rows updated (0 means somebody else won).
        """
        return int(
            conn.execute(
                "UPDATE workbench_runs_v2 SET attempt_fencing_token = ?, "
                "lease_expires_at_ns = ?, created_at = ? "
                "WHERE project_id = ? AND idempotency_key = ? AND status = 'IN_PROGRESS' "
                "AND attempt_fencing_token = ?",
                (
                    fencing_token,
                    expires_at_ns,
                    _utc_now(),
                    project_id,
                    idempotency_key,
                    expected_token,
                ),
            ).rowcount
        )

    def _release_reservation(
        self, project_id: str, idempotency_key: str, fencing_token: int | None = None
    ) -> None:
        """Drop *this attempt's* ``IN_PROGRESS`` reservation, if it is still ours.

        The fencing token is part of the ``DELETE`` predicate: a worker whose
        lease was taken over must not delete the row that now belongs to the
        newer attempt.
        """
        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if fencing_token is None:
                conn.execute(
                    "DELETE FROM workbench_runs_v2 WHERE project_id = ? AND idempotency_key = ? "
                    "AND status = 'IN_PROGRESS'",
                    (project_id, idempotency_key),
                )
            else:
                conn.execute(
                    "DELETE FROM workbench_runs_v2 WHERE project_id = ? AND idempotency_key = ? "
                    "AND status = 'IN_PROGRESS' AND attempt_fencing_token = ?",
                    (project_id, idempotency_key, int(fencing_token)),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def get_report(
        self, idempotency_key: str, project_id: str | None = None
    ) -> VerticalSliceReport | None:
        """Return the stored report for ``idempotency_key``, or ``None``."""
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise ValueError("idempotency_key must be a non-empty string")
        conn = self._connect()
        if project_id is None:
            rows = conn.execute(
                "SELECT report_json FROM workbench_runs_v2 "
                "WHERE idempotency_key = ? AND status = 'COMPLETED'",
                (idempotency_key,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT report_json FROM workbench_runs_v2 "
                "WHERE idempotency_key = ? AND project_id = ? AND status = 'COMPLETED'",
                (idempotency_key, project_id),
            ).fetchall()
        if not rows:
            return None
        if len(rows) > 1:
            raise ValueError(
                f"idempotency key {idempotency_key!r} exists for several projects; "
                "pass project_id to disambiguate"
            )
        return _report_from_payload(json.loads(rows[0][0]), idempotent_replay=False)
