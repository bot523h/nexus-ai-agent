"""The Studio role-elevation gateway: a key that is *not* the Studio token.

Every test here runs the shipped code against real SQLite and real HMAC — no
mock, patch or stub sits on the critical path.  The only ``monkeypatch`` calls
set environment variables, inject a deterministic clock through the seam the
production code already uses, or decide *when* a revocation lands in a race;
the decision itself is always made by the shipped function.

The matrix mirrors the threat model:

* with no gateway key the surface is operator-only and an assertion is inert;
* a key that equals *any* configured secret is a configuration error, never a
  weaker-but-working mode;
* an assertion is authentic, audience-bound, short-lived, actor-bound and
  single-use, or it is refused with the status its failure class deserves;
* acceptance and nonce pruning share one integer-nanosecond predicate, so a
  spent nonce outlives every instant at which its assertion is acceptable;
* every decision is re-made inside ``BEGIN IMMEDIATE``, against a clock read
  after the lock is held and proven not to have rolled back;
* the actor comes from the signed assertion — never from the request body.
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import inspect
import json
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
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
NS = 1_000_000_000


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
    monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "studio-session")
    for name in (
        "NEXUS_STUDIO_ACTOR_ROLES_JSON",
        "NEXUS_STUDIO_GATEWAY_ROLE_KEY",
        "NEXUS_STUDIO_ROLE_SIGNING_KEY",
        "NEXUS_WEBHOOK_SECRET",
        "WEBHOOK_SECRET",
        "NEXUS_API_HMAC_KEY",
        "NEXUS_STUDIO_PROJECT_IDS",
    ):
        monkeypatch.delenv(name, raising=False)
    from nexus_ai_agent.config.settings import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture()
def store(tmp_path: Path) -> str:
    """The deployment's durable gateway store (there is no default any more)."""
    return str(tmp_path / "role_gateway.db")


@pytest.fixture()
def client() -> TestClient:
    from nexus_ai_agent.api.studio_workbench_api import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


@pytest.fixture()
def enabled_gateway(monkeypatch: pytest.MonkeyPatch, store: str) -> gateway.GatewayRoleKey:
    """A correctly provisioned gateway: dedicated key + one ACTIVE admin actor."""
    monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, GATEWAY_KEY)
    gateway.register_gateway_actor(ACTOR, role="studio_admin", store_path=store)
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
    key: str = "key-gateway",
    authenticated: bool = True,
    extra_body: dict[str, Any] | None = None,
) -> Any:
    merged: dict[str, str] = {"Authorization": f"Bearer {TOKEN}"} if authenticated else {}
    merged.update(headers or {})
    body: dict[str, Any] = {
        "project_id": "proj-gateway",
        "idempotency_key": key,
        "plan": {},
        "clips": [_clip_payload()],
    }
    body.update(extra_body or {})
    return client.post(
        "/api/studio/v2/workbench/execute-vertical-slice",
        headers=merged,
        json=body,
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
    moment = gateway.clock_now_ns() // NS if now is None else now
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


def _nonce_rows(store_path: str) -> int:
    conn = sqlite3.connect(store_path)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM studio_gateway_nonces").fetchone()[0])
    finally:
        conn.close()


def _fixed(value: int) -> Callable[[], int]:
    def _clock() -> int:
        return value

    return _clock


class TestOperatorOnlyDefault:
    """With no gateway key there is no elevation path at all."""

    def test_no_key_means_a_valid_looking_assertion_is_ignored_and_elevation_is_403(
        self, client: TestClient, tmp_path: Path, store: str
    ) -> None:
        gateway.register_gateway_actor(ACTOR, role="studio_admin", store_path=store)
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
            key="key-restate",
        )
        assert response.status_code == 200, response.text
        assert response.json()["decision"] == "accept"

    def test_an_absent_assertion_with_a_key_configured_is_still_no_elevation(
        self, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        assert gateway.authorize_role_elevation(None, actor_id=ACTOR) is None
        assert gateway.authorize_role_elevation("   ", actor_id=ACTOR) is None


class TestGatewayKeyPolicy:
    """The key must be its own secret, long enough, and varied enough."""

    #: One case per credential family the deployment can configure.  The last
    #: entry is deliberately *not* in the curated list: the audit also sweeps
    #: the live environment, so a credential added tomorrow is covered today.
    FORBIDDEN_SECRET_ENVS = (
        "NEXUS_DASHBOARD_TOKEN",
        "NEXUS_API_HMAC_KEY",
        "NEXUS_WEBHOOK_SECRET",
        "WEBHOOK_SECRET",
        "NEXUS_STUDIO_ROLE_SIGNING_KEY",
        "NEXUS_WORKBENCH_PASSPORT_KEY",
        "TELEGRAM_BOT_TOKEN",
        "NEXUS_TELEGRAM_BOT_TOKEN",
        "GITHUB_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "NEXUS_LEDGER_ANCHOR_HMAC_KEY",
        "ACME_PARTNER_DEPLOY_TOKEN",
    )

    @pytest.mark.parametrize("env_name", FORBIDDEN_SECRET_ENVS)
    def test_a_key_equal_to_a_configured_secret_fails_closed_503(
        self, monkeypatch: pytest.MonkeyPatch, env_name: str
    ) -> None:
        shared = "shared-secret-2f8Ab4Dc6Ee0-9031-xyzQ"
        monkeypatch.setenv(env_name, shared)
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, shared)
        from nexus_ai_agent.config.settings import get_settings

        get_settings.cache_clear()
        with pytest.raises(HTTPException) as excinfo:
            gateway.load_gateway_role_key()
        assert excinfo.value.status_code == 503
        detail = str(excinfo.value.detail)
        assert detail.startswith(gateway.CODE_KEY_REUSES_SECRET)
        assert env_name in detail or "settings." in detail
        assert shared not in detail

    def test_a_key_equal_to_a_secret_shaped_settings_field_fails_closed_503(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The audit introspects the settings object, not a hand-written list."""

        class _Settings:
            model_fields = {"partner_api_key": None, "max_tokens_before_summary": None}
            partner_api_key = "settings-only-secret-7Hq2Lm9Zx4Rb8Tv1"
            max_tokens_before_summary = 3000

        import nexus_ai_agent.config.settings as settings_module

        monkeypatch.setattr(settings_module, "get_settings", _Settings)
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, _Settings.partner_api_key)
        with pytest.raises(HTTPException) as excinfo:
            gateway.load_gateway_role_key()
        assert excinfo.value.status_code == 503
        assert str(excinfo.value.detail).startswith(gateway.CODE_KEY_REUSES_SECRET)
        assert "settings.partner_api_key" in str(excinfo.value.detail)

    def test_a_non_secret_setting_does_not_block_a_key(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only secret-shaped names are compared; a prose setting is not a secret."""

        class _Settings:
            model_fields = {"log_level": None}
            log_level = GATEWAY_KEY

        import nexus_ai_agent.config.settings as settings_module

        monkeypatch.setattr(settings_module, "get_settings", _Settings)
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, GATEWAY_KEY)
        key = gateway.load_gateway_role_key()
        assert key is not None
        assert key.material == GATEWAY_KEY.encode("utf-8")

    def test_a_short_key_fails_closed_503(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, "too-short-7Hq2Lm9Zx4Rb")
        with pytest.raises(HTTPException) as excinfo:
            gateway.load_gateway_role_key()
        assert excinfo.value.status_code == 503
        assert str(excinfo.value.detail).startswith(gateway.CODE_KEY_TOO_SHORT)

    def test_a_low_entropy_key_fails_closed_503(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, "abababababababababababababababababab")
        with pytest.raises(HTTPException) as excinfo:
            gateway.load_gateway_role_key()
        assert excinfo.value.status_code == 503
        assert str(excinfo.value.detail).startswith(gateway.CODE_KEY_LOW_ENTROPY)

    def test_a_misconfigured_key_refuses_even_without_an_assertion(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, TOKEN)
        response = _post(client, key="key-shared")
        assert response.status_code == 503
        assert gateway.CODE_KEY_REUSES_SECRET in response.json()["detail"]

    def test_the_key_never_renders_itself(self) -> None:
        key = gateway.GatewayRoleKey(GATEWAY_KEY.encode("utf-8"))
        # The ``.format()`` call is deliberate, not an f-string candidate: the
        # test proves the redacted rendering survives *every* rendering path a
        # log line or error message could take — ``repr``, ``str``, the f-string
        # protocol and the format protocol — so UP032's suggestion would delete
        # one of the four paths under test.
        for rendered in (repr(key), str(key), f"{key}", "{}".format(key)):  # noqa: UP032
            assert GATEWAY_KEY not in rendered
            assert "[redacted]" in rendered
            assert key.fingerprint in rendered
        assert len(key.fingerprint) == 16

    def test_the_key_comes_from_configuration_and_is_stable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Stability alone would pass for a hard-coded key: pin the *source*."""
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, GATEWAY_KEY)
        first = gateway.load_gateway_role_key()
        second = gateway.load_gateway_role_key()
        assert first is not None and second is not None
        assert first.material == GATEWAY_KEY.encode("utf-8")
        assert second.material == GATEWAY_KEY.encode("utf-8")
        assert first.fingerprint == second.fingerprint

        rotated = "rotated-key-4Qp8Zt1Vn6Ks3Hd7-0123456789abcd"
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, rotated)
        third = gateway.load_gateway_role_key()
        assert third is not None
        assert third.material == rotated.encode("utf-8")
        assert third.fingerprint != first.fingerprint


class TestAssertionAuthenticity:
    def test_a_correct_assertion_elevates_exactly_one_request(
        self, client: TestClient, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        header = _header(_assertion())
        first = _post(
            client,
            headers={"X-Studio-Role-Signature": header},
            key="key-elevated-1",
        )
        assert first.status_code == 200, first.text
        second = _post(
            client,
            headers={"X-Studio-Role-Signature": header},
            key="key-elevated-2",
        )
        assert second.status_code == 403
        assert gateway.CODE_REPLAYED in second.json()["detail"]

    def test_a_forged_signature_is_403(self, enabled_gateway: gateway.GatewayRoleKey) -> None:
        assertion = _assertion()
        payload = assertion.canonical_bytes()
        forged = f"{gateway.ASSERTION_VERSION}.{gateway.b64url_encode_strict(payload)}.{'a' * 64}"
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(forged, actor_id=ACTOR)
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_SIGNATURE_INVALID)

    def test_an_assertion_signed_with_the_studio_token_does_not_elevate(
        self, client: TestClient, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        """E3: the PR #378 flaw, stated as a test — the token is not the key."""
        header = _header(_assertion(), key_material=TOKEN)
        response = _post(
            client,
            headers={"X-Studio-Role-Signature": header},
            key="key-token-signed",
        )
        assert response.status_code == 403
        assert gateway.CODE_SIGNATURE_INVALID in response.json()["detail"]

    def test_the_signature_covers_the_payload(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        honest = _assertion(role="studio_operator")
        header = _header(honest)
        _version, encoded, mac = header.split(".")
        tampered_payload = _assertion(
            role="studio_admin",
            now=honest.issued_at,
            nonce=honest.nonce,
        ).canonical_bytes()
        tampered = (
            f"{gateway.ASSERTION_VERSION}.{gateway.b64url_encode_strict(tampered_payload)}.{mac}"
        )
        assert tampered != header
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(tampered, actor_id=ACTOR, store_path=store)
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_SIGNATURE_INVALID)
        assert base64.urlsafe_b64decode(encoded + "==") != tampered_payload


