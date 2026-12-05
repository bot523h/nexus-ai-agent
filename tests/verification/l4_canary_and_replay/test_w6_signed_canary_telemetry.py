"""W6 — a canary decision must be driven by telemetry a producer actually signed.

``/certify-operation`` refused an unsigned or forged ``telemetry_signature`` with
403.  ``/canary-evaluate`` ran the *same* ``WaldSPRTCanaryGate`` with signing
switched off, so this was the whole of its authentication story:

    POST /canary-evaluate  no signature at all          -> 200 PROMOTE_CANARY
    POST /canary-evaluate  "hmac-sha256:" + "0"*64      -> 200 PROMOTE_CANARY

Any holder of a valid Studio session could therefore manufacture the numbers the
gate weighs and get a promotion verdict out of it.  The route now requires the
same producer signature, over the same canonical body, that certification uses.

The second half of this file is about *why that took three attempts*.  Getting a
signature to verify needs the signing side and the verifying side to agree on
one exact mapping, and there were three independent disagreements:

* the gate folds absent window counts onto the global canary counters
  (``sw_total = canary_observations``) and signs the folded values, while the
  route signed the raw ``None``;
* the gate omits window-timestamp keys that are ``None``, the route forwarded
  them;
* the client-side signer read ``short_window_total`` where the gate reads
  ``short_window_observations``.

Each one turns a *correctly* signed request into a 403.  A suite that only
tested "forged signature is rejected" would have passed throughout, which is
exactly how the first two attempts shipped.  The agreement tests below are the
ones that matter.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus_ai_agent.api import studio_l4_certification_api as cert_api
from nexus_ai_agent.api.studio_web import install_studio_web
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.verification.l4_canary_and_replay import wald_sprt_canary_gate
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ActorRole,
    ActorStatus,
    L4CertificationLedgerStore,
)

# Imported through the module (not ``from ... import``) so this file still
# collects on a tree where the symbol does not exist yet — otherwise "revert the
# fix" produces a collection error instead of a behavioural red, which proves
# nothing about behaviour.
fold_window_counts = wald_sprt_canary_gate.fold_window_counts
sign_canary_telemetry = wald_sprt_canary_gate.sign_canary_telemetry

_TOKEN = "w6-signed-telemetry-token"
_BASE = "/api/v1/studio/l4-certification/canary-evaluate"
_ENV_SECRET = "NEXUS_L4_TELEMETRY_HMAC_SECRET"


def _latencies(base: float = 18.0) -> list[float]:
    return [base + (i % 5) * 0.25 for i in range(35)]


def _body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "operation_id": "timeline.trim",
        "canary_observations": 600,
        "canary_failures": 0,
        "short_window_observations": 600,
        "long_window_observations": 3600,
        "baseline_latencies_ms": _latencies(18.0),
        "canary_latencies_ms": _latencies(18.1),
    }
    body.update(overrides)
    return body


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    cert_api.reset_ledger_cache()
    get_settings.cache_clear()
    try:
        yield
    finally:
        cert_api.reset_ledger_cache()
        get_settings.cache_clear()


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    db_dir = tmp_path / "db"
    kr_dir = tmp_path / "kr"
    db_dir.mkdir()
    kr_dir.mkdir()
    db_path = db_dir / "w6.sqlite3"
    kr_path = kr_dir / "w6.keyring.json"
    with L4CertificationLedgerStore(db_path, keyring_path=kr_path) as store:
        store.upsert_actor(
            cert_api.derive_studio_caller_id(_TOKEN),
            role=ActorRole.CERTIFIER,
            status=ActorStatus.ACTIVE,
        )
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", _TOKEN)
    monkeypatch.setenv(cert_api.ENV_L4_CERT_LEDGER_DB, str(db_path))
    monkeypatch.setenv("NEXUS_L4_CERT_KEYRING_PATH", str(kr_path))
    monkeypatch.setenv(_ENV_SECRET, "w6-telemetry-producer-secret")
    get_settings.cache_clear()
    cert_api.reset_ledger_cache()
    app = FastAPI()
    install_studio_web(app)
    return TestClient(app, raise_server_exceptions=False)


def _secret() -> bytes:
    return cert_api.resolve_telemetry_secret(None)


def _signed(body: dict[str, Any]) -> dict[str, Any]:
    return {
        **body,
        "telemetry_signature": cert_api.sign_certification_telemetry_payload(
            body, secret=_secret()
        ),
    }


def _post(client: TestClient, body: dict[str, Any], **headers: str) -> Any:
    return client.post(
        _BASE,
        json=body,
        headers={"Authorization": f"Bearer {_TOKEN}", **headers},
    )


# --------------------------------------------------------------------------- #
# the vulnerability itself
# --------------------------------------------------------------------------- #
def test_unsigned_telemetry_is_rejected(client: TestClient) -> None:
    response = _post(client, _body())
    assert response.status_code == 403, (
        f"an unsigned canary body produced {response.status_code}: {response.text[:160]}"
    )
    assert response.json()["detail"] == "missing_or_forged_telemetry_signature"


def test_blank_signature_is_rejected(client: TestClient) -> None:
    for blank in ("", "   ", "hmac-sha256:", "not-a-signature"):
        response = _post(client, _body(telemetry_signature=blank))
        assert response.status_code == 403, (blank, response.status_code)


def test_forged_all_zero_signature_is_rejected(client: TestClient) -> None:
    response = _post(client, _body(telemetry_signature="hmac-sha256:" + "0" * 64))
    assert response.status_code == 403, response.text


def test_signature_from_a_different_secret_is_rejected(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    forged = sign_canary_telemetry(
        cert_api._extract_telemetry_attestation_fields(_body()),
        secret=b"a-completely-different-secret",
    )
    response = _post(client, _body(telemetry_signature=forged))
    assert response.status_code == 403, response.text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("canary_observations", 3000),
        ("canary_failures", 3),
        ("short_window_observations", 900),
        ("long_window_observations", 7200),
        ("canary_latencies_ms", [1.0] * 35),
        ("baseline_latencies_ms", [40.0] * 35),
    ],
)
def test_signature_is_bound_to_the_numbers(client: TestClient, field: str, value: Any) -> None:
    """Tampering with any attested number must invalidate the signature.

    This is the difference between "a signature was present" and "these numbers
    were signed".  Re-marshalling the body after signing is the cheapest attack
    on a decision endpoint and it has to fail.
    """
    signed = _signed(_body())
    tampered = {**signed, field: value}
    response = _post(client, tampered)
    assert response.status_code == 403, (
        f"{field} was changed after signing and still produced {response.status_code}"
    )


# --------------------------------------------------------------------------- #
# ...and the correct request must actually work
# --------------------------------------------------------------------------- #
def test_correctly_signed_body_is_accepted(client: TestClient) -> None:
    response = _post(client, _signed(_body()))
    assert response.status_code == 200, response.text
    assert response.json()["overall_decision"] in {
        "PROMOTE_CANARY",
        "CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE",
        "ABORT_REGRESSION",
    }


def test_signature_in_header_is_accepted(client: TestClient) -> None:
    body = _body()
    signature = cert_api.sign_certification_telemetry_payload(body, secret=_secret())
    response = _post(client, body, **{"x-nexus-telemetry-signature": signature})
    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(_body(), id="observations-keys"),
        pytest.param(
            {
                "operation_id": "timeline.trim",
                "canary_observations": 600,
                "canary_failures": 0,
                "short_window_total": 600,
                "long_window_total": 3600,
                "baseline_latencies_ms": _latencies(18.0),
                "canary_latencies_ms": _latencies(18.1),
            },
            id="total-aliases",
        ),
        pytest.param(
            _body(
                short_window_start_utc="2026-11-30T00:00:00Z",
                short_window_end_utc="2026-11-30T01:00:00Z",
                long_window_start_utc="2026-11-30T00:00:00Z",
                long_window_end_utc="2026-11-30T06:00:00Z",
            ),
            id="with-window-timestamps",
        ),
        pytest.param(
            _body(short_window_failures=0, long_window_failures=1),
            id="explicit-window-failures",
        ),
    ],
)
def test_signer_and_verifier_agree_on_every_documented_shape(
    client: TestClient, body: dict[str, Any]
) -> None:
    """A client that signs what it sends must be accepted.

    The exported signer is the only supported way to build a signature; if it
    and the route disagree on the canonical mapping, every real caller gets a 403
    and the usual "fix" is to delete the check.  Hence: every shape agrees.
    """
    response = _post(client, _signed(body))
    assert response.status_code == 200, (
        f"correctly signed {body.keys()} rejected with {response.status_code}: "
        f"{response.text[:200]}"
    )


def test_canonical_body_matches_what_the_gate_signs() -> None:
    """Assert the three call sites build the *same* dict, not merely equal ones.

    ``fold_window_counts`` exists because the gate, the route and the signer each
    used to fold window counters their own way.  Pinning the function's contract
    directly catches a future edit to one call site that the HTTP tests miss.
    """
    folded = fold_window_counts(
        canary_observations=600,
        canary_failures=0,
        short_window_failures=None,
        short_window_observations=None,
        short_window_total=None,
        long_window_failures=None,
        long_window_observations=3600,
        long_window_total=None,
    )
    assert folded == (0, 600, 0, 3600), (
        "absent short window must fall back to the global canary counters "
        f"(gate semantics), got {folded}"
    )

    from_aliases = fold_window_counts(
        canary_observations=600,
        canary_failures=0,
        short_window_failures=2,
        short_window_observations=None,
        short_window_total=900,
        long_window_failures=4,
        long_window_observations=None,
        long_window_total=5400,
    )
    assert from_aliases == (2, 900, 4, 5400)

    with pytest.raises(ValueError):
        fold_window_counts(
            canary_observations=600,
            canary_failures=0,
            short_window_failures=None,
            short_window_observations=600,
            short_window_total=None,
            long_window_failures=None,
            long_window_observations=None,
            long_window_total=None,
        )


def test_signer_can_sign_a_body_the_route_will_reject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signing must not do the gate's validation (W6 regression guard).

    If the signer raised on an inconsistent body, the client would see a 403
    "bad signature" for what is really a 400 "your windows are inconsistent" and
    would debug HMACs instead of its own numbers.
    """
    inconsistent = {
        "operation_id": "timeline.trim",
        "canary_observations": 600,
        "canary_failures": 0,
        "baseline_latencies_ms": _latencies(),
        "canary_latencies_ms": _latencies(),
    }
    monkeypatch.setenv(_ENV_SECRET, "w6-telemetry-producer-secret")
    signature = cert_api.sign_certification_telemetry_payload(inconsistent, secret=_secret())
    assert signature.startswith("hmac-sha256:")


