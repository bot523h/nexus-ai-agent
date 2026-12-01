"""Studio HTTP Surface for Wave 8 L4 Canary Certification & Allen Editorial Calculus.

Exposes ``/api/v1/studio/l4-certification`` behind the canonical Studio bearer/session
gate (:func:`~nexus_ai_agent.api.studio_session.require_studio_caller`).

Constitutional Invariant 13 (Minimal-Closure CI Lazy-Import Safety):
Heavy verification, proof-engine, and creative interval-algebra modules are imported
lazily inside helper factories / endpoint handlers so importing this module or
``api.studio_web`` in minimal-dependency CI suites incurs zero import-time overhead,
while remaining 100% statically reachable in the AST import graph.
"""

from __future__ import annotations

import math
import os
import tempfile
from collections.abc import Mapping, Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Request

from nexus_ai_agent.api.studio_session import require_studio_caller

router = APIRouter(
    prefix="/api/v1/studio/l4-certification",
    tags=["studio-l4-certification"],
)

ENV_L4_CERT_LEDGER_DB = "NEXUS_L4_CERT_LEDGER_DB_PATH"
_FALLBACK_LEDGER_DIR: str | None = None


def _non_empty_str(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise HTTPException(status_code=400, detail=f"invalid_{field_name}")
    return value.strip()


def _strict_int(value: object, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise HTTPException(status_code=400, detail=f"invalid_{field_name}")
    return value


def _strict_float(value: object, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HTTPException(status_code=400, detail=f"invalid_{field_name}")
    out = float(value)
    if not math.isfinite(out):
        raise HTTPException(status_code=400, detail=f"non_finite_{field_name}")
    return out


def _float_sequence(value: object, field_name: str) -> list[float]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) == 0:
        raise HTTPException(status_code=400, detail=f"invalid_{field_name}")
    out: list[float] = []
    for item in value:
        v = _strict_float(item, field_name)
        if v < 0.0:
            raise HTTPException(status_code=400, detail=f"negative_{field_name}")
        out.append(v)
    return out


def _parse_exact_fraction(raw: object, field_name: str) -> Fraction:
    """Parse an exact rational from int, 'num/den' string, or {'numerator', 'denominator'}.

    Strictly rejects float and bool inputs with HTTP 400 (Constitutional Invariant 5).
    """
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
        raise HTTPException(status_code=400, detail=f"invalid_clip:{exc}") from exc


def _resolve_ledger(request: Request) -> tuple[Any, bool]:
    """Return `(L4CertificationLedgerStore, should_close_after_call)`."""
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorRole,
        ActorStatus,
        L4CertificationLedgerStore,
    )

    injected = getattr(request.app.state, "l4_certification_ledger", None)
    if injected is not None:
        return (injected, False)

    global _FALLBACK_LEDGER_DIR
    env_path = os.environ.get(ENV_L4_CERT_LEDGER_DB, "").strip()
    if env_path:
        db_path = Path(env_path)
    else:
        if _FALLBACK_LEDGER_DIR is None:
            _FALLBACK_LEDGER_DIR = tempfile.mkdtemp(prefix="nexus_studio_l4_ledger_")
        db_path = Path(_FALLBACK_LEDGER_DIR) / "l4_certification_ledger.sqlite3"
    is_new = not db_path.exists()
    store = L4CertificationLedgerStore(db_path)
    if is_new:
        store.upsert_actor(
            "studio-default-certifier",
            role=ActorRole.CERTIFIER,
            status=ActorStatus.ACTIVE,
        )
        store.upsert_actor(
            "studio-default-viewer",
            role=ActorRole.VIEWER,
            status=ActorStatus.ACTIVE,
        )
    return (store, True)


_JSON_BODY: Any = Body(default_factory=dict)


@router.post("/replay-verify", dependencies=[Depends(require_studio_caller)])
async def replay_verify(
    payload: dict[str, object] = _JSON_BODY,
) -> dict[str, object]:
    """Run ``DeterministicReplayOracle`` across ``K`` isolated trials."""
    from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
        DeterministicReplayOracle,
    )

    operation_id = _non_empty_str(payload.get("operation_id"), "operation_id")
    trial_count = _strict_int(payload.get("trial_count", 3), "trial_count")
    if trial_count < 1 or trial_count > 50:
        raise HTTPException(status_code=400, detail="trial_count_out_of_range")
    op_payload = payload.get("operation_payload", {})
    if not isinstance(op_payload, Mapping):
        raise HTTPException(status_code=400, detail="invalid_operation_payload")

    oracle = DeterministicReplayOracle()
    try:
        report = oracle.verify_canonical_operation(
            operation_id=operation_id,
            payload=op_payload,
            trial_count=trial_count,
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"replay_error:{exc}") from exc
    return report.to_dict()


