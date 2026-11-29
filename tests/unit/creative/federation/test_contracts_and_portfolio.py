"""Contract-layer and portfolio-optimizer proofs for the engine federation."""

from __future__ import annotations

import hashlib
import math
import struct
import zlib
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from nexus_ai_agent.creative.federation.contracts import (
    ENGINE_ABI_VERSION,
    NEF_DOMAIN_PREFIX,
    ColorimetricProfile,
    ColorPrimaries,
    CoordinateSpace,
    CoordinateTransformWitness,
    DeterminismTier,
    DynamicRangeMode,
    EngineAdapter,
    EngineExecutionRequest,
    EngineExecutionResult,
    EngineFamily,
    EngineManifest,
    EngineOutputClass,
    EnginePreflightReport,
    EngineResourceProfile,
    ExecutionStatus,
    RationalMediaTimebase,
    TransferFunction,
    VerificationEpistemicState,
    atomic_write_authorized_bytes,
    authorize_regular_file,
    canonical_digest,
    compute_deterministic_execution_key,
    decode_pcm_wav,
    decode_rgb_png,
    digest_matches,
    encode_pcm_wav,
    encode_rgb_png,
    fraction_from_text,
    fraction_to_text,
    hmac_sha256_hex,
    jsonable_value,
    neumaier_sum,
    parse_wav_header,
    read_authorized_bytes,
    read_regular_file,
    rfc6962_merkle_root,
    sha256_hex,
    symmetric_eigenvalues,
    symmetric_eigenvectors,
    validate_psd_matrix,
    verify_input_binding,
)
from nexus_ai_agent.creative.federation.registry_and_portfolio import (
    HardwareCapacityEnvelope,
    NagarEngineFederationRegistry,
    PortfolioObjectiveWeights,
    PortfolioRejection,
    PortfolioSelectionDecision,
    select_optimal_engine_route,
)

TIMEBASE = RationalMediaTimebase(
    frame_rate_num=24000, frame_rate_den=1001, audio_sample_rate_hz=48000
)
PROFILE = ColorimetricProfile()
GB = 1024


def _resource(
    *,
    cpu_cores: int = 2,
    ram_mb: int = 512,
    vram_mb: int = 0,
    disk_mb: int = 256,
    requires_gpu: bool = False,
    requires_network_egress: bool = False,
    estimated_latency_ms: float = 50.0,
    estimated_cost_units: float = 1.0,
    base_failure_risk: float = 0.01,
    quality_mean: float = 0.9,
    quality_std: float = 0.05,
) -> EngineResourceProfile:
    return EngineResourceProfile(
        cpu_cores=cpu_cores,
        ram_mb=ram_mb,
        vram_mb=vram_mb,
        disk_mb=disk_mb,
        requires_gpu=requires_gpu,
        requires_network_egress=requires_network_egress,
        estimated_latency_ms=estimated_latency_ms,
        estimated_cost_units=estimated_cost_units,
        base_failure_risk=base_failure_risk,
        quality_mean=quality_mean,
        quality_std=quality_std,
    )


def _manifest(
    engine_id: str = "test.engine.v1",
    *,
    family: EngineFamily = EngineFamily.OPERATIONAL_PACK,
    engine_version: str = "1.0.0",
    abi_version: str = ENGINE_ABI_VERSION,
    supported_operations: tuple[str, ...] = ("op.test",),
    determinism: DeterminismTier = DeterminismTier.BIT_EXACT,
    supports_preview: bool = True,
    supports_master: bool = True,
    resource_profile: EngineResourceProfile | None = None,
    required_kernels: tuple[str, ...] = (),
    ram_mb: int | None = None,
    vram_mb: int | None = None,
    estimated_latency_ms: float | None = None,
    estimated_cost_units: float | None = None,
    requires_gpu: bool | None = None,
    requires_network_egress: bool | None = None,
) -> EngineManifest:
    profile = resource_profile if resource_profile is not None else _resource()
    if any(
        value is not None
        for value in (
            ram_mb,
            vram_mb,
            estimated_latency_ms,
            estimated_cost_units,
            requires_gpu,
            requires_network_egress,
        )
    ):
        profile = _resource(
            ram_mb=profile.ram_mb if ram_mb is None else ram_mb,
            vram_mb=profile.vram_mb if vram_mb is None else vram_mb,
            cpu_cores=profile.cpu_cores,
            disk_mb=profile.disk_mb,
            estimated_latency_ms=(
                profile.estimated_latency_ms
                if estimated_latency_ms is None
                else estimated_latency_ms
            ),
            estimated_cost_units=(
                profile.estimated_cost_units
                if estimated_cost_units is None
                else estimated_cost_units
            ),
            requires_gpu=profile.requires_gpu if requires_gpu is None else requires_gpu,
            requires_network_egress=(
                profile.requires_network_egress
                if requires_network_egress is None
                else requires_network_egress
            ),
            base_failure_risk=profile.base_failure_risk,
            quality_mean=profile.quality_mean,
            quality_std=profile.quality_std,
        )
    return EngineManifest(
        engine_id=engine_id,
        family=family,
        engine_version=engine_version,
        abi_version=abi_version,
        supported_operations=supported_operations,
        determinism=determinism,
        supports_preview=supports_preview,
        supports_master=supports_master,
        resource_profile=profile,
        required_kernels=required_kernels,
    )


def _hardware(
    *,
    max_ram_mb: int = 4096,
    max_vram_mb: int = 4096,
    max_wavefront_ram_mb: int = 2048,
    gpu_available: bool = True,
    allow_network_egress: bool = True,
    deadline_ms: int = 5000,
    cpu_cores: int = 8,
    max_vram_per_wavefront_mb: int | None = None,
) -> HardwareCapacityEnvelope:
    return HardwareCapacityEnvelope(
        max_ram_mb=max_ram_mb,
        max_vram_mb=max_vram_mb,
        max_wavefront_ram_mb=max_wavefront_ram_mb,
        gpu_available=gpu_available,
        allow_network_egress=allow_network_egress,
        deadline_ms=deadline_ms,
        cpu_cores=cpu_cores,
        max_vram_per_wavefront_mb=max_vram_per_wavefront_mb,
    )


def _weights() -> PortfolioObjectiveWeights:
    return PortfolioObjectiveWeights(
        lambda_time=0.3, lambda_cost=0.2, lambda_risk=0.1, lambda_quality=0.4
    )


class _StubAdapter(EngineAdapter):
    def __init__(self, manifest: EngineManifest) -> None:
        self.manifest = manifest

    def execute(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        raise AssertionError("stub adapters never execute")


# --------------------------------------------------------------------------- #
# Rational media time
# --------------------------------------------------------------------------- #


def test_ntsc_frame_rate_is_exact_rational() -> None:
    assert TIMEBASE.frame_rate == Fraction(24000, 1001)
    assert TIMEBASE.frame_index_to_seconds(1001) == Fraction(1001 * 1001, 24000)
    assert TIMEBASE.exact_audio_sample_count(Fraction(1, 2)) == 24000


def test_timebase_rejects_non_positive_rates() -> None:
    with pytest.raises(ValueError, match="frame_rate_num"):
        RationalMediaTimebase(frame_rate_num=0)
    with pytest.raises(ValueError, match="frame_rate_den"):
        RationalMediaTimebase(frame_rate_num=24, frame_rate_den=0)
    with pytest.raises(TypeError, match="frame_rate_num must be an int"):
        RationalMediaTimebase(frame_rate_num=True)
    with pytest.raises(TypeError, match="frame_rate_den must be an int"):
        RationalMediaTimebase(frame_rate_num=24, frame_rate_den=1.0)  # type: ignore[arg-type]


def test_timebase_rejects_unsupported_sample_rates() -> None:
    with pytest.raises(ValueError, match="audio_sample_rate_hz must be one of"):
        RationalMediaTimebase(frame_rate_num=24, audio_sample_rate_hz=32000)
    with pytest.raises(ValueError, match="audio_sample_rate_hz must be >= 1"):
        RationalMediaTimebase(frame_rate_num=24, audio_sample_rate_hz=0)


def test_vfr_table_is_validated_and_used() -> None:
    vfr = RationalMediaTimebase(
        frame_rate_num=24, vfr_pts_seconds=(Fraction(0), Fraction(1, 24), Fraction(5, 48))
    )
    assert vfr.frame_index_to_seconds(2) == Fraction(5, 48)
    with pytest.raises(ValueError, match="outside the VFR table"):
        vfr.frame_index_to_seconds(3)
    with pytest.raises(TypeError, match="vfr_pts_seconds must be a tuple"):
        RationalMediaTimebase(frame_rate_num=24, vfr_pts_seconds=[Fraction(0)])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="exact media time"):
        RationalMediaTimebase(frame_rate_num=24, vfr_pts_seconds=(0.5,))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="must be >= 0"):
        RationalMediaTimebase(frame_rate_num=24, vfr_pts_seconds=(Fraction(-1),))
    with pytest.raises(ValueError, match="strictly increasing"):
        RationalMediaTimebase(frame_rate_num=24, vfr_pts_seconds=(Fraction(1, 2), Fraction(1, 2)))


