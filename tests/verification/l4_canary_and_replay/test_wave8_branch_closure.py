"""Wave 8 — Comprehensive Branch & Edge-Case Closure Across All 10 Wave 8 Modules."""

from __future__ import annotations

import dataclasses
import random
import sqlite3
import tracemalloc
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType, SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from nexus_ai_agent.api.studio_editorial_trim_api import _strict_float
from nexus_ai_agent.api.studio_l4_certification_api import (
    ENV_ACTOR_BINDING_SECRET,
    ENV_TELEMETRY_HMAC_SECRET,
    _raise_http_for_cert_error,
    derive_studio_caller_id,
    install_l4_certification_routes,
    issue_actor_binding_signature,
    reset_ledger_cache,
    resolve_actor_binding_secret,
    resolve_telemetry_secret,
    sign_certification_telemetry_payload,
)
from nexus_ai_agent.api.studio_session import SESSION_COOKIE, issue_session_value
from nexus_ai_agent.api.studio_web import install_studio_web
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.creative.editorial_interval_algebra.allen_interval_algebra import (
    AllenConstraintNetwork,
    AllenRelation,
    make_rational_time,
)
from nexus_ai_agent.creative.editorial_interval_algebra.nonlinear_trim_calculus import (
    EditorialClip,
    EditorialTrimError,
    apply_jl_split_edit,
    compute_crossfade_mixed_power,
)
from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing
from nexus_ai_agent.nagar.l4_proof_engine import L4EvidenceError, L4OperationProofRecord
from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
    DeterministicReplayOracle,
    DeterministicReplayVerdict,
    ReplayExecutionOutcome,
    jcs_sha256_hex,
    kahan_neumaier_sum,
)
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ENV_ED25519_SEED_HEX,
    ENV_HMAC_KEY_HEX,
    ActorRole,
    ActorStatus,
    InvalidCertificationRequestError,
    L4CertificationError,
    L4CertificationLedgerStore,
    UnauthenticatedCertificationActorError,
    UnauthorizedCertificationRoleError,
    verify_certification_bundle_signatures,
)
from nexus_ai_agent.verification.l4_canary_and_replay.universal_operation_surface_contract import (
    ContractErrorCode,
    ContractValidationReceipt,
    OperationMaturityTier,
    OperationSurfaceContract,
    UniversalSurfaceContractRegistry,
)
from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
    WaldSPRTCanaryGate,
    _kolmogorov_asymptotic_pvalue,
    evaluate_latency_distribution_shift,
    evaluate_multi_window_burn_rate,
    kolmogorov_smirnov_two_sample,
    verify_canary_telemetry_signature,
)


def test_proof_engine_and_editorial_trim_api_branch_closure() -> None:
    # l4_proof_engine.py from_registry_entry defensive branches
    with pytest.raises(L4EvidenceError, match="mapping"):
        L4OperationProofRecord.from_registry_entry("not-a-mapping")  # type: ignore[arg-type]
    with pytest.raises(L4EvidenceError, match="telemetry"):
        L4OperationProofRecord.from_registry_entry({})
    with pytest.raises(L4EvidenceError, match="gates_g1_g10"):
        L4OperationProofRecord.from_registry_entry({"telemetry": {}})

    # studio_editorial_trim_api.py _strict_float non-finite float branch
    with pytest.raises(HTTPException) as exc_info:
        _strict_float(float("inf"), "gain")
    assert exc_info.value.status_code == 400
    assert "non_finite_gain" in str(exc_info.value.detail)


def test_allen_closure_queue_reinsertion_and_kj_contradiction_branches() -> None:
    # Trigger k -> i and k -> j / j -> k queue reinsertion after initial dequeue
    net = AllenConstraintNetwork(["A", "B", "C", "D"])
    net.add_constraint("A", "B", [AllenRelation.BEFORE, AllenRelation.MEETS])
    net.add_constraint("B", "C", [AllenRelation.BEFORE])
    net.add_constraint("C", "D", [AllenRelation.BEFORE])
    net.add_constraint("A", "D", [AllenRelation.BEFORE, AllenRelation.OVERLAPS])
    rep = net.propagate_path_consistency()
    assert rep.is_consistent is True

    # Trigger deferred queue reinsertion on (k, i), (k, j), and (j, k) after all A-edges drained
    deferred_net = AllenConstraintNetwork(["A", "B", "C", "D", "E"])
    deferred_net.add_constraint("A", "B", [AllenRelation.BEFORE, AllenRelation.AFTER])
    deferred_net.add_constraint("A", "C", [AllenRelation.BEFORE])
    deferred_net.add_constraint("C", "D", [AllenRelation.EQUALS])
    deferred_net.add_constraint("D", "E", [AllenRelation.EQUALS])
    deferred_net.add_constraint("E", "B", [AllenRelation.EQUALS])
    rep_def = deferred_net.propagate_path_consistency()
    assert rep_def.is_consistent is True
    assert rep_def.relation_matrix[("A", "B")] == frozenset({AllenRelation.BEFORE})

    # Trigger Triangle-2 deferred queue reinsertion on (k, j) and (j, k) + Triangle-2 contradiction
    tri2_net = AllenConstraintNetwork(["A", "B", "C", "D", "E"])
    tri2_net.add_constraint("A", "B", [AllenRelation.BEFORE])
    tri2_net.add_constraint("A", "C", [AllenRelation.BEFORE, AllenRelation.AFTER])
    tri2_net.add_constraint("B", "D", [AllenRelation.EQUALS])
    tri2_net.add_constraint("D", "E", [AllenRelation.EQUALS])
    tri2_net.add_constraint("E", "C", [AllenRelation.EQUALS])
    rep_tri2 = tri2_net.propagate_path_consistency()
    assert rep_tri2.is_consistent is True
    assert rep_tri2.relation_matrix[("A", "C")] == frozenset({AllenRelation.BEFORE})

    tri2_bad = AllenConstraintNetwork(["A", "B", "C", "D", "E"])
    tri2_bad.add_constraint("A", "B", [AllenRelation.BEFORE])
    tri2_bad.add_constraint("A", "C", [AllenRelation.AFTER])
    tri2_bad.add_constraint("B", "D", [AllenRelation.EQUALS])
    tri2_bad.add_constraint("D", "E", [AllenRelation.EQUALS])
    tri2_bad.add_constraint("E", "C", [AllenRelation.EQUALS])
    rep_tri2_bad = tri2_bad.propagate_path_consistency()
    assert rep_tri2_bad.is_consistent is False

    # Deterministic seeded 4-node sweep exercises all Triangle-1 & Triangle-2
    # reinsertion/contradiction arcs
    rng = random.Random(42)
    rels = list(AllenRelation)
    for _ in range(120):
        rnet = AllenConstraintNetwork(["A0", "A1", "Z0", "Z1"])
        for _ in range(rng.randint(3, 6)):
            u, v = rng.sample(["A0", "A1", "Z0", "Z1"], 2)
            rnet.add_constraint(u, v, rng.sample(rels, rng.randint(1, 4)))
        rrep = rnet.propagate_path_consistency()
        assert isinstance(rrep.is_consistent, bool)


