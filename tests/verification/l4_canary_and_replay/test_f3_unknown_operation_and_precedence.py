"""Forensic Fix-Round Tests for F3 (Unknown Op -> HTTP 422, 0 Ledger Writes, Real Replay)."""

from __future__ import annotations

import os
import sqlite3
from dataclasses import replace as dc_replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus_ai_agent.api import studio_l4_certification_api as cert_api
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.creative.production_runtime import build_production_registry
from nexus_ai_agent.creative.studio.capabilities import (
    OperationContext,
    OperationOutcome,
    OperationSpec,
)
from nexus_ai_agent.creative.studio.models import Project
from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
    DeterministicReplayOracle,
    DeterministicReplayVerdict,
)
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ENV_KEYRING_PATH,
    ActorRole,
    ActorStatus,
    L4CertificationLedgerStore,
)


def _count_all_ledger_rows(db_path: Path) -> dict[str, int]:
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        counts: dict[str, int] = {}
        for tbl in tables:
            if tbl == "l4_certification_keyring":
                continue
            row = conn.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
            counts[tbl] = int(row[0]) if row is not None else 0
        return counts
    finally:
        conn.close()


def test_f3_unknown_operation_returns_422_with_zero_ledger_rows_and_preserves_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F3: /replay-verify & /canary-evaluate reject unknown op with 422 and 0 ledger writes."""
    db_dir = tmp_path / "ledger_f3"
    kr_dir = tmp_path / "keyring_f3"
    db_dir.mkdir()
    kr_dir.mkdir()
    db_path = db_dir / "l4_f3.sqlite3"
    kr_path = kr_dir / "l4_f3.keyring.json"

    # Pre-initialize configured ledger so db_path exists on disk and verify 0 rows written!
    with L4CertificationLedgerStore(db_path, keyring_path=kr_path):
        pass

    cert_api.reset_ledger_cache()
    token = "f3-studio-token-secret"
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", token)
    monkeypatch.setenv("NEXUS_L4_CERT_LEDGER_DB_PATH", str(db_path))
    monkeypatch.setenv(ENV_KEYRING_PATH, str(kr_path))
    get_settings.cache_clear()

    app = FastAPI()
    cert_api.install_l4_certification_routes(app)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}

    before_counts = _count_all_ledger_rows(db_path)
    assert all(v == 0 for v in before_counts.values())

    # 1. Unknown operation on /replay-verify -> 422 {"error": "UNKNOWN_OPERATION", ...}
    r_replay = client.post(
        "/api/v1/studio/l4-certification/replay-verify",
        headers=headers,
        json={"operation_id": "nonexistent.op.xyz", "trial_count": 3},
    )
    assert r_replay.status_code == 422
    replay_body: dict[str, Any] = r_replay.json()
    assert replay_body["error"] == "UNKNOWN_OPERATION"
    assert replay_body["operation_id"] == "nonexistent.op.xyz"

    # 2. Unknown operation on /canary-evaluate -> 422 {"error": "UNKNOWN_OPERATION", ...}
    r_canary = client.post(
        "/api/v1/studio/l4-certification/canary-evaluate",
        headers=headers,
        json={
            "operation_id": "nonexistent.op.xyz",
            "canary_observations": 200,
            "canary_failures": 0,
            "baseline_latencies_ms": [12.0] * 30,
            "canary_latencies_ms": [12.1] * 30,
        },
    )
    assert r_canary.status_code == 422
    canary_body: dict[str, Any] = r_canary.json()
    assert canary_body["error"] == "UNKNOWN_OPERATION"
    assert canary_body["operation_id"] == "nonexistent.op.xyz"

    after_counts = _count_all_ledger_rows(db_path)
    assert after_counts == before_counts
    assert all(v == 0 for v in after_counts.values())

    # 3. Status precedence: 401 -> 400/422 -> 403
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-allowed")
    # 401 before 422/403 when unauthenticated
    r_unauth = client.post(
        "/api/v1/studio/l4-certification/replay-verify",
        json={
            "operation_id": "nonexistent.op.xyz",
            "project_id": "proj-disallowed",
            "trial_count": 0,
        },
    )
    assert r_unauth.status_code == 401

    # 400 before 403 when authenticated with malformed input + disallowed project
    r_malformed = client.post(
        "/api/v1/studio/l4-certification/replay-verify",
        headers=headers,
        json={"operation_id": "", "project_id": "proj-disallowed", "trial_count": 3},
    )
    assert r_malformed.status_code == 400

    # 422 before 403 when authenticated with unknown op + disallowed project
    r_unknown_before_403 = client.post(
        "/api/v1/studio/l4-certification/replay-verify",
        headers=headers,
        json={
            "operation_id": "nonexistent.op.xyz",
            "project_id": "proj-disallowed",
            "trial_count": 3,
        },
    )
    assert r_unknown_before_403.status_code == 422

    r_canary_unknown_before_403 = client.post(
        "/api/v1/studio/l4-certification/canary-evaluate",
        headers=headers,
        json={
            "operation_id": "nonexistent.op.xyz",
            "project_id": "proj-disallowed",
            "canary_observations": 200,
            "canary_failures": 0,
            "baseline_latencies_ms": [12.0] * 30,
            "canary_latencies_ms": [12.1] * 30,
        },
    )
    assert r_canary_unknown_before_403.status_code == 422

    # 403 when operation is registered & valid, but project is disallowed
    r_forbidden = client.post(
        "/api/v1/studio/l4-certification/replay-verify",
        headers=headers,
        json={
            "operation_id": "timeline.trim",
            "operation_payload": {
                "clip_asset_id": "asset-1",
                "in_point_us": 500_000,
                "out_point_us": 3_000_000,
            },
            "project_id": "proj-disallowed",
            "trial_count": 3,
        },
    )
    assert r_forbidden.status_code == 403
    monkeypatch.delenv("NEXUS_STUDIO_PROJECT_IDS", raising=False)

    # 4. Registered operation timeline.trim executes >= 3 real bridge trials + JCS SHA-256
    r_trim = client.post(
        "/api/v1/studio/l4-certification/replay-verify",
        headers=headers,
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
    assert r_trim.status_code == 200
    trim_report: dict[str, Any] = r_trim.json()
    assert trim_report["verdict"] == "PROVEN_DETERMINISTIC"
    assert trim_report["trial_count"] == 3
    assert trim_report["real_runtime_handler_invoked"] is True
    assert trim_report["authority_bridge_verified"] is True
    assert len(str(trim_report["canonical_output_sha256"])) == 64
    assert len(trim_report["unique_output_hashes"]) == 1

    cert_api.reset_ledger_cache()


def test_f3_registered_handler_failure_reports_execution_failure_and_never_certifies(
    tmp_path: Path,
) -> None:
    """F3: When registered handler raises, replay reports EXECUTION_FAILURE & never certifies."""
    prod_reg = build_production_registry()
    orig_spec = prod_reg.get_spec("timeline.trim")

    def _exploding_handler(_proj: Project, _ctx: OperationContext) -> OperationOutcome:
        raise RuntimeError("boom_handler_failure")

    failing_spec = dc_replace(orig_spec, handler=_exploding_handler)

    class _PatchedRegistry:
        def get_spec(self, op_id: str) -> OperationSpec:
            if op_id == "timeline.trim":
                return failing_spec
            return prod_reg.get_spec(op_id)

    oracle = DeterministicReplayOracle()
    rep = oracle.verify_canonical_operation(
        "timeline.trim",
        {"clip_asset_id": "asset-1", "in_point_us": 500_000, "out_point_us": 3_000_000},
        trial_count=3,
        runtime_registry=_PatchedRegistry(),
    )
    assert rep.verdict == DeterministicReplayVerdict.EXECUTION_FAILURE
    assert rep.real_runtime_handler_invoked is False

    # Also verify orchestrator NEVER certifies when registered handler fails
    db_path = tmp_path / "db_fail" / "fail.sqlite3"
    kr_path = tmp_path / "kr_fail" / "fail.keyring.json"
    with patch(
        "nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle.build_production_registry",
        return_value=_PatchedRegistry(),
    ):
        with L4CertificationLedgerStore(
            db_path,
            keyring_path=kr_path,
            hmac_secret=os.urandom(32),
            ed25519_seed=os.urandom(32),
        ) as store:
            store.upsert_actor("cert-f3", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
            store.upsert_actor("app-f3", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
            payload = {
                "clip_asset_id": "asset-1",
                "in_point_us": 500_000,
                "out_point_us": 3_000_000,
            }
            store.record_approval("timeline.trim", payload, "app-f3")
            bundle = store.certify_operation(
                actor_id="cert-f3",
                operation_id="timeline.trim",
                payload=payload,
                canary_observations=600,
                canary_failures=0,
                short_window_observations=600,
                long_window_observations=3600,
                baseline_latencies_ms=[15.0] * 30,
                canary_latencies_ms=[15.1] * 30,
            )
            assert bundle.certified is False
            assert bundle.replay_verdict == DeterministicReplayVerdict.EXECUTION_FAILURE
            assert bundle.gate_verdicts["G1_SURFACE_REACHABLE"] is False
            assert bundle.gate_verdicts["G2_TYPED_IR_COMMAND_BUS"] is False