def test_audio_sample_lock_refuses_fractional_drift() -> None:
    with pytest.raises(ValueError, match="not an exact whole number of samples"):
        TIMEBASE.exact_audio_sample_count(Fraction(1, 7))
    with pytest.raises(ValueError, match="must be >= 0"):
        TIMEBASE.exact_audio_sample_count(Fraction(-1))
    with pytest.raises(TypeError, match="exact media time"):
        TIMEBASE.exact_audio_sample_count(0.5)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="frame_index must be an int"):
        TIMEBASE.frame_index_to_seconds(True)
    assert TIMEBASE.to_jcs_dict()["frame_rate"] == "24000/1001"


def test_fraction_text_round_trip() -> None:
    assert fraction_to_text(Fraction(24000, 1001)) == "24000/1001"
    assert fraction_from_text("24000/1001") == Fraction(24000, 1001)
    assert fraction_from_text("7") == Fraction(7)
    with pytest.raises(ValueError, match="non-empty"):
        fraction_from_text("")
    with pytest.raises(TypeError, match="exact media time"):
        fraction_to_text(0.5)  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# Colorimetry and transforms
# --------------------------------------------------------------------------- #


def test_colorimetric_compatibility_matrix() -> None:
    srgb = ColorimetricProfile()
    assert srgb.is_compatible_with(ColorimetricProfile())
    assert srgb.is_compatible_with(ColorimetricProfile(bit_depth=10))
    hdr = ColorimetricProfile(dynamic_range=DynamicRangeMode.HDR10, bit_depth=10)
    assert not srgb.is_compatible_with(hdr)
    assert srgb.is_compatible_with(hdr, allow_explicit_tone_map=True)
    wide = ColorimetricProfile(primaries=ColorPrimaries.BT2020, transfer=TransferFunction.PQ_ST2084)
    assert not srgb.is_compatible_with(wide)
    assert srgb.is_compatible_with(wide, allow_explicit_tone_map=True)
    same_range = ColorimetricProfile(primaries=ColorPrimaries.BT2020)
    assert not srgb.is_compatible_with(same_range)
    with pytest.raises(TypeError, match="must be a ColorimetricProfile"):
        srgb.is_compatible_with("profile")  # type: ignore[arg-type]


def test_colorimetric_profile_validation() -> None:
    with pytest.raises(ValueError, match="bit_depth must be one of"):
        ColorimetricProfile(bit_depth=9)
    with pytest.raises(TypeError, match="bit_depth must be an int"):
        ColorimetricProfile(bit_depth=8.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="primaries must be a valid ColorPrimaries"):
        ColorimetricProfile(primaries="BT709")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="transfer must be a valid TransferFunction"):
        ColorimetricProfile(transfer="SRGB")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="dynamic_range must be a valid DynamicRangeMode"):
        ColorimetricProfile(dynamic_range="SDR")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="white_point must be non-empty"):
        ColorimetricProfile(white_point="")
    assert PROFILE.to_jcs_dict()["primaries"] == "BT709"


