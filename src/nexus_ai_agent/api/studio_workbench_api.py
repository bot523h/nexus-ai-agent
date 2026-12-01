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

import asyncio
import os
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException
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
    #: Ordered effect stack: application order is semantics, not a set.
    effects: list[Any] = Field(default_factory=list)
    #: Optional real media file for this clip (decoded exactly or refused).
    source_path: str | None = None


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
    adjustment_values: dict[str, float] = Field(default_factory=dict)
    baseline_intervention: dict[str, float] | None = None
    threshold: float = 0.0


WORKBENCH_ROLE_HEADER = "X-Studio-Caller-Role"


def _parse_rational(text: str) -> Fraction:
    value = Fraction(text)
    return value


def _configured_project_ids() -> frozenset[str]:
    """Projects this deployment exposes (empty means "no allowlist configured").

    The authority is :func:`nexus_ai_agent.api.studio_web.configured_projects`,
    which validates every id against the Studio project-id pattern.  It is
    imported *inside* the function so this module keeps its lazy-import
    contract, and a minimal-dependency process (the mutation harnesses) that
    cannot import the Studio app falls back to the same ``NEXUS_STUDIO_PROJECT_IDS``
    variable the authority reads.
    """
    try:
        from nexus_ai_agent.api.studio_web import configured_projects
    except Exception:  # noqa: BLE001 - the fallback reads the same source of truth
        raw = os.environ.get("NEXUS_STUDIO_PROJECT_IDS", "")
        return frozenset(part.strip() for part in raw.split(",") if part.strip())
    return frozenset(configured_projects())


def _enforce_project_scope(project_id: str) -> None:
    """403 before touching SQLite or the CAS when the project is not exposed."""
    allowed = _configured_project_ids()
    if allowed and project_id not in allowed:
        raise HTTPException(status_code=403, detail=f"project {project_id!r} is not exposed")


def _enforce_role_binding(declared_role: str, caller_role: str | None) -> str:
    """Refuse a request that tries to escalate above the caller's own role.

    The body's ``actor_role`` is a *claim*; when the deployment binds the caller
    to a role (header or session principal) the claim must equal it.  Without
    this, ``X-Studio-Caller-Role: viewer`` plus ``"actor_role": "studio_admin"``
    would let any authenticated viewer seal a passport as an administrator.
    """
    if caller_role is None:
        return declared_role
    bound = caller_role.strip().lower()
    if not bound:
        return declared_role
    if declared_role.strip().lower() != bound:
        raise HTTPException(
            status_code=403,
            detail=(f"caller is bound to role {bound!r}; the request claims {declared_role!r}"),
        )
    return bound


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
                effects=tuple(spec.effects),
                source_path=spec.source_path,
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


@router.get("/diagnose/computation", dependencies=[Depends(require_studio_caller)])
async def workbench_computation_diagnostic() -> dict[str, Any]:
    """Prove every scientific engine *answers*, not merely imports (Invariant 8).

    ``/status`` proves importability; this endpoint runs one deterministic
    computation per engine and reports the digest of the value it produced, so
    a bridge that returns a hard-coded string is visibly different from one that
    evaluated the engine.
    """
    from nexus_ai_agent.creative.studio_workbench.scientific_engine_bridge import (
        ScientificEngineBridge,
    )

    report = await asyncio.to_thread(ScientificEngineBridge().execute_diagnostic_probe)
    return {
        "status": "ok" if report.all_available else "degraded",
        "engines": [
            {
                "module": probe.module,
                "available": probe.available,
                "detail": probe.detail,
                "measurement_sha256": probe.measurement_sha256,
            }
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
async def execute_vertical_slice(
    body: VerticalSliceRequest,
    caller_role: str | None = Header(default=None, alias=WORKBENCH_ROLE_HEADER),
) -> dict[str, Any]:
    """Execute the durable Project -> ... -> Decision vertical slice.

    Status mapping is part of the contract: a project outside the deployment's
    allowlist is ``403`` (before SQLite or the CAS is touched), a role claim that
    exceeds the caller's bound role is ``403``, a replay of an
    ``idempotency_key`` with a *different* timeline manifest is ``409``, the same
    request still executing is ``409``, an actor that may not seal is ``403``, a
    corrupted content-addressed artifact is ``422``, an oversized request is
    ``422``, and a missing production signing key is ``503``.
    """
    from nexus_ai_agent.creative.studio_workbench.workbench_orchestrator import (
        Actor,
        ArtifactIntegrityError,
        IdempotencyConflictError,
        IdempotencyInFlightError,
        MediaDecodeError,
        SealRejectedError,
        WorkbenchConfigurationError,
        WorkbenchOrchestrator,
        WorkbenchValidationError,
    )

    _enforce_project_scope(body.project_id)
    role = _enforce_role_binding(body.actor_role, caller_role)
    timeline = _build_timeline(body.clips)
    ledger = _workbench_ledger_path()
    actor = Actor(body.actor_id, role=role)

    def _run() -> Any:
        # Synchronous, blocking work: the event loop must not carry it.
        orchestrator = WorkbenchOrchestrator(
            ledger,
            cas_dir=_workbench_cas_dir(ledger),
        )
        try:
            return orchestrator.execute_vertical_slice(
                project_id=body.project_id,
                plan=body.plan,
                clips=timeline.clips,
                idempotency_key=body.idempotency_key,
                actor=actor,
            )
        finally:
            orchestrator.close()

    try:
        report = await asyncio.to_thread(_run)
    except IdempotencyConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except IdempotencyInFlightError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SealRejectedError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (ArtifactIntegrityError, WorkbenchValidationError, MediaDecodeError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except WorkbenchConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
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
    result = await asyncio.to_thread(
        engine.infer_counterfactual,
        evidence=dict(body.evidence),
        intervention=dict(body.intervention),
        outcome=body.outcome,
        n_samples=body.n_samples,
        adjustment_set=set(body.adjustment_set) if body.adjustment_set is not None else None,
        adjustment_values=dict(body.adjustment_values),
        baseline_intervention=(
            dict(body.baseline_intervention) if body.baseline_intervention is not None else None
        ),
        threshold=body.threshold,
    )
    return {
        "verdict": result.verdict.value,
        "mu_y": result.mu_y,
        "sigma2_y": result.sigma2_y,
        "pns_lower": result.pns_lower,
        "pns_upper": result.pns_upper,
        "p_active": result.p_active,
        "p_baseline": result.p_baseline,
        "mu_y_baseline": result.mu_y_baseline,
        "sigma2_y_baseline": result.sigma2_y_baseline,
        "reason": result.reason,
    }
