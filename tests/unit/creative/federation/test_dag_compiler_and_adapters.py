"""DAG-compiler determinism and real-compute engine adapter proofs."""

from __future__ import annotations

import math
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path

import pytest
from nef_support import Sandbox

from nexus_ai_agent.creative.federation import adapters as adapters_module
from nexus_ai_agent.creative.federation.adapters import (
    OP_AUDIO_MASTER,
    OP_CONTINUITY_CHECK,
    OP_ENVIRONMENT_RENDER,
    OP_GOVERNANCE_SEAL,
    OP_IDENTITY_LOCK,
    OP_PACK_CAPTION,
    OP_PACK_DELIVERY,
    OP_PACK_EDIT,
    OP_PACK_MOTION,
    OP_PACK_SCENE,
    OP_PACK_SLIDESHOW,
    OP_PASS_COMPILE,
    OP_PHYSICS_AUDIT,
    OP_SHOT_PLAN,
    AethelDirectorAdapter,
    AtlasEnvironmentAdapter,
    ChronosContinuityAdapter,
    MorpheusIdentityAdapter,
    OmegaAcousticsAdapter,
    OperationalPackFederationAdapter,
    PrometheusGovernanceAdapter,
    TitanPassCompilerAdapter,
    VeritasPhysicsCourtAdapter,
    beer_lambert_transmittance,
    build_engine_fleet,
    ciede2000,
    circle_of_confusion_mm,
    gum_first_order,
    henyey_greenstein_phase,
    loudness_quantization_uncertainty,
    mean_rgb,
    orthogonal_procrustes_residual,
    psnr_db,
    rgb_to_lab,
    srgb_channel_to_linear,
    stereo_phase_correlation,
    tri_state_verdict,
    true_peak_dbtp,
)
from nexus_ai_agent.creative.federation.contracts import (
    ColorimetricProfile,
    DeterminismTier,
    DynamicRangeMode,
    EngineExecutionRequest,
    EngineExecutionResult,
    EngineFamily,
    EngineManifest,
    EngineOutputClass,
    EngineResourceProfile,
    ExecutionStatus,
    RationalMediaTimebase,
    VerificationEpistemicState,
    decode_rgb_png,
)
from nexus_ai_agent.creative.federation.dag_compiler import (
    CompiledFederationDAG,
    DAGCompilationError,
    TypedCreativeIRNode,
    TypedCreativeIRPlan,
    compile_creative_ir_to_dag,
    kahn_topological_order,
)
from nexus_ai_agent.creative.federation.registry_and_portfolio import (
    HardwareCapacityEnvelope,
    NagarEngineFederationRegistry,
    PortfolioObjectiveWeights,
)

TIMEBASE = RationalMediaTimebase(frame_rate_num=24, audio_sample_rate_hz=48000)
PROFILE = ColorimetricProfile()
WEIGHTS = PortfolioObjectiveWeights(
    lambda_time=0.3, lambda_cost=0.2, lambda_risk=0.1, lambda_quality=0.4
)


def _hardware(
    *,
    max_ram_mb: int = 16384,
    max_vram_mb: int = 16384,
    max_wavefront_ram_mb: int = 4096,
    gpu_available: bool = True,
    allow_network_egress: bool = True,
    deadline_ms: int = 60000,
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


def _manifest(
    engine_id: str,
    operation: str,
    *,
    family: EngineFamily = EngineFamily.OPERATIONAL_PACK,
    abi_version: str = "nef-abi-1",
    determinism: DeterminismTier = DeterminismTier.BIT_EXACT,
    supports_preview: bool = True,
    supports_master: bool = True,
    required_kernels: tuple[str, ...] = (),
    ram_mb: int = 256,
    vram_mb: int = 0,
    latency_ms: float = 10.0,
    requires_gpu: bool = False,
    requires_network_egress: bool = False,
) -> EngineManifest:
    return EngineManifest(
        engine_id=engine_id,
        family=family,
        engine_version="1.0.0",
        abi_version=abi_version,
        supported_operations=(operation,),
        determinism=determinism,
        supports_preview=supports_preview,
        supports_master=supports_master,
        resource_profile=EngineResourceProfile(
            cpu_cores=1,
            ram_mb=ram_mb,
            vram_mb=vram_mb,
            disk_mb=64,
            requires_gpu=requires_gpu,
            requires_network_egress=requires_network_egress,
            estimated_latency_ms=latency_ms,
            estimated_cost_units=1.0,
            base_failure_risk=0.01,
            quality_mean=0.9,
            quality_std=0.01,
        ),
        required_kernels=required_kernels,
    )


class _ManifestOnlyAdapter:
    """A registered engine that publishes a manifest and never executes."""

    def __init__(self, manifest: EngineManifest) -> None:
        self.manifest = manifest

    def execute(self, request: EngineExecutionRequest) -> EngineExecutionResult:
        raise AssertionError("manifest-only adapters never execute")


def _registry(*manifests: EngineManifest) -> NagarEngineFederationRegistry:
    registry = NagarEngineFederationRegistry()
    for manifest in manifests:
        registry.register(_ManifestOnlyAdapter(manifest))
    return registry


def _node(
    node_id: str,
    operation_id: str,
    *,
    dependencies: tuple[str, ...] = (),
    preferred_engine_id: str | None = None,
    input_media_kind: str = "VIDEO",
    output_media_kind: str = "VIDEO",
    timebase: RationalMediaTimebase = TIMEBASE,
    color_profile: ColorimetricProfile = PROFILE,
    allow_explicit_tone_map: bool = False,
    parameters: Mapping[str, object] | None = None,
    deadline_ms: int = 30000,
) -> TypedCreativeIRNode:
    return TypedCreativeIRNode(
        node_id=node_id,
        operation_id=operation_id,
        preferred_engine_id=preferred_engine_id,
        dependencies=dependencies,
        input_media_kind=input_media_kind,
        output_media_kind=output_media_kind,
        timebase=timebase,
        color_profile=color_profile,
        allow_explicit_tone_map=allow_explicit_tone_map,
        parameters={"node": node_id} if parameters is None else parameters,
        deadline_ms=deadline_ms,
    )


# --------------------------------------------------------------------------- #
# Typed IR
# --------------------------------------------------------------------------- #


def test_ir_node_validation() -> None:
    node = _node("a", "op.a")
    assert node.parameters_digest.startswith("sha256:")
    assert node.to_jcs_dict()["node_id"] == "a"
    with pytest.raises(ValueError, match="node_id must be non-empty"):
        _node("", "op.a")
    with pytest.raises(ValueError, match="operation_id must be non-empty"):
        _node("a", "")
    with pytest.raises(ValueError, match="preferred_engine_id must be non-empty"):
        _node("a", "op.a", preferred_engine_id="")
    with pytest.raises(TypeError, match="dependencies must be a tuple"):
        _node("a", "op.a", dependencies=["b"])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="dependencies\\[0\\] must be non-empty"):
        _node("a", "op.a", dependencies=("",))
    with pytest.raises(ValueError, match="duplicate dependency"):
        _node("a", "op.a", dependencies=("b", "b"))
    with pytest.raises(ValueError, match="cannot depend on itself"):
        _node("a", "op.a", dependencies=("a",))
    with pytest.raises(ValueError, match="input_media_kind must be one of"):
        _node("a", "op.a", input_media_kind="HOLOGRAM")
    with pytest.raises(ValueError, match="output_media_kind must be one of"):
        _node("a", "op.a", output_media_kind="HOLOGRAM")
    with pytest.raises(TypeError, match="timebase must be a RationalMediaTimebase"):
        _node("a", "op.a", timebase=24)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="color_profile must be a ColorimetricProfile"):
        _node("a", "op.a", color_profile={})  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="allow_explicit_tone_map must be a bool"):
        _node("a", "op.a", allow_explicit_tone_map="yes")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="parameters must be a Mapping"):
        _node("a", "op.a", parameters=[("x", 1)])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="deadline_ms must be >= 1"):
        _node("a", "op.a", deadline_ms=0)
    unprojectable = _node("a", "op.a", parameters={"bad": object()})
    with pytest.raises(TypeError, match="not projectable"):
        assert unprojectable.parameters_digest
    immutable = _node("a", "op.a", parameters={"x": 1})
    with pytest.raises(TypeError):
        immutable.parameters["x"] = 2  # type: ignore[index]


def test_ir_plan_validation() -> None:
    plan = TypedCreativeIRPlan(plan_id="p", nodes=(_node("a", "op.a"),))
    assert plan.node("a").node_id == "a"
    assert plan.to_jcs_dict()["target_duration"] is None
    with pytest.raises(KeyError, match="unknown node"):
        plan.node("missing")
    with pytest.raises(ValueError, match="plan_id must be non-empty"):
        TypedCreativeIRPlan(plan_id="", nodes=())
    with pytest.raises(TypeError, match="nodes must be a tuple"):
        TypedCreativeIRPlan(plan_id="p", nodes=[_node("a", "op.a")])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at least one node"):
        TypedCreativeIRPlan(plan_id="p", nodes=())
    with pytest.raises(TypeError, match="TypedCreativeIRNode"):
        TypedCreativeIRPlan(plan_id="p", nodes=("a",))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="duplicate node ids"):
        TypedCreativeIRPlan(plan_id="p", nodes=(_node("a", "op.a"), _node("a", "op.a")))
    with pytest.raises(TypeError, match="must be an int or Fraction"):
        TypedCreativeIRPlan(plan_id="p", nodes=(_node("a", "op.a"),), target_duration=0.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="target_duration must be >= 0"):
        TypedCreativeIRPlan(plan_id="p", nodes=(_node("a", "op.a"),), target_duration=Fraction(-1))


