"""Branch coverage for ``studio_ibpc``'s boundary helpers and request models.

The full IBPC route handlers build a unified runtime and are exercised end to
end by the surface lane. This file drives the pure boundary logic those routes
delegate to directly so it is measured on the real implementation: the JSON
operation normaliser, the project-scope resolver, the id/project validators,
the auth/authorize helpers and every request model's validation arms.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from nexus_ai_agent.adapters.studio_principal_auth import (
    StudioPrincipalAuthStore,
)
from nexus_ai_agent.api import studio_ibpc
from nexus_ai_agent.api.studio_ibpc import (
    ApproveTurnRequest,
    BindChannelRequest,
    GrantConsentRequest,
    GrantMembershipRequest,
    OpenSessionRequest,
    RegisterPrincipalRequest,
    RevokeConsentRequest,
    SubmitTurnRequest,
    _authenticate_principal,
    _authorize,
    _authorize_owner_mutation,
    _normalise_operations,
    _require_authenticated,
    _require_valid_project_id,
    _resolve_scoped_project_id,
    _studio_authorized_asset_root,
    _studio_workspace_root,
    get_studio_auth_store,
)
from nexus_ai_agent.nagar.ibpc.authority import StudioAction, StudioRole
from nexus_ai_agent.nagar.ibpc.models import DataCategory, PrivacyMode, ProcessingScope


@pytest.fixture()
def auth_store(tmp_path: Path) -> StudioPrincipalAuthStore:
    """A real (empty) principal store on a writable temp path."""
    return StudioPrincipalAuthStore(tmp_path / "ad6-auth.sqlite3")


# --------------------------------------------------------------------------- #
# _normalise_operations
# --------------------------------------------------------------------------- #
def test_normalise_operations_translates_spans_and_deltas() -> None:
    ops = [
        {"span": [1, 2], "deltas": [3, 4], "other": "keep"},
        {"span": (5, 6), "deltas": (7, 8)},  # already a tuple -> untouched
        {"span": [1, 2, 3]},  # wrong length -> left as a list
        {"deltas": "not-a-list"},
    ]
    result = _normalise_operations(ops)
    assert result[0]["span"] == (1, 2)
    assert result[0]["deltas"] == (3, 4)
    assert result[0]["other"] == "keep"
    assert result[1]["span"] == (5, 6)
    assert result[1]["deltas"] == (7, 8)
    assert result[2]["span"] == [1, 2, 3]
    assert result[3]["deltas"] == "not-a-list"


def test_normalise_operations_copies_so_the_input_is_not_mutated() -> None:
    original = [{"span": [1, 2]}]
    _normalise_operations(original)
    assert original[0]["span"] == [1, 2]


# --------------------------------------------------------------------------- #
# _resolve_scoped_project_id
# --------------------------------------------------------------------------- #
def test_scope_resolver_prefers_body_then_query_then_raises() -> None:
    assert _resolve_scoped_project_id("body", None) == "body"
    assert _resolve_scoped_project_id(None, "query") == "query"
    # the equal case resolves without raising
    assert _resolve_scoped_project_id("same", "same") == "same"
    with pytest.raises(HTTPException) as exc:
        _resolve_scoped_project_id("body", "query")
    assert "conflicting_project_scope_parameters" in exc.value.detail


def test_scope_resolver_strips_whitespace() -> None:
    assert _resolve_scoped_project_id("  body  ", None) == "body"
    assert _resolve_scoped_project_id(None, "  query  ") == "query"
    with pytest.raises(HTTPException) as exc:
        _resolve_scoped_project_id(" body ", "query")
    assert "conflicting_project_scope_parameters" in exc.value.detail


def test_scope_resolver_both_empty_is_empty() -> None:
    assert _resolve_scoped_project_id(None, None) == ""
    assert _resolve_scoped_project_id("   ", "  ") == ""


# --------------------------------------------------------------------------- #
# id / project validators
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("pid", ["proj-a", "proj_1", "a", "x:y", "A-9_z.:-"])
def test_require_valid_project_id_accepts_well_formed(pid: str) -> None:
    assert _require_valid_project_id(pid) is None


@pytest.mark.parametrize("pid", ["", "-lead", "_lead", " has space", "proj\nid", "a" * 129])
def test_require_valid_project_id_rejects_malformed(pid: str) -> None:
    with pytest.raises(HTTPException) as exc:
        _require_valid_project_id(pid)
    assert exc.value.status_code == 400
    assert exc.value.detail == "invalid project_id"


def test_authorize_rejects_a_malformed_project_id_before_any_auth(
    auth_store: StudioPrincipalAuthStore,
) -> None:
    store = auth_store
    with pytest.raises(HTTPException) as exc:
        _authorize(
            store,
            principal_id="p",
            project_id="bad id",
            action=StudioAction.READ_SESSION,
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == "invalid project_id"


def test_authorize_maps_authorization_denial_to_403(
    auth_store: StudioPrincipalAuthStore,
) -> None:
    store = auth_store
    with pytest.raises(HTTPException) as exc:
        _authorize(
            store,
            principal_id="nobody",
            project_id="proj-a",
            action=StudioAction.READ_SESSION,
        )
    assert exc.value.status_code == 403


def test_authenticate_principal_maps_auth_failure_to_401(
    auth_store: StudioPrincipalAuthStore,
) -> None:
    store = auth_store
    with pytest.raises(HTTPException) as exc:
        _authenticate_principal(store, None)
    assert exc.value.status_code == 401


def test_require_authenticated_is_auth_first(
    auth_store: StudioPrincipalAuthStore,
) -> None:
    store = auth_store
    with pytest.raises(HTTPException) as exc:
        _require_authenticated(store, None)
    assert exc.value.status_code == 401


def test_authorize_owner_mutation_requires_a_project(
    auth_store: StudioPrincipalAuthStore,
) -> None:
    store = auth_store
    with pytest.raises(HTTPException) as exc:
        _authorize_owner_mutation(store, actor_id="p", project_id=None)
    assert exc.value.status_code == 403
    assert exc.value.detail == "project_scope_required"


# --------------------------------------------------------------------------- #
# workspace / asset root / auth store
# --------------------------------------------------------------------------- #
def test_workspace_root_honours_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_STUDIO_WORKSPACE_ROOT", "/srv/ws")
    assert _studio_workspace_root() == Path("/srv/ws")
    monkeypatch.delenv("NEXUS_STUDIO_WORKSPACE_ROOT")
    assert _studio_workspace_root() == Path("workspace")


def test_authorized_asset_root_honours_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_STUDIO_ASSET_ROOT", "/srv/assets")
    assert _studio_authorized_asset_root() == Path("/srv/assets")
    monkeypatch.delenv("NEXUS_STUDIO_ASSET_ROOT")
    # falls back to the workspace root
    monkeypatch.setenv("NEXUS_STUDIO_WORKSPACE_ROOT", "/srv/ws")
    assert _studio_authorized_asset_root() == Path("/srv/ws")


def test_get_studio_auth_store_uses_env_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NEXUS_STUDIO_AUTH_DB", str(tmp_path / "auth.sqlite3"))
    store = get_studio_auth_store()
    assert isinstance(store, StudioPrincipalAuthStore)
    store.close()


def test_runtime_store_names_honours_authority_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NEXUS_STUDIO_AUTHORITY_DB", raising=False)
    names = studio_ibpc._runtime_store_names()
    assert "authority" in names
    monkeypatch.setenv("NEXUS_STUDIO_AUTHORITY_DB", "/srv/ws/custom_authority.sqlite3")
    overridden = studio_ibpc._runtime_store_names()
    assert overridden["authority"] == "custom_authority.sqlite3"


# --------------------------------------------------------------------------- #
# Request model validation arms
# --------------------------------------------------------------------------- #
def test_open_session_request_validation() -> None:
    minimal = OpenSessionRequest()
    assert minimal.tenant_id is None
    assert minimal.user_id == 1 and minimal.chat_id == 1
    assert minimal.privacy_mode is PrivacyMode.LOCAL_VAULT
    with pytest.raises(ValidationError):
        OpenSessionRequest(user_id=-1)
    with pytest.raises(ValidationError):
        OpenSessionRequest(tenant_id="")
    with pytest.raises(ValidationError):
        OpenSessionRequest(extra_field=1)


def test_submit_turn_request_validation() -> None:
    ok = SubmitTurnRequest(
        turn_id="t1",
        sequence_number=1,
        text="hello",
        asset_id="a1",
        source_path="/src/a.mp4",
    )
    assert ok.idempotency_key is None
    with pytest.raises(ValidationError):
        SubmitTurnRequest(turn_id="t1", sequence_number=0, text="x", asset_id="a", source_path="s")
    with pytest.raises(ValidationError):
        SubmitTurnRequest(turn_id="", sequence_number=1, text="x", asset_id="a", source_path="s")
    with pytest.raises(ValidationError):
        SubmitTurnRequest(turn_id="t1", sequence_number=1, text="", asset_id="a", source_path="s")


def test_approve_turn_request_requires_approval_id() -> None:
    ApproveTurnRequest(approval_id="ap-1")
    with pytest.raises(ValidationError):
        ApproveTurnRequest(approval_id="")


def test_grant_and_revoke_consent_request_validation() -> None:
    grant = GrantConsentRequest(
        mode=PrivacyMode.LOCAL_VAULT,
        processing_scope=ProcessingScope.LOCAL_PROCESSING,
        data_category=DataCategory.VIDEO,
    )
    assert grant.provider_id == "" and grant.expires_at_utc == ""
    with pytest.raises(ValidationError):
        GrantConsentRequest(mode="not-a-mode", processing_scope=ProcessingScope.LOCAL_PROCESSING)
    assert RevokeConsentRequest().reason == "user_revoked"
    assert RevokeConsentRequest(reason="policy").reason == "policy"


def test_grant_membership_request_validation() -> None:
    GrantMembershipRequest(principal_id="p1", role=StudioRole.OWNER)
    with pytest.raises(ValidationError):
        GrantMembershipRequest(principal_id="", role=StudioRole.OWNER)
    with pytest.raises(ValidationError):
        GrantMembershipRequest(principal_id="p1", role="owner")


def test_register_principal_request_validation() -> None:
    RegisterPrincipalRequest(principal_id="p1", raw_token="a-very-long-token")
    with pytest.raises(ValidationError):
        RegisterPrincipalRequest(principal_id="p1", raw_token="short")
    with pytest.raises(ValidationError):
        RegisterPrincipalRequest(principal_id="", raw_token="a-very-long-token")


def test_bind_channel_request_validation() -> None:
    req = BindChannelRequest(channel="studio", external_subject="sub-1")
    assert req.user_id == 0 and req.chat_id == 0 and req.binding_ref is None
    with pytest.raises(ValidationError):
        BindChannelRequest(channel="", external_subject="sub-1")
    with pytest.raises(ValidationError):
        BindChannelRequest(channel="studio", external_subject="", user_id=-1)
