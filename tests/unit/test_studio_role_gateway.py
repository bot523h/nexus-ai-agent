"""The Studio role-elevation gateway: a key that is *not* the Studio token.

Every test here runs the shipped code against real SQLite and real HMAC — no
mock, patch or stub sits on the critical path.  The only ``monkeypatch`` calls
set environment variables and the clock-free ``now`` seam, which is how a
deployment configures the gateway in production.

The matrix mirrors the threat model:

* with no gateway key the surface is operator-only and an assertion is inert;
* a key that equals the Studio token (or any other configured secret) is a
  configuration error, never a weaker-but-working mode;
* an assertion is authentic, audience-bound, short-lived, actor-bound and
  single-use, or it is refused with the status its failure class deserves;
* the grant is re-verified inside ``BEGIN IMMEDIATE`` before the nonce is
  looked up, so an actor deactivated mid-flight loses — and keeps its nonce.
"""

from __future__ import annotations

import ast
import base64
import hashlib
import hmac
import inspect
import json
import secrets
import sqlite3
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from nexus_ai_agent.api import studio_role_gateway as gateway

#: A deployment token long and varied enough to reach the key-reuse check: the
#: length/entropy floors must not be what refuses a shared secret.
TOKEN = "studio-dashboard-token-5Kq8Wm2Zx7Rv1Ub4Ne6"
#: The dedicated gateway key: 41 bytes, 24 distinct byte values.
GATEWAY_KEY = "gw-key-7a3F9c1E-b2D4e6F8-0123456789abcdef"
ACTOR = "ops-gateway"
DIGEST = hashlib.sha256(b"clip").hexdigest()


@pytest.fixture(autouse=True)
def _studio_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """One deployment per test, with a cold settings cache on both edges.

    ``get_settings`` is ``lru_cache``d: without ``cache_clear()`` a token read
    by an earlier test would leak into this one and the key-reuse audit would
    answer about the wrong deployment (503 where 401/400 is correct).
    """
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    monkeypatch.setenv("NEXUS_WORKBENCH_LEDGER", str(tmp_path / "ledger.db"))
    monkeypatch.setenv("NEXUS_WORKBENCH_CAS", str(tmp_path / "cas"))
    monkeypatch.setenv("NEXUS_WORKBENCH_PASSPORT_KEY", "api-test-passport-signing-key-9f3c1a7b")
    monkeypatch.setenv("NEXUS_ENV", "test")
    monkeypatch.setenv("NEXUS_STUDIO_REQUIRE_PROJECT_ALLOWLIST", "0")
    monkeypatch.setenv("NEXUS_STUDIO_ROLE_GATEWAY_DB", str(tmp_path / "role_gateway.db"))
    monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_operator")
    for name in (
        "NEXUS_STUDIO_ACTOR_ROLES_JSON",
        "NEXUS_STUDIO_GATEWAY_ROLE_KEY",
        "NEXUS_STUDIO_ROLE_SIGNING_KEY",
        "NEXUS_WEBHOOK_SECRET",
        "WEBHOOK_SECRET",
        "NEXUS_STUDIO_PROJECT_IDS",
    ):
        monkeypatch.delenv(name, raising=False)
    from nexus_ai_agent.config.settings import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def client() -> TestClient:
    from nexus_ai_agent.api.studio_workbench_api import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.fixture()
def enabled_gateway(monkeypatch: pytest.MonkeyPatch) -> gateway.GatewayRoleKey:
    """A correctly provisioned gateway: dedicated key + one ACTIVE admin actor."""
    monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, GATEWAY_KEY)
    gateway.register_gateway_actor(ACTOR, role="studio_admin")
    return gateway.GatewayRoleKey(GATEWAY_KEY.encode("utf-8"))


def _clip_payload() -> dict[str, str]:
    return {
        "clip_id": "c1",
        "asset_id": "asset-c1",
        "track_kind": "video",
        "source_start": "0",
        "source_duration": "2",
        "timeline_start": "0",
        "audio_offset": "0",
        "fade_in": "0",
        "fade_out": "0",
        "crossfade_law": "linear_amplitude",
        "sha256_digest": DIGEST,
    }


