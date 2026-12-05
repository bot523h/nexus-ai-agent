"""Coverage: the env-driven branches of ``_enforce_optional_principal_rbac``.

The function's decision tree is driven entirely by environment variables and the
presence of a principal token; the non-production arms that skip RBAC are the
ones the integration suites never reach because they always run with a configured
auth store.  These tests drive each arm directly.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from nexus_ai_agent.api.studio import _enforce_optional_principal_rbac


def _request(token: str | None = None, method: str = "GET") -> object:
    headers = {} if token is None else {"x-nexus-principal-token": token}
    return type(
        "_Request",
        (),
        {"headers": headers, "scope": {"method": method}},
    )()


def _clear_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "NEXUS_ENV",
        "NEXUS_STUDIO_REQUIRE_PRINCIPAL",
        "NEXUS_STUDIO_ALLOW_UNAUTHENTICATED_PRINCIPAL",
        "NEXUS_STUDIO_RBAC_OPT_OUT",
        "NEXUS_STUDIO_AUTH_DB",
        "NEXUS_STUDIO_WORKSPACE_ROOT",
    ):
        monkeypatch.delenv(var, raising=False)


def test_non_production_without_token_or_auth_skips_rbac(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    # No token, no auth store configured, no require flag -> returns early.
    _enforce_optional_principal_rbac("proj-a", _request())


def test_non_production_opt_out_without_token_skips_rbac(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("NEXUS_STUDIO_RBAC_OPT_OUT", "1")
    _enforce_optional_principal_rbac("proj-a", _request())


def test_non_production_require_flag_zero_skips_rbac(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("NEXUS_STUDIO_REQUIRE_PRINCIPAL", "0")
    _enforce_optional_principal_rbac("proj-a", _request(token="tok"))


def test_production_opt_out_is_forbidden(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("NEXUS_ENV", "production")
    monkeypatch.setenv("NEXUS_STUDIO_RBAC_OPT_OUT", "1")
    with pytest.raises(HTTPException) as exc:
        _enforce_optional_principal_rbac("proj-a", _request(token="tok"))
    assert exc.value.status_code == 403
    assert "forbidden in production" in exc.value.detail


def test_production_without_token_or_auth_is_401(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("NEXUS_ENV", "production")
    with pytest.raises(HTTPException) as exc:
        _enforce_optional_principal_rbac("proj-a", _request())
    assert exc.value.status_code == 401
    assert "required in production" in exc.value.detail


def test_production_without_auth_store_configured_is_401(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_env(monkeypatch)
    monkeypatch.setenv("NEXUS_ENV", "production")
    # A token is present but no auth DB is configured anywhere.
    with pytest.raises(HTTPException) as exc:
        _enforce_optional_principal_rbac("proj-a", _request(token="tok"))
    assert exc.value.status_code == 401


def test_non_production_with_auth_configured_and_token_reaches_store(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    """With an auth DB configured and a token, the function reaches the store.

    The store path is monkeypatched so no real auth DB is needed; the point is to
    cover the branch that does *not* return early and the POST/GET action split.
    """
    from nexus_ai_agent.adapters.studio_principal_auth import (
        PrincipalAuthenticationError,
    )

    _clear_env(monkeypatch)
    auth_db = tmp_path / "studio_auth.sqlite3"
    auth_db.write_text("placeholder")  # make is_file() true
    monkeypatch.setenv("NEXUS_STUDIO_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("NEXUS_STUDIO_AUTH_DB", str(auth_db))

    class _Store:
        def authenticate_token(self, token: str) -> str:
            if token == "bad":
                raise PrincipalAuthenticationError("invalid token")
            return "principal-1"

        def default_binding_for(self, principal_id: str) -> str:
            return "binding-1"

        def close(self) -> None:
            pass

    monkeypatch.setattr("nexus_ai_agent.api.studio_ibpc.get_studio_auth_store", lambda: _Store())
    from nexus_ai_agent.nagar.ibpc.authority import StudioAction

    class _Authorizer:
        def __init__(self, store: object) -> None:
            pass

        def authorize_action(
            self, *, principal_id: str, project_id: str, action: object, binding_ref: str
        ) -> None:
            assert action in (StudioAction.SUBMIT_INTENT, StudioAction.READ_JOB)

    monkeypatch.setattr(
        "nexus_ai_agent.adapters.studio_principal_auth.ProjectMembershipAuthorizer",
        _Authorizer,
    )
    # GET -> READ_JOB
    _enforce_optional_principal_rbac("proj-a", _request(token="good", method="GET"))
    # POST -> SUBMIT_INTENT
    _enforce_optional_principal_rbac("proj-a", _request(token="good", method="POST"))


def test_non_production_auth_store_rejects_bad_token_is_401(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from nexus_ai_agent.adapters.studio_principal_auth import (
        PrincipalAuthenticationError,
    )

    _clear_env(monkeypatch)
    auth_db = tmp_path / "studio_auth.sqlite3"
    auth_db.write_text("placeholder")
    monkeypatch.setenv("NEXUS_STUDIO_AUTH_DB", str(auth_db))

    class _Store:
        def authenticate_token(self, token: str) -> str:
            raise PrincipalAuthenticationError("bad token")

        def default_binding_for(self, principal_id: str) -> str:
            return ""

        def close(self) -> None:
            pass

    monkeypatch.setattr("nexus_ai_agent.api.studio_ibpc.get_studio_auth_store", lambda: _Store())
    with pytest.raises(HTTPException) as exc:
        _enforce_optional_principal_rbac("proj-a", _request(token="bad"))
    assert exc.value.status_code == 401


def test_non_production_authorization_denied_is_403(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from nexus_ai_agent.nagar.ibpc.authority import (
        StudioAuthorizationDecision,
        StudioAuthorizationError,
    )

    _clear_env(monkeypatch)
    auth_db = tmp_path / "studio_auth.sqlite3"
    auth_db.write_text("placeholder")
    monkeypatch.setenv("NEXUS_STUDIO_AUTH_DB", str(auth_db))

    class _Store:
        def authenticate_token(self, token: str) -> str:
            return "principal-1"

        def default_binding_for(self, principal_id: str) -> str:
            return "binding-1"

        def close(self) -> None:
            pass

    monkeypatch.setattr("nexus_ai_agent.api.studio_ibpc.get_studio_auth_store", lambda: _Store())

    decision = StudioAuthorizationDecision(
        allowed=False,
        principal_id="principal-1",
        project_id="proj-a",
        role="member",
        action="read_job",
        reason="not a member",
    )

    class _Authorizer:
        def __init__(self, store: object) -> None:
            pass

        def authorize_action(self, **kwargs: object) -> None:
            raise StudioAuthorizationError(decision)

    monkeypatch.setattr(
        "nexus_ai_agent.adapters.studio_principal_auth.ProjectMembershipAuthorizer",
        _Authorizer,
    )
    with pytest.raises(HTTPException) as exc:
        _enforce_optional_principal_rbac("proj-a", _request(token="good"))
    assert exc.value.status_code == 403
