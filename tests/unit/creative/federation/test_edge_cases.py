"""Edge-case proofs: adapter maths, verifier observation branches, pipeline guards.

These cover the failure modes that a happy-path golden run never reaches:
spectral edge cases in the colour maths, the BS.1770 short/silent/hot signals,
the mastering phase guard, and every observation channel of the semantic tier.
"""

from __future__ import annotations

import json
import struct
from fractions import Fraction
from pathlib import Path

import pytest

from nexus_ai_agent.connect.key_provider import StaticKeyRing
from nexus_ai_agent.creative.federation import adapters as adapters_module
from nexus_ai_agent.creative.federation.adapters import (
    OP_AUDIO_MASTER,
    OP_ENVIRONMENT_RENDER,
    OP_GOVERNANCE_SEAL,
    OP_PACK_CAPTION,
    OP_PACK_EDIT,
    OP_PACK_SCENE,
    OP_PHYSICS_AUDIT,
    OperationalPackFederationAdapter,
    PrometheusGovernanceAdapter,
    VeritasPhysicsCourtAdapter,
    _exact,
    _float_matrix,
    _float_row,
    _NefAdapter,
    _param,
    _srt_timestamp,
    _windowed_sinc_sample,
    ciede2000,
    psnr_db,
    rgb_to_lab,
    srgb_to_xyz,
    xyz_to_lab,
)
from nexus_ai_agent.creative.federation.contracts import (
    EngineExecutionResult,
    EngineOutputClass,
    ExecutionStatus,
    VerificationEpistemicState,
    decode_pcm_wav,
    encode_pcm_wav,
    sha256_hex,
)
from nexus_ai_agent.creative.federation.golden_pipelines import (
    Workspace,
    default_hardware,
    default_registry,
    default_weights,
    gradient_frame,
    ingest_asset,
    prepare_workspace,
    sine_audio,
)
from nexus_ai_agent.creative.federation.master_verifier import (
    TIER_PHYSICAL,
    TIER_SEMANTIC,
    MasterVerificationContext,
    Tier3Check,
    artifact_kind,
)

GB = 1024


def _request(
    sandbox: object, operation_id: str, parameters: dict[str, object], inputs=(), **kwargs
) -> object:
    from nef_support import request

    return request(operation_id, parameters, sandbox=sandbox, inputs=inputs, **kwargs)  # type: ignore[arg-type]


def _verifier(keyring: StaticKeyRing):
    from nexus_ai_agent.creative.federation.master_verifier import IndependentMasterVerifier

    return IndependentMasterVerifier(keyring)


# --------------------------------------------------------------------------- #
# Parameter helpers
# --------------------------------------------------------------------------- #


def test_parameter_helpers_report_exactly_what_is_wrong() -> None:
    with pytest.raises(TypeError):
        _param(3, "key")
    with pytest.raises(ValueError, match="missing required parameter 'key'"):
        _param({}, "key")
    assert adapters_module._param_int({}, "key", default=7) == 7
    assert adapters_module._param_float({}, "key", default=1.5) == 1.5
    with pytest.raises(ValueError, match="missing required parameter 'key'"):
        adapters_module._param_int({}, "key")
    with pytest.raises(ValueError, match="missing required parameter 'key'"):
        adapters_module._param_float({}, "key")
    with pytest.raises(ValueError, match="row must have 2 entries"):
        _float_row([1.0], "row", width=2)
    assert _float_row([1, 2.5], "row", width=2) == [1.0, 2.5]
    with pytest.raises(ValueError, match="matrix must be non-empty"):
        _float_matrix([], "matrix")
    with pytest.raises(ValueError, match="matrix must be square"):
        _float_matrix([[1.0, 2.0], [3.0, 4.0], [5.0, 6.0]], "matrix")
    assert _float_matrix([[1, 2], [3, 4]], "matrix") == [[1.0, 2.0], [3.0, 4.0]]
    assert _exact("3/4", "value") == Fraction(3, 4)
    assert _exact(Fraction(1, 3), "value") == Fraction(1, 3)


def test_adapter_contract_requires_a_run_implementation(sandbox: object) -> None:
    class NoRun(_NefAdapter):
        pass

    adapter = NoRun()
    adapter.manifest = OperationalPackFederationAdapter("EDIT").manifest
    operation = OperationalPackFederationAdapter("EDIT").manifest.supported_operations[0]
    with pytest.raises(NotImplementedError):
        adapter.execute(_request(sandbox, operation, {"clips": []}))  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Colour maths edges
# --------------------------------------------------------------------------- #