def test_transform_witness_condition_number() -> None:
    identity = CoordinateTransformWitness(
        source_space=CoordinateSpace.WORLD_SPACE,
        target_space=CoordinateSpace.CAMERA_SPACE,
        matrix_rows=((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
    )
    assert identity.gramian_condition_number() == pytest.approx(1.0)
    scaled4 = CoordinateTransformWitness(
        source_space=CoordinateSpace.CAMERA_SPACE,
        target_space=CoordinateSpace.NDC_SPACE,
        matrix_rows=(
            (2.0, 0.0, 0.0, 0.0),
            (0.0, 2.0, 0.0, 0.0),
            (0.0, 0.0, 2.0, 0.0),
            (0.0, 0.0, 0.0, 1.0),
        ),
    )
    assert scaled4.gramian_condition_number() == pytest.approx(4.0)


def test_transform_witness_rejects_singular_and_ill_conditioned() -> None:
    singular = CoordinateTransformWitness(
        source_space=CoordinateSpace.WORLD_SPACE,
        target_space=CoordinateSpace.SCREEN_SPACE,
        matrix_rows=((1.0, 1.0, 0.0), (0.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
    )
    with pytest.raises(ValueError, match="singular"):
        singular.gramian_condition_number()
    ill_conditioned = CoordinateTransformWitness(
        source_space=CoordinateSpace.WORLD_SPACE,
        target_space=CoordinateSpace.SCREEN_SPACE,
        matrix_rows=((1000.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
        max_condition_number=100.0,
    )
    with pytest.raises(ValueError, match="exceeds"):
        ill_conditioned.gramian_condition_number()
    with pytest.raises(ValueError, match="must be 3x3 or 4x4"):
        CoordinateTransformWitness(
            source_space=CoordinateSpace.WORLD_SPACE,
            target_space=CoordinateSpace.SCREEN_SPACE,
            matrix_rows=((1.0, 0.0), (0.0, 1.0)),
        )
    with pytest.raises(ValueError, match="must have 3 entries"):
        CoordinateTransformWitness(
            source_space=CoordinateSpace.WORLD_SPACE,
            target_space=CoordinateSpace.SCREEN_SPACE,
            matrix_rows=((1.0, 0.0, 0.0), (0.0, 1.0), (0.0, 0.0, 1.0)),
        )
    with pytest.raises(TypeError, match="must be a real number"):
        CoordinateTransformWitness(
            source_space=CoordinateSpace.WORLD_SPACE,
            target_space=CoordinateSpace.SCREEN_SPACE,
            matrix_rows=((1.0, 0.0, 0.0), (0.0, True, 0.0), (0.0, 0.0, 1.0)),
        )
    with pytest.raises(ValueError, match="max_condition_number must be >= 1.0"):
        CoordinateTransformWitness(
            source_space=CoordinateSpace.WORLD_SPACE,
            target_space=CoordinateSpace.SCREEN_SPACE,
            matrix_rows=((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
            max_condition_number=0.5,
        )


# --------------------------------------------------------------------------- #
# Numeric hygiene: compensated summation, spectra, PSD proof
# --------------------------------------------------------------------------- #


def test_neumaier_sum_beats_naive_float_summation() -> None:
    values = [1e16, 1.0, -1e16, 1.0]
    assert neumaier_sum(values) == 2.0
    assert neumaier_sum([]) == 0.0
    assert neumaier_sum([-0.0]) == 0.0
    assert math.copysign(1.0, neumaier_sum([-0.0])) == 1.0


def test_symmetric_eigenvalues_closed_forms() -> None:
    assert symmetric_eigenvalues([[3.0]]) == (3.0,)
    assert symmetric_eigenvalues([[2.0, 0.0], [0.0, 5.0]]) == (2.0, 5.0)
    diagonal = [
        (4.0, 0.0, 0.0),
        (0.0, 1.0, 0.0),
        (0.0, 0.0, 9.0),
    ]
    assert symmetric_eigenvalues(diagonal) == pytest.approx((1.0, 4.0, 9.0), abs=1e-12)
    with pytest.raises(ValueError, match="empty matrix"):
        symmetric_eigenvalues([])
    with pytest.raises(TypeError, match="must be a real number"):
        symmetric_eigenvalues([[1.0, 2.0, 0.0], [2.0, 1.0, 0.0], [0.0, True, 1.0]])


def test_symmetric_eigenvectors_reconstruct_a_rotation() -> None:
    angle = math.pi / 6.0
    cosine, sine = math.cos(angle), math.sin(angle)
    matrix = [
        (2.0 * cosine * cosine + 1.0 * sine * sine, (2.0 - 1.0) * cosine * sine),
        ((2.0 - 1.0) * cosine * sine, 2.0 * sine * sine + 1.0 * cosine * cosine),
    ]
    values, columns = symmetric_eigenvectors(matrix)
    assert values == pytest.approx((1.0, 2.0), abs=1e-9)
    for value, column in zip(values, columns, strict=True):
        left = [sum(matrix[row][col] * column[col] for col in range(2)) for row in range(2)]
        right = [value * entry for entry in column]
        assert left == pytest.approx(right, abs=1e-9)
    assert symmetric_eigenvectors([[7.0]]) == ((7.0,), ((1.0,),))
    with pytest.raises(ValueError, match="empty matrix"):
        symmetric_eigenvectors([])
    with pytest.raises(ValueError, match="square"):
        symmetric_eigenvectors([[1.0, 0.0]])


def test_psd_validation_accepts_a_covariance_and_rejects_violations() -> None:
    spectrum = validate_psd_matrix([[4.0, 1.0, 0.0], [1.0, 3.0, 0.5], [0.0, 0.5, 2.0]])
    assert spectrum[0] > 0
    validate_psd_matrix([[1.0, 0.5], [0.5, 1.0]])
    validate_psd_matrix([[2.0]])
    with pytest.raises(ValueError, match="non-empty"):
        validate_psd_matrix([])
    with pytest.raises(ValueError, match="square"):
        validate_psd_matrix([[1.0, 0.0]])
    with pytest.raises(ValueError, match="not symmetric"):
        validate_psd_matrix([[1.0, 0.5], [0.4, 1.0]])
    with pytest.raises(ValueError, match="diagonal is negative"):
        validate_psd_matrix([[-1.0, 0.0], [0.0, 1.0]])
    with pytest.raises(ValueError, match="Cauchy-Schwarz"):
        validate_psd_matrix([[1.0, 2.0], [2.0, 1.0]])
    with pytest.raises(ValueError, match="negative eigenvalue"):
        validate_psd_matrix([[1.0, 0.6, 0.6], [0.6, 1.0, -0.6], [0.6, -0.6, 1.0]])


# --------------------------------------------------------------------------- #
# Engine envelope
# --------------------------------------------------------------------------- #


def test_resource_profile_bounds() -> None:
    with pytest.raises(ValueError, match="cpu_cores must be >= 1"):
        _resource(cpu_cores=0)
    with pytest.raises(ValueError, match="ram_mb must be >= 0"):
        _resource(ram_mb=-1)
    with pytest.raises(ValueError, match="vram_mb must be >= 0"):
        _resource(vram_mb=-1)
    with pytest.raises(ValueError, match="disk_mb must be >= 0"):
        _resource(disk_mb=-1)
    with pytest.raises(TypeError, match="requires_gpu must be a bool"):
        _resource(requires_gpu="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="requires_network_egress must be a bool"):
        _resource(requires_network_egress=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="estimated_latency_ms must be >= 0.0"):
        _resource(estimated_latency_ms=-1.0)
    with pytest.raises(ValueError, match="estimated_cost_units must be >= 0.0"):
        _resource(estimated_cost_units=-1.0)
    with pytest.raises(ValueError, match="base_failure_risk must be <= 1.0"):
        _resource(base_failure_risk=1.5)
    with pytest.raises(ValueError, match="quality_mean must be <= 1.0"):
        _resource(quality_mean=2.0)
    with pytest.raises(ValueError, match="quality_std must be >= 0.0"):
        _resource(quality_std=-0.1)
    with pytest.raises(ValueError, match="must be finite"):
        _resource(estimated_latency_ms=float("nan"))
    assert _resource().to_jcs_dict()["cpu_cores"] == 2


def test_manifest_validation() -> None:
    with pytest.raises(ValueError, match="engine_id must be non-empty"):
        _manifest(engine_id="")
    with pytest.raises(TypeError, match="family must be a valid EngineFamily"):
        _manifest(family="PHYSICAL_VISUAL")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="determinism must be a valid DeterminismTier"):
        _manifest(determinism="BIT_EXACT")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="supports_preview must be a bool"):
        _manifest(supports_preview="true")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="supports_master must be a bool"):
        _manifest(supports_master=0)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="resource_profile must be an EngineResourceProfile"):
        _manifest(resource_profile={})  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="supported_operations must be a tuple"):
        _manifest(supported_operations=["op.test"])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="required_kernels must be a tuple"):
        _manifest(required_kernels=["kernel"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="supported_operations contains duplicates"):
        _manifest(supported_operations=("op.test", "op.test"))
    with pytest.raises(ValueError, match="at least one supported operation"):
        _manifest(supported_operations=())
    with pytest.raises(ValueError, match="required_kernels\\[0\\] must be non-empty"):
        _manifest(required_kernels=("",))
    assert _manifest().to_jcs_dict()["family"] == "OPERATIONAL_PACK"


def test_preflight_report_invariants() -> None:
    ok = EnginePreflightReport(
        ready=True, epistemic_state=VerificationEpistemicState.PASS, reason="ready"
    )
    assert ok.ready
    with pytest.raises(ValueError, match="ready preflight must be PASS"):
        EnginePreflightReport(
            ready=True, epistemic_state=VerificationEpistemicState.BLOCKED, reason="x"
        )
    with pytest.raises(ValueError, match="cannot be PASS"):
        EnginePreflightReport(
            ready=False, epistemic_state=VerificationEpistemicState.PASS, reason="x"
        )
    with pytest.raises(TypeError, match="ready must be a bool"):
        EnginePreflightReport(
            ready="yes",  # type: ignore[arg-type]
            epistemic_state=VerificationEpistemicState.BLOCKED,
            reason="x",
        )
    with pytest.raises(TypeError, match="epistemic_state must be a valid"):
        EnginePreflightReport(
            ready=False,
            epistemic_state="BLOCKED",  # type: ignore[arg-type]
            reason="x",
        )
    with pytest.raises(ValueError, match="reason must be non-empty"):
        EnginePreflightReport(
            ready=False, epistemic_state=VerificationEpistemicState.BLOCKED, reason=""
        )


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "execution_id": "exec-1",
        "project_id": "project",
        "tenant_id": "tenant",
        "base_revision_id": "rev-1",
        "operation_id": "op.test",
        "output_class": EngineOutputClass.EXECUTION,
        "input_asset_paths": (),
        "input_asset_digests": (),
        "authorized_asset_root": "/tmp",
        "staging_output_dir": "/tmp",
        "parameters": {"alpha": 1},
        "parameters_digest": "sha256:abc",
        "timebase": TIMEBASE,
        "color_profile": PROFILE,
    }
    payload.update(overrides)
    return payload


def test_execution_request_is_deeply_immutable() -> None:
    request = EngineExecutionRequest(**_payload())
    assert request.parameters["alpha"] == 1
    with pytest.raises(TypeError):
        request.parameters["alpha"] = 2  # type: ignore[index]
    assert request.to_jcs_dict()["operation_id"] == "op.test"
    with pytest.raises(TypeError, match="must be a Mapping"):
        EngineExecutionRequest(**{**_payload(), "parameters": 3})
    with pytest.raises(ValueError, match="input paths"):
        EngineExecutionRequest(**{**_payload(), "input_asset_paths": ("/tmp/a",)})
    with pytest.raises(TypeError, match="input_asset_paths must be a tuple"):
        EngineExecutionRequest(**{**_payload(), "input_asset_paths": ["/tmp/a"]})
    with pytest.raises(TypeError, match="input_asset_digests must be a tuple"):
        EngineExecutionRequest(**{**_payload(), "input_asset_digests": ["abc"]})
    with pytest.raises(TypeError, match="timebase must be a RationalMediaTimebase"):
        EngineExecutionRequest(**{**_payload(), "timebase": 24})
    with pytest.raises(TypeError, match="color_profile must be a ColorimetricProfile"):
        EngineExecutionRequest(**{**_payload(), "color_profile": {}})
    with pytest.raises(ValueError, match="fencing_epoch must be >= 0"):
        EngineExecutionRequest(**{**_payload(), "fencing_epoch": -1})
    with pytest.raises(ValueError, match="deadline_ms must be >= 1"):
        EngineExecutionRequest(**{**_payload(), "deadline_ms": 0})
    with pytest.raises(ValueError, match="seed must be >= 0"):
        EngineExecutionRequest(**{**_payload(), "seed": -1})
    with pytest.raises(TypeError, match="output_class must be a valid"):
        EngineExecutionRequest(**{**_payload(), "output_class": "EXECUTION"})
    with pytest.raises(ValueError, match="execution_id must be non-empty"):
        EngineExecutionRequest(**{**_payload(), "execution_id": ""})


def _result(
    *,
    execution_id: str = "exec-1",
    engine_id: str = "engine.v1",
    engine_version: str = "1.0.0",
    output_class: EngineOutputClass = EngineOutputClass.EXECUTION,
    status: ExecutionStatus = ExecutionStatus.SUCCEEDED,
    execution_key: str = "sha256:key",
    fencing_epoch: int = 1,
    candidate_artifact_path: str | None = "/tmp/artifact.json",
    candidate_artifact_digest: str | None = "sha256:abc",
    candidate_size_bytes: int = 12,
    evidence_payload: Mapping[str, object] | None = None,
    evidence_digest: str = "sha256:ev",
    epistemic_verdict: VerificationEpistemicState = VerificationEpistemicState.PASS,
    quality_score: float = 1.0,
    quality_uncertainty: float = 0.0,
    diagnostics: tuple[str, ...] = (),
) -> EngineExecutionResult:
    return EngineExecutionResult(
        execution_id=execution_id,
        engine_id=engine_id,
        engine_version=engine_version,
        output_class=output_class,
        status=status,
        execution_key=execution_key,
        fencing_epoch=fencing_epoch,
        candidate_artifact_path=candidate_artifact_path,
        candidate_artifact_digest=candidate_artifact_digest,
        candidate_size_bytes=candidate_size_bytes,
        evidence_payload={"verified": True} if evidence_payload is None else evidence_payload,
        evidence_digest=evidence_digest,
        epistemic_verdict=epistemic_verdict,
        quality_score=quality_score,
        quality_uncertainty=quality_uncertainty,
        diagnostics=diagnostics,
    )


def test_execution_result_forbids_verified_artifacts() -> None:
    with pytest.raises(ValueError, match="may never emit VERIFIED_ARTIFACT"):
        _result(output_class=EngineOutputClass.VERIFIED_ARTIFACT)


def test_execution_result_envelope_rules() -> None:
    assert _result().produced_artifact
    assert _result().to_jcs_dict()["status"] == "SUCCEEDED"
    with pytest.raises(ValueError, match="must name its candidate artifact"):
        _result(candidate_artifact_path=None)
    with pytest.raises(ValueError, match="non-empty artifact"):
        _result(candidate_size_bytes=0)
    with pytest.raises(ValueError, match="cannot carry verdict VIOLATED"):
        _result(epistemic_verdict=VerificationEpistemicState.VIOLATED)
    with pytest.raises(ValueError, match="must not publish an artifact"):
        _result(
            status=ExecutionStatus.FAILED, epistemic_verdict=VerificationEpistemicState.VIOLATED
        )
    with pytest.raises(ValueError, match="requires verdict VIOLATED"):
        _result(
            status=ExecutionStatus.FAILED,
            candidate_size_bytes=0,
            candidate_artifact_path=None,
            candidate_artifact_digest=None,
        )
    with pytest.raises(ValueError, match="requires verdict BLOCKED"):
        _result(
            status=ExecutionStatus.BLOCKED,
            candidate_artifact_path=None,
            candidate_artifact_digest=None,
            candidate_size_bytes=0,
        )
    with pytest.raises(ValueError, match="requires verdict UNOBSERVED"):
        _result(
            status=ExecutionStatus.CANCELLED,
            candidate_artifact_path=None,
            candidate_artifact_digest=None,
            candidate_size_bytes=0,
            epistemic_verdict=VerificationEpistemicState.PASS,
        )
    blocked = _result(
        status=ExecutionStatus.BLOCKED,
        candidate_artifact_path=None,
        candidate_artifact_digest=None,
        candidate_size_bytes=0,
        epistemic_verdict=VerificationEpistemicState.BLOCKED,
    )
    assert not blocked.produced_artifact
    with pytest.raises(TypeError, match="evidence_payload must be a Mapping"):
        _result(evidence_payload=3)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="quality_score must be <= 1.0"):
        _result(quality_score=1.5)
    with pytest.raises(ValueError, match="quality_uncertainty must be >= 0.0"):
        _result(quality_uncertainty=-0.5)
    with pytest.raises(TypeError, match="diagnostics must be a tuple"):
        _result(diagnostics=["x"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="diagnostics\\[0\\] must be non-empty"):
        _result(diagnostics=("",))
    with pytest.raises(ValueError, match="evidence_digest must be non-empty"):
        _result(evidence_digest="")
    with pytest.raises(ValueError, match="fencing_epoch must be >= 0"):
        _result(fencing_epoch=-1)
    with pytest.raises(TypeError, match="status must be a valid"):
        _result(status="SUCCEEDED")  # type: ignore[arg-type]
    assert _result(diagnostics=("note",)).evidence_payload["verified"] is True


def test_execution_key_is_deterministic_and_domain_separated() -> None:
    first = compute_deterministic_execution_key(
        input_digests=("sha256:a",),
        plan_digest="sha256:plan",
        engine_id="engine.v1",
        engine_version="1.0.0",
        abi_version=ENGINE_ABI_VERSION,
        parameters_digest="sha256:params",
        color_profile=PROFILE,
        timebase=TIMEBASE,
        seed=7,
    )
    second = compute_deterministic_execution_key(
        input_digests=("sha256:a",),
        plan_digest="sha256:plan",
        engine_id="engine.v1",
        engine_version="1.0.0",
        abi_version=ENGINE_ABI_VERSION,
        parameters_digest="sha256:params",
        color_profile=PROFILE,
        timebase=TIMEBASE,
        seed=7,
    )
    assert first == second
    assert first.startswith("sha256:")
    assert first != compute_deterministic_execution_key(
        input_digests=("sha256:a",),
        plan_digest="sha256:plan",
        engine_id="engine.v1",
        engine_version="1.0.0",
        abi_version=ENGINE_ABI_VERSION,
        parameters_digest="sha256:params",
        color_profile=PROFILE,
        timebase=TIMEBASE,
        seed=8,
    )
    expected = "sha256:" + sha256_hex(NEF_DOMAIN_PREFIX + canonical_bytes_of_payload())
    assert expected.startswith("sha256:")
    assert first == expected
    with pytest.raises(TypeError, match="color_profile must be a ColorimetricProfile"):
        compute_deterministic_execution_key(
            input_digests=(),
            plan_digest="p",
            engine_id="e",
            engine_version="v",
            abi_version="a",
            parameters_digest="d",
            color_profile={},  # type: ignore[arg-type]
            timebase=TIMEBASE,
            seed=0,
        )
    with pytest.raises(TypeError, match="timebase must be a RationalMediaTimebase"):
        compute_deterministic_execution_key(
            input_digests=(),
            plan_digest="p",
            engine_id="e",
            engine_version="v",
            abi_version="a",
            parameters_digest="d",
            color_profile=PROFILE,
            timebase=24,  # type: ignore[arg-type]
            seed=0,
        )
    with pytest.raises(ValueError, match="seed must be >= 0"):
        compute_deterministic_execution_key(
            input_digests=(),
            plan_digest="p",
            engine_id="e",
            engine_version="v",
            abi_version="a",
            parameters_digest="d",
            color_profile=PROFILE,
            timebase=TIMEBASE,
            seed=-1,
        )


def canonical_bytes_of_payload() -> bytes:
    from nexus_ai_agent.provenance.jcs import canonical_bytes

    return canonical_bytes(
        {
            "inputs": ["sha256:a"],
            "plan_digest": "sha256:plan",
            "engine_id": "engine.v1",
            "engine_version": "1.0.0",
            "abi_version": ENGINE_ABI_VERSION,
            "parameters_digest": "sha256:params",
            "color_profile": PROFILE.to_jcs_dict(),
            "timebase": TIMEBASE.to_jcs_dict(),
            "seed": 7,
        }
    )


def test_digest_helpers() -> None:
    assert sha256_hex(b"abc").startswith("ba7816bf")
    assert digest_matches("abc", "abc")
    assert not digest_matches("abc", "abd")
    with pytest.raises(TypeError, match="two str values"):
        digest_matches(b"abc", "abc")  # type: ignore[arg-type]
    assert hmac_sha256_hex(b"k", b"m") != hmac_sha256_hex(b"k", b"n")
    assert canonical_digest({"b": 1, "a": 2}) == canonical_digest({"a": 2, "b": 1})
    assert jsonable_value({"ratio": Fraction(1, 3), "items": (1, 2)}) == {
        "ratio": "1/3",
        "items": [1, 2],
    }
    with pytest.raises(TypeError, match="not projectable"):
        jsonable_value(object())


def test_png_round_trip_with_every_filter_type() -> None:
    rows = [bytes([10, 20, 30, 40, 50, 60]), bytes([70, 80, 90, 100, 110, 120])]
    plain = encode_rgb_png(2, 2, rows)
    decoded = decode_rgb_png(plain)
    assert decoded.rows == tuple(rows)
    assert decoded.channels == 3
    assert decoded.rgb_rows() == tuple(rows)
    for filter_type in (1, 2, 3, 4):
        payload = _filtered_png(2, 2, rows, filter_type)
        assert decode_rgb_png(payload).rows == tuple(rows)
    grayscale = _raw_png(2, 2, [bytes([1, 2]), bytes([3, 4])], color_type=0)
    image = decode_rgb_png(grayscale)
    assert image.channels == 1
    with pytest.raises(ValueError, match="not RGB"):
        image.rgb_rows()


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    )


def _filtered_png(width: int, height: int, rows: list[bytes], filter_type: int) -> bytes:
    raw = bytearray()
    previous = bytes(width * 3)
    for row in rows:
        raw.append(filter_type)
        for index in range(len(row)):
            left = row[index - 3] if index >= 3 else 0
            above = previous[index]
            upper_left = previous[index - 3] if index >= 3 else 0
            if filter_type == 1:
                predictor = left
            elif filter_type == 2:
                predictor = above
            elif filter_type == 3:
                predictor = (left + above) // 2
            else:
                estimate = left + above - upper_left
                distances = (
                    abs(estimate - left),
                    abs(estimate - above),
                    abs(estimate - upper_left),
                )
                predictor = (left, above, upper_left)[distances.index(min(distances))]
            raw.append((row[index] - predictor) & 0xFF)
        previous = row
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + _png_chunk(b"IEND", b"")
    )


def _raw_png(width: int, height: int, rows: list[bytes], *, color_type: int) -> bytes:
    raw = bytearray()
    for row in rows:
        raw.append(0)
        raw.extend(row)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 9))
        + _png_chunk(b"IEND", b"")
    )


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        (b"not-a-png", "invalid PNG signature"),
        (b"\x89PNG\r\n\x1a\nshort", "truncated PNG chunk header"),
        (
            b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 100) + b"IHDR" + b"abc",
            "truncated PNG chunk",
        ),
        (
            b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IDAT", b"x") + _png_chunk(b"IEND", b""),
            "no IHDR",
        ),
        (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + _png_chunk(b"IDAT", zlib.compress(b"\x00abc", 9)),
            "no IEND",
        ),
        (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 1))
            + _png_chunk(b"IEND", b""),
            "interlaced",
        ),
        (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 16, 2, 0, 0, 0))
            + _png_chunk(b"IEND", b""),
            "only 8-bit",
        ),
        (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 4, 0, 0, 0))
            + _png_chunk(b"IEND", b""),
            "unsupported PNG color type",
        ),
        (
            b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
            + _png_chunk(b"IDAT", zlib.compress(b"\x00abc", 9))
            + _png_chunk(b"IEND", b""),
            "PNG payload is",
        ),
    ],
)
def test_png_rejects_malformed_containers(payload: bytes, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        decode_rgb_png(payload)


def test_png_rejects_bad_crc_and_unknown_filter() -> None:
    good = encode_rgb_png(1, 1, [b"abc"])
    corrupted = bytearray(good)
    corrupted[20] ^= 0xFF
    with pytest.raises(ValueError, match="CRC32"):
        decode_rgb_png(bytes(corrupted))
    unknown_filter = (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + _png_chunk(b"IDAT", zlib.compress(b"\x05abc", 9))
        + _png_chunk(b"IEND", b"")
    )
    with pytest.raises(ValueError, match="unknown PNG filter type"):
        decode_rgb_png(unknown_filter)


def test_png_encoder_validation() -> None:
    with pytest.raises(ValueError, match="expected 2 rows"):
        encode_rgb_png(1, 2, [b"abc"])
    with pytest.raises(ValueError, match="must be 3 bytes"):
        encode_rgb_png(1, 1, [b"ab"])
    with pytest.raises(ValueError, match="width must be >= 1"):
        encode_rgb_png(0, 1, [])


# --------------------------------------------------------------------------- #
# Hardware envelope, weights and the decision record
# --------------------------------------------------------------------------- #


def test_hardware_envelope_defaults_and_validation() -> None:
    envelope = _hardware()
    assert envelope.wavefront_vram_budget_mb == 4096
    capped = _hardware(max_vram_per_wavefront_mb=1024)
    assert capped.wavefront_vram_budget_mb == 1024
    assert capped.to_jcs_dict()["max_vram_per_wavefront_mb"] == 1024
    with pytest.raises(ValueError, match="deadline_ms must be >= 1"):
        _hardware(deadline_ms=0)
    with pytest.raises(TypeError, match="gpu_available must be a bool"):
        _hardware(gpu_available=1)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="max_vram_per_wavefront_mb must be an int"):
        _hardware(max_vram_per_wavefront_mb=True)
    with pytest.raises(ValueError, match="cpu_cores must be >= 1"):
        _hardware(cpu_cores=0)