# --------------------------------------------------------------------------- #
# Kahn topological order
# --------------------------------------------------------------------------- #


def test_kahn_orders_lexicographically_and_deterministically() -> None:
    nodes = (
        _node("c", "op.c", dependencies=("a", "b")),
        _node("b", "op.b", dependencies=("a",)),
        _node("a", "op.a"),
        _node("d", "op.d"),
    )
    assert kahn_topological_order(nodes) == ("a", "b", "c", "d")
    assert kahn_topological_order(tuple(reversed(nodes))) == ("a", "b", "c", "d")


def test_kahn_rejects_unknown_dependency_and_cycles() -> None:
    with pytest.raises(DAGCompilationError, match="unknown dependency") as missing:
        kahn_topological_order((_node("a", "op.a", dependencies=("ghost",)),))
    assert missing.value.nodes == ("a",)
    cycle = (
        _node("a", "op.a", dependencies=("c",)),
        _node("b", "op.b", dependencies=("a",)),
        _node("c", "op.c", dependencies=("b",)),
    )
    with pytest.raises(DAGCompilationError, match="cycle detected") as error:
        kahn_topological_order(cycle)
    assert error.value.nodes == ("a", "b", "c")
    assert "cycle detected" in str(error.value)


# --------------------------------------------------------------------------- #
# Compilation
# --------------------------------------------------------------------------- #


def _compile(
    plan: TypedCreativeIRPlan,
    registry: NagarEngineFederationRegistry,
    *,
    hardware: HardwareCapacityEnvelope | None = None,
    injected: frozenset[str] = frozenset(),
    base_fencing_epoch: int = 1,
) -> CompiledFederationDAG:
    return compile_creative_ir_to_dag(
        plan,
        registry=registry,
        hardware=hardware or _hardware(),
        weights=WEIGHTS,
        injected_kernels=injected,
        base_fencing_epoch=base_fencing_epoch,
    )


def test_compile_produces_a_deterministic_fenced_dag() -> None:
    registry = _registry(
        _manifest("engine.a", "op.a", ram_mb=512),
        _manifest("engine.b", "op.b", ram_mb=512),
    )
    plan = TypedCreativeIRPlan(
        plan_id="plan-1",
        nodes=(
            _node("second", "op.b", dependencies=("first",)),
            _node("first", "op.a"),
        ),
    )
    dag = compile_creative_ir_to_dag(
        plan, registry=registry, hardware=_hardware(), weights=WEIGHTS, injected_kernels=frozenset()
    )
    assert dag.topological_order() == ("first", "second")
    assert dag.levels == (("first",), ("second",))
    assert dag.dag_digest.startswith("sha256:")
    assert dag.peak_wavefront_ram_mb == 512
    assert dag.peak_wavefront_vram_mb == 0
    assert dag.node("first").fencing_epoch == 1
    assert dag.node("second").fencing_epoch == 2
    assert dag.node("first").idempotency_key.startswith("sha256:")
    assert dag.node("first").idempotency_key != dag.node("second").idempotency_key
    assert dag.node("first").engine_id == "engine.a"
    assert dag.to_jcs_dict()["plan_id"] == "plan-1"
    with pytest.raises(KeyError, match="unknown compiled node"):
        dag.node("ghost")

    again = compile_creative_ir_to_dag(
        plan, registry=registry, hardware=_hardware(), weights=WEIGHTS, injected_kernels=frozenset()
    )
    assert again.dag_digest == dag.dag_digest
    assert [node.idempotency_key for node in again.nodes] == [
        node.idempotency_key for node in dag.nodes
    ]
    shifted = compile_creative_ir_to_dag(
        plan,
        registry=registry,
        hardware=_hardware(),
        weights=WEIGHTS,
        injected_kernels=frozenset(),
        base_fencing_epoch=5,
    )
    assert shifted.dag_digest != dag.dag_digest
    assert shifted.node("first").fencing_epoch == 5


def test_compile_rejects_incompatible_timebases_and_colours() -> None:
    registry = _registry(_manifest("engine.a", "op.a"), _manifest("engine.b", "op.b"))
    other_rate = RationalMediaTimebase(frame_rate_num=25, audio_sample_rate_hz=48000)
    mismatch = TypedCreativeIRPlan(
        plan_id="plan",
        nodes=(
            _node("first", "op.a"),
            _node("second", "op.b", dependencies=("first",), timebase=other_rate),
        ),
    )
    with pytest.raises(DAGCompilationError, match="frame-rate mismatch"):
        _compile(mismatch, registry)
    converter = TypedCreativeIRPlan(
        plan_id="plan",
        nodes=(
            _node("first", "op.a"),
            _node("second", "op.b", dependencies=("first",), timebase=other_rate),
        ),
    )
    dag = compile_creative_ir_to_dag(
        converter,
        registry=registry,
        hardware=_hardware(),
        weights=WEIGHTS,
        injected_kernels=frozenset(),
        timebase_converters=frozenset({"op.b"}),
    )
    assert dag.node("second").level == 1
    other_audio = RationalMediaTimebase(frame_rate_num=24, audio_sample_rate_hz=44100)
    audio_mismatch = TypedCreativeIRPlan(
        plan_id="plan",
        nodes=(
            _node("first", "op.a"),
            _node("second", "op.b", dependencies=("first",), timebase=other_audio),
        ),
    )
    with pytest.raises(DAGCompilationError, match="audio sample-rate mismatch"):
        _compile(audio_mismatch, registry)
    hdr = ColorimetricProfile(dynamic_range=DynamicRangeMode.HDR10, bit_depth=10)
    colour_mismatch = TypedCreativeIRPlan(
        plan_id="plan",
        nodes=(
            _node("first", "op.a"),
            _node("second", "op.b", dependencies=("first",), color_profile=hdr),
        ),
    )
    with pytest.raises(DAGCompilationError, match="colorimetric profiles are incompatible"):
        _compile(colour_mismatch, registry)
    tonemapped = TypedCreativeIRPlan(
        plan_id="plan",
        nodes=(
            _node("first", "op.a"),
            _node(
                "second",
                "op.b",
                dependencies=("first",),
                color_profile=hdr,
                allow_explicit_tone_map=True,
            ),
        ),
    )
    assert _compile(tonemapped, registry).node("second").level == 1


def test_compile_fails_closed_when_no_engine_is_feasible() -> None:
    registry = _registry(_manifest("engine.a", "op.a"))
    plan = TypedCreativeIRPlan(plan_id="plan", nodes=(_node("first", "op.a"),))
    with pytest.raises(DAGCompilationError, match="no feasible engine") as error:
        _compile(plan, registry, hardware=_hardware(deadline_ms=1))
    assert error.value.nodes == ("first",)
    empty = NagarEngineFederationRegistry()
    with pytest.raises(DAGCompilationError, match="empty_portfolio"):
        _compile(plan, empty)
    preferred = TypedCreativeIRPlan(
        plan_id="plan", nodes=(_node("first", "op.a", preferred_engine_id="engine.missing"),)
    )
    with pytest.raises(DAGCompilationError, match="no feasible engine"):
        _compile(preferred, registry)
    chosen = TypedCreativeIRPlan(
        plan_id="plan", nodes=(_node("first", "op.a", preferred_engine_id="engine.a"),)
    )
    assert _compile(chosen, registry).node("first").engine_id == "engine.a"


def test_wavefront_memory_is_partitioned_or_refused() -> None:
    registry = _registry(
        _manifest("engine.a", "op.a", ram_mb=3000),
        _manifest("engine.b", "op.b", ram_mb=3000),
        _manifest("engine.c", "op.c", ram_mb=9000),
    )
    wide = TypedCreativeIRPlan(
        plan_id="plan",
        nodes=(
            _node("a", "op.a"),
            _node("b", "op.b", dependencies=("a",)),
        ),
    )
    dag = compile_creative_ir_to_dag(
        wide,
        registry=registry,
        hardware=_hardware(max_wavefront_ram_mb=4096),
        weights=WEIGHTS,
        injected_kernels=frozenset(),
    )
    assert dag.peak_wavefront_ram_mb == 3000
    parallel = TypedCreativeIRPlan(
        plan_id="plan",
        nodes=(_node("a", "op.a"), _node("b", "op.b")),
    )
    partitioned = compile_creative_ir_to_dag(
        parallel,
        registry=registry,
        hardware=_hardware(max_wavefront_ram_mb=4096),
        weights=WEIGHTS,
        injected_kernels=frozenset(),
    )
    assert partitioned.node("a").sub_batch == 0
    assert partitioned.node("b").sub_batch == 1
    with pytest.raises(DAGCompilationError, match="wavefront budget"):
        compile_creative_ir_to_dag(
            TypedCreativeIRPlan(plan_id="plan", nodes=(_node("c", "op.c"),)),
            registry=registry,
            hardware=_hardware(max_wavefront_ram_mb=4096),
            weights=WEIGHTS,
            injected_kernels=frozenset(),
        )
    vram_registry = _registry(_manifest("engine.a", "op.a", vram_mb=2048))
    with pytest.raises(DAGCompilationError, match="VRAM"):
        compile_creative_ir_to_dag(
            TypedCreativeIRPlan(plan_id="plan", nodes=(_node("a", "op.a"),)),
            registry=vram_registry,
            hardware=_hardware(max_vram_mb=4096, max_vram_per_wavefront_mb=1024),
            weights=WEIGHTS,
            injected_kernels=frozenset(),
        )