def test_nonlinear_trim_calculus_validation_branches() -> None:
    fps = Fraction(1, 24)
    c1 = EditorialClip(
        clip_id="c1",
        asset_id="a1",
        timeline_in=make_rational_time(0, fps),
        timeline_out=make_rational_time(100, fps),
        source_in=make_rational_time(50, fps),
        source_out=make_rational_time(150, fps),
        source_min_bound=make_rational_time(0, fps),
        source_max_bound=make_rational_time(300, fps),
    )
    c2 = EditorialClip(
        clip_id="c2",
        asset_id="a2",
        timeline_in=make_rational_time(100, fps),
        timeline_out=make_rational_time(200, fps),
        source_in=make_rational_time(50, fps),
        source_out=make_rational_time(150, fps),
        source_min_bound=make_rational_time(0, fps),
        source_max_bound=make_rational_time(300, fps),
    )

    with pytest.raises((EditorialTrimError, ValueError)):
        compute_crossfade_mixed_power(0.5, 10**400, 1.0, 0.0)
    with pytest.raises((EditorialTrimError, ValueError)):
        apply_jl_split_edit(
            left_clip=c1,
            right_clip=c2,
            audio_cut_offset=make_rational_time(-12, fps),
            crossfade_duration=make_rational_time(12, fps),
            left_rms_samples=[0.5, 0.5],
            right_rms_samples=[0.5, -0.1],
        )
    with pytest.raises(EditorialTrimError, match="together"):
        apply_jl_split_edit(
            left_clip=c1,
            right_clip=c2,
            audio_cut_offset=make_rational_time(-12, fps),
            crossfade_duration=make_rational_time(12, fps),
            left_rms_samples=[0.5, 0.5],
            right_rms_samples=[0.5, 0.5],
            left_samples=[0.1, 0.2],
        )
    with pytest.raises(EditorialTrimError, match="not both"):
        apply_jl_split_edit(
            left_clip=c1,
            right_clip=c2,
            audio_cut_offset=make_rational_time(-12, fps),
            crossfade_duration=make_rational_time(12, fps),
            left_rms_samples=[0.5, 0.5],
            right_rms_samples=[0.5, 0.5],
            correlation_coefficient=0.25,
            left_samples=[0.1, 0.2],
            right_samples=[0.1, 0.2],
        )


def test_universal_contract_and_wald_sprt_branch_closure() -> None:
    # ContractValidationReceipt validation branches
    with pytest.raises(TypeError, match="strict_pydantic_verified"):
        ContractValidationReceipt(
            operation_id="op.x",
            actor_id="a",
            valid=True,
            idempotency_key="sha256:" + "0" * 64,
            payload_jcs_sha256="0" * 64,
            maturity_tier=OperationMaturityTier.L1_RUNTIME_REGISTERED,
            strict_pydantic_verified="yes",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="strict_pydantic_verified"):
        ContractValidationReceipt(
            operation_id="op.x",
            actor_id="a",
            valid=False,
            idempotency_key="sha256:" + "0" * 64,
            payload_jcs_sha256="0" * 64,
            maturity_tier=OperationMaturityTier.L1_RUNTIME_REGISTERED,
            error_code=ContractErrorCode.UNKNOWN_OPERATION,
            strict_pydantic_verified=True,
        )

    # Synthetic minimal runtime registry with deterministic=False and input_model=None
    fake_spec = SimpleNamespace(deterministic=False, input_model=None)
    fake_live = SimpleNamespace(
        list_operations=lambda: ["custom.nondet_no_model"],
        get_spec=lambda _op: fake_spec,
    )
    syn_reg = UniversalSurfaceContractRegistry.from_runtime_registry(registry=fake_live)
    syn_contract = syn_reg.get_contract("custom.nondet_no_model")
    assert syn_contract.maturity_tier == OperationMaturityTier.L1_RUNTIME_REGISTERED
    assert syn_contract.forbids_extra is False
    rec_strict = syn_reg.validate_payload(
        "custom.nondet_no_model", "actor-1", {"any_extra": 1}, strict_pydantic=True
    )
    assert rec_strict.valid is True
    assert rec_strict.strict_pydantic_verified is True

    # Wald SPRT & KS & multi-window branches
    with pytest.raises(ValueError, match="overflows"):
        evaluate_latency_distribution_shift([10**400], [1.0])
    assert verify_canary_telemetry_signature({"k": 1}, "sig", secret=b"too-short") is False

    # Identical samples -> D=0 -> asymptotic_p_value == 1.0, plus tiny lam & full series
    ks_eq = kolmogorov_smirnov_two_sample([5.0, 5.0, 5.0], [5.0, 5.0, 5.0])
    assert ks_eq.asymptotic_p_value == 1.0
    assert _kolmogorov_asymptotic_pvalue(1.0e-12, 1, 1) == 1.0
    assert 0.0 < _kolmogorov_asymptotic_pvalue(0.005, 2, 2) <= 1.0
    # Tail updates when one sample finishes early and remaining tail increases max_diff
    ks_left_tail = kolmogorov_smirnov_two_sample([1.0, 100.0, 200.0, 300.0], [1.0])
    assert ks_left_tail.statistic_d == pytest.approx(0.75)
    ks_right_tail = kolmogorov_smirnov_two_sample([1.0], [1.0, 100.0, 200.0, 300.0])
    assert ks_right_tail.statistic_d == pytest.approx(0.75)

    # UTC timestamp branches: datetime object, invalid string, non-str, naive datetime, mismatched
    # pairs
    dt_start = datetime(2026, 11, 30, 8, 0, tzinfo=timezone.utc)
    dt_end = datetime(2026, 11, 30, 9, 0, tzinfo=timezone.utc)
    dt_long_start = datetime(2026, 11, 30, 3, 0, tzinfo=timezone.utc)
    state, wins, _ = evaluate_multi_window_burn_rate(
        short_window_failures=0,
        short_window_total=100,
        long_window_failures=0,
        long_window_total=600,
        short_window_start_utc=dt_start,
        short_window_end_utc=dt_end,
        long_window_start_utc=dt_long_start,
        long_window_end_utc=dt_end,
    )
    assert state == "HEALTHY" and len(wins) == 2

    with pytest.raises(ValueError, match="together"):
        evaluate_multi_window_burn_rate(
            short_window_failures=0,
            short_window_total=100,
            long_window_failures=0,
            long_window_total=600,
            short_window_start_utc="2026-11-30T08:00:00Z",
        )
    with pytest.raises(ValueError, match="together"):
        evaluate_multi_window_burn_rate(
            short_window_failures=0,
            short_window_total=100,
            long_window_failures=0,
            long_window_total=600,
            long_window_start_utc="2026-11-30T03:00:00Z",
        )
    with pytest.raises(ValueError, match="strictly after"):
        evaluate_multi_window_burn_rate(
            short_window_failures=0,
            short_window_total=100,
            long_window_failures=0,
            long_window_total=600,
            long_window_start_utc="2026-11-30T10:00:00Z",
            long_window_end_utc="2026-11-30T09:00:00Z",
        )
    with pytest.raises(ValueError, match="ISO-8601"):
        evaluate_multi_window_burn_rate(
            short_window_failures=0,
            short_window_total=100,
            long_window_failures=0,
            long_window_total=600,
            short_window_start_utc="not-a-date",
            short_window_end_utc="2026-11-30T09:00:00Z",
        )
    with pytest.raises(TypeError, match="ISO-8601"):
        evaluate_multi_window_burn_rate(
            short_window_failures=0,
            short_window_total=100,
            long_window_failures=0,
            long_window_total=600,
            short_window_start_utc=12345,  # type: ignore[arg-type]
            short_window_end_utc="2026-11-30T09:00:00Z",
        )
    with pytest.raises(ValueError, match="timezone-aware"):
        evaluate_multi_window_burn_rate(
            short_window_failures=0,
            short_window_total=100,
            long_window_failures=0,
            long_window_total=600,
            short_window_start_utc=datetime(2026, 11, 30, 8, 0),
            short_window_end_utc=dt_end,
        )
    with pytest.raises(ValueError, match="max_staleness_seconds"):
        WaldSPRTCanaryGate(max_staleness_seconds=0.0)
    gate = WaldSPRTCanaryGate()
    with pytest.raises(ValueError, match="max_staleness_seconds"):
        gate.evaluate(
            operation_id="media.play",
            canary_observations=50,
            canary_failures=0,
            short_window_observations=50,
            long_window_observations=300,
            baseline_latencies_ms=[10.0] * 25,
            canary_latencies_ms=[10.0] * 25,
            max_staleness_seconds=-1.0,
        )


