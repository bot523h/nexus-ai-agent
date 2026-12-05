"""HTTP surface for the real-media vertical slice.

Security order is explicit and tested: **401** (authenticate) → **503**
(misconfiguration) → **422** (parse and validate the body) → **403** (project
allowlist, then the durable actor row).  The body is parsed by hand rather than
by a FastAPI parameter so that ordering cannot drift with framework internals.

The durable engine is imported lazily inside the handlers: a minimal CI job that
only collects the app must not need PyAV, NumPy or SQLite at import time.  Every
blocking engine call runs through :func:`asyncio.to_thread`, so a multi-second
render never stalls the event loop.

**Identity: one binding mechanism.** The actor is *derived*, never claimed.  Each
handler calls
:func:`nexus_ai_agent.api.studio_workbench_api.resolve_caller_identity` — the
single caller-binding mechanism of the Studio surface — and takes ``actor_id``
from the :class:`~nexus_ai_agent.api.studio_workbench_api.CallerIdentity` it
returns.  Consequences, all tested:

* no request body of this router carries ``actor_id``, ``actor_role`` or
  ``principal_id``; the models forbid extra fields, so a stale client that still
  sends one gets ``422`` and no claim, passport or decision is written;
* ``X-Studio-Caller-Role`` (and every other caller-role header) is **ignored**
  here: it is never read, so it can neither select nor elevate a role;
* the effective role is the durable ``media_slice_actors`` row, re-verified
  inside the claim's ``BEGIN IMMEDIATE`` and again inside the seal transaction.
  A row that is missing, not ``ACTIVE`` or role-changed is refused with ``403``.

``identity_assurance`` states where the actor came from: ``SHARED_CREDENTIAL_
ASSERTED_ACTOR`` when the request was authenticated by the deployment's shared
bearer/session credential, and ``GATEWAY_ASSERTED_ACTOR`` when a single-use
gateway assertion supplied a per-actor identity.  It appears in the response body
only, never inside the signed passport.
"""

from __future__ import annotations

import asyncio
import functools
import os
import re
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, TypeVar

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, ValidationError

from nexus_ai_agent.api.studio_session import require_studio_caller
from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import DEFAULT_LIMITS
from nexus_ai_agent.creative.real_media_vertical_slice.media_source_staging import (
    INPUT_ROOT_ENV,
    MediaSourceRejectCode,
    MediaSourceRejected,
    StagedSource,
    discard_staged_source,
    stage_media_source,
)

__all__ = [
    "GATEWAY_ASSURED_ACTOR",
    "IDENTITY_ASSURANCE",
    "SOURCE_REJECTED_CODE",
    "reset_cached_orchestrators",
    "router",
]

router = APIRouter(prefix="/api/v1/studio/real-media-slice", tags=["studio-real-media-slice"])

#: The default assurance: one deployment-wide credential stands behind the actor.
IDENTITY_ASSURANCE: Final[str] = "SHARED_CREDENTIAL_ASSERTED_ACTOR"
#: The assurance when a single-use, actor-bound gateway assertion supplied it.
GATEWAY_ASSURED_ACTOR: Final[str] = "GATEWAY_ASSERTED_ACTOR"
#: The one public body for every refused input path (no existence oracle).
SOURCE_REJECTED_CODE: Final[str] = "SOURCE_REJECTED"
#: Where private staging copies live when the deployment does not name a place.
STAGE_DIR_ENV: Final[str] = "NEXUS_MEDIA_SLICE_STAGE_DIR"
_FRACTION_TEXT = re.compile(r"^-?\d+(/\d+)?$")

_ModelT = TypeVar("_ModelT", bound=BaseModel)


class ExecuteBody(BaseModel):
    """A vertical-slice execution request."""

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


