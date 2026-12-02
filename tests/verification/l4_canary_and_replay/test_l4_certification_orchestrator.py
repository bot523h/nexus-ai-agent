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

        # 4. Concurrent mid-flight demotion via a second SQLite connection is caught
        # immediately when BEGIN IMMEDIATE re-reads l4_certification_actors!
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
                baseline_latencies_ms=_sample_latencies(20.0),
                canary_latencies_ms=_sample_latencies(20.1),
            )


def test_full_l4_certification_cryptographic_bundle_golden_workflow_and_idempotency(
    tmp_path: Path,
) -> None:
    key_bytes = b"K" * 32
    key_ring = StaticKeyRing({"wave8-hmac-v1": key_bytes}, active_key_id="wave8-hmac-v1")
    db_path = tmp_path / "full_cert.sqlite3"

    with L4CertificationLedgerStore(db_path, key_ring=key_ring) as store:
        store.upsert_actor("owner-eve", role=ActorRole.OWNER, status=ActorStatus.ACTIVE)

        bundle = store.certify_operation(
            actor_id="owner-eve",
            operation_id="color.adjust_exposure",
            payload={"clip_asset_id": "asset-1"},
            canary_observations=600,
            canary_failures=0,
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
        b_ng = s2.certify_operation(
            actor_id="cert-2",
            operation_id="media.play",
            payload={},
            canary_observations=600,
            canary_failures=0,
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
                baseline_latencies_ms=[10.0],
                canary_latencies_ms=[10.0],
            )

        # Custom replay_target path inside certify_operation
        b_custom = s2.certify_operation(
            actor_id="cert-2",
            operation_id="media.play",
            payload={"start": "00:00:01:00"},
            canary_observations=600,
            canary_failures=0,
            baseline_latencies_ms=_sample_latencies(15.0, 30),
            canary_latencies_ms=_sample_latencies(15.1, 30),
            trial_count=3,
            run_golden_workflow=False,
            replay_target=lambda i, w, p: b"custom-deterministic-bytes",  # type: ignore[arg-type]
        )
        assert b_custom.certified is True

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
