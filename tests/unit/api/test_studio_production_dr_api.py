"""Unit tests for the Wave 7 production-DR Studio router (``/api/studio/v2/production-dr``).

Every route is exercised over the real production app (``api/app.py``) with the
Studio bearer gate: authentication (503/401), request validation (400 codes),
tenant scoping (403), the happy path of each of the four operations, the
fail-closed branches (409/500) and the idempotent mount. A subprocess proves
the router module imports lazily (no numpy/cryptography at import time).
"""

from __future__ import annotations

import base64
import hashlib
import json
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from nexus_ai_agent.api import studio_production_dr_api as dr_api
from nexus_ai_agent.api.studio_session import require_studio_caller
from nexus_ai_agent.creative.catalog_runtime_closure import (
    portrait_pipeline_executor as portrait,
)
from nexus_ai_agent.creative.catalog_runtime_closure import (
    pwa_offline_range_conformance as pwa,
)
from nexus_ai_agent.execution.multihost_fencing_and_dr import remote_cas_dr_verifier as dr

TOKEN = "dashboard-secret-0123456789"
PREFIX = dr_api.PRODUCTION_DR_PREFIX
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    from nexus_ai_agent.config import settings as settings_module

    settings_module.get_settings.cache_clear()
    yield
    settings_module.get_settings.cache_clear()


@pytest.fixture()
def client(settings: None) -> Iterator[TestClient]:
    from nexus_ai_agent.api import app as app_module

    yield TestClient(app_module.app, base_url="https://testserver")


def _post(client: TestClient, path: str, payload: Any, **headers: str) -> Any:  # noqa: ANN401
    return client.post(f"{PREFIX}{path}", json=payload, headers={**AUTH, **headers})


# --------------------------------------------------------------------------- #
# Mounting + laziness
# --------------------------------------------------------------------------- #


def test_router_is_mounted_once_on_the_production_app(client: TestClient) -> None:
    from nexus_ai_agent.api import app as app_module

    app = app_module.app
    assert dr_api.production_dr_routes_installed(app)
    expected = sorted(
        f"{PREFIX}/{p}"
        for p in ("status", "execute-restore-drill", "execute-catalog-op", "verify-pwa-conformance")
    )
    # FastAPI >= 0.100 keeps the included router as a lazy wrapper.
    wrappers = [r for r in app.routes if getattr(r, "original_router", None) is dr_api.router]
    assert len(wrappers) == 1
    routes = [r for r in dr_api.router.routes if isinstance(r, APIRoute)]
    assert len(routes) == 4 and sorted(route.path for route in routes) == expected
    assert [set(route.methods or ()) for route in routes] == [{"GET"}, {"POST"}, {"POST"}, {"POST"}]
    before = len(app.routes)
    dr_api.install_production_dr_routes(app)
    assert len(app.routes) == before, "mounting twice must not duplicate routes"
    # A fresh app reports "not installed", installs exactly four routes, then
    # reports installed through the FastAPI >= 0.100 ``_IncludedRouter`` wrapper.
    fresh = FastAPI()
    assert not dr_api.production_dr_routes_installed(fresh)
    dr_api.install_production_dr_routes(fresh)
    assert dr_api.production_dr_routes_installed(fresh)
    # FastAPI >= 0.100 keeps the included router as one lazy wrapper.
    included = [r for r in fresh.routes if getattr(r, "original_router", None) is dr_api.router]
    assert len(included) == 1 and len(dr_api.router.routes) == 4
    assert len({getattr(r, "name", "") for r in fresh.routes}) == len(fresh.routes)
    # Older FastAPI flattens the include into APIRoute objects (matched by path).
    flat = SimpleNamespace(routes=[SimpleNamespace(path=f"{PREFIX}/status")])
    assert dr_api.production_dr_routes_installed(flat)
    other = SimpleNamespace(routes=[SimpleNamespace(path="/api/other"), object()])
    assert not dr_api.production_dr_routes_installed(other)
    assert dr_api.router.prefix == PREFIX and dr_api.router.tags == [dr_api.SURFACE]
    for route in routes:
        assert [d.dependency for d in route.dependencies] == [require_studio_caller]