def test_deterministic_replay_oracle_branch_closure() -> None:
    with pytest.raises(ValueError, match="overflows"):
        kahan_neumaier_sum([10**400])
    with pytest.raises(ValueError, match="overflowing"):
        jcs_sha256_hex({"big": 10**400})
    with pytest.raises(TypeError, match="atomic_disk_verified"):
        ReplayExecutionOutcome(b"ok", {}, atomic_disk_verified="yes")  # type: ignore[arg-type]

    already = ReplayExecutionOutcome(b"ok", MappingProxyType({"k": 1}))
    assert isinstance(already.receipt, MappingProxyType)

    oracle = DeterministicReplayOracle()
    # Single-trial replay covers n <= 1 covariance branch + tracemalloc stop when not already
    # tracing
    was_tracing = tracemalloc.is_tracing()
    if was_tracing:
        tracemalloc.stop()
    try:
        rep1 = oracle.execute_replay(
            "op.one",
            lambda _i, _w, _p: ReplayExecutionOutcome(b"a", {"k": 1}, atomic_disk_verified=False),
            {},
            trial_count=1,
        )
        assert rep1.atomic_publish_verified is False
        assert rep1.covariance_is_psd is True
    finally:
        if was_tracing and not tracemalloc.is_tracing():
            tracemalloc.start()

    # Run once with tracemalloc already active to cover already_tracing=True branch
    tracemalloc.start()
    try:
        rep_traced = oracle.execute_replay(
            "op.traced",
            lambda _i, _w, _p: ReplayExecutionOutcome(b"a", {"k": 1}),
            {},
            trial_count=3,
        )
        assert rep_traced.verdict == DeterministicReplayVerdict.PROVEN_DETERMINISTIC
    finally:
        if not was_tracing:
            tracemalloc.stop()

    with pytest.raises(TypeError, match="must be bool"):
        dataclasses.replace(rep_traced, covariance_is_psd="yes")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="operation_id"):
        oracle.verify_canonical_operation("  ", {})
    with pytest.raises(TypeError, match="Mapping"):
        oracle.verify_canonical_operation("media.play", [])  # type: ignore[arg-type]

    # Exercise output_asset_id skip branch in _build_runtime_trial_fixture
    rep_out_id = oracle.verify_canonical_operation(
        "color.white_balance",
        {
            "clip_asset_id": "asset-wb",
            "output_asset_id": "derived-wb",
            "source_cct_kelvin": 5600.0,
        },
        trial_count=3,
    )
    assert rep_out_id.trial_count == 3


