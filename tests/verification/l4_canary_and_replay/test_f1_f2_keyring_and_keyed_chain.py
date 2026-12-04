"""Forensic Fix-Round Tests for F1 (Keyring Outside Ledger) & F2 (Keyed HMAC Chain)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import inspect
import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme
from nexus_ai_agent.verification.l4_canary_and_replay import (
    l4_certification_orchestrator as orch_mod,
)
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    BUNDLE_DOMAIN_PREFIX,
    GENESIS_PREV_HASH,
    ActorRole,
    ActorStatus,
    KeyStatus,
    L4CertificationBundle,
    L4CertificationError,
    L4CertificationLedgerStore,
    verify_certification_bundle_signatures,
)

LedgerIntegrityError: type[L4CertificationError] = getattr(
    orch_mod, "LedgerIntegrityError", L4CertificationError
)

KEYRING_ENV_NAME = "NEXUS_L4_CERT_KEYRING_PATH"


def _open_store(
    db_path: Path,
    *,
    keyring_path: Path | None = None,
    **kwargs: Any,
) -> L4CertificationLedgerStore:
    sig = inspect.signature(L4CertificationLedgerStore.__init__)
    call_kwargs: dict[str, Any] = dict(kwargs)
    if keyring_path is not None and "keyring_path" in sig.parameters:
        call_kwargs["keyring_path"] = keyring_path
    return L4CertificationLedgerStore(db_path, **call_kwargs)


def _latencies(base: float = 16.0, count: int = 32) -> list[float]:
    return [base + float(i % 5) * 0.15 for i in range(count)]


def _extract_keyring_secrets(keyring_path: Path) -> list[tuple[str, bytes, bytes]]:
    raw = json.loads(keyring_path.read_text(encoding="utf-8"))
    out: list[tuple[str, bytes, bytes]] = []
    for item in raw["keys"]:
        out.append(
            (
                str(item["key_id"]),
                bytes.fromhex(str(item["hmac_secret_hex"])),
                bytes.fromhex(str(item["ed25519_seed_hex"])),
            )
        )
    return out


def _secret_encodings(secret_bytes: bytes) -> tuple[bytes, ...]:
    return (
        secret_bytes,
        secret_bytes.hex().encode("ascii"),
        secret_bytes.hex().upper().encode("ascii"),
        base64.b64encode(secret_bytes),
        base64.urlsafe_b64encode(secret_bytes),
    )


def test_f1_ledger_sqlite_contains_zero_secret_material_and_stores_public_metadata(
    tmp_path: Path,
) -> None:
    """F1(a): Scan every table/cell and raw file bytes of SQLite ledger for secret absence."""
    ledger_dir = tmp_path / "ledger_dir"
    keyring_dir = tmp_path / "keyring_dir"
    ledger_dir.mkdir()
    keyring_dir.mkdir()
    db_path = ledger_dir / "l4_cert.sqlite3"
    kr_path = keyring_dir / "l4_cert.keyring.json"

    with _open_store(db_path, keyring_path=kr_path) as store:
        store.upsert_actor("cert-alice", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        store.upsert_actor("app-bob", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        store.record_approval("color.adjust_exposure", {"clip_asset_id": "asset-1"}, "app-bob")
        bundle = store.certify_operation(
            actor_id="cert-alice",
            operation_id="color.adjust_exposure",
            payload={"clip_asset_id": "asset-1"},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_latencies(16.0),
            canary_latencies_ms=_latencies(16.1),
        )
        assert bundle.certified is True
        for secret_str in (
            store.active_hmac_secret_bytes().hex(),
            store.telemetry_producer_secret_bytes().hex(),
        ):
            assert secret_str not in repr(store)
            assert secret_str not in str(store)
        store.rotate_signing_key(new_key_id="rot-v2")
        for meta in store.list_keyring_metadata():
            assert "<REDACTED>" in repr(meta)
            assert "<REDACTED>" in str(meta)

    assert kr_path.is_file(), "keyring file was not created outside SQLite ledger"
    secrets_list = _extract_keyring_secrets(kr_path)
    assert len(secrets_list) == 2
    for _, hmac_sec, ed_seed in secrets_list:
        assert len(hmac_sec) == 32 and len(set(hmac_sec)) >= 16
        assert len(ed_seed) == 32 and len(set(ed_seed)) >= 16
        assert hmac_sec != ed_seed

    # Scan every SQLite table and cell as bytes
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        assert "l4_certification_keyring" in tables
        cols = {
            str(r[1])
            for r in conn.execute("PRAGMA table_info(l4_certification_keyring)").fetchall()
        }
        assert "hmac_secret" not in cols
        assert "ed25519_seed" not in cols
        assert {
            "key_id",
            "ed25519_public_key",
            "status",
            "created_at_num",
            "created_at_den",
            "hmac_key_fingerprint",
        }.issubset(cols)

        pub_rows = conn.execute(
            "SELECT key_id, ed25519_public_key, status, created_at_num, created_at_den, "
            "hmac_key_fingerprint FROM l4_certification_keyring ORDER BY created_at_num ASC"
        ).fetchall()
        assert len(pub_rows) == 2
        statuses = {str(r[2]) for r in pub_rows}
        assert statuses == {KeyStatus.RETIRED.value, KeyStatus.ACTIVE.value}
        for kid, hmac_sec, _ in secrets_list:
            matched = [r for r in pub_rows if str(r[0]) == kid]
            assert len(matched) == 1
            assert str(matched[0][5]) == hashlib.sha256(hmac_sec).hexdigest()
            assert int(matched[0][3]) > 0 and int(matched[0][4]) > 0

        for tbl in tables:
            for row in conn.execute(f"SELECT * FROM {tbl}").fetchall():
                for cell in row:
                    if cell is None:
                        continue
                    cell_bytes = (
                        bytes(cell)
                        if isinstance(cell, (bytes, bytearray, memoryview))
                        else str(cell).encode("utf-8")
                    )
                    for _, hmac_sec, ed_seed in secrets_list:
                        for needle in (*_secret_encodings(hmac_sec), *_secret_encodings(ed_seed)):
                            assert needle not in cell_bytes, f"secret leaked in {tbl}"
    finally:
        conn.close()

    # Also scan raw SQLite + WAL + SHM files on disk
    for candidate in ledger_dir.iterdir():
        if candidate.is_file():
            disk_bytes = candidate.read_bytes()
            for _, hmac_sec, ed_seed in secrets_list:
                for needle in (*_secret_encodings(hmac_sec), *_secret_encodings(ed_seed)):
                    assert needle not in disk_bytes, f"secret leaked in file {candidate.name}"


def test_f1_p3a_and_p3b_prober_rewriter_attacks_rejected_on_read(tmp_path: Path) -> None:
    """F1 P3-a & P3-b: Rewriting payload and re-signing with everything in ledger raises."""
    db_dir = tmp_path / "db"
    kr_dir = tmp_path / "kr"
    db_dir.mkdir()
    kr_dir.mkdir()
    db_path = db_dir / "p3_ledger.sqlite3"
    kr_path = kr_dir / "p3.keyring.json"
    idem_key = "idem-p3-attack-target"

    with _open_store(db_path, keyring_path=kr_path) as store:
        store.upsert_actor("cert-p3", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        store.upsert_actor("app-p3", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        store.record_approval("color.adjust_exposure", {"clip_asset_id": "asset-1"}, "app-p3")
        orig = store.certify_operation(
            actor_id="cert-p3",
            operation_id="color.adjust_exposure",
            payload={"clip_asset_id": "asset-1"},
            idempotency_key=idem_key,
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_latencies(15.0),
            canary_latencies_ms=_latencies(15.1),
        )
        assert orig.certified is True

        # P3-a: naive payload edit with stale digest -> raises before returning
        raw_conn = sqlite3.connect(str(db_path))
        try:
            row = raw_conn.execute(
                "SELECT bundle_json FROM l4_certification_records WHERE idempotency_key = ?",
                (idem_key,),
            ).fetchone()
            assert row is not None
            original_json = str(row[0])
            mutated_dict = json.loads(original_json)
            mutated_dict["operation_id"] = "color.white_balance"
            raw_conn.execute(
                "UPDATE l4_certification_records SET operation_id = ?, bundle_json = ? "
                "WHERE idempotency_key = ?",
                ("color.white_balance", json.dumps(mutated_dict), idem_key),
            )
            raw_conn.commit()
        finally:
            raw_conn.close()

        with pytest.raises((LedgerIntegrityError, L4CertificationError)):
            store.get_bundle_by_idempotency_key(idem_key)

        # Restore clean row before P3-b
        raw_conn = sqlite3.connect(str(db_path))
        try:
            raw_conn.execute(
                "UPDATE l4_certification_records SET operation_id = ?, bundle_json = ? "
                "WHERE idempotency_key = ?",
                (orig.operation_id, original_json, idem_key),
            )
            raw_conn.commit()
        finally:
            raw_conn.close()
        restored = store.get_bundle_by_idempotency_key(idem_key)
        assert restored is not None and restored.operation_id == "color.adjust_exposure"

        # P3-b: prober rewriter using EVERYTHING readable/writable in SQLite ledger file
        p3b_conn = sqlite3.connect(str(db_path))
        p3b_conn.row_factory = sqlite3.Row
        try:
            kr_cols = {
                str(r["name"])
                for r in p3b_conn.execute("PRAGMA table_info(l4_certification_keyring)").fetchall()
            }
            if "hmac_secret" in kr_cols and "ed25519_seed" in kr_cols:
                kr_row = p3b_conn.execute(
                    "SELECT key_id, hmac_secret, ed25519_seed FROM l4_certification_keyring "
                    "WHERE status = 'ACTIVE' LIMIT 1"
                ).fetchone()
                stolen_hmac = bytes(kr_row["hmac_secret"])
                stolen_seed = bytes(kr_row["ed25519_seed"])
            else:
                # Ledger holds no secrets; attacker tries substituting attacker keys into SQLite
                stolen_hmac = os.urandom(32)
                stolen_seed = os.urandom(32)
                attacker_pub = (
                    Ed25519PrivateKey.from_private_bytes(stolen_seed)
                    .public_key()
                    .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
                    .hex()
                )
                p3b_conn.execute(
                    "UPDATE l4_certification_keyring SET ed25519_public_key = ?, "
                    "hmac_key_fingerprint = ? WHERE key_id = ?",
                    (
                        attacker_pub,
                        hashlib.sha256(stolen_hmac).hexdigest(),
                        orig.hmac_key_id,
                    ),
                )

            priv = Ed25519PrivateKey.from_private_bytes(stolen_seed)
            pub_hex = (
                priv.public_key()
                .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
                .hex()
            )
            forged_dict: dict[str, Any] = json.loads(original_json)
            forged_dict["operation_id"] = "color.white_balance"
            forged_dict["ed25519_public_key_hex"] = pub_hex
            forged_bundle = L4CertificationBundle.from_dict(forged_dict)
            canon = canonicalization.canonical_bytes(
                forged_bundle.signing_payload(), CanonicalizationScheme.JCS_RFC8785_V2
            )
            new_digest = hashlib.sha256(canon).hexdigest()
            msg = BUNDLE_DOMAIN_PREFIX + canon
            forged_dict["ed25519_signature_hex"] = priv.sign(msg).hex()
            forged_dict["hmac_signature"] = (
                "hmac-sha256:" + hmac.new(stolen_hmac, msg, hashlib.sha256).hexdigest()
            )
            forged_dict["bundle_jcs_sha256"] = new_digest
            forged_json = canonicalization.canonical_bytes(
                forged_dict, CanonicalizationScheme.JCS_RFC8785_V2
            ).decode("utf-8")
            p3b_conn.execute(
                "UPDATE l4_certification_records SET operation_id = ?, bundle_jcs_sha256 = ?, "
                "bundle_json = ? WHERE idempotency_key = ?",
                ("color.white_balance", new_digest, forged_json, idem_key),
            )
            p3b_conn.commit()
        finally:
            p3b_conn.close()

        with pytest.raises(LedgerIntegrityError):
            store.get_bundle_by_idempotency_key(idem_key)
        with pytest.raises(LedgerIntegrityError):
            store.get_bundle(orig.certification_id)


def test_f1_legacy_schema_refusal_symlink_perms_size_colocation_and_cross_keyring(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """F1(b,c,d): Legacy schema refused; symlink/0o644/>64KiB/colocation/unknown-kid enforced."""
    from nexus_ai_agent.api import studio_l4_certification_api as cert_api
    from nexus_ai_agent.config.settings import get_settings

    # d) Legacy in-ledger keyring table with secret columns -> refused fail-closed
    legacy_db = tmp_path / "legacy" / "legacy.sqlite3"
    legacy_db.parent.mkdir()
    lconn = sqlite3.connect(str(legacy_db))
    try:
        lconn.execute(
            "CREATE TABLE l4_certification_keyring ("
            "key_id TEXT PRIMARY KEY, hmac_secret BLOB NOT NULL, ed25519_seed BLOB NOT NULL, "
            "status TEXT NOT NULL, created_at_utc TEXT NOT NULL)"
        )
        lconn.commit()
    finally:
        lconn.close()

    with pytest.raises(L4CertificationError, match="legacy in-ledger keyring detected"):
        _open_store(legacy_db, keyring_path=tmp_path / "kr_leg" / "k.json")

    # b) Symlink keyring rejected on create & load; 0o644 rejected; > 65536 bytes rejected
    kr_dir = tmp_path / "kr_guards"
    kr_dir.mkdir()
    real_target = tmp_path / "target.json"
    real_target.write_text("{}", encoding="utf-8")
    sym_path = kr_dir / "sym.keyring.json"
    os.symlink(real_target, sym_path)
    with pytest.raises(L4CertificationError):
        _open_store(tmp_path / "db_sym" / "a.db", keyring_path=sym_path)

    valid_db = tmp_path / "db_valid" / "v.db"
    valid_kr = kr_dir / "valid.keyring.json"
    with _open_store(valid_db, keyring_path=valid_kr) as st_valid:
        st_valid.upsert_actor("cert-v", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        st_valid.upsert_actor("app-v", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        st_valid.record_approval("media.play", {}, "app-v")
        bundle_v = st_valid.certify_operation(
            actor_id="cert-v",
            operation_id="media.play",
            payload={},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_latencies(12.0),
            canary_latencies_ms=_latencies(12.1),
        )
        assert bundle_v.certified is True

        # Unknown key_id -> verify False
        unknown_kid_bundle = L4CertificationBundle.from_dict(
            {**bundle_v.to_dict(), "hmac_key_id": "nonexistent-key-id"}
        )
        assert st_valid.verify_bundle_signature(unknown_kid_bundle) is False
        assert (
            verify_certification_bundle_signatures(unknown_kid_bundle, keyring_store=st_valid)
            is False
        )

    # Two independent keyrings do NOT cross-verify
    with _open_store(
        tmp_path / "db_other" / "o.db",
        keyring_path=tmp_path / "kr_other" / "o.keyring.json",
    ) as st_other:
        assert st_other.verify_bundle_signature(bundle_v) is False

    # Mode 0o644 rejected
    os.chmod(valid_kr, 0o600)
    os.chmod(valid_kr, 0o644)
    with pytest.raises(L4CertificationError):
        _open_store(valid_db, keyring_path=valid_kr)
    os.chmod(valid_kr, 0o600)

    # Size > 65536 rejected
    huge_kr = kr_dir / "huge.keyring.json"
    huge_kr.write_text('{"keys": [], "pad": "' + ("x" * 70000) + '"}', encoding="utf-8")
    os.chmod(huge_kr, 0o600)
    with pytest.raises(L4CertificationError, match="65536"):
        _open_store(tmp_path / "db_huge" / "h.db", keyring_path=huge_kr)

    # Low-entropy (<16 distinct bytes) rejected; identical keyring/ledger path rejected
    with pytest.raises((ValueError, L4CertificationError)):
        _open_store(
            tmp_path / "db_low" / "l.db",
            keyring_path=tmp_path / "kr_low" / "l.json",
            hmac_secret=b"A" * 32,
            ed25519_seed=os.urandom(32),
        )
    same_p = tmp_path / "same" / "ledger.json"
    with pytest.raises((ValueError, L4CertificationError)):
        _open_store(same_p, keyring_path=same_p)

    # c) Colocation warning + keyring_colocated=true in non-prod; 503 fail-closed in prod!
    coloc_dir = tmp_path / "colocated"
    coloc_dir.mkdir()
    with caplog.at_level(logging.WARNING):
        with _open_store(coloc_dir / "c.db") as st_coloc:
            assert getattr(st_coloc, "keyring_colocated", False) is True
    assert any("colocated" in rec.message.lower() for rec in caplog.records)

    cert_api.reset_ledger_cache()
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "f1-prod-tok")
    monkeypatch.setenv("NEXUS_L4_CERT_LEDGER_DB_PATH", str(coloc_dir / "prod.db"))
    monkeypatch.setenv(KEYRING_ENV_NAME, str(coloc_dir / "prod.keyring.json"))
    monkeypatch.setenv("NEXUS_L4_CERT_HMAC_KEY_HEX", os.urandom(32).hex())
    monkeypatch.setenv("NEXUS_L4_CERT_ED25519_SEED_HEX", os.urandom(32).hex())
    monkeypatch.setenv("NEXUS_L4_REQUIRE_CONFIGURED_KEYS", "1")
    get_settings.cache_clear()

    app = FastAPI()
    cert_api.install_l4_certification_routes(app)
    client = TestClient(app)
    r_prod_coloc = client.get(
        "/api/v1/studio/l4-certification/surface-contracts",
        headers={"Authorization": "Bearer f1-prod-tok"},
    )
    assert r_prod_coloc.status_code == 503
    assert "L4_KEYRING_COLOCATED_WITH_LEDGER" in str(r_prod_coloc.json())
    cert_api.reset_ledger_cache()


def test_f2_keyed_hmac_chain_rejects_unkeyed_sha256_and_quarantines_broken_tail(
    tmp_path: Path,
) -> None:
    """F2: chain_hash uses keyed HMAC-SHA256; unkeyed SHA-256 rejected; tail quarantined."""
    db_path = tmp_path / "db_f2" / "chain.sqlite3"
    kr_path = tmp_path / "kr_f2" / "chain.keyring.json"

    with _open_store(db_path, keyring_path=kr_path) as store:
        store.upsert_actor("cert-f2", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        store.upsert_actor("app-f2", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        store.record_approval("color.adjust_exposure", {"clip_asset_id": "a1"}, "app-f2")
        store.record_approval("media.play", {}, "app-f2")
        store.record_approval("media.play", {"start": "now"}, "app-f2")

        b1 = store.certify_operation(
            actor_id="cert-f2",
            operation_id="color.adjust_exposure",
            payload={"clip_asset_id": "a1"},
            idempotency_key="f2-k1",
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_latencies(14.0),
            canary_latencies_ms=_latencies(14.1),
        )
        b2 = store.certify_operation(
            actor_id="cert-f2",
            operation_id="media.play",
            payload={},
            idempotency_key="f2-k2",
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_latencies(14.0),
            canary_latencies_ms=_latencies(14.1),
        )
        b3 = store.certify_operation(
            actor_id="cert-f2",
            operation_id="media.play",
            payload={"start": "now"},
            idempotency_key="f2-k3",
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=_latencies(14.0),
            canary_latencies_ms=_latencies(14.1),
        )
        assert b1.certified and b2.certified and b3.certified
        hmac_fn = getattr(store, "active_hmac_secret_bytes", None)
        assert callable(hmac_fn), "active_hmac_secret_bytes missing; chain is unkeyed SHA-256"
        hmac_key = bytes(hmac_fn())

    # Independently verify exact keyed chain formula from F2:
    # chain_key = HMAC-SHA256(hmac_key, b"nexus.l4.ledger.chain.v1")
    # chain_hash = HMAC-SHA256(chain_key, prev_chain_hash || JCS(entry_without_hash))
    chain_key = hmac.new(hmac_key, b"nexus.l4.ledger.chain.v1", hashlib.sha256).digest()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM l4_certification_records ORDER BY sequence_id ASC"
        ).fetchall()
        assert len(rows) == 3
        prev_chain = GENESIS_PREV_HASH
        for row in rows:
            assert str(row["prev_chain_hash"]) == prev_chain
            entry_wo_hash = {
                "actor_id": str(row["actor_id"]),
                "bundle": json.loads(str(row["bundle_json"])),
                "bundle_jcs_sha256": str(row["bundle_jcs_sha256"]),
                "certification_id": str(row["certification_id"]),
                "certified": bool(int(row["certified"])),
                "execution_tier": str(row["execution_tier"]),
                "idempotency_key": str(row["idempotency_key"]),
                "maturity_tier": str(row["maturity_tier"]),
                "operation_id": str(row["operation_id"]),
                "prev_chain_hash": prev_chain,
                "previous_bundle_hash": str(row["previous_bundle_hash"]),
                "recorded_at": str(row["recorded_at"]),
                "request_jcs_sha256": str(row["request_jcs_sha256"]),
            }
            jcs_bytes = canonicalization.canonical_bytes(
                entry_wo_hash, CanonicalizationScheme.JCS_RFC8785_V2
            )
            expected_mac = hmac.new(
                chain_key, prev_chain.encode("ascii") + jcs_bytes, hashlib.sha256
            ).hexdigest()
            assert hmac.compare_digest(expected_mac, str(row["chain_hash"]))
            prev_chain = str(row["chain_hash"])

        # Edit row 2 and recompute an UNKEYED SHA-256 chain across rows 2 and 3
        r2_dict = json.loads(str(rows[1]["bundle_json"]))
        r2_dict["execution_tier"] = "DETERMINISTIC_CANARY_REPLAY"
        r2_dict["actor_role"] = "VIEWER"
        fake_r2_json = canonicalization.canonical_bytes(
            r2_dict, CanonicalizationScheme.JCS_RFC8785_V2
        ).decode("utf-8")
        fake_r2_sha = hashlib.sha256(fake_r2_json.encode("utf-8")).hexdigest()
        unkeyed_chain_2 = hashlib.sha256(
            (str(rows[0]["chain_hash"]) + fake_r2_json).encode("utf-8")
        ).hexdigest()
        unkeyed_chain_3 = hashlib.sha256(
            (unkeyed_chain_2 + str(rows[2]["bundle_json"])).encode("utf-8")
        ).hexdigest()
        conn.execute(
            "UPDATE l4_certification_records SET bundle_json = ?, bundle_jcs_sha256 = ?, "
            "chain_hash = ? WHERE sequence_id = ?",
            (fake_r2_json, fake_r2_sha, unkeyed_chain_2, int(rows[1]["sequence_id"])),
        )
        conn.execute(
            "UPDATE l4_certification_records SET prev_chain_hash = ?, chain_hash = ? "
            "WHERE sequence_id = ?",
            (unkeyed_chain_2, unkeyed_chain_3, int(rows[2]["sequence_id"])),
        )
        conn.commit()
    finally:
        conn.close()

    # Default startup fails closed on tampered chain
    with pytest.raises(LedgerIntegrityError):
        L4CertificationLedgerStore(db_path, keyring_path=kr_path)

    # Quarantine recovery rebuilds ONLY from verified row 1 and quarantines rows 2..3
    with L4CertificationLedgerStore(
        db_path,
        keyring_path=kr_path,
        quarantine_corrupted_on_startup=True,
    ) as recovered:
        assert recovered.list_certified_operations() == ("color.adjust_exposure",)
        assert recovered.get_bundle_by_idempotency_key("f2-k1") is not None
        assert recovered.get_bundle_by_idempotency_key("f2-k2") is None
        assert recovered.get_bundle_by_idempotency_key("f2-k3") is None
        q_rows = recovered.list_quarantined_records()
        assert len(q_rows) == 2
        assert [int(q["sequence_id"]) for q in q_rows] == [2, 3]
