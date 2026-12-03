"""Forensic Certification-Plane Hardening Suite (D0..D12).

Each ``test_d0_*`` .. ``test_d12_*`` function imports target symbols locally so
collection succeeds on ``origin/main`` and every test fails directly against the
corresponding ``origin/main`` defect while passing on the remediated branch.
"""

from __future__ import annotations

import ast
import inspect
import math
import os
import sqlite3
from fractions import Fraction
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient


def _sample_latencies(base_ms: float = 18.0, count: int = 35) -> list[float]:
    return [base_ms + ((i % 5) * 0.25) for i in range(count)]


def test_d0_no_mkdtemp_and_no_dir_fd_shadowing_on_certification_plane(tmp_path: Path) -> None:
    """D0: Zero ``mkdtemp`` across certification plane and zero ``dir_fd`` shadowing."""
    from nexus_ai_agent.api import studio_l4_certification_api
    from nexus_ai_agent.verification.l4_canary_and_replay import (
        deterministic_replay_oracle,
        l4_certification_orchestrator,
    )

    for mod in (
        deterministic_replay_oracle,
        l4_certification_orchestrator,
        studio_l4_certification_api,
    ):
        src = inspect.getsource(mod)
        assert "mkdtemp" not in src, f"{mod.__name__} still uses mkdtemp"

    oracle_tree = ast.parse(inspect.getsource(deterministic_replay_oracle))
    assigned_names = {
        node.id
        for node in ast.walk(oracle_tree)
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)
    }
    assert "dir_fd" not in assigned_names

    readback, verified = deterministic_replay_oracle.atomic_write_and_readback(
        tmp_path / "d0_probe.bin", b"d0-atomic-fsync-probe"
    )
    assert readback == b"d0-atomic-fsync-probe"
    assert verified is True


def test_d1_studio_principal_id_precedence_and_forged_actor_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D1: ``request.state.studio_principal_id`` takes precedence and unsigned actor fails 403."""
    from nexus_ai_agent.api import studio_l4_certification_api as cert_api
    from nexus_ai_agent.config.settings import get_settings
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorRole,
        ActorStatus,
        L4CertificationLedgerStore,
    )

    if hasattr(cert_api, "reset_ledger_cache"):
        cert_api.reset_ledger_cache()
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "d1-secret-token")
    get_settings.cache_clear()

    db_path = tmp_path / "d1_ledger.sqlite3"
    sso_principal = "studio-principal:sso-alice"
    with L4CertificationLedgerStore(db_path) as store:
        store.upsert_actor(sso_principal, role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        store.upsert_actor("other-certifier", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        if hasattr(ActorRole, "APPROVER") and hasattr(store, "record_approval"):
            store.upsert_actor("approver-1", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
            store.record_approval("media.play", {}, "approver-1")
        telem_sec = (
            cert_api.resolve_telemetry_secret(store)
            if hasattr(cert_api, "resolve_telemetry_secret")
            else b"d1-fallback"
        )

    app = FastAPI()
    app.state.l4_certification_db_path = db_path

    @app.middleware("http")
    async def _inject_sso_principal(request: Request, call_next):  # type: ignore[no-untyped-def]
        if request.headers.get("x-test-sso-principal"):
            request.state.studio_principal_id = request.headers["x-test-sso-principal"]
        return await call_next(request)

    cert_api.install_l4_certification_routes(app)
    client = TestClient(app)
    auth_headers = {
        "Authorization": "Bearer d1-secret-token",
        "x-test-sso-principal": sso_principal,
    }

    # Unsigned impersonation of another provisioned actor is rejected with 403
    forged_resp = client.post(
        "/api/v1/studio/l4-certification/certify-operation",
        headers=auth_headers,
        json={
            "actor_id": "other-certifier",
            "operation_id": "media.play",
            "canary_observations": 600,
            "canary_failures": 0,
            "short_window_observations": 600,
            "long_window_observations": 3600,
            "baseline_latencies_ms": _sample_latencies(),
            "canary_latencies_ms": _sample_latencies(18.1),
        },
    )
    assert forged_resp.status_code == 403

    # Omitting actor_id binds directly to request.state.studio_principal_id (not bearer hash)
    valid_body: dict[str, object] = {
        "operation_id": "media.play",
        "canary_observations": 600,
        "canary_failures": 0,
        "short_window_observations": 600,
        "long_window_observations": 3600,
        "baseline_latencies_ms": _sample_latencies(),
        "canary_latencies_ms": _sample_latencies(18.1),
    }
    telem_sig = cert_api.sign_certification_telemetry_payload(valid_body, secret=telem_sec)
    ok_resp = client.post(
        "/api/v1/studio/l4-certification/certify-operation",
        headers={**auth_headers, "x-nexus-telemetry-signature": telem_sig},
        json=valid_body,
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["bundle"]["actor_id"] == sso_principal


def test_d2_unconfigured_certification_ledger_fails_closed_with_http_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D2: Unconfigured ledger raises HTTP 503 instead of creating an ephemeral /tmp DB."""
    from nexus_ai_agent.api import studio_l4_certification_api as cert_api
    from nexus_ai_agent.config.settings import get_settings

    if hasattr(cert_api, "reset_ledger_cache"):
        cert_api.reset_ledger_cache()
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "d2-secret-token")
    monkeypatch.delenv("NEXUS_L4_CERT_LEDGER_DB_PATH", raising=False)
    get_settings.cache_clear()

    app = FastAPI()
    cert_api.install_l4_certification_routes(app)
    client = TestClient(app)
    headers = {"Authorization": "Bearer d2-secret-token"}

    r_get = client.get("/api/v1/studio/l4-certification/surface-contracts", headers=headers)
    assert r_get.status_code == 503
    assert r_get.json()["detail"] == "l4_certification_ledger_unconfigured"

    r_post = client.post(
        "/api/v1/studio/l4-certification/certify-operation",
        headers=headers,
        json={
            "operation_id": "media.play",
            "canary_observations": 100,
            "canary_failures": 0,
            "baseline_latencies_ms": [10.0] * 10,
            "canary_latencies_ms": [10.0] * 10,
        },
    )
    assert r_post.status_code == 503


