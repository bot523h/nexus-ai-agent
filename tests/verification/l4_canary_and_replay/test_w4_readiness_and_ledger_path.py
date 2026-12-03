"""W4 — ``/readiness`` and ledger-path hardening (fixed 503 body, no path leak).

Three failure modes were previously mishandled, all reachable from
configuration alone:

1. **URL-shaped path** — ``NEXUS_L4_CERT_LEDGER_DB_PATH=postgresql://db/l4``
   is not a path.  ``Path(...).resolve()`` on POSIX happily yields a *relative*
   directory named ``postgresql:``, so the service came up with a brand-new
   empty ledger and reported ready: a certification plane silently certifying
   into a directory nobody will ever read.
2. **NUL byte** — ``ValueError`` from deep inside ``open``/``sqlite3``, surfacing
   as a 500 with a stack trace.
3. **Unopenable path** (a directory, a read-only mount, a missing parent with no
   permission) — ``OSError`` that was not in the caught tuple, so it escaped as
   a 500.

The contract now: every one of these is ``503`` with the **fixed** body
``{"detail": "L4_LEDGER_UNAVAILABLE", "error": "L4_LEDGER_UNAVAILABLE"}``.  The
reason is logged — with the directory reduced to its basename and a SHA-256
prefix — because an absolute path in an HTTP body hands the server's filesystem
layout to anyone who can reach the route.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus_ai_agent.api import studio_l4_certification_api as cert_api
from nexus_ai_agent.api.studio_web import install_studio_web
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ActorRole,
    ActorStatus,
    L4CertificationLedgerStore,
)

_TOKEN = "w4-ledger-path-token"
_BASE = "/api/v1/studio/l4-certification"
_UNAVAILABLE = {"detail": "L4_LEDGER_UNAVAILABLE", "error": "L4_LEDGER_UNAVAILABLE"}


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    cert_api.reset_ledger_cache()
    get_settings.cache_clear()
    try:
        yield
    finally:
        cert_api.reset_ledger_cache()
        get_settings.cache_clear()


def _app(monkeypatch: pytest.MonkeyPatch, *, db_path: object) -> FastAPI:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", _TOKEN)
    monkeypatch.delenv(cert_api.ENV_L4_CERT_LEDGER_DB, raising=False)
    app = FastAPI()
    install_studio_web(app)
    # Injected through app.state so the env var stays clean: the resolver
    # treats both sources identically, and this keeps the test independent of
    # whatever the CI environment happens to export.
    app.state.l4_certification_db_path = db_path
    return app


# ---------------------------------------------------------------------------
# 1. Path validation, unit level.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("/var/lib/nexus/l4\x00.sqlite3", "nul_byte"),
        ("postgresql://db.internal:5432/l4", "url_scheme"),
        ("file:///var/lib/nexus/l4.sqlite3", "url_scheme"),
        ("sqlite:///l4.sqlite3", "url_scheme"),
    ],
)
def test_rejection_reasons(raw: str, reason: str) -> None:
    assert cert_api._ledger_path_rejection_reason(raw) == reason


@pytest.mark.parametrize(
    "raw",
    ["/var/lib/nexus/l4.sqlite3", "relative/l4.sqlite3", "/tmp/x.sqlite3"],
)
def test_acceptable_paths_are_not_rejected(raw: str) -> None:
    assert cert_api._ledger_path_rejection_reason(raw) is None


# ---------------------------------------------------------------------------
# 2. Every write route answers the fixed 503 for a URL-shaped path.
# ---------------------------------------------------------------------------

# Only the routes that resolve a store: see
# test_replay_and_canary_do_not_require_a_ledger for the other two.
_POST_ROUTES: tuple[tuple[str, dict[str, Any]], ...] = (
    (
        "/certify-operation",
        {
            "operation_id": "timeline.trim",
            "canary_observations": 10,
            "canary_failures": 0,
            "baseline_latencies_ms": [20.0] * 32,
            "canary_latencies_ms": [20.1] * 32,
        },
    ),
    ("/approve-operation", {"operation_id": "timeline.trim"}),
)


@pytest.mark.parametrize(("route", "body"), _POST_ROUTES)
def test_url_shaped_ledger_path_is_a_fixed_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, body: dict[str, Any]
) -> None:
    # Anchored under tmp_path: when the guard is mutated away, ``Path.resolve``
    # builds a literal ``postgresql:/db.internal:5432`` tree *relative to the
    # CWD*.  Anchoring keeps that debris inside pytest's tmp dir instead of the
    # repository root, so the mutant is killed without dirtying the worktree.
    app = _app(monkeypatch, db_path=f"{tmp_path}/postgresql://db.internal:5432/l4")
    client = TestClient(app, raise_server_exceptions=False)
    response = client.post(
        f"{_BASE}{route}",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json=body,
    )
    assert response.status_code == 503, response.text
    assert response.json() == _UNAVAILABLE


@pytest.mark.parametrize(
    ("route", "method"),
    [
        ("/readiness", "get"),
        ("/surface-contracts", "get"),
    ],
)
def test_url_shaped_ledger_path_503_on_read_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, route: str, method: str
) -> None:
    app = _app(monkeypatch, db_path=f"{tmp_path}/sqlite:///ignored.sqlite3")
    client = TestClient(app, raise_server_exceptions=False)
    response = getattr(client, method)(
        f"{_BASE}{route}", headers={"Authorization": f"Bearer {_TOKEN}"}
    )
    assert response.status_code == 503, response.text
    assert response.json()["error"] == "L4_LEDGER_UNAVAILABLE"


def test_nul_byte_path_is_a_fixed_503(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(monkeypatch, db_path="/tmp/l4\x00.sqlite3")
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get(f"{_BASE}/readiness", headers={"Authorization": f"Bearer {_TOKEN}"})
    assert response.status_code == 503
    assert response.json()["error"] == "L4_LEDGER_UNAVAILABLE"


def test_replay_and_canary_do_not_require_a_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``/replay-verify`` and ``/canary-evaluate`` are pure computations.

    They answer from the request body alone, so an unusable ledger path must
    not turn them into 503s.  Recorded here (rather than left implicit) so a
    future refactor that starts persisting replay evidence has to update this
    test on purpose.
    """
    app = _app(monkeypatch, db_path=f"{tmp_path}/postgresql://db.internal:5432/l4")
    client = TestClient(app, raise_server_exceptions=False)
    replay = client.post(
        f"{_BASE}/replay-verify",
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
    assert replay.status_code == 200, replay.text
    # ``/canary-evaluate`` still needs no ledger, but since W6 it does require a
    # producer-signed telemetry body, so "no ledger" must be proven with a
    # signature rather than by accepting anything that parses.
    from nexus_ai_agent.api.studio_l4_certification_api import (
        ENV_TELEMETRY_HMAC_SECRET,
        _L4TelemetryUnconfiguredError,
        resolve_telemetry_secret,
        sign_certification_telemetry_payload,
    )

    # No secret at all must fail closed rather than raise AttributeError into a 500.
    monkeypatch.delenv(ENV_TELEMETRY_HMAC_SECRET, raising=False)
    with pytest.raises(_L4TelemetryUnconfiguredError):
        resolve_telemetry_secret(None)
    monkeypatch.setenv(ENV_TELEMETRY_HMAC_SECRET, "w4-telemetry-secret")

    body = {
        "operation_id": "timeline.trim",
        "canary_observations": 600,
        "canary_failures": 0,
        "short_window_observations": 600,
        "long_window_observations": 3600,
        "baseline_latencies_ms": [20.0] * 35,
        "canary_latencies_ms": [20.1] * 35,
    }
    body["telemetry_signature"] = sign_certification_telemetry_payload(
        body, secret=resolve_telemetry_secret(None)
    )
    canary = client.post(
        f"{_BASE}/canary-evaluate",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json=body,
    )
    assert canary.status_code == 200, canary.text


def test_ledger_backed_routes_all_map_the_unavailable_error() -> None:
    """Two of these routes never touch the ledger; note which, and why.

    ``/replay-verify`` and ``/canary-evaluate`` are pure computations over the
    request body — they answer 200 for a well-formed body even with no ledger
    configured, which is intentional (a replay oracle does not need to persist
    anything).  The ledger-path contract therefore applies to the four routes
    that *do* resolve a store, and this test records that boundary so a future
    refactor cannot quietly widen or narrow it.
    """
    import inspect

    for route in ("certify_operation", "approve_operation", "l4_certification_readiness"):
        fn = getattr(cert_api, route)
        text = inspect.getsource(fn)
        assert "_resolve_ledger" in text, f"{route} no longer resolves a ledger"
        assert "_L4LedgerUnavailableError" in text, (
            f"{route} resolves a ledger but no longer maps the unusable-path error to 503"
        )


def test_directory_where_file_expected_is_a_fixed_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ``OSError`` from the open path (a directory, EISDIR) must be a 503."""
    bogus = tmp_path / "ledger_is_a_directory.sqlite3"
    bogus.mkdir()
    app = _app(monkeypatch, db_path=bogus)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get(f"{_BASE}/readiness", headers={"Authorization": f"Bearer {_TOKEN}"})
    assert response.status_code == 503, response.text
    assert response.json() == _UNAVAILABLE


# ---------------------------------------------------------------------------
# 3. The 503 body must not leak the filesystem layout.
# ---------------------------------------------------------------------------


def test_503_body_never_contains_the_path(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_dir = "/var/lib/nexus-super-secret-deployment"
    app = _app(monkeypatch, db_path=f"{secret_dir}/l4.sqlite3")
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get(f"{_BASE}/readiness", headers={"Authorization": f"Bearer {_TOKEN}"})
    body = response.text
    assert response.status_code == 503
    assert secret_dir not in body
    assert "nexus-super-secret" not in body
    assert "sqlite3" not in body


def test_failure_is_logged_with_basename_and_digest_not_the_path(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret_dir = "/var/lib/nexus-super-secret-deployment"
    raw = f"{secret_dir}/l4.sqlite3"
    app = _app(monkeypatch, db_path=raw)
    client = TestClient(app, raise_server_exceptions=False)
    with caplog.at_level(logging.ERROR, logger=cert_api.__name__):
        client.get(f"{_BASE}/readiness", headers={"Authorization": f"Bearer {_TOKEN}"})
    records = [r for r in caplog.records if "L4 ledger unavailable" in r.getMessage()]
    assert records, "the operator never learns why the ledger failed"
    message = records[0].getMessage()
    assert "l4.sqlite3" in message  # basename is present...
    assert secret_dir not in message  # ...the absolute path is not
    # A 12-hex-character digest identifies the deployment without naming it.
    import hashlib

    expected = hashlib.sha256(raw.encode()).hexdigest()[:12]
    assert expected in message


# ---------------------------------------------------------------------------
# 4. Positive controls: a real ledger still reports ready.
# ---------------------------------------------------------------------------


def test_readiness_reports_ready_for_a_real_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_dir = tmp_path / "db"
    kr_dir = tmp_path / "kr"
    db_dir.mkdir()
    kr_dir.mkdir()
    db_path = db_dir / "w4.sqlite3"
    kr_path = kr_dir / "w4.keyring.json"
    with L4CertificationLedgerStore(db_path, keyring_path=kr_path) as store:
        store.upsert_actor(
            cert_api.derive_studio_caller_id(_TOKEN),
            role=ActorRole.CERTIFIER,
            status=ActorStatus.ACTIVE,
        )

    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", _TOKEN)
    monkeypatch.setenv(cert_api.ENV_L4_CERT_LEDGER_DB, str(db_path))
    monkeypatch.setenv("NEXUS_L4_CERT_KEYRING_PATH", str(kr_path))
    get_settings.cache_clear()
    cert_api.reset_ledger_cache()

    app = FastAPI()
    install_studio_web(app)
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get(f"{_BASE}/readiness", headers={"Authorization": f"Bearer {_TOKEN}"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ready"] is True
    assert body["hash_chain_verified"] is True
    assert body["keyring_colocated"] is False


def test_readiness_reports_not_ready_when_the_probe_raises_oserror(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A vanished volume during the probe is "not ready", not a 500.

    A readiness probe that answers 500 cannot be distinguished from a crashed
    process, so an orchestrator restarts instead of holding.
    """
    db_dir = tmp_path / "db"
    kr_dir = tmp_path / "kr"
    db_dir.mkdir()
    kr_dir.mkdir()
    db_path = db_dir / "w4os.sqlite3"
    kr_path = kr_dir / "w4os.keyring.json"
    store = L4CertificationLedgerStore(db_path, keyring_path=kr_path)
    store.upsert_actor(
        cert_api.derive_studio_caller_id(_TOKEN),
        role=ActorRole.CERTIFIER,
        status=ActorStatus.ACTIVE,
    )

    def _explode() -> tuple[bool, tuple[str, ...]]:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(store, "verify_hash_chain", _explode)
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", _TOKEN)
    get_settings.cache_clear()

    app = FastAPI()
    install_studio_web(app)
    app.state.l4_certification_ledger = store
    client = TestClient(app, raise_server_exceptions=False)
    try:
        with caplog.at_level(logging.ERROR, logger=cert_api.__name__):
            response = client.get(
                f"{_BASE}/readiness", headers={"Authorization": f"Bearer {_TOKEN}"}
            )
        assert response.status_code == 503, response.text
        body = response.json()
        assert body["error"] == "L4_LEDGER_UNAVAILABLE"
        assert body["ready"] is False
        assert any("readiness_probe_oserror" in r.getMessage() for r in caplog.records)
    finally:
        store.close()
