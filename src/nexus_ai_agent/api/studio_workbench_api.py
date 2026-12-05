"""Studio Workbench v2 HTTP API (Wave 6).

Four endpoints over the Stage 5 vertical slice:

* ``GET /api/studio/v2/workbench/status``
* ``POST /api/studio/v2/workbench/compile-timeline``
* ``POST /api/studio/v2/workbench/execute-vertical-slice``
* ``POST /api/studio/v2/workbench/causal-counterfactual``

ROLE AUTHORITY: the caller's role is server-bound (operator-only by default).
Elevation exists only when a deployment provisions a dedicated gateway key —
see :mod:`nexus_ai_agent.api.studio_role_gateway` for the trust model.

LAZY-IMPORT SAFETY: this module imports *nothing* from
``creative.studio_workbench`` or ``memory.counterfactual_engine`` at module
scope.  Every heavy import lives inside a route function, so
minimal-dependency CI jobs (``hardening-mutations``,
``queue-ownership-mutations``) never fail during test collection.  An AST
guard test pins this contract.  All endpoints enforce Studio session auth
via :func:`require_studio_caller`.

RESPONSE ORDER: on every body-bearing POST route the shared-credential check
runs *before* the request body is read or parsed — 401 first, then 400/422,
then 403 (a 503 misconfiguration answer also comes after 401).  FastAPI would
otherwise parse the JSON body before solving dependencies; the
:class:`_AuthFirstRoute` wrapper below closes that ordering gap.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from nexus_ai_agent.api.auth_first import AuthFirstRoute, authenticate_studio_caller
from nexus_ai_agent.api.studio_role_gateway import (
    ROLE_ALIASES,
    STUDIO_ROLES,
    GatewayActorNotActiveError,
    GatewayActorNotFoundError,
    GatewayActorRoleMismatchError,
    GatewayConfigurationError,
    authorize_role_elevation,
    verify_actor_authority,
)
from nexus_ai_agent.api.studio_session import require_studio_caller

#: Full paths of this router's body-bearing POST routes.  FastAPI reads and
#: JSON-parses a request body inside the route handler — *before* it solves
#: ``Depends(...)`` — so a credential check that lives only in the dependency
#: answers an unauthenticated caller's syntactically invalid JSON with
#: ``422 json_invalid`` instead of the ``401`` that must come first.  These
#: are exactly the paths that get the auth-first wrapper; the anchor test
#: ``test_every_body_bearing_post_route_is_wired_auth_first`` pins the set to
#: every body-bearing POST route of the router, so a fourth route cannot be
#: added outside the mechanism unnoticed.
_AUTH_FIRST_PATHS: frozenset[str] = frozenset(
    {
        "/api/studio/v2/workbench/compile-timeline",
        "/api/studio/v2/workbench/execute-vertical-slice",
        "/api/studio/v2/workbench/causal-counterfactual",
    }
)


class _AuthFirstRoute(AuthFirstRoute):
    """``APIRoute`` that authenticates *before* the request body is touched.

    A thin, path-scoped specialisation of the shared
    :class:`nexus_ai_agent.api.auth_first.AuthFirstRoute`: one mechanism for the
    whole API, with the Workbench keeping its explicit path set so a fourth
    route cannot silently join it.

    ``get_route_handler`` wraps the shipped handler of every path in
    :data:`_AUTH_FIRST_PATHS` so the shared Studio credential is checked ahead
    of any body read or parse.  The wrapper

    * calls the existing :func:`require_studio_caller` with the ``Request`` —
      the very function the route dependencies use, so there is one
      implementation of the rule, the comparison stays constant-time
      (``hmac.compare_digest``) and the 401 status, headers and body are
      identical to the dependency's;
    * is side-effect free: it does not resolve the caller identity, does not
      open the gateway nonce store and does not read ``request.body()`` — a
      rejected request burns no nonce and touches no SQLite;
    * keeps the dependency-based check in place (defence in depth): with valid
      credentials the behaviour is unchanged, and the OpenAPI schema is
      untouched.

    Paths outside the set (the router's two GET routes) return the unwrapped
    handler: they carry no body, so the ordering hazard cannot occur there.
    """

    authenticate = staticmethod(authenticate_studio_caller)

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = APIRoute.get_route_handler(self)
        if self.path not in _AUTH_FIRST_PATHS:
            return original

        async def _auth_first(request: Request) -> Response:
            authenticate_studio_caller(request)
            return await original(request)

        return _auth_first


router = APIRouter(
    prefix="/api/studio/v2/workbench",
    tags=["studio-workbench"],
    route_class=_AuthFirstRoute,
)


class ClipSpec(BaseModel):
    """One clip as exact rational strings (``"num/den"`` or ``"num"``)."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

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
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    clips: list[ClipSpec] = Field(default_factory=list)


class VerticalSliceRequest(BaseModel):
    """The slice to execute — and deliberately *not* who is executing it.

    The sealing identity used to be two body fields (``actor_id``,
    ``actor_role``).  A request cannot name the principal it is made by: the
    actor comes from the verified gateway assertion, or from the deployment's
    server-bound identity when there is none.  ``extra="forbid"`` turns a stale
    client that still sends those fields into a ``422`` instead of a silent
    reinterpretation, and ``frozen=True`` keeps the parsed request from being
    edited between the authority check and the seal.
    """

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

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
    adjustment_values: dict[str, float] = Field(default_factory=dict)
    baseline_intervention: dict[str, float] | None = None
    threshold: float = 0.0


WORKBENCH_ROLE_HEADER = "X-Studio-Caller-Role"
WORKBENCH_ROLE_SIGNATURE_HEADER = "X-Studio-Role-Signature"

#: Canonical Studio roles, lowest privilege first.  The scale is owned by
#: :mod:`nexus_ai_agent.api.studio_role_gateway` so the elevation gateway and
#: this surface can never disagree about which roles exist; a client cannot
#: introduce one either way.
_STUDIO_ROLES: tuple[str, ...] = STUDIO_ROLES
_ROLE_ALIASES: dict[str, str] = ROLE_ALIASES
#: Roles allowed to publish (seal) a passport (Law R31).
_SEALING_ROLES: frozenset[str] = frozenset({"studio_operator", "studio_admin"})
#: Role the shared dashboard token is bound to unless the deployment says
#: otherwise.  The *server* owns this value; no header can raise it.
DEFAULT_CALLER_ROLE = "studio_operator"
#: Environment variable naming the principal the shared Studio credential acts
#: as, and the identity used when no gateway assertion is presented.
WORKBENCH_ACTOR_ENV = "NEXUS_STUDIO_CALLER_ACTOR_ID"
DEFAULT_CALLER_ACTOR_ID = "studio-session"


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


def _project_allowlist_required() -> bool:
    """Whether an *empty* project allowlist is a configuration error (P0-2).

    An empty allowlist used to mean "expose everything", which turns a missing
    environment variable into an open door.  A production deployment — or one
    that sets ``NEXUS_STUDIO_REQUIRE_PROJECT_ALLOWLIST=1`` — must say which
    projects it exposes, so an empty list is refused instead of trusted.
    """
    declared = os.environ.get("NEXUS_STUDIO_REQUIRE_PROJECT_ALLOWLIST", "").strip().lower()
    if declared in {"1", "true", "yes", "on"}:
        return True
    if declared in {"0", "false", "no", "off"}:
        return False
    return os.environ.get("NEXUS_ENV", "").strip().lower() == "production"


def _enforce_project_scope(project_id: str, *, require_allowlist: bool | None = None) -> None:
    """403/503 before touching SQLite or the CAS when the project is not exposed.

    Fail-closed: a deployment that requires an allowlist but has not configured
    one answers ``503`` ("not configured") rather than serving every project id.
    """
    allowed = _configured_project_ids()
    if not allowed:
        required = _project_allowlist_required() if require_allowlist is None else require_allowlist
        if required:
            raise HTTPException(
                status_code=503,
                detail="Studio project allowlist is not configured",
            )
        return
    if project_id not in allowed:
        raise HTTPException(status_code=403, detail=f"project {project_id!r} is not exposed")


def _canonical_role(role: str) -> str:
    """Map a role spelling onto the canonical scale, or refuse it (403)."""
    if not isinstance(role, str) or not role.strip():
        raise HTTPException(status_code=403, detail="a Studio role claim must not be empty")
    canonical = _ROLE_ALIASES.get(role.strip().lower())
    if canonical is None:
        raise HTTPException(status_code=403, detail=f"unknown Studio role {role!r}")
    return canonical


def _bound_role_for(actor_id: str) -> str:
    """The role the *server* grants this principal (never a request header).

    ``NEXUS_STUDIO_ACTOR_ROLES_JSON`` maps ``actor_id -> role`` for deployments
    that issue per-actor credentials; every other caller is bound to
    ``NEXUS_STUDIO_CALLER_ROLE`` (default ``studio_operator`` for the shared
    dashboard token).
    """
    raw = os.environ.get("NEXUS_STUDIO_ACTOR_ROLES_JSON", "").strip()
    if raw:
        try:
            mapping = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise HTTPException(
                status_code=503,
                detail="NEXUS_STUDIO_ACTOR_ROLES_JSON is not valid JSON",
            ) from exc
        if not isinstance(mapping, dict):
            raise HTTPException(
                status_code=503,
                detail="NEXUS_STUDIO_ACTOR_ROLES_JSON must be a JSON object",
            )
        if actor_id in mapping:
            return _canonical_role(str(mapping[actor_id]))
    return _canonical_role(os.environ.get("NEXUS_STUDIO_CALLER_ROLE", DEFAULT_CALLER_ROLE))


@dataclass(frozen=True)
class CallerIdentity:
    """Who the server says is acting on this request, and under which role."""

    actor_id: str
    role: str
    elevated: bool


def _bound_actor_id() -> str:
    """The identity the deployment binds to its shared Studio credential.

    ``require_studio_caller`` authenticates *a* Studio client, not a person: the
    bearer token and the session cookie are both shared credentials.  So an
    unelevated request acts as the one principal the deployment names here —
    never as whatever actor a request body claims to be.
    """
    configured = os.environ.get(WORKBENCH_ACTOR_ENV, "").strip()
    return configured or DEFAULT_CALLER_ACTOR_ID


def resolve_caller_identity(
    *,
    header_role: str | None = None,
    role_signature: str | None = None,
    expected_actor_id: str | None = None,
    now_ns: int | None = None,
    gateway_store_path: str | None = None,
) -> CallerIdentity:
    """Derive actor + role from the server and the gateway — never from the body.

    This is the single actor/role binding mechanism of the Studio surface.
    Three inputs, in strict order of authority:

    1. a verified ``X-Studio-Role-Signature``, which carries both the actor and
       the role and is the only way either can be raised;
    2. the server-bound identity (``NEXUS_STUDIO_CALLER_ACTOR_ID``) and its
       server-bound role (``NEXUS_STUDIO_ACTOR_ROLES_JSON`` /
       ``NEXUS_STUDIO_CALLER_ROLE``);
    3. the unsigned ``X-Studio-Caller-Role`` header, which may only *restate*
       what 1 or 2 already established.

    ``expected_actor_id`` is for callers that have already established an
    identity another way: the assertion must then be issued for that actor.  The
    HTTP path passes nothing, because there the assertion *is* the identity.
    """
    actor = _bound_actor_id() if expected_actor_id is None else expected_actor_id
    bound = _bound_role_for(actor)
    header_claim = _canonical_role(header_role) if header_role and header_role.strip() else None
    try:
        grant = authorize_role_elevation(
            role_signature,
            actor_id=expected_actor_id,
            now_ns=now_ns,
            store_path=gateway_store_path,
        )
    except GatewayConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if grant is None:
        requested = bound if header_claim is None else header_claim
        if requested != bound:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"caller header role {header_claim!r} is neither the server-bound "
                    f"role {bound!r} nor signed by the deployment gateway"
                ),
            )
        return CallerIdentity(actor_id=actor, role=bound, elevated=False)
    granted = _canonical_role(grant.role)
    if header_claim is not None and header_claim != granted:
        raise HTTPException(
            status_code=403,
            detail=f"the gateway assertion grants {granted!r}; the request claims {header_claim!r}",
        )
    return CallerIdentity(actor_id=grant.actor_id, role=granted, elevated=True)


