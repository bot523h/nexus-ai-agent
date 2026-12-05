"""HTTP surface for the real-media vertical slice.

Security order is explicit and tested: **401** (authenticate) -> **503**
(misconfiguration) -> **422** (parse and validate the body) -> **403** (project
allowlist, then the durable actor row).  The body is parsed by hand rather than
by a FastAPI parameter so that ordering cannot drift with framework internals.

The durable engine is imported lazily inside the handlers: a minimal CI job that
only collects the app must not need PyAV, NumPy or SQLite at import time.  Every
blocking engine call runs through :func:`asyncio.to_thread`, so a multi-second
render never stalls the event loop.

**Identity assurance (G1 / ID-1).** These routes authenticate the caller with
the shared dashboard credential, so the actor is a *server* decision, never a
client one:

* the ``actor_id`` is the principal the deployment binds to that credential
  (``NEXUS_STUDIO_CALLER_ACTOR_ID``), resolved by
  :func:`nexus_ai_agent.api.studio_workbench_api.resolve_caller_identity` --
  the single actor/role binding mechanism of the Studio surface;
* the ``media_slice_actors`` row is the single authority for the *role*, which
  the orchestrator re-reads inside ``BEGIN IMMEDIATE`` before the replay lookup
  and again before the seal;
* the request body carries no identity field at all.  ``actor_id``,
  ``actor_role`` and ``principal_id`` are ``extra`` fields and are rejected with
  ``422``;
* the ``X-Studio-Caller-Role`` header is **ignored** on this router.  It is
  neither read as an authority nor as a consistency check, so it can neither
  elevate nor deny.

Every response therefore states ``identity_assurance`` in the body only (never
inside the signed passport): ``SHARED_CREDENTIAL_ASSERTED_ACTOR`` when the
credential is still the shared bearer, and ``GATEWAY_ASSERTED_ACTOR`` when a
signed gateway assertion supplied the actor.

**Authorised input root (G2 / FS-1).** ``NEXUS_MEDIA_INPUT_ROOT`` names the one
directory a slice may read from.  Unset or not a directory is a ``503``
``MEDIA_INPUT_ROOT_NOT_CONFIGURED`` -- checked after the credential and before
the body, so a misconfigured deployment never reaches validation.  A request
that names a path outside the root, a missing path, a symlink (including as a
middle component), a directory or a FIFO all answer the *same* ``422``
``SOURCE_REJECTED``: the surface is not an existence oracle.  The file is opened
once with ``O_NOFOLLOW``, proved regular on that descriptor, and streamed into a
private staging directory; only that copy is decoded, so a swap between the hash
and the decode is impossible (see
:mod:`nexus_ai_agent.creative.real_media_vertical_slice.media_source_staging`).
The passport records the digest of the staged bytes and the path *relative to the
root*, never an absolute server path.
"""

from __future__ import annotations

import asyncio
import functools
import os
import re
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, TypeVar

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, ValidationError

from nexus_ai_agent.api.studio_session import require_studio_caller

__all__ = [
    "IDENTITY_ASSURANCE",
    "IDENTITY_ASSURANCE_GATEWAY",
    "reset_cached_orchestrators",
    "router",
]

router = APIRouter(prefix="/api/v1/studio/real-media-slice", tags=["studio-real-media-slice"])

#: The credential is the shared dashboard bearer: the actor is asserted by it.
IDENTITY_ASSURANCE: Final[str] = "SHARED_CREDENTIAL_ASSERTED_ACTOR"
#: A signed, single-use gateway assertion supplied the actor for this request.
IDENTITY_ASSURANCE_GATEWAY: Final[str] = "GATEWAY_ASSERTED_ACTOR"
_FRACTION_TEXT = re.compile(r"^-?\d+(/\d+)?$")

_ModelT = TypeVar("_ModelT", bound=BaseModel)