def _post(
    client: TestClient,
    *,
    headers: dict[str, str] | None = None,
    actor_role: str = "studio_admin",
    actor_id: str = ACTOR,
    key: str = "key-gateway",
    authenticated: bool = True,
) -> Any:
    merged: dict[str, str] = {"Authorization": f"Bearer {TOKEN}"} if authenticated else {}
    merged.update(headers or {})
    return client.post(
        "/api/studio/v2/workbench/execute-vertical-slice",
        headers=merged,
        json={
            "project_id": "proj-gateway",
            "idempotency_key": key,
            "plan": {},
            "clips": [_clip_payload()],
            "actor_id": actor_id,
            "actor_role": actor_role,
        },
    )


def _nonce() -> str:
    return secrets.token_urlsafe(18).replace("=", "")


def _assertion(
    *,
    actor_id: str = ACTOR,
    role: str = "studio_admin",
    now: int | None = None,
    iat_offset: int = 0,
    lifetime: int = 120,
    audience: str = gateway.ASSERTION_AUDIENCE,
    nonce: str | None = None,
) -> gateway.RoleAssertion:
    moment = int(gateway.clock_now()) if now is None else now
    issued = moment + iat_offset
    return gateway.RoleAssertion(
        actor_id=actor_id,
        role=role,
        issued_at=issued,
        expires_at=issued + lifetime,
        nonce=_nonce() if nonce is None else nonce,
        audience=audience,
    )


def _header(assertion: gateway.RoleAssertion, *, key_material: str = GATEWAY_KEY) -> str:
    return gateway.encode_role_assertion(
        gateway.GatewayRoleKey(key_material.encode("utf-8")), assertion
    )


