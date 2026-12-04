"""Non-Linear Editorial Trim Calculus over Exact Rational Media Time Q.

Implements the 6 canonical Non-Linear Editing (NLE) operators over exact rational
media time (:class:`~nexus_ai_agent.creative.composition.rational_time.RationalTime`
and :class:`~fractions.Fraction`), enforcing mathematical conservation laws and
rejecting ``float`` and ``bool`` time/rate inputs with ``TypeError``:

1. ``ripple_trim``: IN/OUT point trim shifting all downstream clips so downstream
   pairwise Allen relations and gap durations remain 100% invariant.
2. ``roll_trim``: Shared cut-point trim between adjacent ``MEETS`` clips strictly
   enforcing the Roll Duration Conservation Law ``Delta L_total == 0`` and
   ``L(left') + L(right') == L(left) + L(right)``.
3. ``slip_trim``: Simultaneous source IN/OUT window shift strictly enforcing the
   Slip Invariance Law (timeline_in, timeline_out, duration, and all Allen
   relations remain 100% unchanged).
4. ``slide_trim``: 3-clip slide along the timeline strictly enforcing the Slide
   3-Clip Conservation Law ``L(prev') + L(target') + L(next') == L(prev) + L(target) + L(next)``.
5. ``solve_three_point_and_four_point_edit``: Exact Q solver for 3-point edits
   and 4-point fit-to-fill rational speed ratios with deterministic cadence
   selection (`EXACT_UNITY`, `INTEGER_PULLDOWN`, `RATIONAL_FRAME_BLEND`,
   `OPTICAL_FLOW_REQUIRED`).
6. ``apply_jl_split_edit``: J-Cut (`offset < 0`) / L-Cut (`offset > 0`) audio-video
   split edits with constant-power ``(cos(theta), sin(theta))`` crossfade
   envelopes and Kahan-Neumaier acoustic energy conservation verification.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from fractions import Fraction
from typing import Any

from nexus_ai_agent.creative.composition.rational_time import (
    RationalTime,
    common_time_base,
)
from nexus_ai_agent.creative.editorial_interval_algebra.allen_interval_algebra import (
    AllenRelation,
    RationalTimeSpan,
    compute_allen_relation,
    rational_time_from_exact_seconds,
    validate_exact_fraction,
    validate_rational_time,
)
from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme
from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
    kahan_neumaier_sum,
)

__all__ = [
    "CadenceMode",
    "EditSolveMode",
    "EditorialClip",
    "EditorialTrimError",
    "JLSplitEditResult",
    "JLSplitKind",
    "MissingCorrelationError",
    "ThreeFourPointEditSolution",
    "TrimEdge",
    "TrimOperationResult",
    "apply_jl_split_edit",
    "compute_correlated_mixed_energy",
    "compute_crossfade_mixed_power",
    "estimate_pearson_correlation",
    "ripple_trim",
    "roll_trim",
    "slide_trim",
    "slip_trim",
    "solve_three_point_and_four_point_edit",
]


class EditorialTrimError(ValueError):
    """Raised when an editorial trim violates handle bounds, topology, or conservation laws."""


class MissingCorrelationError(EditorialTrimError, TypeError):
    """Raised when J/L crossfade correlation ``rho`` is omitted (Deliverable D12)."""


class TrimEdge(str, Enum):
    """Target edge of a clip for a ripple trim."""

    IN = "IN"
    OUT = "OUT"


class EditSolveMode(str, Enum):
    """Solver mode for 3-point vs 4-point fit-to-fill editorial placement."""

    THREE_POINT_EDIT = "THREE_POINT_EDIT"
    FOUR_POINT_FIT_TO_FILL = "FOUR_POINT_FIT_TO_FILL"


class CadenceMode(str, Enum):
    """Deterministic cadence synthesis mode for rational speed ratios."""

    EXACT_UNITY = "EXACT_UNITY"
    INTEGER_PULLDOWN = "INTEGER_PULLDOWN"
    RATIONAL_FRAME_BLEND = "RATIONAL_FRAME_BLEND"
    OPTICAL_FLOW_REQUIRED = "OPTICAL_FLOW_REQUIRED"


class JLSplitKind(str, Enum):
    """Classification of split audio-video edits."""

    J_CUT = "J_CUT"
    L_CUT = "L_CUT"
    ALIGNED_CROSSFADE = "ALIGNED_CROSSFADE"


def _frac_str(value: Fraction) -> str:
    return f"{value.numerator}/{value.denominator}"


def _jcs_receipt_sha256(payload: Any) -> str:
    encoded = canonicalization.canonical_bytes(payload, CanonicalizationScheme.JCS_RFC8785_V2)
    return hashlib.sha256(encoded).hexdigest()


def _scale_rational_time(delta: RationalTime, rate: Fraction) -> RationalTime:
    """Multiply exact rational duration ``delta`` by ``rate`` in Q."""
    validate_rational_time(delta, name="delta")
    r = validate_exact_fraction(rate, name="rate")
    scaled_seconds = delta.seconds * r
    return rational_time_from_exact_seconds(scaled_seconds, delta.time_base)


@dataclass(frozen=True)
class EditorialClip:
    """Immutable non-linear editorial clip with exact rational timeline & source bounds."""

    clip_id: str
    asset_id: str
    timeline_in: RationalTime
    timeline_out: RationalTime
    source_in: RationalTime
    source_out: RationalTime
    source_min_bound: RationalTime
    source_max_bound: RationalTime
    playback_rate: Fraction = Fraction(1, 1)
    audio_lead_lag_offset: RationalTime = field(
        default_factory=lambda: RationalTime(0, Fraction(1, 1))
    )

    def __post_init__(self) -> None:
        if not isinstance(self.clip_id, str) or not self.clip_id.strip():
            raise ValueError("clip_id must be a non-empty string")
        if not isinstance(self.asset_id, str) or not self.asset_id.strip():
            raise ValueError("asset_id must be a non-empty string")

        t_in = validate_rational_time(self.timeline_in, name="timeline_in")
        t_out = validate_rational_time(self.timeline_out, name="timeline_out")
        s_in = validate_rational_time(self.source_in, name="source_in")
        s_out = validate_rational_time(self.source_out, name="source_out")
        s_min = validate_rational_time(self.source_min_bound, name="source_min_bound")
        s_max = validate_rational_time(self.source_max_bound, name="source_max_bound")
        validate_rational_time(self.audio_lead_lag_offset, name="audio_lead_lag_offset")

        rate = validate_exact_fraction(self.playback_rate, name="playback_rate")
        if rate <= 0:
            raise EditorialTrimError(f"playback_rate must be > 0, got {rate}")
        object.__setattr__(self, "playback_rate", rate)

        if t_out.seconds <= t_in.seconds:
            raise EditorialTrimError(
                f"clip {self.clip_id!r} requires timeline_out > timeline_in; "
                f"got [{t_in.seconds}, {t_out.seconds})"
            )
        if s_out.seconds <= s_in.seconds:
            raise EditorialTrimError(
                f"clip {self.clip_id!r} requires source_out > source_in; "
                f"got [{s_in.seconds}, {s_out.seconds})"
            )
        if not (s_min.seconds <= s_in.seconds < s_out.seconds <= s_max.seconds):
            raise EditorialTrimError(
                f"clip {self.clip_id!r} source range [{s_in.seconds}, {s_out.seconds}) "
                f"exceeds handle bounds [{s_min.seconds}, {s_max.seconds}]"
            )
        expected_source_dur = (t_out.seconds - t_in.seconds) * rate
        actual_source_dur = s_out.seconds - s_in.seconds
        if actual_source_dur != expected_source_dur:
            raise EditorialTrimError(
                f"clip {self.clip_id!r} violates rational speed invariant: "
                f"(source_out - source_in)={actual_source_dur} != "
                f"(timeline_out - timeline_in)*rate={expected_source_dur}"
            )

    @property
    def timeline_duration(self) -> RationalTime:
        return self.timeline_out - self.timeline_in

    @property
    def source_duration(self) -> RationalTime:
        return self.source_out - self.source_in

    @property
    def timeline_span(self) -> RationalTimeSpan:
        return RationalTimeSpan(self.timeline_in, self.timeline_out)

    @property
    def available_head_handle(self) -> RationalTime:
        return self.source_in - self.source_min_bound

    @property
    def available_tail_handle(self) -> RationalTime:
        return self.source_max_bound - self.source_out

    def to_dict(self) -> dict[str, Any]:
        return {
            "clip_id": self.clip_id,
            "asset_id": self.asset_id,
            "timeline_in_s": _frac_str(self.timeline_in.seconds),
            "timeline_out_s": _frac_str(self.timeline_out.seconds),
            "source_in_s": _frac_str(self.source_in.seconds),
            "source_out_s": _frac_str(self.source_out.seconds),
            "source_min_bound_s": _frac_str(self.source_min_bound.seconds),
            "source_max_bound_s": _frac_str(self.source_max_bound.seconds),
            "playback_rate": _frac_str(self.playback_rate),
            "audio_lead_lag_offset_s": _frac_str(self.audio_lead_lag_offset.seconds),
        }


@dataclass(frozen=True)
class TrimOperationResult:
    """Immutable result of an NLE trim transformation with JCS receipt digest."""

    operation_type: str
    updated_clips: tuple[EditorialClip, ...]
    total_timeline_duration_before: RationalTime
    total_timeline_duration_after: RationalTime
    duration_delta: RationalTime
    allen_relations_after: tuple[tuple[str, str, AllenRelation], ...]
    receipt_sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.operation_type, str) or not self.operation_type.strip():
            raise ValueError("operation_type must be a non-empty string")
        clips_tuple = tuple(self.updated_clips)
        for c in clips_tuple:
            if not isinstance(c, EditorialClip):
                raise TypeError("updated_clips must contain EditorialClip instances")
        object.__setattr__(self, "updated_clips", clips_tuple)
        validate_rational_time(
            self.total_timeline_duration_before, name="total_timeline_duration_before"
        )
        validate_rational_time(
            self.total_timeline_duration_after, name="total_timeline_duration_after"
        )
        validate_rational_time(self.duration_delta, name="duration_delta")
        object.__setattr__(self, "allen_relations_after", tuple(self.allen_relations_after))

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_type": self.operation_type,
            "updated_clips": [c.to_dict() for c in self.updated_clips],
            "total_timeline_duration_before_s": _frac_str(
                self.total_timeline_duration_before.seconds
            ),
            "total_timeline_duration_after_s": _frac_str(
                self.total_timeline_duration_after.seconds
            ),
            "duration_delta_s": _frac_str(self.duration_delta.seconds),
            "allen_relations_after": [
                {"left": a, "right": b, "relation": r.value}
                for a, b, r in self.allen_relations_after
            ],
            "receipt_sha256": self.receipt_sha256,
        }


def _validate_clip_sequence(clips: Sequence[EditorialClip]) -> tuple[EditorialClip, ...]:
    if not clips:
        raise EditorialTrimError("clips sequence must be non-empty")
    seen: set[str] = set()
    out: list[EditorialClip] = []
    for item in clips:
        if not isinstance(item, EditorialClip):
            raise TypeError(f"clips must contain EditorialClip, got {type(item).__name__}")
        if item.clip_id in seen:
            raise EditorialTrimError(f"duplicate clip_id {item.clip_id!r}")
        seen.add(item.clip_id)
        out.append(item)
    return tuple(out)


def _timeline_span_duration(clips: Sequence[EditorialClip]) -> RationalTime:
    min_in = min(clips, key=lambda c: c.timeline_in.seconds).timeline_in
    max_out = max(clips, key=lambda c: c.timeline_out.seconds).timeline_out
    return max_out - min_in


def _adjacent_allen_relations(
    clips: Sequence[EditorialClip],
) -> tuple[tuple[str, str, AllenRelation], ...]:
    ordered = sorted(
        clips,
        key=lambda c: (c.timeline_in.seconds, c.timeline_out.seconds, c.clip_id),
    )
    relations: list[tuple[str, str, AllenRelation]] = []
    for idx in range(len(ordered) - 1):
        left = ordered[idx]
        right = ordered[idx + 1]
        relations.append(
            (
                left.clip_id,
                right.clip_id,
                compute_allen_relation(left.timeline_span, right.timeline_span),
            )
        )
    return tuple(relations)


def _build_trim_result(
    operation_type: str,
    before_clips: Sequence[EditorialClip],
    after_clips: Sequence[EditorialClip],
) -> TrimOperationResult:
    dur_before = _timeline_span_duration(before_clips)
    dur_after = _timeline_span_duration(after_clips)
    delta = dur_after - dur_before
    rels_after = _adjacent_allen_relations(after_clips)
    receipt = _jcs_receipt_sha256(
        {
            "after_clips": [c.to_dict() for c in after_clips],
            "allen_relations_after": [
                {"left": a, "right": b, "relation": r.value} for a, b, r in rels_after
            ],
            "before_clips": [c.to_dict() for c in before_clips],
            "duration_delta_s": _frac_str(delta.seconds),
            "operation_type": operation_type,
        }
    )
    return TrimOperationResult(
        operation_type=operation_type,
        updated_clips=tuple(after_clips),
        total_timeline_duration_before=dur_before,
        total_timeline_duration_after=dur_after,
        duration_delta=delta,
        allen_relations_after=rels_after,
        receipt_sha256=receipt,
    )


def ripple_trim(
    clips: Sequence[EditorialClip],
    target_clip_id: str,
    edge: TrimEdge | str,
    delta: RationalTime,
) -> TrimOperationResult:
    """Ripple-trim IN or OUT edge of ``target_clip_id`` and shift all downstream clips."""
    validated_clips = _validate_clip_sequence(clips)
    validate_rational_time(delta, name="delta")
    trim_edge = edge if isinstance(edge, TrimEdge) else TrimEdge(str(edge))

    by_id = {c.clip_id: c for c in validated_clips}
    if target_clip_id not in by_id:
        raise EditorialTrimError(f"unknown target_clip_id {target_clip_id!r}")
    target = by_id[target_clip_id]

    source_delta = _scale_rational_time(delta, target.playback_rate)
    if trim_edge == TrimEdge.OUT:
        new_source_in = target.source_in
        new_source_out = target.source_out + source_delta
        new_timeline_in = target.timeline_in
        new_timeline_out = target.timeline_out + delta
        downstream_shift = delta
    else:
        # Trimming IN by +delta moves source_in right by +delta*rate while keeping
        # timeline_in anchored at the upstream cut, shortening clip duration by delta.
        new_source_in = target.source_in + source_delta
        new_source_out = target.source_out
        new_timeline_in = target.timeline_in
        new_timeline_out = target.timeline_out - delta
        downstream_shift = RationalTime(0, delta.time_base) - delta

    updated_target = replace(
        target,
        timeline_in=new_timeline_in,
        timeline_out=new_timeline_out,
        source_in=new_source_in,
        source_out=new_source_out,
    )

    updated: list[EditorialClip] = []
    for clip in validated_clips:
        if clip.clip_id == target_clip_id:
            updated.append(updated_target)
        elif clip.timeline_in.seconds >= target.timeline_out.seconds:
            updated.append(
                replace(
                    clip,
                    timeline_in=clip.timeline_in + downstream_shift,
                    timeline_out=clip.timeline_out + downstream_shift,
                )
            )
        else:
            updated.append(clip)

    return _build_trim_result("ripple_trim", validated_clips, updated)


def roll_trim(
    clips: Sequence[EditorialClip],
    left_clip_id: str,
    right_clip_id: str,
    delta: RationalTime,
) -> TrimOperationResult:
    """Roll shared cut boundary between adjacent MEETS clips with zero total duration change."""
    validated_clips = _validate_clip_sequence(clips)
    validate_rational_time(delta, name="delta")
    if left_clip_id == right_clip_id:
        raise EditorialTrimError("left_clip_id and right_clip_id must be distinct")

    by_id = {c.clip_id: c for c in validated_clips}
    if left_clip_id not in by_id or right_clip_id not in by_id:
        raise EditorialTrimError("left_clip_id and right_clip_id must exist in clips")
    left = by_id[left_clip_id]
    right = by_id[right_clip_id]

    rel = compute_allen_relation(left.timeline_span, right.timeline_span)
    if rel != AllenRelation.MEETS:
        raise EditorialTrimError(f"roll_trim requires left MEETS right; got {rel.value}")

    left_src_delta = _scale_rational_time(delta, left.playback_rate)
    right_src_delta = _scale_rational_time(delta, right.playback_rate)

    new_left = replace(
        left,
        timeline_out=left.timeline_out + delta,
        source_out=left.source_out + left_src_delta,
    )
    new_right = replace(
        right,
        timeline_in=right.timeline_in + delta,
        source_in=right.source_in + right_src_delta,
    )

    pair_before = left.timeline_duration + right.timeline_duration
    pair_after = new_left.timeline_duration + new_right.timeline_duration
    if pair_after.seconds != pair_before.seconds:  # pragma: no cover - algebraic guard
        raise EditorialTrimError("Roll Duration Conservation Law violated")
    if (
        compute_allen_relation(new_left.timeline_span, new_right.timeline_span)
        != AllenRelation.MEETS
    ):  # pragma: no cover
        raise EditorialTrimError("Roll cut adjacency violated")

    updated = [
        new_left if c.clip_id == left_clip_id else (new_right if c.clip_id == right_clip_id else c)
        for c in validated_clips
    ]
    res = _build_trim_result("roll_trim", validated_clips, updated)
    if res.duration_delta.seconds != Fraction(0, 1):  # pragma: no cover
        raise EditorialTrimError("Roll total timeline duration conservation violated")
    return res


def slip_trim(
    clips: Sequence[EditorialClip],
    target_clip_id: str,
    source_delta: RationalTime,
) -> TrimOperationResult:
    """Slip source IN and OUT simultaneously while keeping timeline geometry 100% invariant."""
    validated_clips = _validate_clip_sequence(clips)
    validate_rational_time(source_delta, name="source_delta")
    by_id = {c.clip_id: c for c in validated_clips}
    if target_clip_id not in by_id:
        raise EditorialTrimError(f"unknown target_clip_id {target_clip_id!r}")
    target = by_id[target_clip_id]

    new_target = replace(
        target,
        source_in=target.source_in + source_delta,
        source_out=target.source_out + source_delta,
    )
    if (
        new_target.timeline_in.seconds != target.timeline_in.seconds
        or new_target.timeline_out.seconds != target.timeline_out.seconds
    ):  # pragma: no cover
        raise EditorialTrimError("Slip Invariance Law violated")

    rels_before = _adjacent_allen_relations(validated_clips)
    updated = [new_target if c.clip_id == target_clip_id else c for c in validated_clips]
    res = _build_trim_result("slip_trim", validated_clips, updated)
    if res.allen_relations_after != rels_before or res.duration_delta.seconds != Fraction(
        0, 1
    ):  # pragma: no cover
        raise EditorialTrimError("Slip timeline topology invariance violated")
    return res


def slide_trim(
    clips: Sequence[EditorialClip],
    prev_clip_id: str,
    target_clip_id: str,
    next_clip_id: str,
    timeline_delta: RationalTime,
) -> TrimOperationResult:
    """Slide ``target`` between ``prev`` and ``next`` enforcing 3-clip duration conservation."""
    validated_clips = _validate_clip_sequence(clips)
    validate_rational_time(timeline_delta, name="timeline_delta")
    if len({prev_clip_id, target_clip_id, next_clip_id}) != 3:
        raise EditorialTrimError("prev_clip_id, target_clip_id, and next_clip_id must be distinct")

    by_id = {c.clip_id: c for c in validated_clips}
    for cid in (prev_clip_id, target_clip_id, next_clip_id):
        if cid not in by_id:
            raise EditorialTrimError(f"unknown clip_id {cid!r}")

    prev_c = by_id[prev_clip_id]
    target_c = by_id[target_clip_id]
    next_c = by_id[next_clip_id]

    if compute_allen_relation(prev_c.timeline_span, target_c.timeline_span) != AllenRelation.MEETS:
        raise EditorialTrimError("slide_trim requires prev MEETS target")
    if compute_allen_relation(target_c.timeline_span, next_c.timeline_span) != AllenRelation.MEETS:
        raise EditorialTrimError("slide_trim requires target MEETS next")

    prev_src_delta = _scale_rational_time(timeline_delta, prev_c.playback_rate)
    next_src_delta = _scale_rational_time(timeline_delta, next_c.playback_rate)

    new_prev = replace(
        prev_c,
        timeline_out=prev_c.timeline_out + timeline_delta,
        source_out=prev_c.source_out + prev_src_delta,
    )
    new_target = replace(
        target_c,
        timeline_in=target_c.timeline_in + timeline_delta,
        timeline_out=target_c.timeline_out + timeline_delta,
    )
    new_next = replace(
        next_c,
        timeline_in=next_c.timeline_in + timeline_delta,
        source_in=next_c.source_in + next_src_delta,
    )

    sum_before = prev_c.timeline_duration + target_c.timeline_duration + next_c.timeline_duration
    sum_after = (
        new_prev.timeline_duration + new_target.timeline_duration + new_next.timeline_duration
    )
    if sum_after.seconds != sum_before.seconds:  # pragma: no cover
        raise EditorialTrimError("Slide 3-Clip Conservation Law violated")

    replacements = {
        prev_clip_id: new_prev,
        target_clip_id: new_target,
        next_clip_id: new_next,
    }
    updated = [replacements.get(c.clip_id, c) for c in validated_clips]
    res = _build_trim_result("slide_trim", validated_clips, updated)
    if res.duration_delta.seconds != Fraction(0, 1):  # pragma: no cover
        raise EditorialTrimError("Slide total duration conservation violated")
    return res


def _select_cadence_mode(playback_rate: Fraction) -> CadenceMode:
    if playback_rate == Fraction(1, 1):
        return CadenceMode.EXACT_UNITY
    if playback_rate.denominator == 1 or playback_rate.numerator == 1:
        return CadenceMode.INTEGER_PULLDOWN
    if playback_rate.numerator <= 12 and playback_rate.denominator <= 12:
        return CadenceMode.RATIONAL_FRAME_BLEND
    return CadenceMode.OPTICAL_FLOW_REQUIRED


@dataclass(frozen=True)
class ThreeFourPointEditSolution:
    """Exact Q solution for 3-point edit or 4-point fit-to-fill speed calculation."""

    mode: EditSolveMode
    source_in: RationalTime
    source_out: RationalTime
    record_in: RationalTime
    record_out: RationalTime
    playback_rate: Fraction
    cadence_mode: CadenceMode
    receipt_sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.mode, EditSolveMode):
            raise TypeError("mode must be an EditSolveMode")
        validate_rational_time(self.source_in, name="source_in")
        validate_rational_time(self.source_out, name="source_out")
        validate_rational_time(self.record_in, name="record_in")
        validate_rational_time(self.record_out, name="record_out")
        rate = validate_exact_fraction(self.playback_rate, name="playback_rate")
        if rate <= 0:
            raise EditorialTrimError("playback_rate must be > 0")
        if not isinstance(self.cadence_mode, CadenceMode):
            raise TypeError("cadence_mode must be a CadenceMode")

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode.value,
            "source_in_s": _frac_str(self.source_in.seconds),
            "source_out_s": _frac_str(self.source_out.seconds),
            "record_in_s": _frac_str(self.record_in.seconds),
            "record_out_s": _frac_str(self.record_out.seconds),
            "playback_rate": _frac_str(self.playback_rate),
            "cadence_mode": self.cadence_mode.value,
            "receipt_sha256": self.receipt_sha256,
        }


def solve_three_point_and_four_point_edit(
    *,
    source_in: RationalTime | None = None,
    source_out: RationalTime | None = None,
    record_in: RationalTime | None = None,
    record_out: RationalTime | None = None,
    playback_rate: Fraction = Fraction(1, 1),
) -> ThreeFourPointEditSolution:
    """Solve missing 4th coordinate in Q (3-point) or fit-to-fill rate (4-point)."""
    coords = {
        "source_in": source_in,
        "source_out": source_out,
        "record_in": record_in,
        "record_out": record_out,
    }
    present = {
        name: validate_rational_time(val, name=name)
        for name, val in coords.items()
        if val is not None
    }
    if len(present) < 3:
        raise EditorialTrimError(
            f"at least 3 of {{source_in, source_out, record_in, record_out}} are required; "
            f"got {len(present)}"
        )

    rate = validate_exact_fraction(playback_rate, name="playback_rate")
    if rate <= 0:
        raise EditorialTrimError("playback_rate must be > 0")

    preferred_base = Fraction(1, 1)
    for rt in present.values():
        preferred_base = common_time_base(preferred_base, rt.time_base)

    if len(present) == 4:
        mode = EditSolveMode.FOUR_POINT_FIT_TO_FILL
        s_in = present["source_in"]
        s_out = present["source_out"]
        r_in = present["record_in"]
        r_out = present["record_out"]
        if s_out.seconds <= s_in.seconds:
            raise EditorialTrimError("4-point edit requires source_out > source_in")
        if r_out.seconds <= r_in.seconds:
            raise EditorialTrimError("4-point edit requires record_out > record_in")
        solved_rate = (s_out.seconds - s_in.seconds) / (r_out.seconds - r_in.seconds)
    else:
        mode = EditSolveMode.THREE_POINT_EDIT
        solved_rate = rate
        if "record_out" not in present:
            s_in = present["source_in"]
            s_out = present["source_out"]
            r_in = present["record_in"]
            if s_out.seconds <= s_in.seconds:
                raise EditorialTrimError("3-point edit requires source_out > source_in")
            rec_dur_sec = (s_out.seconds - s_in.seconds) / solved_rate
            r_out = rational_time_from_exact_seconds(r_in.seconds + rec_dur_sec, preferred_base)
        elif "record_in" not in present:
            s_in = present["source_in"]
            s_out = present["source_out"]
            r_out = present["record_out"]
            if s_out.seconds <= s_in.seconds:
                raise EditorialTrimError("3-point edit requires source_out > source_in")
            rec_dur_sec = (s_out.seconds - s_in.seconds) / solved_rate
            r_in = rational_time_from_exact_seconds(r_out.seconds - rec_dur_sec, preferred_base)
        elif "source_out" not in present:
            s_in = present["source_in"]
            r_in = present["record_in"]
            r_out = present["record_out"]
            if r_out.seconds <= r_in.seconds:
                raise EditorialTrimError("3-point edit requires record_out > record_in")
            src_dur_sec = (r_out.seconds - r_in.seconds) * solved_rate
            s_out = rational_time_from_exact_seconds(s_in.seconds + src_dur_sec, preferred_base)
        else:
            s_out = present["source_out"]
            r_in = present["record_in"]
            r_out = present["record_out"]
            if r_out.seconds <= r_in.seconds:
                raise EditorialTrimError("3-point edit requires record_out > record_in")
            src_dur_sec = (r_out.seconds - r_in.seconds) * solved_rate
            s_in = rational_time_from_exact_seconds(s_out.seconds - src_dur_sec, preferred_base)

    cadence = _select_cadence_mode(solved_rate)
    receipt = _jcs_receipt_sha256(
        {
            "cadence_mode": cadence.value,
            "mode": mode.value,
            "playback_rate": _frac_str(solved_rate),
            "record_in_s": _frac_str(r_in.seconds),
            "record_out_s": _frac_str(r_out.seconds),
            "source_in_s": _frac_str(s_in.seconds),
            "source_out_s": _frac_str(s_out.seconds),
        }
    )
    return ThreeFourPointEditSolution(
        mode=mode,
        source_in=s_in,
        source_out=s_out,
        record_in=r_in,
        record_out=r_out,
        playback_rate=solved_rate,
        cadence_mode=cadence,
        receipt_sha256=receipt,
    )


def _strict_finite_float(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be numeric, got {type(value).__name__}")
    try:
        out = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} overflows IEEE-754 float") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite")
    return out


def compute_correlated_mixed_energy(
    gain_left: float,
    gain_right: float,
    power_left: float,
    power_right: float,
    rho: float,
) -> float:
    """Compute correlated mixed power ``g_L^2 P_L + g_R^2 P_R + 2 g_L g_R rho sqrt(P_L P_R)`` (D12).

    ``rho`` is strictly required (no default ``0.0``).
    For ``(g_L=1, g_R=1, P_L=4, P_R=9)``:
    - ``rho = +1.0`` -> ``4 + 9 + 12 = 25.0``
    - ``rho = -1.0`` -> ``4 + 9 - 12 = 1.0``
    - ``rho = 0.0``  -> ``4 + 9 + 0  = 13.0``
    """
    g_l = _strict_finite_float(gain_left, name="gain_left")
    g_r = _strict_finite_float(gain_right, name="gain_right")
    p_l = _strict_finite_float(power_left, name="power_left")
    p_r = _strict_finite_float(power_right, name="power_right")
    corr = _strict_finite_float(rho, name="rho")
    if p_l < 0.0 or p_r < 0.0:
        raise ValueError("power_left and power_right must be >= 0.0")
    if not (-1.0 <= corr <= 1.0):
        raise ValueError("rho must lie in [-1.0, 1.0]")
    cross_term = 2.0 * g_l * g_r * corr * math.sqrt(p_l * p_r)
    return max(0.0, kahan_neumaier_sum((g_l * g_l * p_l, g_r * g_r * p_r, cross_term)))


def compute_crossfade_mixed_power(
    theta: float,
    left_power: float,
    right_power: float,
    correlation_coefficient: float | None = None,
    *,
    rho: float | None = None,
) -> float:
    """Compute instantaneous crossfade mixed power with explicit correlation ``rho in [-1, 1]``.

    Supports both:
    - 4-arg angle form: ``compute_crossfade_mixed_power(theta, left_power, right_power, rho)``
    - explicit gain form: ``compute_crossfade_mixed_power(g_L, g_R, P_L, P_R, rho=...)``
    Omitting ``correlation_coefficient``/``rho`` raises ``TypeError`` (no silent ``0.0`` default).
    """
    if rho is not None:
        if correlation_coefficient is None:
            raise TypeError(
                "compute_crossfade_mixed_power(g_L, g_R, P_L, P_R, *, rho=...) "
                "requires 4 positional arguments"
            )
        return compute_correlated_mixed_energy(
            theta,
            left_power,
            right_power,
            correlation_coefficient,
            rho,
        )
    if correlation_coefficient is None:
        raise MissingCorrelationError(
            "compute_crossfade_mixed_power() missing required argument: "
            "'correlation_coefficient' (or 'rho')"
        )
    th = _strict_finite_float(theta, name="theta")
    pl = _strict_finite_float(left_power, name="left_power")
    pr = _strict_finite_float(right_power, name="right_power")
    corr = _strict_finite_float(correlation_coefficient, name="correlation_coefficient")
    if pl < 0.0 or pr < 0.0:
        raise ValueError("left_power and right_power must be >= 0.0")
    if not (-1.0 <= corr <= 1.0):
        raise ValueError("correlation_coefficient must lie in [-1.0, 1.0]")
    g_l = math.cos(th)
    g_r = math.sin(th)
    cross_term = 2.0 * g_l * g_r * corr * math.sqrt(pl * pr)
    return max(0.0, kahan_neumaier_sum((g_l * g_l * pl, g_r * g_r * pr, cross_term)))


def estimate_pearson_correlation(
    left_samples: Sequence[float],
    right_samples: Sequence[float],
) -> float:
    """Compute Kahan-Neumaier empirical Pearson correlation ``rho_hat in [-1.0, 1.0]``."""
    if len(left_samples) < 2 or len(left_samples) != len(right_samples):
        raise EditorialTrimError("left_samples and right_samples must have equal length >= 2")
    xs = [
        _strict_finite_float(v, name=f"left_samples[{idx}]") for idx, v in enumerate(left_samples)
    ]
    ys = [
        _strict_finite_float(v, name=f"right_samples[{idx}]") for idx, v in enumerate(right_samples)
    ]
    n = float(len(xs))
    mean_x = kahan_neumaier_sum(xs) / n
    mean_y = kahan_neumaier_sum(ys) / n
    dx = [x - mean_x for x in xs]
    dy = [y - mean_y for y in ys]
    var_x = kahan_neumaier_sum(d * d for d in dx)
    var_y = kahan_neumaier_sum(d * d for d in dy)
    if var_x <= 0.0 or var_y <= 0.0:
        return 0.0
    cov_xy = kahan_neumaier_sum(a * b for a, b in zip(dx, dy, strict=True))
    rho_hat = cov_xy / math.sqrt(var_x * var_y)
    return min(1.0, max(-1.0, rho_hat))


@dataclass(frozen=True)
class JLSplitEditResult:
    """Immutable J/L split audio-video edit result with constant-power crossfade."""

    split_kind: JLSplitKind
    updated_left_clip: EditorialClip
    updated_right_clip: EditorialClip
    video_cut_time: RationalTime
    audio_cut_time: RationalTime
    crossfade_span: RationalTimeSpan
    left_envelope_gains: tuple[float, ...]
    right_envelope_gains: tuple[float, ...]
    constant_power_unity_max_error: float
    mixed_acoustic_energy: float
    energy_conserved: bool
    receipt_sha256: str
    correlation_coefficient: float
    mixed_signal_power: float
    gain_power_normalized: bool = True
    statistical_independence_assumed: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "split_kind": self.split_kind.value,
            "updated_left_clip": self.updated_left_clip.to_dict(),
            "updated_right_clip": self.updated_right_clip.to_dict(),
            "video_cut_time_s": _frac_str(self.video_cut_time.seconds),
            "audio_cut_time_s": _frac_str(self.audio_cut_time.seconds),
            "crossfade_span": self.crossfade_span.to_dict(),
            "left_envelope_gains": list(self.left_envelope_gains),
            "right_envelope_gains": list(self.right_envelope_gains),
            "constant_power_unity_max_error": self.constant_power_unity_max_error,
            "gain_power_normalized": self.gain_power_normalized,
            "statistical_independence_assumed": self.statistical_independence_assumed,
            "correlation_coefficient": self.correlation_coefficient,
            "mixed_signal_power": self.mixed_signal_power,
            "mixed_acoustic_energy": self.mixed_acoustic_energy,
            "energy_conserved": self.energy_conserved,
            "receipt_sha256": self.receipt_sha256,
        }


def apply_jl_split_edit(
    left_clip: EditorialClip,
    right_clip: EditorialClip,
    audio_cut_offset: RationalTime,
    crossfade_duration: RationalTime,
    left_rms_samples: Sequence[float],
    right_rms_samples: Sequence[float],
    *,
    correlation_coefficient: float | None = None,
    rho: float | None = None,
    left_samples: Sequence[float] | None = None,
    right_samples: Sequence[float] | None = None,
) -> JLSplitEditResult:
    """Apply a J-Cut / L-Cut split edit with constant-power (cos, sin) crossfade."""
    if not isinstance(left_clip, EditorialClip) or not isinstance(right_clip, EditorialClip):
        raise TypeError("left_clip and right_clip must be EditorialClip instances")
    validate_rational_time(audio_cut_offset, name="audio_cut_offset")
    validate_rational_time(crossfade_duration, name="crossfade_duration")
    if crossfade_duration.seconds <= 0:
        raise EditorialTrimError("crossfade_duration must be strictly > 0")

    if (
        compute_allen_relation(left_clip.timeline_span, right_clip.timeline_span)
        != AllenRelation.MEETS
    ):
        raise EditorialTrimError("apply_jl_split_edit requires left_clip MEETS right_clip")

    if len(left_rms_samples) < 2 or len(left_rms_samples) != len(right_rms_samples):
        raise EditorialTrimError(
            "left_rms_samples and right_rms_samples must have equal length >= 2"
        )

    cleaned_left: list[float] = []
    cleaned_right: list[float] = []
    for idx, (lv, rv) in enumerate(zip(left_rms_samples, right_rms_samples, strict=True)):
        lf = _strict_finite_float(lv, name=f"left_rms_samples[{idx}]")
        rf = _strict_finite_float(rv, name=f"right_rms_samples[{idx}]")
        if lf < 0.0:
            raise ValueError(f"left_rms_samples[{idx}] must be finite and >= 0.0")
        if rf < 0.0:
            raise ValueError(f"right_rms_samples[{idx}] must be finite and >= 0.0")
        cleaned_left.append(lf)
        cleaned_right.append(rf)

    if correlation_coefficient is not None and rho is not None:
        raise EditorialTrimError("pass either correlation_coefficient or rho, not both")
    explicit_rho = rho if rho is not None else correlation_coefficient

    if (left_samples is None) != (right_samples is None):
        raise EditorialTrimError("left_samples and right_samples must be provided together")
    if left_samples is not None and right_samples is not None:
        if explicit_rho is not None:
            raise EditorialTrimError(
                "specify either correlation_coefficient/rho or "
                "(left_samples, right_samples), not both"
            )
        rho = estimate_pearson_correlation(left_samples, right_samples)
        independence_assumed = False
    elif explicit_rho is not None:
        rho = _strict_finite_float(explicit_rho, name="correlation_coefficient")
        if not (-1.0 <= rho <= 1.0):
            raise ValueError("correlation_coefficient must lie in [-1.0, 1.0]")
        independence_assumed = rho == 0.0
    else:
        raise MissingCorrelationError(
            "correlation_coefficient (rho in [-1.0, 1.0]) or (left_samples, right_samples) "
            "is required; silent rho=0.0 independence assumption is forbidden"
        )

    if audio_cut_offset.seconds < 0:
        split_kind = JLSplitKind.J_CUT
    elif audio_cut_offset.seconds > 0:
        split_kind = JLSplitKind.L_CUT
    else:
        split_kind = JLSplitKind.ALIGNED_CROSSFADE

    common_base = common_time_base(
        common_time_base(left_clip.timeline_out.time_base, audio_cut_offset.time_base),
        crossfade_duration.time_base,
    )
    video_cut = left_clip.timeline_out
    audio_cut = video_cut + audio_cut_offset
    half_cf_sec = crossfade_duration.seconds / Fraction(2, 1)
    cf_start = rational_time_from_exact_seconds(audio_cut.seconds - half_cf_sec, common_base)
    cf_end = rational_time_from_exact_seconds(audio_cut.seconds + half_cf_sec, common_base)
    cf_span = RationalTimeSpan(cf_start, cf_end)

    # Validate audio bounds within clip durations and source handles
    if cf_start.seconds < left_clip.timeline_in.seconds:
        raise EditorialTrimError("crossfade window starts before left_clip.timeline_in")
    if cf_end.seconds > right_clip.timeline_out.seconds:
        raise EditorialTrimError("crossfade window extends past right_clip.timeline_out")

    left_extra_tl = max(Fraction(0, 1), cf_end.seconds - left_clip.timeline_out.seconds)
    left_required_tail_src = left_extra_tl * left_clip.playback_rate
    if left_required_tail_src > left_clip.available_tail_handle.seconds:
        raise EditorialTrimError(
            "left_clip lacks sufficient tail audio source handle for L-cut / crossfade"
        )

    right_extra_tl = max(Fraction(0, 1), right_clip.timeline_in.seconds - cf_start.seconds)
    right_required_head_src = right_extra_tl * right_clip.playback_rate
    if right_required_head_src > right_clip.available_head_handle.seconds:
        raise EditorialTrimError(
            "right_clip lacks sufficient head audio source handle for J-cut / crossfade"
        )

    sample_count = len(cleaned_left)
    left_gains: list[float] = []
    right_gains: list[float] = []
    unity_errors: list[float] = []
    energy_terms: list[float] = []
    uncorrelated_power_terms: list[float] = []
    max_interference_deviation = 0.0

    for idx in range(sample_count):
        theta = (0.5 * math.pi) * (float(idx) / float(sample_count - 1))
        g_left = math.cos(theta)
        g_right = math.sin(theta)
        left_gains.append(g_left)
        right_gains.append(g_right)
        gain_power_sum = kahan_neumaier_sum((g_left * g_left, g_right * g_right))
        unity_errors.append(abs(gain_power_sum - 1.0))

        l_pow = cleaned_left[idx] * cleaned_left[idx]
        r_pow = cleaned_right[idx] * cleaned_right[idx]
        uncorr_p = kahan_neumaier_sum((g_left * g_left * l_pow, g_right * g_right * r_pow))
        cross_p = 2.0 * g_left * g_right * rho * math.sqrt(l_pow * r_pow)
        inst_mix_p = max(0.0, kahan_neumaier_sum((uncorr_p, cross_p)))
        energy_terms.append(inst_mix_p)
        uncorrelated_power_terms.append(uncorr_p)
        max_interference_deviation = max(max_interference_deviation, abs(inst_mix_p - uncorr_p))

    max_unity_err = max(unity_errors)
    gain_power_normalized = max_unity_err <= 1.0e-12
    mixed_energy = kahan_neumaier_sum(energy_terms)
    mixed_signal_power = mixed_energy / float(sample_count)
    uncorrelated_total = kahan_neumaier_sum(uncorrelated_power_terms)
    energy_conserved = (
        gain_power_normalized
        and max_interference_deviation <= 1.0e-9
        and abs(mixed_energy - uncorrelated_total) <= 1.0e-9
    )

    updated_left = replace(left_clip, audio_lead_lag_offset=audio_cut_offset)
    neg_offset = RationalTime(0, audio_cut_offset.time_base) - audio_cut_offset
    updated_right = replace(right_clip, audio_lead_lag_offset=neg_offset)

    receipt = _jcs_receipt_sha256(
        {
            "audio_cut_time_s": _frac_str(audio_cut.seconds),
            "constant_power_unity_max_error": round(max_unity_err, 15),
            "correlation_coefficient": round(rho, 12),
            "crossfade_span": cf_span.to_dict(),
            "energy_conserved": energy_conserved,
            "gain_power_normalized": gain_power_normalized,
            "left_clip_id": left_clip.clip_id,
            "mixed_acoustic_energy": round(mixed_energy, 12),
            "mixed_signal_power": round(mixed_signal_power, 12),
            "right_clip_id": right_clip.clip_id,
            "split_kind": split_kind.value,
            "statistical_independence_assumed": independence_assumed,
            "video_cut_time_s": _frac_str(video_cut.seconds),
        }
    )

    return JLSplitEditResult(
        split_kind=split_kind,
        updated_left_clip=updated_left,
        updated_right_clip=updated_right,
        video_cut_time=video_cut,
        audio_cut_time=audio_cut,
        crossfade_span=cf_span,
        left_envelope_gains=tuple(left_gains),
        right_envelope_gains=tuple(right_gains),
        constant_power_unity_max_error=max_unity_err,
        mixed_acoustic_energy=mixed_energy,
        energy_conserved=energy_conserved,
        receipt_sha256=receipt,
        gain_power_normalized=gain_power_normalized,
        statistical_independence_assumed=independence_assumed,
        correlation_coefficient=rho,
        mixed_signal_power=mixed_signal_power,
    )
