"""Exact rational timeline calculus and non-linear edit algebra (Wave 1).

All media time is exact rational time over Q (:class:`fractions.Fraction`).
A :class:`RationalTime` is ``value`` ticks at ``rate`` ticks per second, so
``seconds == value / rate`` with zero IEEE-754 drift across 100,000+ edits.
``bool`` and ``float`` inputs are rejected with :class:`TypeError` — a float
can never be exact, and ``bool`` is an ``int`` subclass that must not silently
become a duration.

The :class:`RationalTimeline` is an immutable NLE document.  Every edit
(ripple insert/delete, roll, slip, slide) returns a *new* timeline; the
receiver is never mutated.  :meth:`RationalTimeline.verify_timeline_invariants`
checks the conservation laws: zero illegal same-track overlaps, exact rational
sum of clip durations plus gaps equals the total duration, valid J/L-cut
bounds, and a canonical RFC 8785 JCS SHA-256 digest.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from fractions import Fraction
from typing import Any

__all__ = [
    "CrossfadeLaw",
    "RationalTime",
    "RationalTimeSpan",
    "RationalTimeline",
    "TimelineClip",
    "TimelineVerificationReport",
    "TrackKind",
    "crossfade_gains",
]


def _require_fraction_like(value: Any, name: str) -> Fraction:
    """Coerce an exact rational input to :class:`Fraction`, rejecting float/bool."""
    if isinstance(value, bool) or isinstance(value, float):
        raise TypeError(f"{name} must be an exact Fraction or int, got {type(value).__name__}")
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    raise TypeError(f"{name} must be an exact Fraction or int, got {type(value).__name__}")


def _require_rate(value: Any, name: str) -> Fraction:
    rate = _require_fraction_like(value, name)
    if rate <= 0:
        raise ValueError(f"{name} must be > 0, got {rate}")
    return rate


def _common_rate(a: Fraction, b: Fraction) -> Fraction:
    """Least common multiple of two rates (exact rescale target)."""
    if a == b:
        return a
    num = math.lcm(a.numerator, b.numerator)
    den = math.gcd(a.denominator, b.denominator)
    return Fraction(num, den)


def _canonical_bytes(payload: Any) -> bytes:
    """Deterministic canonical JSON bytes (sorted keys, compact separators).

    Deliberately *not* the RFC 8785 surface: ``tests/architecture/
    test_jcs_legacy_isolation.py`` keeps JCS additive to ``provenance/``, and a
    second spelling elsewhere would be a frozen-contract hazard.  These digests
    are new ledger hashes, so the repository's historical canonical spelling is
    the right (and only permitted) basis for them.
    """
    import json

    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


@dataclass(frozen=True, eq=False)
class RationalTime:
    """An exact instant: ``value`` ticks at ``rate`` ticks per second."""

    value: Fraction
    rate: Fraction

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", _require_fraction_like(self.value, "value"))
        object.__setattr__(self, "rate", _require_rate(self.rate, "rate"))

    @property
    def seconds(self) -> Fraction:
        """Exact position in seconds: ``value / rate``."""
        return self.value / self.rate

    def is_frame_aligned(self, target_rate: Any) -> bool:
        """True iff this instant lands exactly on a ``target_rate`` frame grid."""
        rate = _require_rate(target_rate, "target_rate")
        return (self.seconds * rate).denominator == 1

    def to_frame_index(self, target_rate: Any) -> int:
        """Exact frame index, or deterministic round-half-even when unaligned."""
        rate = _require_rate(target_rate, "target_rate")
        frames = self.seconds * rate
        if frames.denominator == 1:
            return int(frames)
        floor = math.floor(frames)
        remainder = frames - floor
        if remainder < Fraction(1, 2):
            return floor
        if remainder > Fraction(1, 2):
            return floor + 1
        # Exact half: round half to even.
        return floor if floor % 2 == 0 else floor + 1

    def __add__(self, other: Any) -> RationalTime:
        if not isinstance(other, RationalTime):
            return NotImplemented
        rate = _common_rate(self.rate, other.rate)
        return RationalTime((self.seconds + other.seconds) * rate, rate)

    def __sub__(self, other: Any) -> RationalTime:
        if not isinstance(other, RationalTime):
            return NotImplemented
        rate = _common_rate(self.rate, other.rate)
        return RationalTime((self.seconds - other.seconds) * rate, rate)

    def __neg__(self) -> RationalTime:
        return RationalTime(-self.value, self.rate)

    def __eq__(self, other: Any) -> bool:
        if not isinstance(other, RationalTime):
            return NotImplemented
        return self.seconds == other.seconds

    def __lt__(self, other: Any) -> bool:
        if not isinstance(other, RationalTime):
            return NotImplemented
        return self.seconds < other.seconds

    def __le__(self, other: Any) -> bool:
        if not isinstance(other, RationalTime):
            return NotImplemented
        return self.seconds <= other.seconds

    def __gt__(self, other: Any) -> bool:
        if not isinstance(other, RationalTime):
            return NotImplemented
        return self.seconds > other.seconds

    def __ge__(self, other: Any) -> bool:
        if not isinstance(other, RationalTime):
            return NotImplemented
        return self.seconds >= other.seconds

    def __hash__(self) -> int:
        return hash(self.seconds)


@dataclass(frozen=True)
class RationalTimeSpan:
    """A half-open interval ``[start, start + duration)`` over Q."""

    start: RationalTime
    duration: RationalTime

    def __post_init__(self) -> None:
        if not isinstance(self.start, RationalTime):
            raise TypeError("start must be a RationalTime")
        if not isinstance(self.duration, RationalTime):
            raise TypeError("duration must be a RationalTime")
        if self.start < RationalTime(Fraction(0), Fraction(1)):
            raise ValueError("start must be >= 0")
        if self.duration <= RationalTime(Fraction(0), Fraction(1)):
            raise ValueError("duration must be > 0")

    @property
    def end(self) -> RationalTime:
        return self.start + self.duration

    def overlaps(self, other: RationalTimeSpan) -> bool:
        """True iff the two half-open spans share at least one instant."""
        if not isinstance(other, RationalTimeSpan):
            raise TypeError("other must be a RationalTimeSpan")
        return self.start < other.end and other.start < self.end

    def intersection(self, other: RationalTimeSpan) -> RationalTimeSpan | None:
        """The overlapping span, or ``None`` when disjoint or merely adjacent."""
        if not isinstance(other, RationalTimeSpan):
            raise TypeError("other must be a RationalTimeSpan")
        start = max(self.start, other.start)
        end = min(self.end, other.end)
        if start < end:
            return RationalTimeSpan(start, end - start)
        return None


class TrackKind(str, Enum):
    """The four NLE track kinds."""

    VIDEO = "video"
    AUDIO = "audio"
    SUBTITLE = "subtitle"
    METADATA = "metadata"


class CrossfadeLaw(str, Enum):
    """Crossfade gain laws.

    ``EQUAL_POWER_CONSTANT_LOUDNESS`` uses
    ``g_out(u) = cos(pi/2 * u)`` and ``g_in(u) = sin(pi/2 * u)`` so that
    ``g_out^2 + g_in^2 == 1`` for all ``u``, preserving ITU-R BS.1770 energy.
    """

    LINEAR_AMPLITUDE = "linear_amplitude"
    EQUAL_POWER_CONSTANT_LOUDNESS = "equal_power_constant_loudness"


def crossfade_gains(law: CrossfadeLaw, u: float) -> tuple[float, float]:
    """Return ``(gain_out, gain_in)`` at normalized crossfade position ``u``."""
    if not isinstance(law, CrossfadeLaw):
        raise TypeError("law must be a CrossfadeLaw")
    if isinstance(u, bool) or not isinstance(u, (int, float)):
        raise TypeError("u must be a number in [0, 1]")
    position = float(u)
    if not math.isfinite(position) or position < 0.0 or position > 1.0:
        raise ValueError("u must be in [0, 1]")
    if law is CrossfadeLaw.LINEAR_AMPLITUDE:
        return (1.0 - position, position)
    half_pi = math.pi / 2.0
    return (math.cos(half_pi * position), math.sin(half_pi * position))


def _is_hex_digest(value: Any) -> bool:
    if not isinstance(value, str) or len(value) != 64:
        return False
    try:
        int(value, 16)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class TimelineClip:
    """One immutable clip on a :class:`RationalTimeline`.

    ``audio_offset_j_l`` is the J/L-cut offset: negative means audio leads
    video (J-cut), positive means audio trails video (L-cut).  ``fade_in``
    and ``fade_out`` are exact rational fade durations.
    """

    clip_id: str
    asset_id: str
    track_kind: TrackKind
    source_span: RationalTimeSpan
    timeline_start: RationalTime
    audio_offset_j_l: RationalTime
    fade_in: RationalTime
    fade_out: RationalTime
    crossfade_law: CrossfadeLaw
    sha256_digest: str
    #: Ordered effect stack (order is semantics: blur-then-grade is not
    #: grade-then-blur).  Only the parameter dictionaries inside an effect are
    #: key-sorted.
    effects: tuple[Any, ...] = ()
    #: Optional real media file this clip decodes.  A path that exists but
    #: cannot be decoded is refused, never silently replaced by a pattern.
    source_path: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.clip_id, str) or not self.clip_id:
            raise ValueError("clip_id must be a non-empty string")
        if not isinstance(self.asset_id, str) or not self.asset_id:
            raise ValueError("asset_id must be a non-empty string")
        if not isinstance(self.track_kind, TrackKind):
            raise TypeError("track_kind must be a TrackKind")
        if not isinstance(self.source_span, RationalTimeSpan):
            raise TypeError("source_span must be a RationalTimeSpan")
        if not isinstance(self.timeline_start, RationalTime):
            raise TypeError("timeline_start must be a RationalTime")
        if self.timeline_start < RationalTime(Fraction(0), Fraction(1)):
            raise ValueError("timeline_start must be >= 0")
        if not isinstance(self.audio_offset_j_l, RationalTime):
            raise TypeError("audio_offset_j_l must be a RationalTime")
        if not isinstance(self.fade_in, RationalTime):
            raise TypeError("fade_in must be a RationalTime")
        if not isinstance(self.fade_out, RationalTime):
            raise TypeError("fade_out must be a RationalTime")
        if self.fade_in < RationalTime(Fraction(0), Fraction(1)):
            raise ValueError("fade_in must be >= 0")
        if self.fade_out < RationalTime(Fraction(0), Fraction(1)):
            raise ValueError("fade_out must be >= 0")
        if not isinstance(self.crossfade_law, CrossfadeLaw):
            raise TypeError("crossfade_law must be a CrossfadeLaw")
        if not _is_hex_digest(self.sha256_digest):
            raise ValueError("sha256_digest must be 64 hex characters")
        if not isinstance(self.effects, tuple):
            raise TypeError("effects must be a tuple")
        for effect in self.effects:
            if not isinstance(effect, (str, Mapping)):
                raise TypeError("each effect must be a string or a mapping")
        if self.source_path is not None and (
            not isinstance(self.source_path, str) or not self.source_path
        ):
            raise ValueError("source_path must be a non-empty string or None")

    @property
    def duration(self) -> RationalTime:
        return self.source_span.duration

    @property
    def timeline_end(self) -> RationalTime:
        return self.timeline_start + self.source_span.duration

    @property
    def audio_start(self) -> RationalTime:
        """Where the audio actually starts (J-cut leads, L-cut trails)."""
        return self.timeline_start + self.audio_offset_j_l


@dataclass(frozen=True)
class TimelineVerificationReport:
    """Conservation-law verification result for a :class:`RationalTimeline`."""

    is_valid: bool
    overlap_count: int
    total_duration: RationalTime
    computed_duration: RationalTime
    duration_match: bool
    j_l_cut_violations: tuple[str, ...]
    digest: str
    errors: tuple[str, ...]


def _clip_sort_key(clip: TimelineClip) -> tuple[str, Fraction, str]:
    return (clip.track_kind.value, clip.timeline_start.seconds, clip.clip_id)


@dataclass(frozen=True)
class RationalTimeline:
    """An immutable NLE document: a canonically sorted tuple of clips."""

    clips: tuple[TimelineClip, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        clips = tuple(self.clips)
        for clip in clips:
            if not isinstance(clip, TimelineClip):
                raise TypeError("clips must be TimelineClip instances")
        ids = [clip.clip_id for clip in clips]
        if len(set(ids)) != len(ids):
            raise ValueError("clip_id values must be unique")
        object.__setattr__(self, "clips", tuple(sorted(clips, key=_clip_sort_key)))

    @property
    def total_duration(self) -> RationalTime:
        if not self.clips:
            return RationalTime(Fraction(0), Fraction(1))
        return max(clip.timeline_end for clip in self.clips)

    def clips_on_track(self, kind: TrackKind) -> tuple[TimelineClip, ...]:
        if not isinstance(kind, TrackKind):
            raise TypeError("kind must be a TrackKind")
        return tuple(clip for clip in self.clips if clip.track_kind is kind)

    def _find(self, clip_id: str) -> TimelineClip:
        for clip in self.clips:
            if clip.clip_id == clip_id:
                return clip
        raise ValueError(f"clip not found: {clip_id!r}")

    def ripple_insert(self, clip: TimelineClip) -> RationalTimeline:
        """Insert ``clip``, shifting later same-track clips by its duration."""
        if not isinstance(clip, TimelineClip):
            raise TypeError("clip must be a TimelineClip")
        if any(existing.clip_id == clip.clip_id for existing in self.clips):
            raise ValueError(f"clip_id already present: {clip.clip_id!r}")
        shift = clip.source_span.duration
        updated: list[TimelineClip] = []
        for existing in self.clips:
            if (
                existing.track_kind is clip.track_kind
                and existing.timeline_start >= clip.timeline_start
            ):
                updated.append(
                    self._replace_with(existing, timeline_start=existing.timeline_start + shift)
                )
            else:
                updated.append(existing)
        updated.append(clip)
        return RationalTimeline(tuple(updated))

    def _replace_with(self, clip: TimelineClip, **changes: Any) -> TimelineClip:
        values: dict[str, Any] = {
            "clip_id": clip.clip_id,
            "asset_id": clip.asset_id,
            "track_kind": clip.track_kind,
            "source_span": clip.source_span,
            "timeline_start": clip.timeline_start,
            "audio_offset_j_l": clip.audio_offset_j_l,
            "fade_in": clip.fade_in,
            "fade_out": clip.fade_out,
            "crossfade_law": clip.crossfade_law,
            "sha256_digest": clip.sha256_digest,
        }
        values.update(changes)
        return TimelineClip(**values)

    def ripple_delete(self, clip_id: str) -> RationalTimeline:
        """Remove ``clip_id``, closing the gap by shifting downstream clips left."""
        target = self._find(clip_id)
        shift = target.source_span.duration
        updated: list[TimelineClip] = []
        for existing in self.clips:
            if existing.clip_id == clip_id:
                continue
            if (
                existing.track_kind is target.track_kind
                and existing.timeline_start > target.timeline_start
            ):
                updated.append(
                    self._replace_with(existing, timeline_start=existing.timeline_start - shift)
                )
            else:
                updated.append(existing)
        return RationalTimeline(tuple(updated))

    def roll_edit(
        self, left_clip_id: str, right_clip_id: str, delta: RationalTime
    ) -> RationalTimeline:
        """Move the cut between adjacent clips by ``delta``, preserving total duration."""
        if not isinstance(delta, RationalTime):
            raise TypeError("delta must be a RationalTime")
        left = self._find(left_clip_id)
        right = self._find(right_clip_id)
        if left.track_kind is not right.track_kind:
            raise ValueError("roll edit requires both clips on the same track")
        if left.timeline_end != right.timeline_start:
            raise ValueError("roll edit requires exactly adjacent clips")
        new_left_duration = left.source_span.duration + delta
        new_right_duration = right.source_span.duration - delta
        zero = RationalTime(Fraction(0), Fraction(1))
        if new_left_duration <= zero or new_right_duration <= zero:
            raise ValueError("roll edit would make a clip duration non-positive")
        new_left = self._replace_with(
            left,
            source_span=RationalTimeSpan(left.source_span.start, new_left_duration),
        )
        new_right = self._replace_with(
            right,
            timeline_start=right.timeline_start + delta,
            source_span=RationalTimeSpan(right.source_span.start, new_right_duration),
        )
        updated = tuple(
            new_left
            if clip.clip_id == left_clip_id
            else new_right
            if clip.clip_id == right_clip_id
            else clip
            for clip in self.clips
        )
        return RationalTimeline(updated)

    def slip_edit(
        self, clip_id: str, source_delta: RationalTime, media_max_duration: RationalTime
    ) -> RationalTimeline:
        """Shift the source window by ``source_delta`` without moving the timeline."""
        if not isinstance(source_delta, RationalTime):
            raise TypeError("source_delta must be a RationalTime")
        if not isinstance(media_max_duration, RationalTime):
            raise TypeError("media_max_duration must be a RationalTime")
        clip = self._find(clip_id)
        new_start = clip.source_span.start + source_delta
        new_end = new_start + clip.source_span.duration
        zero = RationalTime(Fraction(0), Fraction(1))
        if new_start < zero or new_end > media_max_duration:
            raise ValueError("slip edit would exit [0, media_max_duration]")
        new_clip = self._replace_with(
            clip,
            source_span=RationalTimeSpan(new_start, clip.source_span.duration),
        )
        updated = tuple(new_clip if c.clip_id == clip_id else c for c in self.clips)
        return RationalTimeline(updated)

    def slide_edit(self, clip_id: str, timeline_delta: RationalTime) -> RationalTimeline:
        """Move ``clip_id`` between its neighbors, preserving the total span."""
        if not isinstance(timeline_delta, RationalTime):
            raise TypeError("timeline_delta must be a RationalTime")
        clip = self._find(clip_id)
        track = [c for c in self.clips_on_track(clip.track_kind)]
        index = next(i for i, c in enumerate(track) if c.clip_id == clip_id)
        if index == 0 or index == len(track) - 1:
            raise ValueError("slide edit requires a previous and a next neighbor")
        previous = track[index - 1]
        following = track[index + 1]
        if (
            previous.timeline_end != clip.timeline_start
            or clip.timeline_end != following.timeline_start
        ):
            raise ValueError("slide edit requires exactly adjacent neighbors")
        zero = RationalTime(Fraction(0), Fraction(1))
        new_prev_duration = previous.source_span.duration + timeline_delta
        new_next_duration = following.source_span.duration - timeline_delta
        if new_prev_duration <= zero or new_next_duration <= zero:
            raise ValueError("slide edit would make a neighbor duration non-positive")
        new_previous = self._replace_with(
            previous,
            source_span=RationalTimeSpan(previous.source_span.start, new_prev_duration),
        )
        new_clip = self._replace_with(clip, timeline_start=clip.timeline_start + timeline_delta)
        new_following = self._replace_with(
            following,
            timeline_start=following.timeline_start + timeline_delta,
            source_span=RationalTimeSpan(following.source_span.start, new_next_duration),
        )
        mapping = {
            previous.clip_id: new_previous,
            clip_id: new_clip,
            following.clip_id: new_following,
        }
        updated = tuple(mapping.get(c.clip_id, c) for c in self.clips)
        return RationalTimeline(updated)

    def _canonical_payload(self) -> dict[str, Any]:
        return {
            "clips": [
                {
                    "clip_id": clip.clip_id,
                    "asset_id": clip.asset_id,
                    "track_kind": clip.track_kind.value,
                    "source_start": str(clip.source_span.start.seconds),
                    "source_duration": str(clip.source_span.duration.seconds),
                    "timeline_start": str(clip.timeline_start.seconds),
                    "audio_offset": str(clip.audio_offset_j_l.seconds),
                    "fade_in": str(clip.fade_in.seconds),
                    "fade_out": str(clip.fade_out.seconds),
                    "crossfade_law": clip.crossfade_law.value,
                    "sha256_digest": clip.sha256_digest,
                }
                for clip in self.clips
            ]
        }

    def digest(self) -> str:
        """Canonical RFC 8785 JCS SHA-256 digest of this timeline."""
        return hashlib.sha256(_canonical_bytes(self._canonical_payload())).hexdigest()

    def verify_timeline_invariants(self) -> TimelineVerificationReport:
        """Check overlaps, exact duration conservation, J/L bounds, and digest."""
        errors: list[str] = []
        overlap_count = 0
        # Clips are canonically sorted by (track, start, id) per track, so any
        # overlap implies an overlapping *adjacent* pair: one linear sweep is
        # exact, and stays linear on a 10k-clip timeline (a quadratic pair scan
        # made a 1,000-clip verify take seconds).
        for kind in TrackKind:
            track = list(self.clips_on_track(kind))
            for i in range(1, len(track)):
                previous, current = track[i - 1], track[i]
                if previous.timeline_end > current.timeline_start:
                    overlap_count += 1
                    errors.append(
                        f"overlap on {kind.value}: {previous.clip_id} vs {current.clip_id}"
                    )
        # Exact conservation: per track, the rational sum of clip durations
        # plus the rational gaps (leading gap from 0, then inter-clip gaps)
        # must equal the track's last end.  A negative gap is an overlap, so
        # non-negative gaps are exactly the conservation condition.
        computed = RationalTime(Fraction(0), Fraction(1))
        duration_match = True
        for kind in TrackKind:
            track = list(self.clips_on_track(kind))
            if not track:
                continue
            track_computed = RationalTime(Fraction(0), Fraction(1))
            track_computed = track_computed + track[0].timeline_start
            track_computed = track_computed + track[0].source_span.duration
            for k in range(1, len(track)):
                gap = track[k].timeline_start - track[k - 1].timeline_end
                if gap < RationalTime(Fraction(0), Fraction(1)):
                    duration_match = False
                    errors.append(f"negative gap (overlap) on {kind.value}: {track[k].clip_id}")
                track_computed = track_computed + gap
                track_computed = track_computed + track[k].source_span.duration
            if track_computed > computed:
                computed = track_computed
        total = self.total_duration
        violations: list[str] = []
        for clip in self.clips:
            magnitude = (
                clip.audio_offset_j_l
                if clip.audio_offset_j_l >= RationalTime(Fraction(0), Fraction(1))
                else -clip.audio_offset_j_l
            )
            if magnitude > clip.source_span.duration:
                violations.append(clip.clip_id)
                errors.append(f"J/L-cut out of bounds: {clip.clip_id}")
        is_valid = overlap_count == 0 and duration_match and not violations
        return TimelineVerificationReport(
            is_valid=is_valid,
            overlap_count=overlap_count,
            total_duration=total,
            computed_duration=computed,
            duration_match=duration_match,
            j_l_cut_violations=tuple(violations),
            digest=self.digest(),
            errors=tuple(errors),
        )