def test_compile_argument_validation() -> None:
    registry = _registry(_manifest("engine.a", "op.a"))
    plan = TypedCreativeIRPlan(plan_id="plan", nodes=(_node("a", "op.a"),))
    with pytest.raises(TypeError, match="plan must be a TypedCreativeIRPlan"):
        compile_creative_ir_to_dag(
            "plan",  # type: ignore[arg-type]
            registry=registry,
            hardware=_hardware(),
            weights=WEIGHTS,
            injected_kernels=frozenset(),
        )
    with pytest.raises(TypeError, match="registry must be a NagarEngineFederationRegistry"):
        compile_creative_ir_to_dag(
            plan,
            registry={},  # type: ignore[arg-type]
            hardware=_hardware(),
            weights=WEIGHTS,
            injected_kernels=frozenset(),
        )
    with pytest.raises(TypeError, match="hardware must be a HardwareCapacityEnvelope"):
        compile_creative_ir_to_dag(
            plan,
            registry=registry,
            hardware={},  # type: ignore[arg-type]
            weights=WEIGHTS,
            injected_kernels=frozenset(),
        )
    with pytest.raises(TypeError, match="weights must be a PortfolioObjectiveWeights"):
        compile_creative_ir_to_dag(
            plan,
            registry=registry,
            hardware=_hardware(),
            weights={},  # type: ignore[arg-type]
            injected_kernels=frozenset(),
        )
    with pytest.raises(TypeError, match="injected_kernels must be a frozenset"):
        compile_creative_ir_to_dag(
            plan,
            registry=registry,
            hardware=_hardware(),
            weights=WEIGHTS,
            injected_kernels={"kernel"},  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="base_fencing_epoch must be >= 0"):
        compile_creative_ir_to_dag(
            plan,
            registry=registry,
            hardware=_hardware(),
            weights=WEIGHTS,
            injected_kernels=frozenset(),
            base_fencing_epoch=-1,
        )
    with pytest.raises(TypeError, match="output_class must be an EngineOutputClass"):
        compile_creative_ir_to_dag(
            plan,
            registry=registry,
            hardware=_hardware(),
            weights=WEIGHTS,
            injected_kernels=frozenset(),
            output_class="EXECUTION",  # type: ignore[arg-type]
        )


# --------------------------------------------------------------------------- #
# Adapters: shared fixture helpers
# --------------------------------------------------------------------------- #


@pytest.fixture()
def sandbox(tmp_path: Path) -> object:
    from nef_support import Sandbox

    return Sandbox.create(tmp_path)


def _sandbox_request(
    sandbox: Sandbox, operation_id: str, parameters: dict[str, object], **kwargs: object
) -> EngineExecutionRequest:
    from nef_support import request

    return request(operation_id, parameters, sandbox=sandbox, **kwargs)  # type: ignore[arg-type]


def _assert_blocked(result: EngineExecutionResult, fragment: str) -> None:
    assert result.status is ExecutionStatus.BLOCKED
    assert result.epistemic_verdict is VerificationEpistemicState.BLOCKED
    assert fragment in result.diagnostics[0]


def _assert_violated(result: EngineExecutionResult, fragment: str) -> None:
    assert result.status is ExecutionStatus.FAILED
    assert result.epistemic_verdict is VerificationEpistemicState.VIOLATED
    assert fragment in result.diagnostics[0]


def _artifact_json(result: EngineExecutionResult) -> dict[str, object]:
    import json
    from typing import cast

    assert result.candidate_artifact_path is not None
    document = json.loads(Path(result.candidate_artifact_path).read_text(encoding="utf-8"))
    return cast("dict[str, object]", document)


def _shot_parameters(**overrides: object) -> dict[str, object]:
    parameters: dict[str, object] = {
        "scene_id": "SC01",
        "axis_normal": [0.0, 1.0],
        "subject_midpoint": [0.0, 0.0],
        "shots": [
            {"shot_id": "1A", "camera": [-1.0, -0.6], "frames": 3, "j_cut": "1/48"},
            {"shot_id": "1B", "camera": [0.0, -0.8], "frames": 3, "l_cut": "1/48"},
            {"shot_id": "1C", "camera": [1.0, -0.5], "frames": 3},
        ],
    }
    parameters.update(overrides)
    return parameters


# --------------------------------------------------------------------------- #
# AETHEL
# --------------------------------------------------------------------------- #


def test_aethel_shot_plan_honours_both_axis_laws(sandbox: Sandbox) -> None:
    adapter = AethelDirectorAdapter()
    request = _sandbox_request(sandbox, OP_SHOT_PLAN, _shot_parameters())
    result = adapter.execute(request)
    assert result.status is ExecutionStatus.SUCCEEDED
    assert result.epistemic_verdict is VerificationEpistemicState.PASS
    plan = _artifact_json(result)
    assert plan["scene_id"] == "SC01"
    assert plan["frame_rate"] == "24/1"
    assert plan["total_duration"] == "3/8"
    assert plan["laws"]["line_of_action_180"] == "PASS"  # type: ignore[index]
    assert plan["laws"]["camera_separation_30"] == "PASS"  # type: ignore[index]
    assert len(plan["shots"]) == 3  # type: ignore[arg-type]
    assert plan["j_cuts"][0]["audio_lead"] == "1/48"  # type: ignore[index]
    assert plan["l_cuts"][0]["audio_lag"] == "1/48"  # type: ignore[index]
    assert result.evidence_payload["shot_count"] == 3
    assert result.candidate_artifact_digest is not None
    assert result.execution_key.startswith("sha256:")


def test_aethel_preview_and_operation_guards(sandbox: Sandbox) -> None:
    adapter = AethelDirectorAdapter()
    preview = adapter.execute(
        _sandbox_request(
            sandbox,
            OP_SHOT_PLAN,
            _shot_parameters(),
            output_class=EngineOutputClass.PREVIEW,
            execution_id="preview-1",
        )
    )
    assert preview.output_class is EngineOutputClass.PREVIEW
    assert preview.status is ExecutionStatus.SUCCEEDED
    _assert_blocked(
        adapter.execute(_sandbox_request(sandbox, "nef.other", _shot_parameters())),
        "unsupported_operation",
    )
    _assert_blocked(
        adapter.execute(
            _sandbox_request(
                sandbox,
                "nef.other",
                _shot_parameters(),
                output_class=EngineOutputClass.VERIFIED_ARTIFACT,
            )
        ),
        "engines_cannot_emit_verified_artifacts",
    )


def test_aethel_law_violations(sandbox: Sandbox) -> None:
    adapter = AethelDirectorAdapter()
    crossing = _shot_parameters(
        axis_normal=[1.0, 0.0],
        shots=[
            {"shot_id": "1A", "camera": [-1.0, -0.6], "frames": 2},
            {"shot_id": "1B", "camera": [1.0, -0.6], "frames": 2},
        ],
    )
    _assert_violated(
        adapter.execute(_sandbox_request(sandbox, OP_SHOT_PLAN, crossing, execution_id="cross")),
        "line_of_action:crossed_between_shots_0_and_1",
    )
    on_axis = _shot_parameters(
        axis_normal=[0.0, 1.0],
        shots=[{"shot_id": "1A", "camera": [-1.0, 0.0], "frames": 2}],
    )
    _assert_violated(
        adapter.execute(_sandbox_request(sandbox, OP_SHOT_PLAN, on_axis, execution_id="axis")),
        "camera_on_the_axis",
    )
    too_close = _shot_parameters(
        shots=[
            {"shot_id": "1A", "camera": [-1.0, -0.6], "frames": 2},
            {"shot_id": "1B", "camera": [-1.02, -0.6], "frames": 2},
        ]
    )
    _assert_violated(
        adapter.execute(_sandbox_request(sandbox, OP_SHOT_PLAN, too_close, execution_id="close")),
        "angle_below_30deg",
    )


def test_aethel_rejects_malformed_parameters(sandbox: Sandbox) -> None:
    adapter = AethelDirectorAdapter()
    duplicate = _shot_parameters(
        shots=[
            {"shot_id": "1A", "camera": [-1.0, -0.6], "frames": 2},
            {"shot_id": "1A", "camera": [0.0, -0.8], "frames": 2},
        ]
    )
    _assert_blocked(
        adapter.execute(_sandbox_request(sandbox, OP_SHOT_PLAN, duplicate, execution_id="dup")),
        "invalid_request",
    )
    _assert_blocked(
        adapter.execute(
            _sandbox_request(
                sandbox, OP_SHOT_PLAN, _shot_parameters(shots=[]), execution_id="empty"
            )
        ),
        "invalid_request",
    )
    missing = _shot_parameters()
    del missing["axis_normal"]
    _assert_blocked(
        adapter.execute(_sandbox_request(sandbox, OP_SHOT_PLAN, missing, execution_id="missing")),
        "invalid_request",
    )
    zero_axis = _shot_parameters(axis_normal=[0.0, 0.0])
    _assert_blocked(
        adapter.execute(_sandbox_request(sandbox, OP_SHOT_PLAN, zero_axis, execution_id="zero")),
        "invalid_request",
    )


