"""Branch coverage for the studio surface lane's pure-Python machinery.

The end-to-end ``tests/unit/test_studio_surface.py`` lane exercises the HTTP
routes. This file drives the units those routes delegate to directly so their
branch coverage is measured on the real implementations: the bounded
``PrincipalSessionRegistry`` (expiry + two-level eviction), the
``LoginAttemptLimiter`` (sliding window, pruning, hard ceiling), the CSRF /
session helpers, body validation and the env-resolved auth-store path.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from nexus_ai_agent.api.studio_session import CSRF_HEADER, CSRF_VALUE
from nexus_ai_agent.api.studio_surface import (
    PRINCIPAL_COOKIE,
    LoginAttemptLimiter,
    LoginRequest,
    PrincipalSessionRegistry,
    _auth_store_path,
    _client_key,
    _current_session,
    _record_login_failure,
    _require_marker,
    _too_many_attempts,
    _validated,
    login_limiter,
    session_registry,
)


# --------------------------------------------------------------------------- #
# PrincipalSessionRegistry
# --------------------------------------------------------------------------- #
def test_registry_requires_a_positive_per_principal_capacity() -> None:
    with pytest.raises(ValueError, match="max_sessions_per_principal must be positive"):
        PrincipalSessionRegistry(max_sessions_per_principal=0)


def test_registry_issue_resolve_revoke_and_clear() -> None:
    reg = PrincipalSessionRegistry(ttl_seconds=60, clock=lambda: 1000.0)
    first = reg.issue(principal_id="a", tenant_id="t", token="tok-1")
    second = reg.issue(principal_id="a", tenant_id="t", token="tok-2")
    assert reg.resolve(first.session_id) is first
    assert reg.resolve(second.session_id) is second
    assert len(reg) == 2

    reg.revoke(first.session_id)
    assert reg.resolve(first.session_id) is None
    assert reg.resolve("does-not-exist") is None
    assert reg.resolve("") is None
    assert reg.resolve(None) is None

    # revoke of a missing / empty id is a no-op
    reg.revoke("")
    reg.revoke(None)
    assert len(reg) == 1

    reg.clear()
    assert len(reg) == 0


def test_registry_expires_sessions_on_access() -> None:
    now = 1000.0
    reg = PrincipalSessionRegistry(ttl_seconds=60, clock=lambda: now)
    record = reg.issue(principal_id="a", tenant_id="t", token="tok")
    assert reg.resolve(record.session_id) is not None

    now = 1061.0  # past the 60s TTL
    assert reg.resolve(record.session_id) is None
    assert len(reg) == 0


def test_registry_evicts_a_principals_own_oldest_first() -> None:
    # per-principal capacity 1: the second issue must evict the first
    reg = PrincipalSessionRegistry(ttl_seconds=60, max_sessions_per_principal=1, clock=lambda: 1.0)
    first = reg.issue(principal_id="a", tenant_id="t", token="tok-1")
    second = reg.issue(principal_id="a", tenant_id="t", token="tok-2")
    assert reg.resolve(first.session_id) is None
    assert reg.resolve(second.session_id) is second
    # another principal is untouched by a's eviction
    other = reg.issue(principal_id="b", tenant_id="t", token="tok-3")
    assert reg.resolve(other.session_id) is other


def test_registry_evicts_the_oldest_session_at_global_capacity() -> None:
    # global capacity 2: a third principal must evict the globally oldest session
    now = 1000.0
    reg = PrincipalSessionRegistry(
        ttl_seconds=60, capacity=2, max_sessions_per_principal=5, clock=lambda: now
    )
    first = reg.issue(principal_id="a", tenant_id="t", token="tok-1")
    reg.issue(principal_id="b", tenant_id="t", token="tok-2")
    reg.issue(principal_id="c", tenant_id="t", token="tok-3")
    # the oldest (a) is evicted to make room for c
    assert reg.resolve(first.session_id) is None
    assert len(reg) == 2


# --------------------------------------------------------------------------- #
# LoginAttemptLimiter
# --------------------------------------------------------------------------- #
def test_limiter_rejects_invalid_configuration() -> None:
    with pytest.raises(ValueError, match="max_failures must be positive"):
        LoginAttemptLimiter(max_failures=0)
    with pytest.raises(ValueError, match="window_seconds must be positive"):
        LoginAttemptLimiter(window_seconds=0)
    with pytest.raises(ValueError, match="max_tracked_keys must be positive"):
        LoginAttemptLimiter(max_tracked_keys=0)


def test_limiter_free_until_the_budget_is_exhausted() -> None:
    limiter = LoginAttemptLimiter(max_failures=3, window_seconds=60)
    assert limiter.check("ip", now=100.0) is None
    limiter.record_failure("ip", now=100.0)
    limiter.record_failure("ip", now=101.0)
    assert limiter.check("ip", now=102.0) is None
    limiter.record_failure("ip", now=102.0)
    wait = limiter.check("ip", now=102.0)
    assert wait is not None and wait > 0


def test_limiter_reports_the_true_wait_until_the_oldest_failure_expires() -> None:
    limiter = LoginAttemptLimiter(max_failures=2, window_seconds=10)
    limiter.record_failure("ip", now=100.0)
    limiter.record_failure("ip", now=101.0)
    # oldest failure at t=100 expires at t=110; the wait shrinks to the truth
    assert limiter.check("ip", now=104.0) == pytest.approx(6.0)
    assert limiter.check("ip", now=109.0) == pytest.approx(1.0)
    # at t=110 the t=100 stamp is pruned (stamp must be strictly > cutoff),
    # leaving one failure below the budget -> free again
    assert limiter.check("ip", now=110.0) is None
    assert limiter.check("ip", now=120.0) is None


def test_limiter_prunes_stale_failures_on_every_touch() -> None:
    limiter = LoginAttemptLimiter(max_failures=2, window_seconds=5)
    limiter.record_failure("ip", now=100.0)
    # past the window, the bucket is pruned and the key is free again
    assert limiter.check("ip", now=120.0) is None
    assert limiter.tracked_keys() == 0


def test_limiter_record_success_clears_the_bucket() -> None:
    limiter = LoginAttemptLimiter(max_failures=2, window_seconds=60)
    limiter.record_failure("ip", now=1.0)
    limiter.record_failure("ip", now=2.0)
    assert limiter.check("ip", now=3.0) is not None
    limiter.record_success("ip")
    assert limiter.check("ip", now=3.0) is None
    limiter.record_success("unknown-key")  # missing bucket is a no-op


def test_limiter_clear_forgets_every_bucket() -> None:
    limiter = LoginAttemptLimiter(max_failures=2, window_seconds=60)
    limiter.record_failure("ip", now=1.0)
    limiter.record_failure("ip", now=2.0)
    assert limiter.tracked_keys() == 1
    limiter.clear()
    assert limiter.tracked_keys() == 0


def test_limiter_evicts_oldest_keys_at_the_hard_ceiling() -> None:
    # max_tracked_keys=2: a write that reaches the ceiling evicts the oldest
    # bucket first, so the ceiling is a hard bound, never exceeded.
    limiter = LoginAttemptLimiter(max_failures=1, window_seconds=600, max_tracked_keys=2)
    limiter.record_failure("a", now=1.0)
    assert limiter.tracked_keys() == 1
    limiter.record_failure("b", now=2.0)
    # reaching the ceiling evicts the oldest ("a"), leaving one bucket
    assert limiter.tracked_keys() == 1
    assert limiter.check("a", now=3.0) is None
    limiter.record_failure("c", now=3.0)
    # "b" is now the oldest and is evicted to make room for "c"
    assert limiter.tracked_keys() == 1
    assert limiter.check("b", now=4.0) is None


def test_module_level_limiter_and_registry_are_usable_singletons() -> None:
    login_limiter.clear()
    session_registry.clear()
    _record_login_failure("probe-key")
    assert login_limiter.tracked_keys() == 1
    login_limiter.record_success("probe-key")
    assert login_limiter.tracked_keys() == 0
    session_registry.clear()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _fake_request(*, host: str | None, headers: dict[str, str] | None = None) -> Any:
    class _Client:
        def __init__(self, host: str | None) -> None:
            self.host = host

    class _Req:
        def __init__(self) -> None:
            self.client = _Client(host)
            self._headers = headers or {}
            self.cookies: dict[str, str] = {}

        def headers_get(self, key: str) -> str | None:
            return self._headers.get(key)

    req = _Req()
    req.headers = req._headers
    return req


def test_client_key_uses_the_transport_peer() -> None:
    assert _client_key(_fake_request(host="203.0.113.7")) == "203.0.113.7"
    # no transport peer -> one shared "local" bucket
    assert _client_key(_fake_request(host=None)) == "local"


def test_too_many_attempts_is_a_flat_429_with_retry_after() -> None:
    response = _too_many_attempts(5.5)
    assert response.status_code == 429
    assert response.body  # JSONResponse materialised
    # retry_after rounds up to the next whole second, floored at 1
    assert response.headers["Retry-After"] == "6"
    small = _too_many_attempts(0.1)
    assert small.headers["Retry-After"] == "1"


def test_require_marker_refuses_a_missing_or_wrong_marker() -> None:
    # the correct marker passes
    assert _require_marker(_fake_request(host="x", headers={CSRF_HEADER: CSRF_VALUE})) is None
    with pytest.raises(HTTPException) as exc:
        _require_marker(_fake_request(host="x", headers={CSRF_HEADER: "0"}))
    assert exc.value.status_code == 403
    assert exc.value.detail == "missing request marker"
    with pytest.raises(HTTPException) as exc:
        _require_marker(_fake_request(host="x", headers={}))
    assert exc.value.status_code == 403
    assert exc.value.detail == "missing request marker"


def test_current_session_raises_when_no_cookie_resolves() -> None:
    with pytest.raises(HTTPException) as exc:
        _current_session(_fake_request(host="x"))
    assert exc.value.status_code == 401
    assert exc.value.detail == "studio app session required"

    session_registry.clear()
    record = session_registry.issue(principal_id="a", tenant_id="t", token="tok")
    req = _fake_request(host="x")
    req.cookies = {PRINCIPAL_COOKIE: record.session_id}
    assert _current_session(req) is record
    session_registry.clear()


def test_validated_passes_valid_bodies_and_422s_invalid_ones() -> None:
    assert _validated(LoginRequest, {"principal_token": "a-very-long-token"}).principal_token == (
        "a-very-long-token"
    )
    with pytest.raises(HTTPException) as exc:
        _validated(LoginRequest, {"principal_token": "short"})
    assert exc.value.status_code == 422
    assert exc.value.detail.startswith("invalid request body:")


def test_login_request_rejects_extra_fields_and_short_tokens() -> None:
    with pytest.raises(ValidationError):
        LoginRequest(principal_token="a-very-long-token", extra_field="x")
    with pytest.raises(ValidationError):
        LoginRequest(principal_token="short")


def test_auth_store_path_honours_the_configured_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NEXUS_STUDIO_AUTH_DB", str(tmp_path / "auth.sqlite3"))
    assert _auth_store_path() == tmp_path / "auth.sqlite3"

    monkeypatch.delenv("NEXUS_STUDIO_AUTH_DB")
    monkeypatch.setenv("NEXUS_STUDIO_WORKSPACE_ROOT", str(tmp_path / "ws"))
    assert _auth_store_path() == tmp_path / "ws" / "queue" / "studio_auth.sqlite3"

    monkeypatch.delenv("NEXUS_STUDIO_WORKSPACE_ROOT")
    assert _auth_store_path() == Path("workspace") / "queue" / "studio_auth.sqlite3"
