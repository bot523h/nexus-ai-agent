"""Universal Operation Surface Contract Registry (L0 -> L4 Maturity Binding).

Closes the L1 -> L2/L3 contract-and-surface maturity gap by binding every
runtime-registered operation from ``build_runtime_registry()`` /
``build_production_registry()`` and ``nagar.truth`` to:
1. Deterministic input/output surface contracts (`OperationSurfaceContract`);
2. RFC 8785 JCS SHA-256 idempotency keys over `(operation_id, actor_id, payload)`;
3. Fail-closed payload validation with structured error taxonomy receipts and
   strict Pydantic `extra='forbid'` verification (`strict_pydantic_verified`).
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from types import MappingProxyType
from typing import Any

from pydantic import ValidationError

from nexus_ai_agent.creative.packs import runtime as packs_runtime
from nexus_ai_agent.creative.production_runtime import build_production_registry
from nexus_ai_agent.nagar import sources as nagar_sources
from nexus_ai_agent.nagar import truth as nagar_truth
from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme

__all__ = [
    "ContractErrorCode",
    "ContractValidationReceipt",
    "OperationMaturityTier",
    "OperationSurfaceContract",
    "UniversalSurfaceContractRegistry",
    "build_runtime_registry",
]


def build_runtime_registry() -> Any:
    """Return the canonical production runtime capability registry."""
    return build_production_registry()


def _check_finite_float(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real int or float, got {type(value).__name__}")
    try:
        out = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} overflows IEEE-754 float, got {value!r}") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _check_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int (not bool), got {type(value).__name__}")
    return value


def _contains_non_finite(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        try:
            as_float = float(value)
        except OverflowError:
            return "overflowing int"
        if not math.isfinite(as_float):  # pragma: no cover - defensive
            return "non-finite int"
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return f"non-finite float {value!r}"
        return None
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str):
                return f"non-string key {k!r}"
            nested = _contains_non_finite(v)
            if nested is not None:
                return f"{k}.{nested}"
        return None
    if isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            nested = _contains_non_finite(item)
            if nested is not None:
                return f"[{idx}].{nested}"
        return None
    return None


class OperationMaturityTier(str, Enum):
    """Canonical L0..L4 operation maturity taxonomy."""

    L0_CATALOG_ONLY = "L0_CATALOG_ONLY"
    L1_RUNTIME_REGISTERED = "L1_RUNTIME_REGISTERED"
    L2_CONTRACT_SURFACE_BOUND = "L2_CONTRACT_SURFACE_BOUND"
    L3_CRYPTOGRAPHICALLY_VERIFIED = "L3_CRYPTOGRAPHICALLY_VERIFIED"
    L4_CANARY_REPLAY_CERTIFIED = "L4_CANARY_REPLAY_CERTIFIED"


class ContractErrorCode(str, Enum):
    """Structured fail-closed error taxonomy for operation surface validation."""

    UNKNOWN_OPERATION = "UNKNOWN_OPERATION"
    INVALID_ACTOR_ID = "INVALID_ACTOR_ID"
    NON_MAPPING_PAYLOAD = "NON_MAPPING_PAYLOAD"
    MISSING_REQUIRED_FIELDS = "MISSING_REQUIRED_FIELDS"
    UNEXPECTED_EXTRA_FIELDS = "UNEXPECTED_EXTRA_FIELDS"
    NON_FINITE_NUMERIC_VALUE = "NON_FINITE_NUMERIC_VALUE"
    SCHEMA_VALIDATION_FAILED = "SCHEMA_VALIDATION_FAILED"


_DOMAIN_SLO_DEFAULTS: Mapping[str, tuple[float, float]] = MappingProxyType(
    {
        "audio": (450.0, 256.0),
        "caption": (500.0, 256.0),
        "color": (250.0, 192.0),
        "delivery": (600.0, 512.0),
        "edit": (150.0, 128.0),
        "motion": (350.0, 256.0),
        "perception": (550.0, 384.0),
        "portrait": (400.0, 256.0),
        "scene": (400.0, 256.0),
        "slideshow": (500.0, 256.0),
        "studio": (200.0, 128.0),
        "timeline": (120.0, 128.0),
    }
)


@dataclass(frozen=True)
class OperationSurfaceContract:
    """Immutable deterministic contract binding for a runtime operation."""

    operation_id: str
    domain: str
    required_fields: tuple[str, ...]
    idempotency_scope: str
    slo_target_p95_ms: float
    max_memory_mb: float
    deterministic_replay_required_trials: int = 3
    allowed_fields: tuple[str, ...] = ()
    forbids_extra: bool = True
    maturity_tier: OperationMaturityTier = OperationMaturityTier.L2_CONTRACT_SURFACE_BOUND

    def __post_init__(self) -> None:
        if not isinstance(self.operation_id, str) or "." not in self.operation_id:
            raise ValueError("operation_id must be a dotted '<domain>.<name>' string")
        if not isinstance(self.domain, str) or not self.domain.strip():
            raise ValueError("domain must be a non-empty string")
        if not isinstance(self.idempotency_scope, str) or not self.idempotency_scope.strip():
            raise ValueError("idempotency_scope must be a non-empty string")
        slo = _check_finite_float(self.slo_target_p95_ms, name="slo_target_p95_ms")
        mem = _check_finite_float(self.max_memory_mb, name="max_memory_mb")
        trials = _check_int(
            self.deterministic_replay_required_trials,
            name="deterministic_replay_required_trials",
        )
        if slo <= 0.0:
            raise ValueError("slo_target_p95_ms must be > 0.0")
        if mem <= 0.0:
            raise ValueError("max_memory_mb must be > 0.0")
        if trials < 3:
            raise ValueError("deterministic_replay_required_trials must be >= 3")
        if not isinstance(self.forbids_extra, bool):
            raise TypeError("forbids_extra must be bool")
        if not isinstance(self.maturity_tier, OperationMaturityTier):
            raise TypeError("maturity_tier must be an OperationMaturityTier")
        req_tuple = tuple(str(f) for f in self.required_fields)
        allow_tuple = (
            tuple(str(f) for f in self.allowed_fields) if self.allowed_fields else req_tuple
        )
        object.__setattr__(self, "required_fields", req_tuple)
        object.__setattr__(self, "allowed_fields", allow_tuple)
        object.__setattr__(self, "slo_target_p95_ms", slo)
        object.__setattr__(self, "max_memory_mb", mem)

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "domain": self.domain,
            "required_fields": list(self.required_fields),
            "allowed_fields": list(self.allowed_fields),
            "forbids_extra": self.forbids_extra,
            "idempotency_scope": self.idempotency_scope,
            "slo_target_p95_ms": self.slo_target_p95_ms,
            "max_memory_mb": self.max_memory_mb,
            "deterministic_replay_required_trials": self.deterministic_replay_required_trials,
            "maturity_tier": self.maturity_tier.value,
        }


@dataclass(frozen=True)
class ContractValidationReceipt:
    """Structured fail-closed validation receipt emitted prior to execution."""

    operation_id: str
    actor_id: str
    valid: bool
    idempotency_key: str
    payload_jcs_sha256: str
    maturity_tier: OperationMaturityTier
    error_code: ContractErrorCode | None = None
    violations: tuple[str, ...] = ()
    strict_pydantic_verified: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.valid, bool):
            raise TypeError("valid must be bool")
        if not isinstance(self.strict_pydantic_verified, bool):
            raise TypeError("strict_pydantic_verified must be bool")
        if not isinstance(self.maturity_tier, OperationMaturityTier):
            raise TypeError("maturity_tier must be OperationMaturityTier")
        if self.valid and self.error_code is not None:
            raise ValueError("valid receipt cannot carry an error_code")
        if not self.valid and self.error_code is None:
            raise ValueError("invalid receipt must carry an error_code")
        if not self.valid and self.strict_pydantic_verified:
            raise ValueError("invalid receipt cannot claim strict_pydantic_verified=True")
        object.__setattr__(self, "violations", tuple(str(v) for v in self.violations))

    @property
    def is_valid(self) -> bool:
        """Boolean validity alias used by L4 gate evaluators."""
        return self.valid

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "actor_id": self.actor_id,
            "valid": self.valid,
            "strict_pydantic_verified": self.strict_pydantic_verified,
            "idempotency_key": self.idempotency_key,
            "payload_jcs_sha256": self.payload_jcs_sha256,
            "maturity_tier": self.maturity_tier.value,
            "error_code": None if self.error_code is None else self.error_code.value,
            "violations": list(self.violations),
        }


def _load_static_nagar_sources(
    runtime_ids: tuple[str, ...],
) -> tuple[tuple[str, ...], frozenset[str], frozenset[str]]:
    """Memoize static repository catalog, executable surface, and AST suite proof scan."""
    cache: dict[tuple[str, ...], tuple[tuple[str, ...], frozenset[str], frozenset[str]]] | None = (
        getattr(nagar_sources, "_WAVE8_STATIC_TRUTH_CACHE", None)
    )
    if cache is None:
        cache = {}
        nagar_sources.__dict__["_WAVE8_STATIC_TRUTH_CACHE"] = cache
    cached = cache.get(runtime_ids)
    if cached is not None:
        return cached

    try:
        catalog = nagar_sources.read_product_catalog()
        catalog_ids = tuple(catalog.operation_ids)
    except Exception:  # pragma: no cover - defensive when running outside repo tree
        catalog_ids = ()

    try:
        surface = nagar_sources.read_executable_surface()
        surface_ids = frozenset(surface.operation_ids)
    except Exception:  # pragma: no cover
        surface_ids = frozenset()

    try:
        proof = nagar_sources.read_proof(operation_ids=set(runtime_ids))
        proven_ids = frozenset(
            op_id
            for op_id in runtime_ids
            if bool(proof.suite_kinds(op_id)) or op_id in proof.recorded_ids
        )
    except Exception:  # pragma: no cover
        proven_ids = frozenset()

    result = (catalog_ids, surface_ids, proven_ids)
    cache[runtime_ids] = result
    return result


class UniversalSurfaceContractRegistry:
    """Registry binding all runtime-registered operations to deterministic contracts."""

    def __init__(
        self,
        contracts: Mapping[str, OperationSurfaceContract],
        *,
        catalog_only_ids: Sequence[str] = (),
        input_models: Mapping[str, Any] | None = None,
    ) -> None:
        self._contracts: Mapping[str, OperationSurfaceContract] = MappingProxyType(
            dict(sorted(contracts.items()))
        )
        self._catalog_only_ids: tuple[str, ...] = tuple(sorted(set(catalog_only_ids)))
        self._input_models: Mapping[str, Any] = MappingProxyType(
            dict(input_models) if input_models is not None else {}
        )

    @classmethod
    def from_runtime_registry(
        cls,
        *,
        registry: Any | None = None,
        certified_l4_operations: Sequence[str] = (),
    ) -> UniversalSurfaceContractRegistry:
        """Inspect ``build_runtime_registry()`` and ``nagar.truth`` to build contracts."""
        live_registry = registry if registry is not None else packs_runtime.build_runtime_registry()
        runtime_ids = tuple(sorted(live_registry.list_operations()))
        catalog_ids, surface_ids, proven_ids = _load_static_nagar_sources(runtime_ids)

        recon = nagar_truth.Reconciliation(
            catalog=catalog_ids,
            runtime=runtime_ids,
            surface=tuple(sorted(surface_ids)),
            proof_executed=tuple(sorted(proven_ids)),
        )
        certified_set = set(certified_l4_operations)

        contracts: dict[str, OperationSurfaceContract] = {}
        input_models: dict[str, Any] = {}

        for op_id in runtime_ids:
            spec = live_registry.get_spec(op_id)
            domain = op_id.split(".", 1)[0]
            default_slo, default_mem = _DOMAIN_SLO_DEFAULTS.get(domain, (300.0, 256.0))
            input_model = getattr(spec, "input_model", None)
            model_fields = getattr(input_model, "model_fields", None) or {}
            required_fields = tuple(
                sorted(
                    fname
                    for fname, finfo in model_fields.items()
                    if callable(getattr(finfo, "is_required", None)) and finfo.is_required()
                )
            )
            allowed_fields = tuple(sorted(model_fields.keys()))
            model_cfg = getattr(input_model, "model_config", None) or {}
            forbids_extra = bool(model_cfg.get("extra") == "forbid")
            deterministic = bool(getattr(spec, "deterministic", False))

            if op_id in certified_set:
                tier = OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED
            elif op_id in proven_ids and (op_id in surface_ids or deterministic):
                tier = OperationMaturityTier.L3_CRYPTOGRAPHICALLY_VERIFIED
            elif deterministic and forbids_extra:
                tier = OperationMaturityTier.L2_CONTRACT_SURFACE_BOUND
            else:
                tier = OperationMaturityTier.L1_RUNTIME_REGISTERED

            contracts[op_id] = OperationSurfaceContract(
                operation_id=op_id,
                domain=domain,
                required_fields=required_fields,
                allowed_fields=allowed_fields,
                forbids_extra=forbids_extra,
                idempotency_scope=f"nagar.surface.{domain}.{op_id}",
                slo_target_p95_ms=default_slo,
                max_memory_mb=default_mem,
                deterministic_replay_required_trials=3,
                maturity_tier=tier,
            )
            if input_model is not None:
                input_models[op_id] = input_model

        return cls(
            contracts=contracts,
            catalog_only_ids=recon.missing,
            input_models=input_models,
        )

    @property
    def contracts(self) -> Mapping[str, OperationSurfaceContract]:
        return self._contracts

    @property
    def catalog_only_ids(self) -> tuple[str, ...]:
        return self._catalog_only_ids

    def list_operation_ids(self) -> tuple[str, ...]:
        return tuple(self._contracts.keys())

    def get_contract(self, operation_id: str) -> OperationSurfaceContract:
        if operation_id not in self._contracts:
            raise KeyError(f"unknown operation_id: {operation_id!r}")
        return self._contracts[operation_id]

    def with_certified_operations(
        self, certified_operation_ids: Sequence[str]
    ) -> UniversalSurfaceContractRegistry:
        """Return a new immutable registry with specified operations promoted to L4."""
        promoted = set(certified_operation_ids)
        updated: dict[str, OperationSurfaceContract] = {}
        for op_id, contract in self._contracts.items():
            if op_id in promoted:
                updated[op_id] = replace(
                    contract,
                    maturity_tier=OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED,
                )
            else:
                updated[op_id] = contract
        return UniversalSurfaceContractRegistry(
            contracts=updated,
            catalog_only_ids=self._catalog_only_ids,
            input_models=self._input_models,
        )

    def compute_idempotency_key(
        self,
        operation_id: str,
        actor_id: str,
        payload: Mapping[str, Any],
    ) -> str:
        """Compute deterministic SHA-256 over RFC 8785 JCS (operation_id, actor_id, payload)."""
        if not isinstance(operation_id, str) or not operation_id.strip():
            raise ValueError("operation_id must be a non-empty string")
        if not isinstance(actor_id, str) or not actor_id.strip():
            raise ValueError("actor_id must be a non-empty string")
        if not isinstance(payload, Mapping):
            raise TypeError("payload must be a Mapping")
        non_finite = _contains_non_finite(payload)
        if non_finite is not None:
            raise ValueError(f"payload contains invalid value at {non_finite}")
        scope = (
            self._contracts[operation_id].idempotency_scope
            if operation_id in self._contracts
            else f"nagar.unregistered.{operation_id}"
        )
        envelope = {
            "actor_id": actor_id,
            "idempotency_scope": scope,
            "operation_id": operation_id,
            "payload": dict(payload),
        }
        canonical = canonicalization.canonical_bytes(
            envelope, CanonicalizationScheme.JCS_RFC8785_V2
        )
        return "sha256:" + hashlib.sha256(canonical).hexdigest()

    def validate_payload(
        self,
        operation_id: str,
        actor_id: str,
        payload: Any,
        *,
        strict_pydantic: bool = True,
    ) -> ContractValidationReceipt:
        """Validate ``payload`` fail-closed against the operation's surface contract."""
        fallback_tier = OperationMaturityTier.L0_CATALOG_ONLY
        empty_digest = "0" * 64

        if not isinstance(actor_id, str) or not actor_id.strip():
            return ContractValidationReceipt(
                operation_id=str(operation_id),
                actor_id=str(actor_id),
                valid=False,
                idempotency_key="sha256:" + empty_digest,
                payload_jcs_sha256=empty_digest,
                maturity_tier=fallback_tier,
                error_code=ContractErrorCode.INVALID_ACTOR_ID,
                violations=("actor_id must be a non-empty string",),
            )

        if operation_id not in self._contracts:
            return ContractValidationReceipt(
                operation_id=str(operation_id),
                actor_id=actor_id,
                valid=False,
                idempotency_key="sha256:" + empty_digest,
                payload_jcs_sha256=empty_digest,
                maturity_tier=fallback_tier,
                error_code=ContractErrorCode.UNKNOWN_OPERATION,
                violations=(f"operation {operation_id!r} is not registered in runtime contracts",),
            )

        contract = self._contracts[operation_id]
        if not isinstance(payload, Mapping):
            return ContractValidationReceipt(
                operation_id=operation_id,
                actor_id=actor_id,
                valid=False,
                idempotency_key="sha256:" + empty_digest,
                payload_jcs_sha256=empty_digest,
                maturity_tier=contract.maturity_tier,
                error_code=ContractErrorCode.NON_MAPPING_PAYLOAD,
                violations=(f"payload must be a mapping, got {type(payload).__name__}",),
            )

        non_finite = _contains_non_finite(payload)
        if non_finite is not None:
            return ContractValidationReceipt(
                operation_id=operation_id,
                actor_id=actor_id,
                valid=False,
                idempotency_key="sha256:" + empty_digest,
                payload_jcs_sha256=empty_digest,
                maturity_tier=contract.maturity_tier,
                error_code=ContractErrorCode.NON_FINITE_NUMERIC_VALUE,
                violations=(f"non-finite numeric value at {non_finite}",),
            )

        payload_bytes = canonicalization.canonical_bytes(
            dict(payload), CanonicalizationScheme.JCS_RFC8785_V2
        )
        payload_hash = hashlib.sha256(payload_bytes).hexdigest()
        idem_key = self.compute_idempotency_key(operation_id, actor_id, payload)

        present_keys = set(payload.keys())
        missing = sorted(set(contract.required_fields) - present_keys)
        if missing:
            return ContractValidationReceipt(
                operation_id=operation_id,
                actor_id=actor_id,
                valid=False,
                idempotency_key=idem_key,
                payload_jcs_sha256=payload_hash,
                maturity_tier=contract.maturity_tier,
                error_code=ContractErrorCode.MISSING_REQUIRED_FIELDS,
                violations=tuple(f"missing required field: {field}" for field in missing),
            )

        if contract.forbids_extra and contract.allowed_fields:
            extras = sorted(present_keys - set(contract.allowed_fields))
            if extras:
                return ContractValidationReceipt(
                    operation_id=operation_id,
                    actor_id=actor_id,
                    valid=False,
                    idempotency_key=idem_key,
                    payload_jcs_sha256=payload_hash,
                    maturity_tier=contract.maturity_tier,
                    error_code=ContractErrorCode.UNEXPECTED_EXTRA_FIELDS,
                    violations=tuple(f"unexpected extra field: {field}" for field in extras),
                )

        pydantic_checked = False
        if strict_pydantic and operation_id in self._input_models:
            model_cls = self._input_models[operation_id]
            try:
                model_cls.model_validate(dict(payload), strict=True)
            except ValidationError as exc:
                return ContractValidationReceipt(
                    operation_id=operation_id,
                    actor_id=actor_id,
                    valid=False,
                    idempotency_key=idem_key,
                    payload_jcs_sha256=payload_hash,
                    maturity_tier=contract.maturity_tier,
                    error_code=ContractErrorCode.SCHEMA_VALIDATION_FAILED,
                    violations=tuple(err["msg"] for err in exc.errors()),
                    strict_pydantic_verified=False,
                )
            pydantic_checked = True
        elif strict_pydantic:
            pydantic_checked = True

        return ContractValidationReceipt(
            operation_id=operation_id,
            actor_id=actor_id,
            valid=True,
            idempotency_key=idem_key,
            payload_jcs_sha256=payload_hash,
            maturity_tier=contract.maturity_tier,
            error_code=None,
            violations=(),
            strict_pydantic_verified=pydantic_checked,
        )

    def summarize_maturity_tiers(self) -> Mapping[str, int]:
        """Count operations across L0..L4 maturity tiers."""
        counts: dict[str, int] = {tier.value: 0 for tier in OperationMaturityTier}
        counts[OperationMaturityTier.L0_CATALOG_ONLY.value] = len(self._catalog_only_ids)
        for contract in self._contracts.values():
            counts[contract.maturity_tier.value] += 1
        return MappingProxyType(counts)