def test_adapter_guard_branches_for_preview_and_master(sandbox: Sandbox) -> None:
    class _NoPreviewAdapter(adapters_module._NefAdapter):
        def __init__(self) -> None:
            self.manifest = EngineManifest(
                engine_id="test.no-preview.v1",
                family=EngineFamily.OPERATIONAL_PACK,
                engine_version="1.0.0",
                abi_version="nef-abi-1",
                supported_operations=("op.test",),
                determinism=DeterminismTier.BIT_EXACT,
                supports_preview=False,
                supports_master=False,
                resource_profile=EngineResourceProfile(
                    cpu_cores=1,
                    ram_mb=1,
                    vram_mb=0,
                    disk_mb=1,
                    requires_gpu=False,
                    requires_network_egress=False,
                    estimated_latency_ms=1.0,
                    estimated_cost_units=1.0,
                    base_failure_risk=0.0,
                    quality_mean=1.0,
                    quality_std=0.0,
                ),
            )

        def _run(self, request: EngineExecutionRequest) -> EngineExecutionResult:
            raise AssertionError("the guard must stop this adapter")

    adapter = _NoPreviewAdapter()
    _assert_blocked(
        adapter.execute(
            _sandbox_request(sandbox, "op.test", {}, output_class=EngineOutputClass.PREVIEW)
        ),
        "preview_not_supported",
    )
    _assert_blocked(
        adapter.execute(_sandbox_request(sandbox, "op.test", {})), "master_not_supported"
    )
    with pytest.raises(TypeError, match="request must be an EngineExecutionRequest"):
        adapter.execute("request")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# TITAN
# --------------------------------------------------------------------------- #


def _pass_parameters(frame_digest: str, **overrides: object) -> dict[str, object]:
    parameters: dict[str, object] = {
        "target_duration": "1/2",
        "passes": [
            {
                "pass_id": "story_layout",
                "status": "PROPOSED",
                "duration": "1/4",
                "input_asset_digests": [frame_digest],
            },
            {
                "pass_id": "environment_pass",
                "status": "PROPOSED",
                "duration": "1/4",
                "input_asset_digests": [],
            },
        ],
    }
    parameters.update(overrides)
    return parameters


def test_titan_compiles_revision_bound_passes(sandbox: Sandbox) -> None:
    from nef_support import frame

    path, digest = sandbox.ingest("frame.png", frame())
    adapter = TitanPassCompilerAdapter()
    request = _sandbox_request(
        sandbox, OP_PASS_COMPILE, _pass_parameters(digest), inputs=((path, digest),)
    )
    result = adapter.execute(request)
    assert result.status is ExecutionStatus.SUCCEEDED
    specification = _artifact_json(result)
    assert specification["revision_id"] == "rev-1"
    assert specification["compiled_duration"] == "1/2"
    assert [entry["status"] for entry in specification["passes"]] == ["COMPILED", "COMPILED"]  # type: ignore[attr-defined]
    assert specification["passes"][0]["input_asset_digests"] == [digest]  # type: ignore[index]
    assert result.evidence_payload["pass_count"] == 2


def test_titan_rejects_unrealisable_passes(sandbox: Sandbox) -> None:
    from nef_support import frame

    path, digest = sandbox.ingest("frame.png", frame())
    adapter = TitanPassCompilerAdapter()
    inputs = ((path, digest),)

    def run(parameters: dict[str, object], execution_id: str) -> EngineExecutionResult:
        return adapter.execute(
            _sandbox_request(
                sandbox, OP_PASS_COMPILE, parameters, inputs=inputs, execution_id=execution_id
            )
        )

    _assert_violated(run(_pass_parameters(digest, passes=[]), "no_passes"), "no_passes_declared")
    unknown = _pass_parameters(digest)
    unknown["passes"] = [{"pass_id": "ghost_pass", "status": "PROPOSED"}]
    _assert_violated(run(unknown, "unknown"), "unknown_pass_id")
    approved = _pass_parameters(digest)
    approved["passes"] = [{"pass_id": "story_layout", "status": "APPROVED"}]
    _assert_violated(run(approved, "approved"), "is_not_PROPOSED")
    negative = _pass_parameters(digest)
    negative["passes"] = [{"pass_id": "story_layout", "status": "PROPOSED", "duration": "-1/4"}]
    _assert_violated(run(negative, "negative"), "negative_duration")
    unbound = _pass_parameters(digest)
    unbound["passes"] = [
        {"pass_id": "story_layout", "status": "PROPOSED", "input_asset_digests": ["deadbeef"]}
    ]
    _assert_violated(run(unbound, "unbound"), "binds_unverified_asset")
    _assert_violated(
        run(_pass_parameters(digest, target_duration="3/4"), "mismatch"), "duration_not_conserved"
    )
    _assert_blocked(run({"target_duration": "1/2", "passes": 3}, "badshape"), "invalid_request:")
    assert path


# --------------------------------------------------------------------------- #
# ATLAS
# --------------------------------------------------------------------------- #


def _environment_parameters(**overrides: object) -> dict[str, object]:
    parameters: dict[str, object] = {
        "sigma_t_per_m": [0.2, 0.3, 0.15],
        "segment_length_m": 0.5,
        "cos_theta": 0.95,
        "anisotropy_g": 0.4,
        "focal_length_mm": 50.0,
        "f_number": 2.8,
        "focus_distance_m": 2.0,
        "subject_distance_m": 3.0,
        "width": 8,
        "height": 4,
    }
    parameters.update(overrides)
    return parameters


def test_optics_formulas_are_mathematically_exact() -> None:
    assert beer_lambert_transmittance([0.1, 0.2]) == pytest.approx(math.exp(-0.3))
    with pytest.raises(ValueError, match="optical depth must be >= 0"):
        beer_lambert_transmittance([-1.0])
    forward = henyey_greenstein_phase(1.0, 0.2)
    backward = henyey_greenstein_phase(-1.0, 0.2)
    assert forward > backward
    isotropic_g_zero = henyey_greenstein_phase(0.0, 0.0)
    assert isotropic_g_zero == pytest.approx(1.0 / (4.0 * math.pi))
    forward_expected = (1.0 - 0.2**2) / (
        4.0 * math.pi * math.pow(1.0 + 0.2**2 - 2.0 * 0.2 * 1.0, 1.5)
    )
    assert forward == pytest.approx(forward_expected)
    with pytest.raises(ValueError, match="cos_theta must be in"):
        henyey_greenstein_phase(1.5, 0.0)
    with pytest.raises(ValueError, match="anisotropy_g must be strictly inside"):
        henyey_greenstein_phase(0.0, 1.0)
    coc = circle_of_confusion_mm(
        focal_length_mm=50.0, f_number=2.8, focus_distance_m=2.0, subject_distance_m=3.0
    )
    focal = 0.05
    expected = (abs(3.0 - 2.0) / 3.0) * (focal**2 / (2.8 * (2.0 - focal))) * 1000.0
    assert coc == pytest.approx(expected)
    with pytest.raises(ValueError, match="focal_length_mm and f_number"):
        circle_of_confusion_mm(
            focal_length_mm=0.0, f_number=2.8, focus_distance_m=2.0, subject_distance_m=3.0
        )
    with pytest.raises(ValueError, match="subject_distance_m must be beyond"):
        circle_of_confusion_mm(
            focal_length_mm=50.0, f_number=2.8, focus_distance_m=2.0, subject_distance_m=0.01
        )
    with pytest.raises(ValueError, match="focus_distance_m must be beyond"):
        circle_of_confusion_mm(
            focal_length_mm=50.0, f_number=2.8, focus_distance_m=0.01, subject_distance_m=3.0
        )


def test_atlas_renders_a_real_volumetric_frame(sandbox: Sandbox) -> None:
    adapter = AtlasEnvironmentAdapter()
    result = adapter.execute(
        _sandbox_request(sandbox, OP_ENVIRONMENT_RENDER, _environment_parameters())
    )
    assert result.status is ExecutionStatus.SUCCEEDED
    assert result.candidate_artifact_path is not None
    image = decode_rgb_png(Path(result.candidate_artifact_path).read_bytes())
    assert (image.width, image.height) == (8, 4)
    assert image.rows[0][:3] != image.rows[-1][:3]
    optical_depth = (0.2 + 0.3 + 0.15) * 0.5
    assert result.evidence_payload["optical_depth"] == pytest.approx(optical_depth)
    assert result.evidence_payload["transmittance"] == pytest.approx(math.exp(-optical_depth))
    assert result.evidence_payload["phase_function"] == pytest.approx(
        henyey_greenstein_phase(0.95, 0.4)
    )


def test_atlas_rejects_unphysical_optics(sandbox: Sandbox) -> None:
    adapter = AtlasEnvironmentAdapter()

    def run(parameters: dict[str, object], execution_id: str) -> EngineExecutionResult:
        return adapter.execute(
            _sandbox_request(sandbox, OP_ENVIRONMENT_RENDER, parameters, execution_id=execution_id)
        )

    assert run(_environment_parameters(sigma_t_per_m=[]), "empty").diagnostics[0] == (
        "empty_extinction_profile"
    )
    assert run(_environment_parameters(segment_length_m=0.0), "zero").diagnostics[0] == (
        "segment_length_m_must_be_positive"
    )
    assert run(_environment_parameters(sigma_t_per_m=[-0.1]), "neg").diagnostics[0] == (
        "negative_extinction_coefficient"
    )
    assert (
        "optics_law_violated" in run(_environment_parameters(anisotropy_g=1.0), "g").diagnostics[0]
    )
    assert (
        "optics_law_violated"
        in run(_environment_parameters(subject_distance_m=0.01), "coc").diagnostics[0]
    )
    defaults = adapter.execute(
        _sandbox_request(
            sandbox, OP_ENVIRONMENT_RENDER, {"sigma_t_per_m": [0.1]}, execution_id="defaults"
        )
    )
    assert defaults.status is ExecutionStatus.SUCCEEDED
    assert defaults.evidence_payload["frame"]["width"] == 32  # type: ignore[index]


# --------------------------------------------------------------------------- #
# MORPHEUS
# --------------------------------------------------------------------------- #