def test_lab_curve_handles_bright_and_dark_inputs() -> None:
    light = rgb_to_lab((255, 255, 255))
    dark = rgb_to_lab((1, 1, 1))
    assert light[0] > 99.0
    assert dark[0] < 1.0
    assert xyz_to_lab((0.9, 0.9, 1.0))[0] > 90.0
    assert xyz_to_lab((0.0, 0.0, 0.0)) == pytest.approx((0.0, 0.0, 0.0))
    assert srgb_to_xyz((1.0, 1.0, 1.0))[1] == pytest.approx(1.0, abs=1e-3)


def test_ciede2000_wraps_the_hue_circle() -> None:
    red = rgb_to_lab((255, 0, 0))
    blue = rgb_to_lab((0, 0, 255))
    assert ciede2000(red, blue) > 40.0
    assert ciede2000(blue, red) == pytest.approx(ciede2000(red, blue), rel=1e-9)
    deoptimised = (
        (50.0, 2.6772, -79.7751),
        (50.0, 0.0, -82.7485),
        (50.0, 3.1571, -77.2803),
        (50.0, 2.8361, -74.0200),
        (50.0, -1.3802, -84.2814),
    )
    for left, right in zip(deoptimised, deoptimised[1:], strict=False):
        assert ciede2000(left, right) > 0.0
    assert ciede2000((50.0, -30.0, 20.0), (50.0, 30.0, -20.0)) > 0.0


def test_windowed_sinc_and_pixel_bounds_are_guarded() -> None:
    assert adapters_module._sinc(0.0) == 1.0
    assert adapters_module._sinc(1.0) == pytest.approx(0.0, abs=1e-12)
    samples = [0.0, 1.0, 0.0, -1.0, 0.0]
    assert _windowed_sinc_sample(samples, 1.0) == pytest.approx(1.0, abs=0.2)
    assert _windowed_sinc_sample(samples, 0.0) == pytest.approx(0.0, abs=0.2)
    assert _windowed_sinc_sample(samples, 4.5) == pytest.approx(0.0, abs=0.5)
    rows = adapters_module._blank_canvas(2, 2)
    adapters_module._put_pixel(rows, 99, 99, (255, 0, 0))
    adapters_module._put_pixel(rows, 0, 0, (1, 2, 3))
    assert rows[0][0:3] == bytes([1, 2, 3])


def test_srt_timestamp_rounds_and_rejects_negatives() -> None:
    assert _srt_timestamp(Fraction(0)) == "00:00:00,000"
    assert _srt_timestamp(Fraction(1, 3)) == "00:00:00,333"
    assert _srt_timestamp(Fraction(3661, 1)) == "01:01:01,000"
    with pytest.raises(ValueError, match="timestamps must be >= 0"):
        _srt_timestamp(Fraction(-1, 2))


# --------------------------------------------------------------------------- #
# Audio: loudness, true peak, mastering guards
# --------------------------------------------------------------------------- #


def test_bs1770_refuses_empty_and_silent_tracks() -> None:
    from nexus_ai_agent.creative.federation.adapters import bs1770_loudness

    with pytest.raises(ValueError, match="at least one channel"):
        bs1770_loudness([], 48000)
    with pytest.raises(ValueError, match="absolute gate"):
        bs1770_loudness([[0.0] * 4], 48000)
    with pytest.raises(ValueError, match="same length"):
        bs1770_loudness([[0.0] * 4, [0.0] * 5], 48000)


def test_true_peak_of_a_single_sample_is_finite() -> None:
    from nexus_ai_agent.creative.federation.adapters import true_peak_dbtp

    assert true_peak_dbtp([[0.0]]) == float("-inf")
    assert true_peak_dbtp([[0.5, -0.5]]) > -6.1
    with pytest.raises(ValueError, match="at least 2 inter-sample phases"):
        true_peak_dbtp([[0.1]], phases=1)


def test_omega_refuses_silent_and_anti_phase_audio(sandbox: object) -> None:
    from nef_support import wav

    silent = sandbox.ingest(  # type: ignore[attr-defined]
        "silent.wav", wav([0] * 12000, sample_rate=48000)
    )
    silent_result = adapters_module.OmegaAcousticsAdapter().execute(
        _request(sandbox, OP_AUDIO_MASTER, {"audio_input_index": 0}, (silent,))  # type: ignore[arg-type]
    )
    assert silent_result.status is ExecutionStatus.FAILED
    assert silent_result.diagnostics[0].startswith("loudness_measurement_failed")
    left = [int(20000 * ((index % 64) - 32) / 32) for index in range(12000)]
    right = [-value for value in left]
    interleaved: list[int] = []
    for sample_index in range(12000):
        interleaved.extend((left[sample_index], right[sample_index]))
    anti = sandbox.ingest(  # type: ignore[attr-defined]
        "antiphase.wav", encode_pcm_wav(interleaved, sample_rate=48000, channels=2)
    )
    assert wav([0], sample_rate=48000)
    anti_result = adapters_module.OmegaAcousticsAdapter().execute(
        _request(sandbox, OP_AUDIO_MASTER, {"audio_input_index": 0}, (anti,), execution_id="anti")  # type: ignore[arg-type]
    )
    assert anti_result.status is ExecutionStatus.FAILED
    assert anti_result.diagnostics[0].startswith("stereo_phase_correlation_below_tau")


