"""NEF registry and the constrained multi-objective portfolio optimizer.

The registry is *self-aware*: every engine publishes a manifest (family, ABI,
operations, kernels, resource envelope) and the registry refuses to hand out an
engine whose preconditions are unmet. Route selection is a GUM lower-confidence
Lagrangian minimisation over the feasible set, with deterministic tie-breaking,
so the same inputs always produce the same route on every machine.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType

from nexus_ai_agent.creative.federation.contracts import (
    ENGINE_ABI_VERSION,
    EngineContract,
    EngineExecutionRequest,
    EngineFamily,
    EngineManifest,
    EnginePreflightReport,
    VerificationEpistemicState,
    neumaier_sum,
    require_bool,
    require_enum,
    require_float,
    require_int,
    require_str,
)

_HARDWARE_KEYS = frozenset({"ram_mb", "vram_mb", "gpu_available", "allow_network_egress"})


@dataclass(frozen=True)
class HardwareCapacityEnvelope:
    """The machine a route must fit into, including the per-wavefront memory cap."""

    max_ram_mb: int
    max_vram_mb: int
    max_wavefront_ram_mb: int
    gpu_available: bool
    allow_network_egress: bool
    deadline_ms: int
    cpu_cores: int = 8
    max_vram_per_wavefront_mb: int | None = None

    def __post_init__(self) -> None:
        require_int(self.max_ram_mb, "max_ram_mb", minimum=0)
        require_int(self.max_vram_mb, "max_vram_mb", minimum=0)
        require_int(self.max_wavefront_ram_mb, "max_wavefront_ram_mb", minimum=0)
        require_int(self.deadline_ms, "deadline_ms", minimum=1)
        require_int(self.cpu_cores, "cpu_cores", minimum=1)
        require_bool(self.gpu_available, "gpu_available")
        require_bool(self.allow_network_egress, "allow_network_egress")
        if self.max_vram_per_wavefront_mb is not None:
            require_int(self.max_vram_per_wavefront_mb, "max_vram_per_wavefront_mb", minimum=0)

    @property
    def wavefront_vram_budget_mb(self) -> int:
        """Per-wavefront VRAM cap, defaulting to the total VRAM budget."""
        if self.max_vram_per_wavefront_mb is None:
            return self.max_vram_mb
        return self.max_vram_per_wavefront_mb

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "max_ram_mb": self.max_ram_mb,
            "max_vram_mb": self.max_vram_mb,
            "max_wavefront_ram_mb": self.max_wavefront_ram_mb,
            "gpu_available": self.gpu_available,
            "allow_network_egress": self.allow_network_egress,
            "deadline_ms": self.deadline_ms,
            "cpu_cores": self.cpu_cores,
            "max_vram_per_wavefront_mb": self.max_vram_per_wavefront_mb,
        }


@dataclass(frozen=True)
class PortfolioObjectiveWeights:
    """Lagrangian weights: latency, cost, risk, and (negative) quality."""

    lambda_time: float
    lambda_cost: float
    lambda_risk: float
    lambda_quality: float

    def __post_init__(self) -> None:
        require_float(self.lambda_time, "lambda_time", minimum=0.0)
        require_float(self.lambda_cost, "lambda_cost", minimum=0.0)
        require_float(self.lambda_risk, "lambda_risk", minimum=0.0)
        require_float(self.lambda_quality, "lambda_quality", minimum=0.0)
        if (
            neumaier_sum(
                (self.lambda_time, self.lambda_cost, self.lambda_risk, self.lambda_quality)
            )
            <= 0.0
        ):
            raise ValueError("at least one portfolio weight must be strictly positive")

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "lambda_time": self.lambda_time,
            "lambda_cost": self.lambda_cost,
            "lambda_risk": self.lambda_risk,
            "lambda_quality": self.lambda_quality,
        }


@dataclass(frozen=True)
class PortfolioRejection:
    """One pruned engine and the exact reason it was pruned."""

    engine_id: str
    reason: str

    def __post_init__(self) -> None:
        require_str(self.engine_id, "engine_id")
        require_str(self.reason, "reason")


@dataclass(frozen=True)
class PortfolioSelectionDecision:
    """The chosen route (or the epistemic abstention) plus full audit detail."""

    selected_engine_id: str | None
    epistemic_state: VerificationEpistemicState
    objective_cost: float
    lower_confidence_quality: float
    ranked_engine_ids: tuple[str, ...] = ()
    rejections: tuple[PortfolioRejection, ...] = ()
    reason: str = "selected"
    diagnostics: Mapping[str, object] = field(compare=False, default_factory=dict)

    def __post_init__(self) -> None:
        require_enum(self.epistemic_state, VerificationEpistemicState, "epistemic_state")
        if self.selected_engine_id is None:
            if self.epistemic_state is VerificationEpistemicState.PASS:
                raise ValueError("an abstention cannot claim PASS")
        else:
            require_str(self.selected_engine_id, "selected_engine_id")
        if isinstance(self.objective_cost, bool) or not isinstance(
            self.objective_cost, (int, float)
        ):
            raise TypeError("objective_cost must be a real number")
        if math.isnan(float(self.objective_cost)):
            raise ValueError("objective_cost must not be NaN")
        require_float(self.lower_confidence_quality, "lower_confidence_quality")
        object.__setattr__(self, "diagnostics", MappingProxyType(dict(self.diagnostics)))

    @property
    def feasible(self) -> bool:
        """Whether the optimizer selected an engine at all."""
        return self.selected_engine_id is not None

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "selected_engine_id": self.selected_engine_id,
            "epistemic_state": self.epistemic_state.value,
            "objective_cost": self.objective_cost,
            "lower_confidence_quality": self.lower_confidence_quality,
            "ranked_engine_ids": list(self.ranked_engine_ids),
            "rejections": [
                {"engine_id": item.engine_id, "reason": item.reason} for item in self.rejections
            ],
            "reason": self.reason,
        }


def _rejection_reason(
    manifest: EngineManifest, hardware: HardwareCapacityEnvelope, kernels: frozenset[str]
) -> str | None:
    """The single highest-priority hard-feasibility violation, or ``None``."""
    profile = manifest.resource_profile
    if profile.requires_network_egress and not hardware.allow_network_egress:
        return "network_egress_not_allowed"
    if profile.requires_gpu and not hardware.gpu_available:
        return "gpu_required_but_unavailable"
    if profile.ram_mb > hardware.max_ram_mb:
        return f"ram_mb_exceeds_envelope:{profile.ram_mb}>{hardware.max_ram_mb}"
    if profile.vram_mb > hardware.max_vram_mb:
        return f"vram_mb_exceeds_envelope:{profile.vram_mb}>{hardware.max_vram_mb}"
    if profile.estimated_latency_ms > hardware.deadline_ms:
        return f"latency_exceeds_deadline:{profile.estimated_latency_ms}>{hardware.deadline_ms}"
    missing = tuple(kernel for kernel in manifest.required_kernels if kernel not in kernels)
    if missing:
        return "missing_required_kernel:" + ",".join(missing)
    return None


def select_optimal_engine_route(
    *,
    operation_id: str,
    candidates: Sequence[EngineManifest],
    hardware: HardwareCapacityEnvelope,
    weights: PortfolioObjectiveWeights,
    injected_kernels: frozenset[str],
    confidence_z: float = 1.96,
    latency_reference_ms: float | None = None,
    cost_reference_units: float | None = None,
) -> PortfolioSelectionDecision:
    """Choose ``E* = argmin J(E)`` over the feasible set, or abstain (BLOCKED).

    ``J(E) = w_T T/T_ref + w_C C/C_ref + w_R R - w_Q max(0, Q_hat - z u_c(Q_hat))``
    with Kahan–Neumaier summation and a lexicographic ``engine_id`` tie-break.
    """
    require_str(operation_id, "operation_id")
    if not isinstance(hardware, HardwareCapacityEnvelope):
        raise TypeError("hardware must be a HardwareCapacityEnvelope")
    if not isinstance(weights, PortfolioObjectiveWeights):
        raise TypeError("weights must be a PortfolioObjectiveWeights")
    require_float(confidence_z, "confidence_z", minimum=0.0)
    if not isinstance(injected_kernels, frozenset):
        raise TypeError("injected_kernels must be a frozenset")

    rejections: list[PortfolioRejection] = []
    feasible: list[EngineManifest] = []
    for manifest in candidates:
        if not isinstance(manifest, EngineManifest):
            raise TypeError("candidates must all be EngineManifest instances")
        if operation_id not in manifest.supported_operations:
            rejections.append(
                PortfolioRejection(manifest.engine_id, f"operation_not_supported:{operation_id}")
            )
            continue
        reason = _rejection_reason(manifest, hardware, injected_kernels)
        if reason is not None:
            rejections.append(PortfolioRejection(manifest.engine_id, reason))
            continue
        feasible.append(manifest)

    if not feasible:
        return PortfolioSelectionDecision(
            selected_engine_id=None,
            epistemic_state=VerificationEpistemicState.BLOCKED,
            objective_cost=float("inf"),
            lower_confidence_quality=0.0,
            rejections=tuple(rejections),
            reason="no_feasible_engine_in_portfolio",
            diagnostics={"operation_id": operation_id, "feasible_count": 0},
        )

    if latency_reference_ms is None:
        latency_reference_ms = max(
            (manifest.resource_profile.estimated_latency_ms for manifest in feasible), default=0.0
        )
    if cost_reference_units is None:
        cost_reference_units = max(
            (manifest.resource_profile.estimated_cost_units for manifest in feasible), default=0.0
        )
    latency_reference = max(latency_reference_ms, 1e-9)
    cost_reference = max(cost_reference_units, 1e-9)

    ranked: list[tuple[float, str, float]] = []
    for manifest in feasible:
        profile = manifest.resource_profile
        lower_confidence_quality = max(
            0.0, profile.quality_mean - confidence_z * profile.quality_std
        )
        objective = neumaier_sum(
            (
                weights.lambda_time * (profile.estimated_latency_ms / latency_reference),
                weights.lambda_cost * (profile.estimated_cost_units / cost_reference),
                weights.lambda_risk * profile.base_failure_risk,
                -weights.lambda_quality * lower_confidence_quality,
            )
        )
        ranked.append((objective, manifest.engine_id, lower_confidence_quality))
    ranked.sort(key=lambda item: (item[0], item[1]))
    best_cost, best_engine_id, best_quality = ranked[0]
    return PortfolioSelectionDecision(
        selected_engine_id=best_engine_id,
        epistemic_state=VerificationEpistemicState.PASS,
        objective_cost=best_cost,
        lower_confidence_quality=best_quality,
        ranked_engine_ids=tuple(engine_id for _, engine_id, _ in ranked),
        rejections=tuple(rejections),
        reason="selected",
        diagnostics={
            "operation_id": operation_id,
            "feasible_count": len(feasible),
            "confidence_z": confidence_z,
            "latency_reference_ms": latency_reference,
            "cost_reference_units": cost_reference,
        },
    )


class NagarEngineFederationRegistry:
    """A self-aware directory of engine adapters, indexed by operation and family."""

    def __init__(self) -> None:
        self._engines: dict[str, EngineContract] = {}
        self._by_operation: dict[str, list[str]] = {}
        self._by_family: dict[EngineFamily, list[str]] = {}

    # -- registration ------------------------------------------------------ #

    def register(self, adapter: EngineContract) -> EngineManifest:
        """Register ``adapter``; a same-ABI newer version replaces an older one."""
        if not isinstance(adapter, EngineContract):
            raise TypeError(
                "registered engines must satisfy the EngineContract protocol (manifest + execute)"
            )
        manifest = adapter.manifest
        if not isinstance(manifest, EngineManifest):
            raise TypeError("adapter.manifest must be an EngineManifest")
        existing = self._engines.get(manifest.engine_id)
        if existing is not None:
            previous = existing.manifest
            if previous.abi_version != manifest.abi_version:
                raise ValueError(
                    f"engine {manifest.engine_id} cannot change ABI from "
                    f"{previous.abi_version} to {manifest.abi_version} in place"
                )
            if previous.engine_version == manifest.engine_version:
                raise ValueError(f"engine {manifest.engine_id} is already registered")
        self._engines[manifest.engine_id] = adapter
        for operation_id in manifest.supported_operations:
            index = self._by_operation.setdefault(operation_id, [])
            if manifest.engine_id not in index:
                index.append(manifest.engine_id)
                index.sort()
        family_index = self._by_family.setdefault(manifest.family, [])
        if manifest.engine_id not in family_index:
            family_index.append(manifest.engine_id)
            family_index.sort()
        return manifest

    # -- introspection ----------------------------------------------------- #

    def __len__(self) -> int:
        return len(self._engines)

    def __contains__(self, engine_id: object) -> bool:
        return isinstance(engine_id, str) and engine_id in self._engines

    def manifests(self) -> tuple[EngineManifest, ...]:
        """Every manifest, ordered by ``engine_id`` (deterministic)."""
        return tuple(self._engines[engine_id].manifest for engine_id in sorted(self._engines))

    def adapters(self) -> tuple[EngineContract, ...]:
        """Every registered adapter, ordered by ``engine_id``."""
        return tuple(self._engines[engine_id] for engine_id in sorted(self._engines))

    def get(self, engine_id: str) -> EngineContract:
        try:
            return self._engines[engine_id]
        except KeyError as exc:
            raise KeyError(f"unknown engine {engine_id!r}") from exc

    def engines_for_operation(self, operation_id: str) -> tuple[EngineManifest, ...]:
        return tuple(
            self._engines[engine_id].manifest
            for engine_id in self._by_operation.get(operation_id, ())
        )

    def engines_in_family(self, family: EngineFamily) -> tuple[EngineManifest, ...]:
        require_enum(family, EngineFamily, "family")
        return tuple(
            self._engines[engine_id].manifest for engine_id in self._by_family.get(family, ())
        )

    def families(self) -> tuple[EngineFamily, ...]:
        return tuple(sorted(self._by_family, key=lambda family: family.value))

    # -- preflight --------------------------------------------------------- #

    def preflight_engine(
        self,
        engine_id: str,
        request: EngineExecutionRequest,
        available_hardware: Mapping[str, object],
        injected_kernels: Iterable[str],
        *,
        abi_version: str = ENGINE_ABI_VERSION,
    ) -> EnginePreflightReport:
        """Prove an engine can run this request here, or say exactly why not."""
        if not isinstance(request, EngineExecutionRequest):
            raise TypeError("request must be an EngineExecutionRequest")
        if not isinstance(available_hardware, Mapping):
            raise TypeError("available_hardware must be a Mapping")
        missing_keys = sorted(_HARDWARE_KEYS - set(available_hardware))
        if missing_keys:
            raise ValueError(f"available_hardware is missing keys: {missing_keys}")
        adapter = self.get(engine_id)
        manifest = adapter.manifest
        if manifest.abi_version != abi_version:
            return EnginePreflightReport(
                ready=False,
                epistemic_state=VerificationEpistemicState.BLOCKED,
                reason=f"abi_incompatible:{manifest.abi_version}!={abi_version}",
            )
        if request.operation_id not in manifest.supported_operations:
            return EnginePreflightReport(
                ready=False,
                epistemic_state=VerificationEpistemicState.BLOCKED,
                reason=f"unsupported_operation:{request.operation_id}",
            )
        profile = manifest.resource_profile
        if profile.requires_network_egress and not available_hardware["allow_network_egress"]:
            return EnginePreflightReport(
                ready=False,
                epistemic_state=VerificationEpistemicState.BLOCKED,
                reason="network_egress_not_allowed",
            )
        if profile.requires_gpu and not available_hardware["gpu_available"]:
            return EnginePreflightReport(
                ready=False,
                epistemic_state=VerificationEpistemicState.BLOCKED,
                reason="gpu_required_but_unavailable",
            )
        ram_mb = require_int(available_hardware["ram_mb"], "ram_mb", minimum=0)
        vram_mb = require_int(available_hardware["vram_mb"], "vram_mb", minimum=0)
        if profile.ram_mb > ram_mb:
            return EnginePreflightReport(
                ready=False,
                epistemic_state=VerificationEpistemicState.BLOCKED,
                reason=f"ram_mb_exceeds_available:{profile.ram_mb}>{ram_mb}",
            )
        if profile.vram_mb > vram_mb:
            return EnginePreflightReport(
                ready=False,
                epistemic_state=VerificationEpistemicState.BLOCKED,
                reason=f"vram_mb_exceeds_available:{profile.vram_mb}>{vram_mb}",
            )
        kernels = frozenset(injected_kernels)
        missing = tuple(kernel for kernel in manifest.required_kernels if kernel not in kernels)
        if missing:
            return EnginePreflightReport(
                ready=False,
                epistemic_state=VerificationEpistemicState.BLOCKED,
                reason="missing_required_kernel:" + ",".join(missing),
                missing_kernels=missing,
            )
        return EnginePreflightReport(
            ready=True, epistemic_state=VerificationEpistemicState.PASS, reason="ready"
        )

    # -- route selection --------------------------------------------------- #

    def select_route(
        self,
        operation_id: str,
        *,
        hardware: HardwareCapacityEnvelope,
        weights: PortfolioObjectiveWeights,
        injected_kernels: frozenset[str],
        confidence_z: float = 1.96,
        candidates: Sequence[EngineManifest] | None = None,
    ) -> PortfolioSelectionDecision:
        """Select a route from the engines that declare ``operation_id``."""
        pool = self.engines_for_operation(operation_id) if candidates is None else tuple(candidates)
        return select_optimal_engine_route(
            operation_id=operation_id,
            candidates=pool,
            hardware=hardware,
            weights=weights,
            injected_kernels=injected_kernels,
            confidence_z=confidence_z,
        )
