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

from fractions import Fraction
from typing import Any

from fastapi import APIRouter, Depends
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
    """Execute the durable Project -> ... -> Decision vertical slice."""
    from nexus_ai_agent.creative.studio_workbench.workbench_orchestrator import (
        WorkbenchOrchestrator,
    )

    timeline = _build_timeline(body.clips)
    orchestrator = WorkbenchOrchestrator(":memory:")
    try:
        report = orchestrator.execute_vertical_slice(
            project_id=body.project_id,
            plan=body.plan,
            clips=timeline.clips,
            idempotency_key=body.idempotency_key,
        )
    finally:
        orchestrator.close()
    return {
        "project_id": report.project_id,
        "decision": report.decision,
        "is_valid": report.is_valid,
        "revision_pin": report.revision_pin,
        "timeline_digest": report.timeline_digest,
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