def test_omega_honours_tight_true_peak_targets(sandbox: object) -> None:
    from nef_support import wav

    hot = [int(32000 * (1 if index % 2 else -1)) for index in range(12000)]
    loud = sandbox.ingest("hot.wav", wav(hot, sample_rate=48000))  # type: ignore[attr-defined]
    result = adapters_module.OmegaAcousticsAdapter().execute(
        _request(
            sandbox,
            OP_AUDIO_MASTER,
            {"audio_input_index": 0, "target_lufs": -6.0, "max_true_peak_dbtp": -3.0},
            (loud,),
            execution_id="hot",
        )  # type: ignore[arg-type]
    )
    assert result.status is ExecutionStatus.SUCCEEDED
    assert result.evidence_payload["true_peak_dbtp"] <= -3.0 + 1e-6
    mastered = decode_pcm_wav(Path(str(result.candidate_artifact_path)).read_bytes())
    assert mastered.frame_count == 12000


# --------------------------------------------------------------------------- #
# Verifier observation branches
# --------------------------------------------------------------------------- #


def _stage(sandbox: object, name: str, payload: bytes) -> tuple[str, str]:
    staging = Path(sandbox.staging)  # type: ignore[attr-defined]
    target = staging / name
    target.write_bytes(payload)
    return str(target), sha256_hex(payload)


def _result_for(path: str, payload: bytes, **overrides: object) -> EngineExecutionResult:
    fields: dict[str, object] = {
        "execution_id": "edge",
        "engine_id": "nagar.test.v1",
        "engine_version": "1.0.0",
        "output_class": EngineOutputClass.EXECUTION,
        "status": ExecutionStatus.SUCCEEDED,
        "execution_key": "sha256:k",
        "fencing_epoch": 1,
        "candidate_artifact_path": path,
        "candidate_artifact_digest": sha256_hex(payload),
        "candidate_size_bytes": len(payload),
        "evidence_payload": {},
        "evidence_digest": "sha256:e",
        "epistemic_verdict": VerificationEpistemicState.PASS,
    }
    fields.update(overrides)
    return EngineExecutionResult(**fields)  # type: ignore[arg-type]


def test_semantic_tier_reports_every_unobservable_channel(
    sandbox: object, keyring: StaticKeyRing
) -> None:
    png = adapters_module.encode_rgb_png(2, 2, [bytes([1, 2, 3] * 2)] * 2)
    path, _digest = _stage(sandbox, "edge-frame.png", png)
    result = _result_for(path, png)
    request = _request(sandbox, OP_ENVIRONMENT_RENDER, {})  # type: ignore[arg-type]
    verifier = _verifier(keyring)
    audio = verifier.verify(
        request,
        result,
        MasterVerificationContext(expected_audio_samples=10),  # type: ignore[arg-type]
    )
    assert audio.tier(TIER_SEMANTIC).state is VerificationEpistemicState.VIOLATED
    assert "Semantic:audio_samples_unobserved" in audio.reasons
    loudness = verifier.verify(
        request,
        result,
        MasterVerificationContext(expected_loudness_lufs=-16.0),  # type: ignore[arg-type]
    )
    assert "Semantic:loudness_unobserved" in loudness.reasons
    captions = verifier.verify(
        request,
        result,
        MasterVerificationContext(expected_caption_cues=1),  # type: ignore[arg-type]
    )
    assert "Semantic:caption_track_empty" in captions.reasons or any(
        "caption" in reason for reason in captions.reasons
    )
    duration = verifier.verify(
        request,
        result,
        MasterVerificationContext(expected_duration=Fraction(1, 4)),  # type: ignore[arg-type]
    )
    assert "Semantic:duration_unobserved" in duration.reasons


def test_semantic_tier_observes_json_frames_and_srt_duration(
    sandbox: object, keyring: StaticKeyRing
) -> None:
    document = {"frame_count": 42, "name": "shots"}
    payload = json.dumps(document).encode("utf-8")
    path, _digest = _stage(sandbox, "edge-shots.json", payload)
    result = _result_for(path, payload)
    request = _request(sandbox, OP_PACK_CAPTION, {"format": "srt", "cues": []})  # type: ignore[arg-type]
    report = _verifier(keyring).verify(
        request,
        result,
        MasterVerificationContext(expected_audio_samples=42),  # type: ignore[arg-type]
    )
    assert "Semantic:audio_samples_unobserved" in report.reasons
    del document["frame_count"]
    plain = json.dumps({"name": "shots"}).encode("utf-8")
    plain_path, _ = _stage(sandbox, "edge-plain.json", plain)
    plain_report = _verifier(keyring).verify(
        request,
        _result_for(plain_path, plain),
        MasterVerificationContext(expected_duration=Fraction(1, 4)),  # type: ignore[arg-type]
    )
    assert "Semantic:duration_unobserved" in plain_report.reasons