def test_d3_editorial_trim_and_allen_closure_require_studio_caller_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D3: ``/editorial/trim`` & ``/editorial/allen-closure`` require caller auth."""
    from nexus_ai_agent.api import studio_l4_certification_api as cert_api
    from nexus_ai_agent.api.studio_web import install_studio_web
    from nexus_ai_agent.config.settings import get_settings

    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "d3-secret-token")
    get_settings.cache_clear()

    trim_body = {
        "operator": "three_four_point",
        "source_in": "0/24",
        "source_out": "48/24",
        "record_in": "0/24",
    }
    allen_body = {
        "nodes": ["A", "B"],
        "constraints": [{"from": "A", "to": "B", "relations": ["MEETS"]}],
    }

    direct_app = FastAPI()
    cert_api.install_l4_certification_routes(direct_app)
    direct_client = TestClient(direct_app)
    assert (
        direct_client.post(
            "/api/v1/studio/l4-certification/editorial/trim", json=trim_body
        ).status_code
        == 401
    )
    assert (
        direct_client.post(
            "/api/v1/studio/l4-certification/editorial/allen-closure", json=allen_body
        ).status_code
        == 401
    )

    app = FastAPI()
    install_studio_web(app)
    client = TestClient(app)

    assert (
        client.post("/api/v1/studio/l4-certification/editorial/trim", json=trim_body).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/studio/l4-certification/editorial/allen-closure", json=allen_body
        ).status_code
        == 401
    )
    auth = {"Authorization": "Bearer d3-secret-token"}
    assert (
        client.post(
            "/api/v1/studio/l4-certification/editorial/trim", headers=auth, json=trim_body
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/studio/l4-certification/editorial/allen-closure",
            headers=auth,
            json=allen_body,
        ).status_code
        == 200
    )

    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-allowed")
    assert (
        client.post(
            "/api/v1/studio/l4-certification/editorial/trim",
            headers=auth,
            json={**trim_body, "project_id": "proj-forbidden"},
        ).status_code
        == 403
    )
    monkeypatch.delenv("NEXUS_STUDIO_PROJECT_IDS", raising=False)

    from nexus_ai_agent.api import studio_editorial_trim_api

    standalone_app = FastAPI()
    standalone_app.include_router(studio_editorial_trim_api.router)
    standalone_client = TestClient(standalone_app)
    assert (
        standalone_client.post(
            "/api/v1/studio/l4-certification/editorial/trim", json=trim_body
        ).status_code
        == 401
    )
    assert (
        standalone_client.post(
            "/api/v1/studio/l4-certification/editorial/allen-closure", json=allen_body
        ).status_code
        == 401
    )
    assert (
        standalone_client.post(
            "/api/v1/studio/l4-certification/editorial/trim", headers=auth, json=trim_body
        ).status_code
        == 200
    )


def test_d4_persistent_keyring_file_created_0600_no_world_readable_or_symlink(
    tmp_path: Path,
) -> None:
    """D4: Auto-bootstrapped keyring file uses ``0o600`` perms, persists, and refuses symlinks."""
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorRole,
        ActorStatus,
        L4CertificationError,
        L4CertificationLedgerStore,
    )

    db_path = tmp_path / "d4_vault.sqlite3"
    expected_keyring_file = db_path.with_suffix(".keyring.json")

    with L4CertificationLedgerStore(db_path) as s1:
        assert expected_keyring_file.is_file()
        mode = os.stat(expected_keyring_file).st_mode & 0o777
        assert mode == 0o600
        s1.upsert_actor("cert-d4", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        s1.upsert_actor("app-d4", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        s1.record_approval("media.play", {}, "app-d4")
        bundle = s1.certify_operation(
            actor_id="cert-d4",
            operation_id="media.play",
            payload={},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(),
            canary_latencies_ms=_sample_latencies(18.1),
        )
        assert bundle.certified is True

    with L4CertificationLedgerStore(db_path) as s2:
        assert s2.verify_bundle_signature(bundle) is True

    # Symlink attack on keyring path fails closed
    symlink_db = tmp_path / "d4_symlink.sqlite3"
    target_file = tmp_path / "attacker_target.json"
    target_file.write_text("{}", encoding="utf-8")
    os.symlink(target_file, symlink_db.with_suffix(".keyring.json"))
    with pytest.raises(L4CertificationError):
        L4CertificationLedgerStore(symlink_db)


def test_d5_strict_pydantic_operation_contract_rejects_type_coercion_and_unknown_fields(
    tmp_path: Path,
) -> None:
    """D5: ``model_validate(..., strict=True)`` rejects string->float coercion & extra fields."""
    from nexus_ai_agent.verification.l4_canary_and_replay import (
        universal_operation_surface_contract as uosc,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorRole,
        ActorStatus,
        InvalidCertificationRequestError,
        L4CertificationLedgerStore,
    )

    UniversalSurfaceContractRegistry = uosc.UniversalSurfaceContractRegistry

    registry = UniversalSurfaceContractRegistry.from_runtime_registry()
    coerced = registry.validate_payload(
        "color.adjust_exposure",
        "actor-d5",
        {"clip_asset_id": "asset-1", "exposure_ev": "1.25"},
    )
    assert coerced.valid is False
    assert coerced.error_code is not None
    assert coerced.error_code.value == "SCHEMA_VALIDATION_FAILED"
    assert len(coerced.violations) >= 1

    unknown_field = registry.validate_payload(
        "color.adjust_exposure",
        "actor-d5",
        {"clip_asset_id": "asset-1", "undeclared_extra": 42},
    )
    assert unknown_field.valid is False

    with L4CertificationLedgerStore(tmp_path / "d5.sqlite3") as store:
        store.upsert_actor("cert-d5", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        with pytest.raises(InvalidCertificationRequestError):
            store.certify_operation(
                actor_id="cert-d5",
                operation_id="color.adjust_exposure",
                payload={"clip_asset_id": "asset-1", "exposure_ev": "1.25"},
                canary_observations=600,
                canary_failures=0,
                short_window_observations=600,
                long_window_observations=3600,
                baseline_latencies_ms=_sample_latencies(),
                canary_latencies_ms=_sample_latencies(18.1),
            )


def test_d6_non_circular_gate_proof_record_forbids_synthetic_and_hardcoded_true_gates(
    tmp_path: Path,
) -> None:
    """D6: ``G1..G10`` derive from real evidence; missing dual-control blocks ``G3``."""
    from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
        DeterministicReplayOracle,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorRole,
        ActorStatus,
        L4CertificationLedgerStore,
    )

    oracle = DeterministicReplayOracle()
    synthetic_report = oracle.execute_replay(
        operation_id="media.play",
        payload={},
        target=lambda _i, _w, _p: b"synthetic",
        trial_count=3,
    )
    assert getattr(synthetic_report, "real_runtime_handler_invoked", True) is False
    assert getattr(synthetic_report, "authority_bridge_verified", True) is False

    with L4CertificationLedgerStore(tmp_path / "d6.sqlite3") as store:
        store.upsert_actor("cert-d6", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        unapproved = store.certify_operation(
            actor_id="cert-d6",
            operation_id="media.play",
            payload={},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(),
            canary_latencies_ms=_sample_latencies(18.1),
        )
        assert unapproved.certified is False
        gates_by_id = {str(g.gate_id.value): g for g in unapproved.proof_record.gates}
        assert gates_by_id["G3_AUTH_AND_APPROVAL"].passed is False
        assert gates_by_id["G3_AUTH_AND_APPROVAL"].epistemic_state in ("BLOCKED", "VIOLATED")


def test_d7_gum_uncertainty_student_t_requires_n_ge_3_and_rejects_constant_multiplier() -> None:
    """D7: GUM expanded uncertainty uses Student-t(df=n-1) / sqrt(n) and abstains for n < 3."""
    from nexus_ai_agent.verification.l4_canary_and_replay import (
        deterministic_replay_oracle as dro,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
        CanaryDecision,
        WaldSPRTCanaryGate,
    )

    gate = WaldSPRTCanaryGate(min_latency_samples=1)
    rep_n2 = gate.evaluate(
        operation_id="media.play",
        canary_observations=600,
        canary_failures=0,
        short_window_total=600,
        short_window_failures=0,
        long_window_total=3600,
        long_window_failures=0,
        baseline_latencies_ms=[15.0, 15.2],
        canary_latencies_ms=[15.0, 15.2],
    )
    assert rep_n2.proof_engine_gum_state == "UNOBSERVED"
    assert rep_n2.overall_decision != CanaryDecision.PROMOTE_CANARY

    u_n2 = dro.compute_gum_uncertainty([20.0, 22.0])
    assert u_n2.epistemic_state == "UNOBSERVED"
    assert u_n2.coverage_factor_k == 0.0
    assert u_n2.expanded_uncertainty == 0.0

    samples_n3 = [10.0, 13.0, 16.0]  # mean=13.0, sample std s=3.0, s/sqrt(3)=sqrt(3)
    u_n3 = dro.compute_gum_uncertainty(samples_n3)
    assert u_n3.epistemic_state == "PASS"
    assert dro.student_t_95(2) == pytest.approx(4.3026527299, rel=1e-9)
    assert u_n3.expanded_uncertainty == pytest.approx(
        4.3026527299 * (3.0 / math.sqrt(3.0)), rel=1e-9
    )
    # Must NOT equal naive 2.0 * std (= 6.0)
    assert abs(float(u_n3.expanded_uncertainty) - 6.0) > 1.0


def test_d8_canonical_replay_invokes_real_handler_and_studio_unified_authority_bridge(
    tmp_path: Path,
) -> None:
    """D8: ``verify_canonical_operation`` runs real handler + ``StudioUnifiedAuthorityBridge``."""
    from nexus_ai_agent.adapters.studio_directory_bridge import (
        StudioUnifiedAuthorityBridge,
        canonical_binding_ref,
    )
    from nexus_ai_agent.adapters.studio_principal_auth import StudioPrincipalAuthStore
    from nexus_ai_agent.verification.l4_canary_and_replay import (
        deterministic_replay_oracle as dro,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorRole,
        ActorStatus,
        L4CertificationLedgerStore,
    )

    oracle = dro.DeterministicReplayOracle()
    assert hasattr(oracle, "verify_canonical_operation"), (
        "D8: DeterministicReplayOracle lacks verify_canonical_operation runtime bridge"
    )
    ok_rep = oracle.verify_canonical_operation(
        "color.adjust_exposure",
        {"clip_asset_id": "asset-d8", "exposure_ev": 0.25},
        trial_count=3,
    )
    assert ok_rep.verdict == dro.DeterministicReplayVerdict.PROVEN_DETERMINISTIC
    assert getattr(ok_rep, "real_runtime_handler_invoked", False) is True
    assert getattr(ok_rep, "authority_bridge_verified", False) is True

    # Revoked principal in StudioUnifiedAuthorityBridge fails closed before handler runs
    auth_store = StudioPrincipalAuthStore(tmp_path / "d8_auth.sqlite3")
    try:
        pid = dro.canonical_studio_principal_id("revoked-worker")
        auth_store.ensure_project("proj_d8", tenant_id="tenant_d8")
        from nexus_ai_agent.nagar.ibpc.authority import StudioRole

        auth_store.register_principal(
            pid,
            tenant_id="tenant_d8",
            raw_token="tok-d8-revoked",
            display_name="revoked",
            allow_system_bootstrap=True,
        )
        auth_store.grant_membership(
            "proj_d8",
            pid,
            role=StudioRole.OWNER,
            granted_by="system",
            allow_system_bootstrap=True,
        )
        auth_store.revoke_principal(
            pid,
            actor_id="system",
            project_id="proj_d8",
            allow_system_bootstrap=True,
        )
        bridge = StudioUnifiedAuthorityBridge(auth_store)
        revoked_rep = oracle.verify_canonical_operation(
            "color.adjust_exposure",
            {"clip_asset_id": "asset-d8"},
            trial_count=3,
            authority_bridge=bridge,
            principal_id=pid,
            project_id="proj_d8",
            tenant_id="tenant_d8",
            binding_ref=canonical_binding_ref(tenant_id="tenant_d8", principal_id=pid),
        )
        assert revoked_rep.verdict == dro.DeterministicReplayVerdict.EXECUTION_FAILURE
        assert getattr(revoked_rep, "authority_bridge_verified", True) is False
    finally:
        auth_store.close()

    # Synthetic replay_target passed to certify_operation cannot produce certified=True
    with L4CertificationLedgerStore(tmp_path / "d8_cert.sqlite3") as store:
        store.upsert_actor("cert-d8", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        store.upsert_actor("app-d8", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        store.record_approval("media.play", {}, "app-d8")
        b_syn = store.certify_operation(
            actor_id="cert-d8",
            operation_id="media.play",
            payload={},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(),
            canary_latencies_ms=_sample_latencies(18.1),
            replay_target=lambda _i, _w, _p: b"synthetic-echo",
        )
        assert b_syn.certified is False


def test_d9_distinct_multi_window_burn_rate_and_producer_signed_canary_telemetry(
    tmp_path: Path,
) -> None:
    """D9: Long window must strictly exceed short window & forged telemetry HMAC fails closed."""
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorRole,
        ActorStatus,
        InvalidCertificationRequestError,
        L4CertificationLedgerStore,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
        WaldSPRTCanaryGate,
        evaluate_multi_window_burn_rate,
    )

    gate = WaldSPRTCanaryGate()
    # Omitting long_window_observations fails closed
    with pytest.raises((TypeError, ValueError)):
        gate.evaluate(
            operation_id="media.play",
            canary_observations=600,
            canary_failures=0,
            baseline_latencies_ms=_sample_latencies(),
            canary_latencies_ms=_sample_latencies(18.1),
        )
    # Identical short and long observation totals fail closed
    with pytest.raises(ValueError):
        gate.evaluate(
            operation_id="media.play",
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=600,
            baseline_latencies_ms=_sample_latencies(),
            canary_latencies_ms=_sample_latencies(18.1),
        )
    # Equal short and long window durations fail closed
    with pytest.raises(ValueError):
        evaluate_multi_window_burn_rate(
            short_window_failures=0,
            short_window_total=100,
            long_window_failures=0,
            long_window_total=600,
            short_window_start_utc="2026-11-30T10:00:00Z",
            short_window_end_utc="2026-11-30T11:00:00Z",
            long_window_start_utc="2026-11-30T10:00:00Z",
            long_window_end_utc="2026-11-30T11:00:00Z",
        )
    # Forged producer telemetry_signature fails closed in both gate and orchestrator
    with L4CertificationLedgerStore(tmp_path / "d9.sqlite3") as store:
        store.upsert_actor("cert-d9", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        store.upsert_actor("app-d9", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        store.record_approval("media.play", {}, "app-d9")
        with pytest.raises(InvalidCertificationRequestError):
            store.certify_operation(
                actor_id="cert-d9",
                operation_id="media.play",
                payload={},
                canary_observations=600,
                canary_failures=0,
                short_window_observations=600,
                long_window_observations=3600,
                baseline_latencies_ms=_sample_latencies(),
                canary_latencies_ms=_sample_latencies(18.1),
                telemetry_signature="hmac-sha256:" + ("0" * 64),
            )


def test_d10_three_phase_wal_releases_lock_in_phase2_and_fences_stale_attempts_409(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D10: Phase 2 releases SQLite write lock and stale fencing token maps to HTTP 409."""
    from nexus_ai_agent.api import studio_l4_certification_api as cert_api
    from nexus_ai_agent.config.settings import get_settings
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorRole,
        ActorStatus,
        L4CertificationLedgerStore,
    )

    if hasattr(cert_api, "reset_ledger_cache"):
        cert_api.reset_ledger_cache()
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "d10-secret-token")
    get_settings.cache_clear()

    db_path = tmp_path / "d10_wal.sqlite3"
    caller_id = (
        cert_api.derive_studio_caller_id("d10-secret-token")
        if hasattr(cert_api, "derive_studio_caller_id")
        else "cert-d10"
    )
    concurrent_writes: list[bool] = []

    with L4CertificationLedgerStore(db_path) as store:
        store.upsert_actor(caller_id, role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        if hasattr(ActorRole, "APPROVER") and hasattr(store, "record_approval"):
            store.upsert_actor("app-d10", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
            store.record_approval("media.play", {}, "app-d10")
        telem_sec = (
            cert_api.resolve_telemetry_secret(store)
            if hasattr(cert_api, "resolve_telemetry_secret")
            else b"d10-fallback"
        )
        assert "expected_fencing_token" in inspect.signature(store.certify_operation).parameters, (
            "D10: certify_operation lacks 3-phase WAL expected_fencing_token fencing"
        )

        def _concurrent_writer_in_phase2(_fence: int) -> None:
            conn2 = sqlite3.connect(str(db_path), timeout=0.2)
            try:
                conn2.execute("BEGIN IMMEDIATE")
                conn2.execute(
                    "INSERT INTO l4_certification_approvals("
                    "approval_id, operation_id, payload_sha256, approver_id, approved_at"
                    ") VALUES ("
                    "'concurrent-app', 'media.stop', ?, 'app-d10', '2026-11-30T12:00:00Z'"
                    ")",
                    ("a" * 64,),
                )
                conn2.commit()
                concurrent_writes.append(True)
            finally:
                conn2.close()

        bundle = store.certify_operation(
            actor_id=caller_id,
            operation_id="media.play",
            payload={},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(),
            canary_latencies_ms=_sample_latencies(18.1),
            on_after_phase1_hook=_concurrent_writer_in_phase2,
        )
        assert concurrent_writes == [True]
        assert bundle.certified is True
        store.record_approval("media.play", {"start": "00:00:02:00"}, "app-d10")

    app = FastAPI()
    app.state.l4_certification_db_path = db_path
    cert_api.install_l4_certification_routes(app)
    client = TestClient(app)
    stale_body: dict[str, object] = {
        "operation_id": "media.play",
        "operation_payload": {"start": "00:00:02:00"},
        "expected_fencing_token": 999999,
        "canary_observations": 600,
        "canary_failures": 0,
        "short_window_observations": 600,
        "long_window_observations": 3600,
        "baseline_latencies_ms": _sample_latencies(),
        "canary_latencies_ms": _sample_latencies(18.1),
    }
    telem_sig = cert_api.sign_certification_telemetry_payload(stale_body, secret=telem_sec)
    resp_409 = client.post(
        "/api/v1/studio/l4-certification/certify-operation",
        headers={
            "Authorization": "Bearer d10-secret-token",
            "x-nexus-telemetry-signature": telem_sig,
        },
        json=stale_body,
    )
    assert resp_409.status_code == 409


def test_d11_startup_recovery_reconstructs_l4_tier_and_fails_closed_on_sqlite_tamper(
    tmp_path: Path,
) -> None:
    """D11: Reopening ledger reconstructs L4 contracts and rejects tampered ``certified=1``."""
    from nexus_ai_agent.verification.l4_canary_and_replay import (
        universal_operation_surface_contract as uosc,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorRole,
        ActorStatus,
        L4CertificationError,
        L4CertificationLedgerStore,
    )

    OperationMaturityTier = uosc.OperationMaturityTier

    db_path = tmp_path / "d11_recovery.sqlite3"
    with L4CertificationLedgerStore(db_path) as s1:
        s1.upsert_actor("cert-d11", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        if hasattr(ActorRole, "APPROVER") and hasattr(s1, "record_approval"):
            s1.upsert_actor("app-d11", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
            s1.record_approval("color.adjust_exposure", {"clip_asset_id": "a1"}, "app-d11")
        win_kw: dict[str, int] = (
            {"short_window_observations": 600, "long_window_observations": 3600}
            if "short_window_observations" in inspect.signature(s1.certify_operation).parameters
            else {}
        )
        b_ok = s1.certify_operation(
            actor_id="cert-d11",
            operation_id="color.adjust_exposure",
            payload={"clip_asset_id": "a1"},
            canary_observations=600,
            canary_failures=0,
            baseline_latencies_ms=_sample_latencies(),
            canary_latencies_ms=_sample_latencies(18.1),
            **win_kw,  # type: ignore[arg-type]
        )
        assert b_ok.certified is True
        b_unprom = s1.certify_operation(
            actor_id="cert-d11",
            operation_id="media.play",
            payload={},
            canary_observations=600,
            canary_failures=0,
            baseline_latencies_ms=_sample_latencies(),
            canary_latencies_ms=_sample_latencies(18.1),
            trial_count=2,
            **win_kw,  # type: ignore[arg-type]
        )
        assert b_unprom.certified is False

    # Fresh process restart reconstructs L4 tier immediately in __init__
    with L4CertificationLedgerStore(db_path) as s2:
        assert (
            s2.contract_registry.get_contract("color.adjust_exposure").maturity_tier
            == OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED
        )
        assert s2.list_certified_operations() == ("color.adjust_exposure",)

        # Flipping SQLite certified=1 on unpromoted record fails closed on live read AND restart
        raw = sqlite3.connect(str(db_path))
        try:
            raw.execute(
                "UPDATE l4_certification_records SET certified = 1 WHERE certification_id = ?",
                (b_unprom.certification_id,),
            )
            raw.commit()
        finally:
            raw.close()

        with pytest.raises(L4CertificationError):
            s2.list_certified_operations()

    with pytest.raises(L4CertificationError):
        L4CertificationLedgerStore(db_path)


def test_d12_jl_split_forbids_silent_rho_zero_and_enforces_correlated_power_law(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D12: ``apply_jl_split_edit`` forbids silent ``rho=0`` and enforces ``2 g_L g_R rho``."""
    from nexus_ai_agent.api.studio_web import install_studio_web
    from nexus_ai_agent.config.settings import get_settings
    from nexus_ai_agent.creative.editorial_interval_algebra.allen_interval_algebra import (
        make_rational_time,
    )
    from nexus_ai_agent.creative.editorial_interval_algebra.nonlinear_trim_calculus import (
        EditorialClip,
        EditorialTrimError,
        apply_jl_split_edit,
    )

    fps = Fraction(1, 24)
    c1 = EditorialClip(
        clip_id="c1",
        asset_id="a1",
        timeline_in=make_rational_time(0, fps),
        timeline_out=make_rational_time(100, fps),
        source_in=make_rational_time(24, fps),
        source_out=make_rational_time(124, fps),
        source_min_bound=make_rational_time(0, fps),
        source_max_bound=make_rational_time(240, fps),
    )
    c2 = EditorialClip(
        clip_id="c2",
        asset_id="a2",
        timeline_in=make_rational_time(100, fps),
        timeline_out=make_rational_time(200, fps),
        source_in=make_rational_time(24, fps),
        source_out=make_rational_time(124, fps),
        source_min_bound=make_rational_time(0, fps),
        source_max_bound=make_rational_time(240, fps),
    )

    # Silent omission of rho / correlation_coefficient / waveforms MUST raise EditorialTrimError
    with pytest.raises(EditorialTrimError):
        apply_jl_split_edit(
            left_clip=c1,
            right_clip=c2,
            audio_cut_offset=make_rational_time(-12, fps),
            crossfade_duration=make_rational_time(12, fps),
            left_rms_samples=[1.0, 1.0, 1.0],
            right_rms_samples=[1.0, 1.0, 1.0],
        )

    res_coh = apply_jl_split_edit(
        left_clip=c1,
        right_clip=c2,
        audio_cut_offset=make_rational_time(-12, fps),
        crossfade_duration=make_rational_time(12, fps),
        left_rms_samples=[1.0, 1.0, 1.0],
        right_rms_samples=[1.0, 1.0, 1.0],
        rho=1.0,
    )
    assert res_coh.energy_conserved is False
    assert res_coh.mixed_signal_power == pytest.approx(4.0 / 3.0)

    res_anti = apply_jl_split_edit(
        left_clip=c1,
        right_clip=c2,
        audio_cut_offset=make_rational_time(-12, fps),
        crossfade_duration=make_rational_time(12, fps),
        left_rms_samples=[1.0, 1.0, 1.0],
        right_rms_samples=[1.0, 1.0, 1.0],
        rho=-1.0,
    )
    assert res_anti.energy_conserved is False
    assert res_anti.mixed_signal_power == pytest.approx(2.0 / 3.0)

    res_zero = apply_jl_split_edit(
        left_clip=c1,
        right_clip=c2,
        audio_cut_offset=make_rational_time(-12, fps),
        crossfade_duration=make_rational_time(12, fps),
        left_rms_samples=[1.0, 1.0, 1.0],
        right_rms_samples=[1.0, 1.0, 1.0],
        rho=0.0,
    )
    assert res_zero.energy_conserved is True
    assert res_zero.mixed_signal_power == pytest.approx(1.0)

    # HTTP /editorial/trim jl_split without rho returns 400
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "d12-secret-token")
    get_settings.cache_clear()
    app = FastAPI()
    install_studio_web(app)
    client = TestClient(app)
    headers = {"Authorization": "Bearer d12-secret-token"}
    jl_base = {
        "operator": "jl_split",
        "left_clip": {
            "clip_id": "c1",
            "asset_id": "a1",
            "timeline_in": {"ticks": 0, "time_base": "1/24"},
            "timeline_out": {"ticks": 100, "time_base": "1/24"},
            "source_in": {"ticks": 24, "time_base": "1/24"},
            "source_out": {"ticks": 124, "time_base": "1/24"},
            "source_min_bound": 0,
            "source_max_bound": {"ticks": 240, "time_base": "1/24"},
        },
        "right_clip": {
            "clip_id": "c2",
            "asset_id": "a2",
            "timeline_in": {"ticks": 100, "time_base": "1/24"},
            "timeline_out": {"ticks": 200, "time_base": "1/24"},
            "source_in": {"ticks": 24, "time_base": "1/24"},
            "source_out": {"ticks": 124, "time_base": "1/24"},
            "source_min_bound": 0,
            "source_max_bound": {"ticks": 240, "time_base": "1/24"},
        },
        "audio_cut_offset": {"ticks": -12, "time_base": "1/24"},
        "crossfade_duration": {"ticks": 12, "time_base": "1/24"},
        "left_rms_samples": [1.0, 1.0, 1.0],
        "right_rms_samples": [1.0, 1.0, 1.0],
    }
    assert (
        client.post(
            "/api/v1/studio/l4-certification/editorial/trim", headers=headers, json=jl_base
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/studio/l4-certification/editorial/trim",
            headers=headers,
            json={**jl_base, "rho": 0.0, "correlation_coefficient": 0.0},
        ).status_code
        == 400
    )
    assert (
        client.post(
            "/api/v1/studio/l4-certification/editorial/trim",
            headers=headers,
            json={**jl_base, "rho": 0.0},
        ).status_code
        == 200
    )
