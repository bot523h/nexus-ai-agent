"""Principal-authenticated, membership-authorized IBPC & privacy Studio routes (Wave 3.4)."""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from nexus_ai_agent.api.safe_errors import log_api_failure, safe_detail
from nexus_ai_agent.adapters.studio_principal_auth import (
    PrincipalAuthenticationError,
    ProjectMembershipAuthorizer,
    StudioPrincipalAuthStore,
    durable_studio_auth_path,
)
from nexus_ai_agent.api.auth_first_route import AuthFirstRoute
from nexus_ai_agent.api.studio_session import require_studio_caller
from nexus_ai_agent.creative.packs.runtime import build_runtime_registry
from nexus_ai_agent.creative.studio.production_dr import DisasterRecoveryError
from nexus_ai_agent.nagar.ibpc.approval import ApprovalError
from nexus_ai_agent.nagar.ibpc.approval_mac import KeyProviderError, StaticKeyRing
from nexus_ai_agent.nagar.ibpc.authority import (
    AuthorizationError,
    StudioAction,
    StudioAuthorizationError,
    StudioRole,
)
from nexus_ai_agent.nagar.ibpc.composition import (
    UnifiedStudioRuntime,
    build_unified_studio_runtime,
)
from nexus_ai_agent.nagar.ibpc.models import DataCategory, PrivacyMode, ProcessingScope
from nexus_ai_agent.nagar.ibpc.privacy import PrivacyViolation
from nexus_ai_agent.nagar.ibpc.service import (
    IBPCService,
    IBPCServiceDeps,
    PipelineResult,
    utc_now,
)
from nexus_ai_agent.nagar.ibpc.session import (
    DuplicateTurnError,
    IdempotencyConflictError,
    SessionClosedError,
    SessionEpochConflictError,
    SessionError,
    StaleRevisionError,
    StaleTurnError,
    TransitionError,
)

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")

router = APIRouter(
    prefix="/api/studio",
    tags=["studio-ibpc"],
    dependencies=[Depends(require_studio_caller)],
    route_class=AuthFirstRoute,
)


def _studio_workspace_root() -> Path:
    configured = os.getenv("NEXUS_STUDIO_WORKSPACE_ROOT", "").strip()
    if configured:
        return Path(configured)
    return Path("workspace")


def _studio_authorized_asset_root() -> Path:
    configured = os.getenv("NEXUS_STUDIO_ASSET_ROOT", "").strip()
    if configured:
        return Path(configured)
    return _studio_workspace_root()


def get_studio_auth_store() -> StudioPrincipalAuthStore:
    db_path = os.getenv("NEXUS_STUDIO_AUTH_DB", "").strip()
    target = Path(db_path) if db_path else durable_studio_auth_path(_studio_workspace_root())
    return StudioPrincipalAuthStore(target)


def _authenticate_principal(
    auth_store: StudioPrincipalAuthStore,
    principal_token: str | None,
) -> tuple[str, str]:
    try:
        return auth_store.authenticate_principal_context(principal_token)
    except PrincipalAuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


def _authorize(
    auth_store: StudioPrincipalAuthStore,
    *,
    principal_id: str,
    project_id: str,
    action: StudioAction,
    binding_ref: str = "",
) -> None:
    if not _ID_RE.fullmatch(project_id):
        raise HTTPException(status_code=400, detail="invalid project_id")
    authorizer = ProjectMembershipAuthorizer(auth_store)
    try:
        authorizer.authorize_action(
            principal_id=principal_id,
            project_id=project_id,
            action=action,
            binding_ref=binding_ref,
        )
    except StudioAuthorizationError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


def _build_runtime(
    auth_store: StudioPrincipalAuthStore, *, binding_ref: str | None
) -> UnifiedStudioRuntime:
    """Assemble the ONE Studio runtime for one request.

    Every Studio route resolves its service from here -- the conversational
    ``submit``/``approve``/``execute`` routes as well as the preview/revision/DR
    surface.  Before this existed there were two roots: a legacy
    ``build_studio_ibpc_service`` call for the conversational routes and this
    runtime for the readback routes.  The split was invisible to tests (each
    root was individually correct) and wrong in production, because the routes
    that actually execute a turn were the ones bypassing the outbox, the
    pinning store and the authority bridge.

    The runtime is built per request, exactly like the service it wraps: the
    durable stores are the shared state on disk, and constructing them is cheap
    because SQLite pages are already warm.  A long-lived global would leak file
    handles across tests and across a worker reload, which is the failure mode
    the per-request service already avoids.
    """
    from nexus_ai_agent.api.app import get_creative_registry

    queue = get_creative_registry().queue
    revision = int(os.getenv("NEXUS_STUDIO_ACTIVE_REVISION", "0") or "0")
    try:
        key_provider = StaticKeyRing.from_environment(os.environ)
    except KeyProviderError as exc:
        raise HTTPException(
            status_code=503,
            detail="approval_key_unavailable: approval key ring is not configured",
        ) from exc
    workspace_root = _studio_workspace_root()
    deps = IBPCServiceDeps(
        queue=queue,
        registry=build_runtime_registry(),
        workspace_root=workspace_root,
        revision_provider=lambda: revision,
        now=utc_now,
        authority=auth_store,
        authorizer=ProjectMembershipAuthorizer(auth_store),
        channel_binding_ref=binding_ref,
        durable=True,
        authorized_asset_root=_studio_authorized_asset_root(),
        # The authoritative revision is the project's row in the same auth store
        # the rest of the router authorizes against -- one durable truth, not a
        # second copy that can drift.
        project_revision_resolver=auth_store.get_project_revision,
    )
    # The bridge is built HERE, in the API layer, and injected.  ``nagar/ibpc``
    # is forbidden from importing ``nexus_ai_agent.adapters`` (the IBPC boundary
    # guard), so the slice receives authority as a port and this is the seam that
    # binds it to the durable principal store -- the same store the deps already
    # authorize against, so there is one principal truth, not two.
    from nexus_ai_agent.adapters.studio_directory_bridge import StudioUnifiedAuthorityBridge

    return build_unified_studio_runtime(
        deps,
        key_provider=key_provider,
        store_filenames=_runtime_store_names(),
        enable_execution_outbox=True,
        # DR needs a key; when one is not configured the runtime reports dr=None
        # with a reason instead of inventing a key that would verify nothing.
        enable_disaster_recovery=True,
        execution_authority_bridge=StudioUnifiedAuthorityBridge(auth_store, now=utc_now),
    )