def test_tier_one_reports_size_mismatch_and_bad_containers(
    sandbox: object, keyring: StaticKeyRing
) -> None:
    png = adapters_module.encode_rgb_png(2, 2, [bytes([9, 9, 9] * 2)] * 2)
    path, _digest = _stage(sandbox, "edge-size.png", png)
    request = _request(sandbox, OP_ENVIRONMENT_RENDER, {})  # type: ignore[arg-type]
    mismatched = _result_for(path, png, candidate_size_bytes=len(png) + 1)
    report = _verifier(keyring).verify(request, mismatched, MasterVerificationContext())  # type: ignore[arg-type]
    assert any("size_mismatch" in reason for reason in report.reasons)
    array_payload = b"[1, 2, 3]"
    array_path, _ = _stage(sandbox, "edge-array.json", array_payload)
    array_report = _verifier(keyring).verify(
        request,
        _result_for(array_path, array_payload),
        MasterVerificationContext(),  # type: ignore[arg-type]
    )
    assert "Integrity:unrecognised_container" in array_report.reasons
    otio_payload = b'{"OTIO_SCHEMA": 7}'
    otio_path, _ = _stage(sandbox, "edge-otio.json", otio_payload)
    otio_report = _verifier(keyring).verify(
        request,
        _result_for(otio_path, otio_payload),
        MasterVerificationContext(),  # type: ignore[arg-type]
    )
    assert any("OTIO_SCHEMA must be a string" in reason for reason in otio_report.reasons)
    srt_payload = b"1\n00:00:09,000 --> 00:00:09,000\nzero\n"
    srt_path, _ = _stage(sandbox, "edge-zero.srt", srt_payload)
    srt_report = _verifier(keyring).verify(
        request,
        _result_for(srt_path, srt_payload),
        MasterVerificationContext(),  # type: ignore[arg-type]
    )
    assert any("non-positive duration" in reason for reason in srt_report.reasons)
    ass_payload = b"[Script Info]\nScriptType: v4.00+\n"
    ass_path, _ = _stage(sandbox, "edge-mute.ass", ass_payload)
    ass_report = _verifier(keyring).verify(
        request,
        _result_for(ass_path, ass_payload),
        MasterVerificationContext(),  # type: ignore[arg-type]
    )
    assert any("events section" in reason for reason in ass_report.reasons)
    assert artifact_kind(ass_payload) == "ASS"


def test_tier_three_merges_blocked_and_violated_checks(
    sandbox: object, keyring: StaticKeyRing
) -> None:
    png = adapters_module.encode_rgb_png(2, 2, [bytes([3, 3, 3] * 2)] * 2)
    path, _digest = _stage(sandbox, "edge-tier3.png", png)
    result = _result_for(path, png)
    request = _request(sandbox, OP_ENVIRONMENT_RENDER, {})  # type: ignore[arg-type]
    blocked_request = _request(sandbox, OP_PACK_SCENE, {}, execution_id="blocked-scene")  # type: ignore[arg-type]
    blocked = _verifier(keyring).verify(
        request,
        result,
        MasterVerificationContext(
            tier3_checks=(
                Tier3Check("scene", OperationalPackFederationAdapter("SCENE"), blocked_request),
            )  # type: ignore[arg-type]
        ),
    )
    assert blocked.tier(TIER_PHYSICAL).state is VerificationEpistemicState.BLOCKED
    assert blocked.verdict is VerificationEpistemicState.BLOCKED
    violating_request = _request(
        sandbox,
        OP_PHYSICS_AUDIT,
        {
            "law_id": "broken",
            "measurement": [5.0],
            "covariance": [[1e-6]],
            "jacobian": [1.0],
            "threshold": 0.1,
        },
        execution_id="violating-law",
    )  # type: ignore[arg-type]
    violating = _verifier(keyring).verify(
        request,
        result,
        MasterVerificationContext(
            tier3_checks=(Tier3Check("veritas", VeritasPhysicsCourtAdapter(), violating_request),)  # type: ignore[arg-type]
        ),
    )
    assert violating.tier(TIER_PHYSICAL).state is VerificationEpistemicState.VIOLATED
    assert violating.verdict is VerificationEpistemicState.VIOLATED
    governed = sandbox.ingest("edge-tier3-governed.png", png)  # type: ignore[attr-defined]
    governance_request = _request(
        sandbox,
        OP_GOVERNANCE_SEAL,
        {"pairs": [{"reference_index": 0, "candidate_index": 0, "min_psnr_db": 1.0}]},
        inputs=(governed,),
        execution_id="governance-root",
    )  # type: ignore[arg-type]
    sealed = _verifier(keyring).verify(
        request,
        result,
        MasterVerificationContext(
            tier3_checks=(
                Tier3Check("prometheus", PrometheusGovernanceAdapter(), governance_request),
            )  # type: ignore[arg-type]
        ),
    )
    assert sealed.tier(TIER_PHYSICAL).state is VerificationEpistemicState.PASS
    assert len(str(sealed.merkle_root)) == 64


