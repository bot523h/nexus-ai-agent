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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any

__all__ = [
    "Actor",
    "ArtifactIntegrityError",
    "ArtifactPassport",
    "GENESIS_PASSPORT_SHA256",
    "IdempotencyConflictError",
    "PIPELINE_STAGES",
    "RenderVerification",
    "SealRejectedError",
    "TimelineManifest",
    "VerticalSliceReport",
    "WorkbenchOrchestrator",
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
_KEY_ENV = "NEXUS_WORKBENCH_PASSPORT_KEY"
_KEY_DOMAIN = b"nexus-workbench-passport-v1:"


class IdempotencyConflictError(ValueError):
    """An idempotency key was replayed with a different request digest."""


class ArtifactIntegrityError(ValueError):
    """A rendered artifact failed content addressing or container validation."""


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
_CLIP_SCALAR_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("asset_id", ("asset_id",)),
    ("asset_sha256", ("asset_sha256", "asset_digest", "source_digest", "sha256_digest")),
    ("track_kind", ("track_kind", "media_kind")),
    ("track_id", ("track_id",)),
    ("track_index", ("track_index",)),
    ("gain_db", ("gain_db",)),
    ("opacity", ("opacity",)),
    ("transform", ("transform",)),
)

#: ``(fingerprint key, attribute aliases)`` for order-insensitive collections.
_CLIP_SORTED_FIELDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("effects", ("effects",)),
    ("metadata", ("metadata",)),
)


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
    gain, opacity, transform, effects or metadata therefore produce different
    fingerprints *even when their ``clip_id`` is identical* — which is exactly
    what stops a moved or trimmed clip from replaying as an identical request.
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
            "clips": [dict(fingerprint) for fingerprint in self.clip_fingerprints],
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


def _plan_frames(plan: Mapping[str, Any]) -> int:
    value = plan.get("frames", DEFAULT_RENDER_FRAMES)
    return _canvas_dimension(value, "plan.frames")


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
            "rendered_artifact_sha256": self.rendered_artifact_sha256,
            "rendered_byte_size": self.rendered_byte_size,
            "spectral_centroid_hz": self.spectral_centroid_hz,
            "ssim": self.ssim,
            "true_peak_dbtp": self.true_peak_dbtp,
            "width": self.width,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> RenderVerification:
        return cls(**dict(payload))


@dataclass(frozen=True)
class ArtifactPassport:
    """Chained, signed receipt binding a rendered artifact to its revision."""

    passport_id: str
    project_id: str
    revision_pin: str
    timeline_manifest_sha256: str
    rendered_artifact_sha256: str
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
class _RenderClip:
    """One compiled clip projected onto the render/sample grid."""

    start: Fraction
    duration: Fraction
    fade_in: Fraction
    fade_out: Fraction
    gain: float
    tone_hz: float
    tint: tuple[float, float, float]


def _fraction_field(fingerprint: Mapping[str, Any], key: str, default: str) -> Fraction:
    return Fraction(fingerprint.get(key, default))


def _digest_seed(fingerprint: Mapping[str, Any]) -> bytes:
    """Eight deterministic bytes derived from the clip's asset digest."""
    raw = fingerprint.get("asset_sha256")
    return hashlib.sha256(str(raw).encode("utf-8")).digest()[:8]


def _render_clip(fingerprint: Mapping[str, Any]) -> _RenderClip:
    seed = _digest_seed(fingerprint)
    gain_db = float(fingerprint.get("gain_db", 0.0))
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
    )


def _render_clips(manifest: TimelineManifest) -> tuple[_RenderClip, ...]:
    clips = []
    for fingerprint in manifest.clip_fingerprints:
        clip = _render_clip(fingerprint)
        if clip.duration > 0:
            clips.append(clip)
    return tuple(clips)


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


def _fade_weight(clip: _RenderClip, offset: Fraction) -> float:
    weight = 1.0
    if clip.fade_in > 0 and offset < clip.fade_in:
        weight *= float(offset / clip.fade_in)
    remaining = clip.duration - offset
    if clip.fade_out > 0 and remaining < clip.fade_out:
        weight *= float(remaining / clip.fade_out)
    return weight * clip.gain


def _clip_layer(clip: _RenderClip, xx: Any, yy: Any) -> Any:
    """Deterministic RGB layer for one clip (asset-derived tint, linear ramps)."""
    import numpy as np

    red = clip.tint[0] * (0.35 + 0.65 * xx)
    green = clip.tint[1] * (0.35 + 0.65 * yy)
    blue = clip.tint[2] * (0.35 + 0.65 * (1.0 - xx))
    return np.stack(np.broadcast_arrays(red, green, blue), axis=-1)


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
        layer = _clip_layer(clip, xx, yy)
        for index in range(first, last):
            offset = Fraction(index, 1) / frame_rate - clip.start
            output[index] += _fade_weight(clip, offset) * layer
    return np.clip(output, 0.0, 1.0)