def test_portfolio_weights_are_validated_and_serialisable() -> None:
    weights = _weights()
    assert weights.to_jcs_dict() == {
        "lambda_time": 0.3,
        "lambda_cost": 0.2,
        "lambda_risk": 0.1,
        "lambda_quality": 0.4,
    }
    with pytest.raises(ValueError, match="at least one portfolio weight"):
        PortfolioObjectiveWeights(
            lambda_time=0.0, lambda_cost=0.0, lambda_risk=0.0, lambda_quality=0.0
        )
    with pytest.raises(ValueError, match="must be >= 0"):
        PortfolioObjectiveWeights(
            lambda_time=-0.1, lambda_cost=0.2, lambda_risk=0.1, lambda_quality=0.4
        )
    with pytest.raises(TypeError, match="must be a real number"):
        PortfolioObjectiveWeights(
            lambda_time=True, lambda_cost=0.2, lambda_risk=0.1, lambda_quality=0.4
        )


def test_portfolio_decision_records_an_abstention_honestly() -> None:
    abstention = PortfolioSelectionDecision(
        selected_engine_id=None,
        epistemic_state=VerificationEpistemicState.BLOCKED,
        objective_cost=float("inf"),
        lower_confidence_quality=0.0,
        rejections=(PortfolioRejection("engine.v1", "network_egress_not_allowed"),),
        reason="no_feasible_engine_in_portfolio",
    )
    assert not abstention.feasible
    payload = abstention.to_jcs_dict()
    assert payload["selected_engine_id"] is None
    assert payload["rejections"] == [
        {"engine_id": "engine.v1", "reason": "network_egress_not_allowed"}
    ]
    selected = PortfolioSelectionDecision(
        selected_engine_id="engine.v1",
        epistemic_state=VerificationEpistemicState.PASS,
        objective_cost=0.25,
        lower_confidence_quality=0.8,
        ranked_engine_ids=("engine.v1",),
    )
    assert selected.feasible
    assert selected.to_jcs_dict()["ranked_engine_ids"] == ["engine.v1"]
    with pytest.raises(ValueError, match="an abstention cannot claim PASS"):
        PortfolioSelectionDecision(
            selected_engine_id=None,
            epistemic_state=VerificationEpistemicState.PASS,
            objective_cost=float("inf"),
            lower_confidence_quality=0.0,
        )
    with pytest.raises(ValueError, match="selected_engine_id must be non-empty"):
        PortfolioSelectionDecision(
            selected_engine_id="",
            epistemic_state=VerificationEpistemicState.PASS,
            objective_cost=0.0,
            lower_confidence_quality=0.0,
        )
    with pytest.raises(TypeError, match="objective_cost must be a real number"):
        PortfolioSelectionDecision(
            selected_engine_id="e",
            epistemic_state=VerificationEpistemicState.PASS,
            objective_cost="0.1",  # type: ignore[arg-type]
            lower_confidence_quality=0.0,
        )
    with pytest.raises(ValueError, match="objective_cost must not be NaN"):
        PortfolioSelectionDecision(
            selected_engine_id="e",
            epistemic_state=VerificationEpistemicState.PASS,
            objective_cost=float("nan"),
            lower_confidence_quality=0.0,
        )
    with pytest.raises((TypeError, ValueError), match="epistemic_state must be a valid"):
        PortfolioSelectionDecision(
            selected_engine_id="e",
            epistemic_state="PASS",  # type: ignore[arg-type]
            objective_cost=0.0,
            lower_confidence_quality=0.0,
        )
    with pytest.raises(ValueError, match="reason must be non-empty"):
        PortfolioRejection("engine.v1", "")