def _require_configured() -> None:
    """Fail closed with a fixed code when this surface is not configured.

    Runs *after* the 401 check and *before* the body is read, so a misconfigured
    deployment answers ``503`` rather than a ``422`` that would suggest the
    request itself was at fault (Invariant 17: 401 -> 503 -> 400/422 -> 403).

    Two independent settings are required: the durable store/CAS pair, and the
    one directory tree a request may read media from (``FS-1``).  An unset input
    root is *not* "any path is allowed" — it fails closed here.
    """
    db_path = os.getenv("NEXUS_MEDIA_SLICE_DB_PATH", "").strip()
    cas_dir = os.getenv("NEXUS_MEDIA_SLICE_CAS_DIR", "").strip()
    if not db_path or not cas_dir:
        raise HTTPException(
            status_code=503,
            detail={"code": "MEDIA_SLICE_STORAGE_NOT_CONFIGURED"},
        )
    root = os.getenv(INPUT_ROOT_ENV, "").strip()
    if not root or not os.path.isdir(os.path.realpath(root)):
        raise HTTPException(
            status_code=503,
            detail={"code": "MEDIA_INPUT_ROOT_NOT_CONFIGURED"},
        )


def _stage_source(user_path: str) -> StagedSource:
    """Copy the caller's input out of the authorized root, or refuse it.

    Every refusal — outside the root, missing, symlink, wrong type, over budget,
    changed while it was read — becomes the *same* ``422 SOURCE_REJECTED`` body,
    so the answer cannot be used to probe for files.  The real reason is kept for
    the server's own logs by the exception, never rendered.
    """
    root = os.getenv(INPUT_ROOT_ENV, "").strip() or None
    stage_root = os.getenv(STAGE_DIR_ENV, "").strip() or os.path.join(
        tempfile.gettempdir(), "nx-media-stage"
    )
    try:
        return stage_media_source(
            root,
            user_path,
            max_bytes=DEFAULT_LIMITS.max_file_bytes,
            stage_dir=stage_root,
        )
    except MediaSourceRejected as exc:
        if exc.code is MediaSourceRejectCode.ROOT_UNSET:
            raise HTTPException(
                status_code=503, detail={"code": "MEDIA_INPUT_ROOT_NOT_CONFIGURED"}
            ) from exc
        raise HTTPException(
            status_code=422,
            detail={
                "code": SOURCE_REJECTED_CODE,
                "message": "the input source was rejected",
            },
        ) from exc


def _orchestrator() -> Any:
    db_path = os.getenv("NEXUS_MEDIA_SLICE_DB_PATH", "").strip()
    cas_dir = os.getenv("NEXUS_MEDIA_SLICE_CAS_DIR", "").strip()
    _require_configured()
    return _orchestrator_cached(db_path, cas_dir)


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


def _caller_identity() -> Any:
    """Resolve the caller through the one Studio caller-binding mechanism.

    ``X-Studio-Caller-Role`` is deliberately **not** passed: on this surface the
    header is ignored, so it can neither select nor elevate a role.  The
    returned identity names the server-bound actor; the durable
    ``media_slice_actors`` row still decides the role.

    Raises ``HTTPException`` 503 (gateway misconfigured) or 403 (a header that
    claims a role this principal was not granted) from the reference resolver —
    both after the 401 check that :func:`require_studio_caller` already made.
    """
    from nexus_ai_agent.api.studio_workbench_api import resolve_caller_identity

    return resolve_caller_identity()


def _assurance(identity: Any) -> str:
    """State where ``identity.actor_id`` came from, never more."""
    return GATEWAY_ASSURED_ACTOR if getattr(identity, "elevated", False) else IDENTITY_ASSURANCE


