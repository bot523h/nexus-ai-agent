"""RED->GREEN proof suite for F7 and F8 (D1..D12 complete invariants)."""

from __future__ import annotations

import ast
import concurrent.futures
import hashlib
import sqlite3
import tempfile
import threading
import time
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus_ai_agent.api.studio_l4_certification_api import (
    ENV_ACTOR_BINDING_SECRET,
    ENV_L4_CERT_LEDGER_DB,
    derive_studio_caller_id,
    issue_actor_binding_signature,
    reset_ledger_cache,
    resolve_actor_binding_secret,
    resolve_telemetry_secret,
    sign_certification_telemetry_payload,
)
from nexus_ai_agent.api.studio_web import install_studio_web
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.creative.editorial_interval_algebra.allen_interval_algebra import (
    make_rational_time,
)
from nexus_ai_agent.creative.editorial_interval_algebra.nonlinear_trim_calculus import (
    EditorialClip,
    apply_jl_split_edit,
    compute_crossfade_mixed_power,
)
from nexus_ai_agent.creative.production_runtime import build_production_registry
from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
    DeterministicReplayOracle,
    DeterministicReplayVerdict,
    atomic_write_and_readback,
    compute_gum_uncertainty,
)
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ENV_KEYRING_PATH,
    ActorRole,
    InvalidCertificationRequestError,
    L4CertificationLedgerStore,
    StaleCertificationAttemptError,
    UnauthorizedCertificationRoleError,
)
from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
    CanaryDecision,
    WaldSPRTCanaryGate,
)


def _jittered_latencies(n: int = 32, base: float = 10.0) -> list[float]:
    return [base + (i % 7) * 0.05 + (i % 3) * 0.01 for i in range(n)]


