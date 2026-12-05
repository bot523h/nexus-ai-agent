"""Typed creative IR and the deterministic federation DAG compiler.

``compile_creative_ir_to_dag`` is deliberately strict: it refuses an ambiguous
plan (unknown dependency, cycle, duplicate node) and an unrealisable one
(missing engine, incompatible edge, wavefront that cannot fit in memory). It is
also deliberately deterministic — Kahn's sort with a lexicographic min-queue,
fixed wavefront packing order, JCS digests — so the same IR compiles to the same
``dag_digest`` and the same idempotency keys on every machine.
"""

from __future__ import annotations

import heapq
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from types import MappingProxyType

from nexus_ai_agent.creative.federation.contracts import (
    ColorimetricProfile,
    EngineOutputClass,
    RationalMediaTimebase,
    canonical_digest,
    jcs_bytes,
    jsonable_value,
    neumaier_sum,
    require_bool,
    require_exact_fraction,
    require_int,
    require_str,
    sha256_hex,
)
from nexus_ai_agent.creative.federation.registry_and_portfolio import (
    HardwareCapacityEnvelope,
    NagarEngineFederationRegistry,
    PortfolioObjectiveWeights,
    select_optimal_engine_route,
)

#: Media kinds a node may consume or produce.
MEDIA_KINDS = frozenset({"VIDEO", "AUDIO", "IMAGE", "SCRIPT", "SCENE_3D", "MULTIMODAL"})

#: Operations that are allowed to change the timebase across an edge.
DEFAULT_TIMEBASE_CONVERTERS = frozenset(
    {
        "timebase.convert",
        "rate.convert",
        "audio.resample",
        "video.conform.frame_rate",
    }
)

_IDEMPOTENCY_DOMAIN = b"NEF-NODE\x00"


class DAGCompilationError(Exception):
    """A plan that cannot be compiled without lying about feasibility."""

    def __init__(self, reason: str, *, nodes: Sequence[str] = ()) -> None:
        self.reason = reason
        self.nodes = tuple(nodes)
        suffix = f" [{', '.join(self.nodes)}]" if self.nodes else ""
        super().__init__(f"{reason}{suffix}")


@dataclass(frozen=True)
class TypedCreativeIRNode:
    """One typed creative operation, with its exact time and colour contract."""

    node_id: str
    operation_id: str
    preferred_engine_id: str | None = None
    dependencies: tuple[str, ...] = ()
    input_media_kind: str = "VIDEO"
    output_media_kind: str = "VIDEO"
    timebase: RationalMediaTimebase = field(
        default_factory=lambda: RationalMediaTimebase(frame_rate_num=24)
    )
    color_profile: ColorimetricProfile = field(default_factory=ColorimetricProfile)
    allow_explicit_tone_map: bool = False
    parameters: Mapping[str, object] = field(compare=False, default_factory=dict)
    deadline_ms: int = 30000

    def __post_init__(self) -> None:
        require_str(self.node_id, "node_id")
        require_str(self.operation_id, "operation_id")
        if self.preferred_engine_id is not None:
            require_str(self.preferred_engine_id, "preferred_engine_id")
        if not isinstance(self.dependencies, tuple):
            raise TypeError("dependencies must be a tuple")
        for index, dependency in enumerate(self.dependencies):
            require_str(dependency, f"dependencies[{index}]")
        if len(set(self.dependencies)) != len(self.dependencies):
            raise ValueError(f"node {self.node_id} declares a duplicate dependency")
        if self.node_id in self.dependencies:
            raise ValueError(f"node {self.node_id} cannot depend on itself")
        for attribute in ("input_media_kind", "output_media_kind"):
            value = getattr(self, attribute)
            if value not in MEDIA_KINDS:
                raise ValueError(f"{attribute} must be one of {sorted(MEDIA_KINDS)}, got {value}")
        if not isinstance(self.timebase, RationalMediaTimebase):
            raise TypeError("timebase must be a RationalMediaTimebase")
        if not isinstance(self.color_profile, ColorimetricProfile):
            raise TypeError("color_profile must be a ColorimetricProfile")
        require_bool(self.allow_explicit_tone_map, "allow_explicit_tone_map")
        if not isinstance(self.parameters, Mapping):
            raise TypeError("parameters must be a Mapping")
        object.__setattr__(self, "parameters", MappingProxyType(dict(self.parameters)))
        require_int(self.deadline_ms, "deadline_ms", minimum=1)

    @property
    def parameters_digest(self) -> str:
        """Canonical digest of the node parameters (JSON scalars only)."""
        return canonical_digest(jsonable_value(self.parameters))

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "node_id": self.node_id,
            "operation_id": self.operation_id,
            "preferred_engine_id": self.preferred_engine_id,
            "dependencies": list(self.dependencies),
            "input_media_kind": self.input_media_kind,
            "output_media_kind": self.output_media_kind,
            "allow_explicit_tone_map": self.allow_explicit_tone_map,
            "parameters_digest": self.parameters_digest,
            "deadline_ms": self.deadline_ms,
        }