def test_orchestrator_and_api_full_branch_closure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Orchestrator keyring / env / validation branches
    with pytest.raises(ValueError, match="filesystem WAL path"):
        L4CertificationLedgerStore(":memory:")
    hi_a = bytes(range(0x10, 0x30))
    hi_b = bytes(range(0x30, 0x50))
    hi_e = bytes(range(0x50, 0x70))
    hi_h = bytes(range(0x70, 0x90))
    hi_s = bytes(range(0x90, 0xB0))
    with pytest.raises(ValueError, match="not both"):
        L4CertificationLedgerStore(
            tmp_path / "both.db",
            key_ring=StaticKeyRing({"k": hi_a}, active_key_id="k"),
            hmac_secret=hi_b,
        )
    with pytest.raises(ValueError, match="32 bytes"):
        L4CertificationLedgerStore(
            tmp_path / "bad_ed_with_ring.db",
            key_ring=StaticKeyRing({"k": hi_a}, active_key_id="k"),
            ed25519_seed=b"short",
        )
    with L4CertificationLedgerStore(
        tmp_path / "good_ed_with_ring.db",
        key_ring=StaticKeyRing({"k": hi_a}, active_key_id="k"),
        ed25519_seed=hi_e,
    ) as sr:
        assert sr.key_id == "k"
        assert len(sr.ed25519_public_key_hex) == 64

    with pytest.raises(ValueError, match="16 bytes"):
        L4CertificationLedgerStore(tmp_path / "short_hmac.db", hmac_secret=b"short")
    with L4CertificationLedgerStore(
        tmp_path / "explicit_both.db",
        hmac_secret=hi_h,
        ed25519_seed=hi_s,
        key_id="explicit-v1",
    ) as sb:
        assert sb.key_id == "explicit-v1"
    with L4CertificationLedgerStore(
        tmp_path / "explicit_hmac_only.db",
        hmac_secret=hi_h,
    ) as sh:
        assert len(sh.ed25519_public_key_hex) == 64

    # Env hex key parsing & validation
    monkeypatch.setenv(ENV_HMAC_KEY_HEX, hi_a.hex())
    monkeypatch.delenv(ENV_ED25519_SEED_HEX, raising=False)
    with pytest.raises(ValueError, match="together"):
        L4CertificationLedgerStore(tmp_path / "one_env.db")

    monkeypatch.setenv(ENV_HMAC_KEY_HEX, "not-hex")
    monkeypatch.setenv(ENV_ED25519_SEED_HEX, hi_b.hex())
    with pytest.raises(ValueError, match="hexadecimal"):
        L4CertificationLedgerStore(tmp_path / "bad_hex_env.db")

    monkeypatch.setenv(ENV_HMAC_KEY_HEX, "aa" * 16)
    with pytest.raises(ValueError, match="32 bytes"):
        L4CertificationLedgerStore(tmp_path / "short_hex_env.db")

    monkeypatch.setenv(ENV_HMAC_KEY_HEX, hi_a.hex())
    monkeypatch.setenv(ENV_ED25519_SEED_HEX, hi_b.hex())
    with L4CertificationLedgerStore(tmp_path / "valid_env.db", key_id="env-k1") as se:
        assert se.key_id == "env-k1"
        se.rotate_signing_key(new_key_id="env-k2")
        se.revoke_signing_key("env-k1")
    # Reopening with configured key_id pointing to REVOKED key fails closed
    with pytest.raises(L4CertificationError, match="REVOKED"):
        L4CertificationLedgerStore(tmp_path / "valid_env.db", key_id="env-k1")
    monkeypatch.delenv(ENV_HMAC_KEY_HEX, raising=False)
    monkeypatch.delenv(ENV_ED25519_SEED_HEX, raising=False)

    # Rotation / revocation / actor / approval / race / hash-chain branches
    db_main = tmp_path / "closure_main.db"
    with L4CertificationLedgerStore(db_main) as store:
        with pytest.raises(ValueError, match="together"):
            store.rotate_signing_key(new_hmac_secret=hi_h)
        with pytest.raises(ValueError, match="16 bytes"):
            store.rotate_signing_key(new_hmac_secret=b"short", new_ed25519_seed=hi_s)
        with pytest.raises(ValueError, match="32 bytes"):
            store.rotate_signing_key(new_hmac_secret=hi_h, new_ed25519_seed=b"short")
        dup_kid = store.key_id
        with pytest.raises(InvalidCertificationRequestError, match="already exists"):
            store.rotate_signing_key(new_key_id=dup_kid)
        with pytest.raises(ValueError, match="non-empty"):
            store.revoke_signing_key("   ")

        store.register_actor("cert-1", ActorRole.CERTIFIER)
        store.register_actor("app-suspended", ActorRole.APPROVER)
        store.register_actor("app-active", ActorRole.APPROVER)
        with pytest.raises(KeyError):
            store.revoke_actor("ghost")

        # Record approval with sha256 string (valid + invalid) + non-string/mapping
        digest_hex = jcs_sha256_hex({"clip_asset_id": "a1"})
        store.record_approval("color.adjust_exposure", f"sha256:{digest_hex}", "app-suspended")
        store.revoke_actor("app-suspended")
        store.record_approval("color.adjust_exposure", digest_hex, "app-active")
        with pytest.raises(InvalidCertificationRequestError):
            store.record_approval("", {}, "app-active")
        with pytest.raises(UnauthenticatedCertificationActorError):
            store.record_approval("media.play", {}, "  ")
        with pytest.raises(InvalidCertificationRequestError):
            store.record_approval("media.play", "not-64-hex", "app-active")
        with pytest.raises(InvalidCertificationRequestError):
            store.record_approval("media.play", 12345, "app-active")  # type: ignore[arg-type]

        # Strict Pydantic failure inside certify_operation raises InvalidCertificationRequestError
        with pytest.raises(InvalidCertificationRequestError, match="contract validation failed"):
            store.certify_operation(
                actor_id="cert-1",
                operation_id="color.adjust_exposure",
                payload={"unexpected_extra_field": 1},
                canary_observations=600,
                canary_failures=0,
                baseline_latencies_ms=[15.0] * 30,
                canary_latencies_ms=[15.1] * 30,
            )

        # Certify valid bundle & exercise properties / signature edge cases
        bundle = store.certify_operation(
            actor_id="cert-1",
            operation_id="color.adjust_exposure",
            payload={"clip_asset_id": "a1"},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=[15.0 + (i % 4) * 0.2 for i in range(30)],
            canary_latencies_ms=[15.1 + (i % 4) * 0.2 for i in range(30)],
        )
        assert bundle.bundle_id == bundle.certification_id
        assert bundle.key_id == bundle.hmac_key_id
        assert len(bundle.gate_verdicts) == 10
        assert verify_certification_bundle_signatures(bundle, keyring_store=store) is True
        assert verify_certification_bundle_signatures(bundle, key_ring=None) is False
        corrupted_proof_bundle = store._sign_bundle_draft(
            dataclasses.replace(
                bundle,
                certified=True,
                proof_record=dataclasses.replace(
                    bundle.proof_record, hmac_signature="hmac-sha256:" + ("0" * 64)
                ),
            )
        )
        assert (
            verify_certification_bundle_signatures(corrupted_proof_bundle, keyring_store=store)
            is False
        )
        assert (
            store.verify_bundle_signature(dataclasses.replace(bundle, hmac_key_id="missing"))
            is False
        )
        assert (
            store.verify_bundle_signature(
                dataclasses.replace(bundle, ed25519_public_key_hex="00" * 32)
            )
            is False
        )

        # Concurrent idempotent race in Phase 3 (same request -> returns existing; mutated ->
        # raises)
        store.record_approval("media.play", {}, "app-active")

        def _insert_same_idem(_tok: int) -> None:
            with L4CertificationLedgerStore(db_main) as writer2:
                writer2.certify_operation(
                    actor_id="cert-1",
                    operation_id="media.play",
                    payload={},
                    idempotency_key="race-idem-ok",
                    canary_observations=600,
                    canary_failures=0,
                    short_window_observations=600,
                    long_window_observations=3600,
                    baseline_latencies_ms=[15.0] * 30,
                    canary_latencies_ms=[15.0] * 30,
                )

        b_race = store.certify_operation(
            actor_id="cert-1",
            operation_id="media.play",
            payload={},
            idempotency_key="race-idem-ok",
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=[15.0] * 30,
            canary_latencies_ms=[15.0] * 30,
            on_after_phase1_hook=_insert_same_idem,
        )
        assert b_race.idempotency_key == "race-idem-ok"

        def _insert_conflicting_idem(_tok: int) -> None:
            with L4CertificationLedgerStore(db_main) as writer2:
                writer2.certify_operation(
                    actor_id="cert-1",
                    operation_id="media.play",
                    payload={},
                    idempotency_key="race-idem-conflict",
                    canary_observations=601,
                    canary_failures=0,
                    short_window_observations=601,
                    long_window_observations=3600,
                    baseline_latencies_ms=[15.0] * 30,
                    canary_latencies_ms=[15.0] * 30,
                )

        with pytest.raises(InvalidCertificationRequestError, match="mutated"):
            store.certify_operation(
                actor_id="cert-1",
                operation_id="media.play",
                payload={},
                idempotency_key="race-idem-conflict",
                canary_observations=600,
                canary_failures=0,
                short_window_observations=600,
                long_window_observations=3600,
                baseline_latencies_ms=[15.0] * 30,
                canary_latencies_ms=[15.0] * 30,
                on_after_phase1_hook=_insert_conflicting_idem,
            )

        # Custom contract_registry omitting CERTIFIED_OPERATIONS covers fallback branches
        min_c = OperationSurfaceContract(
            operation_id="media.play",
            domain="media",
            required_fields=(),
            idempotency_scope="s",
            slo_target_p95_ms=300.0,
            max_memory_mb=128.0,
        )
        with L4CertificationLedgerStore(
            tmp_path / "min_reg.db",
            contract_registry=UniversalSurfaceContractRegistry({"media.play": min_c}),
        ) as s_min:
            s_min.register_actor("c1", ActorRole.CERTIFIER)
            b_unprom = s_min.certify_operation(
                actor_id="c1",
                operation_id="color.adjust_exposure",
                payload={"clip_asset_id": "a1"},
                canary_observations=50,
                canary_failures=0,
                short_window_observations=50,
                long_window_observations=300,
                baseline_latencies_ms=[15.0] * 25,
                canary_latencies_ms=[15.0] * 25,
                trial_count=2,
            )
            assert b_unprom.certified is False

        # Tamper stored bundle_jcs_sha256 & revoke key to exercise verify_hash_chain errors
        store.rotate_signing_key(new_key_id="post-tamper-k2")
        store.revoke_signing_key(bundle.hmac_key_id)
        raw_c = sqlite3.connect(str(db_main))
        try:
            raw_c.execute(
                "UPDATE l4_certification_records SET bundle_jcs_sha256 = ? "
                "WHERE certification_id = ?",
                ("0" * 64, bundle.certification_id),
            )
            raw_c.commit()
        finally:
            raw_c.close()
        ok_chain, errs_chain = store.verify_hash_chain()
        assert ok_chain is False
        assert any("mismatch" in e for e in errs_chain)
        assert any("signature" in e for e in errs_chain)

    # 2. Studio API cookie auth, env secrets, override db_path, and error handlers
    reset_ledger_cache()
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "cookie-token-secret")
    monkeypatch.setenv(ENV_ACTOR_BINDING_SECRET, "env-actor-sec-01-high-entropy-key-xyz987654321")
    monkeypatch.setenv(ENV_TELEMETRY_HMAC_SECRET, "env-telem-sec-01")
    get_settings.cache_clear()

    api_db = tmp_path / "override_api.db"
    caller_id = derive_studio_caller_id("cookie-token-secret")
    with L4CertificationLedgerStore(api_db) as seed_st:
        seed_st.upsert_actor(
            caller_id,
            role=ActorRole.CERTIFIER,
            status=ActorStatus.SUSPENDED,
        )
        seed_st.upsert_actor("api-cert", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        actor_sec = resolve_actor_binding_secret(seed_st)
        telem_sec = resolve_telemetry_secret(seed_st)

    app = FastAPI()
    app.state.l4_certification_db_path = api_db
    install_studio_web(app)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE, issue_session_value("cookie-token-secret")[0])

    # Cookie-authenticated request with suspended caller_id -> 401 actor_not_active
    assert (
        client.post("/api/v1/studio/l4-certification/certify-operation", json={}).status_code == 401
    )
    with L4CertificationLedgerStore(api_db) as seed_st2:
        seed_st2.upsert_actor(caller_id, role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        seed_st2.upsert_actor("api-cert", role=ActorRole.OWNER, status=ActorStatus.ACTIVE)
        seed_st2.upsert_actor("api-approver", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        seed_st2.record_approval("media.play", {}, "api-cert")

    # Non-string actor_id -> 403
    assert (
        client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            json={"actor_id": 12345},
        ).status_code
        == 403
    )
    # Non-finite float inside operation_payload on /replay-verify -> 400
    raw_nan_resp = client.post(
        "/api/v1/studio/l4-certification/replay-verify",
        json={
            "operation_id": "media.play",
            "trial_count": 3,
            "operation_payload": {"huge": 10**400},
        },
    )
    assert raw_nan_resp.status_code == 400

    # Invalid Pydantic payload on /certify-operation triggers InvalidCertificationRequestError ->
    # 400
    sig_api_cert = issue_actor_binding_signature(caller_id, "api-cert", "OWNER", secret=actor_sec)
    bad_cert_payload: dict[str, object] = {
        "actor_id": "api-cert",
        "operation_id": "color.adjust_exposure",
        "operation_payload": {"bad_extra": 1},
        "canary_observations": 600,
        "canary_failures": 0,
        "baseline_latencies_ms": [15.0] * 30,
        "canary_latencies_ms": [15.0] * 30,
    }
    bad_telem_sig = sign_certification_telemetry_payload(bad_cert_payload, secret=telem_sec)
    r_bad_cert = client.post(
        "/api/v1/studio/l4-certification/certify-operation",
        headers={
            "x-nexus-actor-signature": sig_api_cert,
            "x-nexus-telemetry-signature": bad_telem_sig,
        },
        json=bad_cert_payload,
    )
    assert r_bad_cert.status_code == 400

    # Self-certification (only prior approval is by api-cert itself) -> 400, and self-approval ->
    # 400/403
    ok_cert_payload: dict[str, object] = {
        "actor_id": "api-cert",
        "operation_id": "media.play",
        "operation_payload": {},
        "canary_observations": 600,
        "canary_failures": 0,
        "short_window_observations": 600,
        "long_window_observations": 3600,
        "baseline_latencies_ms": [15.0] * 30,
        "canary_latencies_ms": [15.0] * 30,
    }
    ok_telem_sig = sign_certification_telemetry_payload(ok_cert_payload, secret=telem_sec)
    assert client.post(
        "/api/v1/studio/l4-certification/certify-operation",
        headers={
            "x-nexus-actor-signature": sig_api_cert,
            "x-nexus-telemetry-signature": ok_telem_sig,
        },
        json=ok_cert_payload,
    ).status_code in (400, 403)
    sig_api_app = issue_actor_binding_signature(
        caller_id, "api-approver", "APPROVER", secret=actor_sec
    )
    assert client.post(
        "/api/v1/studio/l4-certification/approve-operation",
        headers={"x-nexus-actor-signature": sig_api_app},
        json={
            "approver_id": "api-approver",
            "certifier_actor_id": "api-approver",
            "operation_id": "media.play",
            "operation_payload": {},
        },
    ).status_code in (400, 403)

    assert (
        client.post(
            "/api/v1/studio/l4-certification/approve-operation",
            headers={"x-nexus-actor-signature": sig_api_app},
            json={
                "approver_id": "api-approver",
                "operation_id": "media.play",
                "operation_payload": "invalid-not-64-hex",
            },
        ).status_code
        == 400
    )

    # Unconfigured ledger fails closed with 503 (D2); configured env path caches cleanly
    reset_ledger_cache()
    monkeypatch.delenv("NEXUS_L4_CERT_LEDGER_DB_PATH", raising=False)
    app_default = FastAPI()
    install_l4_certification_routes(app_default)
    c_def = TestClient(app_default)
    c_def.cookies.set(SESSION_COOKIE, issue_session_value("cookie-token-secret")[0])
    assert c_def.get("/api/v1/studio/l4-certification/surface-contracts").status_code == 503
    monkeypatch.setenv("NEXUS_L4_CERT_LEDGER_DB_PATH", str(tmp_path / "env_cached.db"))
    assert c_def.get("/api/v1/studio/l4-certification/surface-contracts").status_code == 200
    assert c_def.get("/api/v1/studio/l4-certification/surface-contracts").status_code == 200
    reset_ledger_cache()

    # Production key enforcement with partial explicit args, active key reload, sole key revoke,
    # and closed-store Phase 2 L4CertificationError propagation
    with pytest.raises(RuntimeError, match="production mode"):
        L4CertificationLedgerStore(
            tmp_path / "ring_prod.db",
            key_ring=StaticKeyRing({"k": hi_a}, active_key_id="k"),
            require_configured_keys=True,
        )
    with pytest.raises(RuntimeError, match="production mode"):
        L4CertificationLedgerStore(
            tmp_path / "hmac_prod.db",
            hmac_secret=hi_h,
            require_configured_keys=True,
        )
    # Reopen explicit_both.db while explicit-v1 is ACTIVE, rotate to v2, revoke v2 -> only
    # RETIRING v1 left
    with L4CertificationLedgerStore(
        tmp_path / "explicit_both.db",
        hmac_secret=hi_h,
        ed25519_seed=hi_s,
        key_id="explicit-v1",
    ) as sb_reopen:
        assert sb_reopen.key_id == "explicit-v1"
        sb_reopen.rotate_signing_key(new_key_id="explicit-v2")
        sb_reopen.revoke_signing_key("explicit-v2")
    with pytest.raises(L4CertificationError, match="No ACTIVE"):
        L4CertificationLedgerStore(
            tmp_path / "explicit_both.db",
            hmac_secret=hi_h,
            ed25519_seed=hi_s,
            key_id="explicit-v1",
        )

    # Closed-store Phase 2 replay_oracle raising L4CertificationError + API cert error mapper
    holder: list[L4CertificationLedgerStore] = []

    def _oracle_close_and_fail(
        _op: str, _payload: object, *, trial_count: int = 3, **_kw: object
    ) -> object:
        assert trial_count >= 1
        holder[0].close()
        raise L4CertificationError("simulated phase2 abort")

    with L4CertificationLedgerStore(
        tmp_path / "phase2_close.db",
        replay_oracle=SimpleNamespace(verify_canonical_operation=_oracle_close_and_fail),  # type: ignore[arg-type]
    ) as sp2:
        holder.append(sp2)
        sp2.register_actor("c1", ActorRole.CERTIFIER)
        sp2.register_actor("a1", ActorRole.APPROVER)
        sp2.record_approval("media.play", {}, "a1")

        with pytest.raises(L4CertificationError, match="simulated phase2 abort"):
            sp2.certify_operation(
                actor_id="c1",
                operation_id="media.play",
                payload={},
                canary_observations=50,
                canary_failures=0,
                short_window_observations=50,
                long_window_observations=300,
                baseline_latencies_ms=[10.0] * 25,
                canary_latencies_ms=[10.0] * 25,
            )

    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        StaleCertificationAttemptError,
    )

    with pytest.raises(HTTPException) as e401:
        _raise_http_for_cert_error(UnauthenticatedCertificationActorError("unauth"))
    assert e401.value.status_code == 401
    with pytest.raises(HTTPException) as e403:
        _raise_http_for_cert_error(UnauthorizedCertificationRoleError("forbid"))
    assert e403.value.status_code == 403
    with pytest.raises(HTTPException) as e409:
        _raise_http_for_cert_error(StaleCertificationAttemptError("stale"))
    assert e409.value.status_code == 409
    with pytest.raises(HTTPException) as e400:
        _raise_http_for_cert_error(InvalidCertificationRequestError("bad"))
    assert e400.value.status_code == 400


