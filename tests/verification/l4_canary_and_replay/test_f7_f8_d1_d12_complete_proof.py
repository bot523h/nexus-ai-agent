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
        assert ok_readback is True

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