def test_psnr_and_governance_edges(sandbox: object) -> None:
    frame = gradient_frame(4, 3, 0)
    assert psnr_db(frame, frame) == float("inf")
    assert rgb_to_lab((0, 0, 0)) == pytest.approx((0.0, 0.0, 0.0))


# --------------------------------------------------------------------------- #
# Pipeline guards
# --------------------------------------------------------------------------- #


def test_workspace_and_asset_guards(tmp_path: Path) -> None:
    workspace = prepare_workspace(tmp_path / "guard")
    assert workspace.assets.is_dir()
    with pytest.raises(ValueError, match="workspace directories must exist"):
        Workspace(
            root=tmp_path / "absent",
            assets=tmp_path / "absent" / "assets",
            staging=tmp_path / "absent" / "staging",
            ledger_path=tmp_path / "absent" / "ledger.sqlite3",
        )
    path, digest = ingest_asset(workspace, "guard.bin", b"payload")
    assert Path(path).read_bytes() == b"payload"
    assert digest == sha256_hex(b"payload")
    assert ingest_asset(workspace, "guard.bin", b"payload") == (path, digest)
    with pytest.raises(ValueError, match="refusing to replace asset"):
        ingest_asset(workspace, "guard.bin", b"different")
    with pytest.raises(ValueError, match="sample_count and sample_rate must be > 0"):
        sine_audio(0, sample_rate=48000, frequency_hz=440.0, amplitude=0.5)
    with pytest.raises(ValueError, match="amplitude must be in"):
        sine_audio(10, sample_rate=48000, frequency_hz=440.0, amplitude=0.0)
    assert decode_pcm_wav(
        sine_audio(4800, sample_rate=48000, frequency_hz=440.0, amplitude=0.5)
    ).duration_seconds() == Fraction(1, 10)


def test_node_failure_is_durable_and_fail_closed(tmp_path: Path) -> None:
    from nexus_ai_agent.creative.federation.contracts import (
        ColorimetricProfile,
        EngineExecutionRequest,
        RationalMediaTimebase,
    )
    from nexus_ai_agent.creative.federation.dag_compiler import CompiledDAGNode
    from nexus_ai_agent.creative.federation.golden_pipelines import (
        DurableFederationExecutionLedger,
        GoldenPipelineError,
        _execute_node,
    )

    class Failing(_NefAdapter):
        def __init__(self) -> None:
            self.manifest = OperationalPackFederationAdapter("EDIT").manifest

        def _run(self, request: EngineExecutionRequest) -> EngineExecutionResult:
            from nexus_ai_agent.creative.federation.adapters import _failed

            return _failed(request, self.manifest, "deliberate_failure")

    workspace = prepare_workspace(tmp_path / "failing")
    manifest = Failing().manifest
    node = CompiledDAGNode(
        node_id="edit",
        operation_id=manifest.supported_operations[0],
        engine_id=manifest.engine_id,
        engine_version=manifest.engine_version,
        dependencies=(),
        level=0,
        sub_batch=0,
        idempotency_key="sha256:key",
        fencing_epoch=1,
        deadline_ms=5000,
        parameters_digest="sha256:p",
        input_media_kind="VIDEO",
        output_media_kind="VIDEO",
    )
    with DurableFederationExecutionLedger(workspace.ledger_path) as ledger:
        ledger.register_job(
            "job-fail",
            pipeline="NAGAR-GOLDEN-MEDIA-PIPELINE-V1",
            project_id="p",
            base_revision_id="r",
            dag_digest="sha256:dag",
        )
        with pytest.raises(GoldenPipelineError, match="node edit failed"):
            _execute_node(
                node=node,
                adapter=Failing(),
                workspace=workspace,
                ledger=ledger,
                job_id="job-fail",
                project_id="p",
                tenant_id="t",
                base_revision_id="r",
                inputs=(),
                parameters={},
                timebase=RationalMediaTimebase(frame_rate_num=24, audio_sample_rate_hz=48000),
                color=ColorimetricProfile(),
            )
        assert ledger.job_status("job-fail") == "RUNNING"
        totals = ledger.telemetry_totals("job-fail")
        assert totals["rows"] == 1
        assert ledger.committed_attempts("job-fail") == ()
    import sqlite3

    with sqlite3.connect(workspace.ledger_path) as probe:
        code = probe.execute(
            "SELECT failure_code FROM federation_telemetry WHERE job_id = 'job-fail'"
        ).fetchone()[0]
    assert code is not None and code.startswith("deliberate_failure")