# --------------------------------------------------------------------------- #
# Portfolio optimizer: pruning, abstention, GUM LCB, determinism
# --------------------------------------------------------------------------- #


def test_portfolio_prunes_every_hard_infeasibility_with_its_reason() -> None:
    candidates = [
        _manifest("net.engine", resource_profile=_resource(requires_network_egress=True)),
        _manifest("gpu.engine", resource_profile=_resource(requires_gpu=True)),
        _manifest("ram.engine", resource_profile=_resource(ram_mb=8192)),
        _manifest("vram.engine", resource_profile=_resource(vram_mb=8192)),
        _manifest("slow.engine", resource_profile=_resource(estimated_latency_ms=9000.0)),
        _manifest("kernel.engine", required_kernels=("scene_neural_kernel",)),
        _manifest("other.op", supported_operations=("op.other",)),
    ]
    decision = select_optimal_engine_route(
        operation_id="op.test",
        candidates=candidates,
        hardware=_hardware(gpu_available=False, allow_network_egress=False),
        weights=_weights(),
        injected_kernels=frozenset(),
    )
    assert not decision.feasible
    assert decision.epistemic_state is VerificationEpistemicState.BLOCKED
    reasons = {item.engine_id: item.reason for item in decision.rejections}
    assert reasons == {
        "net.engine": "network_egress_not_allowed",
        "gpu.engine": "gpu_required_but_unavailable",
        "ram.engine": "ram_mb_exceeds_envelope:8192>4096",
        "vram.engine": "vram_mb_exceeds_envelope:8192>4096",
        "slow.engine": "latency_exceeds_deadline:9000.0>5000",
        "kernel.engine": "missing_required_kernel:scene_neural_kernel",
        "other.op": "operation_not_supported:op.test",
    }
    assert decision.reason == "no_feasible_engine_in_portfolio"
    assert decision.diagnostics["feasible_count"] == 0