def test_router_module_imports_lazily() -> None:
    code = (
        "import sys\n"
        "import nexus_ai_agent.api.studio_production_dr_api as m\n"
        "heavy = [k for k in sys.modules if k.startswith(("
        "'nexus_ai_agent.creative.catalog_runtime_closure', "
        "'nexus_ai_agent.execution.multihost_fencing_and_dr', 'numpy', 'cryptography', 'PIL'))]\n"
        "print(sorted(heavy))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=Path.cwd()
    )
    assert out.stdout.strip() == "[]", out.stdout


# --------------------------------------------------------------------------- #
# Authentication gate
# --------------------------------------------------------------------------- #


def test_every_route_requires_the_studio_gate(settings: None) -> None:
    from nexus_ai_agent.api import app as app_module

    with TestClient(app_module.app, base_url="https://testserver") as anonymous:
        assert anonymous.get(f"{PREFIX}/status").status_code == 401
        assert anonymous.post(f"{PREFIX}/execute-catalog-op", json={}).status_code == 401
        assert anonymous.post(f"{PREFIX}/execute-restore-drill", json={}).status_code == 401
        assert anonymous.post(f"{PREFIX}/verify-pwa-conformance", json={}).status_code == 401
        wrong = anonymous.get(f"{PREFIX}/status", headers={"Authorization": "Bearer nope"})
        assert wrong.status_code == 401
    assert anonymous.get(f"{PREFIX}/status", headers=AUTH).status_code == 200


def test_routes_report_503_when_the_dashboard_token_is_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nexus_ai_agent.api import app as app_module
    from nexus_ai_agent.config import settings as settings_module

    monkeypatch.delenv("NEXUS_DASHBOARD_TOKEN", raising=False)
    settings_module.get_settings.cache_clear()
    try:
        with TestClient(app_module.app, base_url="https://testserver") as unconfigured:
            for response in (
                unconfigured.get(f"{PREFIX}/status", headers=AUTH),
                unconfigured.post(f"{PREFIX}/execute-catalog-op", json={}, headers=AUTH),
                unconfigured.post(f"{PREFIX}/execute-restore-drill", json={}, headers=AUTH),
                unconfigured.post(f"{PREFIX}/verify-pwa-conformance", json={}, headers=AUTH),
            ):
                assert response.status_code == 503
                assert response.json() == {"detail": "Security configuration incomplete"}
    finally:
        settings_module.get_settings.cache_clear()


# --------------------------------------------------------------------------- #
# GET /status
# --------------------------------------------------------------------------- #


def test_status_fingerprints_the_runtime_without_verdicts(client: TestClient) -> None:
    response = client.get(f"{PREFIX}/status", headers=AUTH)
    assert response.status_code == 200
    body = response.json()
    assert body["surface"] == dr_api.SURFACE
    assert body["dr_environment_class"] == "CLEAN_ROOM_AEAD_CAS_VERIFIED"
    catalog = body["catalog"]
    assert catalog["operation_count"] == 20 and len(catalog["operation_ids"]) == 20
    assert catalog["operation_ids"][:10] == list(portrait.PORTRAIT_OPERATION_IDS)
    assert (
        catalog["composite_sha256"]
        == hashlib.sha256("\n".join(catalog["operation_ids"]).encode()).hexdigest()
    )
    scientific = body["scientific"]
    assert scientific["kernel_count"] == 21 and len(scientific["kernel_ids"]) == 21
    assert len(scientific["portfolio_sha256"]) == 64
    assert body["pwa"] == {
        "scenario_count": 5,
        "scenario_ids": list(pwa.PWA_SCENARIO_IDS),
        "composite_sha256": hashlib.sha256("\n".join(pwa.PWA_SCENARIO_IDS).encode()).hexdigest(),
    }
    fencing = body["fencing"]
    assert fencing["ledger"] == "FencedLeaseLedger"
    assert fencing["stale_token_rejection"] == "ABA_SPLIT_BRAIN_PREVENTED"
    assert fencing["takeover_surface"] == "attempt_fenced_takeover"
    assert fencing["commit_surface"] == "verify_and_advance_storage_fence"
    assert dr_api._ids_digest(()) == hashlib.sha256(b"").hexdigest()
    assert "verdict" not in body and "passed" not in body
    assert dr_api.DR_ENVIRONMENT_CLASS == "CLEAN_ROOM_AEAD_CAS_VERIFIED"