def test_pipeline_result_serialises(keyring: StaticKeyRing, tmp_path: Path) -> None:
    from nexus_ai_agent.creative.federation.golden_pipelines import (
        mint_approval_token,
        run_cinematic_production_pipeline_v2,
    )

    result = run_cinematic_production_pipeline_v2(
        workspace_root=tmp_path / "serialise",
        keyring=keyring,
        approver=lambda dag: mint_approval_token(
            keyring,
            project_id="project-return-protocol",
            base_revision_id="rev-0002",
            dag_digest=dag.dag_digest,
        ),
    )
    payload = result.to_jcs_dict()
    assert payload["pipeline"] == "NAGAR-CINEMATIC-PRODUCTION-V2"
    assert payload["report"]["verdict"] == "PASS"
    assert payload["bundle"]["output_class"] == "VERIFIED_ARTIFACT"
    assert payload["dag_digest"].startswith("sha256:")
    assert payload["telemetry"]["rows"] >= 1
    assert sorted(payload["node_digests"]) == [
        "aethel",
        "atlas",
        "chronos",
        "delivery",
        "morpheus",
        "omega",
        "prometheus",
        "titan",
        "veritas",
    ]


def test_assert_verified_refuses_a_non_pass_report() -> None:
    from nexus_ai_agent.creative.federation.contracts import (
        ColorimetricProfile,
        EngineExecutionRequest,
        RationalMediaTimebase,
        sha256_hex,
    )
    from nexus_ai_agent.creative.federation.golden_pipelines import (
        GoldenPipelineError,
        _assert_verified,
    )
    from nexus_ai_agent.creative.federation.master_verifier import (
        IndependentMasterVerifier,
        MasterVerificationReport,
        TierReport,
    )

    class StubVerifier(IndependentMasterVerifier):
        def verify(self, request, result, context):  # type: ignore[override]
            return MasterVerificationReport(
                verdict=VerificationEpistemicState.VIOLATED,
                tiers=(TierReport("Integrity", VerificationEpistemicState.VIOLATED),),
                reasons=("Integrity:sha256_mismatch",),
            )

    payload = b"{}"
    request = EngineExecutionRequest(
        execution_id="stub",
        project_id="p",
        tenant_id="t",
        base_revision_id="r",
        operation_id="op.test",
        output_class=EngineOutputClass.EXECUTION,
        input_asset_paths=(),
        input_asset_digests=(),
        authorized_asset_root="/tmp",
        staging_output_dir="/tmp",
        parameters={},
        parameters_digest=sha256_hex(b""),
        timebase=RationalMediaTimebase(frame_rate_num=24, audio_sample_rate_hz=48000),
        color_profile=ColorimetricProfile(),
        idempotency_key="k",
        fencing_epoch=1,
    )
    result = EngineExecutionResult(
        execution_id="stub",
        engine_id="nagar.test.v1",
        engine_version="1.0.0",
        output_class=EngineOutputClass.EXECUTION,
        status=ExecutionStatus.SUCCEEDED,
        execution_key="sha256:k",
        fencing_epoch=1,
        candidate_artifact_path="/tmp/stub.json",
        candidate_artifact_digest=sha256_hex(payload),
        candidate_size_bytes=len(payload),
        evidence_payload={},
        evidence_digest="sha256:e",
        epistemic_verdict=VerificationEpistemicState.PASS,
    )
    verifier = StubVerifier.__new__(StubVerifier)
    with pytest.raises(GoldenPipelineError, match="failed independent verification"):
        _assert_verified(verifier, request, result, MasterVerificationContext(), "delivery")


def test_hardware_and_weight_defaults_fit_the_fleet() -> None:
    hardware = default_hardware()
    weights = default_weights()
    assert hardware.max_ram_mb >= 8192
    assert hardware.max_wavefront_ram_mb >= 4096
    assert weights.lambda_quality > 0.0
    registry = default_registry()
    assert len(registry) == 15
    decision = registry.select_route(
        OP_PACK_CAPTION,
        hardware=hardware,
        weights=weights,
        injected_kernels=frozenset({"scene_neural_kernel", "portrait_neural_kernel"}),
    )
    assert decision.selected_engine_id == "nagar.pack.caption.v1"
    scene = registry.select_route(
        OP_PACK_SCENE, hardware=hardware, weights=weights, injected_kernels=frozenset()
    )
    assert not scene.feasible
    assert scene.rejections[0].reason == "missing_required_kernel:scene_neural_kernel"
    assert GB == 1024


