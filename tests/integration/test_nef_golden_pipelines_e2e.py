"""End-to-end proofs of the two NEF golden pipelines on real files on disk."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path

import pytest

from nexus_ai_agent.connect.key_provider import StaticKeyRing
from nexus_ai_agent.creative.federation.contracts import (
    EngineExecutionResult,
    ExecutionStatus,
    VerificationEpistemicState,
    decode_pcm_wav,
    decode_rgb_png,
)
from nexus_ai_agent.creative.federation.golden_pipelines import (
    CINEMATIC_PRODUCTION_PIPELINE_V2,
    GOLDEN_MEDIA_PIPELINE_V1,
    FederationApprovalError,
    mint_approval_token,
    run_cinematic_production_pipeline_v2,
    run_golden_media_pipeline_v1,
    verify_approval_token,
)
from nexus_ai_agent.creative.federation.master_verifier import (
    TIER_INTEGRITY,
    TIER_PHYSICAL,
    TIER_SEMANTIC,
    IndependentMasterVerifier,
    MasterVerificationContext,
)

V1_NODES = ("caption", "continuity", "delivery", "edit", "master_audio")
V2_NODES = (
    "aethel",
    "atlas",
    "chronos",
    "delivery",
    "morpheus",
    "omega",
    "prometheus",
    "titan",
    "veritas",
)


@pytest.fixture()
def keyring() -> StaticKeyRing:
    return StaticKeyRing({"primary": bytes(range(32))}, active_key_id="primary")


def _approver(
    keyring: StaticKeyRing,
    *,
    revision: str = "rev-0001",
    project: str = "project-return-protocol",
    bound_revision: str | None = None,
) -> Callable[[object], str]:
    def approve(dag: object) -> str:
        return mint_approval_token(
            keyring,
            project_id=project,
            base_revision_id=bound_revision or revision,
            dag_digest=dag.dag_digest,  # type: ignore[attr-defined]
        )

    return approve


def test_golden_media_pipeline_v1_is_durable_and_verifiable(
    tmp_path: Path, keyring: StaticKeyRing
) -> None:
    root = tmp_path / "v1"
    result = run_golden_media_pipeline_v1(
        workspace_root=root, keyring=keyring, approver=_approver(keyring)
    )
    assert result.pipeline == GOLDEN_MEDIA_PIPELINE_V1
    assert result.report.verdict is VerificationEpistemicState.PASS
    assert result.bundle.output_class.value == "VERIFIED_ARTIFACT"
    assert {tier.tier: tier.state for tier in result.report.tiers} == {
        TIER_INTEGRITY: VerificationEpistemicState.PASS,
        TIER_SEMANTIC: VerificationEpistemicState.PASS,
        TIER_PHYSICAL: VerificationEpistemicState.PASS,
    }
    assert dict(result.node_digests).keys() == set(V1_NODES)
    assert len(str(result.report.merkle_root)) == 64
    assert result.telemetry["rows"] >= 5
    assert result.telemetry["output_bytes"] > 0
    assert result.telemetry["preview_digest_is_bound"] == 1

    assets = root / "assets"
    assert decode_rgb_png((assets / "frame-000.png").read_bytes()).width == 64
    mastered = decode_pcm_wav(
        (
            Path(result.bundle.artifact_path).parent
            / "job-golden-media-v1-master_audio.mastered.wav"
        ).read_bytes()
    )
    assert mastered.sample_rate == 48000
    assert mastered.frame_count == 12000
    captions = (
        Path(result.bundle.artifact_path).parent / "job-golden-media-v1-caption.captions.srt"
    ).read_text(encoding="utf-8")
    assert " --> " in captions
    manifest = json.loads(Path(result.bundle.artifact_path).read_text(encoding="utf-8"))
    assert manifest["OTIO_SCHEMA"] == "Timeline.1"
    assert manifest["duration"] == "1/4"

    database = sqlite3.connect(str(root / "federation-ledger.sqlite3"))
    try:
        assert database.execute("SELECT status FROM federation_jobs").fetchall() == [("COMPLETED",)]
        committed = {
            row[0]
            for row in database.execute(
                "SELECT node_id FROM federation_attempts WHERE status = 'COMMITTED'"
            )
        }
        assert committed == set(V1_NODES)
        passport = database.execute(
            "SELECT passport_digest, artifact_digest, merkle_root, signature "
            "FROM federation_passports"
        ).fetchall()
        assert len(passport) == 1
        assert passport[0][0] == result.bundle.passport.passport_digest
        assert passport[0][3] == result.bundle.passport.release["signature"]
    finally:
        database.close()


def test_golden_media_pipeline_is_reproducible(tmp_path: Path, keyring: StaticKeyRing) -> None:
    first = run_golden_media_pipeline_v1(
        workspace_root=tmp_path / "a", keyring=keyring, approver=_approver(keyring)
    )
    second = run_golden_media_pipeline_v1(
        workspace_root=tmp_path / "b",
        keyring=keyring,
        approver=_approver(keyring),
        job_id="job-golden-media-v1-b",
    )
    assert first.dag_digest == second.dag_digest
    assert dict(first.node_digests) == dict(second.node_digests)
    third = run_golden_media_pipeline_v1(
        workspace_root=tmp_path / "a",
        keyring=keyring,
        approver=_approver(keyring),
        job_id="job-golden-media-v1-rerun",
    )
    assert dict(third.node_digests) == dict(first.node_digests)


def test_cinematic_pipeline_v2_runs_the_eight_engine_sequence(
    tmp_path: Path, keyring: StaticKeyRing
) -> None:
    result = run_cinematic_production_pipeline_v2(
        workspace_root=tmp_path / "v2",
        keyring=keyring,
        approver=_approver(keyring, revision="rev-0002"),
    )
    assert result.pipeline == CINEMATIC_PRODUCTION_PIPELINE_V2
    assert result.report.verdict is VerificationEpistemicState.PASS
    assert dict(result.node_digests).keys() == set(V2_NODES)
    assert len(str(result.report.merkle_root)) == 64
    assert result.report.tier(TIER_PHYSICAL).state is VerificationEpistemicState.PASS
    assert all("PASS" in check for check in result.report.tier(TIER_PHYSICAL).checks)
    staging = Path(result.bundle.artifact_path).parent
    shot_plan = json.loads(
        (staging / "job-cinematic-v2-aethel.shot_plan.json").read_text(encoding="utf-8")
    )
    assert shot_plan["laws"]["line_of_action_180"] == "PASS"
    assert shot_plan["laws"]["camera_separation_30"] == "PASS"
    atlas = decode_rgb_png((staging / "job-cinematic-v2-atlas.environment_frame.png").read_bytes())
    assert (atlas.width, atlas.height) == (24, 12)
    identity = json.loads(
        (staging / "job-cinematic-v2-morpheus.identity_certificate.json").read_text(
            encoding="utf-8"
        )
    )
    assert identity["landmark_count"] == 4
    governance = json.loads(
        (staging / "job-cinematic-v2-prometheus.governance_report.json").read_text(encoding="utf-8")
    )
    assert len(governance["merkle_root"]) == 64
    tier3_governance = json.loads(
        (staging / "job-cinematic-v2-tier3-prometheus.governance_report.json").read_text(
            encoding="utf-8"
        )
    )
    assert tier3_governance["merkle_root"] == result.report.merkle_root


def test_approval_is_bound_to_the_exact_dag(tmp_path: Path, keyring: StaticKeyRing) -> None:
    with pytest.raises(FederationApprovalError, match="no approval token"):
        run_golden_media_pipeline_v1(workspace_root=tmp_path / "unapproved", keyring=keyring)
    with pytest.raises(FederationApprovalError, match="missing, tampered"):
        run_golden_media_pipeline_v1(
            workspace_root=tmp_path / "stale",
            keyring=keyring,
            approver=_approver(keyring, bound_revision="rev-0000"),
        )
    with pytest.raises(FederationApprovalError, match="missing, tampered"):
        run_golden_media_pipeline_v1(
            workspace_root=tmp_path / "garbage", keyring=keyring, approval_token="not-a-token"
        )
    ledger_path = tmp_path / "unapproved" / "federation-ledger.sqlite3"
    if ledger_path.exists():
        database = sqlite3.connect(str(ledger_path))
        try:
            assert database.execute("SELECT COUNT(*) FROM federation_jobs").fetchone()[0] == 0
        finally:
            database.close()


PINNED_APPROVAL_TOKEN = "primary:ec11d3a71e6c695cd90363319598e4bc65bdee50d31e2363c98974b4eebb6434"


def test_approval_token_verification_is_pure(keyring: StaticKeyRing) -> None:
    token = mint_approval_token(
        keyring, project_id="p", base_revision_id="r", dag_digest="sha256:d"
    )
    assert token == PINNED_APPROVAL_TOKEN
    assert verify_approval_token(
        keyring, token, project_id="p", base_revision_id="r", dag_digest="sha256:d"
    )
    assert not verify_approval_token(
        keyring, token, project_id="p", base_revision_id="r", dag_digest="sha256:other"
    )
    assert not verify_approval_token(
        keyring, token, project_id="q", base_revision_id="r", dag_digest="sha256:d"
    )
    assert not verify_approval_token(
        keyring, token, project_id="p", base_revision_id="r1", dag_digest="sha256:d"
    )
    assert not verify_approval_token(
        keyring, "unknown-key:abc", project_id="p", base_revision_id="r", dag_digest="sha256:d"
    )
    assert not verify_approval_token(
        keyring,
        12345,  # type: ignore[arg-type]
        project_id="p",
        base_revision_id="r",
        dag_digest="sha256:d",
    )


def _node_run(
    root: Path,
    operation_id: str,
    parameters: dict[str, object],
    assets: dict[str, bytes],
) -> tuple[object, EngineExecutionResult]:
    """Ingest real bytes, run one shipped adapter, and return its request/result."""
    from nexus_ai_agent.creative.federation.contracts import (
        ColorimetricProfile,
        EngineExecutionRequest,
        EngineOutputClass,
        RationalMediaTimebase,
        atomic_write_authorized_bytes,
        canonical_digest,
        jsonable_value,
    )
    from nexus_ai_agent.creative.federation.golden_pipelines import default_registry

    asset_root = root / "assets"
    staging = root / "staging"
    asset_root.mkdir(parents=True, exist_ok=True)
    staging.mkdir(parents=True, exist_ok=True)
    inputs: list[tuple[str, str]] = []
    for name, payload in assets.items():
        target = asset_root / name
        digest, _size = atomic_write_authorized_bytes(
            payload, str(target), str(asset_root.resolve())
        )
        inputs.append((str(target), digest))
    request = EngineExecutionRequest(
        execution_id=f"node-{operation_id.rsplit('.', 1)[-1]}",
        project_id="project-nef",
        tenant_id="tenant-nef",
        base_revision_id="rev-1",
        operation_id=operation_id,
        output_class=EngineOutputClass.EXECUTION,
        input_asset_paths=tuple(path for path, _ in inputs),
        input_asset_digests=tuple(digest for _, digest in inputs),
        authorized_asset_root=str(asset_root.resolve()),
        staging_output_dir=str(staging.resolve()),
        parameters=parameters,
        parameters_digest=canonical_digest(jsonable_value(parameters)),
        timebase=RationalMediaTimebase(frame_rate_num=24, audio_sample_rate_hz=48000),
        color_profile=ColorimetricProfile(),
        idempotency_key=f"idem-{operation_id}",
        fencing_epoch=1,
    )
    adapter = default_registry().get(
        next(
            manifest.engine_id
            for manifest in default_registry().manifests()
            if operation_id in manifest.supported_operations
        )
    )
    return request, adapter.execute(request)


def _tone(count: int) -> bytes:
    import math

    from nexus_ai_agent.creative.federation.contracts import encode_pcm_wav

    samples = [
        int(round(0.1 * 32767.0 * math.sin(2.0 * math.pi * 440.0 * index / 48000)))
        for index in range(count)
    ]
    return encode_pcm_wav(samples, sample_rate=48000, channels=1)


def test_verifier_detects_a_one_sample_audio_drift(tmp_path: Path, keyring: StaticKeyRing) -> None:
    from nexus_ai_agent.creative.federation.adapters import OP_AUDIO_MASTER

    request, result = _node_run(
        tmp_path / "drift",
        OP_AUDIO_MASTER,
        {"audio_input_index": 0, "target_lufs": -16.0},
        {"dialogue.wav": _tone(11999)},
    )
    assert result.status is ExecutionStatus.SUCCEEDED
    report = IndependentMasterVerifier(keyring).verify(
        request,  # type: ignore[arg-type]
        result,
        MasterVerificationContext(expected_audio_samples=12000, loudness_tolerance_lu=0.1),
    )
    assert report.tier(TIER_INTEGRITY).state is VerificationEpistemicState.PASS
    assert report.tier(TIER_SEMANTIC).state is VerificationEpistemicState.VIOLATED
    assert any("sample_lock_violated:11999!=12000" in reason for reason in report.reasons)
    assert report.verdict is VerificationEpistemicState.VIOLATED


def test_tampered_candidate_is_quarantined(tmp_path: Path, keyring: StaticKeyRing) -> None:
    from nexus_ai_agent.creative.federation.adapters import OP_PACK_EDIT
    from nexus_ai_agent.creative.federation.golden_pipelines import gradient_frame
    from nexus_ai_agent.creative.federation.master_verifier import (
        FederationVerificationError,
    )

    frame = gradient_frame(8, 6, 0)
    from nexus_ai_agent.creative.federation.contracts import sha256_hex

    request, result = _node_run(
        tmp_path / "tamper",
        OP_PACK_EDIT,
        {
            "clips": [
                {"clip_id": "c1", "source_digest": sha256_hex(frame), "in": "0/1", "out": "1/24"}
            ]
        },
        {"frame.png": frame},
    )
    assert result.status is ExecutionStatus.SUCCEEDED
    artifact = Path(str(result.candidate_artifact_path))
    original = artifact.read_bytes()
    tampered = bytearray(original)
    tampered[-2] ^= 0x01
    artifact.write_bytes(bytes(tampered))
    verifier = IndependentMasterVerifier(keyring)
    report = verifier.verify(request, result, MasterVerificationContext())  # type: ignore[arg-type]
    assert report.tier(TIER_INTEGRITY).state is VerificationEpistemicState.VIOLATED
    assert "Integrity:sha256_mismatch" in report.reasons
    with pytest.raises(FederationVerificationError, match="refusing to promote"):
        verifier.promote_to_verified_artifact(request, result, report)  # type: ignore[arg-type]
    artifact.write_bytes(original)


def test_gum_straddling_threshold_abstains_at_pipeline_level(
    tmp_path: Path, keyring: StaticKeyRing
) -> None:
    from nexus_ai_agent.creative.federation.adapters import (
        OP_PACK_EDIT,
        OP_PHYSICS_AUDIT,
        VeritasPhysicsCourtAdapter,
    )
    from nexus_ai_agent.creative.federation.contracts import sha256_hex
    from nexus_ai_agent.creative.federation.golden_pipelines import gradient_frame
    from nexus_ai_agent.creative.federation.master_verifier import (
        FederationVerificationError,
        Tier3Check,
    )

    frame = gradient_frame(8, 6, 0)
    request, result = _node_run(
        tmp_path / "gum",
        OP_PACK_EDIT,
        {
            "clips": [
                {"clip_id": "c1", "source_digest": sha256_hex(frame), "in": "0/1", "out": "1/24"}
            ]
        },
        {"frame.png": frame},
    )
    law_request, law_result = _node_run(
        tmp_path / "gum-law",
        OP_PHYSICS_AUDIT,
        {
            "law_id": "straddling",
            "measurement": [0.049],
            "covariance": [[1e-4]],
            "jacobian": [1.0],
            "threshold": 0.05,
        },
        {},
    )
    assert law_result.epistemic_verdict is VerificationEpistemicState.UNOBSERVED
    verifier = IndependentMasterVerifier(keyring)
    report = verifier.verify(
        request,  # type: ignore[arg-type]
        result,
        MasterVerificationContext(
            tier3_checks=(
                Tier3Check("veritas", VeritasPhysicsCourtAdapter(), law_request),  # type: ignore[arg-type]
            )
        ),
    )
    assert report.tier(TIER_PHYSICAL).state is VerificationEpistemicState.UNOBSERVED
    assert report.verdict is VerificationEpistemicState.UNOBSERVED
    with pytest.raises(FederationVerificationError, match="UNOBSERVED"):
        verifier.promote_to_verified_artifact(request, result, report)  # type: ignore[arg-type]


def test_uninjected_pack_kernel_cannot_pass_preflight(tmp_path: Path) -> None:
    from nexus_ai_agent.creative.federation.adapters import (
        OP_PACK_SCENE,
        OperationalPackFederationAdapter,
    )
    from nexus_ai_agent.creative.federation.golden_pipelines import default_registry

    adapter = OperationalPackFederationAdapter("SCENE")
    registry = default_registry()
    request, _result = _node_run(tmp_path / "scene", OP_PACK_SCENE, {}, {})
    decision = registry.select_route(
        OP_PACK_SCENE,
        hardware=__import__(
            "nexus_ai_agent.creative.federation.golden_pipelines", fromlist=["default_hardware"]
        ).default_hardware(),
        weights=__import__(
            "nexus_ai_agent.creative.federation.golden_pipelines", fromlist=["default_weights"]
        ).default_weights(),
        injected_kernels=frozenset(),
    )
    assert decision.selected_engine_id != adapter.manifest.engine_id
    blocked = adapter.execute(request)  # type: ignore[arg-type]
    assert blocked.status is ExecutionStatus.BLOCKED
    assert blocked.diagnostics[0] == "missing_required_kernel:scene_neural_kernel"


def test_ledger_survives_a_crash_between_attempts(tmp_path: Path, keyring: StaticKeyRing) -> None:
    from nexus_ai_agent.creative.federation.golden_pipelines import DurableFederationExecutionLedger

    path = tmp_path / "crash.sqlite3"
    first = DurableFederationExecutionLedger(path)
    first.register_job(
        "crash-job",
        pipeline=GOLDEN_MEDIA_PIPELINE_V1,
        project_id="p",
        base_revision_id="r",
        dag_digest="sha256:dag",
    )
    first.begin_attempt(
        attempt_id="a1",
        job_id="crash-job",
        node_id="edit",
        engine_id="e",
        idempotency_key="k",
        fencing_epoch=1,
    )
    first.commit_attempt("a1", output_digest="sha256:out")
    first.close()
    with DurableFederationExecutionLedger(path) as reopened:
        assert reopened.committed_attempts("crash-job") == ("edit",)
        assert reopened.current_epoch("crash-job") == 1
        reopened.complete_job("crash-job")
    database = sqlite3.connect(str(path))
    try:
        assert database.execute("SELECT status FROM federation_jobs").fetchone()[0] == "COMPLETED"
        assert database.execute("SELECT COUNT(*) FROM federation_attempts").fetchone()[0] == 1
    finally:
        database.close()