def _identity_parameters(**overrides: object) -> dict[str, object]:
    landmarks = [[0.0, 0.0, 0.0], [0.9, 0.0, 0.0], [0.0, 0.9, 0.0], [0.0, 0.0, 0.9]]
    parameters: dict[str, object] = {
        "reference_landmarks": landmarks,
        "posed_landmarks": [list(point) for point in landmarks],
        "bones": [[0, 1, "9/10"], [0, 2, "9/10"]],
        "tau_bone": 0.01,
        "tau_procrustes": 0.05,
        "albedo": [{"diffuse": [0.5, 0.4, 0.3], "specular": [0.1, 0.1, 0.1]}],
        "width": 16,
        "height": 16,
    }
    parameters.update(overrides)
    return parameters


def test_procrustes_recovers_a_known_rigid_motion() -> None:
    reference = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0], [1.0, 1.0, 1.0]]
    posed = [[0.0, 1.0, 0.0], [-1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [-1.0, 1.0, 1.0]]
    residual, condition = orthogonal_procrustes_residual(reference, posed)
    assert residual == pytest.approx(0.0, abs=1e-12)
    assert condition == pytest.approx(1.0)
    with pytest.raises(ValueError, match="equal size"):
        orthogonal_procrustes_residual(reference, posed[:3])
    with pytest.raises(ValueError, match="at least three landmarks"):
        orthogonal_procrustes_residual(reference[:2], posed[:2])
    with pytest.raises(ValueError, match="degenerate"):
        orthogonal_procrustes_residual(
            [[1.0, 1.0, 1.0], [1.0, 1.0, 1.0], [1.0, 1.0, 1.0]], reference[:3]
        )
    collinear = [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0], [2.0, 0.0, 0.0]]
    with pytest.raises(ValueError, match="rank-deficient"):
        orthogonal_procrustes_residual(collinear, collinear)


def test_morpheus_emits_a_certificate_and_keyframe(sandbox: Sandbox) -> None:
    adapter = MorpheusIdentityAdapter()
    result = adapter.execute(_sandbox_request(sandbox, OP_IDENTITY_LOCK, _identity_parameters()))
    assert result.status is ExecutionStatus.SUCCEEDED
    certificate = _artifact_json(result)
    assert certificate["landmark_count"] == 4
    assert certificate["procrustes_residual"] == pytest.approx(0.0, abs=1e-12)
    assert certificate["bone_count"] == 2
    keyframe_document = certificate["keyframe"]
    assert isinstance(keyframe_document, dict)
    keyframe = Path(sandbox.staging) / str(keyframe_document["file"])
    image = decode_rgb_png(keyframe.read_bytes())
    assert (image.width, image.height) == (16, 16)
    assert any(pixel for row in image.rows for pixel in row)


def test_morpheus_enforces_identity_laws(sandbox: Sandbox) -> None:
    adapter = MorpheusIdentityAdapter()

    def run(parameters: dict[str, object], execution_id: str) -> EngineExecutionResult:
        return adapter.execute(
            _sandbox_request(sandbox, OP_IDENTITY_LOCK, parameters, execution_id=execution_id)
        )

    _assert_violated(
        run(_identity_parameters(bones=[[0, 1, "1/2"]]), "bones"), "skeletal_bone_length_drift"
    )
    _assert_violated(
        run(_identity_parameters(tau_procrustes=-1.0), "residual"), "procrustes_residual_exceeded"
    )
    _assert_violated(
        run(_identity_parameters(posed_landmarks=[[0.0, 0.0, 0.0]]), "count"),
        "landmark_count_mismatch",
    )
    _assert_violated(run(_identity_parameters(bones=[[0, 1]]), "malformed"), "bone_0_malformed")
    _assert_violated(
        run(_identity_parameters(bones=[[0, 9, "1/1"]]), "missing"), "references_missing_landmark"
    )
    _assert_violated(
        run(_identity_parameters(bones=[[0, 1, "0/1"]]), "zero"), "initial_length_not_positive"
    )
    _assert_violated(
        run(
            _identity_parameters(
                albedo=[{"diffuse": [0.9, 0.1, 0.1], "specular": [0.5, 0.0, 0.0]}]
            ),
            "energy",
        ),
        "albedo_energy_not_conserved",
    )
    _assert_violated(
        run(_identity_parameters(albedo=[{"diffuse": [-0.1, 0, 0], "specular": [0, 0, 0]}]), "neg"),
        "albedo_0_negative",
    )
    degenerate = [[1.0, 1.0, 1.0], [1.0, 1.0, 1.0], [1.0, 1.0, 1.0]]
    _assert_violated(
        run(
            _identity_parameters(
                reference_landmarks=degenerate, posed_landmarks=[list(p) for p in degenerate]
            ),
            "degenerate",
        ),
        "procrustes_law_violated",
    )
    minimal = adapter.execute(
        _sandbox_request(
            sandbox,
            OP_IDENTITY_LOCK,
            {
                "reference_landmarks": _identity_parameters()["reference_landmarks"],
                "posed_landmarks": _identity_parameters()["posed_landmarks"],
            },
            execution_id="minimal",
        )
    )
    assert minimal.status is ExecutionStatus.SUCCEEDED
    assert minimal.evidence_payload["max_bone_deviation"] == 0.0


# --------------------------------------------------------------------------- #
# CHRONOS
# --------------------------------------------------------------------------- #


def _continuity_setup(
    sandbox: Sandbox, *, frames: int = 6, samples: int = 12000
) -> tuple[list[tuple[str, str]], tuple[str, str]]:
    from nef_support import gradient, tone, wav

    frame_assets: list[tuple[str, str]] = []
    for index in range(frames):
        frame_assets.append(sandbox.ingest(f"chronos-frame-{index}.png", gradient(8, 6, index)))
    audio = sandbox.ingest("chronos-dialogue.wav", wav(tone(samples)))
    return frame_assets, audio


