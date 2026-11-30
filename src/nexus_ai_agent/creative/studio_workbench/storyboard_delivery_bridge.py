"""Storyboard delivery bridge (Wave 3).

Converts a storyboard (an ordered list of ``(asset_id, duration_seconds)``
frames) into a :class:`RationalTimeline`, verifies the conservation laws,
and seals the delivery with a canonical passport hash.  The bridge is a
thin, deterministic adapter over the timeline calculus — it owns no queue,
no store, and no authority beyond the delivery record it returns.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

__all__ = ["DeliveryReport", "StoryboardDeliveryBridge", "storyboard_to_timeline"]


@dataclass(frozen=True)
class DeliveryReport:
    """Sealed storyboard delivery."""

    project_id: str
    clip_count: int
    timeline_digest: str
    is_valid: bool
    passport: str


def storyboard_to_timeline(frames: tuple[tuple[str, Fraction], ...]) -> Any:
    """Compile storyboard frames into a :class:`RationalTimeline` at 24 fps."""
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
    for index, (asset_id, duration) in enumerate(frames):
        if not isinstance(asset_id, str) or not asset_id:
            raise ValueError("asset_id must be a non-empty string")
        # ``bool`` is an ``int`` subclass, so it must be refused explicitly;
        # exact rational timing never travels through a truth value.
        raw_duration: object = duration
        if isinstance(raw_duration, bool) or not isinstance(raw_duration, (int, Fraction)):
            raise TypeError("duration must be an exact Fraction or int")
        duration_time = RationalTime(Fraction(raw_duration) * 24, Fraction(24))
        source_span = RationalTimeSpan(RationalTime(Fraction(0), Fraction(24)), duration_time)
        digest = hashlib.sha256(f"{asset_id}:{index}".encode()).hexdigest()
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
                sha256_digest=digest,
            )
        )
        cursor = cursor + duration_time
    return RationalTimeline(tuple(clips))


class StoryboardDeliveryBridge:
    """Deterministic storyboard -> timeline -> verify -> seal bridge."""

    def deliver_storyboard(
        self, project_id: str, frames: tuple[tuple[str, Fraction], ...]
    ) -> DeliveryReport:
        """Compile, verify, and seal a storyboard delivery."""
        if not isinstance(project_id, str) or not project_id:
            raise ValueError("project_id must be a non-empty string")
        timeline = storyboard_to_timeline(frames)
        verification = timeline.verify_timeline_invariants()
        passport = hashlib.sha256(
            json.dumps(
                {
                    "project_id": project_id,
                    "timeline_digest": verification.digest,
                    "is_valid": verification.is_valid,
                    "clip_count": len(timeline.clips),
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return DeliveryReport(
            project_id=project_id,
            clip_count=len(timeline.clips),
            timeline_digest=verification.digest,
            is_valid=verification.is_valid,
            passport=passport,
        )
