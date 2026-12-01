"""Studio Workbench v2 HTTP API (Wave 6).

Four endpoints over the Stage 5 vertical slice:

* ``GET /api/studio/v2/workbench/status``
* ``POST /api/studio/v2/workbench/compile-timeline``
* ``POST /api/studio/v2/workbench/execute-vertical-slice``
* ``POST /api/studio/v2/workbench/causal-counterfactual``

LAZY-IMPORT SAFETY: this module imports *nothing* from
``creative.studio_workbench`` or ``memory.counterfactual_engine`` at module
scope.  Every heavy import lives inside a route function, so
minimal-dependency CI jobs (``hardening-mutations``,
``queue-ownership-mutations``) never fail during test collection.  An AST
guard test pins this contract.  All endpoints enforce Studio session auth
via :func:`require_studio_caller`.
"""

from __future__ import annotations

import os
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from nexus_ai_agent.api.studio_session import require_studio_caller

router = APIRouter(prefix="/api/studio/v2/workbench", tags=["studio-workbench"])


class ClipSpec(BaseModel):
    """One clip as exact rational strings (``"num/den"`` or ``"num"``)."""

    clip_id: str = Field(min_length=1)
    asset_id: str = Field(min_length=1)
    track_kind: str = "video"
    source_start: str = "0"
    source_duration: str = "1"
    timeline_start: str = "0"
    audio_offset: str = "0"
    fade_in: str = "0"
    fade_out: str = "0"
    crossfade_law: str = "linear_amplitude"
    sha256_digest: str = Field(min_length=64, max_length=64)


class CompileTimelineRequest(BaseModel):
    clips: list[ClipSpec] = Field(default_factory=list)


class VerticalSliceRequest(BaseModel):
    project_id: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1)
    plan: dict[str, Any] = Field(default_factory=dict)
    clips: list[ClipSpec] = Field(default_factory=list)
    #: The sealing actor.  The orchestrator re-checks Law R31 (identity, role,
    #: ACTIVE status) inside the write lock, so a read-only role is refused
    #: with 403 rather than silently sealed.
    actor_id: str = Field(default="studio-session", min_length=1)
    actor_role: str = Field(default="studio_operator", min_length=1)


class CounterfactualRequest(BaseModel):
    nodes: list[str] = Field(min_length=1)
    edges: list[list[str]] = Field(default_factory=list)
    coefficients: dict[str, dict[str, float]] = Field(default_factory=dict)
    noise_variances: dict[str, float] = Field(default_factory=dict)
    evidence: dict[str, float] = Field(default_factory=dict)
    intervention: dict[str, float] = Field(default_factory=dict)
    outcome: str = Field(min_length=1)
    n_samples: int = Field(default=100, ge=0)
    adjustment_set: list[str] | None = None


def _parse_rational(text: str) -> Fraction:
    value = Fraction(text)
    return value


def _workbench_ledger_path() -> str:
    """The durable ledger the HTTP surface shares between requests.

    A per-request ``:memory:`` ledger cannot replay (or refuse) an
    ``idempotency_key``, so the route uses one process/deployment-wide path:
    ``NEXUS_WORKBENCH_LEDGER`` when configured, otherwise a stable temp path.
    """
    configured = os.environ.get("NEXUS_WORKBENCH_LEDGER")
    if configured:
        return configured
    return str(Path(tempfile.gettempdir()) / "nexus-workbench" / "ledger.db")


def _workbench_cas_dir(ledger: str) -> str:
    configured = os.environ.get("NEXUS_WORKBENCH_CAS")
    if configured:
        return configured
    base = (
        Path(tempfile.gettempdir()) / "nexus-workbench"
        if ledger == ":memory:"
        else Path(ledger).parent
    )
    return str(base / "cas")


def _build_timeline(clips: list[ClipSpec]) -> Any:
    from nexus_ai_agent.creative.studio_workbench.timeline_calculus import (
        CrossfadeLaw,
        RationalTime,
        RationalTimeline,
        RationalTimeSpan,
        TimelineClip,
        TrackKind,
    )

    built = []
    for spec in clips:
        built.append(
            TimelineClip(
                clip_id=spec.clip_id,
                asset_id=spec.asset_id,
                track_kind=TrackKind(spec.track_kind),
                source_span=RationalTimeSpan(
                    RationalTime(_parse_rational(spec.source_start), Fraction(1)),
                    RationalTime(_parse_rational(spec.source_duration), Fraction(1)),
                ),
                timeline_start=RationalTime(_parse_rational(spec.timeline_start), Fraction(1)),
                audio_offset_j_l=RationalTime(_parse_rational(spec.audio_offset), Fraction(1)),
                fade_in=RationalTime(_parse_rational(spec.fade_in), Fraction(1)),
                fade_out=RationalTime(_parse_rational(spec.fade_out), Fraction(1)),
                crossfade_law=CrossfadeLaw(spec.crossfade_law),
                sha256_digest=spec.sha256_digest,
            )
        )
    return RationalTimeline(tuple(built))