# --------------------------------------------------------------------------- #
# precedence and configuration failures
# --------------------------------------------------------------------------- #
def test_inconsistent_windows_answer_400_before_the_403(client: TestClient) -> None:
    """Validation answers first: an unsigned body with bad numbers is a 400.

    Signature-before-validation inverts the router's documented
    ``401 -> 400/422 -> 403`` order and hides the real problem from the caller.
    """
    response = _post(client, _body(short_window_observations=7200))
    assert response.status_code == 400, response.text
    # The body carries the fixed code, not the exception text (Invariant 19
    # fail-closed wording): the precedence this test exists to prove -- the
    # configuration validation answers before the signature 403 -- is the 400
    # status above, and the code names the failure class.
    assert response.json()["detail"] == {"code": "CANARY_CONFIGURATION_ERROR"}


def test_bad_sprt_config_answers_400_not_500(client: TestClient) -> None:
    """``WaldSPRTConfig`` validates in its constructor; it must stay inside the try."""
    response = _post(client, _signed(_body(p0=0.5, p1=0.01)))
    assert response.status_code == 400, response.text
    # Same fixed-code contract as above: the validation still answers 400 (not
    # 500), and the body names the class without the exception text.
    assert response.json()["detail"] == {"code": "CANARY_CONFIGURATION_ERROR"}