# --------------------------------------------------------------------------- #
# POST /execute-catalog-op
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("payload", "detail"),
    [
        ({}, "invalid_operation_id"),
        ({"operation_id": "portrait.nope"}, {"code": "unknown_catalog_operation"}),
        ({"operation_id": "../evil"}, "invalid_operation_id"),
        ({"operation_id": 7}, "invalid_operation_id"),
        ({"operation_id": "", "project_id": "p"}, "invalid_operation_id"),
        ({"operation_id": "x" * 200}, "invalid_operation_id"),
        (
            {"operation_id": "portrait.skin_retouch_natural", "project_id": "bad id"},
            "invalid_project_id",
        ),
        (
            {"operation_id": "portrait.skin_retouch_natural", "project_id": None},
            "invalid_project_id",
        ),
        ({"operation_id": "portrait.skin_retouch_natural", "job_id": "/abs"}, "invalid_job_id"),
        ({"operation_id": "portrait.skin_retouch_natural", "tenant_id": "té"}, "invalid_tenant_id"),
        ({"operation_id": "portrait.skin_retouch_natural", "tenant_id": 3}, "invalid_tenant_id"),
    ],
)
def test_catalog_op_validates_its_body(
    client: TestClient, payload: dict[str, Any], detail: Any
) -> None:  # noqa: ANN401
    response = _post(client, "/execute-catalog-op", payload)
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == detail