def _chronos_parameters(frames: int = 6, **overrides: object) -> dict[str, object]:
    parameters: dict[str, object] = {
        "frame_input_indices": list(range(frames)),
        "audio_input_index": frames,
        "boundaries": [frames // 2 - 1],
        "tau_continuity": 6.0,
        "tau_rs": 0.05,
        "readout_time_s": 0.01,
        "horizontal_velocity_px_s": 10.0,
    }
    parameters.update(overrides)
    return parameters


def test_chronos_proves_colour_and_rational_continuity(sandbox: Sandbox) -> None:
    frames, audio = _continuity_setup(sandbox)
    result = ChronosContinuityAdapter().execute(
        _sandbox_request(
            sandbox, OP_CONTINUITY_CHECK, _chronos_parameters(), inputs=(*frames, audio)
        )
    )
    assert result.status is ExecutionStatus.SUCCEEDED
    report = _artifact_json(result)
    assert report["duration"] == "1/4"
    assert report["audio_frame_count"] == 12000
    assert report["frame_count"] == 6
    assert len(report["boundary_delta_e00"]) == 1  # type: ignore[arg-type]
    assert result.evidence_payload["rolling_shutter_shear"] == pytest.approx(10.0 * 0.01 / 6)


def test_chronos_rejects_broken_continuity(sandbox: Sandbox) -> None:
    frames, audio = _continuity_setup(sandbox)
    adapter = ChronosContinuityAdapter()

    def run(
        parameters: dict[str, object],
        execution_id: str,
        inputs: tuple[tuple[str, str], ...] | None = None,
    ) -> EngineExecutionResult:
        return adapter.execute(
            _sandbox_request(
                sandbox,
                OP_CONTINUITY_CHECK,
                parameters,
                inputs=inputs if inputs is not None else (*frames, audio),
                execution_id=execution_id,
            )
        )

    _assert_violated(
        run(_chronos_parameters(frame_input_indices=[]), "noframes"), "no_frames_declared"
    )
    _assert_violated(
        run(_chronos_parameters(audio_input_index=99), "range"), "input_index_out_of_range"
    )
    _assert_violated(run(_chronos_parameters(boundaries=[5]), "boundary"), "has_no_successor")
    _assert_violated(
        run(_chronos_parameters(tau_continuity=0.0), "colour"), "colour_continuity_violated"
    )
    _assert_violated(
        run(_chronos_parameters(horizontal_velocity_px_s=1000.0), "shear"),
        "rolling_shutter_shear_exceeded",
    )
    from nef_support import gradient, tone, wav

    mismatched = sandbox.ingest("chronos-short.wav", wav(tone(11000)))
    _assert_violated(
        run(_chronos_parameters(), "duration", (*frames, mismatched)), "duration_mismatch"
    )
    wide = sandbox.ingest("chronos-wide.png", gradient(10, 6, 0))
    _assert_violated(
        run(_chronos_parameters(), "dim", (wide, *frames[1:], audio)), "frame_dimension_mismatch"
    )
    other_timebase = RationalMediaTimebase(frame_rate_num=24, audio_sample_rate_hz=44100)
    _assert_violated(
        adapter.execute(
            _sandbox_request(
                sandbox,
                OP_CONTINUITY_CHECK,
                _chronos_parameters(),
                inputs=(*frames, audio),
                timebase=other_timebase,
                execution_id="lock",
            )
        ),
        "audio_sample_lock_violated",
    )
    _assert_blocked(run({"frame_input_indices": "not-a-list"}, "shape"), "invalid_request:")


# --------------------------------------------------------------------------- #
# OMEGA
# --------------------------------------------------------------------------- #


def _audio_setup(
    sandbox: Sandbox,
    samples: list[int],
    *,
    rate: int = 48000,
    channels: int = 1,
    label: str = "master",
) -> tuple[str, str]:
    from nef_support import wav

    return sandbox.ingest(
        f"omega-{label}-{rate}-{channels}.wav",
        wav(samples, sample_rate=rate, channels=channels),
    )


def test_omega_masters_to_target_without_clipping(sandbox: Sandbox) -> None:
    from nef_support import tone

    audio = _audio_setup(sandbox, tone(12000, amplitude=0.1))
    result = OmegaAcousticsAdapter().execute(
        _sandbox_request(
            sandbox,
            OP_AUDIO_MASTER,
            {"audio_input_index": 0, "target_lufs": -16.0},
            inputs=(audio,),
        )
    )
    assert result.status is ExecutionStatus.SUCCEEDED
    assert result.evidence_payload["measured_lufs_after"] == pytest.approx(-16.0, abs=0.1)
    assert result.evidence_payload["true_peak_dbtp"] <= -1.0  # type: ignore[operator]
    assert result.evidence_payload["phase_correlation"] == pytest.approx(1.0)
    assert result.evidence_payload["frame_count"] == 12000
    assert result.evidence_payload["duration"] == "1/4"
    assert result.quality_uncertainty > 0.0
    mastered = Path(str(result.candidate_artifact_path)).read_bytes()
    from nexus_ai_agent.creative.federation.contracts import decode_pcm_wav

    assert decode_pcm_wav(mastered).frame_count == 12000


def test_omega_enforces_postconditions(sandbox: Sandbox) -> None:
    from nef_support import tone

    audio = _audio_setup(sandbox, tone(12000, amplitude=0.1))
    adapter = OmegaAcousticsAdapter()

    def run(
        parameters: dict[str, object], execution_id: str, path: tuple[str, str] | None = None
    ) -> EngineExecutionResult:
        return adapter.execute(
            _sandbox_request(
                sandbox,
                OP_AUDIO_MASTER,
                parameters,
                inputs=(path if path is not None else audio,),
                execution_id=execution_id,
            )
        )

    assert run({"audio_input_index": 5}, "range").diagnostics[0] == "audio_input_index_out_of_range"
    unreachable = run({"audio_input_index": 0, "target_lufs": 0.0}, "unreachable")
    _assert_violated(unreachable, "loudness_target_unreachable")
    silence = _audio_setup(sandbox, [0] * 12000, label="silence")
    _assert_violated(
        run({"audio_input_index": 0}, "silence", silence), "loudness_measurement_failed"
    )
    from nef_support import wav

    tri = sandbox.ingest("omega-tri.wav", wav(tone(1000) * 3, channels=3))
    _assert_violated(run({"audio_input_index": 0}, "tri", tri), "unsupported_channel_count:3")
    left = tone(12000, amplitude=0.1)
    out_of_phase = sandbox.ingest(
        "omega-phase.wav",
        wav(
            [value for pair in zip(left, [-v for v in left], strict=True) for value in pair],
            channels=2,
        ),
    )
    _assert_violated(
        run({"audio_input_index": 0, "tau_phase": 0.5}, "phase", out_of_phase),
        "stereo_phase_correlation_below_tau",
    )
    block = _audio_setup(sandbox, tone(12000), label="block")
    assert run({"audio_input_index": 0}, "block", block).status is ExecutionStatus.SUCCEEDED


def test_mastering_postconditions_are_expressed_once() -> None:
    from nexus_ai_agent.creative.federation.adapters import mastering_violations

    assert (
        mastering_violations(
            achieved_lufs=-16.0,
            target_lufs=-16.0,
            tolerance_lu=0.1,
            true_peak_dbtp=-1.0,
            ceiling_dbtp=-1.0,
        )
        == ()
    )
    loudness = mastering_violations(
        achieved_lufs=-12.0,
        target_lufs=-16.0,
        tolerance_lu=0.1,
        true_peak_dbtp=-2.0,
        ceiling_dbtp=-1.0,
    )
    assert loudness == ("loudness_target_unreachable:-12.000!=-16.000",)
    peak = mastering_violations(
        achieved_lufs=-16.0,
        target_lufs=-16.0,
        tolerance_lu=0.1,
        true_peak_dbtp=0.5,
        ceiling_dbtp=-1.0,
    )
    assert peak == ("true_peak_ceiling_exceeded:0.500>-1.000",)
    both = mastering_violations(
        achieved_lufs=-12.0,
        target_lufs=-16.0,
        tolerance_lu=0.1,
        true_peak_dbtp=0.5,
        ceiling_dbtp=-1.0,
    )
    assert len(both) == 2


def test_loudness_measurement_primitives() -> None:
    from nef_support import tone

    from nexus_ai_agent.creative.federation.adapters import bs1770_loudness

    mono = [[value / 32768.0 for value in tone(24000, amplitude=0.5)]]
    loudness, mean_square = bs1770_loudness(mono, 48000)
    # Re-derived when the adapter's high-pass numerator was corrected to the
    # BS.1770 Table 1 triple (1, -2, 1): the expected value below is the
    # ENGINE's answer for the identical signal
    # (creative/audio_engine/loudness_bs1770.measure_bs1770_numpy, -9.71484144694372),
    # not a re-reading of the adapter.  The adapter now agrees with it to
    # 2.0e-14 LU; tests/unit/creative/federation/test_loudness_pair.py holds
    # that equality directly at 1e-9.  Same tolerances as before.
    assert loudness == pytest.approx(-9.71484144694372, abs=1e-9)
    assert mean_square == pytest.approx(0.1252033229258008, abs=1e-12)
    assert bs1770_loudness([[0.1] * 100], 48000)[0] < 0.0  # shorter than one block
    with pytest.raises(ValueError, match="at least one channel"):
        bs1770_loudness([], 48000)
    with pytest.raises(ValueError, match="same length"):
        bs1770_loudness([[0.1, 0.2], [0.1]], 48000)
    with pytest.raises(ValueError, match="empty audio"):
        bs1770_loudness([[]], 48000)
    with pytest.raises(ValueError, match="absolute gate"):
        bs1770_loudness([[0.0] * 4800], 48000)
    with pytest.raises(ValueError, match="sample_rate must be > 0"):
        from nexus_ai_agent.creative.federation.adapters import k_weighting_coefficients

        k_weighting_coefficients(0)


def test_true_peak_and_phase_primitives() -> None:
    from nef_support import tone

    flat = [[value / 32768.0 for value in tone(4800, amplitude=0.5)]]
    assert true_peak_dbtp(flat) > -20.0
    assert true_peak_dbtp([[0.0] * 10]) == -math.inf
    assert stereo_phase_correlation([[0.1, 0.2]]) == 1.0
    assert stereo_phase_correlation([[0.0, 0.0], [0.0, 0.0]]) == 1.0
    inverted = stereo_phase_correlation([[0.5, 0.5], [-0.5, -0.5]])
    assert inverted == pytest.approx(-1.0)
    with pytest.raises(ValueError, match="at least 2 inter-sample phases"):
        true_peak_dbtp([[0.1]], phases=1)


def test_loudness_uncertainty_matches_the_bs1770_identity() -> None:

    standard, decibels = loudness_quantization_uncertainty(0.01, 48000, bits=16)
    q = 2.0**-15
    expected_variance = q * q * 0.01 / (3.0 * 48000) + q**4 / (180.0 * 48000)
    assert standard == pytest.approx(math.sqrt(expected_variance))
    assert decibels == pytest.approx((10.0 / math.log(10.0)) * standard / 0.01)
    with pytest.raises(ValueError, match="mean square must be > 0"):
        loudness_quantization_uncertainty(0.0, 10)
    with pytest.raises(ValueError, match="sample_count must be > 0"):
        loudness_quantization_uncertainty(0.01, 0)
    with pytest.raises(ValueError, match="bits must be > 1"):
        loudness_quantization_uncertainty(0.01, 10, bits=1)


# --------------------------------------------------------------------------- #
# Colour science primitives
# --------------------------------------------------------------------------- #


def test_colour_primitives_are_role_consistent() -> None:
    from nef_support import frame, gradient

    assert srgb_channel_to_linear(0.0) == 0.0
    assert srgb_channel_to_linear(1.0) == 1.0
    assert srgb_channel_to_linear(0.04) == pytest.approx(0.04 / 12.92)
    lightness, a_star, b_star = rgb_to_lab((255, 255, 255))
    assert lightness == pytest.approx(100.0, abs=0.1)
    assert a_star == pytest.approx(0.0, abs=0.1)
    assert b_star == pytest.approx(0.0, abs=0.1)
    assert ciede2000((50.0, 0.0, 0.0), (50.0, 0.0, 0.0)) == pytest.approx(0.0)
    assert ciede2000((50.0, 0.0, 0.0), (50.1, 0.0, 0.0)) == pytest.approx(0.1, abs=0.02)
    assert ciede2000((50.0, 0.0, 0.0), (60.0, 0.0, 0.0)) == pytest.approx(
        ciede2000((60.0, 0.0, 0.0), (50.0, 0.0, 0.0))
    )
    assert ciede2000((50.0, 0.0, 0.0), (60.0, 0.0, 0.0)) > 5.0
    flat = frame(width=4, height=2, colour=(10, 20, 30))
    assert mean_rgb(flat) == pytest.approx((10.0, 20.0, 30.0))
    assert psnr_db(flat, flat) == math.inf
    assert math.isfinite(psnr_db(gradient(4, 2, 0), gradient(4, 2, 1)))
    with pytest.raises(ValueError, match="identical image dimensions"):
        psnr_db(flat, gradient(6, 2, 0))
    with pytest.raises(ValueError, match="sRGB channel must be in"):
        srgb_channel_to_linear(1.5)


def test_gum_helpers_separate_evidence_from_ignorance() -> None:
    assert tri_state_verdict(0.1, 0.01, 0.5) == "PASS"
    assert tri_state_verdict(0.9, 0.01, 0.5) == "VIOLATED"
    assert tri_state_verdict(0.49, 0.02, 0.5) == "UNOBSERVED"
    estimate, uncertainty = gum_first_order([0.01], [[4e-6]], [1.0])
    assert estimate == pytest.approx(0.01)
    assert uncertainty == pytest.approx(0.002)
    with pytest.raises(ValueError, match="dimensions disagree"):
        gum_first_order([0.1], [[1.0]], [1.0, 1.0])
    with pytest.raises(ValueError, match="dimensions disagree"):
        gum_first_order([0.1, 0.2], [[1.0]], [1.0, 0.0])
    with pytest.raises(ValueError, match="not symmetric"):
        gum_first_order([0.1, 0.2], [[1.0, 0.5], [0.4, 1.0]], [1.0, 0.0])


def _laws() -> list[dict[str, object]]:
    return [
        {
            "law_id": "shadow_light_azimuth_collinearity",
            "measurement": [0.02],
            "covariance": [[4e-6]],
            "jacobian": [1.0],
            "threshold": 0.05,
        },
        {
            "law_id": "rigid_body_acceleration_continuity",
            "measurement": [0.4],
            "covariance": [[1e-4]],
            "jacobian": [1.0],
            "threshold": 1.0,
        },
        {
            "law_id": "anatomical_joint_limit",
            "measurement": [95.0],
            "covariance": [[0.25]],
            "jacobian": [1.0],
            "threshold": 120.0,
        },
        {
            "law_id": "z_depth_ordering",
            "measurement": [0.01],
            "covariance": [[1e-6]],
            "jacobian": [1.0],
            "threshold": 0.02,
        },
    ]


def test_veritas_passes_every_physical_law(sandbox: Sandbox) -> None:
    result = VeritasPhysicsCourtAdapter().execute(
        _sandbox_request(sandbox, OP_PHYSICS_AUDIT, {"laws": _laws()})
    )
    assert result.status is ExecutionStatus.SUCCEEDED
    assert result.epistemic_verdict is VerificationEpistemicState.PASS
    verdict = _artifact_json(result)
    assert len(verdict["laws"]) == 4  # type: ignore[arg-type]
    assert verdict["laws"][0]["expanded_uncertainty"] == pytest.approx(0.004)  # type: ignore[index]
    assert result.evidence_payload["law_count"] == 4


def test_veritas_separates_violation_from_ignorance(sandbox: Sandbox) -> None:
    adapter = VeritasPhysicsCourtAdapter()

    def run(parameters: dict[str, object], execution_id: str) -> EngineExecutionResult:
        return adapter.execute(
            _sandbox_request(sandbox, OP_PHYSICS_AUDIT, parameters, execution_id=execution_id)
        )

    broken = _laws()
    broken[0] = {**broken[0], "measurement": [0.2]}
    _assert_violated(run({"laws": broken}, "violated"), "physics_law_violated")
    straddling = _laws()
    straddling[0] = {**straddling[0], "measurement": [0.049], "covariance": [[1e-4]]}
    unobserved = run({"laws": straddling}, "straddle")
    assert unobserved.epistemic_verdict is VerificationEpistemicState.UNOBSERVED
    assert unobserved.status is ExecutionStatus.SUCCEEDED
    _assert_violated(run({"laws": []}, "empty"), "no_laws_declared")
    bad_covariance = _laws()
    bad_covariance[0] = {**bad_covariance[0], "covariance": [[1.0, 2.0], [2.0, 1.0]]}
    _assert_blocked(run({"laws": bad_covariance}, "cov"), "invalid_request:")
    _assert_blocked(run({"laws": 3}, "shape"), "invalid_request:")
    single = adapter.execute(
        _sandbox_request(
            sandbox,
            OP_PHYSICS_AUDIT,
            {
                "law_id": "single_law",
                "measurement": [0.1],
                "covariance": [[1e-4]],
                "jacobian": [1.0],
                "threshold": 0.5,
            },
            execution_id="single",
        )
    )
    assert single.status is ExecutionStatus.SUCCEEDED
    assert single.epistemic_verdict is VerificationEpistemicState.PASS


def test_prometheus_seals_a_merkle_tree_and_quarantines(sandbox: Sandbox) -> None:
    from nef_support import frame, gradient

    first = sandbox.ingest("gov-a.png", gradient(8, 6, 0))
    second = sandbox.ingest("gov-b.png", gradient(8, 6, 1))
    third = sandbox.ingest("gov-c.png", frame())
    adapter = PrometheusGovernanceAdapter()
    result = adapter.execute(
        _sandbox_request(
            sandbox,
            OP_GOVERNANCE_SEAL,
            {"pairs": [{"reference_index": 0, "candidate_index": 0, "min_psnr_db": 30.0}]},
            inputs=(first, second, third),
        )
    )
    assert result.status is ExecutionStatus.SUCCEEDED
    assert result.evidence_payload["leaf_count"] == 3
    assert len(str(result.evidence_payload["merkle_root"])) == 64
    report = _artifact_json(result)
    assert report["quarantined_indices"] == []
    assert report["pairs"][0]["psnr_db"] is None  # type: ignore[index]
    drifted = adapter.execute(
        _sandbox_request(
            sandbox,
            OP_GOVERNANCE_SEAL,
            {"pairs": [{"reference_index": 0, "candidate_index": 1, "min_psnr_db": 100.0}]},
            inputs=(first, second),
            execution_id="drift",
        )
    )
    _assert_violated(drifted, "psnr_below_threshold:1")

    def run(
        parameters: dict[str, object],
        execution_id: str,
        inputs: tuple[tuple[str, str], ...],
    ) -> EngineExecutionResult:
        return adapter.execute(
            _sandbox_request(
                sandbox,
                OP_GOVERNANCE_SEAL,
                parameters,
                inputs=inputs,
                execution_id=execution_id,
            )
        )

    _assert_violated(run({"pairs": []}, "nopairs", (first,)), "no_artifact_pairs_declared")
    _assert_violated(
        run(
            {"pairs": [{"reference_index": 0, "candidate_index": 9, "min_psnr_db": 1.0}]},
            "range",
            (first,),
        ),
        "index_out_of_range",
    )
    small = sandbox.ingest("gov-small.png", frame(width=6, height=4))
    _assert_blocked(
        run(
            {"pairs": [{"reference_index": 0, "candidate_index": 1, "min_psnr_db": 1.0}]},
            "dim",
            (first, small),
        ),
        "invalid_request:",
    )


def test_edit_pack_builds_an_edit_decision_list(sandbox: Sandbox) -> None:
    from nef_support import frame

    path, digest = sandbox.ingest("edit-clip.png", frame())
    adapter = OperationalPackFederationAdapter("EDIT")
    result = adapter.execute(
        _sandbox_request(
            sandbox,
            OP_PACK_EDIT,
            {"clips": [{"clip_id": "c1", "source_digest": digest, "in": "0/1", "out": "1/24"}]},
            inputs=((path, digest),),
        )
    )
    assert result.status is ExecutionStatus.SUCCEEDED
    edit_list = _artifact_json(result)
    assert edit_list["total_duration"] == "1/24"
    assert edit_list["clips"][0]["duration"] == "1/24"  # type: ignore[index]
    assert result.evidence_payload["clip_count"] == 1

    def run(parameters: dict[str, object], execution_id: str) -> EngineExecutionResult:
        return adapter.execute(
            _sandbox_request(
                sandbox,
                OP_PACK_EDIT,
                parameters,
                inputs=((path, digest),),
                execution_id=execution_id,
            )
        )

    _assert_violated(run({"clips": []}, "empty"), "no_clips_declared")
    _assert_violated(
        run(
            {"clips": [{"clip_id": "c1", "source_digest": "deadbeef", "in": "0/1", "out": "1/24"}]},
            "unbound",
        ),
        "source_not_bound",
    )
    _assert_violated(
        run(
            {"clips": [{"clip_id": "c1", "source_digest": digest, "in": "1/24", "out": "0/1"}]},
            "order",
        ),
        "empty_or_negative",
    )
    _assert_blocked(run({"clips": 3}, "shape"), "invalid_request:")


def test_caption_pack_writes_persian_sidecars(sandbox: Sandbox) -> None:
    cues = [
        {"start": "0/1", "end": "1/8", "text": "بازگشت آغاز می‌شود."},
        {"start": "1/8", "end": "1/4", "text": "پروتکل فعال است."},
    ]
    adapter = OperationalPackFederationAdapter("CAPTION")
    srt = adapter.execute(
        _sandbox_request(sandbox, OP_PACK_CAPTION, {"format": "srt", "cues": cues})
    )
    assert srt.status is ExecutionStatus.SUCCEEDED
    assert srt.candidate_artifact_path is not None
    srt_text = Path(srt.candidate_artifact_path).read_text(encoding="utf-8")
    assert "00:00:00,000 --> 00:00:00,125" in srt_text
    assert "بازگشت آغاز می‌شود." in srt_text
    assert srt.evidence_payload["cue_count"] == 2
    ass = adapter.execute(
        _sandbox_request(
            sandbox, OP_PACK_CAPTION, {"format": "ass", "cues": cues}, execution_id="ass"
        )
    )
    assert ass.status is ExecutionStatus.SUCCEEDED
    assert "[Events]" in Path(str(ass.candidate_artifact_path)).read_text(encoding="utf-8")

    def run(parameters: dict[str, object], execution_id: str) -> EngineExecutionResult:
        return adapter.execute(
            _sandbox_request(sandbox, OP_PACK_CAPTION, parameters, execution_id=execution_id)
        )

    _assert_violated(run({"format": "srt", "cues": []}, "empty"), "no_cues_declared")
    _assert_violated(
        run(
            {
                "format": "srt",
                "cues": [
                    {"start": "0/1", "end": "1/4", "text": "a"},
                    {"start": "1/8", "end": "1/2", "text": "b"},
                ],
            },
            "overlap",
        ),
        "cue_1_overlaps_previous",
    )
    _assert_violated(
        run({"format": "srt", "cues": [{"start": "1/4", "end": "1/4", "text": "a"}]}, "zero"),
        "cue_0_non_positive_duration",
    )
    _assert_violated(run({"format": "vtt", "cues": cues}, "format"), "unsupported_caption_format")
    _assert_blocked(run({"format": "srt", "cues": "nope"}, "shape"), "invalid_request:")


def test_delivery_pack_packages_master_and_otio(sandbox: Sandbox) -> None:
    from nef_support import tone, wav

    master = sandbox.ingest("delivery-master.wav", wav(tone(12000)))
    adapter = OperationalPackFederationAdapter("DELIVERY")
    result = adapter.execute(
        _sandbox_request(
            sandbox,
            OP_PACK_DELIVERY,
            {"timeline_name": "master v1", "duration": "1/4"},
            inputs=(master,),
        )
    )
    assert result.status is ExecutionStatus.SUCCEEDED
    otio = _artifact_json(result)
    assert otio["OTIO_SCHEMA"] == "Timeline.1"
    assert otio["duration"] == "1/4"
    assert otio["tracks"]["children"][0]["kind"] == "Video"  # type: ignore[index]
    assert result.evidence_payload["master_digest"] == master[1]
    no_duration = adapter.execute(
        _sandbox_request(
            sandbox,
            OP_PACK_DELIVERY,
            {"timeline_name": "x"},
            inputs=(master,),
            execution_id="nodur",
        )
    )
    assert "duration" not in _artifact_json(no_duration)
    _assert_violated(
        adapter.execute(
            _sandbox_request(
                sandbox,
                OP_PACK_DELIVERY,
                {"master_input_index": 4},
                inputs=(master,),
                execution_id="range",
            )
        ),
        "master_input_index_out_of_range",
    )
    _assert_blocked(
        adapter.execute(
            _sandbox_request(
                sandbox,
                OP_PACK_DELIVERY,
                {"master_input_index": 0, "duration": "abc"},
                inputs=(master,),
                execution_id="bad",
            )
        ),
        "invalid_request:",
    )


def test_motion_pack_interpolates_keyframes(sandbox: Sandbox) -> None:
    adapter = OperationalPackFederationAdapter("MOTION")
    parameters = {
        "keyframes": [
            {"t": "0/1", "value": 0.0},
            {"t": "1/4", "value": 1.0},
            {"t": "1/2", "value": 0.5},
        ],
        "samples": 8,
    }
    motion = adapter.execute(_sandbox_request(sandbox, OP_PACK_MOTION, parameters))
    assert motion.status is ExecutionStatus.SUCCEEDED
    samples = _artifact_json(motion)["samples"]
    assert len(samples) == 9  # type: ignore[arg-type]
    assert samples[0]["value"] == pytest.approx(0.0)  # type: ignore[index]
    assert samples[4]["value"] == pytest.approx(1.0)  # type: ignore[index]
    assert samples[-1]["value"] == pytest.approx(0.5)  # type: ignore[index]
    assert motion.evidence_payload["sample_count"] == 9
    _assert_violated(
        adapter.execute(
            _sandbox_request(
                sandbox,
                OP_PACK_MOTION,
                {"keyframes": [{"t": "0/1", "value": 0.0}]},
                execution_id="single",
            )
        ),
        "motion_needs_two_keyframes",
    )
    _assert_violated(
        adapter.execute(
            _sandbox_request(
                sandbox,
                OP_PACK_MOTION,
                {
                    "keyframes": [
                        {"t": "0/1", "value": 0.0},
                        {"t": "0/1", "value": 1.0},
                    ]
                },
                execution_id="unsorted",
            )
        ),
        "keyframe_1_not_monotonic",
    )
    _assert_blocked(
        adapter.execute(
            _sandbox_request(sandbox, OP_PACK_MOTION, {"keyframes": "x"}, execution_id="shape")
        ),
        "invalid_request:",
    )


def test_slideshow_pack_stitches_a_timeline(sandbox: Sandbox) -> None:
    from nef_support import frame

    first = sandbox.ingest("slide-a.png", frame())
    second = sandbox.ingest("slide-b.png", frame(colour=(90, 10, 10)))
    adapter = OperationalPackFederationAdapter("SLIDESHOW")
    result = adapter.execute(
        _sandbox_request(
            sandbox,
            OP_PACK_SLIDESHOW,
            {
                "slides": [
                    {"asset_digest": first[1], "duration": "1/2"},
                    {"asset_digest": second[1], "duration": "1/2"},
                ]
            },
            inputs=(first, second),
        )
    )
    assert result.status is ExecutionStatus.SUCCEEDED
    timeline = _artifact_json(result)
    assert timeline["total"] == "1/1"
    assert len(timeline["slides"]) == 2  # type: ignore[arg-type]
    _assert_violated(
        adapter.execute(
            _sandbox_request(
                sandbox,
                OP_PACK_SLIDESHOW,
                {"slides": []},
                inputs=(first,),
                execution_id="empty",
            )
        ),
        "no_slides_declared",
    )
    _assert_violated(
        adapter.execute(
            _sandbox_request(
                sandbox,
                OP_PACK_SLIDESHOW,
                {"slides": [{"asset_digest": first[1], "duration": "0/1"}]},
                inputs=(first,),
                execution_id="zero",
            )
        ),
        "slide_0_non_positive_duration",
    )
    _assert_violated(
        adapter.execute(
            _sandbox_request(
                sandbox,
                OP_PACK_SLIDESHOW,
                {"slides": [{"asset_digest": "deadbeef", "duration": "1/2"}]},
                inputs=(first,),
                execution_id="unbound",
            )
        ),
        "slide_0_asset_not_bound",
    )


def test_scene_and_portrait_packs_fail_closed_without_kernels(sandbox: Sandbox) -> None:
    for pack, kernel in (
        ("SCENE", "scene_neural_kernel"),
        ("PORTRAIT", "portrait_neural_kernel"),
    ):
        adapter = OperationalPackFederationAdapter(pack)
        assert kernel in adapter.manifest.required_kernels
        blocked = adapter.execute(
            _sandbox_request(sandbox, adapter.manifest.supported_operations[0], {})
        )
        assert blocked.status is ExecutionStatus.BLOCKED
        assert blocked.epistemic_verdict is VerificationEpistemicState.BLOCKED
        assert blocked.diagnostics[0] == f"missing_required_kernel:{kernel}"
        injected = adapter.execute(
            _sandbox_request(
                sandbox,
                adapter.manifest.supported_operations[0],
                {"injected_kernels": [kernel]},
                execution_id="injected",
            )
        )
        assert injected.status is ExecutionStatus.BLOCKED
        assert injected.diagnostics[0] == f"pack_kernel_not_enabled:{pack}"


def test_pack_kernel_requirement_is_visible_to_the_registry(sandbox: Sandbox) -> None:
    adapter = OperationalPackFederationAdapter("SCENE")
    registry = NagarEngineFederationRegistry()
    registry.register(adapter)
    hardware = {
        "ram_mb": 8192,
        "vram_mb": 8192,
        "gpu_available": True,
        "allow_network_egress": True,
    }
    request = _sandbox_request(sandbox, OP_PACK_SCENE, {})
    preflight = registry.preflight_engine(
        adapter.manifest.engine_id, request, hardware, frozenset()
    )
    assert not preflight.ready
    assert preflight.missing_kernels == ("scene_neural_kernel",)
    injected = registry.preflight_engine(
        adapter.manifest.engine_id, request, hardware, frozenset({"scene_neural_kernel"})
    )
    assert injected.ready, injected.reason
    with pytest.raises(ValueError, match="unknown operational pack"):
        OperationalPackFederationAdapter("HOLOGRAM")


def test_engine_fleet_exposes_every_shipped_engine() -> None:
    fleet = build_engine_fleet()
    engine_ids = [adapter.manifest.engine_id for adapter in fleet]
    assert len(engine_ids) == 15
    assert len(set(engine_ids)) == 15
    assert set(engine_ids) >= {
        "nagar.aethel.director.v1",
        "nagar.titan.compiler.v1",
        "nagar.atlas.environment.v1",
        "nagar.morpheus.identity.v1",
        "nagar.chronos.continuity.v1",
        "nagar.omega.acoustics.v1",
        "nagar.veritas.court.v1",
        "nagar.prometheus.governance.v1",
        "nagar.pack.edit.v1",
        "nagar.pack.caption.v1",
        "nagar.pack.delivery.v1",
        "nagar.pack.motion.v1",
        "nagar.pack.scene.v1",
        "nagar.pack.portrait.v1",
        "nagar.pack.slideshow.v1",
    }
    families = {adapter.manifest.family for adapter in fleet}
    assert families == {
        EngineFamily.DIRECTOR_PLANNING,
        EngineFamily.PHYSICAL_VISUAL,
        EngineFamily.TEMPORAL_CONTINUITY,
        EngineFamily.AUDIO_ACOUSTICS,
        EngineFamily.VERIFICATION_TRUST,
        EngineFamily.OPERATIONAL_PACK,
    }