class ExecuteBody(BaseModel):
    """A vertical-slice execution request.

    Deliberately carries **no** identity field: ``actor_id``, ``actor_role`` and
    ``principal_id`` are ``extra`` and therefore a ``422`` (G1 / ID-1).
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    project_id: str
    idempotency_key: str
    source_path: str
    source_in: str
    source_out: str
    frame_rate: str
    operations: list[str]
    crossfade_law: str = "cut"
    export_profile: str = "lossless_avi"


class VerifyBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    project_id: str
    idempotency_key: str


class DecisionBody(BaseModel):
    """A revision decision; carries no identity field (G1 / ID-1)."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    project_id: str
    idempotency_key: str
    decision: str
    note: str = ""


_CREATED: list[Any] = []


@functools.lru_cache(maxsize=8)
def _orchestrator_cached(db_path: str, cas_dir: str) -> Any:
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        RealMediaVerticalSliceOrchestrator,
    )

    orchestrator = RealMediaVerticalSliceOrchestrator(db_path=Path(db_path), cas_dir=Path(cas_dir))
    _CREATED.append(orchestrator)
    return orchestrator


def reset_cached_orchestrators() -> None:
    """Close and forget every cached engine (tests and configuration reloads)."""
    for orchestrator in _CREATED:
        orchestrator.close()
    _CREATED.clear()
    _orchestrator_cached.cache_clear()


def _orchestrator() -> Any:
    db_path = os.getenv("NEXUS_MEDIA_SLICE_DB_PATH", "").strip()
    cas_dir = os.getenv("NEXUS_MEDIA_SLICE_CAS_DIR", "").strip()
    if not db_path or not cas_dir:
        raise HTTPException(status_code=503, detail="real-media slice storage is not configured")
    return _orchestrator_cached(db_path, cas_dir)


def _media_input_root() -> str:
    """The configured authorised input root, or a fail-closed ``503``.

    Runs after the credential check and before the body is parsed: a deployment
    that has not named a root must not be able to reach validation at all.
    """
    from nexus_ai_agent.creative.real_media_vertical_slice.media_source_staging import (
        ENV_MEDIA_INPUT_ROOT,
    )

    root = os.getenv(ENV_MEDIA_INPUT_ROOT, "")
    if not root.strip() or not os.path.isdir(os.path.realpath(root)):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "MEDIA_INPUT_ROOT_NOT_CONFIGURED",
                "message": "media input root is not configured",
            },
        )
    return root


def _stage_source(root: str, user_path: str) -> Any:
    """Stage ``user_path`` under ``root``; map every refusal to a fixed code."""
    from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
        DEFAULT_LIMITS,
    )
    from nexus_ai_agent.creative.real_media_vertical_slice.media_source_staging import (
        MediaSourceRejectCode,
        MediaSourceRejectedError,
        stage_media_source,
    )

    try:
        return stage_media_source(root, user_path, max_bytes=DEFAULT_LIMITS.max_file_bytes)
    except MediaSourceRejectedError as exc:
        if exc.code is MediaSourceRejectCode.TOO_LARGE:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "SOURCE_TOO_LARGE",
                    "message": "media source exceeds the byte budget",
                },
            ) from exc
        if exc.code is MediaSourceRejectCode.CHANGED_DURING_READ:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "SOURCE_CHANGED_DURING_READ",
                    "message": "media source changed during the read",
                },
            ) from exc
        if exc.code is MediaSourceRejectCode.ROOT_UNSET:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "MEDIA_INPUT_ROOT_NOT_CONFIGURED",
                    "message": "media input root is not configured",
                },
            ) from exc
        # Outside the root, missing, symlink, directory, FIFO, device: one answer.
        raise HTTPException(
            status_code=422,
            detail={"code": "SOURCE_REJECTED", "message": "media source was rejected"},
        ) from exc