def test_portfolio_prefers_the_lower_confidence_quality_winner() -> None:
    precise = _manifest(
        "a.precise",
        resource_profile=_resource(
            quality_mean=0.95, quality_std=0.01, estimated_latency_ms=40.0, estimated_cost_units=2.0
        ),
    )
    optimistic = _manifest(
        "b.optimistic",
        resource_profile=_resource(
            quality_mean=0.99, quality_std=0.40, estimated_latency_ms=40.0, estimated_cost_units=2.0
        ),
    )
    cheap = _manifest(
        "c.cheap",
        resource_profile=_resource(
            quality_mean=0.60, quality_std=0.0, estimated_latency_ms=10.0, estimated_cost_units=0.5
        ),
    )
    quality_first = select_optimal_engine_route(
        operation_id="op.test",
        candidates=[precise, optimistic, cheap],
        hardware=_hardware(),
        weights=PortfolioObjectiveWeights(
            lambda_time=0.0, lambda_cost=0.0, lambda_risk=0.0, lambda_quality=1.0
        ),
        injected_kernels=frozenset(),
    )
    assert quality_first.selected_engine_id == "a.precise"
    assert quality_first.lower_confidence_quality == pytest.approx(0.95 - 1.96 * 0.01)
    assert quality_first.diagnostics["feasible_count"] == 3
    assert quality_first.ranked_engine_ids == ("a.precise", "c.cheap", "b.optimistic")
    speed_first = select_optimal_engine_route(
        operation_id="op.test",
        candidates=[precise, optimistic, cheap],
        hardware=_hardware(),
        weights=PortfolioObjectiveWeights(
            lambda_time=1.0, lambda_cost=0.0, lambda_risk=0.0, lambda_quality=0.0
        ),
        injected_kernels=frozenset(),
        confidence_z=0.0,
    )
    assert speed_first.selected_engine_id == "c.cheap"
    assert speed_first.diagnostics["latency_reference_ms"] == pytest.approx(40.0)


def test_portfolio_breaks_ties_lexicographically_and_accepts_explicit_references() -> None:
    first = _manifest("b.engine")
    second = _manifest("a.engine")
    decision = select_optimal_engine_route(
        operation_id="op.test",
        candidates=[first, second],
        hardware=_hardware(),
        weights=_weights(),
        injected_kernels=frozenset(),
        latency_reference_ms=100.0,
        cost_reference_units=4.0,
    )
    assert decision.selected_engine_id == "a.engine"
    assert decision.diagnostics["latency_reference_ms"] == pytest.approx(100.0)
    assert decision.diagnostics["cost_reference_units"] == pytest.approx(4.0)
    zero_reference = select_optimal_engine_route(
        operation_id="op.test",
        candidates=[_manifest("a.engine", resource_profile=_resource(estimated_cost_units=0.0))],
        hardware=_hardware(),
        weights=_weights(),
        injected_kernels=frozenset(),
        latency_reference_ms=0.0,
        cost_reference_units=0.0,
    )
    assert zero_reference.feasible
    assert zero_reference.diagnostics["latency_reference_ms"] == pytest.approx(1e-9)


def test_portfolio_argument_guards() -> None:
    with pytest.raises(ValueError, match="operation_id must be non-empty"):
        select_optimal_engine_route(
            operation_id="",
            candidates=[],
            hardware=_hardware(),
            weights=_weights(),
            injected_kernels=frozenset(),
        )
    with pytest.raises(TypeError, match="hardware must be a HardwareCapacityEnvelope"):
        select_optimal_engine_route(
            operation_id="op.test",
            candidates=[],
            hardware={},  # type: ignore[arg-type]
            weights=_weights(),
            injected_kernels=frozenset(),
        )
    with pytest.raises(TypeError, match="weights must be a PortfolioObjectiveWeights"):
        select_optimal_engine_route(
            operation_id="op.test",
            candidates=[],
            hardware=_hardware(),
            weights={},  # type: ignore[arg-type]
            injected_kernels=frozenset(),
        )
    with pytest.raises(TypeError, match="injected_kernels must be a frozenset"):
        select_optimal_engine_route(
            operation_id="op.test",
            candidates=[],
            hardware=_hardware(),
            weights=_weights(),
            injected_kernels={"kernel"},  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="confidence_z must be >= 0"):
        select_optimal_engine_route(
            operation_id="op.test",
            candidates=[],
            hardware=_hardware(),
            weights=_weights(),
            injected_kernels=frozenset(),
            confidence_z=-1.0,
        )
    with pytest.raises(TypeError, match="candidates must all be EngineManifest"):
        select_optimal_engine_route(
            operation_id="op.test",
            candidates=[object()],  # type: ignore[list-item]
            hardware=_hardware(),
            weights=_weights(),
            injected_kernels=frozenset(),
        )


# --------------------------------------------------------------------------- #
# Registry: registration, introspection and preflight
# --------------------------------------------------------------------------- #


def test_registry_registration_rules_and_upgrade_path() -> None:
    registry = NagarEngineFederationRegistry()
    manifest = registry.register(_StubAdapter(_manifest("engine.a")))
    assert manifest.engine_id == "engine.a"
    assert len(registry) == 1
    assert "engine.a" in registry
    assert 42 not in registry
    with pytest.raises(ValueError, match="is already registered"):
        registry.register(_StubAdapter(_manifest("engine.a")))
    registry.register(_StubAdapter(_manifest("engine.a", engine_version="2.0.0")))
    with pytest.raises(ValueError, match="cannot change ABI"):
        registry.register(
            _StubAdapter(_manifest("engine.a", engine_version="3.0.0", abi_version="nef-2"))
        )
    with pytest.raises(TypeError, match="EngineContract protocol"):
        registry.register(object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="adapter.manifest must be an EngineManifest"):
        broken = _StubAdapter(_manifest("engine.b"))
        broken.manifest = {}  # type: ignore[assignment]
        registry.register(broken)


def test_registry_indexes_operations_and_families() -> None:
    registry = NagarEngineFederationRegistry()
    registry.register(_StubAdapter(_manifest("engine.b")))
    registry.register(
        _StubAdapter(
            _manifest(
                "engine.a",
                family=EngineFamily.AUDIO_ACOUSTICS,
                supported_operations=("op.audio",),
            )
        )
    )
    assert [manifest.engine_id for manifest in registry.manifests()] == ["engine.a", "engine.b"]
    assert [adapter.manifest.engine_id for adapter in registry.adapters()] == [
        "engine.a",
        "engine.b",
    ]
    assert [m.engine_id for m in registry.engines_for_operation("op.test")] == ["engine.b"]
    assert registry.engines_for_operation("op.absent") == ()
    assert [m.engine_id for m in registry.engines_in_family(EngineFamily.AUDIO_ACOUSTICS)] == [
        "engine.a"
    ]
    assert registry.engines_in_family(EngineFamily.OPERATIONAL_PACK)[0].engine_id == "engine.b"
    assert registry.families() == (
        EngineFamily.AUDIO_ACOUSTICS,
        EngineFamily.OPERATIONAL_PACK,
    )
    assert registry.get("engine.a").manifest.family is EngineFamily.AUDIO_ACOUSTICS
    with pytest.raises(KeyError, match="unknown engine 'ghost'"):
        registry.get("ghost")
    with pytest.raises(TypeError, match="family must be a valid EngineFamily"):
        registry.engines_in_family("AUDIO_ACOUSTICS")  # type: ignore[arg-type]