@dataclass(frozen=True)
class TypedCreativeIRPlan:
    """A named set of typed nodes plus the exact target duration of the deliverable."""

    plan_id: str
    nodes: tuple[TypedCreativeIRNode, ...]
    target_duration: Fraction | None = None

    def __post_init__(self) -> None:
        require_str(self.plan_id, "plan_id")
        if not isinstance(self.nodes, tuple):
            raise TypeError("nodes must be a tuple")
        if not self.nodes:
            raise ValueError("a creative IR plan needs at least one node")
        for node in self.nodes:
            if not isinstance(node, TypedCreativeIRNode):
                raise TypeError("nodes must all be TypedCreativeIRNode instances")
        identifiers = [node.node_id for node in self.nodes]
        if len(set(identifiers)) != len(identifiers):
            duplicates = sorted({item for item in identifiers if identifiers.count(item) > 1})
            raise ValueError(f"duplicate node ids in plan: {duplicates}")
        if self.target_duration is not None:
            exact = require_exact_fraction(self.target_duration, "target_duration")
            if exact < 0:
                raise ValueError("target_duration must be >= 0")
            object.__setattr__(self, "target_duration", exact)

    def node(self, node_id: str) -> TypedCreativeIRNode:
        for node in self.nodes:
            if node.node_id == node_id:
                return node
        raise KeyError(f"unknown node {node_id!r}")

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id,
            "target_duration": None
            if self.target_duration is None
            else f"{self.target_duration.numerator}/{self.target_duration.denominator}",
            "nodes": [node.to_jcs_dict() for node in self.nodes],
        }


@dataclass(frozen=True)
class CompiledDAGNode:
    """A node bound to a concrete engine, wavefront level, and fencing epoch."""

    node_id: str
    operation_id: str
    engine_id: str
    engine_version: str
    dependencies: tuple[str, ...]
    level: int
    sub_batch: int
    idempotency_key: str
    fencing_epoch: int
    deadline_ms: int
    parameters_digest: str
    input_media_kind: str
    output_media_kind: str

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "node_id": self.node_id,
            "operation_id": self.operation_id,
            "engine_id": self.engine_id,
            "engine_version": self.engine_version,
            "dependencies": list(self.dependencies),
            "level": self.level,
            "sub_batch": self.sub_batch,
            "idempotency_key": self.idempotency_key,
            "fencing_epoch": self.fencing_epoch,
            "deadline_ms": self.deadline_ms,
            "parameters_digest": self.parameters_digest,
            "input_media_kind": self.input_media_kind,
            "output_media_kind": self.output_media_kind,
        }


@dataclass(frozen=True)
class CompiledFederationDAG:
    """The compiled, resource-checked execution graph."""

    plan_id: str
    nodes: tuple[CompiledDAGNode, ...]
    levels: tuple[tuple[str, ...], ...]
    dag_digest: str
    peak_wavefront_ram_mb: int
    peak_wavefront_vram_mb: int
    base_fencing_epoch: int
    #: How ``peak_wavefront_ram_mb`` was obtained.  This is an ANALYTIC MODEL --
    #: the largest sum of the per-node declared budgets inside one wavefront
    #: batch -- not a measured resident set size.  Recorded as a sibling field so
    #: no reader can mistake one for the other (G12 / EV-1).
    peak_wavefront_ram_basis: str = "ANALYTIC_MODEL"

    def node(self, node_id: str) -> CompiledDAGNode:
        for node in self.nodes:
            if node.node_id == node_id:
                return node
        raise KeyError(f"unknown compiled node {node_id!r}")

    def topological_order(self) -> tuple[str, ...]:
        return tuple(node.node_id for node in self.nodes)

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "plan_id": self.plan_id,
            "dag_digest": self.dag_digest,
            "levels": [list(level) for level in self.levels],
            "peak_wavefront_ram_mb": self.peak_wavefront_ram_mb,
            "peak_wavefront_ram_mb_basis": self.peak_wavefront_ram_basis,
            "peak_wavefront_vram_mb": self.peak_wavefront_vram_mb,
            "base_fencing_epoch": self.base_fencing_epoch,
            "nodes": [node.to_jcs_dict() for node in self.nodes],
        }