def _http_exception(exc: Exception) -> HTTPException:
    """Translate every engine error to its documented status and a fixed code.

    LK-1: the *code* is a constant chosen here.  The exception's own text never
    reaches the client — it names filesystem paths and container internals — and
    goes to the server log instead.
    """
    from nexus_ai_agent.api.error_codes import public_error_detail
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
    if isinstance(exc, ProjectNotAllowedError):
        return HTTPException(
            status_code=403,
            detail=public_error_detail(exc, code="PROJECT_NOT_ALLOWED"),
        )
    if isinstance(exc, ActorNotAuthorizedError):
        return HTTPException(
            status_code=403,
            detail=public_error_detail(exc, code="ACTOR_NOT_AUTHORIZED"),
        )
    if isinstance(exc, IdempotencyConflictError):
        return HTTPException(
            status_code=409,
            detail=public_error_detail(exc, code="IDEMPOTENCY_CONFLICT"),
        )
    if isinstance(exc, SliceStateError):
        return HTTPException(
            status_code=409,
            detail=public_error_detail(exc, code="SLICE_STATE_CONFLICT"),
        )
    if isinstance(exc, SliceRevisionDecisionError):
        return HTTPException(
            status_code=409,
            detail=public_error_detail(exc, code="REVISION_DECISION_REFUSED"),
        )
    if isinstance(exc, SliceRequestValidationError | TypeError | ValueError):
        return HTTPException(
            status_code=422,
            detail=public_error_detail(exc, code="SLICE_REQUEST_INVALID"),
        )
    if isinstance(exc, MediaResourceLimitExceededError):
        return HTTPException(
            status_code=400,
            detail=public_error_detail(exc, code="MEDIA_RESOURCE_LIMIT_EXCEEDED"),
        )
    if isinstance(exc, MediaSliceConfigurationError):
        return HTTPException(
            status_code=503,
            detail=public_error_detail(exc, code="MEDIA_SLICE_NOT_CONFIGURED"),
        )
    if isinstance(exc, MediaSliceError):
        return HTTPException(
            status_code=400,
            detail=public_error_detail(exc, code="MEDIA_SLICE_ERROR"),
        )
    return HTTPException(
        status_code=500,
        detail=public_error_detail(exc, code="REAL_MEDIA_SLICE_FAILED"),
    )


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
    """Render a slice, seal its passport and report real measured quality."""
    require_studio_caller(request, request.headers.get("authorization"))
    identity = _caller_identity()
    _require_configured()
    body = await _body(request, ExecuteBody)
    staged = _stage_source(body.source_path)
    try:
        _require_project(body.project_id)
        from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
            SliceActor,
            VerticalSliceRequest,
        )

        try:
            slice_request = VerticalSliceRequest(
                project_id=body.project_id,
                idempotency_key=body.idempotency_key,
                source_path=staged.staged_path,
                source_ref=staged.relative_path,
                source_in=_fraction(body.source_in, "source_in"),
                source_out=_fraction(body.source_out, "source_out"),
                frame_rate=_fraction(body.frame_rate, "frame_rate"),
                operations=tuple(body.operations),
                crossfade_law=body.crossfade_law,
                export_profile=body.export_profile,
            )
            actor = SliceActor(actor_id=identity.actor_id)
            orchestrator = _orchestrator()
            result = await asyncio.to_thread(
                orchestrator.execute_vertical_slice, slice_request, actor
            )
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001 - mapped deliberately
            raise _http_exception(exc) from exc
    finally:
        discard_staged_source(staged)
    return {
        "identity_assurance": _assurance(identity),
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
        "source_ref": result.passport.source_ref,
        "frame_count": result.passport.frame_count,
        "replayed": result.replayed,
    }


@router.post("/verify-passport")
async def verify_passport(request: Request) -> dict[str, object]:
    """Verify schema, HMAC, Merkle root, chain link and the on-disk CAS bytes."""
    require_studio_caller(request, request.headers.get("authorization"))
    _caller_identity()
    _require_configured()
    body = await _body(request, VerifyBody)
    _require_project(body.project_id)
    orchestrator = _orchestrator()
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
    identity = _caller_identity()
    _require_configured()
    body = await _body(request, DecisionBody)
    _require_project(body.project_id)
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        SliceActor,
    )

    orchestrator = _orchestrator()
    actor = SliceActor(actor_id=identity.actor_id)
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
        "identity_assurance": _assurance(identity),
        "project_id": result.project_id,
        "idempotency_key": result.idempotency_key,
        "decision": result.decision,
        "actor_id": result.actor_id,
        "note": result.note,
        "created_at": result.created_at,
    }