def test_preflight_reports_every_blocking_reason() -> None:
    registry = NagarEngineFederationRegistry()
    registry.register(_StubAdapter(_manifest("engine.a")))
    request = EngineExecutionRequest(**_payload())
    hardware = {
        "ram_mb": 4096,
        "vram_mb": 4096,
        "gpu_available": True,
        "allow_network_egress": True,
    }
    ready = registry.preflight_engine("engine.a", request, hardware, frozenset())
    assert ready.ready
    assert ready.epistemic_state is VerificationEpistemicState.PASS
    assert ready.reason == "ready"
    abi = registry.preflight_engine("engine.a", request, hardware, frozenset(), abi_version="nef-9")
    assert abi.reason == f"abi_incompatible:{ENGINE_ABI_VERSION}!=nef-9"
    registry.register(
        _StubAdapter(
            _manifest(
                "engine.net",
                resource_profile=_resource(requires_network_egress=True),
            )
        )
    )
    assert (
        registry.preflight_engine(
            "engine.net",
            request,
            {**hardware, "allow_network_egress": False},
            frozenset(),
        ).reason
        == "network_egress_not_allowed"
    )
    registry.register(
        _StubAdapter(_manifest("engine.gpu", resource_profile=_resource(requires_gpu=True)))
    )
    assert (
        registry.preflight_engine(
            "engine.gpu", request, {**hardware, "gpu_available": False}, frozenset()
        ).reason
        == "gpu_required_but_unavailable"
    )
    registry.register(
        _StubAdapter(_manifest("engine.big", resource_profile=_resource(ram_mb=8192, vram_mb=8192)))
    )
    assert (
        registry.preflight_engine(
            "engine.big", request, {**hardware, "ram_mb": 1024}, frozenset()
        ).reason
        == "ram_mb_exceeds_available:8192>1024"
    )
    assert (
        registry.preflight_engine(
            "engine.big",
            request,
            {**hardware, "ram_mb": 8192, "vram_mb": 1024},
            frozenset(),
        ).reason
        == "vram_mb_exceeds_available:8192>1024"
    )
    registry.register(
        _StubAdapter(_manifest("engine.kernel", required_kernels=("portrait_neural_kernel",)))
    )
    kernel = registry.preflight_engine("engine.kernel", request, hardware, frozenset())
    assert kernel.reason == "missing_required_kernel:portrait_neural_kernel"
    assert kernel.missing_kernels == ("portrait_neural_kernel",)
    unsupported = registry.preflight_engine(
        "engine.a",
        EngineExecutionRequest(**{**_payload(), "operation_id": "op.other"}),
        hardware,
        frozenset(),
    )
    assert unsupported.reason == "unsupported_operation:op.other"
    with pytest.raises(TypeError, match="request must be an EngineExecutionRequest"):
        registry.preflight_engine("engine.a", {}, hardware, frozenset())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="available_hardware must be a Mapping"):
        registry.preflight_engine("engine.a", request, [], frozenset())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="missing keys"):
        registry.preflight_engine("engine.a", request, {"ram_mb": 1}, frozenset())
    with pytest.raises(ValueError, match="ram_mb must be >= 0"):
        registry.preflight_engine("engine.a", request, {**hardware, "ram_mb": -1}, frozenset())


def test_registry_select_route_uses_the_pool_or_an_explicit_set() -> None:
    registry = NagarEngineFederationRegistry()
    registry.register(_StubAdapter(_manifest("engine.a")))
    registry.register(_StubAdapter(_manifest("engine.b")))
    decision = registry.select_route(
        "op.test",
        hardware=_hardware(),
        weights=_weights(),
        injected_kernels=frozenset(),
    )
    assert decision.selected_engine_id == "engine.a"
    assert decision.diagnostics["feasible_count"] == 2
    narrowed = registry.select_route(
        "op.test",
        hardware=_hardware(),
        weights=_weights(),
        injected_kernels=frozenset(),
        candidates=(registry.get("engine.b").manifest,),
    )
    assert narrowed.selected_engine_id == "engine.b"
    empty = registry.select_route(
        "op.absent",
        hardware=_hardware(),
        weights=_weights(),
        injected_kernels=frozenset(),
    )
    assert not empty.feasible


# --------------------------------------------------------------------------- #
# Filesystem guards: symlinks, traversal, atomic publication
# --------------------------------------------------------------------------- #


def test_authorize_regular_file_defeats_links_and_traversal(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    inside = root / "asset.bin"
    inside.write_bytes(b"payload")
    assert authorize_regular_file(inside, root) == inside.resolve()
    assert read_authorized_bytes(inside, root) == b"payload"
    link = root / "link.bin"
    link.symlink_to(inside)
    with pytest.raises(ValueError, match="refusing symlink"):
        authorize_regular_file(link, root)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"secret")
    with pytest.raises(ValueError, match="path escapes the authorized root"):
        authorize_regular_file(outside, root)
    nested = root / "nested"
    nested.mkdir()
    (nested / "escape").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="path escapes the authorized root"):
        authorize_regular_file(nested / "escape" / "outside.bin", root)
    with pytest.raises(ValueError, match="refusing non-regular file"):
        authorize_regular_file(nested, root)
    not_a_directory = root / "asset.bin"
    with pytest.raises(ValueError, match="authorized_root is not a directory"):
        authorize_regular_file(inside, not_a_directory)


def test_atomic_write_refuses_overwrite_and_escapes(tmp_path: Path) -> None:
    root = tmp_path / "staging"
    root.mkdir()
    target = root / "artifact.bin"
    digest, size = atomic_write_authorized_bytes(b"hello", str(target), str(root))
    assert size == 5
    assert digest == sha256_hex(b"hello")
    assert target.read_bytes() == b"hello"
    with pytest.raises(ValueError, match="refusing to overwrite an existing path"):
        atomic_write_authorized_bytes(b"other", str(target), str(root))
    escaping = tmp_path / "escape.bin"
    with pytest.raises(ValueError, match="escapes the authorized staging root"):
        atomic_write_authorized_bytes(b"x", str(escaping), str(root))


def test_read_regular_file_refuses_a_directory(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="file changed type after authorisation"):
        read_regular_file(tmp_path)


def test_merkle_root_needs_a_leaf() -> None:
    with pytest.raises(ValueError, match="at least one leaf"):
        rfc6962_merkle_root([])


def test_merkle_root_is_domain_separated() -> None:
    single = rfc6962_merkle_root([b"a"])
    assert single == hashlib.sha256(b"\x00a").hexdigest()
    pair = rfc6962_merkle_root([b"a", b"b"])
    expected = hashlib.sha256(
        b"\x01" + hashlib.sha256(b"\x00a").digest() + hashlib.sha256(b"\x00b").digest()
    ).hexdigest()
    assert pair == expected
    odd = rfc6962_merkle_root([b"a", b"b", b"c"])
    assert odd != pair
    assert odd == rfc6962_merkle_root([b"a", b"b", b"c"])


# --------------------------------------------------------------------------- #
# Jacobi eigensolver at n >= 3
# --------------------------------------------------------------------------- #


def test_symmetric_eigenvalues_and_vectors_for_dense_matrices() -> None:
    dense = [
        [4.0, 1.0, 0.5, 0.0],
        [1.0, 3.0, 0.25, 0.0],
        [0.5, 0.25, 2.0, 0.0],
        [0.0, 0.0, 0.0, 1.0],
    ]
    values = symmetric_eigenvalues(dense)
    assert list(values) == sorted(values)
    assert len(values) == 4
    assert values[0] > 0.0
    assert sum(values) == pytest.approx(sum(dense[i][i] for i in range(4)))
    vector_values, columns = symmetric_eigenvectors(dense)
    assert vector_values == values
    for index, column in enumerate(columns):
        norm = math.sqrt(neumaier_sum(component * component for component in column))
        assert norm == pytest.approx(1.0)
        applied = [
            neumaier_sum(dense[row][other] * column[other] for other in range(4))
            for row in range(4)
        ]
        for row in range(4):
            assert applied[row] == pytest.approx(values[index] * column[row], abs=1e-9)
    identity = [[1.0, 0.0, 0.0], [0.0, 2.0, 0.0], [0.0, 0.0, 3.0]]
    assert symmetric_eigenvalues(identity) == (1.0, 2.0, 3.0)
    assert symmetric_eigenvalues([[0.0] * 3] * 3) == (0.0, 0.0, 0.0)
    with pytest.raises(ValueError, match="eigenvalues of an empty matrix"):
        symmetric_eigenvalues([])
    with pytest.raises(ValueError, match="eigendecomposition requires a square matrix"):
        symmetric_eigenvectors([[1.0, 2.0], [3.0]])
    with pytest.raises(ValueError, match="eigendecomposition of an empty matrix"):
        symmetric_eigenvectors([])
    with pytest.raises(TypeError, match="matrix element must be a real number"):
        symmetric_eigenvalues([[1.0, 0.0, 0.0], [0.0, "x", 0.0], [0.0, 0.0, 1.0]])  # type: ignore[list-item]