def test_no_secret_anywhere_is_a_fixed_503(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A deployment with no signing key must fail closed, not 500.

    ``resolve_telemetry_secret(None)`` used to dereference ``None`` and raise
    ``AttributeError`` inside a thread, surfacing as a bare 500 with a traceback
    in the logs and no actionable body.
    """
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", _TOKEN)
    monkeypatch.delenv(cert_api.ENV_L4_CERT_LEDGER_DB, raising=False)
    monkeypatch.delenv(_ENV_SECRET, raising=False)
    get_settings.cache_clear()
    cert_api.reset_ledger_cache()
    app = FastAPI()
    install_studio_web(app)
    client = TestClient(app, raise_server_exceptions=False)

    response = _post(client, _body())
    assert response.status_code == 503, response.text
    payload = response.json()
    assert payload["detail"] == "L4_TELEMETRY_SIGNING_UNCONFIGURED"
    assert payload["error"] == "L4_TELEMETRY_SIGNING_UNCONFIGURED"
    # The fixed body must not describe the deployment's configuration.
    assert "NEXUS_" not in json.dumps(payload)


def test_replay_route_still_needs_no_signature(client: TestClient) -> None:
    """The signature requirement is about canary evidence, not every route."""
    response = client.post(
        f"{_BASE.replace('/canary-evaluate', '/replay-verify')}",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json={
            "operation_id": "timeline.trim",
            "trial_count": 3,
            "operation_payload": {
                "clip_asset_id": "asset-1",
                "in_point_us": 500_000,
                "out_point_us": 3_000_000,
            },
        },
    )
    assert response.status_code == 200, response.text