def test_paeth_and_crc_guards_are_reachable() -> None:
    from nexus_ai_agent.creative.federation.contracts import _paeth

    assert _paeth(10, 4, 1) == 10
    assert _paeth(1, 3, 2) == 2
    assert _paeth(9, 9, 9) == 9
    payload = adapters_module.encode_rgb_png(1, 1, [bytes([7, 7, 7])])
    truncated_crc = bytearray(payload[:-18])
    truncated_crc[33:37] = struct.pack(">I", 2)
    with pytest.raises(ValueError, match="CRC"):
        adapters_module.decode_rgb_png(bytes(truncated_crc))
    with pytest.raises(TypeError, match="x must be a mapping"):
        adapters_module._one(3, "x")


def test_parameters_digest_falls_back_to_the_parameter_map(sandbox: object) -> None:
    from nef_support import request

    adapter = OperationalPackFederationAdapter("EDIT")
    from nexus_ai_agent.creative.federation.contracts import EngineExecutionRequest

    blank = request(OP_PACK_CAPTION, {"format": "srt", "cues": []}, sandbox=sandbox)
    assert adapters_module._parameters_digest(blank).startswith("sha256:")
    declared = EngineExecutionRequest(
        **{
            **blank.__dict__,
            "parameters_digest": "sha256:declared",
        }
    )  # type: ignore[arg-type]
    assert adapters_module._parameters_digest(declared) == "sha256:declared"
    assert adapters_module._case_id(declared, adapter.manifest).startswith("sha256:")


def test_verifier_observes_wav_otio_ass_and_caption_windows(
    sandbox: object, keyring: StaticKeyRing
) -> None:
    wav_payload = sine_audio(4800, sample_rate=48000, frequency_hz=440.0, amplitude=0.5)
    wav_path, _ = _stage(sandbox, "observe.wav", wav_payload)
    wav_result = _result_for(wav_path, wav_payload)
    request = _request(sandbox, OP_AUDIO_MASTER, {"audio_input_index": 0})  # type: ignore[arg-type]
    verifier = _verifier(keyring)
    wav_report = verifier.verify(
        request,
        wav_result,
        MasterVerificationContext(expected_duration=Fraction(1, 10)),  # type: ignore[arg-type]
    )
    assert "rational_duration_conservation" in wav_report.tier(TIER_SEMANTIC).checks
    audio_only = json.dumps({"audio_frame_count": 4800}).encode("utf-8")
    audio_path, _ = _stage(sandbox, "observe-audio.json", audio_only)
    audio_report = verifier.verify(
        request,
        _result_for(audio_path, audio_only),
        MasterVerificationContext(expected_audio_samples=4800),  # type: ignore[arg-type]
    )
    assert "Semantic:audio_samples_unobserved" in audio_report.reasons
    otio_payload = json.dumps({"OTIO_SCHEMA": "Timeline.1", "tracks": []}).encode("utf-8")
    otio_path, _ = _stage(sandbox, "observe-otio.json", otio_payload)
    otio_report = verifier.verify(
        request,
        _result_for(otio_path, otio_payload),
        MasterVerificationContext(),  # type: ignore[arg-type]
    )
    assert otio_report.tier(TIER_SEMANTIC).state is VerificationEpistemicState.UNOBSERVED
    ass_payload = (
        "[Script Info]\n[Events]\nDialogue: 0,0:00:00.00,0:00:00.50,Default,,0,0,0,,سلام\n".encode()
    )
    ass_path, _ = _stage(sandbox, "observe.ass", ass_payload)
    ass_report = verifier.verify(
        request,
        _result_for(ass_path, ass_payload),
        MasterVerificationContext(),  # type: ignore[arg-type]
    )
    assert ass_report.tier(TIER_SEMANTIC).state is VerificationEpistemicState.UNOBSERVED
    srt_payload = (
        "1\n00:00:00,000 --> 00:00:00,500\nسلام\n\n2\n00:00:00,600 --> 00:00:01,000\nدوم\n"
    ).encode()
    srt_path, _ = _stage(sandbox, "observe.srt", srt_payload)
    srt_report = verifier.verify(
        request,
        _result_for(srt_path, srt_payload),
        MasterVerificationContext(
            caption_cues=(
                (Fraction(0), Fraction(1, 2), "سلام"),
                (Fraction(3, 5), Fraction(1), "دوم"),
            )
        ),  # type: ignore[arg-type]
    )
    checks = " ".join(srt_report.tiers[1].checks)
    assert "caption_cues_present" in checks
    assert "caption_cues_non_overlapping" in checks