@router.get("/status", dependencies=[Depends(require_studio_caller)])
async def workbench_status() -> dict[str, Any]:
    """Report workbench module availability (lazy probes, fail-closed)."""
    from nexus_ai_agent.creative.studio_workbench.scientific_engine_bridge import (
        ScientificEngineBridge,
    )

    report = ScientificEngineBridge().diagnose()
    return {
        "status": "ok",
        "engines": [
            {"module": probe.module, "available": probe.available, "detail": probe.detail}
            for probe in report.probes
        ],
        "all_available": report.all_available,
    }


@router.post("/compile-timeline", dependencies=[Depends(require_studio_caller)])
async def compile_timeline(body: CompileTimelineRequest) -> dict[str, Any]:
    """Compile clips into a RationalTimeline and verify its invariants."""
    timeline = _build_timeline(body.clips)
    verification = timeline.verify_timeline_invariants()
    return {
        "clip_count": len(timeline.clips),
        "digest": verification.digest,
        "is_valid": verification.is_valid,
        "total_duration": str(verification.total_duration.seconds),
        "errors": list(verification.errors),
    }


@router.post("/execute-vertical-slice", dependencies=[Depends(require_studio_caller)])
async def execute_vertical_slice(body: VerticalSliceRequest) -> dict[str, Any]:
    """Execute the durable Project -> ... -> Decision vertical slice.

    Status mapping is part of the contract: a replay of an ``idempotency_key``
    with a *different* timeline manifest is ``409 Conflict`` (fail-closed, never
    a stale report), an actor that may not seal is ``403``, and a corrupted
    content-addressed artifact is ``422``.
    """
    from nexus_ai_agent.creative.studio_workbench.workbench_orchestrator import (
        Actor,
        ArtifactIntegrityError,
        IdempotencyConflictError,
        SealRejectedError,
        WorkbenchOrchestrator,
    )

    timeline = _build_timeline(body.clips)
    ledger = _workbench_ledger_path()
    orchestrator = WorkbenchOrchestrator(ledger, cas_dir=_workbench_cas_dir(ledger))
    try:
        report = orchestrator.execute_vertical_slice(
            project_id=body.project_id,
            plan=body.plan,
            clips=timeline.clips,
            idempotency_key=body.idempotency_key,
            actor=Actor(body.actor_id, role=body.actor_role),
        )
    except IdempotencyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SealRejectedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ArtifactIntegrityError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        orchestrator.close()
    return {
        "project_id": report.project_id,
        "decision": report.decision,
        "is_valid": report.is_valid,
        "revision_pin": report.revision_pin,
        "timeline_digest": report.timeline_digest,
        "timeline_manifest_sha256": report.timeline_manifest_sha256,
        "rendered_artifact_sha256": report.rendered_artifact_sha256,
        "rendered_byte_size": report.rendered_byte_size,
        "idempotent_replay": report.idempotent_replay,
        "render_verification": report.render_verification.to_payload(),
        "passport": {
            "passport_id": report.passport.passport_id,
            "prev_passport_sha256": report.passport.prev_passport_sha256,
            "merkle_root_sha256": report.passport.merkle_root_sha256,
            "hmac_sha256_signature": report.passport.hmac_sha256_signature,
        },
        "steps": list(report.steps),
    }


@router.post("/causal-counterfactual", dependencies=[Depends(require_studio_caller)])
async def causal_counterfactual(body: CounterfactualRequest) -> dict[str, Any]:
    """Run Pearl 3-step counterfactual inference over a linear-Gaussian SCM."""
    from nexus_ai_agent.memory.causal_graph import CausalDAG
    from nexus_ai_agent.memory.counterfactual_engine import CounterfactualEngine, LinearGaussianSCM

    dag = CausalDAG(tuple(body.nodes), tuple((edge[0], edge[1]) for edge in body.edges))
    scm = LinearGaussianSCM(
        nodes=tuple(body.nodes),
        coefficients={node: dict(coeffs) for node, coeffs in body.coefficients.items()},
        noise_variances=dict(body.noise_variances),
        topological_order=dag.topological_order(),
    )
    engine = CounterfactualEngine(scm, dag)
    result = engine.infer_counterfactual(
        evidence=dict(body.evidence),
        intervention=dict(body.intervention),
        outcome=body.outcome,
        n_samples=body.n_samples,
        adjustment_set=set(body.adjustment_set) if body.adjustment_set is not None else None,
    )
    return {
        "verdict": result.verdict.value,
        "mu_y": result.mu_y,
        "sigma2_y": result.sigma2_y,
        "pns_lower": result.pns_lower,
        "pns_upper": result.pns_upper,
        "reason": result.reason,
    }