async def _body(request: Request, model: type[_ModelT]) -> _ModelT:
    """Parse strictly, mapping any structural problem to 422."""
    try:
        payload = await request.json()
    except Exception as exc:  # noqa: BLE001 - any parse failure is a 422
        raise HTTPException(status_code=422, detail="request body must be valid JSON") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="request body must be a JSON object")
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors(include_url=False)) from exc


def _fraction(text: str, field: str) -> Fraction:
    if not _FRACTION_TEXT.fullmatch(text):
        raise HTTPException(status_code=422, detail=f"{field} must be an exact 'n' or 'n/d'")
    return Fraction(text)


def _require_project(project_id: str) -> None:
    allowed = {
        item.strip()
        for item in os.getenv("NEXUS_STUDIO_PROJECT_IDS", "").split(",")
        if item.strip()
    }
    if project_id not in allowed:
        raise HTTPException(status_code=403, detail="project is not allowlisted")


async def _caller_actor(request: Request) -> tuple[Any, str]:
    """Bind the caller to a server-side actor and report the assurance truth.

    The only authority is :func:`resolve_caller_identity`, the single actor/role
    binding mechanism of the Studio surface (Invariant 19).  The actor-role
    header is *not* consulted: it is ignored rather than restated, so it cannot
    grant, deny or oracle a role.

    Returns ``(actor, identity_assurance)``.  Raises ``503`` when the gateway is
    half-configured and ``403`` when the assertion is internally inconsistent.
    """
    from nexus_ai_agent.api.studio_workbench_api import (
        CallerIdentity,
        resolve_caller_identity,
    )

    signature = request.headers.get("X-Studio-Role-Signature", "").strip() or None
    identity: CallerIdentity = await asyncio.to_thread(
        resolve_caller_identity, header_role=None, role_signature=signature
    )
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        SliceActor,
    )

    # Only the *principal* crosses the boundary: the media-slice role is read
    # from ``media_slice_actors`` inside the write lock, never from the Studio
    # role scale (a different vocabulary) and never from the request.
    actor = SliceActor(actor_id=identity.actor_id)
    assurance = IDENTITY_ASSURANCE_GATEWAY if identity.elevated else IDENTITY_ASSURANCE
    return actor, assurance


def _http_exception(exc: Exception) -> HTTPException:
    """Translate every engine error to its documented HTTP status."""
    from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
        MediaResourceLimitExceededError,
        MediaSliceConfigurationError,
        MediaSliceError,
    )
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        ActorNotAuthorizedError,
        ActorRoleMismatchError,
        IdempotencyConflictError,
        ProjectNotAllowedError,
        SliceRequestValidationError,
        SliceRevisionDecisionError,
        SliceStateError,
    )

    if isinstance(exc, ActorRoleMismatchError):
        # Fixed code, no durable role echoed back to the caller.
        return HTTPException(
            status_code=403,
            detail={
                "code": "ACTOR_ROLE_MISMATCH",
                "message": "actor role does not match the durable record",
            },
        )
    if isinstance(exc, (ProjectNotAllowedError, ActorNotAuthorizedError)):
        return HTTPException(status_code=403, detail=str(exc))
    if isinstance(exc, (IdempotencyConflictError, SliceStateError, SliceRevisionDecisionError)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, (SliceRequestValidationError, TypeError, ValueError)):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, MediaResourceLimitExceededError):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, MediaSliceConfigurationError):
        return HTTPException(status_code=503, detail=str(exc))
    if isinstance(exc, MediaSliceError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail="real-media slice failed")


@router.get("/operations")
async def operations(request: Request) -> dict[str, object]:
    """List every operation the real-media executor supports."""
    require_studio_caller(request, request.headers.get("authorization"))
    from nexus_ai_agent.creative.real_media_vertical_slice.portrait_scene_omega_executor import (
        AUDIO_OPERATIONS,
        COLOR_OPERATIONS,
        PORTRAIT_OPERATIONS,
        SCENE_OPERATIONS,
        operation_catalog,
    )

    return {
        "operations": operation_catalog(),
        "counts": {
            "portrait": len(PORTRAIT_OPERATIONS),
            "scene": len(SCENE_OPERATIONS),
            "audio": len(AUDIO_OPERATIONS),
            "color": len(COLOR_OPERATIONS),
        },
    }