def _build_service(
    auth_store: StudioPrincipalAuthStore,
    *,
    binding_ref: str | None,
) -> IBPCService:
    """The conversational routes' service, sourced from the unified runtime.

    A thin projection, not a second composition root: this is the same
    ``IBPCService`` the readback routes use, carrying the execution outbox, the
    revision-pinning store and the authority bridge.  The runtime's stores are
    adopted as owned closables by the service, so the route's existing
    ``service.close()`` still releases everything exactly once.
    """
    return _build_runtime(auth_store, binding_ref=binding_ref).service


def _runtime_store_names() -> dict[str, str]:
    """Resolve the durable store filenames, allowing an operator override.

    Kept as a function (not a constant) so a test can point every store at a
    temporary directory through the same environment the deployment uses.
    """
    from nexus_ai_agent.nagar.ibpc.composition import RUNTIME_STORE_FILENAMES

    names = dict(RUNTIME_STORE_FILENAMES)
    override = os.getenv("NEXUS_STUDIO_AUTHORITY_DB", "").strip()
    if override:
        # The authority store lives in the auth database the rest of this router
        # already uses; keeping one path for it avoids a second copy of the same
        # principals drifting apart.
        names["authority"] = Path(override).name
    return names


def _normalise_operations(operations: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn a JSON operation list into what the builder actually consumes.

    JSON has no tuple, so a ``(start, end)`` span arrives as a two-element
    *list* and the builder -- which is deliberately strict about its input --
    refuses it.  Translating at the boundary is the router's job: the builder's
    strictness is the property that makes a float unrepresentable, and loosening
    it so that HTTP could pass a list through would weaken every in-process
    caller too.

    ``deltas`` is normalised the same way for the same reason.  Anything else is
    passed through untouched so the builder, not this function, decides what is
    valid.
    """
    normalised: list[dict[str, Any]] = []
    for operation in operations:
        copy = dict(operation)
        span = copy.get("span")
        if isinstance(span, list) and len(span) == 2:
            copy["span"] = (span[0], span[1])
        deltas = copy.get("deltas")
        if isinstance(deltas, list):
            copy["deltas"] = tuple(deltas)
        normalised.append(copy)
    return normalised


class OpenSessionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: str | None = Field(default=None, min_length=1, max_length=128)
    user_id: int = Field(ge=0, default=1)
    chat_id: int = Field(ge=0, default=1)
    privacy_mode: PrivacyMode = PrivacyMode.LOCAL_VAULT
    consent_scope: str = ""
    current_revision: int = Field(ge=0, default=0)
    active_revision_id: str | None = None
    base_revision_id: str | None = None


class SubmitTurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    turn_id: str = Field(min_length=1, max_length=64)
    sequence_number: int = Field(ge=1)
    text: str = Field(min_length=1, max_length=2048)
    asset_id: str = Field(min_length=1, max_length=128)
    source_path: str = Field(min_length=1, max_length=1024)
    idempotency_key: str | None = None
    target_revision_id: str | None = None
    base_revision_id: str | None = None
    expected_epoch: int | None = None


class ApproveTurnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_id: str = Field(min_length=1)


class GrantConsentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: PrivacyMode
    processing_scope: ProcessingScope
    data_category: DataCategory
    provider_id: str = ""
    expires_at_utc: str = ""


class RevokeConsentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = "user_revoked"


class GrantMembershipRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    principal_id: str = Field(min_length=1, max_length=128)
    role: StudioRole


class RegisterPrincipalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    principal_id: str = Field(min_length=1, max_length=128)
    raw_token: str = Field(min_length=8, max_length=256)
    display_name: str = Field(default="", max_length=128)
    tenant_id: str | None = Field(default=None, min_length=1, max_length=128)
    project_id: str | None = Field(default=None, min_length=1, max_length=128)


class BindChannelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    channel: str = Field(min_length=1, max_length=64)
    external_subject: str = Field(min_length=1, max_length=256)
    user_id: int = Field(ge=0, default=0)
    chat_id: int = Field(ge=0, default=0)
    binding_ref: str | None = Field(default=None, min_length=1, max_length=128)
    project_id: str | None = Field(default=None, min_length=1, max_length=128)


@router.post("/projects/{project_id}/ibpc/sessions", status_code=201)
async def open_ibpc_session(
    project_id: str,
    body: OpenSessionRequest,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        principal_id, auth_tenant_id = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.SUBMIT_INTENT,
            binding_ref=binding_ref,
        )
        try:
            project_tenant_id = auth_store.get_project_tenant(project_id)
            active_revision_id = auth_store.get_project_revision(project_id)
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if body.tenant_id is not None and body.tenant_id != auth_tenant_id:
            raise HTTPException(status_code=403, detail="tenant_mismatch")
        if auth_tenant_id != project_tenant_id:
            raise HTTPException(status_code=403, detail="tenant_mismatch")
        if body.active_revision_id is not None and body.active_revision_id != active_revision_id:
            raise HTTPException(status_code=409, detail="revision_mismatch")
        if body.base_revision_id is not None and body.base_revision_id != active_revision_id:
            raise HTTPException(status_code=409, detail="revision_mismatch")
        service = _build_service(auth_store, binding_ref=binding_ref)
        try:
            current_rev = (
                int(active_revision_id) if active_revision_id.isdigit() else body.current_revision
            )
            sid = service.open_session(
                tenant_id=auth_tenant_id,
                project_id=project_id,
                principal_id=principal_id,
                user_id=body.user_id,
                chat_id=body.chat_id,
                privacy_mode=body.privacy_mode,
                consent_scope=body.consent_scope,
                current_revision=current_rev,
                active_revision_id=active_revision_id,
                base_revision_id=body.base_revision_id,
            )
            sess = service.get_session(
                sid,
                principal_id=principal_id,
                expected_project_id=project_id,
                expected_tenant_id=auth_tenant_id,
            )
            return {
                "session_id": sess.session_id,
                "tenant_id": sess.tenant_id,
                "project_id": sess.project_id,
                "principal_id": sess.principal_id,
                "status": sess.status.value,
                "active_revision_id": sess.active_revision_id,
                "session_epoch": sess.session_epoch,
            }
        except StaleRevisionError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except (AuthorizationError, PrivacyViolation) as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        finally:
            service.close()
    finally:
        auth_store.close()


@router.get("/projects/{project_id}/ibpc/sessions/{session_id}")
async def get_ibpc_session(
    project_id: str,
    session_id: str,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        principal_id, auth_tenant_id = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.READ_SESSION,
            binding_ref=binding_ref,
        )
        service = _build_service(auth_store, binding_ref=binding_ref)
        try:
            sess = service.get_session(
                session_id,
                principal_id=principal_id,
                expected_project_id=project_id,
                expected_tenant_id=auth_tenant_id,
            )
            return {
                "session_id": sess.session_id,
                "tenant_id": sess.tenant_id,
                "project_id": sess.project_id,
                "principal_id": sess.principal_id,
                "status": sess.status.value,
                "active_revision_id": sess.active_revision_id,
                "session_epoch": sess.session_epoch,
                "turns": [t.evidence() for t in service.sessions.list_turns(sess.session_id)],
            }
        except AuthorizationError as exc:
            if exc.reason == "session_project_mismatch":
                raise HTTPException(status_code=404, detail="session not found") from exc
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except SessionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            service.close()
    finally:
        auth_store.close()


@router.post("/projects/{project_id}/ibpc/sessions/{session_id}/close")
async def close_ibpc_session(
    project_id: str,
    session_id: str,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        principal_id, auth_tenant_id = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.CLOSE_SESSION,
            binding_ref=binding_ref,
        )
        service = _build_service(auth_store, binding_ref=binding_ref)
        try:
            sess = service.close_session(
                session_id,
                principal_id=principal_id,
                expected_project_id=project_id,
                expected_tenant_id=auth_tenant_id,
            )
            return {"session_id": sess.session_id, "status": sess.status.value}
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except SessionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            service.close()
    finally:
        auth_store.close()


@router.post("/projects/{project_id}/ibpc/sessions/{session_id}/turns", status_code=201)
async def submit_ibpc_turn(
    project_id: str,
    session_id: str,
    body: SubmitTurnRequest,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        principal_id, auth_tenant_id = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.SUBMIT_INTENT,
            binding_ref=binding_ref,
        )
        service = _build_service(auth_store, binding_ref=binding_ref)
        try:
            result = service.submit_text_intent(
                session_id,
                body.turn_id,
                sequence_number=body.sequence_number,
                text=body.text,
                asset_id=body.asset_id,
                source_path=body.source_path,
                idempotency_key=body.idempotency_key,
                target_revision_id=body.target_revision_id,
                expected_epoch=body.expected_epoch,
                caller_principal_id=principal_id,
                expected_project_id=project_id,
                expected_tenant_id=auth_tenant_id,
                base_revision_id=body.base_revision_id,
            )
            if not isinstance(result, PipelineResult):
                raise HTTPException(status_code=422, detail=str(result))
            return {
                "turn_id": result.turn_id,
                "approval_id": result.approval_id,
                "intent_digest": result.intent_digest,
                "plan_digest": result.plan.plan_digest,
                "preview_digest": result.preview.preview_digest,
            }
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (
            DuplicateTurnError,
            IdempotencyConflictError,
            StaleRevisionError,
            StaleTurnError,
            SessionEpochConflictError,
            SessionClosedError,
            TransitionError,
        ) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except SessionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            service.close()
    finally:
        auth_store.close()


@router.post("/projects/{project_id}/ibpc/sessions/{session_id}/turns/{turn_id}/approve")
async def approve_ibpc_turn(
    project_id: str,
    session_id: str,
    turn_id: str,
    body: ApproveTurnRequest,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        principal_id, auth_tenant_id = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.APPROVE_PLAN,
            binding_ref=binding_ref,
        )
        service = _build_service(auth_store, binding_ref=binding_ref)
        try:
            binding = service.approve(
                session_id,
                turn_id,
                body.approval_id,
                principal_id=principal_id,
                expected_project_id=project_id,
                expected_tenant_id=auth_tenant_id,
            )
            return {
                "approval_id": binding.approval_id,
                "state": binding.state.value,
                "approval_hash": binding.approval_hash,
            }
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ApprovalError, SessionError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            service.close()
    finally:
        auth_store.close()


@router.post("/projects/{project_id}/ibpc/sessions/{session_id}/turns/{turn_id}/execute")
async def execute_ibpc_turn(
    project_id: str,
    session_id: str,
    turn_id: str,
    body: ApproveTurnRequest,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        principal_id, auth_tenant_id = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.EXECUTE_PLAN,
            binding_ref=binding_ref,
        )
        service = _build_service(auth_store, binding_ref=binding_ref)
        try:
            outcome = await service.execute(
                session_id,
                turn_id,
                body.approval_id,
                principal_id=principal_id,
                expected_project_id=project_id,
                expected_tenant_id=auth_tenant_id,
            )
            if outcome.status == "refused":
                raise HTTPException(status_code=409, detail=outcome.detail)
            return {
                "status": outcome.status,
                "job_id": outcome.job_id,
                "detail": outcome.detail,
            }
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        finally:
            service.close()
    finally:
        auth_store.close()


@router.post("/projects/{project_id}/ibpc/privacy/consents", status_code=201)
async def grant_project_consent(
    project_id: str,
    body: GrantConsentRequest,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        principal_id, auth_tenant_id = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.MANAGE_CONSENT,
            binding_ref=binding_ref,
        )
        service = _build_service(auth_store, binding_ref=binding_ref)
        try:
            grant = service.grant_privacy_consent(
                project_id=project_id,
                tenant_id=auth_tenant_id,
                principal_id=principal_id,
                mode=body.mode,
                processing_scope=body.processing_scope,
                data_category=body.data_category,
                provider_id=body.provider_id,
                expires_at_utc=body.expires_at_utc,
            )
            return grant.model_dump(mode="json")
        except PrivacyViolation as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        finally:
            service.close()
    finally:
        auth_store.close()


@router.post("/projects/{project_id}/ibpc/privacy/consents/{consent_id}/revoke")
async def revoke_project_consent(
    project_id: str,
    consent_id: str,
    body: RevokeConsentRequest,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        principal_id, auth_tenant_id = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.MANAGE_CONSENT,
            binding_ref=binding_ref,
        )
        service = _build_service(auth_store, binding_ref=binding_ref)
        try:
            grant = service.revoke_privacy_consent(
                consent_id,
                project_id=project_id,
                actor_id=principal_id,
                expected_tenant_id=auth_tenant_id,
                reason=body.reason,
            )
            return grant.model_dump(mode="json")
        except PrivacyViolation as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        finally:
            service.close()
    finally:
        auth_store.close()


@router.get("/projects/{project_id}/ibpc/privacy/audit")
async def read_project_privacy_audit(
    project_id: str,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        principal_id, _auth_tenant_id = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.READ_AUDIT,
            binding_ref=binding_ref,
        )
        service = _build_service(auth_store, binding_ref=binding_ref)
        try:
            entries = service.list_privacy_audit(project_id=project_id, principal_id=principal_id)
            return {"audit": [e.model_dump(mode="json") for e in entries]}
        finally:
            service.close()
    finally:
        auth_store.close()


@router.get("/projects/{project_id}/memberships")
async def list_project_memberships(
    project_id: str,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        actor_id, _actor_tenant = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(actor_id) or ""
        _authorize(
            auth_store,
            principal_id=actor_id,
            project_id=project_id,
            action=StudioAction.READ_AUDIT,
            binding_ref=binding_ref,
        )
        return {"memberships": list(auth_store.list_memberships(project_id))}
    finally:
        auth_store.close()


@router.post("/projects/{project_id}/memberships", status_code=201)
async def grant_project_membership(
    project_id: str,
    body: GrantMembershipRequest,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        actor_id, _actor_tenant = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(actor_id) or ""
        _authorize(
            auth_store,
            principal_id=actor_id,
            project_id=project_id,
            action=StudioAction.MANAGE_MEMBERSHIP,
            binding_ref=binding_ref,
        )
        try:
            membership_id = auth_store.grant_membership(
                project_id,
                body.principal_id,
                role=body.role,
                granted_by=actor_id,
                tenant_id=_actor_tenant,
            )
        except AuthorizationError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {
            "membership_id": membership_id,
            "project_id": project_id,
            "principal_id": body.principal_id,
            "role": body.role.value,
        }
    finally:
        auth_store.close()


@router.delete("/projects/{project_id}/memberships/{target_principal_id}")
async def revoke_project_membership(
    project_id: str,
    target_principal_id: str,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    if not _ID_RE.fullmatch(target_principal_id):
        raise HTTPException(status_code=400, detail="invalid principal_id")
    auth_store = get_studio_auth_store()
    try:
        actor_id, actor_tenant = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(actor_id) or ""
        _authorize(
            auth_store,
            principal_id=actor_id,
            project_id=project_id,
            action=StudioAction.MANAGE_MEMBERSHIP,
            binding_ref=binding_ref,
        )
        try:
            target_tenant = auth_store.get_principal_tenant(target_principal_id)
            project_tenant = auth_store.get_project_tenant(project_id)
        except AuthorizationError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if target_tenant != project_tenant or actor_tenant != project_tenant:
            raise HTTPException(status_code=403, detail="cross_tenant_membership_denied")
        try:
            auth_store.revoke_membership(
                project_id,
                target_principal_id,
                revoked_by=actor_id,
                tenant_id=actor_tenant,
            )
        except AuthorizationError as exc:
            if exc.reason == "membership_not_active":
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {
            "project_id": project_id,
            "principal_id": target_principal_id,
            "status": "REVOKED",
        }
    finally:
        auth_store.close()


def _authorize_owner_mutation(
    auth_store: StudioPrincipalAuthStore,
    *,
    actor_id: str,
    project_id: str | None,
) -> str:
    if not project_id:
        raise HTTPException(status_code=403, detail="project_scope_required")
    actor_binding = auth_store.default_binding_for(actor_id) or ""
    _authorize(
        auth_store,
        principal_id=actor_id,
        project_id=project_id,
        action=StudioAction.MANAGE_MEMBERSHIP,
        binding_ref=actor_binding,
    )
    return project_id


def _resolve_scoped_project_id(
    body_project_id: str | None,
    query_project_id: str | None,
) -> str:
    b_proj = (body_project_id or "").strip()
    q_proj = (query_project_id or "").strip()
    if b_proj and q_proj and b_proj != q_proj:
        raise HTTPException(
            status_code=400,
            detail=(
                "conflicting_project_scope_parameters: "
                "body.project_id and query project_id must match"
            ),
        )
    return b_proj or q_proj


@router.post("/principals", status_code=201)
async def register_studio_principal(
    body: RegisterPrincipalRequest,
    project_id: str | None = Query(default=None),
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        actor_id, actor_tenant = _authenticate_principal(auth_store, x_nexus_principal_token)
        scoped_project = _resolve_scoped_project_id(body.project_id, project_id)
        verified_project = _authorize_owner_mutation(
            auth_store,
            actor_id=actor_id,
            project_id=scoped_project,
        )
        if body.tenant_id is not None and body.tenant_id != actor_tenant:
            raise HTTPException(status_code=403, detail="cross_tenant_principal_denied")
        try:
            pid = auth_store.register_principal(
                body.principal_id,
                tenant_id=actor_tenant,
                raw_token=body.raw_token,
                display_name=body.display_name,
                actor_id=actor_id,
                project_id=verified_project,
            )
        except AuthorizationError as exc:
            if exc.reason in {"principal_already_exists", "principal_token_conflict"}:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            log_api_failure("INVALID_REQUEST", exc)
            raise HTTPException(status_code=400, detail=safe_detail("INVALID_REQUEST")) from exc
        return {
            "principal_id": pid,
            "tenant_id": actor_tenant,
            "display_name": body.display_name,
            "status": "ACTIVE",
        }
    finally:
        auth_store.close()


@router.post("/principals/{target_principal_id}/bindings", status_code=201)
async def bind_studio_principal_channel(
    target_principal_id: str,
    body: BindChannelRequest,
    project_id: str | None = Query(default=None),
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        actor_id, actor_tenant = _authenticate_principal(auth_store, x_nexus_principal_token)
        if not _ID_RE.fullmatch(target_principal_id):
            raise HTTPException(status_code=400, detail="invalid principal_id")
        scoped_project = _resolve_scoped_project_id(body.project_id, project_id)
        verified_project = _authorize_owner_mutation(
            auth_store,
            actor_id=actor_id,
            project_id=scoped_project,
        )
        server_ref = body.binding_ref or f"bind-{uuid.uuid4().hex[:16]}"
        try:
            binding_ref = auth_store.bind_channel(
                target_principal_id,
                channel=body.channel,
                external_subject=body.external_subject,
                user_id=body.user_id,
                chat_id=body.chat_id,
                binding_ref=server_ref,
                actor_id=actor_id,
                project_id=verified_project,
            )
        except AuthorizationError as exc:
            if exc.reason == "binding_already_exists":
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            if exc.reason == "principal_not_found":
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {
            "binding_ref": binding_ref,
            "principal_id": target_principal_id,
            "channel": body.channel,
            "status": "ACTIVE",
        }
    finally:
        auth_store.close()


@router.post("/projects/{project_id}/principals/{target_principal_id}/revoke")
async def revoke_project_principal(
    project_id: str,
    target_principal_id: str,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    if not _ID_RE.fullmatch(target_principal_id):
        raise HTTPException(status_code=400, detail="invalid principal_id")
    auth_store = get_studio_auth_store()
    try:
        actor_id, actor_tenant = _authenticate_principal(auth_store, x_nexus_principal_token)
        _authorize_owner_mutation(
            auth_store,
            actor_id=actor_id,
            project_id=project_id,
        )
        try:
            auth_store.revoke_principal(
                target_principal_id,
                actor_id=actor_id,
                expected_tenant_id=actor_tenant,
                project_id=project_id,
            )
        except AuthorizationError as exc:
            if exc.reason == "principal_not_found":
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {
            "project_id": project_id,
            "principal_id": target_principal_id,
            "status": "REVOKED",
        }
    finally:
        auth_store.close()


@router.post(
    "/projects/{project_id}/principals/{target_principal_id}/bindings/{binding_ref}/revoke"
)
async def revoke_project_principal_binding(
    project_id: str,
    target_principal_id: str,
    binding_ref: str,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    if not _ID_RE.fullmatch(target_principal_id):
        raise HTTPException(status_code=400, detail="invalid principal_id")
    if not _ID_RE.fullmatch(binding_ref):
        raise HTTPException(status_code=400, detail="invalid binding_ref")
    auth_store = get_studio_auth_store()
    try:
        actor_id, actor_tenant = _authenticate_principal(auth_store, x_nexus_principal_token)
        _authorize_owner_mutation(
            auth_store,
            actor_id=actor_id,
            project_id=project_id,
        )
        try:
            auth_store.revoke_channel_binding(
                binding_ref,
                actor_id=actor_id,
                expected_tenant_id=actor_tenant,
                expected_principal_id=target_principal_id,
                project_id=project_id,
            )
        except AuthorizationError as exc:
            if exc.reason == "binding_not_found":
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {
            "project_id": project_id,
            "principal_id": target_principal_id,
            "binding_ref": binding_ref,
            "status": "REVOKED",
        }
    finally:
        auth_store.close()


# --------------------------------------------------------------------------- #
# Wave 4 — preview readback, revision pinning, and disaster recovery over HTTP
# --------------------------------------------------------------------------- #
class PreviewReadbackRequest(BaseModel):
    """One preview the caller wants rendered as a WYSIWYS-verifiable readback.

    ``revision_number``, ``timebase`` and every operation are required: a
    readback built from defaults would be a readback of nothing in particular,
    and the digest it produces is what an approval later binds to.
    """

    model_config = ConfigDict(extra="forbid")

    revision_id: str = Field(min_length=1, max_length=128)
    revision_number: int = Field(ge=1)
    timebase_numerator: int = Field(ge=1)
    timebase_denominator: int = Field(ge=1)
    operations: list[dict[str, Any]] = Field(min_length=1, max_length=256)
    expected_digest: str = Field(default="", max_length=128)


class VerifyBackupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle: str = Field(min_length=1, max_length=256)


def _require_authenticated(
    auth_store: StudioPrincipalAuthStore,
    principal_token: str | None,
) -> tuple[str, str]:
    """401 first, always: an anonymous caller learns nothing about the request."""
    return _authenticate_principal(auth_store, principal_token)


def _require_valid_project_id(project_id: str) -> None:
    """400 second: a malformed identifier is a caller error, not a denial.

    Deliberately *after* authentication and *before* authorization.  Reporting
    400 to an anonymous caller would let it probe which project identifiers are
    well-formed, and reporting 403 before 400 would make a typo look like a
    permissions problem.
    """
    if not _ID_RE.fullmatch(project_id):
        raise HTTPException(status_code=400, detail="invalid project_id")


@router.post("/projects/{project_id}/ibpc/preview-readback")
async def preview_readback(
    project_id: str,
    body: PreviewReadbackRequest,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    """Render a structured preview readback and prove it is what it claims.

    The response carries the readback's own digest and a ``wysiwys_verified``
    flag produced by re-verifying the object that was just built.  A readback
    that fails its own integrity check is a 500, not a 200 with ``false``: the
    caller cannot act on a preview the server itself does not trust.
    """
    auth_store = get_studio_auth_store()
    try:
        principal_id, auth_tenant_id = _require_authenticated(auth_store, x_nexus_principal_token)
        _require_valid_project_id(project_id)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.READ_SESSION,
            binding_ref=binding_ref,
        )
        # ``Field(ge=1)`` on both timebase components already rejects a
        # non-positive rate with a 422, so no runtime re-check is needed here.
        runtime = _build_runtime(auth_store, binding_ref=binding_ref)
        try:
            try:
                readback = runtime.preview_readback_for(
                    tenant_id=auth_tenant_id,
                    project_id=project_id,
                    revision_id=body.revision_id,
                    revision_number=body.revision_number,
                    principal_id=principal_id,
                    timebase=(body.timebase_numerator, body.timebase_denominator),
                    operations=_normalise_operations(body.operations),
                )
            except (TypeError, ValueError) as exc:
                # A malformed operation is the caller's payload, not ours.
                log_api_failure("INVALID_OPERATION", exc)
                raise HTTPException(
                    status_code=400, detail=safe_detail("INVALID_OPERATION")
                ) from exc
            verified = runtime.verify_readback(readback, expected_digest=body.expected_digest)
            if not verified:
                raise HTTPException(
                    status_code=409,
                    detail="readback_integrity_failure: the rendered readback does not "
                    "verify against its own digest",
                )
            # ``to_dict`` is the readback's own canonical projection -- the same
            # one its digest is computed over -- so the response cannot drift
            # from what was verified.
            # ``dict(...)`` makes the projection's type explicit: the readback
            # declares ``dict[str, Any]`` but mypy sees an untyped ``to_dict``
            # through the runtime seam, and an implicit Any must not leak into
            # this router's return type.
            payload: dict[str, Any] = dict(readback.to_dict())
            payload["preview_digest"] = readback.preview_digest
            payload["wysiwys_verified"] = True
            return payload
        finally:
            runtime.close()
    finally:
        auth_store.close()


@router.get("/projects/{project_id}/ibpc/revisions")
async def read_pinned_revisions(
    project_id: str,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    """The project's durable revision head and the immutable chain behind it."""
    auth_store = get_studio_auth_store()
    try:
        principal_id, _auth_tenant_id = _require_authenticated(auth_store, x_nexus_principal_token)
        _require_valid_project_id(project_id)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.READ_JOB,
            binding_ref=binding_ref,
        )
        runtime = _build_runtime(auth_store, binding_ref=binding_ref)
        try:
            return runtime.revision_status(project_id)
        finally:
            runtime.close()
    finally:
        auth_store.close()


class PinAssetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    asset_id: str = Field(min_length=1, max_length=128)
    relative_path: str = Field(min_length=1, max_length=1024)
    content_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    byte_size: int = Field(ge=0)
    media_type: str = Field(default="application/octet-stream", min_length=1, max_length=128)


class PinRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision_id: str = Field(min_length=1, max_length=128)
    revision_number: int = Field(ge=1)
    parent_revision_id: str | None = Field(default=None, max_length=128)
    tenant_id: str | None = Field(default=None, min_length=1, max_length=128)
    session_id: str = Field(min_length=1, max_length=128)
    turn_id: str = Field(min_length=1, max_length=128)
    plan_id: str = Field(min_length=1, max_length=256)
    plan_jcs_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    parameters_jcs_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    preview_digest: str = Field(min_length=1, max_length=128)
    assets: list[PinAssetRequest] = Field(default_factory=list)


@router.post("/projects/{project_id}/ibpc/revisions/pin", status_code=201)
async def pin_studio_revision(
    project_id: str,
    body: PinRevisionRequest,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    """Pin a revision and advance the project head, under one compare-and-swap.

    Authorization is ``OWNER``/``EDITOR`` via ``SUBMIT_INTENT``: pinning defines
    the bytes later turns render from, so a reader must not be able to do it.

    ``parent_revision_id`` is the CAS operand.  A client that read the head as
    ``rev-7`` and pins with ``parent_revision_id="rev-7"`` is refused if another
    turn advanced the head in the meantime -- the store raises
    ``stale_parent`` and this route turns that into 409, never a silent
    overwrite of somebody else's revision.
    """
    from nexus_ai_agent.creative.studio.revision_pinning import (
        AssetVersionPin,
        RevisionConcurrencyConflictError,
        RevisionIdempotencyConflictError,
    )

    auth_store = get_studio_auth_store()
    try:
        principal_id, auth_tenant_id = _require_authenticated(auth_store, x_nexus_principal_token)
        _require_valid_project_id(project_id)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.SUBMIT_INTENT,
            binding_ref=binding_ref,
        )
        if body.tenant_id is not None and body.tenant_id != auth_tenant_id:
            raise HTTPException(status_code=403, detail="tenant_mismatch")
        runtime = _build_runtime(auth_store, binding_ref=binding_ref)
        try:
            if runtime.revision_pins is None:
                raise HTTPException(status_code=503, detail="revision_pinning_unavailable")
            pins = [
                AssetVersionPin(
                    asset_id=asset.asset_id,
                    relative_path=asset.relative_path,
                    content_sha256=asset.content_sha256,
                    byte_size=asset.byte_size,
                    media_type=asset.media_type,
                )
                for asset in body.assets
            ]
            envelope = runtime.revision_pins.pin_revision(
                revision_id=body.revision_id,
                project_id=project_id,
                tenant_id=auth_tenant_id,
                session_id=body.session_id,
                turn_id=body.turn_id,
                revision_number=body.revision_number,
                parent_revision_id=body.parent_revision_id,
                plan_id=body.plan_id,
                plan_jcs_sha256=body.plan_jcs_sha256,
                parameters_jcs_sha256=body.parameters_jcs_sha256,
                preview_digest=body.preview_digest,
                input_asset_pins=tuple(pins),
            )
            # Keep the project row's pointer in lockstep with the pinned head.
            # The two must never disagree; a disagreement is refused at
            # admission (``revision_split_brain``), so writing it would make the
            # next turn fail rather than this one.
            try:
                auth_store.set_project_revision(project_id, envelope.revision_id)
            except AuthorizationError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            return {
                "revision_id": envelope.revision_id,
                "revision_number": envelope.revision_number,
                "parent_revision_id": envelope.parent_revision_id,
                "revision_jcs_sha256": envelope.revision_jcs_sha256,
                "created_at_utc": envelope.created_at_utc,
                "head": runtime.revision_pins.head_of(project_id),
            }
        except RevisionConcurrencyConflictError as exc:
            # A stale parent or a genesis on an existing project: the caller lost
            # a race and must re-read the head.
            raise HTTPException(status_code=409, detail=f"{exc.reason}: {exc.detail}") from exc
        except RevisionIdempotencyConflictError as exc:
            raise HTTPException(status_code=409, detail=f"{exc.reason}: {exc.detail}") from exc
        finally:
            runtime.close()
    finally:
        auth_store.close()