def _resolve_authoritative_role(
    actor_id: str,
    declared_role: str,
    header_role: str | None = None,
    role_signature: str | None = None,
    *,
    now_ns: int | None = None,
    gateway_store_path: str | None = None,
) -> str:
    """Derive the caller's role from the *server*, not from the request (P0-1).

    ``X-Studio-Caller-Role`` is an unsigned client header, so on its own it can
    never raise a caller above the role the deployment grants that principal.
    The default posture is **operator-only**: roles come from
    ``NEXUS_STUDIO_CALLER_ROLE`` / ``NEXUS_STUDIO_ACTOR_ROLES_JSON`` and nothing
    else, so with no gateway key configured an ``X-Studio-Role-Signature`` is
    ignored and elevation is impossible.

    A deployment that genuinely needs elevation provisions a *separate*
    ``NEXUS_STUDIO_GATEWAY_ROLE_KEY``, held by one trusted gateway and provably
    different from the Studio token (see
    :mod:`nexus_ai_agent.api.studio_role_gateway`); the gateway then issues a
    short-lived, single-use, audience-bound assertion that elevates exactly one
    request.  The earlier scheme — an HMAC over ``f"{actor_id}:{role}"`` keyed by
    the shared dashboard token — is gone: it let every holder of that token sign
    any role, so the boundary it drew was fictional.

    This entry point is for a caller that *already knows* which actor it is
    (the certification work does); the assertion must then be issued for that
    same actor.  It resolves through :func:`resolve_caller_identity`, so there
    is one implementation of the rule and not two.
    """
    identity = resolve_caller_identity(
        header_role=header_role,
        role_signature=role_signature,
        expected_actor_id=actor_id,
        now_ns=now_ns,
        gateway_store_path=gateway_store_path,
    )
    claim = _canonical_role(declared_role)
    if claim != identity.role:
        raise HTTPException(
            status_code=403,
            detail=f"caller is bound to role {identity.role!r}; the request claims {claim!r}",
        )
    if claim not in _SEALING_ROLES:
        raise HTTPException(status_code=403, detail=f"role {claim!r} may not seal a passport")
    return claim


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
    caller_role_signature: str | None = Header(default=None, alias=WORKBENCH_ROLE_SIGNATURE_HEADER),
) -> dict[str, Any]:
    """Execute the durable Project -> ... -> Decision vertical slice.

    Status mapping is part of the contract: a project outside the deployment's
    allowlist is ``403`` (before SQLite or the CAS is touched), a role claim that
    exceeds the caller's bound role is ``403``, a replay of an
    ``idempotency_key`` with a *different* timeline manifest is ``409``, the same
    request still executing is ``409``, an actor that may not seal is ``403``, a
    corrupted content-addressed artifact is ``422``, an oversized request is
    ``422``, and a missing production signing key is ``503``.

    Role elevation follows the same order (401 -> 400/422 -> 403): a malformed
    ``X-Studio-Role-Signature`` is ``400``, an assertion this server cannot
    process (wrong audience, expired, future-dated, window over five minutes) is
    ``422``, an assertion that does not grant what the request claims is
    ``403``, and a gateway key that is missing its own identity — too short, too
    uniform, or equal to another configured secret — is ``503``.  With no
    ``NEXUS_STUDIO_GATEWAY_ROLE_KEY`` configured the header is ignored entirely
    and no request can be elevated.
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
    # Identity and role are derived from the server and the gateway, never from
    # the request body, and the resolution touches SQLite — so it runs in a
    # worker thread: a competing writer holding the gateway lock must not stall
    # every other request this worker is serving.
    identity = await asyncio.to_thread(
        resolve_caller_identity,
        header_role=caller_role,
        role_signature=caller_role_signature,
    )
    if identity.role not in _SEALING_ROLES:
        raise HTTPException(
            status_code=403, detail=f"role {identity.role!r} may not seal a passport"
        )
    timeline = _build_timeline(body.clips)
    ledger = _workbench_ledger_path()
    actor = Actor(identity.actor_id, role=identity.role)

    def _run() -> Any:
        # Synchronous, blocking work: the event loop must not carry it.
        if identity.elevated:
            # The grant was proven when the nonce was spent, which is not when
            # the passport gets sealed.  Ask the directory once more, as late as
            # possible, so a revocation that lands in between still wins.
            verify_actor_authority(identity.actor_id, identity.role)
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
    except (GatewayActorNotActiveError, GatewayActorRoleMismatchError) as exc:
        # The grant was withdrawn between the gateway transaction and the seal:
        # authorization had already succeeded, so this is a refusal (403), and
        # nothing was written.
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except GatewayActorNotFoundError as exc:
        # The directory row itself vanished mid-flight: 404, after authz.
        raise HTTPException(status_code=404, detail=str(exc)) from exc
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
    except PermissionError as exc:
        # A source_path outside the configured asset roots is a refusal, not a
        # validation nit: the caller asked to read a file it may not read.
        raise HTTPException(status_code=403, detail=str(exc)) from exc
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