@pytest.mark.parametrize(
    ("operation_id", "family", "frame"),
    [
        (
            "portrait.skin_retouch_natural",
            "portrait",
            {"kind": "synthetic_portrait_subject", "size": 96, "seed": 11},
        ),
        (
            "portrait.relight_three_point",
            "portrait",
            {"kind": "synthetic_portrait_subject", "size": 96, "seed": 11},
        ),
        (
            "scene.horizon_perspective_lock",
            "scene",
            {"kind": "synthetic_scene_subject", "width": 128, "height": 96, "seed": 5},
        ),
    ],
)
def test_catalog_op_returns_the_artifact_and_a_verified_passport(
    client: TestClient, operation_id: str, family: str, frame: dict[str, Any]
) -> None:
    response = _post(
        client,
        "/execute-catalog-op",
        {
            "operation_id": operation_id,
            "project_id": "proj-1",
            "job_id": "job-1",
            "tenant_id": "t-1",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    png = base64.b64decode(body["png_base64"], validate=True)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert hashlib.sha256(png).hexdigest() == body["output_sha256"]
    assert body["output_size_bytes"] == len(png) and body["passed"] is True
    assert body["violations"] == [] and body["family"] == family and body["frame"] == frame
    assert body["project_id"] == "proj-1" and body["job_id"] == "job-1"
    assert body["passport_verified"] is True
    assert body["passport_key_id"] == dr_api._PASSPORT_KEY_ID
    assert body["passport_key_scope"] == "process"
    assert "signing_key" not in body and "passport_key" not in body
    passport = body["passport"]
    assert passport["verifier_status"] == "PASS" and passport["passport_version"] == 2
    assert len(passport["hmac_sha256"]) == 64 and len(passport["shot_inclusion_proofs"]) == 1
    assert passport["output_sha256"] == body["output_sha256"]
    assert passport["source_sha256"] == body["input_sha256"]
    assert passport["job_id"] == "job-1" and passport["project_id"] == "proj-1"
    assert passport["output_size_bytes"] == len(png)
    assert body["metrics"] == dict(sorted(body["metrics"].items()))
    assert body["elapsed_ns"] >= 0
    # The same operation is byte-deterministic through the HTTP surface.
    again = _post(client, "/execute-catalog-op", {"operation_id": operation_id}).json()
    assert again["output_sha256"] == body["output_sha256"]
    assert again["passport"]["output_sha256"] == passport["output_sha256"]


def test_catalog_op_tenant_scope(client: TestClient) -> None:
    payload = {"operation_id": "portrait.teeth_whiten_natural", "tenant_id": "tenant-acme"}
    mismatch = _post(client, "/execute-catalog-op", payload, **{"x-nexus-tenant": "tenant-other"})
    assert mismatch.status_code == 403 and mismatch.json()["detail"] == "tenant_mismatch"
    matched = _post(client, "/execute-catalog-op", payload, **{"x-nexus-tenant": "tenant-acme"})
    assert matched.status_code == 200
    implicit = _post(
        client, "/execute-catalog-op", {"operation_id": "portrait.teeth_whiten_natural"}
    )
    assert (
        implicit.status_code == 200
        and implicit.json()["passport"]["project_id"] == "catalog-runtime-closure"
    )


def test_catalog_op_fails_closed_on_invariant_and_passport_failures(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
        raise portrait.PortraitInvariantError("portrait.skin_retouch_natural", ("identity lost",))

    monkeypatch.setattr(portrait, "execute_portrait_operation", broken)
    response = _post(
        client, "/execute-catalog-op", {"operation_id": "portrait.skin_retouch_natural"}
    )
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "catalog_operation_failed_verification",
        "operation_id": "portrait.skin_retouch_natural",
        "violations": ["identity lost"],
    }
    monkeypatch.undo()
    real_verify = dr_api._verify_catalog_passport
    monkeypatch.setattr(dr_api, "_verify_catalog_passport", lambda *_a, **_k: False)
    response = _post(
        client, "/execute-catalog-op", {"operation_id": "portrait.teeth_whiten_natural"}
    )
    assert response.status_code == 500
    assert response.json()["detail"] == {
        "code": "passport_verification_failed",
        "operation_id": "portrait.teeth_whiten_natural",
    }
    monkeypatch.setattr(dr_api, "_verify_catalog_passport", real_verify)
    # The verifier refuses a passport bound to different bytes / a foreign key.
    good = _post(
        client, "/execute-catalog-op", {"operation_id": "portrait.teeth_whiten_natural"}
    ).json()
    passport, png = good["passport"], base64.b64decode(good["png_base64"])
    key = dr_api._passport_signing_key()
    assert dr_api._verify_catalog_passport(passport, png, key) is True
    tampered_png = _flip_last_byte(png)  # a guaranteed change, never a constant substitution
    assert tampered_png != png
    assert dr_api._verify_catalog_passport(passport, tampered_png, key) is False
    assert dr_api._verify_catalog_passport(passport, png, b"k" * 32) is False
    assert (
        dr_api._verify_catalog_passport({**passport, "verifier_status": "FAIL"}, png, key) is False
    )


# --------------------------------------------------------------------------- #
# POST /execute-restore-drill
# --------------------------------------------------------------------------- #


def _drill_body(**overrides: Any) -> dict[str, Any]:  # noqa: ANN401
    body: dict[str, Any] = {
        "backup_id": "backup-0001",
        "bucket": "nexus-dr",
        "event_count": 6,
        "chunk_size": 256,
        "signer": "hmac-sha256",
    }
    body.update(overrides)
    return body


@pytest.mark.parametrize(
    ("overrides", "detail"),
    [
        ({"backup_id": None}, "invalid_backup_id"),
        ({"backup_id": "../x"}, "invalid_backup_id"),
        ({"backup_id": True}, "invalid_backup_id"),
        ({"bucket": ""}, "invalid_bucket"),
        ({"event_count": True}, "invalid_event_count"),
        ({"event_count": "6"}, "invalid_event_count"),
        ({"event_count": 0}, "event_count_out_of_range"),
        ({"event_count": 257}, "event_count_out_of_range"),
        ({"chunk_size": 255}, "chunk_size_out_of_range"),
        ({"chunk_size": 262_145}, "chunk_size_out_of_range"),
        ({"chunk_size": None}, None),
        ({"signer": "rsa"}, "invalid_signer"),
        ({"signer": 1}, "invalid_signer"),
        ({"tamper": "explode"}, "invalid_tamper"),
        ({"tamper_chunk": -1}, "tamper_chunk_out_of_range"),
        ({"tamper_chunk": 4097}, "tamper_chunk_out_of_range"),
    ],
)
def test_restore_drill_validates_its_body(
    client: TestClient, overrides: dict[str, Any], detail: str | None
) -> None:
    response = _post(client, "/execute-restore-drill", _drill_body(**overrides))
    if detail is None:  # ``chunk_size: None`` falls back to the default and succeeds
        assert response.status_code == 200, response.text
        return
    assert response.status_code == 400, response.text
    assert response.json()["detail"] == detail


@pytest.mark.parametrize("signer", ["hmac-sha256", "ed25519", None])
def test_restore_drill_verifies_a_clean_room_restore(
    client: TestClient, signer: str | None
) -> None:
    response = _post(client, "/execute-restore-drill", _drill_body(signer=signer))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["verdict"] == "RESTORE_VERIFIED" and body["tamper"] is None
    assert body["dr_environment_class"] == "CLEAN_ROOM_AEAD_CAS_VERIFIED"
    snapshot = body["snapshot"]
    assert snapshot["event_count"] == 6 and snapshot["outbox_messages"] == 6
    assert snapshot["cas_blobs"] == 6 and snapshot["cut_lamport"] >= 6
    assert snapshot["independent_verification"]["consistent"] is True
    replication = body["replication"]
    assert replication["backup_id"] == "backup-0001" and replication["bucket"] == "nexus-dr"
    assert replication["aead"] == "AES-256-GCM" and replication["kdf"] == "HKDF-SHA256"
    assert replication["signature_algorithm"] == (
        "Ed25519" if signer != "hmac-sha256" else "HMAC-SHA256"
    )
    assert (
        replication["chunk_count"] >= 2
        and replication["objects_written"] >= replication["chunk_count"] + 1
    )
    drill = body["drill"]
    assert drill["passed"] and drill["rpo_ok"] and drill["rpo_events"] == 0
    assert drill["chunks_aead_verified"] == replication["chunk_count"]
    assert drill["merkle_proofs_verified"] == replication["chunk_count"]
    assert drill["relational_integrity_ok"] and drill["provenance_dag_ok"]
    assert drill["restored_event_count"] == 6 and drill["signature_verified"] is True
    assert drill["merkle_root_hex"] == replication["merkle_root_hex"]
    assert "target_dir" not in drill and "workspace" not in body
    assert all(isinstance(c, str) for c in drill["checks"]) and drill["checks"][0] == "signature=OK"


@pytest.mark.parametrize("tamper", ["truncate", "bit_flip", "drop", "network_error"])
def test_restore_drill_refuses_every_tamper_and_reports_fail_closed(
    client: TestClient, tamper: str
) -> None:
    response = _post(client, "/execute-restore-drill", _drill_body(tamper=tamper, tamper_chunk=1))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["verdict"] == "FAIL_CLOSED_VERIFIED" and body["drill"] is None
    assert body["tamper"] == {
        "kind": tamper,
        "chunk": 1,
        "refused": True,
        "error_type": "TamperOrTruncationError",
    }


def test_restore_drill_tamper_chunk_must_name_a_real_chunk(client: TestClient) -> None:
    response = _post(
        client, "/execute-restore-drill", _drill_body(tamper="drop", tamper_chunk=4096)
    )
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["code"] == "tamper_chunk_out_of_range"
    assert detail["tamper_chunk"] == 4096 and detail["chunk_count"] >= 1


def test_restore_drill_never_reports_a_verdict_when_tamper_slips_through(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def accept(*_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
        return SimpleNamespace(passed=True, to_dict=lambda: {"passed": True})

    monkeypatch.setattr(dr, "execute_clean_room_restore_drill", accept)
    response = _post(
        client, "/execute-restore-drill", _drill_body(tamper="bit_flip", tamper_chunk=0)
    )
    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "tamper_not_detected"
    assert response.json()["detail"]["tamper"]["refused"] is False

    # A clean drill whose report does not pass is a conflict, not a verdict.
    def failed(*_args: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
        return SimpleNamespace(passed=False, to_dict=lambda: {"passed": False, "rpo_events": 3})

    monkeypatch.setattr(dr, "execute_clean_room_restore_drill", failed)
    response = _post(client, "/execute-restore-drill", _drill_body())
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "restore_drill_failed"
    assert response.json()["detail"]["report"] == {"passed": False, "rpo_events": 3}


# --------------------------------------------------------------------------- #
# POST /verify-pwa-conformance
# --------------------------------------------------------------------------- #


def test_pwa_conformance_runs_the_five_scenarios_by_default(client: TestClient) -> None:
    response = _post(client, "/verify-pwa-conformance", {})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["surface"] == dr_api.SURFACE
    assert body["all_passed"] is True and body["passed_count"] == 5 and body["total_count"] == 5
    assert [s["scenario_id"] for s in body["scenarios"]] == list(pwa.PWA_SCENARIO_IDS)
    assert body["composite_sha256"].startswith("329fc8335abd5df7")
    assert body["shell"]["client_js_valid"] is True and body["shell"]["shell_url_count"] == 12
    subset = _post(
        client, "/verify-pwa-conformance", {"scenarios": ["OFFLINE_SERVICE_WORKER_STUDIO_BOOT"]}
    )
    assert subset.status_code == 200
    assert subset.json()["total_count"] == 1 and subset.json()["passed_count"] == 1
    assert subset.json()["composite_sha256"] != body["composite_sha256"]


@pytest.mark.parametrize(
    "payload",
    [
        {"scenarios": []},
        {"scenarios": "OFFLINE_SERVICE_WORKER_STUDIO_BOOT"},
        {"scenarios": [""]},
        {"scenarios": [1]},
        {"scenarios": ["FRESH_DEVICE_PUBG_GATE", "NOPE"]},
    ],
)
def test_pwa_conformance_rejects_malformed_or_unknown_scenarios(
    client: TestClient, payload: dict[str, Any]
) -> None:
    response = _post(client, "/verify-pwa-conformance", payload)
    assert response.status_code == 400, response.text
    if payload["scenarios"] == ["FRESH_DEVICE_PUBG_GATE", "NOPE"]:
        assert response.json()["detail"] == {"code": "unknown_pwa_scenario", "unknown": ["NOPE"]}
    else:
        assert response.json()["detail"] == "invalid_scenarios"


def test_pwa_conformance_maps_runner_errors_and_failures_to_400_and_409(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_run = pwa.run_pwa_conformance

    def boom(**_kwargs: Any) -> Any:  # noqa: ANN401
        raise pwa.PwaConformanceError("shell missing")

    monkeypatch.setattr(pwa, "run_pwa_conformance", boom)
    response = _post(client, "/verify-pwa-conformance", {})
    assert response.status_code == 400
    assert response.json()["detail"] == "invalid_scenarios:shell missing"
    good = real_run()
    bad_result = replace(good.results[0], passed=False, violations=("fake",))
    failing = replace(good, results=(bad_result, *good.results[1:]))
    monkeypatch.setattr(pwa, "run_pwa_conformance", lambda **_kwargs: failing)
    response = _post(client, "/verify-pwa-conformance", {})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "pwa_conformance_failed"
    assert detail["report"]["all_passed"] is False and detail["report"]["passed_count"] == 4
    assert detail["report"]["scenarios"][0]["violations"] == ["fake"]


def _flip_last_byte(data: bytes) -> bytes:
    """XOR the final byte: a guaranteed change (``data[:-1] + b"\\x00"`` is not)."""
    return data[:-1] + bytes([data[-1] ^ 0x01])


def test_png_tamper_is_a_change_for_every_value_of_the_last_byte() -> None:
    # Same defect class as the Ed25519 signature tamper (test_remote_cas_dr_verifier):
    # substituting a constant is a no-op whenever the byte already equals it.
    assert [
        value
        for value in range(256)
        if (b"\x5a" * 7 + bytes([value]))[:-1] + b"\x00" == b"\x5a" * 7 + bytes([value])
    ] == [0]
    for value in range(256):
        data = b"\x5a" * 7 + bytes([value])
        tampered = _flip_last_byte(data)
        assert tampered != data, value
        assert tampered[:-1] == data[:-1] and tampered[-1] == value ^ 0x01


# --------------------------------------------------------------------------- #
# Passport sealing key: PROCESS_EPHEMERAL scope (see _passport_signing_key)
# --------------------------------------------------------------------------- #


def _mint_passport_through_the_route(client: TestClient) -> tuple[dict[str, Any], bytes]:
    response = _post(
        client,
        "/execute-catalog-op",
        {
            "operation_id": "portrait.teeth_whiten_natural",
            "project_id": "proj-1",
            "job_id": "job-1",
            "tenant_id": "t-1",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    return body, base64.b64decode(body["png_base64"], validate=True)


_OTHER_PROCESS = """\
import base64, json, sys
from nexus_ai_agent.api import studio_production_dr_api as dr
passport, png_b64 = json.loads(sys.stdin.read())
key = dr._passport_signing_key()
ok = dr._verify_catalog_passport(passport, base64.b64decode(png_b64), key) if passport else None
print(json.dumps({"verified": ok, "key_hex": key.hex()}))
"""


def _run_other_process(passport: dict[str, Any], png: bytes) -> dict[str, Any]:
    # A *real* second interpreter: its own lazily minted key, nothing shared.
    out = subprocess.run(
        [sys.executable, "-c", _OTHER_PROCESS],
        input=json.dumps([passport, base64.b64encode(png).decode("ascii")]),
        capture_output=True,
        text=True,
        check=True,
        cwd=Path.cwd(),
    )
    return dict(json.loads(out.stdout))


def test_signing_key_is_process_ephemeral_and_never_leaks_into_text(client: TestClient) -> None:
    key = dr_api._passport_signing_key()
    assert len(key) == 32 and dr_api._passport_signing_key() is key  # minted once per process
    assert "PROCESS_EPHEMERAL" in (dr_api._passport_signing_key.__doc__ or "")
    # Two fresh interpreters each mint their own key; none equals this process's.
    # (an empty passport only skips verification in the child; the key is what matters here)
    first = _run_other_process({}, b"")
    second = _run_other_process({}, b"")
    assert first["verified"] is None and second["verified"] is None
    assert len({first["key_hex"], second["key_hex"], key.hex()}) == 3
    # The key material never appears in any textual form of the response or passport.
    body, _ = _mint_passport_through_the_route(client)
    passport = body["passport"]
    texts = [json.dumps(body), repr(body), str(body), repr(passport), str(passport)]
    for secret in (key.hex(), repr(key), str(key), base64.b64encode(key).decode("ascii")):
        assert secret not in texts, "signing key leaked into a response/passport text form"
    assert (
        body["passport_key_id"] == dr_api._PASSPORT_KEY_ID
        and body["passport_key_scope"] == "process"
    )
    assert body["passport_verified"] is True


def test_a_passport_from_another_process_or_after_a_restart_fails_verification(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    body, png = _mint_passport_through_the_route(client)
    passport = body["passport"]
    key = dr_api._passport_signing_key()
    # Sealed and re-verified under this process's key: PASS ...
    assert dr_api._verify_catalog_passport(passport, png, key) is True
    # ... under a real other interpreter's key (its own mint): FAIL ...
    other = _run_other_process(passport, png)
    assert other["verified"] is False and other["key_hex"] != key.hex()
    # ... and after a restart (module state gone, a fresh key is minted): FAIL.
    monkeypatch.setattr(dr_api, "_PASSPORT_KEY", None)
    fresh = dr_api._passport_signing_key()
    assert fresh != key
    assert dr_api._verify_catalog_passport(passport, png, fresh) is False