def _samples_per_frame(sample_rate: Fraction, frame_rate: Fraction) -> int:
    return max(int(sample_rate / frame_rate), 1)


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
        local = np.arange(first, last, dtype=np.float64) / rate - float(clip.start)
        envelope = np.ones_like(local)
        if clip.fade_in > 0:
            envelope = np.minimum(envelope, np.clip(local / float(clip.fade_in), 0.0, 1.0))
        if clip.fade_out > 0:
            remaining = float(clip.start + clip.duration) - (np.arange(first, last) / rate)
            envelope = np.minimum(envelope, np.clip(remaining / float(clip.fade_out), 0.0, 1.0))
        amplitude = 0.35 * clip.gain * envelope
        stereo[first:last, 0] += amplitude * np.sin(2.0 * np.pi * clip.tone_hz * local)
        stereo[first:last, 1] += amplitude * np.sin(2.0 * np.pi * clip.tone_hz * 1.005 * local)
    return np.clip(stereo, -1.0, 1.0)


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


def _resolve_signing_key(signing_key: Any) -> bytes:
    """Resolve the passport signing key (explicit, environment, or per-process).

    No constant ever stands in for a secret: when neither an explicit key nor
    ``NEXUS_WORKBENCH_PASSPORT_KEY`` is supplied, a fresh per-orchestrator key is
    generated and passports are verifiable by the orchestrator that sealed them.
    """
    if signing_key is None:
        signing_key = os.environ.get(_KEY_ENV) or None
    if signing_key is None:
        return secrets.token_bytes(32)
    if isinstance(signing_key, str):
        raw = signing_key.encode("utf-8")
        if not raw:
            raise ValueError("signing key must not be empty")
        return hashlib.sha256(_KEY_DOMAIN + raw).digest()
    if isinstance(signing_key, (bytes, bytearray)):
        raw = bytes(signing_key)
        if len(raw) < 16:
            raise ValueError("signing key must carry at least 16 bytes")
        return raw
    raise TypeError("signing key must be str, bytes, or None")


