"""Studio HTTP Surface for Allen Interval Closure & Rational NLE Trim Calculus.

Preserves Constitutional Invariant 13 (Minimal-Closure CI Lazy-Import Safety) while
enforcing:
- Exact rational ``Fraction`` / ``RationalTime`` validation (rejecting ``float``/``bool``);
- ``OverflowError``-safe numeric parsing in ``_strict_float`` (returning HTTP 400);
- ``configured_projects()`` (``NEXUS_STUDIO_PROJECT_IDS``) project allowlist (HTTP 403);
- Non-blocking ``asyncio.to_thread(...)`` execution of CPU-bound closure & trim solvers.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping, Sequence
from fractions import Fraction
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from nexus_ai_agent.api.safe_errors import log_api_failure, safe_detail
from nexus_ai_agent.api.studio_session import require_studio_caller

__all__ = [
    "editorial_allen_closure",
    "editorial_subrouter",
    "editorial_trim",
    "enforce_project_allowlist",
    "router",
]

_JSON_BODY: Any = Body(default_factory=dict)

editorial_subrouter = APIRouter(tags=["studio-l4-certification"])
router = APIRouter(
    prefix="/api/v1/studio/l4-certification",
    tags=["studio-l4-certification"],
)


def enforce_project_allowlist(
    request: Request,
    payload: Mapping[str, object] | None = None,
) -> str | None:
    """Enforce ``configured_projects()`` allowlist when ``NEXUS_STUDIO_PROJECT_IDS`` is set."""
    from nexus_ai_agent.api.studio_web import configured_projects

    allowed = configured_projects()
    body_pid = payload.get("project_id") if isinstance(payload, Mapping) else None
    raw_pid = (
        body_pid
        or request.query_params.get("project_id")
        or request.headers.get("x-nexus-project-id")
    )
    project_id = str(raw_pid).strip() if isinstance(raw_pid, str) and raw_pid.strip() else None
    if allowed and (project_id is None or project_id not in allowed):
        raise HTTPException(status_code=403, detail="project_not_allowed")
    return project_id


def _non_empty_str(value: object, field_name: str) -> str:
    """Non-empty identifier, <= 256 chars, and free of NUL bytes (W5).

    A NUL is not a cosmetic problem here: this value is written into the
    approval and record tables and used as a dictionary key.  ``json`` accepts
    ``"a\\u0000b"``, so without this guard a caller can persist an identifier
    that ``os.open``, ``sqlite3`` and ``POSIXLY_CORRECT``-style tooling all
    truncate at different points — the same string then means different things
    in different layers.  Found because the W5 auth matrix asserts an
    authenticated malformed body is never accepted, and this one was.
    """
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise HTTPException(status_code=400, detail=f"invalid_{field_name}")
    if "\x00" in value:
        raise HTTPException(status_code=400, detail=f"nul_byte_in_{field_name}")
    return value.strip()


def _strict_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise HTTPException(status_code=400, detail=f"invalid_{field_name}")
    return value


def _strict_float(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, Fraction)):
        raise HTTPException(status_code=400, detail=f"invalid_{field_name}")
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=400, detail=f"overflow_{field_name}") from exc
    if not math.isfinite(out):
        raise HTTPException(status_code=400, detail=f"non_finite_{field_name}")
    return out


def _float_sequence(value: object, field_name: str, *, allow_negative: bool = False) -> list[float]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) == 0:
        raise HTTPException(status_code=400, detail=f"invalid_{field_name}")
    out: list[float] = []
    for item in value:
        v = _strict_float(item, field_name)
        if not allow_negative and v < 0.0:
            raise HTTPException(status_code=400, detail=f"negative_{field_name}")
        out.append(v)
    return out


def _parse_exact_fraction(raw: object, field_name: str) -> Fraction:
    """Parse an exact rational from int, 'num/den' string, or {'numerator', 'denominator'}."""
    if isinstance(raw, (bool, float)):
        raise HTTPException(status_code=400, detail=f"float_or_bool_rejected_for_{field_name}")
    if isinstance(raw, int):
        return Fraction(raw, 1)
    if isinstance(raw, str):
        text = raw.strip()
        if not text or "." in text or "e" in text.lower():
            raise HTTPException(status_code=400, detail=f"invalid_rational_{field_name}")
        try:
            return Fraction(text)
        except (ValueError, ZeroDivisionError) as exc:
            raise HTTPException(status_code=400, detail=f"invalid_rational_{field_name}") from exc
    if isinstance(raw, Mapping):
        num = raw.get("numerator")
        den = raw["denominator"] if "denominator" in raw else 1
        if (
            isinstance(num, (bool, float))
            or isinstance(den, (bool, float))
            or not isinstance(num, int)
            or not isinstance(den, int)
            or den == 0
        ):
            raise HTTPException(status_code=400, detail=f"invalid_rational_{field_name}")
        return Fraction(num, den)
    raise HTTPException(status_code=400, detail=f"invalid_rational_{field_name}")


def _parse_rational_time(raw: object, field_name: str) -> Any:
    from nexus_ai_agent.creative.editorial_interval_algebra.allen_interval_algebra import (
        make_rational_time,
        rational_time_from_exact_seconds,
    )

    if isinstance(raw, (bool, float)):
        raise HTTPException(status_code=400, detail=f"float_or_bool_rejected_for_{field_name}")
    if isinstance(raw, Mapping) and "ticks" in raw:
        ticks = _strict_int(raw.get("ticks"), f"{field_name}.ticks")
        tb = _parse_exact_fraction(raw.get("time_base", "1/1"), f"{field_name}.time_base")
        if tb <= 0:
            raise HTTPException(status_code=400, detail=f"invalid_{field_name}_time_base")
        return make_rational_time(ticks, tb)
    sec_frac = _parse_exact_fraction(raw, field_name)
    return rational_time_from_exact_seconds(sec_frac, Fraction(1, 1))


def _parse_editorial_clip(raw: object) -> Any:
    from nexus_ai_agent.creative.editorial_interval_algebra.nonlinear_trim_calculus import (
        EditorialClip,
        EditorialTrimError,
    )

    if not isinstance(raw, Mapping):
        raise HTTPException(status_code=400, detail="invalid_clip_object")
    clip_id = _non_empty_str(raw.get("clip_id"), "clip_id")
    asset_id = _non_empty_str(raw.get("asset_id", f"asset-{clip_id}"), "asset_id")
    t_in = _parse_rational_time(raw.get("timeline_in"), "timeline_in")
    t_out = _parse_rational_time(raw.get("timeline_out"), "timeline_out")
    s_in = _parse_rational_time(raw.get("source_in"), "source_in")
    s_out = _parse_rational_time(raw.get("source_out"), "source_out")
    s_min = _parse_rational_time(raw.get("source_min_bound", 0), "source_min_bound")
    s_max = _parse_rational_time(raw.get("source_max_bound"), "source_max_bound")
    rate = _parse_exact_fraction(raw.get("playback_rate", "1/1"), "playback_rate")
    lead_lag = _parse_rational_time(raw.get("audio_lead_lag_offset", 0), "audio_lead_lag_offset")
    try:
        return EditorialClip(
            clip_id=clip_id,
            asset_id=asset_id,
            timeline_in=t_in,
            timeline_out=t_out,
            source_in=s_in,
            source_out=s_out,
            source_min_bound=s_min,
            source_max_bound=s_max,
            playback_rate=rate,
            audio_lead_lag_offset=lead_lag,
        )
    except (EditorialTrimError, TypeError, ValueError) as exc:
        log_api_failure("INVALID_CLIP", exc)
        raise HTTPException(status_code=400, detail=safe_detail("INVALID_CLIP")) from exc


def _allen_closure_sync(payload: Mapping[str, object]) -> dict[str, object]:
    from nexus_ai_agent.creative.editorial_interval_algebra.allen_interval_algebra import (
        AllenConstraintNetwork,
        AllenRelation,
        RationalTimeSpan,
        TimelineClipInterval,
        analyze_timeline_topology,
    )

    raw_nodes = payload.get("nodes", [])
    if not isinstance(raw_nodes, Sequence) or isinstance(raw_nodes, (str, bytes)):
        raise HTTPException(status_code=400, detail="invalid_nodes")
    network = AllenConstraintNetwork([_non_empty_str(n, "node") for n in raw_nodes])

    raw_constraints = payload.get("constraints", [])
    if not isinstance(raw_constraints, Sequence) or isinstance(raw_constraints, (str, bytes)):
        raise HTTPException(status_code=400, detail="invalid_constraints")

    for entry in raw_constraints:
        if not isinstance(entry, Mapping):
            raise HTTPException(status_code=400, detail="invalid_constraint_entry")
        node_a = _non_empty_str(entry.get("from"), "constraint.from")
        node_b = _non_empty_str(entry.get("to"), "constraint.to")
        raw_rels = entry.get("relations")
        if not isinstance(raw_rels, Sequence) or isinstance(raw_rels, (str, bytes)):
            raise HTTPException(status_code=400, detail="invalid_constraint_relations")
        try:
            rels = [AllenRelation(str(r)) for r in raw_rels]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="unknown_allen_relation") from exc
        network.add_constraint(node_a, node_b, rels)

    closure = network.propagate_path_consistency()

    raw_clips = payload.get("clips", [])
    if not isinstance(raw_clips, Sequence) or isinstance(raw_clips, (str, bytes)):
        raise HTTPException(status_code=400, detail="invalid_clips")
    clip_intervals: list[TimelineClipInterval] = []
    for item in raw_clips:
        if not isinstance(item, Mapping):
            raise HTTPException(status_code=400, detail="invalid_clip_interval")
        cid = _non_empty_str(item.get("clip_id"), "clip_id")
        start_rt = _parse_rational_time(item.get("start"), "start")
        end_rt = _parse_rational_time(item.get("end"), "end")
        try:
            span = RationalTimeSpan(start=start_rt, end=end_rt)
            clip_intervals.append(TimelineClipInterval(clip_id=cid, span=span))
        except (TypeError, ValueError) as exc:
            log_api_failure("INVALID_SPAN", exc)
            raise HTTPException(status_code=400, detail=safe_detail("INVALID_SPAN")) from exc

    topology = analyze_timeline_topology(clip_intervals)
    return {
        "closure": closure.to_dict(),
        "topology": topology.to_dict(),
    }


def _editorial_trim_sync(payload: Mapping[str, object]) -> dict[str, object]:
    from nexus_ai_agent.creative.editorial_interval_algebra.nonlinear_trim_calculus import (
        EditorialTrimError,
        TrimEdge,
        apply_jl_split_edit,
        ripple_trim,
        roll_trim,
        slide_trim,
        slip_trim,
        solve_three_point_and_four_point_edit,
    )

    operator = _non_empty_str(payload.get("operator"), "operator")

    try:
        if operator == "three_four_point":
            s_in = (
                _parse_rational_time(payload["source_in"], "source_in")
                if "source_in" in payload and payload["source_in"] is not None
                else None
            )
            s_out = (
                _parse_rational_time(payload["source_out"], "source_out")
                if "source_out" in payload and payload["source_out"] is not None
                else None
            )
            r_in = (
                _parse_rational_time(payload["record_in"], "record_in")
                if "record_in" in payload and payload["record_in"] is not None
                else None
            )
            r_out = (
                _parse_rational_time(payload["record_out"], "record_out")
                if "record_out" in payload and payload["record_out"] is not None
                else None
            )
            rate = _parse_exact_fraction(payload.get("playback_rate", "1/1"), "playback_rate")
            sol = solve_three_point_and_four_point_edit(
                source_in=s_in,
                source_out=s_out,
                record_in=r_in,
                record_out=r_out,
                playback_rate=rate,
            )
            return sol.to_dict()

        if operator == "jl_split":
            left_clip = _parse_editorial_clip(payload.get("left_clip"))
            right_clip = _parse_editorial_clip(payload.get("right_clip"))
            offset = _parse_rational_time(payload.get("audio_cut_offset"), "audio_cut_offset")
            cf_dur = _parse_rational_time(payload.get("crossfade_duration"), "crossfade_duration")
            left_rms = _float_sequence(payload.get("left_rms_samples"), "left_rms_samples")
            right_rms = _float_sequence(payload.get("right_rms_samples"), "right_rms_samples")
            raw_corr = payload.get("correlation_coefficient")
            raw_rho = payload.get("rho")
            if raw_corr is not None and raw_rho is not None:
                raise HTTPException(
                    status_code=400, detail="duplicate_correlation_coefficient_and_rho"
                )
            chosen_corr = raw_rho if raw_rho is not None else raw_corr
            corr_val = (
                None
                if chosen_corr is None
                else _strict_float(chosen_corr, "correlation_coefficient")
            )
            left_wave = (
                None
                if payload.get("left_samples") is None
                else _float_sequence(
                    payload.get("left_samples"), "left_samples", allow_negative=True
                )
            )
            right_wave = (
                None
                if payload.get("right_samples") is None
                else _float_sequence(
                    payload.get("right_samples"), "right_samples", allow_negative=True
                )
            )
            jl_res = apply_jl_split_edit(
                left_clip=left_clip,
                right_clip=right_clip,
                audio_cut_offset=offset,
                crossfade_duration=cf_dur,
                left_rms_samples=left_rms,
                right_rms_samples=right_rms,
                correlation_coefficient=corr_val,
                left_samples=left_wave,
                right_samples=right_wave,
            )
            return jl_res.to_dict()

        raw_clips = payload.get("clips")
        if not isinstance(raw_clips, Sequence) or isinstance(raw_clips, (str, bytes)):
            raise HTTPException(status_code=400, detail="invalid_clips")
        clips = [_parse_editorial_clip(c) for c in raw_clips]

        if operator == "ripple":
            target_id = _non_empty_str(payload.get("target_clip_id"), "target_clip_id")
            edge_str = _non_empty_str(payload.get("edge"), "edge")
            try:
                edge = TrimEdge(edge_str)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="invalid_trim_edge") from exc
            delta = _parse_rational_time(payload.get("delta"), "delta")
            return ripple_trim(clips, target_id, edge, delta).to_dict()

        if operator == "roll":
            left_id = _non_empty_str(payload.get("left_clip_id"), "left_clip_id")
            right_id = _non_empty_str(payload.get("right_clip_id"), "right_clip_id")
            delta = _parse_rational_time(payload.get("delta"), "delta")
            return roll_trim(clips, left_id, right_id, delta).to_dict()

        if operator == "slip":
            target_id = _non_empty_str(payload.get("target_clip_id"), "target_clip_id")
            src_delta = _parse_rational_time(payload.get("source_delta"), "source_delta")
            return slip_trim(clips, target_id, src_delta).to_dict()

        if operator == "slide":
            prev_id = _non_empty_str(payload.get("prev_clip_id"), "prev_clip_id")
            target_id = _non_empty_str(payload.get("target_clip_id"), "target_clip_id")
            next_id = _non_empty_str(payload.get("next_clip_id"), "next_clip_id")
            tl_delta = _parse_rational_time(payload.get("timeline_delta"), "timeline_delta")
            return slide_trim(clips, prev_id, target_id, next_id, tl_delta).to_dict()

        raise HTTPException(status_code=400, detail=f"unsupported_operator:{operator}")
    except (EditorialTrimError, TypeError, ValueError) as exc:
        log_api_failure("TRIM_ERROR", exc)
        raise HTTPException(status_code=400, detail=safe_detail("TRIM_ERROR")) from exc


@router.post("/editorial/allen-closure", dependencies=[Depends(require_studio_caller)])
async def editorial_allen_closure(
    request: Request,
    payload: dict[str, object] = _JSON_BODY,
) -> dict[str, object]:
    """Run ``AllenConstraintNetwork`` O(n^3) path-consistency closure & topology audit."""
    enforce_project_allowlist(request, payload)
    return await asyncio.to_thread(_allen_closure_sync, payload)


@router.post("/editorial/trim", dependencies=[Depends(require_studio_caller)])
async def editorial_trim(
    request: Request,
    payload: dict[str, object] = _JSON_BODY,
) -> dict[str, object]:
    """Execute exact rational NLE trim calculus (`ripple`, `roll`, `slip`, `slide`, etc.)."""
    enforce_project_allowlist(request, payload)
    return await asyncio.to_thread(_editorial_trim_sync, payload)