@router.post("/execute")
async def execute(request: Request) -> dict[str, object]:
    """Render a slice, seal its passport and report real measured quality.

    Order is 401 (authenticate) -> 503 (misconfiguration) -> 422 (body) -> 403
    (project allowlist, then the durable actor row).
    """
    require_studio_caller(request, request.headers.get("authorization"))
    actor, assurance = await _caller_actor(request)
    orchestrator = _orchestrator()
    input_root = _media_input_root()
    body = await _body(request, ExecuteBody)
    _require_project(body.project_id)
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        VerticalSliceRequest,
    )

    staged = await asyncio.to_thread(_stage_source, input_root, body.source_path)
    try:
        slice_request = VerticalSliceRequest(
            project_id=body.project_id,
            idempotency_key=body.idempotency_key,
            # Only the private staged copy is ever decoded (G2 / FS-1).
            source_path=staged.staged_path,
            source_in=_fraction(body.source_in, "source_in"),
            source_out=_fraction(body.source_out, "source_out"),
            frame_rate=_fraction(body.frame_rate, "frame_rate"),
            operations=tuple(body.operations),
            crossfade_law=body.crossfade_law,
            export_profile=body.export_profile,
            source_relative_path=staged.relative_path,
        )
        result = await asyncio.to_thread(orchestrator.execute_vertical_slice, slice_request, actor)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - mapped deliberately
        raise _http_exception(exc) from exc
    finally:
        staged.cleanup()
    return {
        "identity_assurance": assurance,
        "passport": result.passport.as_dict(),
        "quality": {
            "psnr_db": result.passport.psnr_db,
            "ssim": result.passport.ssim,
            "delta_e_2000": result.passport.delta_e_2000,
            "lufs": result.passport.lufs,
            "true_peak_dbtp": result.passport.true_peak_dbtp,
            "bit_exact": result.passport.bit_exact,
        },
        "cas_sha256": result.passport.cas_sha256,
        "frame_count": result.passport.frame_count,
        "replayed": result.replayed,
    }


@router.post("/verify-passport")
async def verify_passport(request: Request) -> dict[str, object]:
    """Verify schema, HMAC, Merkle root, chain link and the on-disk CAS bytes."""
    require_studio_caller(request, request.headers.get("authorization"))
    await _caller_actor(request)
    orchestrator = _orchestrator()
    body = await _body(request, VerifyBody)
    _require_project(body.project_id)
    audit = await asyncio.to_thread(
        orchestrator.verify_full_media_passport, body.project_id, body.idempotency_key
    )
    return {
        "valid": audit.valid,
        "reason": audit.reason,
        "reasons": list(audit.reasons),
        "passport_sha256": audit.passport.sha256() if audit.passport is not None else None,
        "cas_sha256": audit.passport.cas_sha256 if audit.passport is not None else None,
    }


@router.post("/decision")
async def decision(request: Request) -> dict[str, object]:
    """Record an atomic ACCEPT/REJECT revision decision under Law R31."""
    require_studio_caller(request, request.headers.get("authorization"))
    actor, assurance = await _caller_actor(request)
    orchestrator = _orchestrator()
    body = await _body(request, DecisionBody)
    _require_project(body.project_id)
    try:
        result = await asyncio.to_thread(
            orchestrator.accept_or_reject_revision,
            body.project_id,
            body.idempotency_key,
            actor,
            body.decision,
            note=body.note,
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - mapped deliberately
        raise _http_exception(exc) from exc
    return {
        "identity_assurance": assurance,
        "project_id": result.project_id,
        "idempotency_key": result.idempotency_key,
        "decision": result.decision,
        "actor_id": result.actor_id,
        "note": result.note,
        "created_at": result.created_at,
    }
