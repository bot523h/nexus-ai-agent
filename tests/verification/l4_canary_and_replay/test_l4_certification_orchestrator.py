"""Wave 8 — SQLite WAL, Law R31 RBAC & Cryptographic Tests for L4CertificationLedgerStore."""

from __future__ import annotations

import dataclasses
import sqlite3
from pathlib import Path

import pytest

from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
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
    OperationMaturityTier,
)


def _sample_latencies(base: float = 20.0, count: int = 35) -> list[float]:
    return [base + (i % 5) * 0.25 for i in range(count)]


def test_sqlite_wal_pragmas_context_manager_and_close_lifecycle(tmp_path: Path) -> None:
    db_path = tmp_path / "cert_ledger.sqlite3"
    with L4CertificationLedgerStore(db_path) as store:
        assert store.db_path == db_path
        assert store.closed is False
        actor = store.upsert_actor(
            "alice-certifier", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE
        )
        assert actor.role == ActorRole.CERTIFIER

        # Verify SQLite WAL + synchronous=FULL + foreign_keys=ON + busy_timeout=5000
        store_conn = store._open_connection()
        try:
            assert str(store_conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
            assert int(store_conn.execute("PRAGMA synchronous").fetchone()[0]) == 2  # FULL
            assert int(store_conn.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
            assert int(store_conn.execute("PRAGMA busy_timeout").fetchone()[0]) == 5000
        finally:
            store_conn.close()

        # Verify SQLite WAL mode persists on disk for external connections
        raw_conn = sqlite3.connect(str(db_path))
        try:
            j_mode = raw_conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert str(j_mode).lower() == "wal"
        finally:
            raw_conn.close()

    assert store.closed is True
    store.close()  # idempotent
    with pytest.raises(L4CertificationError, match="closed"):
        store.list_certified_operations()


def test_law_r31_rbac_enforcement_inside_begin_immediate_and_revocation_race(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "rbac_ledger.sqlite3"
    with L4CertificationLedgerStore(db_path) as store:
        store.upsert_actor("viewer-bob", role=ActorRole.VIEWER, status=ActorStatus.ACTIVE)
        store.upsert_actor(
            "suspended-carol", role=ActorRole.CERTIFIER, status=ActorStatus.SUSPENDED
        )
        store.upsert_actor("certifier-dave", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)

        # 1. Missing/unknown actor -> UnauthenticatedCertificationActorError (401)
        with pytest.raises(UnauthenticatedCertificationActorError, match="unknown"):
            store.certify_operation(
                actor_id="ghost-user",
                operation_id="media.play",
                payload={},
                canary_observations=250,
                canary_failures=0,
                baseline_latencies_ms=_sample_latencies(20.0),
                canary_latencies_ms=_sample_latencies(20.1),
            )

        # 2. Suspended actor -> UnauthenticatedCertificationActorError (401)
        with pytest.raises(UnauthenticatedCertificationActorError, match="not ACTIVE"):
            store.certify_operation(
                actor_id="suspended-carol",
                operation_id="media.play",
                payload={},
                canary_observations=250,
                canary_failures=0,
                baseline_latencies_ms=_sample_latencies(20.0),
                canary_latencies_ms=_sample_latencies(20.1),
            )

        # 3. Active VIEWER -> UnauthorizedCertificationRoleError (403, Law R31)
        with pytest.raises(UnauthorizedCertificationRoleError, match="not authorized"):
            store.certify_operation(
                actor_id="viewer-bob",
                operation_id="media.play",
                payload={},
                canary_observations=250,
                canary_failures=0,
                baseline_latencies_ms=_sample_latencies(20.0),
                canary_latencies_ms=_sample_latencies(20.1),
            )

        # 4. Concurrent mid-flight demotion via a second SQLite connection:
        # both pre-flight and true mid-Phase-2 demotion (via on_after_phase1_hook)
        # are caught fail-closed when Phase 3's BEGIN IMMEDIATE re-reads actors!
        store.upsert_actor("approver-zoe", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        store.record_approval("media.play", {}, "approver-zoe")

        def _mid_flight_demote(_fence: int) -> None:
            with L4CertificationLedgerStore(db_path) as admin_conn:
                admin_conn.upsert_actor(
                    "certifier-dave", role=ActorRole.OPERATOR, status=ActorStatus.ACTIVE
                )

        with pytest.raises(UnauthorizedCertificationRoleError, match="not authorized"):
            store.certify_operation(
                actor_id="certifier-dave",
                operation_id="media.play",
                payload={},
                canary_observations=250,
                canary_failures=0,
                short_window_observations=250,
                long_window_observations=1500,
                baseline_latencies_ms=_sample_latencies(20.0),
                canary_latencies_ms=_sample_latencies(20.1),
                on_after_phase1_hook=_mid_flight_demote,
            )

        with pytest.raises(UnauthorizedCertificationRoleError, match="not authorized"):
            store.certify_operation(
                actor_id="certifier-dave",
                operation_id="media.play",
                payload={},
                canary_observations=250,
                canary_failures=0,
                short_window_observations=250,
                long_window_observations=1500,
                baseline_latencies_ms=_sample_latencies(20.0),
                canary_latencies_ms=_sample_latencies(20.1),
            )


def test_full_l4_certification_cryptographic_bundle_golden_workflow_and_idempotency(
    tmp_path: Path,
) -> None:
    key_bytes = bytes(range(0x20, 0x40))
    key_ring = StaticKeyRing({"wave8-hmac-v1": key_bytes}, active_key_id="wave8-hmac-v1")
    db_path = tmp_path / "full_cert.sqlite3"

    with L4CertificationLedgerStore(db_path, key_ring=key_ring) as store:
        store.upsert_actor("owner-eve", role=ActorRole.OWNER, status=ActorStatus.ACTIVE)
        store.upsert_actor("approver-frank", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        store.record_approval(
            "color.adjust_exposure", {"clip_asset_id": "asset-1"}, "approver-frank"
        )

        bundle = store.certify_operation(
            actor_id="owner-eve",
            operation_id="color.adjust_exposure",
            payload={"clip_asset_id": "asset-1"},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(18.0, 40),
            canary_latencies_ms=_sample_latencies(18.2, 40),
            trial_count=3,
            run_golden_workflow=True,
            idempotency_key="idem-wave8-001",
        )

        assert bundle.certified is True
        assert bundle.maturity_tier == OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED
        assert bundle.execution_tier == "DETERMINISTIC_CANARY_REPLAY"
        assert bundle.live_multi_region_cluster_verified is False
        assert bundle.golden_certificate_summary["invoked"] is True
        assert bundle.golden_certificate_summary["certified"] is True
        assert bundle.proof_verification_ok is True
        assert verify_certification_bundle_signatures(bundle, key_ring=key_ring) is True

        # Exported OPERATION_PROOF_REGISTRY records preserve epistemic honesty
        exported = bundle.export_proof_registry_records()
        assert len(exported) == 3
        assert exported[2]["execution_tier"] == "DETERMINISTIC_CANARY_REPLAY"
        assert exported[2]["live_multi_region_cluster_verified"] is False

        # Idempotent replay with identical request returns exact same certification_id
        replayed = store.certify_operation(
            actor_id="owner-eve",
            operation_id="color.adjust_exposure",
            payload={"clip_asset_id": "asset-1"},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(18.0, 40),
            canary_latencies_ms=_sample_latencies(18.2, 40),
            trial_count=3,
            run_golden_workflow=True,
            idempotency_key="idem-wave8-001",
        )
        assert replayed.certification_id == bundle.certification_id
        assert store.list_certified_operations() == ("color.adjust_exposure",)
        assert store.get_bundle_by_idempotency_key("idem-wave8-001") is not None
        assert store.get_bundle_by_idempotency_key("missing-key") is None

        # Idempotency key reuse with mutated parameters fails closed
        with pytest.raises(InvalidCertificationRequestError):
            store.certify_operation(
                actor_id="owner-eve",
                operation_id="color.adjust_exposure",
                payload={"clip_asset_id": "asset-1"},
                canary_observations=601,
                canary_failures=0,
                short_window_observations=601,
                long_window_observations=3600,
                baseline_latencies_ms=_sample_latencies(18.0, 40),
                canary_latencies_ms=_sample_latencies(18.2, 40),
                trial_count=3,
                run_golden_workflow=True,
                idempotency_key="idem-wave8-001",
            )

        # Tampering with ANY signed field invalidates cryptographic verification
        tampered_actor = dataclasses.replace(bundle, actor_role="VIEWER")
        assert verify_certification_bundle_signatures(tampered_actor, key_ring=key_ring) is False
        tampered_sig = dataclasses.replace(bundle, hmac_signature="hmac-sha256:" + "0" * 64)
        assert verify_certification_bundle_signatures(tampered_sig, key_ring=key_ring) is False
        tampered_ed = dataclasses.replace(bundle, ed25519_signature_hex="0" * 128)
        assert verify_certification_bundle_signatures(tampered_ed, key_ring=key_ring) is False
        tampered_digest = dataclasses.replace(bundle, bundle_jcs_sha256="0" * 64)
        assert verify_certification_bundle_signatures(tampered_digest, key_ring=key_ring) is False


def test_honest_non_promotion_when_trials_or_canary_evidence_insufficient(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "non_promo.sqlite3"
    with L4CertificationLedgerStore(db_path) as store:
        store.upsert_actor("cert-1", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)

        bundle_k2 = store.certify_operation(
            actor_id="cert-1",
            operation_id="media.play",
            payload={},
            canary_observations=300,
            canary_failures=0,
            short_window_observations=300,
            long_window_observations=1800,
            baseline_latencies_ms=_sample_latencies(18.0, 35),
            canary_latencies_ms=_sample_latencies(18.1, 35),
            trial_count=2,  # K < 3 -> INSUFFICIENT_TRIALS -> certified must be False!
        )
        assert bundle_k2.certified is False
        assert bundle_k2.maturity_tier != OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED
        assert store.list_certified_operations() == ()
        assert store.key_ring is not None

        # Additional orchestrator validation & signature tamper branches
        with pytest.raises(UnauthenticatedCertificationActorError):
            store.certify_operation(
                actor_id="  ",
                operation_id="media.play",
                payload={},
                canary_observations=50,
                canary_failures=0,
                baseline_latencies_ms=_sample_latencies(18.0, 20),
                canary_latencies_ms=_sample_latencies(18.0, 20),
            )
        with pytest.raises(InvalidCertificationRequestError):
            store.certify_operation(
                actor_id="cert-1",
                operation_id="",
                payload={},
                canary_observations=50,
                canary_failures=0,
                baseline_latencies_ms=_sample_latencies(18.0, 20),
                canary_latencies_ms=_sample_latencies(18.0, 20),
            )
        with pytest.raises(InvalidCertificationRequestError):
            store.certify_operation(
                actor_id="cert-1",
                operation_id="media.play",
                payload=[],  # type: ignore[arg-type]
                canary_observations=50,
                canary_failures=0,
                baseline_latencies_ms=_sample_latencies(18.0, 20),
                canary_latencies_ms=_sample_latencies(18.0, 20),
            )
        with pytest.raises(InvalidCertificationRequestError):
            store.certify_operation(
                actor_id="cert-1",
                operation_id="media.play",
                payload={},
                canary_observations=50,
                canary_failures=0,
                baseline_latencies_ms=_sample_latencies(18.0, 20),
                canary_latencies_ms=_sample_latencies(18.0, 20),
                trial_count=0,
            )
        with pytest.raises(InvalidCertificationRequestError):
            store.certify_operation(
                actor_id="cert-1",
                operation_id="unknown.NotInRegistry",
                payload={},
                canary_observations=50,
                canary_failures=0,
                baseline_latencies_ms=_sample_latencies(18.0, 20),
                canary_latencies_ms=_sample_latencies(18.0, 20),
            )
        with pytest.raises(InvalidCertificationRequestError):
            store.certify_operation(
                actor_id="cert-1",
                operation_id="media.play",
                payload={},
                canary_observations=50,
                canary_failures=0,
                baseline_latencies_ms=_sample_latencies(18.0, 20),
                canary_latencies_ms=_sample_latencies(18.0, 20),
                idempotency_key="   ",
            )

        # Unknown key_id & malformed hex in verify_certification_bundle_signatures
        bad_key_bundle = dataclasses.replace(bundle_k2, hmac_key_id="unknown-key-id")
        assert (
            verify_certification_bundle_signatures(bad_key_bundle, key_ring=store.key_ring) is False
        )
        bad_hex_bundle = dataclasses.replace(bundle_k2, ed25519_public_key_hex="zz")
        assert (
            verify_certification_bundle_signatures(bad_hex_bundle, key_ring=store.key_ring) is False
        )

    with pytest.raises(ValueError, match="32 bytes"):
        L4CertificationLedgerStore(tmp_path / "bad_seed.db", ed25519_seed=b"short")

    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        CertificationActor,
    )

    with pytest.raises(InvalidCertificationRequestError):
        CertificationActor(
            actor_id="", role=ActorRole.VIEWER, status=ActorStatus.ACTIVE, updated_at="t"
        )
    with pytest.raises(TypeError):
        CertificationActor(actor_id="a", role="BAD", status=ActorStatus.ACTIVE, updated_at="t")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        CertificationActor(actor_id="a", role=ActorRole.VIEWER, status="BAD", updated_at="t")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        dataclasses.replace(bundle_k2, certified="yes")  # type: ignore[arg-type]
    plain_summary_bundle = dataclasses.replace(
        bundle_k2,
        golden_certificate_summary={"invoked": False},  # type: ignore[arg-type]
    )
    assert plain_summary_bundle.golden_certificate_summary["invoked"] is False

    # Non-golden operation with run_golden_workflow=True exercises graceful skip branch
    with L4CertificationLedgerStore(tmp_path / "non_golden_op.db") as s2:
        s2.upsert_actor("cert-2", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        s2.upsert_actor("approver-2", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        s2.record_approval("media.play", {}, "approver-2")
        s2.record_approval(
            "color.white_balance",
            {"clip_asset_id": "asset-wb-1", "source_cct_kelvin": 5600.0},
            "approver-2",
        )
        s2.record_approval("media.play", {"start": "00:00:01:00"}, "approver-2")
        b_ng = s2.certify_operation(
            actor_id="cert-2",
            operation_id="media.play",
            payload={},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(15.0, 30),
            canary_latencies_ms=_sample_latencies(15.1, 30),
            trial_count=3,
            run_golden_workflow=True,
        )
        assert b_ng.certified is True
        assert b_ng.golden_certificate_summary["invoked"] is False

        # Newly runtime-registered NOW-wave colour operation (`color.white_balance`) + error guards
        b_wb = s2.certify_operation(
            actor_id="cert-2",
            operation_id="color.white_balance",
            payload={"clip_asset_id": "asset-wb-1", "source_cct_kelvin": 5600.0},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(15.0, 30),
            canary_latencies_ms=_sample_latencies(15.1, 30),
            trial_count=3,
            run_golden_workflow=False,
        )
        assert b_wb.certified is True

        with pytest.raises(InvalidCertificationRequestError):
            s2.certify_operation(
                actor_id="cert-2",
                operation_id="media.play",
                payload={},
                canary_observations=600,
                canary_failures=0,
                baseline_latencies_ms=[float("nan")],
                canary_latencies_ms=[10.0],
            )
        with pytest.raises(InvalidCertificationRequestError):
            s2.certify_operation(
                actor_id="cert-2",
                operation_id="media.play",
                payload={},
                idempotency_key="   ",
                canary_observations=600,
                canary_failures=0,
                baseline_latencies_ms=[10.0],
                canary_latencies_ms=[10.0],
            )
        with pytest.raises(InvalidCertificationRequestError):
            s2.certify_operation(
                actor_id="cert-2",
                operation_id="media.play",
                payload={},
                canary_observations=10,
                canary_failures=-1,
                short_window_observations=10,
                long_window_observations=60,
                baseline_latencies_ms=[10.0],
                canary_latencies_ms=[10.0],
            )

        # Synthetic custom replay_target probe cannot satisfy L4 certification gate (D8)
        b_custom = s2.certify_operation(
            actor_id="cert-2",
            operation_id="media.play",
            payload={"start": "00:00:01:00"},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(15.0, 30),
            canary_latencies_ms=_sample_latencies(15.1, 30),
            trial_count=3,
            run_golden_workflow=False,
            replay_target=lambda i, w, p: b"custom-deterministic-bytes",  # type: ignore[arg-type]
        )
        assert b_custom.certified is False

    with pytest.raises(ValueError):
        dataclasses.replace(bundle_k2, execution_tier="BAD")
    with pytest.raises(ValueError):
        dataclasses.replace(bundle_k2, live_multi_region_cluster_verified=True)

    # Missing key in StaticKeyRing fails closed during signature verification
    ring_missing_key = StaticKeyRing({"other-key": b"x" * 32}, active_key_id="other-key")
    assert not verify_certification_bundle_signatures(bundle_k2, key_ring=ring_missing_key)

    # Extra unknown gate key in L4CertificationBundle.from_dict + direct actor guard
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        L4CertificationBundle,
    )

    raw_b = bundle_k2.to_dict()
    raw_b["proof_entry"] = dict(raw_b["proof_entry"])
    raw_b["proof_entry"]["gates_g1_g10"] = dict(raw_b["proof_entry"]["gates_g1_g10"])
    raw_b["proof_entry"]["gates_g1_g10"]["G_EXTRA"] = False
    with pytest.raises((KeyError, TypeError, ValueError)):
        L4CertificationBundle.from_dict(raw_b)

    mem_conn = sqlite3.connect(":memory:")
    try:
        with pytest.raises(UnauthenticatedCertificationActorError):
            L4CertificationLedgerStore._verify_actor_active_in_tx(mem_conn, "   ")
    finally:
        mem_conn.close()
    with pytest.raises(ValueError):
        dataclasses.replace(
            bundle_k2,
            execution_tier="DETERMINISTIC_CANARY_REPLAY",
            live_multi_region_cluster_verified=True,
        )
    with pytest.raises(ValueError):
        dataclasses.replace(bundle_k2, execution_tier="UNKNOWN_TIER")


def test_persistent_keyring_reload_rotation_revocation_prod_fail_closed_and_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ENV_ED25519_SEED_HEX,
        ENV_HMAC_KEY_HEX,
        ENV_REQUIRE_CONFIGURED_KEYS,
        KeyStatus,
    )

    # 1. Production mode without configured keys fails closed with RuntimeError
    monkeypatch.delenv(ENV_HMAC_KEY_HEX, raising=False)
    monkeypatch.delenv(ENV_ED25519_SEED_HEX, raising=False)
    with pytest.raises(
        RuntimeError,
        match="Explicit L4 certification cryptographic keys are required in production mode",
    ):
        L4CertificationLedgerStore(tmp_path / "prod_fail.db", require_configured_keys=True)

    monkeypatch.setenv("NEXUS_ENV", "production")
    with pytest.raises(RuntimeError, match="Explicit L4 certification cryptographic keys"):
        L4CertificationLedgerStore(tmp_path / "prod_env_fail.db")
    monkeypatch.delenv("NEXUS_ENV", raising=False)

    monkeypatch.setenv(ENV_REQUIRE_CONFIGURED_KEYS, "1")
    with pytest.raises(RuntimeError, match="Explicit L4 certification cryptographic keys"):
        L4CertificationLedgerStore(tmp_path / "req_flag_fail.db")
    monkeypatch.delenv(ENV_REQUIRE_CONFIGURED_KEYS, raising=False)

    # 2. Persistent auto-generated keyring reloads across restarts & redacts repr/str
    db_path = tmp_path / "keyring_persist.db"
    with L4CertificationLedgerStore(db_path) as s1:
        s1.upsert_actor("cert-a", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        s1.upsert_actor("app-b", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        s1.record_approval("media.play", {}, "app-b")
        b1 = s1.certify_operation(
            actor_id="cert-a",
            operation_id="media.play",
            payload={},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(14.0, 30),
            canary_latencies_ms=_sample_latencies(14.1, 30),
        )
        assert b1.certified is True
        sec_hex = s1.active_hmac_secret_bytes().hex()
        assert sec_hex not in repr(s1)
        assert sec_hex not in str(s1)
        first_kid = b1.hmac_key_id

    # Restart store on same DB: verifies b1 without caller-supplied keys, then rotates key!
    with L4CertificationLedgerStore(db_path) as s2:
        assert s2.verify_bundle_signature(b1) is True
        rotated = s2.rotate_signing_key(new_key_id="rotated-v2")
        assert rotated.key_id == "rotated-v2"
        assert rotated.status == KeyStatus.ACTIVE
        new_sec_hex = s2.active_hmac_secret_bytes().hex()
        assert sec_hex not in repr(rotated)
        assert new_sec_hex not in repr(s2)
        assert len(s2.list_keyring_metadata()) == 2

        # Historical bundle signed with RETIRING key still verifies cleanly
        assert s2.verify_bundle_signature(b1) is True

        # Sign a second bundle with rotated-v2 and verify unbroken hash chain
        s2.record_approval("media.play", {"start": "now"}, "app-b")
        b2 = s2.certify_operation(
            actor_id="cert-a",
            operation_id="media.play",
            payload={"start": "now"},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(14.0, 30),
            canary_latencies_ms=_sample_latencies(14.1, 30),
        )
        assert b2.hmac_key_id == "rotated-v2"
        assert b2.previous_bundle_hash == b1.bundle_jcs_sha256
        chain_ok, chain_errs = s2.verify_hash_chain()
        assert chain_ok is True and chain_errs == ()

        # Revoking first_kid causes historical b1 verification to fail closed
        s2.revoke_signing_key(first_kid)
        assert s2.verify_bundle_signature(b1) is False
        assert s2.verify_bundle_signature(b2) is True
        with pytest.raises(KeyError):
            s2.revoke_signing_key("unknown-kid")


def test_dual_control_g3_three_phase_wal_concurrency_fencing_and_restart_recovery(
    tmp_path: Path,
) -> None:
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        L4CertificationError,
        StaleCertificationAttemptError,
    )

    db_path = tmp_path / "three_phase_wal.db"
    with L4CertificationLedgerStore(db_path) as store:
        store.upsert_actor("cert-alice", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        store.upsert_actor("approver-bob", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        store.upsert_actor("viewer-eve", role=ActorRole.VIEWER, status=ActorStatus.ACTIVE)

        # Viewer cannot record approval
        with pytest.raises(UnauthorizedCertificationRoleError):
            store.record_approval("media.play", {}, "viewer-eve")

        # Unapproved certification holds certified=False; self-approval is rejected fail-closed!
        b_unapproved = store.certify_operation(
            actor_id="cert-alice",
            operation_id="media.play",
            payload={},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(12.0, 30),
            canary_latencies_ms=_sample_latencies(12.1, 30),
        )
        assert b_unapproved.certified is False
        assert b_unapproved.approver_id is None

        with pytest.raises(InvalidCertificationRequestError, match="self-approval"):
            store.record_approval("media.play", {}, "cert-alice", certifier_actor_id="cert-alice")
        store.record_approval("media.play", {}, "cert-alice")
        with pytest.raises(InvalidCertificationRequestError, match="self-approval"):
            store.certify_operation(
                actor_id="cert-alice",
                operation_id="media.play",
                payload={},
                idempotency_key="self-approve-check",
                canary_observations=600,
                canary_failures=0,
                short_window_observations=600,
                long_window_observations=3600,
                baseline_latencies_ms=_sample_latencies(12.0, 30),
                canary_latencies_ms=_sample_latencies(12.1, 30),
            )

        # Distinct approver enables G3 pass, and Phase 2 releases SQLite write lock so
        # concurrent readers/approvers proceed without blocking during replay!
        store.record_approval("color.adjust_exposure", {"clip_asset_id": "a1"}, "approver-bob")
        phase2_read_succeeded: list[bool] = []

        def _during_phase2(fence_tok: int) -> None:
            assert fence_tok >= 2
            with L4CertificationLedgerStore(db_path) as reader:
                _ = reader.list_certified_operations()
                reader.upsert_actor(
                    "concurrent-op", role=ActorRole.OPERATOR, status=ActorStatus.ACTIVE
                )
                phase2_read_succeeded.append(True)

        b_ok = store.certify_operation(
            actor_id="cert-alice",
            operation_id="color.adjust_exposure",
            payload={"clip_asset_id": "a1"},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_sample_latencies(12.0, 30),
            canary_latencies_ms=_sample_latencies(12.1, 30),
            on_after_phase1_hook=_during_phase2,
        )
        assert phase2_read_succeeded == [True]
        assert b_ok.certified is True
        assert b_ok.approver_id == "approver-bob"
        assert b_ok.attempt_fencing_token >= 2
        assert b_ok.revision_number == 1

        # Stale fencing token rejection when a newer attempt supersedes Phase 1
        store.record_approval("media.play", {"start": "later"}, "approver-bob")

        def _supersede_attempt(_fence_tok: int) -> None:
            raw_conn = store._open_connection()
            try:
                raw_conn.execute("BEGIN IMMEDIATE")
                raw_conn.execute(
                    "INSERT INTO l4_certification_attempts("
                    "operation_id, actor_id, idempotency_key, revision_number, status, started_at"
                    ") VALUES ('media.play', 'cert-alice', 'newer-idem', 99, 'COMPLETED', 't')"
                )
                raw_conn.commit()
            finally:
                raw_conn.close()

        with pytest.raises(StaleCertificationAttemptError):
            store.certify_operation(
                actor_id="cert-alice",
                operation_id="media.play",
                payload={"start": "later"},
                canary_observations=600,
                canary_failures=0,
                short_window_observations=600,
                long_window_observations=3600,
                baseline_latencies_ms=_sample_latencies(12.0, 30),
                canary_latencies_ms=_sample_latencies(12.1, 30),
                on_after_phase1_hook=_supersede_attempt,
            )

    # Restart recovery: fresh L4CertificationLedgerStore reconstructs L4 contract tier
    with L4CertificationLedgerStore(db_path) as restarted:
        assert restarted.list_certified_operations() == ("color.adjust_exposure",)
        assert (
            restarted.contract_registry.get_contract("color.adjust_exposure").maturity_tier
            == OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED
        )
        fetched = restarted.get_bundle(b_ok.certification_id)
        assert fetched is not None and fetched.certification_id == b_ok.certification_id

        # Broken hash chain tamper detection in SQLite both via verify_hash_chain()
        # and fail-closed startup rejection (D11)
        tamper_conn = sqlite3.connect(str(db_path))
        try:
            tamper_conn.execute(
                "UPDATE l4_certification_records SET previous_bundle_hash = ?",
                ("f" * 64,),
            )
            tamper_conn.commit()
        finally:
            tamper_conn.close()
        chain_ok, chain_errs = restarted.verify_hash_chain()
        assert chain_ok is False
        assert len(chain_errs) >= 1

    with pytest.raises(L4CertificationError, match="Startup ledger recovery failed"):
        L4CertificationLedgerStore(db_path)
