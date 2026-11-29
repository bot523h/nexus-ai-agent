"""Wave 5 — /api/playground-marketplace surface & executable L4 verifier tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.creative.playground_marketplace import studio_api_and_l4_verifier as mod
from nexus_ai_agent.creative.playground_marketplace.studio_api_and_l4_verifier import (
    ENV_DEVICE_ROOT,
    ENV_OUTPUT_ROOT,
    ENV_QUOTA_BYTES,
    ENV_SIGNING_KEY,
    L4_PASS,
    L4_UNOBSERVED,
    L4_VIOLATED,
    VERIFICATION_SCHEMA,
    MarketplaceL4Claim,
    MarketplaceL4VerificationReport,
    PlaygroundMarketplaceApiError,
    main,
    verify_passport_and_quarantine,
    verify_playground_marketplace_l4,
)

DASHBOARD_TOKEN = "dash-secret-0123456789abcdef"
SIGNING_KEY = "studio-signing-key-0123456789abcdef"


@pytest.fixture()
def deployed(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", DASHBOARD_TOKEN)
    monkeypatch.setenv(ENV_SIGNING_KEY, SIGNING_KEY)
    monkeypatch.setenv(ENV_OUTPUT_ROOT, str(tmp_path / "output"))
    monkeypatch.setenv(ENV_DEVICE_ROOT, str(tmp_path / "device"))
    monkeypatch.delenv(ENV_QUOTA_BYTES, raising=False)
    get_settings.cache_clear()
    mod.reset_marketplace_catalog_cache()
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(mod.router)
    with TestClient(app) as client:
        yield client
    get_settings.cache_clear()
    mod.reset_marketplace_catalog_cache()


def _auth():
    return {"Authorization": f"Bearer {DASHBOARD_TOKEN}"}


# --- env configuration readers -------------------------------------------------------


def test_env_readers_defaults_and_explicit(tmp_path) -> None:
    assert mod.playground_marketplace_device_root({}) is None
    assert mod.playground_marketplace_output_root({}) is None
    assert mod.playground_marketplace_device_root({ENV_DEVICE_ROOT: str(tmp_path)}) == tmp_path
    assert mod.playground_marketplace_output_root({ENV_OUTPUT_ROOT: str(tmp_path)}) == tmp_path
    assert mod.playground_marketplace_quota_bytes({}) == mod.DEFAULT_QUOTA_BYTES
    assert mod.playground_marketplace_quota_bytes({ENV_QUOTA_BYTES: "4096"}) == 4096
    with pytest.raises(PlaygroundMarketplaceApiError):
        mod.playground_marketplace_quota_bytes({ENV_QUOTA_BYTES: "junk"})
    with pytest.raises(PlaygroundMarketplaceApiError):
        mod.playground_marketplace_quota_bytes({ENV_QUOTA_BYTES: "0"})
    with pytest.raises(PlaygroundMarketplaceApiError):
        mod.playground_marketplace_signing_key({})
    with pytest.raises(PlaygroundMarketplaceApiError):
        mod.playground_marketplace_signing_key({ENV_SIGNING_KEY: "short"})
    assert len(mod.playground_marketplace_signing_key({ENV_SIGNING_KEY: SIGNING_KEY})) >= 32


# --- API surface ---------------------------------------------------------------------


def test_health_requires_auth(deployed) -> None:
    assert deployed.get("/api/playground-marketplace/health").status_code == 401
    r = deployed.get("/api/playground-marketplace/health", headers=_auth())
    assert r.status_code == 200
    body = r.json()
    assert body["packs"] == 6 and body["assets"] == 19
    assert body["device_root_configured"] and body["output_root_configured"]


def test_catalog_and_pack_detail(deployed) -> None:
    r = deployed.get("/api/playground-marketplace/catalog", headers=_auth())
    assert r.status_code == 200 and r.json()["total_packs"] == 6
    pack_id = "core_appearance_essential_v1"
    r = deployed.get(f"/api/playground-marketplace/packs/{pack_id}", headers=_auth())
    assert r.status_code == 200 and r.json()["pack_id"] == pack_id
    r = deployed.get("/api/playground-marketplace/packs/nope", headers=_auth())
    assert r.status_code == 404


def test_asset_bytes_full_range_and_416(deployed) -> None:
    url = (
        "/api/playground-marketplace/packs/core_appearance_essential_v1"
        "/assets/hair.bob.essential.001/bytes"
    )
    full = deployed.get(url, headers=_auth())
    assert full.status_code == 200 and full.headers["accept-ranges"] == "bytes"
    full_bytes = full.content
    r = deployed.get(url, headers={**_auth(), "Range": "bytes=0-99"})
    assert r.status_code == 206
    assert r.content == full_bytes[:100]
    assert r.headers["content-range"] == f"bytes 0-99/{len(full_bytes)}"
    assert r.headers["x-slice-sha256"]
    r = deployed.get(url, headers={**_auth(), "Range": "bytes=99999999-"})
    assert r.status_code == 416 and r.headers["content-range"] == f"bytes */{len(full_bytes)}"
    r = deployed.get(url, headers={**_auth(), "Range": "bogus"})
    assert r.status_code == 416
    r = deployed.get("/api/playground-marketplace/packs/nope/assets/nope/bytes", headers=_auth())
    assert r.status_code == 404
    r = deployed.get(
        "/api/playground-marketplace/packs/core_appearance_essential_v1/assets/nope/bytes",
        headers=_auth(),
    )
    assert r.status_code == 404


def test_device_gate_endpoint(deployed) -> None:
    r = deployed.get("/api/playground-marketplace/device/gate", headers=_auth())
    assert r.status_code == 200 and r.json()["gate_status"] == "INSTALL_REQUIRED"


def test_revisions_empty_then_pinned(deployed) -> None:
    r = deployed.get(
        "/api/playground-marketplace/revisions",
        headers=_auth(),
        params={"project_id": "playground-api"},
    )
    assert r.status_code == 200 and r.json()["revisions"] == []
    r = deployed.get(
        "/api/playground-marketplace/revisions",
        headers=_auth(),
        params={"project_id": "bad/../id"},
    )
    assert r.status_code in (400, 422)


def test_evaluate_passport_verify_roundtrip(deployed) -> None:
    r = deployed.post(
        "/api/playground-marketplace/evaluate",
        headers=_auth(),
        json={
            "specs": [
                {
                    "intervention_id": "U1",
                    "timestamp_q": "1/2",
                    "key_light_azimuth_deg": 90.0,
                    "rain_intensity": 0.2,
                    "rain_particle_count": 8,
                }
            ],
            "side": 16,
            "frames": 2,
            "fps": 8,
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "SEALED" and body["passport_verifier_status"] == "PASS"
    artifacts = body["artifacts"]
    for name in ("mp4", "wav", "png", "passport"):
        assert artifacts[name] and not artifacts[name].startswith("/")
    r = deployed.get(
        "/api/playground-marketplace/revisions",
        headers=_auth(),
        params={"project_id": "playground-api"},
    )
    assert len(r.json()["revisions"]) == 1
    r = deployed.post(
        "/api/playground-marketplace/passport/verify",
        headers=_auth(),
        json={"passport_name": artifacts["passport"], "mp4_name": artifacts["mp4"]},
    )
    assert r.status_code == 200 and r.json()["status"] == "VERIFIED"


def test_passport_verify_confinement(deployed) -> None:
    for passport_name, mp4_name in [
        ("../escape", "x/y.mp4"),
        ("/abs/path", "x/y.mp4"),
        ("..\\win", "x/y.mp4"),
    ]:
        r = deployed.post(
            "/api/playground-marketplace/passport/verify",
            headers=_auth(),
            json={"passport_name": passport_name, "mp4_name": mp4_name},
        )
        assert r.status_code == 400
    r = deployed.post(
        "/api/playground-marketplace/passport/verify",
        headers=_auth(),
        json={"passport_name": "missing/run/passport.json", "mp4_name": "missing/run/movie.mp4"},
    )
    assert r.status_code == 404


def test_evaluate_rejects_bad_spec_and_output_path_escape(deployed, tmp_path) -> None:
    r = deployed.post(
        "/api/playground-marketplace/evaluate",
        headers=_auth(),
        json={"specs": [{"intervention_id": "U9", "timestamp_q": "1/2"}]},
    )
    assert r.status_code == 422
    r = deployed.post(
        "/api/playground-marketplace/evaluate",
        headers=_auth(),
        json={"specs": [{"intervention_id": "U1", "timestamp_q": "not-a-fraction"}]},
    )
    assert r.status_code == 422


def test_evaluate_timestamp_q_exact_fractions(deployed) -> None:
    for bad in ["1.5.7", "abc", "1e1000", "3/"]:
        r = deployed.post(
            "/api/playground-marketplace/evaluate",
            headers=_auth(),
            json={"specs": [{"intervention_id": "U1", "timestamp_q": bad}]},
        )
        assert r.status_code == 422, bad


def test_unconfigured_deployment_is_503(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", DASHBOARD_TOKEN)
    for var in (ENV_OUTPUT_ROOT, ENV_DEVICE_ROOT):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv(ENV_SIGNING_KEY, raising=False)
    get_settings.cache_clear()
    mod.reset_marketplace_catalog_cache()
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(mod.router)
    with TestClient(app) as client:
        r = client.get("/api/playground-marketplace/health", headers=_auth())
        assert r.status_code == 200
        assert r.json()["device_root_configured"] is False
        assert (
            client.get("/api/playground-marketplace/device/gate", headers=_auth()).status_code
            == 503
        )
        assert (
            client.get(
                "/api/playground-marketplace/revisions",
                headers=_auth(),
                params={"project_id": "x"},
            ).status_code
            == 503
        )
        assert (
            client.post(
                "/api/playground-marketplace/evaluate",
                headers=_auth(),
                json={"specs": [{"intervention_id": "U1", "timestamp_q": "1/2"}]},
            ).status_code
            == 503
        )
        assert (
            client.post(
                "/api/playground-marketplace/passport/verify",
                headers=_auth(),
                json={"passport_name": "a/b.json", "mp4_name": "a/b.mp4"},
            ).status_code
            == 503
        )
    get_settings.cache_clear()
    mod.reset_marketplace_catalog_cache()


def test_quota_junk_is_503(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", DASHBOARD_TOKEN)
    monkeypatch.setenv(ENV_DEVICE_ROOT, str(tmp_path / "device"))
    monkeypatch.setenv(ENV_QUOTA_BYTES, "junk")
    get_settings.cache_clear()
    mod.reset_marketplace_catalog_cache()
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(mod.router)
    with TestClient(app) as client:
        r = client.get("/api/playground-marketplace/device/gate", headers=_auth())
        assert r.status_code == 503
    monkeypatch.delenv(ENV_QUOTA_BYTES)
    get_settings.cache_clear()
    mod.reset_marketplace_catalog_cache()


# --- passport quarantine helper ------------------------------------------------------


def test_verify_passport_and_quarantine_roundtrip(tmp_path) -> None:
    from fractions import Fraction

    from nexus_ai_agent.creative.playground_marketplace.prometheus_studio_bridge import (
        CounterfactualInterventionSpec,
        PrometheusStudioProductBridge,
    )

    with PrometheusStudioProductBridge(
        tmp_path / "out", signing_key="k" * 32, project_id="tamper-check"
    ) as bridge:
        base = bridge.create_base_universe()
        report = bridge.evaluate_counterfactuals(
            base.universe_id,
            (CounterfactualInterventionSpec(intervention_id="U1", timestamp_q=Fraction(1, 2)),),
            side=16,
            frames=1,
            fps=8,
        )
        passport_path = Path(report.passport.passport_path)
        mp4_path = Path(report.mp4_path)
        assert (
            verify_passport_and_quarantine(
                passport_path=passport_path,
                mp4_path=mp4_path,
                signing_key="k" * 32,
                quarantine_dir=tmp_path / "quar",
            )
            == mod.VERIFIED_STATUS
        )
        with mp4_path.open("ab") as handle:
            handle.write(b"\x00")
        assert (
            verify_passport_and_quarantine(
                passport_path=passport_path,
                mp4_path=mp4_path,
                signing_key="k" * 32,
                quarantine_dir=tmp_path / "quar",
            )
            == mod.QUARANTINE_STATUS
        )
        assert not mp4_path.exists()
        assert list((tmp_path / "quar").glob("*-quadrant_comparison.mp4"))


# --- L4 verifier ----------------------------------------------------------------------


def test_l4_claim_rejects_bad_status() -> None:
    with pytest.raises(PlaygroundMarketplaceApiError):
        MarketplaceL4Claim(claim="x", status="SOMETHING")


def test_l4_report_passed_property() -> None:
    claims = (MarketplaceL4Claim(claim="a", status=L4_PASS),)
    ok = MarketplaceL4VerificationReport(
        workspace="/tmp/x",
        artifact_dir="/tmp/x/y",
        claims=claims,
        created_at_utc="2026-11-29T00:00:00Z",
    )
    assert ok.passed is True
    bad = MarketplaceL4VerificationReport(
        workspace="/tmp/x",
        artifact_dir="/tmp/x/y",
        claims=(MarketplaceL4Claim(claim="a", status=L4_VIOLATED),),
        created_at_utc="2026-11-29T00:00:00Z",
    )
    assert bad.passed is False
    unobs = MarketplaceL4VerificationReport(
        workspace="/tmp/x",
        artifact_dir="/tmp/x/y",
        claims=(MarketplaceL4Claim(claim="a", status=L4_UNOBSERVED),),
        created_at_utc="2026-11-29T00:00:00Z",
    )
    assert unobs.passed is False
    assert json.loads(json.dumps(ok.to_dict()))["schema"] == VERIFICATION_SCHEMA


def test_verify_playground_marketplace_l4_end_to_end(tmp_path) -> None:
    report = verify_playground_marketplace_l4(workspace=tmp_path / "l4", signing_key="k" * 32)
    failed = [c.to_dict() for c in report.claims if c.status != L4_PASS]
    assert report.passed, failed
    assert len(report.claims) == 11
    payload = report.to_dict()
    assert payload["schema"] == VERIFICATION_SCHEMA and payload["passed"] is True


def test_verify_playground_marketplace_l4_rejects_short_key(tmp_path) -> None:
    with pytest.raises(PlaygroundMarketplaceApiError):
        verify_playground_marketplace_l4(workspace=tmp_path / "l4", signing_key="tiny")


def test_cli_verify_exits_zero_on_success(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv(ENV_SIGNING_KEY, SIGNING_KEY)
    code = main(["verify", "--workspace", str(tmp_path / "cli")])
    assert code == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert payload["passed"] is True


def test_cli_verify_fails_closed_without_key(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.delenv(ENV_SIGNING_KEY, raising=False)
    code = main(["verify", "--workspace", str(tmp_path / "cli")])
    assert code == 2
    out = capsys.readouterr().out
    assert json.loads(out)["passed"] is False


def test_cli_verify_exits_one_when_claims_fail(tmp_path, monkeypatch, capsys) -> None:
    monkeypatch.setenv(ENV_SIGNING_KEY, SIGNING_KEY)

    def _broken(**_kwargs):
        from nexus_ai_agent.creative.playground_marketplace.studio_api_and_l4_verifier import (
            MarketplaceL4Claim,
            MarketplaceL4VerificationReport,
        )

        return MarketplaceL4VerificationReport(
            workspace="w",
            artifact_dir="a",
            claims=(MarketplaceL4Claim(claim="forced", status=L4_VIOLATED, note="forced failure"),),
            created_at_utc="2026-11-29T00:00:00Z",
        )

    monkeypatch.setattr(mod, "verify_playground_marketplace_l4", _broken)
    code = main(["verify", "--workspace", str(tmp_path / "cli")])
    assert code == 1
    out = capsys.readouterr().out
    assert json.loads(out)["claims"][0]["status"] == L4_VIOLATED