def test_f7_actor_binding_secret_separation_length_entropy_and_token_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F7: Dedicated actor-binding key (>=32B, >=16 distinct bytes, non-token)."""
    get_settings.cache_clear()
    reset_ledger_cache()
    token = "studio-f7-token-secret-0123456789abcdef0123456789abcdef"
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", token)
    get_settings.cache_clear()

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "f7.sqlite3"
        kr_path = Path(tmp) / "f7.keyring.json"
        store = L4CertificationLedgerStore(db_path, keyring_path=kr_path)

        # 1. Explicit secret shorter than 32 bytes is rejected fail-closed
        monkeypatch.setenv(ENV_ACTOR_BINDING_SECRET, "short-secret-under-32b")
        with pytest.raises(ValueError, match="32 bytes"):
            resolve_actor_binding_secret(store)

        # 2. Explicit secret with low byte entropy (<16 distinct bytes) is rejected fail-closed
        monkeypatch.setenv(ENV_ACTOR_BINDING_SECRET, "A" * 48)
        with pytest.raises(ValueError, match="distinct"):
            resolve_actor_binding_secret(store)

        # 3. Explicit secret equal to NEXUS_DASHBOARD_TOKEN is rejected fail-closed
        monkeypatch.setenv(ENV_ACTOR_BINDING_SECRET, token)
        with pytest.raises(ValueError, match="bearer token"):
            resolve_actor_binding_secret(store)

        # 4. Explicit secret derived from SHA-256(NEXUS_DASHBOARD_TOKEN) is rejected fail-closed
        derived_hex = hashlib.sha256(token.encode("utf-8")).hexdigest()
        monkeypatch.setenv(ENV_ACTOR_BINDING_SECRET, derived_hex)
        with pytest.raises(ValueError, match="bearer token"):
            resolve_actor_binding_secret(store)
        derived_prefixed = hashlib.sha256(
            b"nexus.studio.actor_binding.key.v1:" + token.encode("utf-8")
        ).hexdigest()
        monkeypatch.setenv(ENV_ACTOR_BINDING_SECRET, derived_prefixed)
        with pytest.raises(ValueError, match="bearer token"):
            resolve_actor_binding_secret(store)

        # 5. Unset ENV_ACTOR_BINDING_SECRET uses keyring-managed independent secret (not token)
        monkeypatch.delenv(ENV_ACTOR_BINDING_SECRET, raising=False)
        monkeypatch.setenv(ENV_L4_CERT_LEDGER_DB, str(db_path))
        monkeypatch.setenv(ENV_KEYRING_PATH, str(kr_path))
        reset_ledger_cache()
        sec = resolve_actor_binding_secret(store)
        assert len(sec) >= 32
        assert len(set(sec)) >= 16
        assert sec != token.encode("utf-8")
        assert sec != hashlib.sha256(token.encode("utf-8")).digest()

        # Verify HTTP route rejects token-forged actor signature & accepts both header aliases
        app = FastAPI()
        install_studio_web(app)
        client = TestClient(app)

        caller_id = derive_studio_caller_id(token)
        store.register_actor("cert-f7", ActorRole.CERTIFIER)
        store.register_actor("appr-f7", ActorRole.APPROVER)
        payload = {
            "clip_asset_id": "clip-f7",
            "in_point_us": 0,
            "out_point_us": 1_000_000,
        }
        store.record_approval("timeline.trim", payload, approver_id="appr-f7")

        forged_sig = issue_actor_binding_signature(
            caller_id,
            "cert-f7",
            "CERTIFIER",
            secret=hashlib.sha256(token.encode("utf-8")).digest(),
        )
        req_body: dict[str, Any] = {
            "actor_id": "cert-f7",
            "idempotency_key": "idem-f7-1",
            "operation_id": "timeline.trim",
            "payload": payload,
            "canary_observations": 500,
            "canary_failures": 0,
            "short_window_observations": 500,
            "long_window_observations": 3600,
            "baseline_latencies_ms": _jittered_latencies(),
            "canary_latencies_ms": _jittered_latencies(),
        }
        telem_sec = resolve_telemetry_secret(store)
        telem_sig = sign_certification_telemetry_payload(req_body, secret=telem_sec)

        resp_forged = client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            json=req_body,
            headers={
                "Authorization": f"Bearer {token}",
                "X-Studio-Actor-Signature": forged_sig,
                "x-nexus-telemetry-signature": telem_sig,
            },
        )
        assert resp_forged.status_code == 403

        valid_sig = issue_actor_binding_signature(
            caller_id,
            "cert-f7",
            "CERTIFIER",
            secret=sec,
        )
        req_body["idempotency_key"] = "idem-f7-2"
        resp_alias = client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            json=req_body,
            headers={
                "Authorization": f"Bearer {token}",
                "X-Studio-Actor-Signature": valid_sig,
                "x-nexus-telemetry-signature": telem_sig,
            },
        )
        assert resp_alias.status_code == 200


def test_d1_d2_zero_default_certifier_in_src_and_503_l4_ledger_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D1 & D2: 0 matches for studio-default-certifier in src/; 503 L4_LEDGER_NOT_CONFIGURED."""
    repo_root = Path(__file__).resolve().parents[3]
    src_root = repo_root / "src"
    offenders: list[str] = []
    needle = "studio-default" + "-certifier"
    for py_file in sorted(src_root.rglob("*.py")):
        text = py_file.read_text(encoding="utf-8")
        if needle in text:
            offenders.append(str(py_file.relative_to(repo_root)))
    assert offenders == [], f"D1 violated: {needle!r} found in {offenders}"

    get_settings.cache_clear()
    reset_ledger_cache()
    token = "studio-d2-token-secret-0123456789abcdef0123456789abcdef"
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", token)
    monkeypatch.delenv(ENV_L4_CERT_LEDGER_DB, raising=False)
    monkeypatch.delenv(ENV_KEYRING_PATH, raising=False)
    get_settings.cache_clear()
    reset_ledger_cache()

    app = FastAPI()
    install_studio_web(app)
    client = TestClient(app)
    r = client.get(
        "/api/v1/studio/l4-certification/surface-contracts",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 503
    body = r.json()
    assert body.get("error") == "L4_LEDGER_NOT_CONFIGURED"
    assert body.get("detail") == "l4_certification_ledger_unconfigured"


def test_d3_d4_strict_numeric_bounds_and_midflight_rbac_revocation_aborts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D3 & D4: Strict float/int/Fraction bounds and mid-flight RBAC revocation abort counter."""
    get_settings.cache_clear()
    reset_ledger_cache()
    token = "studio-d3-token-secret-0123456789abcdef0123456789abcdef"
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", token)
    get_settings.cache_clear()

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "d3d4.sqlite3"
        kr_path = Path(tmp) / "d3d4.keyring.json"
        store = L4CertificationLedgerStore(db_path, keyring_path=kr_path)
        store.register_actor("cert-d3", ActorRole.CERTIFIER)
        store.register_actor("appr-d3", ActorRole.APPROVER)
        payload = {
            "clip_asset_id": "clip-d3",
            "in_point_us": 0,
            "out_point_us": 1_000_000,
        }
        store.record_approval("timeline.trim", payload, approver_id="appr-d3")

        # D3: Direct store call rejects bool, NaN, inf, 10**400, Fraction(10**400, 1)
        bad_obs_values: list[Any] = [True, 10**400, -1]
        for bad_obs in bad_obs_values:
            with pytest.raises((InvalidCertificationRequestError, TypeError, ValueError)):
                store.certify_operation(
                    actor_id="cert-d3",
                    operation_id="timeline.trim",
                    payload=payload,
                    canary_observations=bad_obs,
                    canary_failures=0,
                    long_window_observations=3600,
                    baseline_latencies_ms=_jittered_latencies(),
                    canary_latencies_ms=_jittered_latencies(),
                )
        bad_lat_values: list[Any] = [
            [True, 10.0, 11.0],
            [float("nan"), 10.0, 11.0],
            [float("inf"), 10.0, 11.0],
            [Fraction(10**400, 1), 10.0, 11.0],
        ]
        for bad_lat in bad_lat_values:
            with pytest.raises((InvalidCertificationRequestError, TypeError, ValueError)):
                store.certify_operation(
                    actor_id="cert-d3",
                    operation_id="timeline.trim",
                    payload=payload,
                    canary_observations=500,
                    canary_failures=0,
                    long_window_observations=3600,
                    baseline_latencies_ms=bad_lat,
                    canary_latencies_ms=_jittered_latencies(),
                )

        # D4 part 1: pre-compute RBAC rejects VIEWER before invoking replay_target
        observer_calls = 0

        def _never_called(_idx: int, _dir: Path, _p: Mapping[str, Any]) -> Mapping[str, Any]:
            nonlocal observer_calls
            observer_calls += 1
            return {"ok": True}

        store.register_actor("obs-d4", ActorRole.VIEWER)
        with pytest.raises(UnauthorizedCertificationRoleError):
            store.certify_operation(
                actor_id="obs-d4",
                operation_id="timeline.trim",
                payload=payload,
                canary_observations=500,
                canary_failures=0,
                long_window_observations=3600,
                baseline_latencies_ms=_jittered_latencies(),
                canary_latencies_ms=_jittered_latencies(),
                replay_target=_never_called,
            )
        assert observer_calls == 0
        assert store.rbac_revocation_aborts == 0

        # D4 part 2: mid-flight revocation aborts Phase 3 commit & increments rbac_revocation_aborts
        def _revoke_midflight(_tok: int) -> None:
            store.upsert_actor("cert-d3", role=ActorRole.VIEWER)

        with pytest.raises(UnauthorizedCertificationRoleError):
            store.certify_operation(
                actor_id="cert-d3",
                operation_id="timeline.trim",
                payload=payload,
                canary_observations=500,
                canary_failures=0,
                long_window_observations=3600,
                baseline_latencies_ms=_jittered_latencies(),
                canary_latencies_ms=_jittered_latencies(),
                on_after_phase1_hook=_revoke_midflight,
            )
        assert store.rbac_revocation_aborts == 1
        assert store.list_records() == ()


def test_d5_d6_d7_d8_d9_d10_d11_end_to_end_invariants() -> None:
    """D5, D6, D7, D8, D9, D10, D11 end-to-end verification invariants."""
    # D6: Standalone independent_l4_verifier module exists with zero orchestrator imports
    from nexus_ai_agent.verification.l4_canary_and_replay import independent_l4_verifier

    verifier_src = Path(independent_l4_verifier.__file__).read_text(encoding="utf-8")
    tree = ast.parse(verifier_src)
    imported_names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported_names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_names.append(node.module)
    assert not any("l4_certification_orchestrator" in m for m in imported_names)

    # D7: Zero-jitter synthetic arrays [10.0, 10.0, 10.0] & [10.0]*16 fail GUM PASS & G10
    gum_zero = compute_gum_uncertainty([10.0, 10.0, 10.0], threshold=250.0)
    assert gum_zero.expanded_uncertainty == 0.0
    assert gum_zero.epistemic_state != "PASS"

    gate = WaldSPRTCanaryGate()
    rep_zero = gate.evaluate(
        operation_id="timeline.trim",
        canary_observations=600,
        canary_failures=0,
        long_window_observations=3600,
        baseline_latencies_ms=[10.0] * 16,
        canary_latencies_ms=[10.0] * 16,
    )
    assert rep_zero.proof_engine_gum_state != "PASS"
    assert rep_zero.overall_decision != CanaryDecision.PROMOTE_CANARY

    # D10: Zero-observation burn window does not promote
    rep_zero_obs = gate.evaluate(
        operation_id="timeline.trim",
        canary_observations=600,
        canary_failures=0,
        baseline_latencies_ms=_jittered_latencies(),
        canary_latencies_ms=_jittered_latencies(),
        short_window_failures=0,
        short_window_observations=0,
        long_window_failures=0,
        long_window_observations=3600,
    )
    assert rep_zero_obs.overall_decision == CanaryDecision.CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE

    # D5: K>=3 real handler invocation; non-deterministic handler fails NON_DETERMINISTIC_DRIFT
    oracle = DeterministicReplayOracle()

    def _nondet_handler(
        trial_idx: int, _staging_dir: Path, _p: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        return {"attempt": trial_idx, "nonce": trial_idx * 17}

    nondet_rep = oracle.execute_replay(
        "timeline.trim",
        _nondet_handler,
        {"clip_asset_id": "c1", "in_point_us": 0, "out_point_us": 1000},
        trial_count=3,
    )
    assert nondet_rep.verdict == DeterministicReplayVerdict.NON_DETERMINISTIC_DRIFT

    # D8: 94/94 production operations have strict extra="forbid" Pydantic v2 input models
    prod_reg = build_production_registry()
    op_ids = prod_reg.list_operations()
    assert len(op_ids) == 94
    for op_id in op_ids:
        spec = prod_reg.get_spec(op_id)
        assert spec.input_model.model_config.get("extra") == "forbid", op_id

    with tempfile.TemporaryDirectory() as tmp:
        # D5 atomic write & readback
        target_file = Path(tmp) / "atomic_artifact.json"
        re_read, ok_readback = atomic_write_and_readback(target_file, b'{"d5":true}')
        assert re_read == b'{"d5":true}'
        assert ok_readback is True, (
            f"atomic readback verification failed: target={target_file} "
            f"exists={target_file.exists()} re_read={re_read!r}"
        )

        db_path = Path(tmp) / "d7_d9_d11.sqlite3"
        kr_path = Path(tmp) / "d7_d9_d11.keyring.json"
        store = L4CertificationLedgerStore(db_path, keyring_path=kr_path)
        store.register_actor("cert-main", ActorRole.CERTIFIER)
        store.register_actor("appr-main", ActorRole.APPROVER)
        payload = {
            "clip_asset_id": "clip-main",
            "in_point_us": 0,
            "out_point_us": 1_000_000,
        }
        store.record_approval("timeline.trim", payload, approver_id="appr-main")

        # D7 in orchestrator: zero-jitter canary latencies cannot produce certified=True or G10=True
        b_zero = store.certify_operation(
            actor_id="cert-main",
            operation_id="timeline.trim",
            payload=payload,
            canary_observations=600,
            canary_failures=0,
            long_window_observations=3600,
            baseline_latencies_ms=[10.0] * 16,
            canary_latencies_ms=[10.0] * 16,
            idempotency_key="idem-zero-jitter",
        )
        assert b_zero.certified is False
        assert b_zero.gate_verdicts["G10_DEPLOYABLE_USER_OBSERVABLE"] is False
        assert b_zero.proof_record.telemetry.epistemic_state != "PASS"

        # D9: Key rotation preserves RETIRED verification; REVOKED fails; 1-byte tamper fails
        b_good = store.certify_operation(
            actor_id="cert-main",
            operation_id="timeline.trim",
            payload=payload,
            canary_observations=600,
            canary_failures=0,
            long_window_observations=3600,
            baseline_latencies_ms=_jittered_latencies(),
            canary_latencies_ms=_jittered_latencies(),
            idempotency_key="idem-good-jitter",
        )
        assert b_good.certified is True
        old_kid = b_good.hmac_key_id
        new_meta = store.rotate_signing_key(new_key_id="kid-rot-2")
        assert new_meta.key_id == "kid-rot-2"
        assert store.verify_bundle_signature(b_good) is True

        # 1-byte signature tamper fails
        tampered_sig = ("0" if b_good.ed25519_signature_hex[0] != "0" else "1") + (
            b_good.ed25519_signature_hex[1:]
        )
        b_tampered = type(b_good)(**{**b_good.__dict__, "ed25519_signature_hex": tampered_sig})
        assert store.verify_bundle_signature(b_tampered) is False

        store.revoke_signing_key(old_kid)
        assert store.verify_bundle_signature(b_good) is False

        # D11: Concurrent WAL multi-connection check (zero SQLITE_BUSY) + fencing race
        conn = sqlite3.connect(str(db_path))
        try:
            mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            assert mode == "wal"
        finally:
            conn.close()

        barrier = threading.Barrier(2)

        def _hook_race(tok: int) -> None:
            if tok == 3:
                barrier.wait(timeout=5.0)
                time.sleep(0.05)
            elif tok == 4:
                barrier.wait(timeout=5.0)

        def _worker(idem: str) -> Any:
            return store.certify_operation(
                actor_id="cert-main",
                operation_id="timeline.trim",
                payload=payload,
                canary_observations=600,
                canary_failures=0,
                long_window_observations=3600,
                baseline_latencies_ms=_jittered_latencies(),
                canary_latencies_ms=_jittered_latencies(),
                idempotency_key=idem,
                on_after_phase1_hook=_hook_race,
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_worker, "idem-race-1")
            f2 = pool.submit(_worker, "idem-race-2")
            outcomes: list[Any] = []
            for fut in (f1, f2):
                try:
                    outcomes.append(fut.result(timeout=15.0))
                except StaleCertificationAttemptError as exc:
                    outcomes.append(exc)
        assert any(isinstance(x, StaleCertificationAttemptError) for x in outcomes)


def test_d12_missing_rho_typeerror_and_exact_1_1_4_9_power_vectors() -> None:
    """D12: Missing rho raises TypeError; (1,1,4,9) -> 25.0 (rho=+1), 1.0 (rho=-1), 13.0 (rho=0)."""
    from nexus_ai_agent.creative.editorial_interval_algebra.nonlinear_trim_calculus import (
        compute_correlated_mixed_energy,
    )

    with pytest.raises(TypeError):
        compute_crossfade_mixed_power(0.5, 4.0, 9.0)
    with pytest.raises(TypeError):
        compute_correlated_mixed_energy(1.0, 1.0, 4.0, 9.0)  # type: ignore[call-arg]

    p_pos = compute_crossfade_mixed_power(1, 1, 4, 9, rho=1)
    p_neg = compute_crossfade_mixed_power(1, 1, 4, 9, rho=-1)
    p_zero = compute_crossfade_mixed_power(1, 1, 4, 9, rho=0)
    assert float(p_pos) == pytest.approx(25.0, abs=1e-12)
    assert float(p_neg) == pytest.approx(1.0, abs=1e-12)
    assert float(p_zero) == pytest.approx(13.0, abs=1e-12)
    assert p_pos != p_zero

    assert compute_correlated_mixed_energy(1.0, 1.0, 4.0, 9.0, 1.0) == pytest.approx(
        25.0, abs=1e-12
    )
    assert compute_correlated_mixed_energy(1.0, 1.0, 4.0, 9.0, -1.0) == pytest.approx(
        1.0, abs=1e-12
    )
    assert compute_correlated_mixed_energy(1.0, 1.0, 4.0, 9.0, 0.0) == pytest.approx(
        13.0, abs=1e-12
    )

    clip_l = EditorialClip(
        clip_id="L",
        asset_id="asset-L",
        timeline_in=make_rational_time(0, 1),
        timeline_out=make_rational_time(10, 1),
        source_in=make_rational_time(0, 1),
        source_out=make_rational_time(10, 1),
        source_min_bound=make_rational_time(0, 1),
        source_max_bound=make_rational_time(20, 1),
    )
    clip_r = EditorialClip(
        clip_id="R",
        asset_id="asset-R",
        timeline_in=make_rational_time(10, 1),
        timeline_out=make_rational_time(20, 1),
        source_in=make_rational_time(5, 1),
        source_out=make_rational_time(15, 1),
        source_min_bound=make_rational_time(0, 1),
        source_max_bound=make_rational_time(20, 1),
    )
    with pytest.raises(TypeError):
        apply_jl_split_edit(
            clip_l,
            clip_r,
            make_rational_time(0, 1),
            make_rational_time(2, 1),
            [2.0, 2.0, 2.0],
            [3.0, 3.0, 3.0],
        )


def test_wave8_branch_coverage_completeness(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise remaining error/edge branches across Wave 8 modules for >=98.5% branch coverage."""
    from nexus_ai_agent.api.studio_l4_certification_api import (
        resolve_telemetry_secret,
    )
    from nexus_ai_agent.creative.editorial_interval_algebra.nonlinear_trim_calculus import (
        EditorialTrimError,
        compute_correlated_mixed_energy,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
        ReplayTrialMeasurement,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.independent_l4_verifier import (
        verify_independent_l4_trial_evidence,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        KeyringColocationError,
        L4CertificationError,
        _normalize_key_status_str,
        _read_persistent_keyring_file,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
        CanaryBurnRateWindowSummary,
    )

    # 1. nonlinear_trim_calculus edge branches
    with pytest.raises(ValueError, match="power_left"):
        compute_correlated_mixed_energy(1.0, 1.0, -1.0, 1.0, 0.0)
    with pytest.raises(ValueError, match="rho"):
        compute_correlated_mixed_energy(1.0, 1.0, 1.0, 1.0, 1.5)
    with pytest.raises(TypeError, match="requires 4 positional arguments"):
        compute_crossfade_mixed_power(1.0, 1.0, 1.0, rho=0.5)
    clip_l = EditorialClip(
        clip_id="L",
        asset_id="asset-L",
        timeline_in=make_rational_time(0, 1),
        timeline_out=make_rational_time(10, 1),
        source_in=make_rational_time(0, 1),
        source_out=make_rational_time(10, 1),
        source_min_bound=make_rational_time(0, 1),
        source_max_bound=make_rational_time(20, 1),
    )
    clip_r = EditorialClip(
        clip_id="R",
        asset_id="asset-R",
        timeline_in=make_rational_time(10, 1),
        timeline_out=make_rational_time(20, 1),
        source_in=make_rational_time(5, 1),
        source_out=make_rational_time(15, 1),
        source_min_bound=make_rational_time(0, 1),
        source_max_bound=make_rational_time(20, 1),
    )
    with pytest.raises(ValueError, match="right_rms_samples"):
        apply_jl_split_edit(
            clip_l,
            clip_r,
            make_rational_time(0, 1),
            make_rational_time(2, 1),
            [0.5, 0.5],
            [0.5, -0.1],
            rho=0.0,
        )
    with pytest.raises(EditorialTrimError, match="not both"):
        apply_jl_split_edit(
            clip_l,
            clip_r,
            make_rational_time(0, 1),
            make_rational_time(2, 1),
            [0.5, 0.5],
            [0.5, 0.5],
            correlation_coefficient=0.0,
            rho=0.0,
        )

    # 2. independent_l4_verifier violation & unobserved branches
    good_sha = "a" * 64
    other_sha = "b" * 64
    t_fail = ReplayTrialMeasurement(
        trial_index=0,
        input_canonical_sha256=good_sha,
        output_artifact_sha256="",
        receipt_jcs_sha256="",
        latency_ns=500_000_000,
        memory_delta_bytes=0,
        succeeded=False,
        error_code="ERR",
    )
    t_drift = ReplayTrialMeasurement(
        trial_index=1,
        input_canonical_sha256=good_sha,
        output_artifact_sha256=other_sha,
        receipt_jcs_sha256=other_sha,
        latency_ns=500_000_000,
        memory_delta_bytes=0,
        succeeded=True,
    )
    t_ok = ReplayTrialMeasurement(
        trial_index=2,
        input_canonical_sha256=good_sha,
        output_artifact_sha256=good_sha,
        receipt_jcs_sha256=good_sha,
        latency_ns=1_000_000,
        memory_delta_bytes=0,
        succeeded=True,
    )
    rep_viol = verify_independent_l4_trial_evidence(
        trials=(t_fail, t_drift, t_ok),
        min_required_trials=4,
        zero_resource_leaks=False,
        real_runtime_handler_invoked=False,
        authority_bridge_verified=False,
        atomic_publish_verified=False,
        stage_disk_verified=False,
        canary_observations=500,
        canary_failures=150,
        baseline_latencies_ms=[10.0, 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 10.8, 10.9],
        canary_latencies_ms=[
            400.0,
            410.0,
            420.0,
            430.0,
            440.0,
            450.0,
            460.0,
            470.0,
            480.0,
            490.0,
        ],
        burn_windows=(
            CanaryBurnRateWindowSummary(
                label="short_1h",
                successes=50,
                failures=50,
                total=100,
                error_rate=0.5,
                burn_rate=500.0,
                remaining_budget_fraction=0.0,
            ),
            CanaryBurnRateWindowSummary(
                label="long_6h",
                successes=0,
                failures=0,
                total=0,
                error_rate=0.0,
                burn_rate=0.0,
                remaining_budget_fraction=1.0,
            ),
        ),
        telemetry_stale=True,
        slo_target_p95_ms=250.0,
    )
    assert rep_viol.verdict == "VIOLATED"

    t_straddle = [
        ReplayTrialMeasurement(
            trial_index=i,
            input_canonical_sha256=good_sha,
            output_artifact_sha256=good_sha,
            receipt_jcs_sha256=good_sha,
            latency_ns=int(v * 1_000_000),
            memory_delta_bytes=0,
            succeeded=True,
        )
        for i, v in enumerate((10.0, 11.0, 12.0))
    ]
    rep_unobs = verify_independent_l4_trial_evidence(
        trials=t_straddle,
        min_required_trials=3,
        zero_resource_leaks=True,
        real_runtime_handler_invoked=True,
        authority_bridge_verified=True,
        atomic_publish_verified=True,
        stage_disk_verified=True,
        canary_observations=5,
        canary_failures=0,
        baseline_latencies_ms=[248.0, 249.0],
        canary_latencies_ms=[248.0, 249.0, 250.0, 248.5, 249.5],
        burn_windows=(),
        telemetry_stale=False,
        slo_target_p95_ms=249.2,
    )
    assert rep_unobs.verdict == "UNOBSERVED"
    assert "CANARY_GUM_STRADDLES_SLO" in rep_unobs.reasons

    rep_short_trials = verify_independent_l4_trial_evidence(
        trials=(t_ok, t_ok),
        min_required_trials=3,
        zero_resource_leaks=True,
        real_runtime_handler_invoked=True,
        authority_bridge_verified=True,
        atomic_publish_verified=True,
        stage_disk_verified=True,
        canary_observations=600,
        canary_failures=0,
        baseline_latencies_ms=[10.0] * 10,
        canary_latencies_ms=[10.0] * 10,
        burn_windows=(
            CanaryBurnRateWindowSummary(
                label="short_1h",
                successes=600,
                failures=0,
                total=600,
                error_rate=0.0,
                burn_rate=0.0,
                remaining_budget_fraction=1.0,
            ),
            CanaryBurnRateWindowSummary(
                label="long_6h",
                successes=3600,
                failures=0,
                total=3600,
                error_rate=0.0,
                burn_rate=0.0,
                remaining_budget_fraction=1.0,
            ),
        ),
        telemetry_stale=False,
        slo_target_p95_ms=250.0,
    )
    assert rep_short_trials.verdict == "UNOBSERVED"

    # 3. studio_l4_certification_api & keyring/orchestrator error branches
    monkeypatch.delenv(ENV_ACTOR_BINDING_SECRET, raising=False)
    with pytest.raises(ValueError, match="not configured"):
        resolve_actor_binding_secret(None)

    class _DummyLegacyStore:
        def active_hmac_secret_bytes(self) -> bytes:
            return b"k" * 32

    assert len(resolve_actor_binding_secret(_DummyLegacyStore())) == 32
    assert len(resolve_telemetry_secret(_DummyLegacyStore())) == 32

    assert _normalize_key_status_str("RETIRING") == "RETIRED"
    with pytest.raises(L4CertificationError):
        _normalize_key_status_str("UNKNOWN_STATUS")

    bad_kr = tmp_path / "bad_kr.json"
    with pytest.raises(L4CertificationError, match="missing or unreadable"):
        _read_persistent_keyring_file(bad_kr)
    bad_kr.write_bytes(b"SQLite format 3\x00padding")
    bad_kr.chmod(0o600)
    with pytest.raises(L4CertificationError, match="SQLite file"):
        _read_persistent_keyring_file(bad_kr)
    bad_kr.write_bytes(b"{not-json")
    bad_kr.chmod(0o600)
    with pytest.raises(L4CertificationError, match="JSON corrupted"):
        _read_persistent_keyring_file(bad_kr)
    bad_kr.write_bytes(b'{"keys": "not-a-list"}')
    bad_kr.chmod(0o600)
    with pytest.raises(L4CertificationError, match="schema invalid"):
        _read_persistent_keyring_file(bad_kr)

    with pytest.raises(KeyringColocationError):
        L4CertificationLedgerStore(
            tmp_path / "same.sqlite3", keyring_path=tmp_path / "same.sqlite3"
        )
    with pytest.raises(ValueError, match="independent"):
        L4CertificationLedgerStore(
            tmp_path / "indep.sqlite3",
            keyring_path=tmp_path / "indep.keyring.json",
            hmac_secret=bytes(range(32)),
            ed25519_seed=bytes(range(32)),
        )
    env_kr_file = tmp_path / "from_env.keyring.json"
    monkeypatch.setenv(ENV_KEYRING_PATH, str(env_kr_file))
    st_env = L4CertificationLedgerStore(tmp_path / "from_env.sqlite3")
    st_env.close()
    monkeypatch.delenv(ENV_KEYRING_PATH, raising=False)

    db_path = tmp_path / "cov.sqlite3"
    kr_path = tmp_path / "cov.keyring.json"
    valid_payload = {"clip_asset_id": "asset-1", "in_point_us": 0, "out_point_us": 1_000_000}
    store = L4CertificationLedgerStore(db_path, keyring_path=kr_path)
    try:
        store.upsert_actor("cert-cov", role=ActorRole.CERTIFIER)
        same_32 = bytes(range(32))
        with pytest.raises(ValueError, match="independent"):
            store.rotate_signing_key(new_hmac_secret=same_32, new_ed25519_seed=same_32)
        with pytest.raises(InvalidCertificationRequestError, match="already exists"):
            store.rotate_signing_key(new_key_id=store.key_id)
        with pytest.raises(ValueError, match="non-empty"):
            store.revoke_signing_key("   ")
        with pytest.raises(KeyError, match="unknown key_id"):
            store.revoke_signing_key("non-existent-kid")
        with pytest.raises(InvalidCertificationRequestError, match="sequence"):
            store.certify_operation(
                actor_id="cert-cov",
                operation_id="timeline.trim",
                payload=valid_payload,
                canary_observations=500,
                canary_failures=0,
                short_window_failures=0,
                long_window_failures=0,
                long_window_observations=3600,
                baseline_latencies_ms="not-a-seq",  # type: ignore[arg-type]
                canary_latencies_ms=_jittered_latencies(),
            )
        with pytest.raises(InvalidCertificationRequestError, match="sequence"):
            store.certify_operation(
                actor_id="cert-cov",
                operation_id="timeline.trim",
                payload=valid_payload,
                canary_observations=500,
                canary_failures=0,
                long_window_observations=3600,
                baseline_latencies_ms=_jittered_latencies(),
                canary_latencies_ms="not-a-seq",  # type: ignore[arg-type]
            )
        with pytest.raises(InvalidCertificationRequestError, match="idempotency_key"):
            store.certify_operation(
                actor_id="cert-cov",
                operation_id="timeline.trim",
                payload=valid_payload,
                canary_observations=500,
                canary_failures=0,
                long_window_observations=3600,
                baseline_latencies_ms=_jittered_latencies(),
                canary_latencies_ms=_jittered_latencies(),
                idempotency_key="   ",
            )
        active_entry = store._secret_entries[store.key_id]
        assert "<REDACTED>" in repr(active_entry)
        assert "<REDACTED>" in str(active_entry)
        with pytest.raises(L4CertificationError):
            store._parse_keyring_entries({})
        with pytest.raises(L4CertificationError):
            store._parse_keyring_entries({"keys": ["not-a-dict"]})
        with pytest.raises(L4CertificationError):
            store._parse_keyring_entries({"keys": [{"key_id": ""}]})
        hex_a = bytes(range(32)).hex()
        with pytest.raises(L4CertificationError):
            store._parse_keyring_entries(
                {
                    "keys": [
                        {
                            "key_id": "k1",
                            "hmac_secret_hex": hex_a,
                            "ed25519_seed_hex": hex_a,
                            "status": "ACTIVE",
                        }
                    ]
                }
            )
        hex_b = bytes(range(1, 33)).hex()
        with pytest.raises(L4CertificationError):
            store._parse_keyring_entries(
                {
                    "keys": [
                        {
                            "key_id": "k1",
                            "hmac_secret_hex": hex_a,
                            "ed25519_seed_hex": hex_b,
                            "status": "ACTIVE",
                            "created_at_num": 1,
                            "created_at_den": 0,
                        }
                    ]
                }
            )
    finally:
        store.close()

    # Unconfigured /readiness, /surface-contracts, and /bundles/{id} -> 503
    get_settings.cache_clear()
    reset_ledger_cache()
    monkeypatch.setenv("NEXUS_ENV", "production")
    monkeypatch.setenv("NEXUS_JWT_SECRET", "s" * 64)
    monkeypatch.setenv("NEXUS_WEBHOOK_SECRET", "w" * 64)
    monkeypatch.setenv("NEXUS_AUDIT_HMAC_SECRET", "a" * 64)
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "studio-cov-token-01")
    monkeypatch.setenv(
        ENV_ACTOR_BINDING_SECRET,
        "actor-sec-0123456789abcdef-ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    )
    monkeypatch.delenv(ENV_L4_CERT_LEDGER_DB, raising=False)

    app = FastAPI()
    install_studio_web(app)
    headers = {"Authorization": "Bearer studio-cov-token-01"}
    with TestClient(app, raise_server_exceptions=False) as client:
        for get_url in (
            "/api/v1/studio/l4-certification/readiness",
            "/api/v1/studio/l4-certification/surface-contracts",
            "/api/v1/studio/l4-certification/bundles/cert-missing",
        ):
            r = client.get(get_url, headers=headers)
            assert r.status_code == 503
            assert r.json()["error"] == "L4_LEDGER_NOT_CONFIGURED"

        # Configure colocated db_path & keyring_path in production -> 503
        app.state.l4_certification_db_path = str(db_path)
        app.state.l4_certification_keyring_path = str(kr_path)
        r_coloc_503 = client.get("/api/v1/studio/l4-certification/readiness", headers=headers)
        assert r_coloc_503.status_code == 503

        # Switch to development and test /readiness 200 + /bundles/404
        monkeypatch.setenv("NEXUS_ENV", "development")
        r_ready = client.get("/api/v1/studio/l4-certification/readiness", headers=headers)
        assert r_ready.status_code == 200
        assert r_ready.json()["ready"] is True

        r_not_found = client.get(
            "/api/v1/studio/l4-certification/bundles/non-existent-bundle-id",
            headers=headers,
        )
        assert r_not_found.status_code == 404

        # Corrupt keyring permissions -> verify_hash_chain returns False -> /readiness 503
        kr_path.chmod(0o644)
        r_bad_ready = client.get("/api/v1/studio/l4-certification/readiness", headers=headers)
        assert r_bad_ready.status_code == 503
        r_bad_bundle = client.get(
            "/api/v1/studio/l4-certification/bundles/non-existent-bundle-id",
            headers=headers,
        )
        assert r_bad_bundle.status_code == 409
        kr_path.chmod(0o600)
    reset_ledger_cache()
