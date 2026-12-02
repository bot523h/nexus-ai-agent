"""Storyboard delivery bridge (Wave 3).

Converts a storyboard (an ordered list of panels) into a
:class:`RationalTimeline`, verifies the conservation laws, and seals the
delivery with a canonical receipt *signed* with HMAC-SHA256.  The bridge is a
thin, deterministic adapter over the timeline calculus — it owns no queue, no
store, and no authority beyond the delivery record it returns.

A panel is ``(asset_id, duration)`` or ``(asset_id, duration, asset_sha256)``.
Supplying the content digest is how a storyboard binds the *bytes* it will
render: without one the clip carries a per-panel synthetic digest derived from
the asset id, which is enough to key a timeline but is not a claim about any
content.  A supplied digest must be 64 lowercase hex characters.

The receipt is signed, not merely hashed: an unkeyed digest of a delivery is a
checksum anyone can recompute, so it cannot attest who delivered what.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

__all__ = ["DeliveryReport", "StoryboardDeliveryBridge", "storyboard_to_timeline"]

#: Shortest signing key this bridge accepts.
MIN_SIGNING_KEY_BYTES = 16


def _validated_key(signing_key: Any) -> bytes:
    if not isinstance(signing_key, (bytes, bytearray)):
        raise ValueError("signing_key must be bytes")
    material = bytes(signing_key)
    if len(material) < MIN_SIGNING_KEY_BYTES:
        raise ValueError(
            f"signing_key must carry at least {MIN_SIGNING_KEY_BYTES} bytes; got {len(material)}"
        )
    return material


@dataclass(frozen=True)
class DeliveryReport:
    """Sealed storyboard delivery."""

    project_id: str
    clip_count: int
    timeline_digest: str
    is_valid: bool
    passport: str
    signature: str = ""
    asset_digests: tuple[str, ...] = ()

    def receipt_payload(self) -> dict[str, Any]:
        """Exactly the fields the HMAC signature covers."""
        return {
            "asset_digests": list(self.asset_digests),
            "clip_count": self.clip_count,
            "is_valid": self.is_valid,
            "passport": self.passport,
            "project_id": self.project_id,
            "timeline_digest": self.timeline_digest,
        }


def _canonical_bytes(payload: dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _panel_digest(asset_id: str, index: int, supplied: Any) -> str:
    if supplied is None:
        return hashlib.sha256(f"{asset_id}:{index}".encode()).hexdigest()
    if not isinstance(supplied, str) or len(supplied) != 64:
        raise ValueError("asset_sha256 must be 64 hex characters")
    try:
        int(supplied, 16)
    except ValueError as exc:
        raise ValueError("asset_sha256 must be 64 hex characters") from exc
    return supplied


def storyboard_to_timeline(frames: tuple[tuple[Any, ...], ...]) -> Any:
    """Compile storyboard panels into a :class:`RationalTimeline` at 24 fps."""
    from nexus_ai_agent.creative.studio_workbench.timeline_calculus import (
        CrossfadeLaw,
        RationalTime,
        RationalTimeline,
        RationalTimeSpan,
        TimelineClip,
        TrackKind,
    )

    clips = []
    cursor = RationalTime(Fraction(0), Fraction(24))
    for index, panel in enumerate(frames):
        if not isinstance(panel, tuple) or len(panel) not in (2, 3):
            raise TypeError("a storyboard panel must be (asset_id, duration[, digest])")
        asset_id, duration = panel[0], panel[1]
        supplied = panel[2] if len(panel) == 3 else None
        if not isinstance(asset_id, str) or not asset_id:
            raise ValueError("asset_id must be a non-empty string")
        # ``bool`` is an ``int`` subclass, so it must be refused explicitly;
        # exact rational timing never travels through a truth value.
        raw_duration: object = duration
        if isinstance(raw_duration, bool) or not isinstance(raw_duration, (int, Fraction)):
            raise TypeError("duration must be an exact Fraction or int")
        duration_time = RationalTime(Fraction(raw_duration) * 24, Fraction(24))
        source_span = RationalTimeSpan(RationalTime(Fraction(0), Fraction(24)), duration_time)
        clips.append(
            TimelineClip(
                clip_id=f"frame-{index:04d}",
                asset_id=asset_id,
                track_kind=TrackKind.VIDEO,
                source_span=source_span,
                timeline_start=cursor,
                audio_offset_j_l=RationalTime(Fraction(0), Fraction(24)),
                fade_in=RationalTime(Fraction(0), Fraction(24)),
                fade_out=RationalTime(Fraction(0), Fraction(24)),
                crossfade_law=CrossfadeLaw.LINEAR_AMPLITUDE,
                sha256_digest=_panel_digest(asset_id, index, supplied),
            )
        )
        cursor = cursor + duration_time
    return RationalTimeline(tuple(clips))


class StoryboardDeliveryBridge:
    """Deterministic storyboard -> timeline -> verify -> sign bridge."""

    def __init__(self, signing_key: bytes | None = None) -> None:
        if signing_key is None:
            raise ValueError("signing_key is required: an unsigned receipt attests nothing")
        self._signing_key = _validated_key(signing_key)

    def deliver_storyboard(
        self, project_id: str, frames: tuple[tuple[Any, ...], ...]
    ) -> DeliveryReport:
        """Compile, verify, and sign a storyboard delivery."""
        if not isinstance(project_id, str) or not project_id:
            raise ValueError("project_id must be a non-empty string")
        timeline = storyboard_to_timeline(frames)
        verification = timeline.verify_timeline_invariants()
        asset_digests = tuple(clip.sha256_digest for clip in timeline.clips)
        passport = hashlib.sha256(
            json.dumps(
                {
                    "asset_digests": list(asset_digests),
                    "clip_count": len(timeline.clips),
                    "is_valid": verification.is_valid,
                    "project_id": project_id,
                    "timeline_digest": verification.digest,
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        unsigned = DeliveryReport(
            project_id=project_id,
            clip_count=len(timeline.clips),
            timeline_digest=verification.digest,
            is_valid=verification.is_valid,
            passport=passport,
            asset_digests=asset_digests,
        )
        return DeliveryReport(
            project_id=unsigned.project_id,
            clip_count=unsigned.clip_count,
            timeline_digest=unsigned.timeline_digest,
            is_valid=unsigned.is_valid,
            passport=unsigned.passport,
            signature=hmac.new(
                self._signing_key,
                _canonical_bytes(unsigned.receipt_payload()),
                hashlib.sha256,
            ).hexdigest(),
            asset_digests=unsigned.asset_digests,
        )

    def verify_receipt(self, report: DeliveryReport) -> bool:
        """True iff ``report.signature`` is the HMAC of its own payload."""
        if not isinstance(report, DeliveryReport):
            raise TypeError("report must be a DeliveryReport")
        expected = hmac.new(
            self._signing_key,
            _canonical_bytes(report.receipt_payload()),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected, report.signature)