class TestOperatorOnlyDefault:
    """With no gateway key there is no elevation path at all."""

    def test_no_key_means_a_valid_looking_assertion_is_ignored_and_elevation_is_403(
        self, client: TestClient, tmp_path: Path
    ) -> None:
        gateway.register_gateway_actor(ACTOR, role="studio_admin")
        header = _header(_assertion())
        assert gateway.load_gateway_role_key() is None
        response = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": header},
        )
        assert response.status_code == 403
        assert "nor signed by the deployment gateway" in response.json()["detail"]
        # Fail closed before any durable work: no ledger, no CAS.
        assert not (tmp_path / "ledger.db").exists()
        assert not (tmp_path / "cas").exists()

    def test_no_key_means_the_assertion_is_not_even_parsed(self) -> None:
        """Rule 1 is "ignored", not "validated and then dropped"."""
        assert gateway.authorize_role_elevation("not-even-an-assertion", actor_id=ACTOR) is None

    def test_the_unsigned_header_may_still_restate_the_bound_role(self, client: TestClient) -> None:
        response = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_operator"},
            actor_role="studio_operator",
            key="key-restate",
        )
        assert response.status_code == 200, response.text
        assert response.json()["decision"] == "accept"

    def test_an_absent_assertion_with_a_key_configured_is_still_no_elevation(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        assert gateway.authorize_role_elevation(None, actor_id=ACTOR) is None
        assert gateway.authorize_role_elevation("   ", actor_id=ACTOR) is None
        response = _post(client, headers={"X-Studio-Caller-Role": "studio_admin"})
        assert response.status_code == 403
        assert "nor signed by the deployment gateway" in response.json()["detail"]


class TestGatewayKeyPolicy:
    """The key is dedicated, strong, and provably not another secret."""

    def test_a_key_equal_to_the_studio_token_fails_closed_503(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, TOKEN)
        response = _post(client, headers={"X-Studio-Caller-Role": "studio_admin"})
        assert response.status_code == 503
        detail = response.json()["detail"]
        assert detail.startswith(gateway.CODE_KEY_REUSES_SECRET)
        assert "NEXUS_DASHBOARD_TOKEN" in detail
        assert TOKEN not in detail

    def test_a_key_equal_to_another_configured_secret_fails_closed_503(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_WEBHOOK_SECRET", GATEWAY_KEY)
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, GATEWAY_KEY)
        from nexus_ai_agent.config.settings import get_settings

        get_settings.cache_clear()
        with pytest.raises(HTTPException) as excinfo:
            gateway.load_gateway_role_key()
        assert excinfo.value.status_code == 503
        assert str(excinfo.value.detail).startswith(gateway.CODE_KEY_REUSES_SECRET)
        assert "NEXUS_WEBHOOK_SECRET" in str(excinfo.value.detail)

    def test_a_short_key_fails_closed_503(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, "gw-7a3F9c1E-b2D4e6F8")
        with pytest.raises(HTTPException) as excinfo:
            gateway.load_gateway_role_key()
        assert excinfo.value.status_code == 503
        assert str(excinfo.value.detail).startswith(gateway.CODE_KEY_TOO_SHORT)

    def test_a_low_entropy_key_fails_closed_503(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, "abababababababababababababababababababab")
        with pytest.raises(HTTPException) as excinfo:
            gateway.load_gateway_role_key()
        assert excinfo.value.status_code == 503
        assert str(excinfo.value.detail).startswith(gateway.CODE_KEY_LOW_ENTROPY)

    def test_a_misconfigured_key_refuses_even_without_an_assertion(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A broken key is never silently "no elevation today"."""
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, "short-key")
        response = _post(client, actor_role="studio_operator", key="key-misconfigured")
        assert response.status_code == 503
        assert response.json()["detail"].startswith(gateway.CODE_KEY_TOO_SHORT)

    def test_the_key_never_renders_itself(self) -> None:
        key = gateway.GatewayRoleKey(GATEWAY_KEY.encode("utf-8"))
        for rendered in (repr(key), str(key), f"{key}"):
            assert GATEWAY_KEY not in rendered
            assert "[redacted]" in rendered
            assert key.fingerprint in rendered
        other = gateway.GatewayRoleKey(b"another-gateway-key-0123456789abcdef")
        assert key.fingerprint != other.fingerprint
        assert key.fingerprint == gateway.GatewayRoleKey(GATEWAY_KEY.encode("utf-8")).fingerprint

    def test_the_key_is_stable_across_requests_not_random(
        self, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        first = gateway.load_gateway_role_key()
        second = gateway.load_gateway_role_key()
        assert first is not None and second is not None
        assert hmac.compare_digest(first.material, second.material)


class TestAssertionAuthenticity:
    def test_a_correct_assertion_elevates_exactly_one_request(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        header = _header(_assertion())
        elevated = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": header},
            key="key-elevated",
        )
        assert elevated.status_code == 200, elevated.text
        assert elevated.json()["decision"] == "accept"
        # The next request carries no assertion: the elevation did not stick.
        again = _post(
            client, headers={"X-Studio-Caller-Role": "studio_admin"}, key="key-elevated-2"
        )
        assert again.status_code == 403

    def test_a_forged_signature_is_403(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        assertion = _assertion()
        forged = f"{gateway.ASSERTION_VERSION}.{_header(assertion).split('.')[1]}.{'0' * 64}"
        response = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": forged},
            key="key-forged",
        )
        assert response.status_code == 403
        assert response.json()["detail"].startswith(gateway.CODE_SIGNATURE_INVALID)

    def test_an_assertion_signed_with_the_studio_token_does_not_elevate(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        """E3: the shared Studio token signs nothing the gateway will accept."""
        assertion = _assertion()
        header = _header(assertion, key_material=TOKEN)
        response = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": header},
            key="key-token-signed",
        )
        assert response.status_code == 403
        assert response.json()["detail"].startswith(gateway.CODE_SIGNATURE_INVALID)
        # And the proof that this is a *key* decision, not a format decision:
        # the very same bytes verify under the gateway key.
        assert (
            gateway.authorize_role_elevation(_header(assertion), actor_id=ACTOR) == "studio_admin"
        )

    def test_the_signature_covers_the_payload(
        self, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        honest = _assertion(role="studio_operator")
        version, payload, mac = _header(honest).split(".")
        tampered_payload = (
            base64.urlsafe_b64encode(
                gateway.RoleAssertion(
                    actor_id=honest.actor_id,
                    role="studio_admin",
                    issued_at=honest.issued_at,
                    expires_at=honest.expires_at,
                    nonce=honest.nonce,
                ).canonical_bytes()
            )
            .decode("ascii")
            .rstrip("=")
        )
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(f"{version}.{tampered_payload}.{mac}", actor_id=ACTOR)
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_SIGNATURE_INVALID)


class TestAssertionClaims:
    """Audience, window, skew, actor and role — each refused on its own."""

    def _raw(self, **kwargs: Any) -> str:
        return _header(_assertion(**kwargs))

    def test_an_expired_assertion_is_422(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        raw = self._raw(iat_offset=-600, lifetime=60)
        response = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": raw},
            key="key-expired",
        )
        assert response.status_code == 422
        assert response.json()["detail"].startswith(gateway.CODE_EXPIRED)

    def test_an_assertion_issued_in_the_future_is_422(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        raw = self._raw(iat_offset=gateway.MAX_CLOCK_SKEW_SECONDS + 5)
        response = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": raw},
            key="key-future",
        )
        assert response.status_code == 422
        assert response.json()["detail"].startswith(gateway.CODE_ISSUED_IN_FUTURE)

    def test_a_window_longer_than_the_maximum_is_422(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        raw = self._raw(lifetime=gateway.MAX_ASSERTION_LIFETIME_SECONDS + 1)
        response = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": raw},
            key="key-window",
        )
        assert response.status_code == 422
        assert response.json()["detail"].startswith(gateway.CODE_WINDOW_TOO_LONG)

    def test_a_non_positive_window_is_422(self, enabled_gateway: gateway.GatewayRoleKey) -> None:
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(self._raw(lifetime=0), actor_id=ACTOR)
        assert excinfo.value.status_code == 422
        assert str(excinfo.value.detail).startswith(gateway.CODE_WINDOW_INVALID)

    def test_an_audience_mismatch_is_422(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        raw = self._raw(audience="another-service")
        response = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": raw},
            key="key-aud",
        )
        assert response.status_code == 422
        assert response.json()["detail"].startswith(gateway.CODE_AUDIENCE_MISMATCH)

    def test_an_actor_mismatch_is_403(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        raw = self._raw(actor_id="someone-else")
        response = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": raw},
            key="key-actor",
        )
        assert response.status_code == 403
        assert response.json()["detail"].startswith(gateway.CODE_ACTOR_MISMATCH)

    def test_an_unknown_role_is_403(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        raw = self._raw(role="studio_root")
        response = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": raw},
            key="key-role",
        )
        assert response.status_code == 403
        assert response.json()["detail"].startswith(gateway.CODE_UNKNOWN_ROLE)

    def test_the_boundaries_are_exact_rationals(
        self, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        """``exp == now`` is still valid; ``iat == now + skew`` is still valid.

        The clock is carried as an exact :class:`fractions.Fraction`, so these
        boundaries are decided by integer arithmetic rather than by binary64
        rounding.
        """
        key = gateway.load_gateway_role_key()
        assert key is not None
        now = Fraction(1_700_000_000)
        assert isinstance(gateway.clock_now(), Fraction)
        at_expiry = _assertion(now=int(now) - 60, lifetime=60)
        assert gateway.verify_role_assertion(
            _header(at_expiry), actor_id=ACTOR, key=key, now=now
        ).expires_at == int(now)
        at_skew = _assertion(now=int(now), iat_offset=gateway.MAX_CLOCK_SKEW_SECONDS)
        assert (
            gateway.verify_role_assertion(
                _header(at_skew), actor_id=ACTOR, key=key, now=now
            ).issued_at
            == int(now) + gateway.MAX_CLOCK_SKEW_SECONDS
        )
        just_past = _assertion(now=int(now) - 61, lifetime=60)
        with pytest.raises(HTTPException) as expired:
            gateway.verify_role_assertion(_header(just_past), actor_id=ACTOR, key=key, now=now)
        assert str(expired.value.detail).startswith(gateway.CODE_EXPIRED)
        too_early = _assertion(now=int(now), iat_offset=gateway.MAX_CLOCK_SKEW_SECONDS + 1)
        with pytest.raises(HTTPException) as future:
            gateway.verify_role_assertion(_header(too_early), actor_id=ACTOR, key=key, now=now)
        assert str(future.value.detail).startswith(gateway.CODE_ISSUED_IN_FUTURE)


class TestMalformedAssertions:
    """Structure is a ``400``: the API's order is 401 -> 400/422 -> 403."""

    def _bad(self, raw: str) -> HTTPException:
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(raw, actor_id=ACTOR)
        return excinfo.value

    def test_the_segment_count_must_be_three(self, enabled_gateway: gateway.GatewayRoleKey) -> None:
        error = self._bad("just-a-hex-signature")
        assert error.status_code == 400
        assert str(error.detail).startswith(gateway.CODE_ASSERTION_MALFORMED)

    def test_the_version_must_be_known(self, enabled_gateway: gateway.GatewayRoleKey) -> None:
        version, payload, mac = _header(_assertion()).split(".")
        assert version == gateway.ASSERTION_VERSION
        error = self._bad(f"v1.{payload}.{mac}")
        assert error.status_code == 400
        assert "unsupported assertion version" in str(error.detail)

    def test_the_payload_must_be_base64url(self, enabled_gateway: gateway.GatewayRoleKey) -> None:
        error = self._bad(f"{gateway.ASSERTION_VERSION}.not base64!.{'a' * 64}")
        assert error.status_code == 400

    def test_the_payload_must_be_json(self, enabled_gateway: gateway.GatewayRoleKey) -> None:
        encoded = base64.urlsafe_b64encode(b"\xff\xfe not json").decode("ascii").rstrip("=")
        assert self._bad(f"{gateway.ASSERTION_VERSION}.{encoded}.{'a' * 64}").status_code == 400
        encoded_text = base64.urlsafe_b64encode(b"{not json").decode("ascii").rstrip("=")
        error = self._bad(f"{gateway.ASSERTION_VERSION}.{encoded_text}.{'a' * 64}")
        assert error.status_code == 400
        assert "not JSON" in str(error.detail)

    def test_the_payload_must_be_an_object_with_exactly_the_claim_set(
        self, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        array = base64.urlsafe_b64encode(b"[1,2]").decode("ascii").rstrip("=")
        assert "JSON object" in str(
            self._bad(f"{gateway.ASSERTION_VERSION}.{array}.{'a' * 64}").detail
        )
        extra = dict(_assertion().payload(), extra="x")
        encoded = (
            base64.urlsafe_b64encode(json.dumps(extra, sort_keys=True).encode("utf-8"))
            .decode("ascii")
            .rstrip("=")
        )
        error = self._bad(f"{gateway.ASSERTION_VERSION}.{encoded}.{'a' * 64}")
        assert error.status_code == 400
        assert "exactly" in str(error.detail)

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("actor_id", ""),
            ("role", 7),
            ("nonce", "short"),
            ("aud", "  "),
            ("iat", "1700000000"),
            ("exp", True),
        ],
    )
    def test_each_claim_has_a_type_and_a_shape(
        self, enabled_gateway: gateway.GatewayRoleKey, field: str, value: Any
    ) -> None:
        payload = dict(_assertion().payload())
        payload[field] = value
        encoded = (
            base64.urlsafe_b64encode(
                json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
            )
            .decode("ascii")
            .rstrip("=")
        )
        error = self._bad(f"{gateway.ASSERTION_VERSION}.{encoded}.{'a' * 64}")
        assert error.status_code == 400
        assert str(error.detail).startswith(gateway.CODE_ASSERTION_MALFORMED)

    def test_the_mac_must_be_sixty_four_hex_characters(
        self, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        version, payload, _ = _header(_assertion()).split(".")
        error = self._bad(f"{version}.{payload}.not-hex")
        assert error.status_code == 400
        assert "64 hex characters" in str(error.detail)

    def test_a_non_canonical_payload_is_refused(
        self, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        """The MAC covers RFC 8785 bytes, so a re-spelled payload cannot pass."""
        assertion = _assertion()
        spelled = json.dumps(assertion.payload(), sort_keys=False, indent=1).encode("utf-8")
        assert spelled != assertion.canonical_bytes()
        encoded = base64.urlsafe_b64encode(spelled).decode("ascii").rstrip("=")
        key = gateway.GatewayRoleKey(GATEWAY_KEY.encode("utf-8"))
        error = self._bad(f"{gateway.ASSERTION_VERSION}.{encoded}.{key.sign(spelled)}")
        assert error.status_code == 400
        assert str(error.detail).startswith(gateway.CODE_ASSERTION_NOT_CANONICAL)

    def test_an_unauthenticated_request_is_401_before_any_parsing(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        response = _post(
            client,
            headers={
                "X-Studio-Caller-Role": "studio_admin",
                "X-Studio-Role-Signature": "garbage",
            },
            key="key-unauth",
            authenticated=False,
        )
        assert response.status_code == 401

    def test_no_refusal_echoes_the_assertion_or_the_key(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        raw = _header(_assertion(actor_id="someone-else"))
        response = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": raw},
            key="key-echo",
        )
        assert response.status_code == 403
        body = response.text
        assert raw not in body
        assert raw.split(".")[2] not in body
        assert GATEWAY_KEY not in body


class TestInTransactionReverification:
    """Invariant 17: the ACTIVE row decides, inside ``BEGIN IMMEDIATE``."""

    def test_an_actor_deactivated_between_parsing_and_the_transaction_is_403(
        self, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        now = gateway.clock_now()
        assertion = gateway.verify_role_assertion(
            _header(_assertion()), actor_id=ACTOR, key=enabled_gateway, now=now
        )
        gateway.set_gateway_actor_status(ACTOR, "REVOKED")
        with pytest.raises(HTTPException) as excinfo:
            gateway.commit_role_assertion(assertion, now=now)
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_ACTOR_NOT_ACTIVE)
        # The refusal happened *before* the replay lookup, so the nonce was not
        # spent: reinstating the actor lets the same assertion through once.
        gateway.set_gateway_actor_status(ACTOR, "ACTIVE")
        assert gateway.commit_role_assertion(assertion, now=now) == "studio_admin"

    def test_an_actor_deactivated_mid_flight_cannot_seal_over_http(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        gateway.set_gateway_actor_status(ACTOR, "SUSPENDED")
        response = _post(
            client,
            headers={
                "X-Studio-Caller-Role": "studio_admin",
                "X-Studio-Role-Signature": _header(_assertion()),
            },
            key="key-suspended",
        )
        assert response.status_code == 403
        assert response.json()["detail"].startswith(gateway.CODE_ACTOR_NOT_ACTIVE)

    def test_an_unprovisioned_actor_cannot_elevate(
        self, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        raw = _header(_assertion(actor_id="ghost"))
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(raw, actor_id="ghost")
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_ACTOR_NOT_PROVISIONED)

    def test_the_directory_bounds_which_role_may_be_asserted(
        self, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        gateway.register_gateway_actor("ops-operator", role="studio_operator")
        raw = _header(_assertion(actor_id="ops-operator", role="studio_admin"))
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(raw, actor_id="ops-operator")
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_ACTOR_ROLE_MISMATCH)


class TestReplayLedger:
    def test_a_replayed_nonce_is_refused(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        raw = _header(_assertion())
        first = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": raw},
            key="key-replay-1",
        )
        assert first.status_code == 200, first.text
        second = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin", "X-Studio-Role-Signature": raw},
            key="key-replay-2",
        )
        assert second.status_code == 403
        assert second.json()["detail"].startswith(gateway.CODE_REPLAYED)

    def test_the_nonce_is_global_not_per_actor(
        self, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        gateway.register_gateway_actor("ops-second", role="studio_admin")
        shared = _nonce()
        assert (
            gateway.authorize_role_elevation(_header(_assertion(nonce=shared)), actor_id=ACTOR)
            == "studio_admin"
        )
        raw = _header(_assertion(actor_id="ops-second", nonce=shared))
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(raw, actor_id="ops-second")
        assert str(excinfo.value.detail).startswith(gateway.CODE_REPLAYED)

    def test_the_ledger_is_bounded_by_the_validity_window(
        self, enabled_gateway: gateway.GatewayRoleKey, tmp_path: Path
    ) -> None:
        """Rows survive their assertion and are pruned only once it is expired."""
        now = Fraction(1_700_000_000)
        spent = _assertion(now=int(now), lifetime=120)
        assert (
            gateway.authorize_role_elevation(_header(spent), actor_id=ACTOR, now=now)
            == "studio_admin"
        )
        store = str(tmp_path / "role_gateway.db")
        with sqlite3.connect(store) as probe:
            rows = probe.execute("SELECT nonce FROM studio_gateway_nonces").fetchall()
        assert [row[0] for row in rows] == [spent.nonce]
        # Still inside the window: the replay is refused, the row stays.
        with pytest.raises(HTTPException):
            gateway.authorize_role_elevation(
                _header(spent), actor_id=ACTOR, now=now + Fraction(119)
            )
        # Past the window the row is pruned by the next transaction, and the
        # assertion that carried it is refused by its own expiry anyway.
        later = _assertion(now=int(now) + 600, lifetime=60)
        assert (
            gateway.authorize_role_elevation(
                _header(later), actor_id=ACTOR, now=now + Fraction(610)
            )
            == "studio_admin"
        )
        with sqlite3.connect(store) as probe:
            remaining = probe.execute("SELECT nonce FROM studio_gateway_nonces").fetchall()
        assert [row[0] for row in remaining] == [later.nonce]
        with pytest.raises(HTTPException) as expired:
            gateway.authorize_role_elevation(
                _header(spent), actor_id=ACTOR, now=now + Fraction(610)
            )
        assert str(expired.value.detail).startswith(gateway.CODE_EXPIRED)


class TestGatewayStoreAndDirectory:
    def test_the_store_path_resolution_order(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        assert gateway.gateway_store_path("/explicit/store.db") == "/explicit/store.db"
        monkeypatch.setenv(gateway.GATEWAY_STORE_ENV, "/configured/store.db")
        assert gateway.gateway_store_path() == "/configured/store.db"
        monkeypatch.delenv(gateway.GATEWAY_STORE_ENV)
        monkeypatch.setenv("NEXUS_WORKBENCH_LEDGER", str(tmp_path / "ledger.db"))
        assert gateway.gateway_store_path() == str(tmp_path / "studio_role_gateway.db")
        monkeypatch.setenv("NEXUS_WORKBENCH_LEDGER", ":memory:")
        assert gateway.gateway_store_path().endswith("studio_role_gateway.db")
        monkeypatch.delenv("NEXUS_WORKBENCH_LEDGER")
        assert gateway.gateway_store_path().endswith("studio_role_gateway.db")

    def test_an_in_memory_store_writes_no_file(self, tmp_path: Path) -> None:
        gateway.register_gateway_actor("ops-memory", role="studio_admin", store_path=":memory:")
        assert list(tmp_path.glob("*.db")) == []

    def test_provisioning_refuses_nonsense(self) -> None:
        with pytest.raises(ValueError, match="unknown Studio role"):
            gateway.register_gateway_actor("ops-x", role="root")
        with pytest.raises(ValueError, match="unknown Studio role"):
            gateway.register_gateway_actor("ops-x", role="  ")
        with pytest.raises(ValueError, match="unknown actor status"):
            gateway.register_gateway_actor("ops-x", role="studio_admin", status="MAYBE")
        with pytest.raises(ValueError, match="actor_id must be"):
            gateway.register_gateway_actor("  ", role="studio_admin")
        with pytest.raises(ValueError, match="unknown actor status"):
            gateway.set_gateway_actor_status("ops-x", "MAYBE")

    def test_provisioning_is_an_upsert(self, enabled_gateway: gateway.GatewayRoleKey) -> None:
        gateway.register_gateway_actor(ACTOR, role="studio_operator")
        raw = _header(_assertion(role="studio_operator"))
        assert gateway.authorize_role_elevation(raw, actor_id=ACTOR) == "studio_operator"

    def test_canonicalization_failures_fail_closed(self) -> None:
        with pytest.raises(HTTPException) as excinfo:
            gateway.canonical_assertion_bytes({"actor_id": object()})
        assert excinfo.value.status_code == 503
        assert str(excinfo.value.detail).startswith(gateway.CODE_CANONICALIZATION_UNAVAILABLE)


class TestCryptoHygiene:
    """Properties of the implementation that no response body can reveal."""

    def test_the_mac_and_key_comparisons_are_constant_time(self) -> None:
        """A MAC or a key may never be compared with ``==``.

        Equality on secret-dependent bytes leaks a prefix through timing, and
        the leak is invisible from the outside: both spellings accept exactly
        the same inputs.  The guard is therefore static — the module may not
        contain an ``==``/``!=`` comparison over a MAC, a signature or key
        material, and it must still reach :func:`hmac.compare_digest` for both
        the assertion MAC and the key-reuse audit.
        """
        source = Path(gateway.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        secret_names = {"mac", "material", "other", "signature", "expected", "digest"}
        offenders: list[str] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            if not any(isinstance(op, (ast.Eq, ast.NotEq)) for op in node.ops):
                continue
            for operand in [node.left, *node.comparators]:
                if isinstance(operand, ast.Name) and operand.id in secret_names:
                    offenders.append(ast.unparse(node))
                elif (
                    isinstance(operand, ast.Call)
                    and isinstance(operand.func, ast.Attribute)
                    and operand.func.attr == "sign"
                ):
                    offenders.append(ast.unparse(node))
        assert offenders == [], f"secret material compared with ==: {offenders}"
        assert source.count("hmac.compare_digest(") >= 2

    def test_the_key_is_never_derived_per_request(self) -> None:
        """Two loads of the same configuration yield the same key, byte for byte."""
        import os

        os.environ[gateway.GATEWAY_KEY_ENV] = GATEWAY_KEY
        try:
            first = gateway.load_gateway_role_key()
            second = gateway.load_gateway_role_key()
        finally:
            del os.environ[gateway.GATEWAY_KEY_ENV]
        assert first is not None and second is not None
        assert first.material == second.material
        assert first.fingerprint == second.fingerprint


class TestResolverContract:
    """The Certification hardening agent calls this resolver; keep it stable."""

    def test_the_resolver_keeps_its_public_shape(self) -> None:
        from nexus_ai_agent.api import studio_workbench_api as api

        signature = inspect.signature(api._resolve_authoritative_role)
        parameters = list(signature.parameters.values())
        assert [p.name for p in parameters[:4]] == [
            "actor_id",
            "declared_role",
            "header_role",
            "role_signature",
        ]
        assert all(p.kind is inspect.Parameter.POSITIONAL_OR_KEYWORD for p in parameters[:4])
        assert [p.default for p in parameters[2:4]] == [None, None]
        assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in parameters[4:])
        assert all(p.default is None for p in parameters[4:])
        assert signature.return_annotation == "str"

    def test_the_resolver_still_refuses_a_read_only_bound_role(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nexus_ai_agent.api import studio_workbench_api as api

        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_viewer")
        with pytest.raises(HTTPException) as excinfo:
            api._resolve_authoritative_role("ops-viewer", "studio_viewer")
        assert excinfo.value.status_code == 403
        assert "may not seal" in str(excinfo.value.detail)

    def test_the_body_claim_must_agree_with_the_elevated_header(
        self, enabled_gateway: gateway.GatewayRoleKey, client: TestClient
    ) -> None:
        """An elevated header does not license a different body claim."""
        response = _post(
            client,
            headers={
                "X-Studio-Caller-Role": "studio_admin",
                "X-Studio-Role-Signature": _header(_assertion()),
            },
            actor_role="studio_operator",
            key="key-split-claim",
        )
        assert response.status_code == 403
        assert "bound to role 'studio_admin'" in response.json()["detail"]

    def test_a_grant_that_does_not_match_the_claim_is_refused(
        self, enabled_gateway: gateway.GatewayRoleKey, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nexus_ai_agent.api import studio_workbench_api as api

        gateway.register_gateway_actor("ops-split", role="studio_operator")
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_viewer")
        raw = _header(_assertion(actor_id="ops-split", role="studio_operator"))
        with pytest.raises(HTTPException) as excinfo:
            api._resolve_authoritative_role("ops-split", "studio_admin", "studio_admin", raw)
        assert excinfo.value.status_code == 403
        assert "the gateway assertion grants 'studio_operator'" in str(excinfo.value.detail)