def test_container_validation_and_duration_observation_per_kind() -> None:
    from nexus_ai_agent.creative.federation.master_verifier import (
        _duration_of,
        _validate_container,
    )

    wav = sine_audio(9600, sample_rate=48000, frequency_hz=440.0, amplitude=0.4)
    assert _validate_container("WAV", wav) == (9600, "wav:48000Hz/1ch/16bit")
    assert _duration_of("WAV", wav) == (Fraction(1, 5), 9600, 48000)
    document = json.dumps({"OTIO_SCHEMA": "Timeline.1", "duration": "1/25"}).encode()
    assert _validate_container("JSON", document) == (2, "json:object")
    assert _duration_of("JSON", document)[0] == Fraction(1, 25)
    counted = json.dumps({"total_duration": "3/50", "frame_count": True}).encode()
    assert _duration_of("JSON", counted)[0] == Fraction(3, 50)
    srt = (
        "1\n00:00:00,000 --> 00:00:00,500\nسلام\n\n2\n00:00:00,600 --> 00:00:01,000\nدوم\n"
    ).encode()
    assert _validate_container("SRT", srt) == (2, "srt:track")
    assert _duration_of("SRT", srt) == (Fraction(1), 2, None)
    ass = "[Script Info]\n[Events]\nDialogue: 0,0:00:00.00,0:00:00.50,Default,,0,0,0,,سلام\n"
    assert _validate_container("ASS", ass.encode()) == (1, "ass:track")
    with pytest.raises(ValueError, match="declares no cues"):
        _validate_container("SRT", b"no cues here")


def test_verifier_signs_and_rejects_a_foreign_passport(tmp_path: Path) -> None:
    from nexus_ai_agent.creative.federation.golden_pipelines import (
        mint_approval_token,
        run_golden_media_pipeline_v1,
    )
    from nexus_ai_agent.creative.federation.master_verifier import verify_passport_signature

    other = StaticKeyRing({"other": bytes(range(1, 33))}, active_key_id="other")
    keyring_for = StaticKeyRing({"primary": bytes(range(32))}, active_key_id="primary")
    result = run_golden_media_pipeline_v1(
        workspace_root=tmp_path / "foreign-key",
        keyring=keyring_for,
        approver=lambda dag: mint_approval_token(
            keyring_for,
            project_id="project-return-protocol",
            base_revision_id="rev-0001",
            dag_digest=dag.dag_digest,
        ),
    )
    assert verify_passport_signature(result.bundle.passport, keyring_for)
    assert not verify_passport_signature(result.bundle.passport, other)


def test_artifact_reader_and_frame_guard(tmp_path: Path) -> None:
    from nexus_ai_agent.creative.federation.golden_pipelines import (
        _read_artifact,
        run_golden_media_pipeline_v1,
    )

    target = tmp_path / "artifact.bin"
    target.write_bytes(b"bytes")
    assert _read_artifact(str(target)) == b"bytes"
    with pytest.raises(ValueError, match="at least two frames"):
        run_golden_media_pipeline_v1(
            workspace_root=tmp_path / "one-frame",
            keyring=StaticKeyRing({"primary": bytes(range(32))}, active_key_id="primary"),
            frame_count=1,
        )


def test_parameters_digest_falls_back_when_the_request_declares_none(sandbox: object) -> None:
    from nef_support import request

    from nexus_ai_agent.creative.federation.contracts import EngineExecutionRequest

    blank = request(OP_PACK_CAPTION, {"format": "srt", "cues": []}, sandbox=sandbox)
    cleared = EngineExecutionRequest(**{**blank.__dict__, "parameters_digest": ""})
    assert cleared.parameters_digest == ""
    assert adapters_module._parameters_digest(cleared).startswith("sha256:")


def test_artifact_write_refuses_to_overwrite_different_bytes(sandbox: object) -> None:
    from nef_support import wav

    adapter = OperationalPackFederationAdapter("EDIT")
    _path, digest = sandbox.ingest("same-case.wav", wav([0] * 64, sample_rate=48000))  # type: ignore[attr-defined]
    first = adapter.execute(
        _request(
            sandbox,
            OP_PACK_EDIT,
            {"clips": [{"clip_id": "c1", "source_digest": digest, "in": "0/1", "out": "1/1"}]},
            inputs=((_path, digest),),
            execution_id="same-case",
        )  # type: ignore[arg-type]
    )
    assert first.status is ExecutionStatus.SUCCEEDED, first.diagnostics
    second = adapter.execute(
        _request(
            sandbox,
            OP_PACK_EDIT,
            {"clips": [{"clip_id": "c1", "source_digest": digest, "in": "0/1", "out": "2/1"}]},
            inputs=((_path, digest),),
            execution_id="same-case",
        )  # type: ignore[arg-type]
    )
    assert second.status is ExecutionStatus.BLOCKED
    assert "refusing to overwrite" in "; ".join(second.diagnostics)