def kahn_topological_order(nodes: Sequence[TypedCreativeIRNode]) -> tuple[str, ...]:
    """Kahn's algorithm with a lexicographic min-queue (deterministic order)."""
    by_id = {node.node_id: node for node in nodes}
    indegree = {node.node_id: len(node.dependencies) for node in nodes}
    dependents: dict[str, list[str]] = {node.node_id: [] for node in nodes}
    for node in nodes:
        for dependency in node.dependencies:
            if dependency not in by_id:
                raise DAGCompilationError(
                    f"unknown dependency {dependency!r}", nodes=[node.node_id]
                )
            dependents[dependency].append(node.node_id)
    ready = [node_id for node_id, degree in indegree.items() if degree == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        current = heapq.heappop(ready)
        order.append(current)
        for dependent in sorted(dependents[current]):
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                heapq.heappush(ready, dependent)
    if len(order) != len(nodes):
        cycle = sorted(node_id for node_id in indegree if node_id not in set(order))
        raise DAGCompilationError("cycle detected in creative IR", nodes=cycle)
    return tuple(order)


def _check_edge(
    upstream: TypedCreativeIRNode,
    downstream: TypedCreativeIRNode,
    timebase_converters: frozenset[str],
) -> None:
    if downstream.operation_id not in timebase_converters:
        if upstream.timebase.frame_rate != downstream.timebase.frame_rate:
            raise DAGCompilationError(
                "timebase frame-rate mismatch across an edge without a converter",
                nodes=[upstream.node_id, downstream.node_id],
            )
        if upstream.timebase.audio_sample_rate_hz != downstream.timebase.audio_sample_rate_hz:
            raise DAGCompilationError(
                "audio sample-rate mismatch across an edge without a converter",
                nodes=[upstream.node_id, downstream.node_id],
            )
    if not upstream.color_profile.is_compatible_with(
        downstream.color_profile,
        allow_explicit_tone_map=downstream.allow_explicit_tone_map,
    ):
        raise DAGCompilationError(
            "colorimetric profiles are incompatible across an edge",
            nodes=[upstream.node_id, downstream.node_id],
        )


def _partition_wavefront(
    members: Sequence[tuple[str, int, int]],
    *,
    ram_budget: int,
    vram_budget: int,
) -> tuple[dict[str, int], int, int]:
    """Greedily pack one wavefront into bounded sub-batches (sorted node ids)."""
    assignment: dict[str, int] = {}
    batch_ram = 0
    batch_vram = 0
    batch_index = 0
    peak_ram = 0
    peak_vram = 0
    for node_id, ram_mb, vram_mb in members:
        if ram_mb > ram_budget:
            raise DAGCompilationError(
                f"node {node_id} needs {ram_mb} MB but the wavefront budget is {ram_budget} MB",
                nodes=[node_id],
            )
        if vram_mb > vram_budget:
            raise DAGCompilationError(
                f"node {node_id} needs {vram_mb} MB VRAM but the wavefront budget is "
                f"{vram_budget} MB",
                nodes=[node_id],
            )
        would_exceed = (
            neumaier_sum((float(batch_ram), float(ram_mb))) > ram_budget
            or neumaier_sum((float(batch_vram), float(vram_mb))) > vram_budget
        )
        if would_exceed and (batch_ram or batch_vram):
            batch_index += 1
            batch_ram = 0
            batch_vram = 0
        batch_ram += ram_mb
        batch_vram += vram_mb
        peak_ram = max(peak_ram, batch_ram)
        peak_vram = max(peak_vram, batch_vram)
        assignment[node_id] = batch_index
    return assignment, peak_ram, peak_vram


def compile_creative_ir_to_dag(
    plan: TypedCreativeIRPlan,
    *,
    registry: NagarEngineFederationRegistry,
    hardware: HardwareCapacityEnvelope,
    weights: PortfolioObjectiveWeights,
    injected_kernels: frozenset[str],
    base_fencing_epoch: int = 1,
    timebase_converters: frozenset[str] = DEFAULT_TIMEBASE_CONVERTERS,
    output_class: EngineOutputClass = EngineOutputClass.EXECUTION,
) -> CompiledFederationDAG:
    """Compile ``plan`` into an engine-bound, resource-checked, fenced DAG."""
    if not isinstance(plan, TypedCreativeIRPlan):
        raise TypeError("plan must be a TypedCreativeIRPlan")
    if not isinstance(registry, NagarEngineFederationRegistry):
        raise TypeError("registry must be a NagarEngineFederationRegistry")
    if not isinstance(hardware, HardwareCapacityEnvelope):
        raise TypeError("hardware must be a HardwareCapacityEnvelope")
    if not isinstance(weights, PortfolioObjectiveWeights):
        raise TypeError("weights must be a PortfolioObjectiveWeights")
    if not isinstance(injected_kernels, frozenset):
        raise TypeError("injected_kernels must be a frozenset")
    require_int(base_fencing_epoch, "base_fencing_epoch", minimum=0)
    if not isinstance(output_class, EngineOutputClass):
        raise TypeError("output_class must be an EngineOutputClass")

    order = kahn_topological_order(plan.nodes)
    by_id = {node.node_id: node for node in plan.nodes}
    for node in plan.nodes:
        for dependency in node.dependencies:
            _check_edge(by_id[dependency], node, timebase_converters)

    levels: dict[str, int] = {}
    for node_id in order:
        node = by_id[node_id]
        if not node.dependencies:
            levels[node_id] = 0
        else:
            levels[node_id] = 1 + max(levels[dependency] for dependency in node.dependencies)

    engine_choice: dict[str, tuple[str, str, int, int]] = {}
    for node_id in order:
        node = by_id[node_id]
        candidates = list(registry.engines_for_operation(node.operation_id))
        if node.preferred_engine_id is not None:
            candidates = [
                manifest
                for manifest in candidates
                if manifest.engine_id == node.preferred_engine_id
            ]
        decision = select_optimal_engine_route(
            operation_id=node.operation_id,
            candidates=candidates,
            hardware=hardware,
            weights=weights,
            injected_kernels=injected_kernels,
        )
        if decision.selected_engine_id is None:
            reasons = ", ".join(item.reason for item in decision.rejections) or "empty_portfolio"
            raise DAGCompilationError(
                f"no feasible engine for node {node_id} ({reasons})", nodes=[node_id]
            )
        manifest = registry.get(decision.selected_engine_id).manifest
        engine_choice[node_id] = (
            manifest.engine_id,
            manifest.engine_version,
            manifest.resource_profile.ram_mb,
            manifest.resource_profile.vram_mb,
        )

    wavefronts: dict[int, list[tuple[str, int, int]]] = {}
    for node_id in order:
        engine_id, _version, ram_mb, vram_mb = engine_choice[node_id]
        if engine_id not in registry:
            # pragma: no cover - engines are resolved from the same live registry
            raise DAGCompilationError(f"engine {engine_id} vanished during compilation")
        wavefronts.setdefault(levels[node_id], []).append((node_id, ram_mb, vram_mb))

    sub_batch: dict[str, int] = {}
    peak_ram = 0
    peak_vram = 0
    for level in sorted(wavefronts):
        members = sorted(wavefronts[level], key=lambda item: item[0])
        assignment, level_ram, level_vram = _partition_wavefront(
            members,
            ram_budget=hardware.max_wavefront_ram_mb,
            vram_budget=hardware.wavefront_vram_budget_mb,
        )
        sub_batch.update(assignment)
        peak_ram = max(peak_ram, level_ram)
        peak_vram = max(peak_vram, level_vram)

    fingerprint_payload = {
        "plan": plan.to_jcs_dict(),
        "base_fencing_epoch": base_fencing_epoch,
        "hardware": hardware.to_jcs_dict(),
        "weights": weights.to_jcs_dict(),
        "output_class": output_class.value,
        "bindings": [
            {
                "node_id": node_id,
                "engine_id": engine_choice[node_id][0],
                "engine_version": engine_choice[node_id][1],
                "level": levels[node_id],
                "sub_batch": sub_batch[node_id],
            }
            for node_id in order
        ],
    }
    dag_digest = "sha256:" + sha256_hex(jcs_bytes(fingerprint_payload))

    compiled: list[CompiledDAGNode] = []
    for node_id in order:
        node = by_id[node_id]
        engine_id, engine_version, _ram, _vram = engine_choice[node_id]
        fencing_epoch = base_fencing_epoch + levels[node_id]
        idempotency_key = "sha256:" + sha256_hex(
            _IDEMPOTENCY_DOMAIN
            + jcs_bytes(
                {
                    "dag_digest": dag_digest,
                    "node_id": node_id,
                    "engine_id": engine_id,
                    "fencing_epoch": fencing_epoch,
                }
            )
        )
        compiled.append(
            CompiledDAGNode(
                node_id=node_id,
                operation_id=node.operation_id,
                engine_id=engine_id,
                engine_version=engine_version,
                dependencies=node.dependencies,
                level=levels[node_id],
                sub_batch=sub_batch[node_id],
                idempotency_key=idempotency_key,
                fencing_epoch=fencing_epoch,
                deadline_ms=node.deadline_ms,
                parameters_digest=node.parameters_digest,
                input_media_kind=node.input_media_kind,
                output_media_kind=node.output_media_kind,
            )
        )

    level_groups: list[tuple[str, ...]] = []
    for level in sorted(wavefronts):
        level_groups.append(tuple(node.node_id for node in compiled if node.level == level))
    return CompiledFederationDAG(
        plan_id=plan.plan_id,
        nodes=tuple(compiled),
        levels=tuple(level_groups),
        dag_digest=dag_digest,
        peak_wavefront_ram_mb=peak_ram,
        peak_wavefront_vram_mb=peak_vram,
        base_fencing_epoch=base_fencing_epoch,
    )
