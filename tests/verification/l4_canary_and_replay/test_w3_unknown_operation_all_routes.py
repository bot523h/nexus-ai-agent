"""W3 — ``422 UNKNOWN_OPERATION`` is one contract, on every L4 write route.

The three L4 surfaces that accept an ``operation_id`` used to disagree:
``/replay-verify`` and ``/canary-evaluate`` answered ``422`` with
``{"detail": "UNKNOWN_OPERATION", "error": "UNKNOWN_OPERATION",
"operation_id": <id>}``, while ``/certify-operation`` raised a bare
``400 unknown_operation_id``.  Two consequences, both real:

* a client cannot branch on one code, because "unknown operation" arrives as a
  400 on one route and a 422 on another;
* the 400 was raised *before* the RBAC check, so it was indistinguishable from
  the genuinely malformed-request 400s on the same route.

The rules pinned here:

1. every route answers ``422`` with exactly the three keys above;
2. ``operation_id`` is echoed verbatim (that is the actionable part);
3. **no ledger row is written** — not an attempt row, not a record row.  A
   rejected request must leave the audit trail byte-identical;
4. precedence is ``401 -> 400/422 -> 403``: authentication is settled first,
   the semantic verdict second, authorization last.
"""

from __future__ import annotations

import sqlite3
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
    ENV_KEYRING_PATH,
    ActorRole,
    ActorStatus,
    L4CertificationLedgerStore,
)

_TOKEN = "w3-unknown-operation-token"
_UNKNOWN_OP = "nonexistent.op.w3"
_BASE = "/api/v1/studio/l4-certification"


def _count_rows(db_path: Path) -> dict[str, int]:
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ).fetchall()
        ]
        return {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in tables
        }
    finally:
        conn.close()


@pytest.fixture()
def studio(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[TestClient, Path]]:
    db_dir = tmp_path / "ledger"
    kr_dir = tmp_path / "keyring"
    db_dir.mkdir()
    kr_dir.mkdir()
    db_path = db_dir / "w3.sqlite3"
    kr_path = kr_dir / "w3.keyring.json"

    with L4CertificationLedgerStore(db_path, keyring_path=kr_path) as store:
        # The certifier id must equal the *caller id* derived from the bearer
        # token, otherwise the request is rejected at the actor-binding step
        # (403) before it ever reaches the operation-registry check this file
        # is about.
        store.upsert_actor(
            cert_api.derive_studio_caller_id(_TOKEN),
            role=ActorRole.CERTIFIER,
            status=ActorStatus.ACTIVE,
        )

    cert_api.reset_ledger_cache()
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", _TOKEN)
    monkeypatch.setenv("NEXUS_L4_CERT_LEDGER_DB_PATH", str(db_path))
    monkeypatch.setenv(ENV_KEYRING_PATH, str(kr_path))
    monkeypatch.delenv("NEXUS_STUDIO_PROJECT_IDS", raising=False)
    get_settings.cache_clear()

    app = FastAPI()
    install_studio_web(app)
    yield TestClient(app), db_path
    cert_api.reset_ledger_cache()
    get_settings.cache_clear()


def _body(route: str) -> dict[str, Any]:
    common: dict[str, Any] = {
        "actor_id": cert_api.derive_studio_caller_id(_TOKEN),
        "operation_id": _UNKNOWN_OP,
        "canary_observations": 200,
        "canary_failures": 0,
        "baseline_latencies_ms": [20.0] * 32,
        "canary_latencies_ms": [20.1] * 32,
    }
    if route == "replay-verify":
        return {"operation_id": _UNKNOWN_OP, "trial_count": 3}
    if route == "canary-evaluate":
        return {
            "operation_id": _UNKNOWN_OP,
            "canary_observations": 200,
            "canary_failures": 0,
            "baseline_latencies_ms": [20.0] * 32,
            "canary_latencies_ms": [20.1] * 32,
        }
    return common


_ROUTES = ("certify-operation", "replay-verify", "canary-evaluate")