def test_psd_validation_covers_the_three_by_three_path() -> None:
    good = [[2.0, 0.3, 0.1], [0.3, 1.5, 0.2], [0.1, 0.2, 1.0]]
    validate_psd_matrix(good)
    cauchy = [[1.0, 2.0, 0.0], [2.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    with pytest.raises(ValueError, match="Cauchy-Schwarz"):
        validate_psd_matrix(cauchy)
    indefinite = [[1.0, 0.9, 0.0], [0.9, 1.0, 0.9], [0.0, 0.9, 1.0]]
    with pytest.raises(ValueError, match="negative eigenvalue"):
        validate_psd_matrix(indefinite)


# --------------------------------------------------------------------------- #
# Container parsers: PNG and WAV failure modes
# --------------------------------------------------------------------------- #


def _png(width: int = 2, height: int = 2) -> bytes:
    rows = [bytes([40, 60, 80] * width)] * height
    return encode_rgb_png(width, height, rows)


def test_png_decoder_rejects_truncated_and_unknown_chunks() -> None:
    payload = _png()
    with pytest.raises(ValueError, match="truncated PNG chunk"):
        decode_rgb_png(payload[:-20])
    broken_crc = bytearray(payload)
    broken_crc[29] ^= 0xFF
    with pytest.raises(ValueError, match="CRC"):
        decode_rgb_png(bytes(broken_crc))
    extra = struct.pack(">I", 4) + b"tEXt" + b"abcd"
    extra += struct.pack(">I", zlib.crc32(b"tEXt" + b"abcd") & 0xFFFFFFFF)
    iend_start = payload.rindex(b"IEND") - 4
    unknown_tag = payload[:iend_start] + extra + payload[iend_start:]
    assert decode_rgb_png(unknown_tag).width == 2
    no_iend = payload[: len(payload) - 12]
    with pytest.raises(ValueError, match="IEND"):
        decode_rgb_png(no_iend)


def test_png_decoder_rejects_wrong_signature_and_empty_stream() -> None:
    payload = _png()
    with pytest.raises(ValueError, match="invalid PNG signature"):
        decode_rgb_png(b"\x89PNG\r\n\x1a\x00" + payload[8:])
    with pytest.raises(ValueError, match="no IHDR"):
        decode_rgb_png(b"\x89PNG\r\n\x1a\n")


def test_wav_parser_rejects_every_malformed_header() -> None:
    good = encode_pcm_wav([0, 1, 2, 3], sample_rate=48000)
    assert parse_wav_header(good) == (48000, 1, 2, 4)
    with pytest.raises(ValueError, match="too short for a PCM header"):
        parse_wav_header(good[:20])
    with pytest.raises(ValueError, match="invalid WAV RIFF magic"):
        parse_wav_header(b"RIFX" + good[4:])
    with pytest.raises(ValueError, match="invalid WAV WAVE magic"):
        parse_wav_header(good[:8] + b"AVI " + good[12:])
    bad_size = bytearray(good)
    bad_size[4:8] = struct.pack("<I", 10)
    with pytest.raises(ValueError, match="does not match file length"):
        parse_wav_header(bytes(bad_size))
    body = b"\x01\x00\x01\x00" + b"\x00" * 60
    riff_payload = b"WAVE" + b"fmt " + struct.pack("<I", 100) + body
    truncated_chunk = b"RIFF" + struct.pack("<I", len(riff_payload)) + riff_payload
    with pytest.raises(ValueError, match="truncated WAV chunk"):
        parse_wav_header(truncated_chunk)
    float_format = bytearray(good)
    float_format[20:22] = struct.pack("<H", 3)
    with pytest.raises(ValueError, match="only PCM WAV is supported"):
        parse_wav_header(bytes(float_format))
    bad_align = bytearray(good)
    bad_align[32:34] = struct.pack("<H", 7)
    with pytest.raises(ValueError, match="block align"):
        parse_wav_header(bytes(bad_align))
    impossible = bytearray(good)
    impossible[24:28] = struct.pack("<I", 0)
    with pytest.raises(ValueError, match="impossible stream"):
        parse_wav_header(bytes(impossible))
    samples = b"\x00\x00" * 32
    data_chunk = b"data" + struct.pack("<I", len(samples)) + samples
    no_fmt_body = b"WAVE" + data_chunk
    no_fmt = b"RIFF" + struct.pack("<I", len(no_fmt_body)) + no_fmt_body
    with pytest.raises(ValueError, match="no fmt chunk"):
        parse_wav_header(no_fmt)
    fmt_chunk = b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, 48000, 96000, 2, 16)
    filler = b"LIST" + struct.pack("<I", 8) + b"INFOabcd"
    fmt_only_body = b"WAVE" + fmt_chunk + filler
    no_data = b"RIFF" + struct.pack("<I", len(fmt_only_body)) + fmt_only_body
    with pytest.raises(ValueError, match="no data chunk"):
        parse_wav_header(no_data)
    odd_frames = bytearray(good)
    odd_frames[40:44] = struct.pack("<I", 3)
    odd_frames[4:8] = struct.pack("<I", len(good) - 8)
    with pytest.raises(ValueError, match="whole number of"):
        parse_wav_header(bytes(odd_frames))


def test_decode_pcm_wav_accessors_and_guards() -> None:
    payload = encode_pcm_wav([100, -100, 200, -200], sample_rate=16000, channels=2)
    decoded = decode_pcm_wav(payload)
    assert decoded.sample_rate == 16000
    assert decoded.channels == 2
    assert decoded.sample_width == 2
    assert decoded.frame_count == 2
    assert decoded.sample_count == 4
    assert decoded.channel_samples(0) == (100, 200)
    assert decoded.channel_samples(1) == (-100, -200)
    assert decoded.duration_seconds() == Fraction(1, 8000)
    with pytest.raises(ValueError, match="channel 5 is outside 0..1"):
        decoded.channel_samples(5)
    eight_bit = bytearray(payload)
    eight_bit[34:36] = struct.pack("<H", 8)
    eight_bit[32:34] = struct.pack("<H", 2)
    with pytest.raises(ValueError, match="only 16-bit PCM is supported"):
        decode_pcm_wav(bytes(eight_bit))


def test_encode_pcm_wav_validates_its_inputs() -> None:
    with pytest.raises(ValueError, match="only writes 16-bit PCM"):
        encode_pcm_wav([0], sample_rate=48000, sample_width=3)
    with pytest.raises(ValueError, match="not a multiple of 2 channels"):
        encode_pcm_wav([0, 1, 2], sample_rate=48000, channels=2)
    with pytest.raises(ValueError, match="outside the 16-bit range"):
        encode_pcm_wav([40000], sample_rate=48000)
    with pytest.raises(ValueError, match="sample_rate must be >= 1"):
        encode_pcm_wav([0], sample_rate=0)


# --------------------------------------------------------------------------- #
# Adapter base, request branches and input binding
# --------------------------------------------------------------------------- #


def test_engine_adapter_base_requires_an_implementation() -> None:
    class Bare(EngineAdapter):
        pass

    bare = Bare()
    bare.manifest = _manifest()
    with pytest.raises(NotImplementedError, match="must implement execute"):
        bare.execute(EngineExecutionRequest(**_payload()))


def test_request_optional_digests_and_idempotency_are_validated() -> None:
    request = EngineExecutionRequest(
        **{**_payload(), "parameters_digest": "", "idempotency_key": ""}
    )
    assert request.parameters_digest == ""
    assert request.idempotency_key == ""
    with pytest.raises(TypeError, match="parameters_digest must be a str"):
        EngineExecutionRequest(**{**_payload(), "parameters_digest": 5})
    with pytest.raises(TypeError, match="idempotency_key must be a str"):
        EngineExecutionRequest(**{**_payload(), "idempotency_key": 5})


def test_verify_input_binding_rehashes_every_declared_input(tmp_path: Path) -> None:
    root = tmp_path / "assets"
    root.mkdir()
    asset = root / "clip.bin"
    asset.write_bytes(b"frame")
    request = EngineExecutionRequest(
        **{
            **_payload(),
            "authorized_asset_root": str(root),
            "input_asset_paths": (str(asset),),
            "input_asset_digests": (sha256_hex(b"frame"),),
        }
    )
    assert verify_input_binding(request) == (asset.resolve(),)
    tampered = EngineExecutionRequest(
        **{
            **_payload(),
            "authorized_asset_root": str(root),
            "input_asset_paths": (str(asset),),
            "input_asset_digests": (sha256_hex(b"other"),),
        }
    )
    with pytest.raises(ValueError, match="input digest mismatch for clip.bin"):
        verify_input_binding(tampered)


def test_coordinate_witness_serialises_its_spaces() -> None:
    witness = CoordinateTransformWitness(
        source_space=CoordinateSpace.CAMERA_SPACE,
        target_space=CoordinateSpace.NDC_SPACE,
        matrix_rows=((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
    )
    payload = witness.to_jcs_dict()
    assert payload["source_space"] == "CAMERA_SPACE"
    assert payload["target_space"] == "NDC_SPACE"
    assert payload["matrix_rows"] == [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]
    assert payload["max_condition_number"] == pytest.approx(1e6)