@router.get("/projects/{project_id}/ibpc/disaster-recovery")
async def read_disaster_recovery_status(
    project_id: str,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    """Whether DR is wired, where bundles live, and which bundles exist.

    Reading this is an audit action: knowing which backups exist is exactly the
    information an attacker would want before deleting them.
    """
    auth_store = get_studio_auth_store()
    try:
        principal_id, _auth_tenant_id = _require_authenticated(auth_store, x_nexus_principal_token)
        _require_valid_project_id(project_id)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.READ_AUDIT,
            binding_ref=binding_ref,
        )
        runtime = _build_runtime(auth_store, binding_ref=binding_ref)
        try:
            status = runtime.dr_status()
            status["tenant_id"] = _auth_tenant_id
            return status
        finally:
            runtime.close()
    finally:
        auth_store.close()


@router.post("/projects/{project_id}/ibpc/disaster-recovery/verify")
async def verify_disaster_recovery_bundle(
    project_id: str,
    body: VerifyBackupRequest,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    """Re-verify one bundle's HMAC, digest, size, integrity and row counts.

    Verification is read-only by design, so this endpoint is safe to call on a
    production backup: it cannot restore, delete or repair anything.
    """
    auth_store = get_studio_auth_store()
    try:
        principal_id, _auth_tenant_id = _require_authenticated(auth_store, x_nexus_principal_token)
        _require_valid_project_id(project_id)
        binding_ref = auth_store.default_binding_for(principal_id) or ""
        _authorize(
            auth_store,
            principal_id=principal_id,
            project_id=project_id,
            action=StudioAction.READ_AUDIT,
            binding_ref=binding_ref,
        )
        runtime = _build_runtime(auth_store, binding_ref=binding_ref)
        try:
            try:
                report = runtime.verify_backup(body.bundle)
            # Order matters: ``DisasterRecoveryError`` is a ``ValueError``, so the
            # specific handler has to come first or every DR refusal would be
            # flattened into the generic "bad request" answer.
            except DisasterRecoveryError as exc:
                # The manager refused the artifact itself: a malformed manifest, a
                # key mismatch, a bundle signed by another deployment.
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except RuntimeError as exc:
                # The runtime reports "no DR manager" as RuntimeError, which is a
                # deployment gap (503), never the caller's fault (400).
                raise HTTPException(
                    status_code=503,
                    detail="disaster_recovery_unavailable: no backup key is configured",
                ) from exc
            except ValueError as exc:
                # A bundle *name* that cannot be a name (a traversal, a blank)
                # is the caller's error and is caught before any I/O.
                log_api_failure("INVALID_REQUEST", exc)
                raise HTTPException(
                    status_code=400, detail=safe_detail("INVALID_REQUEST")
                ) from exc
            payload: dict[str, Any] = dict(report.to_dict())
            payload["project_id"] = project_id
            payload["bundle"] = body.bundle
            # ``verified`` is the whole answer; the per-field report is what lets
            # an operator see *which* check failed without opening the bundle.
            return payload
        finally:
            runtime.close()
    finally:
        auth_store.close()


@router.get("/projects/{project_id}/admin/audit")
async def read_project_admin_audit(
    project_id: str,
    x_nexus_principal_token: str | None = Header(default=None, alias="X-Nexus-Principal-Token"),
) -> dict[str, Any]:
    auth_store = get_studio_auth_store()
    try:
        actor_id, _actor_tenant = _authenticate_principal(auth_store, x_nexus_principal_token)
        binding_ref = auth_store.default_binding_for(actor_id) or ""
        _authorize(
            auth_store,
            principal_id=actor_id,
            project_id=project_id,
            action=StudioAction.READ_AUDIT,
            binding_ref=binding_ref,
        )
        return {"audit": list(auth_store.list_admin_audit(project_id=project_id))}
    finally:
        auth_store.close()


__all__ = ["get_studio_auth_store", "router"]