def test_gum_keyring_telemetry_and_api_tamper_branch_closure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from datetime import datetime, timezone

    from nexus_ai_agent.api.studio_l4_certification_api import (
        derive_studio_caller_id,
        install_l4_certification_routes,
        reset_ledger_cache,
        resolve_telemetry_secret,
        sign_certification_telemetry_payload,
    )
    from nexus_ai_agent.config.settings import get_settings
    from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
        compute_gum_uncertainty,
        student_t_95,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorRole,
        ActorStatus,
        L4CertificationError,
        L4CertificationLedgerStore,
        _read_persistent_keyring_file,
        _write_persistent_keyring_file,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
        WaldSPRTCanaryGate,
        sign_canary_telemetry,
    )

    # 1. GUM Student-t & bivariate / AR(1) / MIN-MAX threshold branches
    with pytest.raises(ValueError, match="degrees_of_freedom"):
        student_t_95(0)
    assert student_t_95(45) == pytest.approx(1.96, abs=0.08)

    with pytest.raises(ValueError, match="threshold_direction"):
        compute_gum_uncertainty([10.0, 11.0, 12.0], threshold_direction="BAD")
    with pytest.raises(ValueError, match="correlation_coefficient"):
        compute_gum_uncertainty([10.0, 11.0, 12.0], correlation_coefficient=1.5)
    with pytest.raises(ValueError, match="identical length"):
        compute_gum_uncertainty([10.0, 11.0, 12.0], secondary_samples=[1.0])

    assert compute_gum_uncertainty([]).epistemic_state == "UNOBSERVED"
    biv_emp = compute_gum_uncertainty([10.0, 12.0, 14.0], secondary_samples=[20.0, 22.0, 24.0])
    assert biv_emp.correlation_coefficient == pytest.approx(1.0)
    biv_const = compute_gum_uncertainty([10.0, 12.0, 14.0], secondary_samples=[5.0, 5.0, 5.0])
    assert biv_const.correlation_coefficient == 0.0
    biv_exp = compute_gum_uncertainty(
        [10.0, 12.0, 14.0], secondary_samples=[20.0, 22.0, 24.0], correlation_coefficient=-0.5
    )
    assert biv_exp.correlation_coefficient == pytest.approx(-0.5)
    ar1 = compute_gum_uncertainty([10.0, 12.0, 14.0, 16.0], correlation_coefficient=0.5)
    assert ar1.correlation_term > 0.0

    assert (
        compute_gum_uncertainty(
            [10.0, 11.0, 12.0], threshold=50.0, threshold_direction="MAX"
        ).epistemic_state
        == "PASS"
    )
    assert (
        compute_gum_uncertainty(
            [10.0, 11.0, 12.0], threshold=1.0, threshold_direction="MAX"
        ).epistemic_state
        == "VIOLATED"
    )
    assert (
        compute_gum_uncertainty(
            [10.0, 11.0, 12.0], threshold=11.5, threshold_direction="MAX"
        ).epistemic_state
        == "UNOBSERVED"
    )
    assert (
        compute_gum_uncertainty(
            [10.0, 11.0, 12.0], threshold=1.0, threshold_direction="MIN"
        ).epistemic_state
        == "PASS"
    )
    assert (
        compute_gum_uncertainty(
            [10.0, 11.0, 12.0], threshold=50.0, threshold_direction="MIN"
        ).epistemic_state
        == "VIOLATED"
    )
    assert (
        compute_gum_uncertainty(
            [10.0, 11.0, 12.0], threshold=10.5, threshold_direction="MIN"
        ).epistemic_state
        == "UNOBSERVED"
    )

    # 2. WaldSPRTCanaryGate producer-signature & datetime attestation branches
    with pytest.raises(TypeError, match="require_signed_telemetry"):
        WaldSPRTCanaryGate(require_signed_telemetry="yes")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="telemetry_producer_secret"):
        WaldSPRTCanaryGate(telemetry_producer_secret=b"short")

    prod_sec = b"P" * 32
    signed_gate = WaldSPRTCanaryGate(
        require_signed_telemetry=True, telemetry_producer_secret=prod_sec
    )
    with pytest.raises(ValueError, match="missing_or_invalid_telemetry_producer_signature"):
        signed_gate.evaluate(
            operation_id="media.play",
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=[15.0, 15.2, 15.4],
            canary_latencies_ms=[15.0, 15.2, 15.4],
        )

    dt_l0 = datetime(2026, 11, 30, 5, 0, tzinfo=timezone.utc)
    dt_s0 = datetime(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
    dt_end = datetime(2026, 11, 30, 11, 0, tzinfo=timezone.utc)
    att_payload = {
        "operation_id": "media.play",
        "canary_observations": 600,
        "canary_failures": 0,
        "baseline_latencies_ms": [15.0 + (i % 4) * 0.2 for i in range(30)],
        "canary_latencies_ms": [15.1 + (i % 4) * 0.2 for i in range(30)],
        "short_window_failures": 0,
        "short_window_observations": 600,
        "long_window_failures": 0,
        "long_window_observations": 3600,
        "short_window_start_utc": dt_s0.isoformat(),
        "short_window_end_utc": dt_end.isoformat(),
        "long_window_start_utc": dt_l0.isoformat(),
        "long_window_end_utc": dt_end.isoformat(),
    }
    valid_prod_sig = sign_canary_telemetry(att_payload, secret=prod_sec)
    rep_signed = signed_gate.evaluate(
        operation_id="media.play",
        canary_observations=600,
        canary_failures=0,
        short_window_observations=600,
        long_window_observations=3600,
        baseline_latencies_ms=[15.0 + (i % 4) * 0.2 for i in range(30)],
        canary_latencies_ms=[15.1 + (i % 4) * 0.2 for i in range(30)],
        short_window_start_utc=dt_s0,
        short_window_end_utc=dt_end,
        long_window_start_utc=dt_l0,
        long_window_end_utc=dt_end,
        reference_now_utc=dt_end,
        telemetry_signature=valid_prod_sig,
    )
    assert rep_signed.overall_decision.value == "PROMOTE_CANARY"

    # 3. Persistent 0o600 keyring defensive branches & list_certified_operations tamper checks
    with pytest.raises(L4CertificationError, match="missing or unreadable"):
        _read_persistent_keyring_file(tmp_path / "nonexistent_keyring.json")

    bad_perm = tmp_path / "bad_perm.keyring.json"
    bad_perm.write_text('{"keys": []}', encoding="utf-8")
    os.chmod(bad_perm, 0o644)
    with pytest.raises(L4CertificationError, match="0o600"):
        _read_persistent_keyring_file(bad_perm)
    with pytest.raises(L4CertificationError, match="0o600"):
        _write_persistent_keyring_file(bad_perm, {"keys": []})

    sym_kr = tmp_path / "sym.keyring.json"
    os.symlink(bad_perm, sym_kr)
    with pytest.raises(L4CertificationError, match="symlink"):
        _write_persistent_keyring_file(sym_kr, {"keys": []})

    corrupt_kr = tmp_path / "corrupt.keyring.json"
    corrupt_kr.write_text("{not-json", encoding="utf-8")
    os.chmod(corrupt_kr, 0o600)
    with pytest.raises(L4CertificationError, match="corrupted"):
        _read_persistent_keyring_file(corrupt_kr)

    bad_schema_kr = tmp_path / "bad_schema.keyring.json"
    bad_schema_kr.write_text('{"keys": "not-list"}', encoding="utf-8")
    os.chmod(bad_schema_kr, 0o600)
    with pytest.raises(L4CertificationError, match="schema invalid"):
        _read_persistent_keyring_file(bad_schema_kr)

    reset_ledger_cache()
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "bc-secret-tok")
    get_settings.cache_clear()
    db_bc = tmp_path / "bc_tamper.sqlite3"
    caller_bc = derive_studio_caller_id("bc-secret-tok")
    with L4CertificationLedgerStore(db_bc) as st_bc:
        assert st_bc.keyring_path.is_file()
        assert st_bc.authority_bridge is not None
        st_bc.upsert_actor(caller_bc, role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        st_bc.revoke_actor(caller_bc)
        st_bc.upsert_actor(caller_bc, role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        st_bc.upsert_actor("app-bc", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        st_bc.record_approval("media.play", {}, "app-bc")
        telem_att_bc = {
            "operation_id": "media.play",
            "canary_observations": 600,
            "canary_failures": 0,
            "baseline_latencies_ms": [15.0 + (i % 4) * 0.2 for i in range(30)],
            "canary_latencies_ms": [15.1 + (i % 4) * 0.2 for i in range(30)],
            "short_window_failures": 0,
            "short_window_observations": 600,
            "long_window_failures": 0,
            "long_window_observations": 3600,
        }
        prod_sig_bc = st_bc.sign_telemetry_samples(telem_att_bc)
        b_bc = st_bc.certify_operation(
            actor_id=caller_bc,
            operation_id="media.play",
            payload={},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=[15.0 + (i % 4) * 0.2 for i in range(30)],
            canary_latencies_ms=[15.1 + (i % 4) * 0.2 for i in range(30)],
            telemetry_signature=prod_sig_bc,
            expected_fencing_token=0,
        )
        assert b_bc.certified is True
        sec_bc = resolve_telemetry_secret(st_bc)

        with pytest.raises(InvalidCertificationRequestError, match="expected_fencing_token"):
            st_bc.certify_operation(
                actor_id=caller_bc,
                operation_id="media.play",
                payload={},
                canary_observations=600,
                canary_failures=0,
                short_window_observations=600,
                long_window_observations=3600,
                baseline_latencies_ms=[15.0] * 30,
                canary_latencies_ms=[15.0] * 30,
                expected_fencing_token=-1,
            )

        # verify_bundle_signature defensive false branches (sig, proof, DB, mode)
        assert (
            st_bc.verify_bundle_signature(
                dataclasses.replace(b_bc, hmac_signature="hmac-sha256:" + ("1" * 64))
            )
            is False
        )
        bad_proof_b = st_bc._sign_bundle_draft(
            dataclasses.replace(
                b_bc,
                proof_record=dataclasses.replace(
                    b_bc.proof_record, hmac_signature="hmac-sha256:" + ("2" * 64)
                ),
            )
        )
        assert st_bc.verify_bundle_signature(bad_proof_b) is False
        os.chmod(st_bc.keyring_path, 0o644)
        assert st_bc.verify_bundle_signature(b_bc) is False
        os.chmod(st_bc.keyring_path, 0o600)

        # Header fencing token validation (invalid int -> 400; stale -> 409)
        app_bc = FastAPI()
        app_bc.state.l4_certification_ledger = st_bc
        install_l4_certification_routes(app_bc)
        c_bc = TestClient(app_bc)
        hdrs_bc = {"Authorization": "Bearer bc-secret-tok"}
        st_bc.record_approval("media.play", {"start": "00:00:05:00"}, "app-bc")
        body_bc: dict[str, object] = {
            "operation_id": "media.play",
            "operation_payload": {"start": "00:00:05:00"},
            "canary_observations": 600,
            "canary_failures": 0,
            "short_window_observations": 600,
            "long_window_observations": 3600,
            "baseline_latencies_ms": [15.0 + (i % 4) * 0.2 for i in range(30)],
            "canary_latencies_ms": [15.1 + (i % 4) * 0.2 for i in range(30)],
        }
        tsig_bc = sign_certification_telemetry_payload(body_bc, secret=sec_bc)
        assert (
            c_bc.post(
                "/api/v1/studio/l4-certification/certify-operation",
                headers={
                    **hdrs_bc,
                    "x-nexus-telemetry-signature": tsig_bc,
                    "x-nexus-expected-fencing-token": "not-an-int",
                },
                json=body_bc,
            ).status_code
            == 400
        )
        assert (
            c_bc.post(
                "/api/v1/studio/l4-certification/certify-operation",
                headers={
                    **hdrs_bc,
                    "x-nexus-telemetry-signature": tsig_bc,
                    "x-nexus-expected-fencing-token": "99999",
                },
                json=body_bc,
            ).status_code
            == 409
        )

        # Exercise list_certified_operations tamper branches & /surface-contracts 500
        raw_bc = sqlite3.connect(str(db_bc))
        try:
            orig_row = raw_bc.execute(
                "SELECT previous_bundle_hash, bundle_jcs_sha256, bundle_json "
                "FROM l4_certification_records"
            ).fetchone()
            assert orig_row is not None
            raw_bc.execute("UPDATE l4_certification_records SET bundle_jcs_sha256 = ?", ("a" * 64,))
            raw_bc.commit()
            with pytest.raises(L4CertificationError, match="mismatch"):
                st_bc.list_certified_operations()

            raw_bc.execute(
                "UPDATE l4_certification_records SET bundle_jcs_sha256 = ?, bundle_json = '{bad'",
                (orig_row[1],),
            )
            raw_bc.commit()
            with pytest.raises(L4CertificationError, match="corrupted"):
                st_bc.list_certified_operations()
            ok_corrupt, errs_corrupt = st_bc.verify_hash_chain()
            assert ok_corrupt is False
            assert any("corrupted" in e for e in errs_corrupt)

            raw_bc.execute(
                "UPDATE l4_certification_records SET bundle_json = ?, previous_bundle_hash = ?",
                (orig_row[2], "b" * 64),
            )
            raw_bc.commit()
            assert (
                c_bc.get(
                    "/api/v1/studio/l4-certification/surface-contracts", headers=hdrs_bc
                ).status_code
                == 500
            )
            raw_bc.execute("UPDATE l4_certification_keyring SET status = 'REVOKED'")
            raw_bc.commit()
            assert st_bc.verify_bundle_signature(b_bc) is False
            raw_bc.execute("DELETE FROM l4_certification_keyring")
            raw_bc.commit()
            assert st_bc.verify_bundle_signature(b_bc) is False
        finally:
            raw_bc.close()

    # Rehydrate fresh SQLite DB from existing 0o600 .keyring.json file
    rehyd_db = tmp_path / "rehydrate.sqlite3"
    with L4CertificationLedgerStore(rehyd_db) as s_init:
        init_kid = s_init.key_id
    rehyd_db.unlink()
    with L4CertificationLedgerStore(rehyd_db) as s_rehyd:
        assert s_rehyd.key_id == init_kid