@router.post("/canary-evaluate", dependencies=[Depends(require_studio_caller)])
async def canary_evaluate(
    payload: dict[str, object] = _JSON_BODY,
) -> dict[str, object]:
    """Run ``WaldSPRTCanaryGate`` + ``W_1/KS`` latency shift + ``l4_proof_engine`` check."""
    from nexus_ai_agent.nagar.l4_proof_engine import GATE_ORDER
    from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
        WaldSPRTCanaryGate,
        WaldSPRTConfig,
    )

    operation_id = _non_empty_str(payload.get("operation_id"), "operation_id")
    observations = _strict_int(payload.get("canary_observations"), "canary_observations")
    failures = _strict_int(payload.get("canary_failures"), "canary_failures")
    if observations < 0 or failures < 0 or failures > observations:
        raise HTTPException(status_code=400, detail="invalid_observation_counts")

    baseline_lat = _float_sequence(payload.get("baseline_latencies_ms"), "baseline_latencies_ms")
    canary_lat = _float_sequence(payload.get("canary_latencies_ms"), "canary_latencies_ms")

    p0 = _strict_float(payload.get("p0", 0.001), "p0")
    p1 = _strict_float(payload.get("p1", 0.01), "p1")
    alpha = _strict_float(payload.get("alpha", 0.01), "alpha")
    beta = _strict_float(payload.get("beta", 0.01), "beta")
    min_obs = _strict_int(payload.get("min_observations", 20), "min_observations")
    max_w1_shift = _strict_float(
        payload.get("max_relative_w1_shift", 0.25), "max_relative_w1_shift"
    )

    try:
        sprt_cfg = WaldSPRTConfig(p0=p0, p1=p1, alpha=alpha, beta=beta, min_observations=min_obs)
        gate = WaldSPRTCanaryGate(
            sprt_config=sprt_cfg,
            max_relative_w1_shift=max_w1_shift,
        )
        report = gate.evaluate(
            operation_id=operation_id,
            canary_observations=observations,
            canary_failures=failures,
            baseline_latencies_ms=baseline_lat,
            canary_latencies_ms=canary_lat,
        )
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"canary_config_error:{exc}") from exc

    response = report.to_dict()
    response["l4_gate_order"] = list(GATE_ORDER)
    return response