@pytest.mark.parametrize("route", _ROUTES)
def test_unknown_operation_is_422_with_the_shared_body(
    studio: tuple[TestClient, Path], route: str
) -> None:
    client, _db_path = studio
    response = client.post(
        f"{_BASE}/{route}",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json=_body(route),
    )
    assert response.status_code == 422, f"{route}: {response.status_code} {response.text}"
    body = response.json()
    assert body == {
        "detail": "UNKNOWN_OPERATION",
        "error": "UNKNOWN_OPERATION",
        "operation_id": _UNKNOWN_OP,
    }, f"{route}: body drifted from the shared contract: {body}"


@pytest.mark.parametrize("route", _ROUTES)
def test_unknown_operation_writes_zero_ledger_rows(
    studio: tuple[TestClient, Path], route: str
) -> None:
    client, db_path = studio
    before = _count_rows(db_path)
    client.post(
        f"{_BASE}/{route}",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json=_body(route),
    )
    after = _count_rows(db_path)

    # The attempt table is the interesting one: a rejected request must not
    # leave an IN_PROGRESS claim behind, because the fencing token would then be
    # consumed by a request that never ran.
    assert after.get("l4_certification_attempts", 0) == before.get("l4_certification_attempts", 0)
    assert after.get("l4_certification_records", 0) == before.get("l4_certification_records", 0)
    assert after == before


def test_contract_body_is_the_single_source_of_truth() -> None:
    """The helper's constants are what the routes actually return."""
    assert cert_api.UNKNOWN_OPERATION_STATUS == 422
    assert cert_api.UNKNOWN_OPERATION_CODE == "UNKNOWN_OPERATION"
    from starlette.responses import JSONResponse

    response = cert_api._unknown_operation_response("x.y")
    assert isinstance(response, JSONResponse)
    assert response.status_code == 422


def test_precedence_401_then_422_then_403(studio: tuple[TestClient, Path]) -> None:
    client, _db_path = studio

    # 401: no credentials at all — authentication is settled first, even though
    # the body is also unknown-op and the project header is disallowed.
    unauth = client.post(
        f"{_BASE}/replay-verify",
        json={"operation_id": _UNKNOWN_OP, "trial_count": 3},
        headers={"x-nexus-project-id": "proj-disallowed"},
    )
    assert unauth.status_code == 401

    # 422: authenticated, unknown op, disallowed project -> the semantic verdict
    # outranks the project allowlist.
    unknown_first = client.post(
        f"{_BASE}/replay-verify",
        headers={"Authorization": f"Bearer {_TOKEN}", "x-nexus-project-id": "proj-disallowed"},
        json={"operation_id": _UNKNOWN_OP, "trial_count": 3},
    )
    assert unknown_first.status_code == 422
    assert unknown_first.json()["error"] == "UNKNOWN_OPERATION"


def test_403_still_wins_for_a_known_operation(
    studio: tuple[TestClient, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """422 applies only to unknown operations; a known one falls through to 403."""
    client, _db_path = studio
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-allowed")
    get_settings.cache_clear()
    response = client.post(
        f"{_BASE}/replay-verify",
        headers={"Authorization": f"Bearer {_TOKEN}", "x-nexus-project-id": "proj-disallowed"},
        json={
            "operation_id": "timeline.trim",
            "operation_payload": {
                "clip_asset_id": "asset-1",
                "in_point_us": 500_000,
                "out_point_us": 3_000_000,
            },
            "trial_count": 3,
        },
    )
    assert response.status_code == 403


def test_certify_operation_no_longer_answers_a_bare_400(studio: tuple[TestClient, Path]) -> None:
    """Regression guard on the exact shape that used to be returned."""
    client, _db_path = studio
    response = client.post(
        f"{_BASE}/certify-operation",
        headers={"Authorization": f"Bearer {_TOKEN}"},
        json=_body("certify-operation"),
    )
    assert response.status_code != 400
    assert response.json().get("detail") != "unknown_operation_id"
    assert response.json().get("error") == "UNKNOWN_OPERATION"