class WorkbenchOrchestrator:
    """Durable vertical-slice executor over a SQLite WAL ledger."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        cas_dir: str | Path | None = None,
        signing_key: str | bytes | None = None,
    ) -> None:
        self._db_path = str(db_path)
        self._cas_dir = None if cas_dir is None else str(cas_dir)
        self._signing_key = _resolve_signing_key(signing_key)
        self._conn: sqlite3.Connection | None = None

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
            "PRIMARY KEY (project_id, idempotency_key))"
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
            self._cas_dir = tempfile.mkdtemp(prefix="nexus-workbench-cas-")
        directory = Path(self._cas_dir)
        directory.mkdir(parents=True, exist_ok=True)
        if directory.is_symlink():
            raise ArtifactIntegrityError("CAS directory must not be a symlink")
        return directory

    def cas_path_for(self, digest: str) -> Path:
        """The CAS location of ``digest`` (whether or not it has been written)."""
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or not all(character in "0123456789abcdef" for character in digest)
        ):
            raise ValueError("digest must be 64 lowercase hex characters")
        return self._cas_directory() / f"{digest}{_ARTIFACT_SUFFIX}"

    def _store_artifact(self, digest: str, payload: bytes) -> Path:
        """Atomically store ``payload`` under ``digest``, re-verifying any peer."""
        destination = self.cas_path_for(digest)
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
        return destination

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
        clips = _render_clips(manifest)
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

    def _seal(
        self,
        conn: sqlite3.Connection,
        *,
        project_id: str,
        revision_pin: str,
        manifest_sha256: str,
        artifact_sha256: str,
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
            render_verification_metrics_sha256=metrics_sha256,
            prev_passport_sha256=previous,
            merkle_root_sha256=self._merkle_root_for(receipts),
            hmac_sha256_signature="",
        )
        return ArtifactPassport(
            passport_id=unsigned.passport_id,
            project_id=unsigned.project_id,
            revision_pin=unsigned.revision_pin,
            timeline_manifest_sha256=unsigned.timeline_manifest_sha256,
            rendered_artifact_sha256=unsigned.rendered_artifact_sha256,
            render_verification_metrics_sha256=unsigned.render_verification_metrics_sha256,
            prev_passport_sha256=unsigned.prev_passport_sha256,
            merkle_root_sha256=unsigned.merkle_root_sha256,
            hmac_sha256_signature=self._sign(unsigned),
        )

    def verify_passport(self, passport: ArtifactPassport) -> bool:
        """True iff the HMAC over the passport's unsigned payload verifies."""
        if not isinstance(passport, ArtifactPassport):
            raise TypeError("passport must be an ArtifactPassport")
        return hmac.compare_digest(self._sign(passport), passport.hmac_sha256_signature)

    def verify_sealed_passport(self, project_id: str, idempotency_key: str) -> bool:
        """Re-verify a sealed passport: Merkle root over stored receipts + HMAC."""
        conn = self._connect()
        row = conn.execute(
            "SELECT passport_json FROM workbench_passports "
            "WHERE project_id = ? AND idempotency_key = ?",
            (project_id, idempotency_key),
        ).fetchone()
        if row is None:
            return False
        passport = ArtifactPassport.from_payload(json.loads(row[0]))
        receipts = [
            json.loads(receipt_json)
            for (receipt_json,) in conn.execute(
                "SELECT receipt_json FROM workbench_steps_v2 "
                "WHERE project_id = ? AND idempotency_key = ? ORDER BY rowid",
                (project_id, idempotency_key),
            )
        ]
        if self._merkle_root_for(receipts) != passport.merkle_root_sha256:
            return False
        return self.verify_passport(passport)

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

        Raises :class:`IdempotencyConflictError` when the key is replayed with a
        different request digest, and :class:`SealRejectedError` when the actor
        may not seal.  Both refusals happen inside ``BEGIN IMMEDIATE``.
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
        render_options = {"frames": _plan_frames(plan)}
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

        conn = self._connect()
        conn.execute("BEGIN IMMEDIATE")
        try:
            # Law R31: a gated claim is published only when the gate answers
            # True.  Authority is re-checked here, inside the write lock and
            # before the replay lookup, so a revoked or read-only actor can
            # never seal -- and never even observe -- a sealed acceptance.
            if not resolved_actor.may_seal:
                raise SealRejectedError(
                    f"actor {resolved_actor.actor_id!r} ({resolved_actor.role}, "
                    f"{resolved_actor.status}) may not seal a passport"
                )
            row = conn.execute(
                "SELECT payload_hash, report_json FROM workbench_runs_v2 "
                "WHERE project_id = ? AND idempotency_key = ?",
                (project_id, idempotency_key),
            ).fetchone()
            if row is not None:
                if row[0] != request_sha256:
                    raise IdempotencyConflictError(
                        f"idempotency key {idempotency_key!r} replayed with a different "
                        f"timeline manifest for project {project_id!r}"
                    )
                conn.execute("COMMIT")
                return _report_from_payload(json.loads(row[1]), idempotent_replay=True)

            verification = timeline.verify_timeline_invariants()
            timeline_digest = verification.digest
            manifest_sha256 = manifest.sha256()
            parent_row = conn.execute(
                "SELECT revision_pin FROM workbench_runs_v2 WHERE project_id = ? "
                "ORDER BY rowid DESC LIMIT 1",
                (project_id,),
            ).fetchone()
            parent_revision_id = (
                GENESIS_PASSPORT_SHA256 if parent_row is None else str(parent_row[0])
            )
            revision_pin = canonical_hash(
                {
                    "parent_revision_id": parent_revision_id,
                    "plan_digest": plan_digest,
                    "project_id": project_id,
                    "timeline_manifest_sha256": manifest_sha256,
                }
            )
            render = self._render_and_verify(manifest, render_options["frames"])
            metrics_sha256 = canonical_hash(render.to_payload())
            is_valid = verification.is_valid and render.quality_ok
            decision = "accept" if is_valid else "reject"

            receipts = [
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

            passport = self._seal(
                conn,
                project_id=project_id,
                revision_pin=revision_pin,
                manifest_sha256=manifest_sha256,
                artifact_sha256=render.rendered_artifact_sha256,
                metrics_sha256=metrics_sha256,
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
                "INSERT INTO workbench_runs_v2 (project_id, idempotency_key, payload_hash, "
                "parent_revision_id, revision_pin, report_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    project_id,
                    idempotency_key,
                    request_sha256,
                    parent_revision_id,
                    revision_pin,
                    _canonical_text(_report_payload(report)),
                    _utc_now(),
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
            return report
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
                "SELECT report_json FROM workbench_runs_v2 WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT report_json FROM workbench_runs_v2 "
                "WHERE idempotency_key = ? AND project_id = ?",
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