@router.post("/certify-operation", dependencies=[Depends(require_studio_caller)])
async def certify_operation(
    request: Request,
    payload: dict[str, object] = _JSON_BODY,
) -> dict[str, object]:
    """Execute full L4 certification under ``BEGIN IMMEDIATE`` with ``Law R31`` RBAC.

    Precedence:
    1. 401 unauthenticated (missing bearer/session via ``require_studio_caller``, or
       missing/unknown/inactive actor);
    2. 400 validation error (invalid operation, counts, latencies, or idempotency collision);
    3. 403 unauthorized role (ACTIVE actor lacking ``CERTIFIER`` / ``OWNER`` role).
    """
    from nexus_ai_agent.nagar.l4_golden_certification import CERTIFIED_OPERATIONS
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        InvalidCertificationRequestError,
        UnauthenticatedCertificationActorError,
        UnauthorizedCertificationRoleError,
    )

    raw_actor = payload.get("actor_id") or request.headers.get("x-nexus-actor-id")
    if not isinstance(raw_actor, str) or not raw_actor.strip():
        raise HTTPException(status_code=401, detail="missing_actor_identity")
    actor_id = raw_actor.strip()

    operation_id = _non_empty_str(payload.get("operation_id"), "operation_id")
    trial_count = _strict_int(payload.get("trial_count", 3), "trial_count")
    if trial_count < 1 or trial_count > 50:
        raise HTTPException(status_code=400, detail="trial_count_out_of_range")
    observations = _strict_int(payload.get("canary_observations"), "canary_observations")
    failures = _strict_int(payload.get("canary_failures"), "canary_failures")
    if observations < 0 or failures < 0 or failures > observations:
        raise HTTPException(status_code=400, detail="invalid_observation_counts")

    baseline_lat = _float_sequence(payload.get("baseline_latencies_ms"), "baseline_latencies_ms")
    canary_lat = _float_sequence(payload.get("canary_latencies_ms"), "canary_latencies_ms")
    op_payload = payload.get("operation_payload", {})
    if not isinstance(op_payload, Mapping):
        raise HTTPException(status_code=400, detail="invalid_operation_payload")
    run_golden = payload.get("run_golden_workflow", False)
    if not isinstance(run_golden, bool):
        raise HTTPException(status_code=400, detail="invalid_run_golden_workflow")
    idem_raw = payload.get("idempotency_key")
    if idem_raw is not None and (not isinstance(idem_raw, str) or not idem_raw.strip()):
        raise HTTPException(status_code=400, detail="invalid_idempotency_key")

    store, should_close = _resolve_ledger(request)
    try:
        if (
            operation_id not in store.contract_registry.contracts
            and operation_id not in CERTIFIED_OPERATIONS
        ):
            raise HTTPException(status_code=400, detail="unknown_operation_id")
        try:
            bundle = store.certify_operation(
                actor_id=actor_id,
                operation_id=operation_id,
                payload=op_payload,
                canary_observations=observations,
                canary_failures=failures,
                baseline_latencies_ms=baseline_lat,
                canary_latencies_ms=canary_lat,
                trial_count=trial_count,
                run_golden_workflow=run_golden,
                idempotency_key=idem_raw,
            )
        except UnauthenticatedCertificationActorError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except InvalidCertificationRequestError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except UnauthorizedCertificationRoleError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
    finally:
        if should_close:
            store.close()

    return {
        "bundle": bundle.to_dict(),
        "proof_registry_records": [dict(rec) for rec in bundle.export_proof_registry_records()],
    }


@router.get("/surface-contracts", dependencies=[Depends(require_studio_caller)])
async def list_surface_contracts(request: Request) -> dict[str, object]:
    """List ``UniversalSurfaceContractRegistry`` bindings and L0..L4 tier counts."""
    from nexus_ai_agent.verification.l4_canary_and_replay import (
        UniversalSurfaceContractRegistry,
    )

    injected = getattr(request.app.state, "l4_certification_ledger", None)
    if injected is not None:
        registry = injected.contract_registry
    else:
        registry = UniversalSurfaceContractRegistry.from_runtime_registry()
    summary = dict(registry.summarize_maturity_tiers())
    return {
        "total_runtime_operations": len(registry.contracts),
        "catalog_only_count": len(registry.catalog_only_ids),
        "maturity_tier_summary": summary,
        "contracts": [c.to_dict() for c in registry.contracts.values()],
    }


@router.post("/editorial/allen-closure", dependencies=[Depends(require_studio_caller)])
async def editorial_allen_closure(
    payload: dict[str, object] = _JSON_BODY,
) -> dict[str, object]:
    """Run ``AllenConstraintNetwork`` O(n^3) path-consistency closure & topology audit."""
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
            raise HTTPException(status_code=400, detail=f"invalid_span:{exc}") from exc

    topology = analyze_timeline_topology(clip_intervals)
    return {
        "closure": closure.to_dict(),
        "topology": topology.to_dict(),
    }


@router.post("/editorial/trim", dependencies=[Depends(require_studio_caller)])
async def editorial_trim(
    payload: dict[str, object] = _JSON_BODY,
) -> dict[str, object]:
    """Execute exact rational NLE trim calculus (`ripple`, `roll`, `slip`, `slide`, etc.)."""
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
            jl_res = apply_jl_split_edit(
                left_clip=left_clip,
                right_clip=right_clip,
                audio_cut_offset=offset,
                crossfade_duration=cf_dur,
                left_rms_samples=left_rms,
                right_rms_samples=right_rms,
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
        raise HTTPException(status_code=400, detail=f"trim_error:{exc}") from exc


def install_l4_certification_routes(app: FastAPI) -> None:
    """Mount the L4 canary certification & Allen editorial router on ``app``."""
    app.include_router(router)


__all__ = [
    "ENV_L4_CERT_LEDGER_DB",
    "canary_evaluate",
    "certify_operation",
    "editorial_allen_closure",
    "editorial_trim",
    "install_l4_certification_routes",
    "list_surface_contracts",
    "replay_verify",
    "router",
]