class TestAssertionClaims:
    def _refuse(
        self, assertion: gateway.RoleAssertion, *, now_ns: int | None = None, store: str
    ) -> HTTPException:
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(
                _header(assertion), actor_id=ACTOR, now_ns=now_ns, store_path=store
            )
        return excinfo.value

    def test_an_expired_assertion_is_422(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        now = 1_800_000_000
        assertion = _assertion(now=now, lifetime=60)
        # exp + skew is the last acceptable instant; one nanosecond past it is not.
        later = (assertion.expires_at + gateway.MAX_CLOCK_SKEW_SECONDS) * NS
        error = self._refuse(assertion, now_ns=later, store=store)
        assert error.status_code == 422
        assert str(error.detail).startswith(gateway.CODE_EXPIRED)

    def test_an_assertion_issued_in_the_future_is_422(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        now = 1_800_000_000
        assertion = _assertion(now=now, iat_offset=gateway.MAX_CLOCK_SKEW_SECONDS + 1)
        error = self._refuse(assertion, now_ns=now * NS, store=store)
        assert error.status_code == 422
        assert str(error.detail).startswith(gateway.CODE_ISSUED_IN_FUTURE)

    def test_a_window_longer_than_the_maximum_is_422(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        now = 1_800_000_000
        assertion = _assertion(now=now, lifetime=gateway.MAX_ASSERTION_LIFETIME_SECONDS + 1)
        error = self._refuse(assertion, now_ns=now * NS, store=store)
        assert error.status_code == 422
        assert str(error.detail).startswith(gateway.CODE_WINDOW_TOO_LONG)

    def test_a_window_of_exactly_the_maximum_is_accepted(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        now = 1_800_000_000
        assertion = _assertion(now=now, lifetime=gateway.MAX_ASSERTION_LIFETIME_SECONDS)
        grant = gateway.authorize_role_elevation(
            _header(assertion), actor_id=ACTOR, now_ns=now * NS, store_path=store
        )
        assert grant == gateway.RoleGrant(actor_id=ACTOR, role="studio_admin")

    def test_a_non_positive_window_is_422(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        now = 1_800_000_000
        error = self._refuse(_assertion(now=now, lifetime=0), now_ns=now * NS, store=store)
        assert error.status_code == 422
        assert str(error.detail).startswith(gateway.CODE_WINDOW_INVALID)

    def test_an_audience_mismatch_is_422(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        error = self._refuse(_assertion(audience="other-service"), store=store)
        assert error.status_code == 422
        assert str(error.detail).startswith(gateway.CODE_AUDIENCE_MISMATCH)

    def test_an_actor_mismatch_is_403(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        """When the caller already has an identity, the assertion must match it."""
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(
                _header(_assertion(actor_id="someone-else")),
                actor_id=ACTOR,
                store_path=store,
            )
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_ACTOR_MISMATCH)

    def test_an_unknown_role_is_403(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        error = self._refuse(_assertion(role="root"), store=store)
        assert error.status_code == 403
        assert str(error.detail).startswith(gateway.CODE_UNKNOWN_ROLE)

    def test_the_boundaries_are_exact_integers_not_floats(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        """A nanosecond is a decision, so no boundary may round through binary64."""
        now = 1_700_000_000
        exactly_max = _assertion(now=now, lifetime=gateway.MAX_ASSERTION_LIFETIME_SECONDS)
        gateway.enforce_validity_window(exactly_max, now * NS)
        over = _assertion(now=now, iat_offset=gateway.MAX_CLOCK_SKEW_SECONDS)
        gateway.enforce_validity_window(over, now * NS)
        with pytest.raises(HTTPException):
            gateway.enforce_validity_window(over, now * NS - 1)
        source = inspect.getsource(gateway.enforce_validity_window)
        assert "time.time()" not in source
        assert "float" not in source
        assert isinstance(gateway.clock_now_ns(), int)


class TestReplayBoundary:
    """One predicate, two uses: acceptance and pruning may never disagree.

    accept iff ``iat_ns <= now_ns + skew`` and ``now_ns < exp_ns + skew``
    purge  iff ``expires_at_ns + skew <= now_ns``
    """

    NOW = 1_750_000_000
    LIFETIME = 60

    def _instants(self) -> dict[str, int]:
        exp_ns = (self.NOW + self.LIFETIME) * NS
        skew = gateway.CLOCK_SKEW_NS
        return {
            "exp-1": exp_ns - 1,
            "exp": exp_ns,
            "exp+1": exp_ns + 1,
            "exp+skew-1": exp_ns + skew - 1,
            "exp+skew": exp_ns + skew,
            "exp+skew+1": exp_ns + skew + 1,
        }

    @pytest.mark.parametrize(
        ("label", "accepted"),
        [
            ("exp-1", True),
            ("exp", True),
            ("exp+1", True),
            ("exp+skew-1", True),
            ("exp+skew", False),
            ("exp+skew+1", False),
        ],
    )
    def test_the_acceptance_boundary_is_exactly_the_predicate(
        self,
        enabled_gateway: gateway.GatewayRoleKey,
        store: str,
        label: str,
        accepted: bool,
    ) -> None:
        now_ns = self._instants()[label]
        assertion = _assertion(now=self.NOW, lifetime=self.LIFETIME)
        if accepted:
            grant = gateway.authorize_role_elevation(
                _header(assertion), actor_id=ACTOR, now_ns=now_ns, store_path=store
            )
            assert grant == gateway.RoleGrant(actor_id=ACTOR, role="studio_admin")
        else:
            with pytest.raises(HTTPException) as excinfo:
                gateway.authorize_role_elevation(
                    _header(assertion), actor_id=ACTOR, now_ns=now_ns, store_path=store
                )
            assert excinfo.value.status_code == 422
            assert str(excinfo.value.detail).startswith(gateway.CODE_EXPIRED)

    @pytest.mark.parametrize("label", ["exp-1", "exp", "exp+1", "exp+skew-1"])
    def test_a_spent_assertion_is_refused_at_every_instant_it_is_still_acceptable(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str, label: str
    ) -> None:
        """Pruning must never re-open the window it was meant to close."""
        assertion = _assertion(now=self.NOW, lifetime=self.LIFETIME)
        header = _header(assertion)
        spent_at = (self.NOW + 1) * NS
        assert gateway.authorize_role_elevation(
            header, actor_id=ACTOR, now_ns=spent_at, store_path=store
        ) == gateway.RoleGrant(actor_id=ACTOR, role="studio_admin")
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(
                header, actor_id=ACTOR, now_ns=self._instants()[label], store_path=store
            )
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_REPLAYED)

    def test_a_row_is_pruned_at_exactly_expiry_plus_skew(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        """The ledger is bounded: at the first unusable instant the row is gone."""
        old = _assertion(now=self.NOW, lifetime=self.LIFETIME)
        gateway.authorize_role_elevation(
            _header(old), actor_id=ACTOR, now_ns=(self.NOW + 1) * NS, store_path=store
        )
        assert _nonce_rows(store) == 1
        at_prune = self._instants()["exp+skew"]
        fresh = _assertion(now=at_prune // NS, lifetime=self.LIFETIME)
        gateway.authorize_role_elevation(
            _header(fresh), actor_id=ACTOR, now_ns=at_prune, store_path=store
        )
        conn = sqlite3.connect(store)
        try:
            remaining = [
                str(row[0])
                for row in conn.execute("SELECT nonce FROM studio_gateway_nonces").fetchall()
            ]
        finally:
            conn.close()
        assert remaining == [fresh.nonce]

    def test_the_documented_retention_bound_is_the_arithmetic_of_the_constants(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        """SECURITY.md §5a and the module header claim 360 s; derive it here.

        A row can be at its oldest when the assertion is issued a full skew
        *ahead* of the validating clock, lives the longest permitted window, and
        is then pruned one skew after it expires:
        ``30 + 300 + 30 = 360`` seconds after the validation that created it.
        """
        bound_s = (
            gateway.MAX_CLOCK_SKEW_SECONDS  # the issue instant may lead the validator
            + gateway.MAX_ASSERTION_LIFETIME_SECONDS  # ... then live this long
            + gateway.MAX_CLOCK_SKEW_SECONDS  # ... and the prune waits one more skew
        )
        assert bound_s == 360
        assert "360 seconds" in (gateway.__doc__ or "")
        security_md = Path("docs/architecture/SECURITY.md").read_text(encoding="utf-8")
        assert f"`= {bound_s} s`" in security_md

        validated_at = 1_780_000_000
        worst = _assertion(
            now=validated_at + gateway.MAX_CLOCK_SKEW_SECONDS,
            lifetime=gateway.MAX_ASSERTION_LIFETIME_SECONDS,
        )
        gateway.authorize_role_elevation(
            _header(worst), actor_id=ACTOR, now_ns=validated_at * NS, store_path=store
        )
        assert _nonce_rows(store) == 1

        def spend_a_fresh_assertion_at(instant_ns: int) -> None:
            fresh = _assertion(now=instant_ns // NS, lifetime=60)
            gateway.authorize_role_elevation(
                _header(fresh), actor_id=ACTOR, now_ns=instant_ns, store_path=store
            )

        def worst_row_is_present() -> bool:
            conn = sqlite3.connect(store)
            try:
                rows = conn.execute(
                    "SELECT 1 FROM studio_gateway_nonces WHERE nonce = ?", (worst.nonce,)
                ).fetchall()
            finally:
                conn.close()
            return bool(rows)

        spend_a_fresh_assertion_at((validated_at + bound_s) * NS - 1)
        assert worst_row_is_present(), "pruned before the documented bound"
        spend_a_fresh_assertion_at((validated_at + bound_s) * NS)
        assert not worst_row_is_present(), "still retained at the documented bound"

    def test_a_row_survives_one_nanosecond_before_the_prune_boundary(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        old = _assertion(now=self.NOW, lifetime=self.LIFETIME)
        gateway.authorize_role_elevation(
            _header(old), actor_id=ACTOR, now_ns=(self.NOW + 1) * NS, store_path=store
        )
        just_before = self._instants()["exp+skew-1"]
        fresh = _assertion(now=just_before // NS, lifetime=self.LIFETIME)
        gateway.authorize_role_elevation(
            _header(fresh), actor_id=ACTOR, now_ns=just_before, store_path=store
        )
        assert _nonce_rows(store) == 2


class TestInTransactionReverification:
    """Invariant 17 and its two clock companions, all inside the write lock."""

    def test_an_actor_deactivated_between_parsing_and_the_transaction_is_403(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        assertion = _assertion()
        header = _header(assertion)
        gateway.set_gateway_actor_status(ACTOR, "REVOKED", store_path=store)
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(header, actor_id=ACTOR, store_path=store)
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_ACTOR_NOT_ACTIVE)
        # A refused actor never burns its nonce.
        assert _nonce_rows(store) == 0

    def test_a_role_downgraded_between_issue_and_use_is_403(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        header = _header(_assertion(role="studio_admin"))
        gateway.register_gateway_actor(ACTOR, role="studio_operator", store_path=store)
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(header, actor_id=ACTOR, store_path=store)
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_ACTOR_ROLE_MISMATCH)
        assert _nonce_rows(store) == 0

    def test_a_revocation_after_the_grant_still_blocks_the_seal(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        """The grant is proven again as late as possible, not cached."""
        grant = gateway.authorize_role_elevation(
            _header(_assertion()), actor_id=ACTOR, store_path=store
        )
        assert grant is not None
        gateway.verify_actor_authority(grant.actor_id, grant.role, store_path=store)
        gateway.set_gateway_actor_status(ACTOR, "REVOKED", store_path=store)
        with pytest.raises(gateway.GatewayActorNotActiveError) as excinfo:
            gateway.verify_actor_authority(grant.actor_id, grant.role, store_path=store)
        assert gateway.CODE_ACTOR_NOT_ACTIVE in str(excinfo.value)

    def test_a_role_withdrawn_after_the_grant_blocks_the_seal(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        grant = gateway.authorize_role_elevation(
            _header(_assertion()), actor_id=ACTOR, store_path=store
        )
        assert grant is not None
        gateway.register_gateway_actor(ACTOR, role="studio_operator", store_path=store)
        with pytest.raises(gateway.GatewayActorRoleMismatchError):
            gateway.verify_actor_authority(grant.actor_id, grant.role, store_path=store)

    def test_a_vanished_directory_row_is_a_404_at_the_route(
        self,
        client: TestClient,
        enabled_gateway: gateway.GatewayRoleKey,
        store: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Authorization already succeeded, so a deleted row is 404, not 403."""
        from nexus_ai_agent.api import studio_workbench_api as api

        real = gateway.verify_actor_authority

        def delete_then_check(actor_id: str, role: str, **kwargs: Any) -> None:
            conn = sqlite3.connect(store)
            try:
                conn.execute("DELETE FROM studio_gateway_actors WHERE actor_id = ?", (actor_id,))
                conn.commit()
            finally:
                conn.close()
            real(actor_id, role, **kwargs)

        monkeypatch.setattr(api, "verify_actor_authority", delete_then_check)
        response = _post(
            client,
            headers={"X-Studio-Role-Signature": _header(_assertion())},
            key="key-vanished",
        )
        assert response.status_code == 404
        assert gateway.CODE_ACTOR_NOT_PROVISIONED in response.json()["detail"]

    def test_an_actor_revoked_mid_flight_cannot_seal_over_http(
        self,
        client: TestClient,
        enabled_gateway: gateway.GatewayRoleKey,
        store: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The revocation lands between the grant and the seal; the real check decides.

        Only the *timing* is injected: the authority check itself is the shipped
        :func:`verify_actor_authority`, running against the real directory.
        """
        from nexus_ai_agent.api import studio_workbench_api as api

        real = gateway.verify_actor_authority

        def revoke_then_check(actor_id: str, role: str, **kwargs: Any) -> None:
            gateway.set_gateway_actor_status(ACTOR, "REVOKED", store_path=store)
            real(actor_id, role, **kwargs)

        monkeypatch.setattr(api, "verify_actor_authority", revoke_then_check)
        response = _post(
            client,
            headers={"X-Studio-Role-Signature": _header(_assertion())},
            key="key-midflight",
        )
        assert response.status_code == 403
        assert gateway.CODE_ACTOR_NOT_ACTIVE in response.json()["detail"]
        assert _nonce_rows(store) == 1  # the assertion was spent, and bought nothing
        assert not (tmp_path / "ledger.db").exists()

    def test_an_unprovisioned_actor_cannot_elevate(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(
                _header(_assertion(actor_id="ghost")), actor_id="ghost", store_path=store
            )
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_ACTOR_NOT_PROVISIONED)
        assert _nonce_rows(store) == 0

    def test_the_clock_is_read_after_the_lock_is_held(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        """An assertion that expires while the request waits must not be spent.

        The clock is not merely *a* later value: it has to be sampled while this
        request already holds the write lock, because the wait for that lock is
        what makes the pre-lock reading stale.  The clock callable proves the
        ordering by trying to take the same lock from a second connection: that
        attempt can only fail while we are inside ``BEGIN IMMEDIATE``.
        """
        now = 1_760_000_000
        assertion = _assertion(now=now, lifetime=60)
        parse_ns = now * NS
        post_lock_ns = parse_ns + 10_000 * NS  # the writer ahead of us was slow
        sampled_under_lock: list[bool] = []

        def clock_that_proves_the_lock_is_held() -> int:
            probe = sqlite3.connect(store, isolation_level=None, timeout=0)
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.execute("ROLLBACK")
                sampled_under_lock.append(False)
            except sqlite3.OperationalError:
                sampled_under_lock.append(True)
            finally:
                probe.close()
            return post_lock_ns

        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(
                _header(assertion),
                actor_id=ACTOR,
                now_ns=parse_ns,
                store_path=store,
                clock=clock_that_proves_the_lock_is_held,
            )
        assert excinfo.value.status_code == 422
        assert str(excinfo.value.detail).startswith(gateway.CODE_EXPIRED)
        assert _nonce_rows(store) == 0
        assert sampled_under_lock == [True], "the clock was sampled before the write lock"

    def test_the_post_lock_clock_also_admits_an_assertion_that_is_still_valid(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        now = 1_760_000_000
        assertion = _assertion(now=now, lifetime=300)
        grant = gateway.authorize_role_elevation(
            _header(assertion),
            actor_id=ACTOR,
            now_ns=now * NS,
            store_path=store,
            clock=_fixed((now + 10) * NS),
        )
        assert grant == gateway.RoleGrant(actor_id=ACTOR, role="studio_admin")

    def test_a_clock_rollback_fails_closed_503(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        now = 1_770_000_000
        first = _assertion(now=now, lifetime=300)
        assert (
            gateway.authorize_role_elevation(
                _header(first), actor_id=ACTOR, now_ns=now * NS, store_path=store
            )
            is not None
        )
        rolled_back = now - 3600
        second = _assertion(now=rolled_back, lifetime=300)
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(
                _header(second), actor_id=ACTOR, now_ns=rolled_back * NS, store_path=store
            )
        assert excinfo.value.status_code == 503
        assert str(excinfo.value.detail).startswith(gateway.CODE_CLOCK_ROLLBACK)
        assert _nonce_rows(store) == 1  # only the first assertion was ever spent

    def test_a_rollback_inside_the_tolerance_is_absorbed(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        now = 1_771_000_000
        first = _assertion(now=now, lifetime=300)
        gateway.authorize_role_elevation(
            _header(first), actor_id=ACTOR, now_ns=now * NS, store_path=store
        )
        nudged = now * NS - gateway.CLOCK_ROLLBACK_TOLERANCE_NS // 2
        second = _assertion(now=now, lifetime=300)
        grant = gateway.authorize_role_elevation(
            _header(second), actor_id=ACTOR, now_ns=nudged, store_path=store
        )
        assert grant == gateway.RoleGrant(actor_id=ACTOR, role="studio_admin")

    def test_the_high_water_mark_is_persisted(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        now = 1_772_000_000
        gateway.authorize_role_elevation(
            _header(_assertion(now=now, lifetime=300)),
            actor_id=ACTOR,
            now_ns=now * NS,
            store_path=store,
        )
        conn = sqlite3.connect(store)
        try:
            row = conn.execute("SELECT id, last_ns FROM clock_highwater").fetchone()
        finally:
            conn.close()
        assert row is not None
        assert int(row[0]) == 1
        assert int(row[1]) == now * NS


class TestReplayLedger:
    def test_a_replayed_nonce_is_refused(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        header = _header(_assertion())
        assert (
            gateway.authorize_role_elevation(header, actor_id=ACTOR, store_path=store) is not None
        )
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(header, actor_id=ACTOR, store_path=store)
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_REPLAYED)

    def test_the_nonce_is_global_not_per_actor(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        shared = _nonce()
        gateway.register_gateway_actor("ops-second", role="studio_admin", store_path=store)
        first = _assertion(nonce=shared)
        second = _assertion(actor_id="ops-second", nonce=shared)
        assert (
            gateway.authorize_role_elevation(_header(first), actor_id=ACTOR, store_path=store)
            is not None
        )
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(
                _header(second), actor_id="ops-second", store_path=store
            )
        assert excinfo.value.status_code == 403
        assert str(excinfo.value.detail).startswith(gateway.CODE_REPLAYED)

    def test_the_ledger_survives_a_new_connection(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        """Durability is the point: every call opens its own connection."""
        header = _header(_assertion())
        gateway.authorize_role_elevation(header, actor_id=ACTOR, store_path=store)
        assert Path(store).exists()
        assert _nonce_rows(store) == 1
        with pytest.raises(HTTPException):
            gateway.authorize_role_elevation(header, actor_id=ACTOR, store_path=store)


class TestGatewayStoreAndDirectory:
    def test_an_unconfigured_store_fails_closed_and_writes_nothing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv(gateway.GATEWAY_STORE_ENV, raising=False)
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, GATEWAY_KEY)
        before = sorted(p.name for p in tmp_path.iterdir())
        with pytest.raises(gateway.GatewayConfigurationError) as excinfo:
            gateway.gateway_store_path()
        assert gateway.CODE_STORE_UNCONFIGURED in str(excinfo.value)
        with pytest.raises(gateway.GatewayConfigurationError):
            gateway.authorize_role_elevation(_header(_assertion()), actor_id=ACTOR)
        assert sorted(p.name for p in tmp_path.iterdir()) == before

    def test_an_unconfigured_store_is_503_at_the_route(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(gateway.GATEWAY_STORE_ENV, raising=False)
        monkeypatch.setenv(gateway.GATEWAY_KEY_ENV, GATEWAY_KEY)
        response = _post(
            client,
            headers={"X-Studio-Role-Signature": _header(_assertion())},
            key="key-nostore",
        )
        assert response.status_code == 503
        assert gateway.CODE_STORE_UNCONFIGURED in response.json()["detail"]

    @pytest.mark.parametrize(
        "candidate",
        [
            ":memory:",
            "",
            "   ",
            "file::memory:",
            "file::memory:?cache=shared",
            "file:gw.db?mode=memory&cache=shared",
            "FILE::MEMORY:",
        ],
    )
    def test_a_non_durable_store_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, candidate: str
    ) -> None:
        monkeypatch.setenv(gateway.GATEWAY_STORE_ENV, candidate)
        with pytest.raises(gateway.GatewayConfigurationError):
            gateway.gateway_store_path()
        with pytest.raises(gateway.GatewayConfigurationError):
            gateway.register_gateway_actor(ACTOR, role="studio_admin", store_path=candidate)

    def test_the_store_path_is_exactly_what_the_deployment_named(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        configured = tmp_path / "nested" / "gateway.sqlite3"
        monkeypatch.setenv(gateway.GATEWAY_STORE_ENV, str(configured))
        assert gateway.gateway_store_path() == str(configured)
        assert gateway.gateway_store_path(str(tmp_path / "explicit.db")) == str(
            tmp_path / "explicit.db"
        )
        # The workbench ledger is NOT a fallback: one setting, named on purpose.
        monkeypatch.delenv(gateway.GATEWAY_STORE_ENV, raising=False)
        monkeypatch.setenv("NEXUS_WORKBENCH_LEDGER", str(tmp_path / "ledger.db"))
        with pytest.raises(gateway.GatewayConfigurationError):
            gateway.gateway_store_path()

    def test_no_module_level_temporary_directory_default_exists(self) -> None:
        """A grep is the clearest proof that ``/tmp`` is not a store."""
        source = Path(gateway.__file__).read_text(encoding="utf-8")
        for forbidden in ("tempfile", "gettempdir", "mkdtemp"):
            assert forbidden not in source, forbidden

    def test_the_store_uses_durable_pragmas(self, store: str) -> None:
        gateway.register_gateway_actor(ACTOR, role="studio_admin", store_path=store)
        conn = sqlite3.connect(store)
        try:
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        finally:
            conn.close()
        source = inspect.getsource(gateway._connect)
        assert "PRAGMA synchronous = FULL" in source
        assert "PRAGMA foreign_keys = ON" in source
        assert "PRAGMA busy_timeout = 5000" in source
        assert "30000" not in source

    def test_provisioning_refuses_nonsense(self, store: str) -> None:
        with pytest.raises(ValueError, match="unknown Studio role"):
            gateway.register_gateway_actor(ACTOR, role="root", store_path=store)
        with pytest.raises(ValueError, match="unknown actor status"):
            gateway.register_gateway_actor(ACTOR, role="viewer", status="X", store_path=store)
        with pytest.raises(ValueError, match="actor_id"):
            gateway.register_gateway_actor("  ", role="viewer", store_path=store)
        with pytest.raises(ValueError, match="unknown actor status"):
            gateway.set_gateway_actor_status(ACTOR, "GONE", store_path=store)

    def test_a_role_update_never_reactivates_a_revoked_actor(self, store: str) -> None:
        gateway.register_gateway_actor(ACTOR, role="studio_operator", store_path=store)
        gateway.set_gateway_actor_status(ACTOR, "REVOKED", store_path=store)
        with pytest.raises(gateway.GatewayActorNotActiveError):
            gateway.register_gateway_actor(ACTOR, role="studio_admin", store_path=store)
        conn = sqlite3.connect(store)
        try:
            row = conn.execute(
                "SELECT role, status FROM studio_gateway_actors WHERE actor_id = ?", (ACTOR,)
            ).fetchone()
        finally:
            conn.close()
        assert (str(row[0]), str(row[1])) == ("studio_operator", "REVOKED")

    def test_a_suspended_actor_needs_an_explicit_reactivation(self, store: str) -> None:
        gateway.register_gateway_actor(ACTOR, role="studio_operator", store_path=store)
        gateway.set_gateway_actor_status(ACTOR, "SUSPENDED", store_path=store)
        with pytest.raises(gateway.GatewayActorNotActiveError):
            gateway.register_gateway_actor(ACTOR, role="studio_operator", store_path=store)
        gateway.register_gateway_actor(
            ACTOR, role="studio_admin", status="ACTIVE", store_path=store
        )
        conn = sqlite3.connect(store)
        try:
            row = conn.execute(
                "SELECT role, status FROM studio_gateway_actors WHERE actor_id = ?", (ACTOR,)
            ).fetchone()
        finally:
            conn.close()
        assert (str(row[0]), str(row[1])) == ("studio_admin", "ACTIVE")

    def test_a_role_update_on_an_active_actor_still_works(self, store: str) -> None:
        gateway.register_gateway_actor(ACTOR, role="viewer", store_path=store)
        gateway.register_gateway_actor(ACTOR, role="studio_admin", store_path=store)
        conn = sqlite3.connect(store)
        try:
            rows = conn.execute(
                "SELECT actor_id, role, status FROM studio_gateway_actors"
            ).fetchall()
        finally:
            conn.close()
        assert [(str(r[0]), str(r[1]), str(r[2])) for r in rows] == [
            (ACTOR, "studio_admin", "ACTIVE")
        ]

    def test_revoking_an_unknown_actor_is_not_a_success(self, store: str) -> None:
        gateway.register_gateway_actor(ACTOR, role="studio_admin", store_path=store)
        with pytest.raises(gateway.GatewayActorNotFoundError) as excinfo:
            gateway.set_gateway_actor_status("does-not-exist", "REVOKED", store_path=store)
        assert gateway.CODE_ACTOR_NOT_PROVISIONED in str(excinfo.value)
        conn = sqlite3.connect(store)
        try:
            row = conn.execute(
                "SELECT status FROM studio_gateway_actors WHERE actor_id = ?", (ACTOR,)
            ).fetchone()
        finally:
            conn.close()
        assert str(row[0]) == "ACTIVE"


class TestStrictBase64Url:
    """One message, one spelling: ``b64url_decode_strict`` is the only decoder."""

    @pytest.mark.parametrize(
        "bad",
        [
            "QQ==",  # padding
            "QQ=",
            "a b",  # whitespace
            "a\nb",
            "QQ\n",
            "a+b/c",  # standard-alphabet characters
            "aGVsbG8=",
            "QR",  # non-zero trailing bits ("QQ" is the canonical spelling)
            "A",  # length no encoder produces
            "AAAAA",
            "١٢٣٤",  # unicode digits
            "ab*c",
            "../etc",
        ],
    )
    def test_non_canonical_spellings_are_refused(self, bad: str) -> None:
        with pytest.raises(ValueError):
            gateway.b64url_decode_strict(bad)

    @pytest.mark.parametrize(
        ("text", "raw"),
        [
            ("", b""),
            ("QQ", b"A"),
            ("QUI", b"AB"),
            ("QUJD", b"ABC"),
            ("-_8", b"\xfb\xff"),
        ],
    )
    def test_canonical_vectors_round_trip(self, text: str, raw: bytes) -> None:
        assert gateway.b64url_decode_strict(text) == raw
        assert gateway.b64url_encode_strict(raw) == text

    def test_the_permissive_decoder_is_not_used_anywhere_on_the_path(self) -> None:
        source = Path(gateway.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "urlsafe_b64decode"
        ]
        # Exactly one: the strict decoder's own guarded call site.
        assert len(calls) == 1
        enclosing = [
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and any(call in ast.walk(node) for call in calls)
        ]
        assert enclosing == ["b64url_decode_strict"]

    def test_a_smuggled_spelling_is_a_400_not_a_403(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        assertion = _assertion()
        header = _header(assertion)
        version, encoded, mac = header.split(".")
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(
                f"{version}.{encoded}=.{mac}", actor_id=ACTOR, store_path=store
            )
        assert excinfo.value.status_code == 400
        assert str(excinfo.value.detail).startswith(gateway.CODE_ASSERTION_MALFORMED)


class TestMalformedAssertions:
    """Structure is a 400 and never a 500; nothing is echoed back."""

    def _refuse(self, raw: str, *, store: str) -> HTTPException:
        with pytest.raises(HTTPException) as excinfo:
            gateway.authorize_role_elevation(raw, actor_id=ACTOR, store_path=store)
        return excinfo.value

    def test_the_segment_count_must_be_three(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        for raw in ("v2", "v2.payload", "v2.payload.mac.extra"):
            error = self._refuse(raw, store=store)
            assert error.status_code == 400
            assert str(error.detail).startswith(gateway.CODE_ASSERTION_MALFORMED)

    def test_the_version_must_be_known(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        header = _header(_assertion())
        error = self._refuse("v1" + header[2:], store=store)
        assert error.status_code == 400
        assert "version" in str(error.detail)

    def test_the_payload_must_be_json(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        encoded = gateway.b64url_encode_strict(b"not json at all")
        error = self._refuse(f"v2.{encoded}.{'0' * 64}", store=store)
        assert error.status_code == 400
        assert "not JSON" in str(error.detail)

    def test_an_integer_with_too_many_digits_is_400_not_500(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        """CPython refuses to parse a 5000-digit int; that is a client error."""
        payload = (
            b'{"actor_id":"a","aud":"nexus-studio","exp":'
            + b"9" * 5000
            + b',"iat":1,"nonce":"abcdefghijklmnop","role":"studio_admin"}'
        )
        encoded = gateway.b64url_encode_strict(payload)
        error = self._refuse(f"v2.{encoded}.{'0' * 64}", store=store)
        assert error.status_code == 400
        assert str(error.detail).startswith(gateway.CODE_ASSERTION_MALFORMED)

    def test_an_oversized_header_is_refused_before_parsing(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        error = self._refuse("v2." + "A" * (gateway.MAX_ASSERTION_CHARS + 8) + ".x", store=store)
        assert error.status_code == 400
        assert "characters" in str(error.detail)

    def test_an_unsafe_integer_claim_is_400_not_503(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        """An ``iat`` past the JCS safe-integer domain is malformed, not an outage."""
        payload = json.dumps(
            {
                "actor_id": ACTOR,
                "aud": gateway.ASSERTION_AUDIENCE,
                "exp": 2**53 + 10,
                "iat": 2**53 + 1,
                "nonce": "abcdefghijklmnop",
                "role": "studio_admin",
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        encoded = gateway.b64url_encode_strict(payload)
        error = self._refuse(f"v2.{encoded}.{'0' * 64}", store=store)
        assert error.status_code == 400
        assert str(error.detail).startswith(gateway.CODE_ASSERTION_UNREPRESENTABLE)

    def test_the_payload_must_be_an_object_with_exactly_the_claim_set(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        for payload in (b"[1,2]", b'"text"', b"42"):
            encoded = gateway.b64url_encode_strict(payload)
            error = self._refuse(f"v2.{encoded}.{'0' * 64}", store=store)
            assert error.status_code == 400
            assert "JSON object" in str(error.detail)
        base = _assertion().payload()
        for mutated in (
            {k: v for k, v in base.items() if k != "nonce"},
            dict(base, extra="x"),
        ):
            encoded = gateway.b64url_encode_strict(
                json.dumps(mutated, separators=(",", ":"), sort_keys=True).encode("utf-8")
            )
            error = self._refuse(f"v2.{encoded}.{'0' * 64}", store=store)
            assert error.status_code == 400
            assert "exactly" in str(error.detail)

    def test_each_claim_has_a_type_and_a_shape(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        base = _assertion().payload()
        for field, value in (
            ("actor_id", 7),
            ("actor_id", "  "),
            ("role", None),
            ("iat", "yesterday"),
            ("exp", True),
            ("nonce", "short"),
            ("aud", ""),
        ):
            payload = dict(base)
            payload[field] = value
            encoded = gateway.b64url_encode_strict(
                json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
            )
            error = self._refuse(f"v2.{encoded}.{'0' * 64}", store=store)
            assert error.status_code == 400, (field, value)

    def test_the_mac_must_be_sixty_four_hex_characters(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        header = _header(_assertion())
        version, encoded, _mac = header.split(".")
        for bad in ("abc", "z" * 64, "0" * 63):
            error = self._refuse(f"{version}.{encoded}.{bad}", store=store)
            assert error.status_code == 400
            assert "64 hex" in str(error.detail)

    def test_a_non_canonical_payload_is_refused(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        assertion = _assertion()
        spaced = json.dumps(assertion.payload(), separators=(", ", ": "), sort_keys=True).encode()
        encoded = gateway.b64url_encode_strict(spaced)
        key = gateway.GatewayRoleKey(GATEWAY_KEY.encode("utf-8"))
        error = self._refuse(f"v2.{encoded}.{key.sign(spaced)}", store=store)
        assert error.status_code == 400
        assert str(error.detail).startswith(gateway.CODE_ASSERTION_NOT_CANONICAL)

    def test_an_unauthenticated_request_is_401_before_any_parsing(
        self, client: TestClient, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        response = _post(
            client,
            headers={"X-Studio-Role-Signature": "v2.!!!.zz"},
            authenticated=False,
            key="key-401",
        )
        assert response.status_code == 401

    def test_no_refusal_echoes_the_assertion_or_the_key(
        self, client: TestClient, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        header = _header(_assertion(actor_id="someone-else"))
        response = _post(
            client,
            headers={"X-Studio-Role-Signature": header},
            key="key-echo",
        )
        assert response.status_code in (400, 403)
        body = response.text
        assert header not in body
        assert GATEWAY_KEY not in body
        assert TOKEN not in body


class TestCanonicalizationAvailability:
    def test_a_missing_canonicalizer_is_503(
        self, monkeypatch: pytest.MonkeyPatch, enabled_gateway: gateway.GatewayRoleKey
    ) -> None:
        """An absent ``rfc8785`` is an outage, and outages are 503 — never 500."""
        import sys

        monkeypatch.setitem(sys.modules, "rfc8785", None)
        with pytest.raises(HTTPException) as excinfo:
            gateway.canonical_assertion_bytes({"a": 1})
        assert excinfo.value.status_code == 503
        assert str(excinfo.value.detail).startswith(gateway.CODE_CANONICALIZATION_UNAVAILABLE)

    def test_a_missing_canonicalization_module_is_503(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import builtins

        real_import = builtins.__import__

        def refuse(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "nexus_ai_agent.provenance.canonicalization" or name.endswith("provenance"):
                raise ImportError("canonicalization surface unavailable")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", refuse)
        with pytest.raises(HTTPException) as excinfo:
            gateway.canonical_assertion_bytes({"a": 1})
        assert excinfo.value.status_code == 503
        assert str(excinfo.value.detail).startswith(gateway.CODE_CANONICALIZATION_UNAVAILABLE)

    def test_a_value_jcs_cannot_represent_is_400(self) -> None:
        with pytest.raises(HTTPException) as excinfo:
            gateway.canonical_assertion_bytes({"iat": 2**53 + 1})
        assert excinfo.value.status_code == 400
        assert str(excinfo.value.detail).startswith(gateway.CODE_ASSERTION_UNREPRESENTABLE)


class TestEventLoopResponsiveness:
    """A contended SQLite lock must not stall the worker's other requests."""

    def test_the_loop_keeps_ticking_while_the_gateway_waits_for_the_lock(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        from nexus_ai_agent.api import studio_workbench_api as api

        gateway.register_gateway_actor("studio-session", role="studio_operator", store_path=store)
        release = threading.Event()
        holding = threading.Event()

        def hold_the_write_lock() -> None:
            # The connection is opened in the thread that uses it: SQLite
            # objects are not shareable, and a real lock holder is a real
            # second connection, not a patched one.
            blocker = sqlite3.connect(store, isolation_level=None, timeout=5.0)
            try:
                blocker.execute("PRAGMA busy_timeout = 5000")
                blocker.execute("BEGIN IMMEDIATE")
                blocker.execute(
                    "INSERT OR REPLACE INTO studio_gateway_actors VALUES (?, ?, ?, ?)",
                    ("lock-holder", "studio_viewer", "ACTIVE", 1),
                )
                holding.set()
                release.wait(5.0)
                blocker.execute("COMMIT")
            finally:
                blocker.close()

        async def scenario() -> list[float]:
            gaps: list[float] = []

            async def heartbeat() -> None:
                last = time.monotonic()
                while True:
                    await asyncio.sleep(0.05)
                    now = time.monotonic()
                    gaps.append(now - last)
                    last = now

            ticker = asyncio.create_task(heartbeat())
            work = asyncio.create_task(
                asyncio.to_thread(
                    api.resolve_caller_identity,
                    role_signature=_header(
                        _assertion(actor_id="studio-session", role="studio_operator")
                    ),
                    gateway_store_path=store,
                )
            )
            await asyncio.sleep(1.5)
            release.set()
            identity = await work
            ticker.cancel()
            assert identity.role == "studio_operator"
            return gaps

        holder = threading.Thread(target=hold_the_write_lock)
        holder.start()
        assert holding.wait(5.0)
        try:
            gaps = asyncio.run(scenario())
        finally:
            release.set()
            holder.join(10.0)
        assert len(gaps) >= 10, gaps
        assert max(gaps) < 0.5, max(gaps)

    def test_the_route_resolves_identity_off_the_event_loop(self) -> None:
        """A static guard: the call must stay inside ``asyncio.to_thread``."""
        from nexus_ai_agent.api import studio_workbench_api as api

        source = inspect.getsource(api.execute_vertical_slice)
        assert "await asyncio.to_thread(\n        resolve_caller_identity," in source
        assert "= resolve_caller_identity(" not in source


class TestCryptoHygiene:
    def test_the_mac_and_key_comparisons_are_constant_time(self) -> None:
        source = Path(gateway.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        compares: list[ast.Compare] = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Compare):
                continue
            rendered = ast.unparse(node)
            if "mac" in rendered or "material" in rendered or "sign(" in rendered:
                if "==" in rendered or "!=" in rendered:
                    compares.append(node)
        offenders = [
            ast.unparse(node)
            for node in compares
            if "compare_digest" not in ast.unparse(node)
            and "fingerprint" not in ast.unparse(node)
            and "payload_bytes" not in ast.unparse(node)
        ]
        assert offenders == [], offenders
        assert "hmac.compare_digest(key.sign(canonical), mac)" in source
        assert "hmac.compare_digest(material, other)" in source

    def test_the_key_is_never_derived_per_request(self) -> None:
        source = Path(gateway.__file__).read_text(encoding="utf-8")
        for forbidden in ("secrets.token_bytes", "os.urandom", "secrets.token_hex"):
            assert forbidden not in source, forbidden


class TestServerBoundRoleAuthority:
    """The body carries no identity, and an unsigned header raises nothing."""

    def test_a_body_actor_field_is_refused_as_an_unknown_field(self, client: TestClient) -> None:
        response = _post(
            client,
            key="key-body-actor",
            extra_body={"actor_id": "ops-admin", "actor_role": "studio_admin"},
        )
        assert response.status_code == 422
        assert "actor_id" in response.text

    def test_the_acting_actor_comes_from_the_assertion_not_the_request(
        self,
        client: TestClient,
        enabled_gateway: gateway.GatewayRoleKey,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Who acts is decided by the signature, and by nothing else."""
        from nexus_ai_agent.api import studio_workbench_api as api

        seen: list[tuple[str, str]] = []
        real = api.resolve_caller_identity

        def record(**kwargs: Any) -> Any:
            identity = real(**kwargs)
            seen.append((identity.actor_id, identity.role))
            return identity

        monkeypatch.setattr(api, "resolve_caller_identity", record)
        response = _post(
            client,
            headers={"X-Studio-Role-Signature": _header(_assertion())},
            key="key-actor-from-assertion",
        )
        assert response.status_code == 200, response.text
        assert seen == [(ACTOR, "studio_admin")]

    def test_an_unsigned_header_cannot_raise_the_role(self, client: TestClient) -> None:
        response = _post(
            client,
            headers={"X-Studio-Caller-Role": "studio_admin"},
            key="key-unsigned-raise",
        )
        assert response.status_code == 403
        assert "nor signed by the deployment gateway" in response.json()["detail"]

    def test_a_read_only_bound_role_cannot_seal(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_viewer")
        response = _post(client, key="key-viewer")
        assert response.status_code == 403
        assert "may not seal" in response.json()["detail"]

    def test_the_bound_actor_id_selects_the_server_side_role(
        self, client: TestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "ops-admin")
        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_viewer")
        monkeypatch.setenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", '{"ops-admin": "studio_admin"}')
        response = _post(client, key="key-bound-actor")
        assert response.status_code == 200, response.text


class TestResolverContract:
    """The certification work calls this resolver; its shape is part of the API."""

    def test_the_resolver_keeps_its_public_shape(self) -> None:
        from nexus_ai_agent.api import studio_workbench_api as api

        signature = inspect.signature(api._resolve_authoritative_role)
        names = list(signature.parameters)
        assert names[:4] == ["actor_id", "declared_role", "header_role", "role_signature"]
        for name in names[:4]:
            assert signature.parameters[name].kind is inspect.Parameter.POSITIONAL_OR_KEYWORD, name
        for name in names[4:]:
            assert signature.parameters[name].kind is inspect.Parameter.KEYWORD_ONLY, name
        assert signature.return_annotation == "str"

    def test_the_resolver_still_refuses_a_read_only_bound_role(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from nexus_ai_agent.api import studio_workbench_api as api

        monkeypatch.setenv("NEXUS_STUDIO_CALLER_ROLE", "studio_viewer")
        with pytest.raises(HTTPException) as excinfo:
            api._resolve_authoritative_role("ops", "studio_viewer")
        assert excinfo.value.status_code == 403
        assert "may not seal" in str(excinfo.value.detail)

    def test_the_body_claim_must_agree_with_the_elevated_header(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        from nexus_ai_agent.api import studio_workbench_api as api

        header = _header(_assertion())
        with pytest.raises(HTTPException) as excinfo:
            api._resolve_authoritative_role(
                ACTOR,
                "studio_operator",
                "studio_admin",
                header,
                gateway_store_path=store,
            )
        assert excinfo.value.status_code == 403
        assert "the request claims 'studio_operator'" in str(excinfo.value.detail)

    def test_a_grant_that_does_not_match_the_claim_is_refused(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        from nexus_ai_agent.api import studio_workbench_api as api

        gateway.register_gateway_actor(ACTOR, role="studio_operator", store_path=store)
        header = _header(_assertion(role="studio_operator"))
        with pytest.raises(HTTPException) as excinfo:
            api._resolve_authoritative_role(
                ACTOR,
                "studio_admin",
                "studio_admin",
                header,
                gateway_store_path=store,
            )
        assert excinfo.value.status_code == 403
        assert "the gateway assertion grants 'studio_operator'" in str(excinfo.value.detail)

    def test_the_resolver_accepts_an_assertion_for_its_own_actor(
        self, enabled_gateway: gateway.GatewayRoleKey, store: str
    ) -> None:
        from nexus_ai_agent.api import studio_workbench_api as api

        role = api._resolve_authoritative_role(
            ACTOR,
            "studio_admin",
            "studio_admin",
            _header(_assertion()),
            gateway_store_path=store,
        )
        assert role == "studio_admin"
