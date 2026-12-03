"""Wave 8 — Exact Q Trim Calculus, Studio L4 Certification HTTP API & AST Reachability Tests."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus_ai_agent.api.studio_web import install_studio_web
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.creative.editorial_interval_algebra.allen_interval_algebra import (
    AllenRelation,
    compute_allen_relation,
    make_rational_time,
)
from nexus_ai_agent.creative.editorial_interval_algebra.nonlinear_trim_calculus import (
    CadenceMode,
    EditorialClip,
    EditorialTrimError,
    EditSolveMode,
    JLSplitKind,
    TrimEdge,
    apply_jl_split_edit,
    ripple_trim,
    roll_trim,
    slide_trim,
    slip_trim,
    solve_three_point_and_four_point_edit,
)
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ActorRole,
    ActorStatus,
    L4CertificationLedgerStore,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
FPS_24 = Fraction(1, 24)


@pytest.fixture(autouse=True)
def _reset_studio_settings_cache() -> Iterator[None]:
    """Ensure @lru_cache on get_settings() and persistent ledger cache stay clean."""
    from nexus_ai_agent.api.studio_l4_certification_api import reset_ledger_cache

    get_settings.cache_clear()
    reset_ledger_cache()
    try:
        yield
    finally:
        reset_ledger_cache()
        get_settings.cache_clear()


def _make_three_contiguous_clips() -> tuple[EditorialClip, EditorialClip, EditorialClip]:
    """Three contiguous 24fps clips with generous media handles [0, 300] frames."""
    c1 = EditorialClip(
        clip_id="c1",
        asset_id="asset_1",
        timeline_in=make_rational_time(0, FPS_24),
        timeline_out=make_rational_time(100, FPS_24),
        source_in=make_rational_time(50, FPS_24),
        source_out=make_rational_time(150, FPS_24),
        source_min_bound=make_rational_time(0, FPS_24),
        source_max_bound=make_rational_time(300, FPS_24),
    )
    c2 = EditorialClip(
        clip_id="c2",
        asset_id="asset_2",
        timeline_in=make_rational_time(100, FPS_24),
        timeline_out=make_rational_time(200, FPS_24),
        source_in=make_rational_time(50, FPS_24),
        source_out=make_rational_time(150, FPS_24),
        source_min_bound=make_rational_time(0, FPS_24),
        source_max_bound=make_rational_time(300, FPS_24),
    )
    c3 = EditorialClip(
        clip_id="c3",
        asset_id="asset_3",
        timeline_in=make_rational_time(200, FPS_24),
        timeline_out=make_rational_time(300, FPS_24),
        source_in=make_rational_time(50, FPS_24),
        source_out=make_rational_time(150, FPS_24),
        source_min_bound=make_rational_time(0, FPS_24),
        source_max_bound=make_rational_time(300, FPS_24),
    )
    return (c1, c2, c3)


def test_editorial_clip_invariants_and_float_rejection() -> None:
    c1, _, _ = _make_three_contiguous_clips()
    assert c1.timeline_duration.seconds == Fraction(100, 24)
    assert c1.source_duration.seconds == Fraction(100, 24)
    assert c1.timeline_span.duration_seconds == Fraction(100, 24)
    assert c1.available_head_handle.seconds == Fraction(50, 24)
    assert c1.available_tail_handle.seconds == Fraction(150, 24)
    assert c1.to_dict()["clip_id"] == "c1"

    with pytest.raises(TypeError, match="float"):
        EditorialClip(
            clip_id="bad",
            asset_id="a",
            timeline_in=make_rational_time(0, FPS_24),
            timeline_out=make_rational_time(10, FPS_24),
            source_in=make_rational_time(0, FPS_24),
            source_out=make_rational_time(10, FPS_24),
            source_min_bound=make_rational_time(0, FPS_24),
            source_max_bound=make_rational_time(100, FPS_24),
            playback_rate=1.0,  # type: ignore[arg-type]
        )

    with pytest.raises(EditorialTrimError):
        EditorialClip(
            clip_id="mismatch",
            asset_id="a",
            timeline_in=make_rational_time(0, FPS_24),
            timeline_out=make_rational_time(10, FPS_24),
            source_in=make_rational_time(0, FPS_24),
            source_out=make_rational_time(12, FPS_24),
            source_min_bound=make_rational_time(0, FPS_24),
            source_max_bound=make_rational_time(100, FPS_24),
        )

    with pytest.raises(EditorialTrimError):
        EditorialClip(
            clip_id="oob",
            asset_id="a",
            timeline_in=make_rational_time(0, FPS_24),
            timeline_out=make_rational_time(10, FPS_24),
            source_in=make_rational_time(95, FPS_24),
            source_out=make_rational_time(105, FPS_24),
            source_min_bound=make_rational_time(0, FPS_24),
            source_max_bound=make_rational_time(100, FPS_24),
        )


def test_ripple_roll_slip_and_slide_trim_conservation_laws() -> None:
    clips = _make_three_contiguous_clips()

    # 1. RIPPLE OUT (+20 frames): c1 unchanged, c2 grows by +20f, c3 shifts +20f
    rip_out = ripple_trim(clips, "c2", TrimEdge.OUT, make_rational_time(20, FPS_24))
    assert rip_out.updated_clips[0] == clips[0]
    assert rip_out.updated_clips[1].timeline_duration.seconds == Fraction(120, 24)
    assert rip_out.updated_clips[2].timeline_in.seconds == Fraction(220, 24)
    assert (
        rip_out.total_timeline_duration_after.seconds
        == rip_out.total_timeline_duration_before.seconds + Fraction(20, 24)
    )
    assert (
        compute_allen_relation(
            rip_out.updated_clips[1].timeline_span, rip_out.updated_clips[2].timeline_span
        )
        == AllenRelation.MEETS
    )

    # RIPPLE IN (+15 frames trims 15f from head of c2 -> timeline shrinks by 15f)
    rip_in = ripple_trim(clips, "c2", "IN", make_rational_time(15, FPS_24))
    assert rip_in.updated_clips[1].timeline_duration.seconds == Fraction(85, 24)
    assert rip_in.updated_clips[2].timeline_in.seconds == Fraction(185, 24)
    assert (
        rip_in.total_timeline_duration_after.seconds
        == rip_in.total_timeline_duration_before.seconds - Fraction(15, 24)
    )

    with pytest.raises(EditorialTrimError):
        ripple_trim(clips, "c2", TrimEdge.OUT, make_rational_time(200, FPS_24))
    with pytest.raises(EditorialTrimError):
        ripple_trim(clips, "missing_id", TrimEdge.OUT, make_rational_time(5, FPS_24))

    # 2. ROLL (+25 frames at c1|c2 boundary): total timeline duration strictly conserved!
    rolled = roll_trim(clips, "c1", "c2", make_rational_time(25, FPS_24))
    assert (
        rolled.total_timeline_duration_before.seconds
        == rolled.total_timeline_duration_after.seconds
    )
    assert rolled.duration_delta.seconds == Fraction(0, 1)
    assert rolled.updated_clips[0].timeline_out.seconds == Fraction(125, 24)
    assert rolled.updated_clips[1].timeline_in.seconds == Fraction(125, 24)
    assert rolled.updated_clips[2] == clips[2]
    assert (
        compute_allen_relation(
            rolled.updated_clips[0].timeline_span, rolled.updated_clips[1].timeline_span
        )
        == AllenRelation.MEETS
    )

    with pytest.raises(EditorialTrimError, match="MEETS"):
        roll_trim(clips, "c1", "c3", make_rational_time(5, FPS_24))
    with pytest.raises(EditorialTrimError):
        roll_trim(clips, "c1", "c2", make_rational_time(200, FPS_24))

    # 3. SLIP (+30 frames on c2): timeline coordinates strictly invariant!
    slipped = slip_trim(clips, "c2", make_rational_time(-30, FPS_24))
    assert slipped.updated_clips[1].timeline_in == clips[1].timeline_in
    assert slipped.updated_clips[1].timeline_out == clips[1].timeline_out
    assert slipped.updated_clips[1].source_in.seconds == Fraction(20, 24)
    assert slipped.updated_clips[1].source_out.seconds == Fraction(120, 24)
    assert (
        slipped.total_timeline_duration_before.seconds
        == slipped.total_timeline_duration_after.seconds
    )

    with pytest.raises(EditorialTrimError):
        slip_trim(clips, "c2", make_rational_time(-60, FPS_24))

    # 4. SLIDE (+30 frames on c2 between c1 and c3): 3-clip total duration & c2 source invariant!
    slid = slide_trim(clips, "c1", "c2", "c3", make_rational_time(30, FPS_24))
    assert slid.total_timeline_duration_before.seconds == slid.total_timeline_duration_after.seconds
    assert slid.updated_clips[1].source_in == clips[1].source_in
    assert slid.updated_clips[1].source_out == clips[1].source_out
    assert slid.updated_clips[0].timeline_out.seconds == Fraction(130, 24)
    assert slid.updated_clips[1].timeline_in.seconds == Fraction(130, 24)
    assert slid.updated_clips[1].timeline_out.seconds == Fraction(230, 24)
    assert slid.updated_clips[2].timeline_in.seconds == Fraction(230, 24)
    assert len(slid.to_dict()["receipt_sha256"]) == 64

    with pytest.raises(EditorialTrimError):
        slide_trim(clips, "c1", "c3", "c2", make_rational_time(5, FPS_24))


def test_three_point_four_point_edit_solver_and_cadence_classification() -> None:
    sol_rout = solve_three_point_and_four_point_edit(
        source_in=make_rational_time(10, FPS_24),
        source_out=make_rational_time(58, FPS_24),
        record_in=make_rational_time(100, FPS_24),
        record_out=None,
    )
    assert sol_rout.mode == EditSolveMode.THREE_POINT_EDIT
    assert sol_rout.record_out.seconds == Fraction(148, 24)
    assert sol_rout.cadence_mode == CadenceMode.EXACT_UNITY

    sol_rin = solve_three_point_and_four_point_edit(
        source_in=make_rational_time(10, FPS_24),
        source_out=make_rational_time(58, FPS_24),
        record_in=None,
        record_out=make_rational_time(148, FPS_24),
    )
    assert sol_rin.record_in.seconds == Fraction(100, 24)

    sol_sout = solve_three_point_and_four_point_edit(
        source_in=make_rational_time(10, FPS_24),
        source_out=None,
        record_in=make_rational_time(100, FPS_24),
        record_out=make_rational_time(148, FPS_24),
    )
    assert sol_sout.source_out.seconds == Fraction(58, 24)

    sol_sin = solve_three_point_and_four_point_edit(
        source_in=None,
        source_out=make_rational_time(58, FPS_24),
        record_in=make_rational_time(100, FPS_24),
        record_out=make_rational_time(148, FPS_24),
    )
    assert sol_sin.source_in.seconds == Fraction(10, 24)

    # 4-point fit-to-fill cadence modes
    sol_int = solve_three_point_and_four_point_edit(
        source_in=make_rational_time(0, FPS_24),
        source_out=make_rational_time(96, FPS_24),
        record_in=make_rational_time(0, FPS_24),
        record_out=make_rational_time(48, FPS_24),
    )
    assert sol_int.mode == EditSolveMode.FOUR_POINT_FIT_TO_FILL
    assert sol_int.playback_rate == Fraction(2, 1)
    assert sol_int.cadence_mode == CadenceMode.INTEGER_PULLDOWN

    sol_32 = solve_three_point_and_four_point_edit(
        source_in=make_rational_time(0, FPS_24),
        source_out=make_rational_time(24, FPS_24),
        record_in=make_rational_time(0, FPS_24),
        record_out=make_rational_time(30, FPS_24),
    )
    assert sol_32.playback_rate == Fraction(4, 5)
    assert sol_32.cadence_mode == CadenceMode.RATIONAL_FRAME_BLEND

    sol_flow = solve_three_point_and_four_point_edit(
        source_in=make_rational_time(0, FPS_24),
        source_out=make_rational_time(37, FPS_24),
        record_in=make_rational_time(0, FPS_24),
        record_out=make_rational_time(41, FPS_24),
    )
    assert sol_flow.cadence_mode == CadenceMode.OPTICAL_FLOW_REQUIRED
    assert sol_flow.to_dict()["cadence_mode"] == "OPTICAL_FLOW_REQUIRED"

    with pytest.raises(EditorialTrimError):
        solve_three_point_and_four_point_edit(
            source_in=make_rational_time(0, FPS_24),
            source_out=None,
            record_in=None,
            record_out=make_rational_time(24, FPS_24),
        )


def test_jl_split_edit_constant_power_crossfade_and_energy_conservation() -> None:
    c1, c2, _ = _make_three_contiguous_clips()
    samples_l = [0.5] * 16
    samples_r = [0.5] * 16

    # J-cut: audio cut precedes video cut by -12 frames (explicit rho=0.0 per D12)
    j_res = apply_jl_split_edit(
        left_clip=c1,
        right_clip=c2,
        audio_cut_offset=make_rational_time(-12, FPS_24),
        crossfade_duration=make_rational_time(8, FPS_24),
        left_rms_samples=samples_l,
        right_rms_samples=samples_r,
        rho=0.0,
    )
    assert j_res.split_kind == JLSplitKind.J_CUT
    assert j_res.audio_cut_time.seconds == Fraction(88, 24)
    assert j_res.constant_power_unity_max_error <= 1e-12
    assert j_res.mixed_acoustic_energy == pytest.approx(4.0, rel=1e-12)
    assert j_res.energy_conserved is True

    # L-cut: audio cut trails video cut by +12 frames
    l_res = apply_jl_split_edit(
        left_clip=c1,
        right_clip=c2,
        audio_cut_offset=make_rational_time(12, FPS_24),
        crossfade_duration=make_rational_time(8, FPS_24),
        left_rms_samples=samples_l,
        right_rms_samples=samples_r,
        correlation_coefficient=0.0,
    )
    assert l_res.split_kind == JLSplitKind.L_CUT
    assert l_res.audio_cut_time.seconds == Fraction(112, 24)
    assert l_res.to_dict()["split_kind"] == "L_CUT"

    # Aligned crossfade (offset == 0)
    aligned_res = apply_jl_split_edit(
        left_clip=c1,
        right_clip=c2,
        audio_cut_offset=make_rational_time(0, FPS_24),
        crossfade_duration=make_rational_time(8, FPS_24),
        left_rms_samples=samples_l,
        right_rms_samples=samples_r,
        rho=0.0,
    )
    assert aligned_res.split_kind == JLSplitKind.ALIGNED_CROSSFADE

    with pytest.raises(EditorialTrimError):
        apply_jl_split_edit(
            left_clip=c1,
            right_clip=c2,
            audio_cut_offset=make_rational_time(-80, FPS_24),
            crossfade_duration=make_rational_time(8, FPS_24),
            left_rms_samples=samples_l,
            right_rms_samples=samples_r,
            rho=0.0,
        )


def test_studio_l4_certification_http_api_auth_rbac_and_all_6_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "wave8-secret-token")
    get_settings.cache_clear()
    app = FastAPI()
    install_studio_web(app)

    from nexus_ai_agent.api.studio_l4_certification_api import (
        derive_studio_caller_id,
        issue_actor_binding_signature,
        resolve_actor_binding_secret,
        resolve_telemetry_secret,
        sign_certification_telemetry_payload,
    )

    ledger = L4CertificationLedgerStore(tmp_path / "api_ledger.sqlite3")
    ledger.upsert_actor("cert-alice", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
    ledger.upsert_actor("approver-frank", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
    ledger.upsert_actor("view-bob", role=ActorRole.VIEWER, status=ActorStatus.ACTIVE)
    ledger.upsert_actor("revoked-mallory", role=ActorRole.CERTIFIER, status=ActorStatus.REVOKED)
    app.state.l4_certification_ledger = ledger

    caller_id = derive_studio_caller_id("wave8-secret-token")
    actor_sec = resolve_actor_binding_secret(ledger)
    telem_sec = resolve_telemetry_secret(ledger)
    sig_alice = issue_actor_binding_signature(
        caller_id, "cert-alice", "CERTIFIER", secret=actor_sec
    )
    sig_frank = issue_actor_binding_signature(
        caller_id, "approver-frank", "APPROVER", secret=actor_sec
    )
    sig_bob = issue_actor_binding_signature(caller_id, "view-bob", "VIEWER", secret=actor_sec)
    sig_mallory = issue_actor_binding_signature(
        caller_id, "revoked-mallory", "CERTIFIER", secret=actor_sec
    )

    headers = {"Authorization": "Bearer wave8-secret-token"}
    client = TestClient(app)
    try:
        # 1. 401 BEFORE 422/400 when unauthenticated or wrong token
        r_unauth = client.post("/api/v1/studio/l4-certification/certify-operation", json=[])
        assert r_unauth.status_code == 401
        assert r_unauth.headers["Cache-Control"] == "no-store"

        # 2. 422 on non-object JSON body when authenticated
        r_422 = client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            headers=headers,
            json=[1, 2, 3],
        )
        assert r_422.status_code == 422

        # 3. 401 when actor_id is missing and caller principal is unprovisioned
        r_no_actor = client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            headers=headers,
            json={"operation_id": ""},
        )
        assert r_no_actor.status_code == 401

        # 3b. 403 on spoofed / unsigned actor_id or removed "studio-default-certifier"
        r_default_spoof = client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            headers=headers,
            json={
                "actor_id": "studio-default-certifier",
                "operation_id": "color.adjust_exposure",
                "canary_observations": 600,
                "canary_failures": 0,
                "baseline_latencies_ms": [20.0] * 35,
                "canary_latencies_ms": [20.1] * 35,
            },
        )
        assert r_default_spoof.status_code == 403

        r_unsigned_alice = client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            headers=headers,
            json={
                "actor_id": "cert-alice",
                "operation_id": "color.adjust_exposure",
                "canary_observations": 600,
                "canary_failures": 0,
                "baseline_latencies_ms": [20.0] * 35,
                "canary_latencies_ms": [20.1] * 35,
            },
        )
        assert r_unsigned_alice.status_code == 403

        # 4. Semantic validation (422 UNKNOWN_OPERATION) checked BEFORE the 403 role
        # check when the actor is bound. An unregistered operation can never
        # succeed, so it outranks the RBAC verdict; the point of this case is the
        # ordering, not the specific 4xx code.
        r_422_before_403 = client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            headers={**headers, "x-nexus-actor-signature": sig_bob},
            json={
                "actor_id": "view-bob",
                "operation_id": "unknown.DoesNotExist",
                "canary_observations": 100,
                "canary_failures": 0,
                "baseline_latencies_ms": [20.0] * 30,
                "canary_latencies_ms": [20.1] * 30,
            },
        )
        assert r_422_before_403.status_code == 422
        assert r_422_before_403.json()["error"] == "UNKNOWN_OPERATION"
        assert r_422_before_403.json()["operation_id"] == "unknown.DoesNotExist"

        # 5. 401 on REVOKED actor when bound via server HMAC signature
        r_revoked = client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            headers={**headers, "x-nexus-actor-signature": sig_mallory},
            json={
                "actor_id": "revoked-mallory",
                "operation_id": "color.adjust_exposure",
                "canary_observations": 600,
                "canary_failures": 0,
                "baseline_latencies_ms": [20.0] * 35,
                "canary_latencies_ms": [20.1] * 35,
            },
        )
        assert r_revoked.status_code == 401

        # 6. 403 on ACTIVE VIEWER actor (Law R31)
        r_403 = client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            headers={**headers, "x-nexus-actor-signature": sig_bob},
            json={
                "actor_id": "view-bob",
                "operation_id": "color.adjust_exposure",
                "operation_payload": {"clip_asset_id": "asset-1"},
                "canary_observations": 600,
                "canary_failures": 0,
                "baseline_latencies_ms": [20.0] * 35,
                "canary_latencies_ms": [20.1] * 35,
            },
        )
        assert r_403.status_code == 403

        # 6b. 403 when telemetry_signature is missing or forged on /certify-operation
        cert_body: dict[str, object] = {
            "actor_id": "cert-alice",
            "operation_id": "color.adjust_exposure",
            "operation_payload": {"clip_asset_id": "asset-1"},
            "trial_count": 3,
            "canary_observations": 600,
            "canary_failures": 0,
            "short_window_observations": 600,
            "long_window_observations": 3600,
            "baseline_latencies_ms": [20.0 + (i % 4) * 0.2 for i in range(35)],
            "canary_latencies_ms": [20.1 + (i % 4) * 0.2 for i in range(35)],
        }
        r_no_telem_sig = client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            headers={**headers, "x-nexus-actor-signature": sig_alice},
            json=cert_body,
        )
        assert r_no_telem_sig.status_code == 403

        # 6c. Dual-control POST /approve-operation (403 for VIEWER, 400 on self-approval, 200 for
        # APPROVER)
        assert (
            client.post(
                "/api/v1/studio/l4-certification/approve-operation",
                headers={**headers, "x-nexus-actor-signature": sig_bob},
                json={
                    "approver_id": "view-bob",
                    "operation_id": "color.adjust_exposure",
                    "operation_payload": {"clip_asset_id": "asset-1"},
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/studio/l4-certification/approve-operation",
                headers={**headers, "x-nexus-actor-signature": sig_alice},
                json={
                    "approver_id": "cert-alice",
                    "certifier_actor_id": "cert-alice",
                    "operation_id": "color.adjust_exposure",
                    "operation_payload": {"clip_asset_id": "asset-1"},
                },
            ).status_code
            == 400
        )
        r_approve = client.post(
            "/api/v1/studio/l4-certification/approve-operation",
            headers={**headers, "x-nexus-actor-signature": sig_frank},
            json={
                "approver_id": "approver-frank",
                "operation_id": "color.adjust_exposure",
                "operation_payload": {"clip_asset_id": "asset-1"},
            },
        )
        assert r_approve.status_code == 200
        assert r_approve.json()["approver_id"] == "approver-frank"

        # 7. 200 full certification with CERTIFIER role + signed telemetry + dual-control G3
        telem_sig = sign_certification_telemetry_payload(cert_body, secret=telem_sec)
        r_cert = client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            headers={
                **headers,
                "x-nexus-actor-signature": sig_alice,
                "x-nexus-telemetry-signature": telem_sig,
            },
            json=cert_body,
        )
        assert r_cert.status_code == 200
        cert_data = r_cert.json()
        assert cert_data["bundle"]["certified"] is True
        assert cert_data["bundle"]["approver_id"] == "approver-frank"
        assert cert_data["bundle"]["live_multi_region_cluster_verified"] is False

        # 7b. GET /bundles/{certification_id} verifies keyring & hash chain (and 404 on unknown)
        cert_id = cert_data["bundle"]["certification_id"]
        r_bundle = client.get(
            f"/api/v1/studio/l4-certification/bundles/{cert_id}",
            headers=headers,
        )
        assert r_bundle.status_code == 200
        assert r_bundle.json()["signature_verified"] is True
        assert r_bundle.json()["hash_chain_verified"] is True
        assert (
            client.get(
                "/api/v1/studio/l4-certification/bundles/missing-cert-id",
                headers=headers,
            ).status_code
            == 404
        )

        # 7c. configured_projects() allowlist enforcement (403 on disallowed project_id)
        monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-allowed")
        assert (
            client.get(
                "/api/v1/studio/l4-certification/surface-contracts?project_id=proj-denied",
                headers=headers,
            ).status_code
            == 403
        )
        assert (
            client.get(
                "/api/v1/studio/l4-certification/surface-contracts?project_id=proj-allowed",
                headers=headers,
            ).status_code
            == 200
        )
        monkeypatch.delenv("NEXUS_STUDIO_PROJECT_IDS", raising=False)

        # 8. GET /surface-contracts shows updated L4 promotion!
        r_contracts = client.get(
            "/api/v1/studio/l4-certification/surface-contracts", headers=headers
        )
        assert r_contracts.status_code == 200
        assert r_contracts.json()["total_runtime_operations"] >= 94
        assert r_contracts.json()["maturity_tier_summary"]["L4_CANARY_REPLAY_CERTIFIED"] >= 1

        # 9. POST /replay-verify (valid Pydantic payload -> PROVEN_DETERMINISTIC; missing required
        # -> EXECUTION_FAILURE)
        r_replay = client.post(
            "/api/v1/studio/l4-certification/replay-verify",
            headers=headers,
            json={
                "operation_id": "color.adjust_exposure",
                "operation_payload": {"clip_asset_id": "asset-1"},
                "trial_count": 3,
            },
        )
        assert r_replay.status_code == 200
        assert r_replay.json()["verdict"] == "PROVEN_DETERMINISTIC"
        assert r_replay.json()["real_runtime_handler_invoked"] is True

        r_replay_missing = client.post(
            "/api/v1/studio/l4-certification/replay-verify",
            headers=headers,
            json={"operation_id": "color.adjust_exposure", "trial_count": 3},
        )
        assert r_replay_missing.status_code == 200
        assert r_replay_missing.json()["verdict"] == "EXECUTION_FAILURE"

        # 10. POST /canary-evaluate (producer-signed body — W6 makes the
        # telemetry signature mandatory on the decision route too, so an
        # unsigned body is a 403 rather than a promotable verdict)
        canary_body = {
            "operation_id": "color.adjust_exposure",
            "canary_observations": 600,
            "canary_failures": 0,
            "short_window_observations": 600,
            "long_window_observations": 3600,
            "baseline_latencies_ms": [19.5 + (i % 5) * 0.3 for i in range(35)],
            "canary_latencies_ms": [19.6 + (i % 5) * 0.3 for i in range(35)],
        }
        canary_body["telemetry_signature"] = sign_certification_telemetry_payload(
            canary_body, secret=telem_sec
        )
        r_canary = client.post(
            "/api/v1/studio/l4-certification/canary-evaluate",
            headers=headers,
            json=canary_body,
        )
        assert r_canary.status_code == 200
        assert r_canary.json()["overall_decision"] == "PROMOTE_CANARY"

        # 11. POST /editorial/allen-closure (exact Q succeeds; float rejected with 400!)
        r_allen_float = client.post(
            "/api/v1/studio/l4-certification/editorial/allen-closure",
            headers=headers,
            json={
                "nodes": ["A"],
                "clips": [{"clip_id": "A", "start": 0.5, "end": 1.5}],
            },
        )
        assert r_allen_float.status_code == 400

        r_allen = client.post(
            "/api/v1/studio/l4-certification/editorial/allen-closure",
            headers=headers,
            json={
                "nodes": ["A", "B", "C"],
                "constraints": [
                    {"from": "A", "to": "B", "relations": ["MEETS"]},
                    {"from": "B", "to": "C", "relations": ["MEETS"]},
                ],
                "clips": [
                    {"clip_id": "A", "start": "0/24", "end": "100/24"},
                    {"clip_id": "B", "start": "100/24", "end": "200/24"},
                    {
                        "clip_id": "C",
                        "start": {"numerator": 200, "denominator": 24},
                        "end": "300/24",
                    },
                ],
            },
        )
        assert r_allen.status_code == 200
        assert r_allen.json()["closure"]["is_consistent"] is True
        assert r_allen.json()["topology"]["span_conserved"] is True

        # 12. POST /editorial/trim across ripple, roll, slip, slide, three_four_point & jl_split
        clip_dicts = [
            {
                "clip_id": "c1",
                "timeline_in": {"ticks": 0, "time_base": "1/24"},
                "timeline_out": {"ticks": 100, "time_base": "1/24"},
                "source_in": {"ticks": 50, "time_base": "1/24"},
                "source_out": {"ticks": 150, "time_base": "1/24"},
                "source_min_bound": 0,
                "source_max_bound": {"ticks": 300, "time_base": "1/24"},
            },
            {
                "clip_id": "c2",
                "timeline_in": {"ticks": 100, "time_base": "1/24"},
                "timeline_out": {"ticks": 200, "time_base": "1/24"},
                "source_in": {"ticks": 50, "time_base": "1/24"},
                "source_out": {"ticks": 150, "time_base": "1/24"},
                "source_min_bound": 0,
                "source_max_bound": {"ticks": 300, "time_base": "1/24"},
            },
            {
                "clip_id": "c3",
                "timeline_in": {"ticks": 200, "time_base": "1/24"},
                "timeline_out": {"ticks": 300, "time_base": "1/24"},
                "source_in": {"ticks": 50, "time_base": "1/24"},
                "source_out": {"ticks": 150, "time_base": "1/24"},
                "source_min_bound": 0,
                "source_max_bound": {"ticks": 300, "time_base": "1/24"},
            },
        ]
        for op_payload in (
            {
                "operator": "ripple",
                "clips": clip_dicts,
                "target_clip_id": "c2",
                "edge": "OUT",
                "delta": {"ticks": 10, "time_base": "1/24"},
            },
            {
                "operator": "roll",
                "clips": clip_dicts,
                "left_clip_id": "c1",
                "right_clip_id": "c2",
                "delta": {"ticks": 12, "time_base": "1/24"},
            },
            {
                "operator": "slip",
                "clips": clip_dicts,
                "target_clip_id": "c2",
                "source_delta": {"ticks": -10, "time_base": "1/24"},
            },
            {
                "operator": "slide",
                "clips": clip_dicts,
                "prev_clip_id": "c1",
                "target_clip_id": "c2",
                "next_clip_id": "c3",
                "timeline_delta": {"ticks": 15, "time_base": "1/24"},
            },
            {
                "operator": "three_four_point",
                "source_in": "0/24",
                "source_out": "48/24",
                "record_in": "100/24",
            },
            {
                "operator": "jl_split",
                "left_clip": clip_dicts[0],
                "right_clip": clip_dicts[1],
                "audio_cut_offset": {"ticks": -8, "time_base": "1/24"},
                "crossfade_duration": {"ticks": 6, "time_base": "1/24"},
                "left_rms_samples": [0.5] * 8,
                "right_rms_samples": [0.5] * 8,
                "rho": 0.0,
            },
        ):
            r_op = client.post(
                "/api/v1/studio/l4-certification/editorial/trim",
                headers=headers,
                json=op_payload,
            )
            assert r_op.status_code == 200
    finally:
        ledger.close()


def test_trim_and_api_validation_error_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_ai_agent.api.studio_l4_certification_api import (
        ENV_L4_CERT_LEDGER_DB,
        install_l4_certification_routes,
    )

    clips = _make_three_contiguous_clips()
    c1, c2, _ = clips

    # Additional EditorialClip & trim validation guards
    with pytest.raises(ValueError):
        EditorialClip(
            clip_id="",
            asset_id="a",
            timeline_in=c1.timeline_in,
            timeline_out=c1.timeline_out,
            source_in=c1.source_in,
            source_out=c1.source_out,
            source_min_bound=c1.source_min_bound,
            source_max_bound=c1.source_max_bound,
        )
    with pytest.raises(ValueError):
        EditorialClip(
            clip_id="ok",
            asset_id=" ",
            timeline_in=c1.timeline_in,
            timeline_out=c1.timeline_out,
            source_in=c1.source_in,
            source_out=c1.source_out,
            source_min_bound=c1.source_min_bound,
            source_max_bound=c1.source_max_bound,
        )
    with pytest.raises(EditorialTrimError):
        EditorialClip(
            clip_id="neg_rate",
            asset_id="a",
            timeline_in=c1.timeline_in,
            timeline_out=c1.timeline_out,
            source_in=c1.source_in,
            source_out=c1.source_out,
            source_min_bound=c1.source_min_bound,
            source_max_bound=c1.source_max_bound,
            playback_rate=Fraction(-1, 1),
        )
    with pytest.raises(EditorialTrimError):
        EditorialClip(
            clip_id="bad_t",
            asset_id="a",
            timeline_in=c1.timeline_out,
            timeline_out=c1.timeline_in,
            source_in=c1.source_in,
            source_out=c1.source_out,
            source_min_bound=c1.source_min_bound,
            source_max_bound=c1.source_max_bound,
        )
    with pytest.raises(EditorialTrimError):
        EditorialClip(
            clip_id="bad_s",
            asset_id="a",
            timeline_in=c1.timeline_in,
            timeline_out=c1.timeline_out,
            source_in=c1.source_out,
            source_out=c1.source_in,
            source_min_bound=c1.source_min_bound,
            source_max_bound=c1.source_max_bound,
        )
    with pytest.raises(EditorialTrimError):
        apply_jl_split_edit(
            left_clip=EditorialClip(
                clip_id="tight_l",
                asset_id="a1",
                timeline_in=make_rational_time(0, FPS_24),
                timeline_out=make_rational_time(100, FPS_24),
                source_in=make_rational_time(0, FPS_24),
                source_out=make_rational_time(100, FPS_24),
                source_min_bound=make_rational_time(0, FPS_24),
                source_max_bound=make_rational_time(102, FPS_24),
            ),
            right_clip=c2,
            audio_cut_offset=make_rational_time(10, FPS_24),
            crossfade_duration=make_rational_time(8, FPS_24),
            left_rms_samples=[0.5, 0.5],
            right_rms_samples=[0.5, 0.5],
            rho=0.0,
        )
    from nexus_ai_agent.creative.editorial_interval_algebra.nonlinear_trim_calculus import (
        ThreeFourPointEditSolution,
        TrimOperationResult,
    )

    with pytest.raises(ValueError):
        TrimOperationResult(
            "",
            (c1,),
            c1.timeline_duration,
            c1.timeline_duration,
            make_rational_time(0, FPS_24),
            (),
            "a" * 64,
        )
    with pytest.raises(TypeError):
        TrimOperationResult(
            "op",
            ("bad",),  # type: ignore[arg-type]
            c1.timeline_duration,
            c1.timeline_duration,
            make_rational_time(0, FPS_24),
            (),
            "a" * 64,
        )
    for bad_sol in ({"mode": "BAD"}, {"playback_rate": Fraction(0, 1)}, {"cadence_mode": "BAD"}):
        skw = {
            "mode": EditSolveMode.THREE_POINT_EDIT,
            "source_in": c1.source_in,
            "source_out": c1.source_out,
            "record_in": c1.timeline_in,
            "record_out": c1.timeline_out,
            "playback_rate": Fraction(1, 1),
            "cadence_mode": CadenceMode.EXACT_UNITY,
            "receipt_sha256": "a" * 64,
        }
        skw.update(bad_sol)
        with pytest.raises((EditorialTrimError, TypeError)):
            ThreeFourPointEditSolution(**skw)  # type: ignore[arg-type]
    with pytest.raises(EditorialTrimError):
        ripple_trim([], "c1", TrimEdge.OUT, make_rational_time(1, FPS_24))
    with pytest.raises(TypeError):
        ripple_trim(["bad"], "c1", TrimEdge.OUT, make_rational_time(1, FPS_24))  # type: ignore[list-item]
    with pytest.raises(EditorialTrimError):
        ripple_trim([c1, c1], "c1", TrimEdge.OUT, make_rational_time(1, FPS_24))
    with pytest.raises(EditorialTrimError):
        roll_trim(clips, "c1", "c1", make_rational_time(1, FPS_24))
    with pytest.raises(EditorialTrimError):
        roll_trim(clips, "c1", "unknown", make_rational_time(1, FPS_24))
    with pytest.raises(EditorialTrimError):
        slip_trim(clips, "unknown", make_rational_time(1, FPS_24))
    with pytest.raises(EditorialTrimError):
        slide_trim(clips, "c1", "c1", "c2", make_rational_time(1, FPS_24))
    with pytest.raises(EditorialTrimError):
        slide_trim(clips, "c1", "c2", "unknown", make_rational_time(1, FPS_24))
    with pytest.raises(EditorialTrimError):
        solve_three_point_and_four_point_edit(
            source_in=make_rational_time(0, FPS_24),
            source_out=make_rational_time(10, FPS_24),
            record_in=make_rational_time(0, FPS_24),
            playback_rate=Fraction(0, 1),
        )
    with pytest.raises(EditorialTrimError):
        solve_three_point_and_four_point_edit(
            source_in=make_rational_time(10, FPS_24),
            source_out=make_rational_time(5, FPS_24),
            record_in=make_rational_time(0, FPS_24),
            record_out=make_rational_time(10, FPS_24),
        )
    with pytest.raises(EditorialTrimError):
        solve_three_point_and_four_point_edit(
            source_in=make_rational_time(0, FPS_24),
            source_out=make_rational_time(10, FPS_24),
            record_in=make_rational_time(10, FPS_24),
            record_out=make_rational_time(5, FPS_24),
        )
    with pytest.raises(EditorialTrimError):
        apply_jl_split_edit(
            left_clip=c1,
            right_clip=c2,
            audio_cut_offset=make_rational_time(0, FPS_24),
            crossfade_duration=make_rational_time(0, FPS_24),
            left_rms_samples=[0.5, 0.5],
            right_rms_samples=[0.5, 0.5],
            rho=0.0,
        )
    with pytest.raises(EditorialTrimError):
        apply_jl_split_edit(
            left_clip=c1,
            right_clip=c2,
            audio_cut_offset=make_rational_time(0, FPS_24),
            crossfade_duration=make_rational_time(4, FPS_24),
            left_rms_samples=[0.5],
            right_rms_samples=[0.5, 0.5],
            rho=0.0,
        )
    with pytest.raises(TypeError):
        apply_jl_split_edit(
            left_clip="bad",  # type: ignore[arg-type]
            right_clip=c2,
            audio_cut_offset=make_rational_time(0, FPS_24),
            crossfade_duration=make_rational_time(4, FPS_24),
            left_rms_samples=[0.5, 0.5],
            right_rms_samples=[0.5, 0.5],
            rho=0.0,
        )
    with pytest.raises(EditorialTrimError):
        apply_jl_split_edit(
            left_clip=c1,
            right_clip=clips[2],
            audio_cut_offset=make_rational_time(0, FPS_24),
            crossfade_duration=make_rational_time(4, FPS_24),
            left_rms_samples=[0.5, 0.5],
            right_rms_samples=[0.5, 0.5],
            rho=0.0,
        )
    for bad_l, bad_r, exc_cls in (
        ([True, 0.5], [0.5, 0.5], TypeError),
        ([0.5, 0.5], [False, 0.5], TypeError),
        ([-0.1, 0.5], [0.5, 0.5], ValueError),
        ([0.5, 0.5], [float("nan"), 0.5], ValueError),
    ):
        with pytest.raises(exc_cls):
            apply_jl_split_edit(
                left_clip=c1,
                right_clip=c2,
                audio_cut_offset=make_rational_time(0, FPS_24),
                crossfade_duration=make_rational_time(4, FPS_24),
                left_rms_samples=bad_l,
                right_rms_samples=bad_r,
                rho=0.0,
            )
    with pytest.raises(EditorialTrimError):
        apply_jl_split_edit(
            left_clip=c1,
            right_clip=c2,
            audio_cut_offset=make_rational_time(-99, FPS_24),
            crossfade_duration=make_rational_time(10, FPS_24),
            left_rms_samples=[0.5, 0.5],
            right_rms_samples=[0.5, 0.5],
            rho=0.0,
        )
    with pytest.raises(EditorialTrimError):
        apply_jl_split_edit(
            left_clip=c1,
            right_clip=c2,
            audio_cut_offset=make_rational_time(99, FPS_24),
            crossfade_duration=make_rational_time(10, FPS_24),
            left_rms_samples=[0.5, 0.5],
            right_rms_samples=[0.5, 0.5],
            rho=0.0,
        )
    # 3-point inverted interval guards + slide non-adjacent target->next guard
    with pytest.raises(EditorialTrimError):
        slide_trim(
            [
                c1,
                c2,
                EditorialClip(
                    clip_id="c3_gap",
                    asset_id="a3",
                    timeline_in=make_rational_time(250, FPS_24),
                    timeline_out=make_rational_time(300, FPS_24),
                    source_in=make_rational_time(50, FPS_24),
                    source_out=make_rational_time(100, FPS_24),
                    source_min_bound=make_rational_time(0, FPS_24),
                    source_max_bound=make_rational_time(200, FPS_24),
                ),
            ],
            "c1",
            "c2",
            "c3_gap",
            make_rational_time(2, FPS_24),
        )
    for bad_3pt in (
        {
            "source_in": make_rational_time(20, FPS_24),
            "source_out": make_rational_time(10, FPS_24),
            "record_in": make_rational_time(0, FPS_24),
        },
        {
            "source_in": make_rational_time(20, FPS_24),
            "source_out": make_rational_time(10, FPS_24),
            "record_out": make_rational_time(50, FPS_24),
        },
        {
            "source_in": make_rational_time(0, FPS_24),
            "record_in": make_rational_time(20, FPS_24),
            "record_out": make_rational_time(10, FPS_24),
        },
        {
            "source_out": make_rational_time(50, FPS_24),
            "record_in": make_rational_time(20, FPS_24),
            "record_out": make_rational_time(10, FPS_24),
        },
    ):
        with pytest.raises(EditorialTrimError):
            solve_three_point_and_four_point_edit(
                source_in=bad_3pt.get("source_in"),
                source_out=bad_3pt.get("source_out"),
                record_in=bad_3pt.get("record_in"),
                record_out=bad_3pt.get("record_out"),
            )

    # Temp fallback ledger (when ENV_L4_CERT_LEDGER_DB is unset):
    # "studio-default-certifier" is NEVER auto-seeded and must fail closed with 403!
    from nexus_ai_agent.api.studio_l4_certification_api import (
        derive_studio_caller_id,
        reset_ledger_cache,
        resolve_telemetry_secret,
        sign_certification_telemetry_payload,
    )

    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "wave8-secret-token")
    get_settings.cache_clear()
    monkeypatch.delenv(ENV_L4_CERT_LEDGER_DB, raising=False)
    fallback_app = FastAPI()
    install_l4_certification_routes(fallback_app)
    fb_client = TestClient(fallback_app)
    fb_headers = {"Authorization": "Bearer wave8-secret-token"}
    assert (
        fb_client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            headers=fb_headers,
            json={
                "actor_id": "studio-default-certifier",
                "operation_id": "timeline.mark",
                "operation_payload": {},
                "canary_observations": 20,
                "canary_failures": 0,
                "baseline_latencies_ms": [10.0],
                "canary_latencies_ms": [10.0],
            },
        ).status_code
        == 503
    )

    # Standalone router mount + env-backed persistent ledger + restart recovery + 400 guards
    reset_ledger_cache()
    env_db = tmp_path / "env_ledger.sqlite3"
    caller_principal = derive_studio_caller_id("wave8-secret-token")
    with L4CertificationLedgerStore(env_db) as seed_store:
        seed_store.upsert_actor(
            caller_principal, role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE
        )
        seed_store.upsert_actor("env-approver", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        seed_store.record_approval("media.play", {}, "env-approver")
        env_telem_sec = resolve_telemetry_secret(seed_store)

    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "wave8-secret-token")
    get_settings.cache_clear()
    monkeypatch.setenv(ENV_L4_CERT_LEDGER_DB, str(env_db))
    standalone_app = FastAPI()
    install_l4_certification_routes(standalone_app)
    client = TestClient(standalone_app)
    headers = {"Authorization": "Bearer wave8-secret-token"}

    # GET /surface-contracts without injected ledger
    assert (
        client.get("/api/v1/studio/l4-certification/surface-contracts", headers=headers).status_code
        == 200
    )

    # Unprovisioned "studio-default-certifier" is rejected with 403 even on env ledger
    assert (
        client.post(
            "/api/v1/studio/l4-certification/certify-operation",
            headers=headers,
            json={
                "actor_id": "studio-default-certifier",
                "operation_id": "media.play",
                "canary_observations": 600,
                "canary_failures": 0,
                "short_window_observations": 600,
                "long_window_observations": 3600,
                "baseline_latencies_ms": [15.0 + (i % 4) * 0.2 for i in range(30)],
                "canary_latencies_ms": [15.1 + (i % 4) * 0.2 for i in range(30)],
            },
        ).status_code
        == 403
    )

    # Provisioned server-derived caller principal certifies media.play cleanly (200)
    env_cert_payload: dict[str, object] = {
        "operation_id": "media.play",
        "canary_observations": 600,
        "canary_failures": 0,
        "short_window_observations": 600,
        "long_window_observations": 3600,
        "baseline_latencies_ms": [15.0 + (i % 4) * 0.2 for i in range(30)],
        "canary_latencies_ms": [15.1 + (i % 4) * 0.2 for i in range(30)],
    }
    env_telem_sig = sign_certification_telemetry_payload(env_cert_payload, secret=env_telem_sec)
    r_env_cert = client.post(
        "/api/v1/studio/l4-certification/certify-operation",
        headers={**headers, "x-nexus-telemetry-signature": env_telem_sig},
        json=env_cert_payload,
    )
    assert r_env_cert.status_code == 200
    assert r_env_cert.json()["bundle"]["certified"] is True

    # Simulate process restart: clear ledger cache and verify fresh app reconstructs L4 state!
    reset_ledger_cache()
    restarted_app = FastAPI()
    install_l4_certification_routes(restarted_app)
    restarted_client = TestClient(restarted_app)
    r_restarted_contracts = restarted_client.get(
        "/api/v1/studio/l4-certification/surface-contracts",
        headers=headers,
    )
    assert r_restarted_contracts.status_code == 200
    assert "media.play" in r_restarted_contracts.json()["certified_l4_operations"]

    # Exercise API 400 validation guards across all endpoints (including 10**400 OverflowError!)
    for url, bad_body in (
        ("/replay-verify", {"operation_id": "", "trial_count": 3}),
        ("/replay-verify", {"operation_id": "media.play", "trial_count": 0}),
        (
            "/editorial/trim",
            {
                "operator": "three_four_point",
                "source_in": "0/1",
                "source_out": "10/1",
                "record_in": "0/1",
                "playback_rate": 1.5,
            },
        ),
        ("/replay-verify", {"operation_id": "media.play", "trial_count": True}),
        ("/replay-verify", {"operation_id": "media.play", "operation_payload": []}),
        (
            "/canary-evaluate",
            {"operation_id": "media.play", "canary_observations": 5, "canary_failures": 6},
        ),
        (
            "/canary-evaluate",
            {
                "operation_id": "media.play",
                "canary_observations": 10,
                "canary_failures": 0,
                "baseline_latencies_ms": [10**400],
                "canary_latencies_ms": [1.0],
            },
        ),
        (
            "/canary-evaluate",
            {
                "operation_id": "media.play",
                "canary_observations": 10,
                "canary_failures": 0,
                "baseline_latencies_ms": [-1.0],
                "canary_latencies_ms": [1.0],
            },
        ),
        (
            "/canary-evaluate",
            {
                "operation_id": "media.play",
                "canary_observations": 10,
                "canary_failures": 0,
                "baseline_latencies_ms": [],
                "canary_latencies_ms": [1.0],
            },
        ),
        (
            "/canary-evaluate",
            {
                "operation_id": "media.play",
                "canary_observations": 10,
                "canary_failures": 0,
                "baseline_latencies_ms": ["bad"],
                "canary_latencies_ms": [1.0],
            },
        ),
        (
            "/canary-evaluate",
            {
                "operation_id": "media.play",
                "canary_observations": 10,
                "canary_failures": 0,
                "baseline_latencies_ms": [10.0],
                "canary_latencies_ms": [10.0],
                "p0": 0.5,
                "p1": 0.1,
            },
        ),
        (
            "/certify-operation",
            {
                "actor_id": caller_principal,
                "operation_id": "media.play",
                "trial_count": 99,
                "canary_observations": 10,
                "canary_failures": 0,
                "baseline_latencies_ms": [10.0],
                "canary_latencies_ms": [10.0],
            },
        ),
        (
            "/certify-operation",
            {
                "actor_id": caller_principal,
                "operation_id": "media.play",
                "canary_observations": 10,
                "canary_failures": 12,
                "baseline_latencies_ms": [10.0],
                "canary_latencies_ms": [10.0],
            },
        ),
        (
            "/certify-operation",
            {
                "actor_id": caller_principal,
                "operation_id": "media.play",
                "canary_observations": 10,
                "canary_failures": 0,
                "baseline_latencies_ms": [10.0],
                "canary_latencies_ms": [10.0],
                "operation_payload": [],
            },
        ),
        (
            "/certify-operation",
            {
                "actor_id": caller_principal,
                "operation_id": "media.play",
                "canary_observations": 10,
                "canary_failures": 0,
                "baseline_latencies_ms": [10.0],
                "canary_latencies_ms": [10.0],
                "run_golden_workflow": "yes",
            },
        ),
        (
            "/certify-operation",
            {
                "actor_id": caller_principal,
                "operation_id": "media.play",
                "canary_observations": 10,
                "canary_failures": 0,
                "baseline_latencies_ms": [10.0],
                "canary_latencies_ms": [10.0],
                "idempotency_key": "  ",
            },
        ),
        ("/editorial/allen-closure", {"nodes": "not-a-list"}),
        ("/editorial/allen-closure", {"nodes": ["A"], "constraints": "not-a-list"}),
        ("/editorial/allen-closure", {"nodes": ["A"], "constraints": ["bad"]}),
        (
            "/editorial/allen-closure",
            {"nodes": ["A", "B"], "constraints": [{"from": "A", "to": "B", "relations": "MEETS"}]},
        ),
        (
            "/editorial/allen-closure",
            {
                "nodes": ["A", "B"],
                "constraints": [{"from": "A", "to": "B", "relations": ["BOGUS"]}],
            },
        ),
        ("/editorial/allen-closure", {"nodes": ["A"], "clips": "bad"}),
        ("/editorial/allen-closure", {"nodes": ["A"], "clips": ["bad"]}),
        (
            "/editorial/allen-closure",
            {"nodes": ["A"], "clips": [{"clip_id": "A", "start": "1.5", "end": "2"}]},
        ),
        (
            "/editorial/allen-closure",
            {"nodes": ["A"], "clips": [{"clip_id": "A", "start": "1/0", "end": "2/1"}]},
        ),
        (
            "/editorial/allen-closure",
            {
                "nodes": ["A"],
                "clips": [
                    {"clip_id": "A", "start": {"numerator": 1, "denominator": 0}, "end": "2/1"}
                ],
            },
        ),
        (
            "/editorial/allen-closure",
            {"nodes": ["A"], "clips": [{"clip_id": "A", "start": [], "end": "2/1"}]},
        ),
        (
            "/editorial/allen-closure",
            {
                "nodes": ["A"],
                "clips": [
                    {"clip_id": "A", "start": {"ticks": 1, "time_base": "0/1"}, "end": "2/1"}
                ],
            },
        ),
        (
            "/editorial/allen-closure",
            {"nodes": ["A"], "clips": [{"clip_id": "A", "start": "5/1", "end": "2/1"}]},
        ),
        ("/editorial/trim", {"operator": "unknown_op", "clips": []}),
        ("/editorial/trim", {"operator": "ripple", "clips": "bad"}),
        ("/editorial/trim", {"operator": "ripple", "clips": ["bad"]}),
        (
            "/editorial/trim",
            {
                "operator": "ripple",
                "clips": [
                    {
                        "clip_id": "c1",
                        "timeline_in": "10/1",
                        "timeline_out": "5/1",
                        "source_in": "0/1",
                        "source_out": "5/1",
                        "source_max_bound": "10/1",
                    }
                ],
                "target_clip_id": "c1",
                "edge": "OUT",
                "delta": "1/1",
            },
        ),
        (
            "/editorial/trim",
            {
                "operator": "ripple",
                "clips": [
                    {
                        "clip_id": "c1",
                        "timeline_in": "0/1",
                        "timeline_out": "5/1",
                        "source_in": "0/1",
                        "source_out": "5/1",
                        "source_max_bound": "10/1",
                    }
                ],
                "target_clip_id": "c1",
                "edge": "BAD_EDGE",
                "delta": "1/1",
            },
        ),
        (
            "/editorial/trim",
            {
                "operator": "ripple",
                "clips": [
                    {
                        "clip_id": "c1",
                        "timeline_in": "0/1",
                        "timeline_out": "5/1",
                        "source_in": "0/1",
                        "source_out": "5/1",
                        "source_max_bound": "6/1",
                    }
                ],
                "target_clip_id": "c1",
                "edge": "OUT",
                "delta": "10/1",
            },
        ),
    ):
        resp = client.post(
            f"/api/v1/studio/l4-certification{url}",
            headers=headers,
            json=bad_body,
        )
        assert resp.status_code == 400, f"Expected 400 on {url} {bad_body}, got {resp.status_code}"


def test_static_ast_reachability_from_studio_web_and_app_to_wave8_and_l4_modules() -> None:
    """Verify AST import graph connects api/app.py -> api/studio_web.py -> Wave 8 + L4."""
    src_root = REPO_ROOT / "src"

    def _module_path(mod_name: str) -> Path | None:
        rel = Path(*mod_name.split("."))
        py = src_root / f"{rel}.py"
        if py.is_file():
            return py
        init = src_root / rel / "__init__.py"
        if init.is_file():
            return init
        return None

    def _direct_imports(py_file: Path) -> set[str]:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith("nexus_ai_agent"):
                        found.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                if node.module.startswith("nexus_ai_agent"):
                    found.add(node.module)
                    for alias in node.names:
                        cand = f"{node.module}.{alias.name}"
                        if _module_path(cand) is not None:
                            found.add(cand)
        return found

    visited: set[str] = set()
    frontier = ["nexus_ai_agent.api.app"]
    while frontier:
        curr = frontier.pop()
        if curr in visited:
            continue
        visited.add(curr)
        p = _module_path(curr)
        if p is None:
            continue
        for nxt in _direct_imports(p):
            if nxt not in visited:
                frontier.append(nxt)

    required_targets = {
        "nexus_ai_agent.api.studio_web",
        "nexus_ai_agent.api.studio_l4_certification_api",
        "nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle",
        "nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate",
        "nexus_ai_agent.verification.l4_canary_and_replay.universal_operation_surface_contract",
        "nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator",
        "nexus_ai_agent.nagar.l4_proof_engine",
        "nexus_ai_agent.nagar.l4_golden_certification",
        "nexus_ai_agent.creative.editorial_interval_algebra.allen_interval_algebra",
        "nexus_ai_agent.creative.editorial_interval_algebra.nonlinear_trim_calculus",
    }
    missing = required_targets - visited
    assert not missing, f"Unreachable modules from api.app: {sorted(missing)}"


def test_studio_l4_certification_api_recovers_from_prepopulated_unset_settings_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Prove API tests survive when get_settings() was previously cached with unset token."""
    monkeypatch.delenv("NEXUS_DASHBOARD_TOKEN", raising=False)
    get_settings.cache_clear()
    cached_unset = get_settings()
    assert not cached_unset.api_dashboard_token

    app = FastAPI()
    install_studio_web(app)
    ledger = L4CertificationLedgerStore(tmp_path / "cache_test_ledger.sqlite3")
    ledger.upsert_actor("cert-alice", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
    ledger.upsert_actor("view-bob", role=ActorRole.VIEWER, status=ActorStatus.ACTIVE)
    app.state.l4_certification_ledger = ledger

    client = TestClient(app)
    try:
        # With unset token cached in get_settings(), studio auth fails closed with 503
        r_503 = client.get("/api/v1/studio/l4-certification/surface-contracts")
        assert r_503.status_code == 503

        # Now configure NEXUS_DASHBOARD_TOKEN and clear @lru_cache in the same process
        from nexus_ai_agent.api.studio_l4_certification_api import (
            derive_studio_caller_id,
            issue_actor_binding_signature,
            resolve_actor_binding_secret,
        )

        monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "wave8-secret-token")
        get_settings.cache_clear()
        headers = {"Authorization": "Bearer wave8-secret-token"}
        caller_id = derive_studio_caller_id("wave8-secret-token")
        alice_sig = issue_actor_binding_signature(
            caller_id,
            "cert-alice",
            "CERTIFIER",
            secret=resolve_actor_binding_secret(ledger),
        )

        assert client.get("/api/v1/studio/l4-certification/surface-contracts").status_code == 401
        assert (
            client.post(
                "/api/v1/studio/l4-certification/canary-evaluate",
                headers=headers,
                json=[1, 2],
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/api/v1/studio/l4-certification/certify-operation",
                headers=headers,
                json={
                    "actor_id": "view-bob",
                    "operation_id": "media.play",
                    "canary_observations": 200,
                    "canary_failures": 0,
                    "baseline_latencies_ms": [20.0] * 30,
                    "canary_latencies_ms": [20.1] * 30,
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/studio/l4-certification/certify-operation",
                headers={**headers, "x-nexus-actor-signature": alice_sig},
                json={"actor_id": "cert-alice"},
            ).status_code
            == 400
        )
        assert (
            client.get(
                "/api/v1/studio/l4-certification/surface-contracts",
                headers=headers,
            ).status_code
            == 200
        )
    finally:
        ledger.close()


def test_jl_split_cross_correlation_power_law_in_phase_uncorrelated_and_antiphase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wave 5.3 / 6.7: Verify P_mix(theta, rho) across rho in {+1.0, 0.0, -1.0} & Pearson r."""
    import math

    from nexus_ai_agent.creative.editorial_interval_algebra.nonlinear_trim_calculus import (
        compute_crossfade_mixed_power,
        estimate_pearson_correlation,
    )

    c1, c2, _ = _make_three_contiguous_clips()

    # Exact midpoint theta = pi/4 with P_L = P_R = 1.0:
    # rho = +1.0 -> 2.0 (+3 dB), rho = 0.0 -> 1.0 (energy conserved), rho = -1.0 -> 0.0 (null)
    assert compute_crossfade_mixed_power(math.pi / 4.0, 1.0, 1.0, 1.0) == pytest.approx(2.0)
    assert compute_crossfade_mixed_power(math.pi / 4.0, 1.0, 1.0, 0.0) == pytest.approx(1.0)
    assert compute_crossfade_mixed_power(math.pi / 4.0, 1.0, 1.0, -1.0) == pytest.approx(0.0)

    with pytest.raises((EditorialTrimError, ValueError)):
        compute_crossfade_mixed_power(math.pi / 4.0, 1.0, 1.0, 1.5)
    with pytest.raises((EditorialTrimError, ValueError)):
        compute_crossfade_mixed_power(math.pi / 4.0, -1.0, 1.0, 0.0)

    # Missing rho / correlation_coefficient / waveforms fails closed (D12);
    # explicit rho = 0.0 conserves energy without silent defaulting
    with pytest.raises(EditorialTrimError, match="rho"):
        apply_jl_split_edit(
            left_clip=c1,
            right_clip=c2,
            audio_cut_offset=make_rational_time(-12, FPS_24),
            crossfade_duration=make_rational_time(12, FPS_24),
            left_rms_samples=[1.0, 1.0, 1.0],
            right_rms_samples=[1.0, 1.0, 1.0],
        )

    res_uncorr = apply_jl_split_edit(
        left_clip=c1,
        right_clip=c2,
        audio_cut_offset=make_rational_time(-12, FPS_24),
        crossfade_duration=make_rational_time(12, FPS_24),
        left_rms_samples=[1.0, 1.0, 1.0],
        right_rms_samples=[1.0, 1.0, 1.0],
        rho=0.0,
    )
    assert res_uncorr.gain_power_normalized is True
    assert res_uncorr.statistical_independence_assumed is True
    assert res_uncorr.correlation_coefficient == pytest.approx(0.0)
    assert res_uncorr.mixed_signal_power == pytest.approx(1.0)
    assert res_uncorr.energy_conserved is True

    # Identical in-phase rho = +1.0 over 3-point [0, pi/4, pi/2] -> (1 + 2 + 1)/3 == 4/3,
    # energy_conserved is False!
    res_in_phase = apply_jl_split_edit(
        left_clip=c1,
        right_clip=c2,
        audio_cut_offset=make_rational_time(-12, FPS_24),
        crossfade_duration=make_rational_time(12, FPS_24),
        left_rms_samples=[1.0, 1.0, 1.0],
        right_rms_samples=[1.0, 1.0, 1.0],
        correlation_coefficient=1.0,
    )
    assert res_in_phase.gain_power_normalized is True
    assert res_in_phase.statistical_independence_assumed is False
    assert res_in_phase.correlation_coefficient == pytest.approx(1.0)
    assert res_in_phase.mixed_signal_power == pytest.approx(4.0 / 3.0)
    assert res_in_phase.energy_conserved is False

    # Phase-inverted rho = -1.0 over 3-point [0, pi/4, pi/2] -> (1 + 0 + 1)/3 == 2/3,
    # energy_conserved is False!
    res_anti = apply_jl_split_edit(
        left_clip=c1,
        right_clip=c2,
        audio_cut_offset=make_rational_time(12, FPS_24),
        crossfade_duration=make_rational_time(12, FPS_24),
        left_rms_samples=[1.0, 1.0, 1.0],
        right_rms_samples=[1.0, 1.0, 1.0],
        correlation_coefficient=-1.0,
    )
    assert res_anti.gain_power_normalized is True
    assert res_anti.statistical_independence_assumed is False
    assert res_anti.correlation_coefficient == pytest.approx(-1.0)
    assert res_anti.mixed_signal_power == pytest.approx(2.0 / 3.0)
    assert res_anti.energy_conserved is False

    # Empirical Pearson correlation from waveform samples (in-phase, anti-phase, constant)
    assert estimate_pearson_correlation(
        [1.0, -1.0, 1.0, -1.0], [1.0, -1.0, 1.0, -1.0]
    ) == pytest.approx(1.0)
    assert estimate_pearson_correlation(
        [1.0, -1.0, 1.0, -1.0], [-1.0, 1.0, -1.0, 1.0]
    ) == pytest.approx(-1.0)
    assert estimate_pearson_correlation([0.5, 0.5, 0.5], [0.5, 0.5, 0.5]) == pytest.approx(0.0)
    with pytest.raises((EditorialTrimError, ValueError)):
        estimate_pearson_correlation([1.0], [1.0])
    with pytest.raises((EditorialTrimError, ValueError)):
        estimate_pearson_correlation([1.0, 2.0], [1.0])

    # Waveform-estimated rho via Studio /editorial/trim HTTP API
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", "wave8-secret-token")
    get_settings.cache_clear()
    app = FastAPI()
    install_studio_web(app)
    client = TestClient(app)
    r_jl_api = client.post(
        "/api/v1/studio/l4-certification/editorial/trim",
        headers={"Authorization": "Bearer wave8-secret-token"},
        json={
            "operator": "jl_split",
            "left_clip": {
                "clip_id": "c1",
                "timeline_in": "0/24",
                "timeline_out": "100/24",
                "source_in": "50/24",
                "source_out": "150/24",
                "source_max_bound": "300/24",
            },
            "right_clip": {
                "clip_id": "c2",
                "timeline_in": "100/24",
                "timeline_out": "200/24",
                "source_in": "50/24",
                "source_out": "150/24",
                "source_max_bound": "300/24",
            },
            "audio_cut_offset": "-12/24",
            "crossfade_duration": "12/24",
            "left_rms_samples": [1.0, 1.0, 1.0],
            "right_rms_samples": [1.0, 1.0, 1.0],
            "left_samples": [1.0, -1.0, 1.0, -1.0],
            "right_samples": [1.0, -1.0, 1.0, -1.0],
        },
    )
    assert r_jl_api.status_code == 200
    cf_json = r_jl_api.json()
    assert cf_json["correlation_coefficient"] == pytest.approx(1.0)
    assert cf_json["mixed_signal_power"] == pytest.approx(4.0 / 3.0)
    assert cf_json["energy_conserved"] is False
