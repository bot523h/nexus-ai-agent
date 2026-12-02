"""Wave 8 — Property & Live Registry Tests for UniversalOperationSurfaceContract."""

from __future__ import annotations

import pytest

from nexus_ai_agent.verification.l4_canary_and_replay.universal_operation_surface_contract import (
    ContractErrorCode,
    ContractValidationReceipt,
    OperationMaturityTier,
    OperationSurfaceContract,
    UniversalSurfaceContractRegistry,
    build_runtime_registry,
)


def test_live_runtime_registry_binding_covers_91_operations() -> None:
    live = build_runtime_registry()
    assert len(live.list_operations()) >= 94

    registry = UniversalSurfaceContractRegistry.from_runtime_registry(
        registry=live,
        certified_l4_operations=["color.adjust_exposure"],
    )
    assert len(registry.contracts) >= 94
    assert len(registry.list_operation_ids()) >= 94
    summary = registry.summarize_maturity_tiers()
    assert summary[OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED.value] == 1
    assert sum(summary.values()) == len(registry.contracts) + len(registry.catalog_only_ids)

    contract = registry.get_contract("color.adjust_exposure")
    assert contract.maturity_tier == OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED
    assert contract.to_dict()["operation_id"] == "color.adjust_exposure"

    # Verify all 3 newly runtime-registered NOW-wave colour operations carry full L3 contracts
    for color_op in ("color.white_balance", "color.hdr_tonemap", "color.deband_denoise"):
        c_now = registry.get_contract(color_op)
        assert c_now.forbids_extra is True
        assert "clip_asset_id" in c_now.required_fields
        assert c_now.maturity_tier == OperationMaturityTier.L3_CRYPTOGRAPHICALLY_VERIFIED

    with pytest.raises(KeyError):
        registry.get_contract("missing.Op")


def test_idempotency_key_jcs_invariance_and_validation() -> None:
    registry = UniversalSurfaceContractRegistry.from_runtime_registry()
    k1 = registry.compute_idempotency_key(
        "color.white_balance",
        "actor-alpha",
        {"b": [1, 2], "a": {"z": "ok", "x": 10}},
    )
    k2 = registry.compute_idempotency_key(
        "color.white_balance",
        "actor-alpha",
        {"a": {"x": 10, "z": "ok"}, "b": [1, 2]},
    )
    k3 = registry.compute_idempotency_key(
        "color.white_balance",
        "actor-beta",
        {"a": {"x": 10, "z": "ok"}, "b": [1, 2]},
    )
    assert k1 == k2
    assert k1.startswith("sha256:")
    assert k1 != k3
    k_other_op = registry.compute_idempotency_key(
        "media.play",
        "actor-alpha",
        {"a": {"x": 10, "z": "ok"}, "b": [1, 2]},
    )
    assert k1 != k_other_op

    # Unregistered op uses deterministic fallback scope
    k_unreg = registry.compute_idempotency_key("unreg.Op", "actor-alpha", {"k": 1})
    assert k_unreg.startswith("sha256:")

    with pytest.raises(ValueError, match="operation_id"):
        registry.compute_idempotency_key("", "actor-alpha", {})
    with pytest.raises(ValueError, match="actor_id"):
        registry.compute_idempotency_key("op.x", "  ", {})
    with pytest.raises(TypeError, match="Mapping"):
        registry.compute_idempotency_key("op.x", "actor-alpha", [1, 2])  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="invalid value"):
        registry.compute_idempotency_key("op.x", "actor-alpha", {"bad": float("inf")})


def test_validate_payload_fail_closed_error_codes_and_l4_promotion() -> None:
    registry = UniversalSurfaceContractRegistry.from_runtime_registry()

    # Valid invocation on media.play (no required fields)
    ok_receipt = registry.validate_payload("media.play", "certifier-1", {})
    assert ok_receipt.valid is True
    assert ok_receipt.error_code is None
    assert ok_receipt.idempotency_key.startswith("sha256:")
    assert len(ok_receipt.payload_jcs_sha256) == 64

    # Empty actor -> INVALID_ACTOR_ID
    bad_actor = registry.validate_payload("media.play", "", {})
    assert bad_actor.valid is False
    assert bad_actor.error_code == ContractErrorCode.INVALID_ACTOR_ID

    # Unknown operation -> UNKNOWN_OPERATION
    unknown = registry.validate_payload("nonexistent.Operation", "certifier-1", {})
    assert unknown.valid is False
    assert unknown.error_code == ContractErrorCode.UNKNOWN_OPERATION

    # Non-mapping payload -> NON_MAPPING_PAYLOAD
    not_map = registry.validate_payload("media.play", "certifier-1", ["bad"])
    assert not_map.valid is False
    assert not_map.error_code == ContractErrorCode.NON_MAPPING_PAYLOAD

    # Non-finite float -> NON_FINITE_NUMERIC_VALUE
    nan_receipt = registry.validate_payload(
        "media.play", "certifier-1", {"nested": [1.0, float("nan")]}
    )
    assert nan_receipt.valid is False
    assert nan_receipt.error_code == ContractErrorCode.NON_FINITE_NUMERIC_VALUE

    # Missing required field -> MISSING_REQUIRED_FIELDS (timeline.mark requires 'at' & 'label')
    missing_req = registry.validate_payload("timeline.mark", "certifier-1", {})
    assert missing_req.valid is False
    assert missing_req.error_code == ContractErrorCode.MISSING_REQUIRED_FIELDS

    # Extra field -> UNEXPECTED_EXTRA_FIELDS
    extra_field = registry.validate_payload("media.play", "certifier-1", {"unexpected_field": 123})
    assert extra_field.valid is False
    assert extra_field.error_code == ContractErrorCode.UNEXPECTED_EXTRA_FIELDS

    # Strict Pydantic validation -> SCHEMA_VALIDATION_FAILED
    strict_bad = registry.validate_payload(
        "media.play",
        "certifier-1",
        {"start": 12345},
        strict_pydantic=True,
    )
    assert strict_bad.valid is False
    assert strict_bad.error_code == ContractErrorCode.SCHEMA_VALIDATION_FAILED
    assert strict_bad.to_dict()["valid"] is False

    strict_ok = registry.validate_payload(
        "media.play",
        "certifier-1",
        {},
        strict_pydantic=True,
    )
    assert strict_ok.valid is True

    # Promote via with_certified_operations returns a new immutable registry
    promoted = registry.with_certified_operations(["media.play"])
    assert (
        promoted.contracts["media.play"].maturity_tier
        == OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED
    )
    assert (
        registry.contracts["media.play"].maturity_tier
        != OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED
    )


def test_operation_surface_contract_and_receipt_invariants() -> None:
    c = OperationSurfaceContract(
        operation_id="custom.Op",
        domain="custom",
        required_fields=("input_id",),
        idempotency_scope="nagar.custom.Op",
        slo_target_p95_ms=120.0,
        max_memory_mb=256.0,
    )
    assert c.allowed_fields == ("input_id",)

    with pytest.raises(ValueError, match="dotted"):
        OperationSurfaceContract(
            operation_id="undotted",
            domain="custom",
            required_fields=(),
            idempotency_scope="s",
            slo_target_p95_ms=10.0,
            max_memory_mb=64.0,
        )
    with pytest.raises(ValueError, match="slo_target_p95_ms"):
        OperationSurfaceContract(
            operation_id="custom.Op",
            domain="custom",
            required_fields=(),
            idempotency_scope="s",
            slo_target_p95_ms=-1.0,
            max_memory_mb=64.0,
        )
    with pytest.raises(ValueError, match="deterministic_replay_required_trials"):
        OperationSurfaceContract(
            operation_id="custom.Op",
            domain="custom",
            required_fields=(),
            idempotency_scope="s",
            slo_target_p95_ms=10.0,
            max_memory_mb=64.0,
            deterministic_replay_required_trials=2,
        )
    with pytest.raises(ValueError, match="error_code"):
        ContractValidationReceipt(
            operation_id="custom.Op",
            actor_id="a",
            valid=True,
            idempotency_key="sha256:" + "0" * 64,
            payload_jcs_sha256="0" * 64,
            maturity_tier=OperationMaturityTier.L1_RUNTIME_REGISTERED,
            error_code=ContractErrorCode.UNKNOWN_OPERATION,
        )
    with pytest.raises(ValueError, match="error_code"):
        ContractValidationReceipt(
            operation_id="custom.Op",
            actor_id="a",
            valid=False,
            idempotency_key="sha256:" + "0" * 64,
            payload_jcs_sha256="0" * 64,
            maturity_tier=OperationMaturityTier.L1_RUNTIME_REGISTERED,
            error_code=None,
        )
    with pytest.raises(TypeError):
        ContractValidationReceipt(
            operation_id="custom.Op",
            actor_id="a",
            valid="yes",  # type: ignore[arg-type]
            idempotency_key="sha256:" + "0" * 64,
            payload_jcs_sha256="0" * 64,
            maturity_tier=OperationMaturityTier.L1_RUNTIME_REGISTERED,
        )
    with pytest.raises(TypeError):
        ContractValidationReceipt(
            operation_id="custom.Op",
            actor_id="a",
            valid=True,
            idempotency_key="sha256:" + "0" * 64,
            payload_jcs_sha256="0" * 64,
            maturity_tier="BAD",  # type: ignore[arg-type]
        )

    for bad_contract_kw in (
        {"domain": ""},
        {"idempotency_scope": ""},
        {"max_memory_mb": 0.0},
        {"forbids_extra": "yes"},
        {"maturity_tier": "BAD"},
        {"slo_target_p95_ms": float("nan")},
        {"slo_target_p95_ms": True},
        {"deterministic_replay_required_trials": True},
    ):
        ckw = {
            "operation_id": "custom.Op",
            "domain": "custom",
            "required_fields": (),
            "idempotency_scope": "s",
            "slo_target_p95_ms": 10.0,
            "max_memory_mb": 64.0,
        }
        ckw.update(bad_contract_kw)
        with pytest.raises((TypeError, ValueError)):
            OperationSurfaceContract(**ckw)  # type: ignore[arg-type]

    # Non-string key in payload triggers _contains_non_finite branch
    reg = UniversalSurfaceContractRegistry({"custom.Op": c})
    bad_key_rec = reg.validate_payload("custom.Op", "actor-1", {123: "v"})
    assert bad_key_rec.valid is False
    assert bad_key_rec.is_valid is False
    assert bad_key_rec.error_code == ContractErrorCode.NON_FINITE_NUMERIC_VALUE

    # Huge int 10**400 does not overflow float(value) inside _contains_non_finite /
    # OperationSurfaceContract
    with pytest.raises((TypeError, ValueError)):
        OperationSurfaceContract(
            operation_id="custom.Op",
            domain="custom",
            required_fields=(),
            idempotency_scope="s",
            slo_target_p95_ms=10**400,  # type: ignore[arg-type]
            max_memory_mb=64.0,
        )
    overflow_rec = reg.validate_payload("custom.Op", "actor-1", {"huge": 10**400})
    assert overflow_rec.valid is False
    assert overflow_rec.error_code == ContractErrorCode.NON_FINITE_NUMERIC_VALUE

    # Strict Pydantic model validation (Wave 2.1): catches wrong field types / range bounds
    live_reg = UniversalSurfaceContractRegistry.from_runtime_registry()
    bad_pydantic = live_reg.validate_payload(
        "color.white_balance",
        "actor-1",
        {"clip_asset_id": "asset-wb", "source_cct_kelvin": "not-a-float"},
        strict_pydantic=True,
    )
    assert bad_pydantic.valid is False
    assert bad_pydantic.error_code == ContractErrorCode.SCHEMA_VALIDATION_FAILED
    assert bad_pydantic.strict_pydantic_verified is False

    good_pydantic = live_reg.validate_payload(
        "color.white_balance",
        "actor-1",
        {"clip_asset_id": "asset-wb", "source_cct_kelvin": 5600.0},
        strict_pydantic=True,
    )
    assert good_pydantic.valid is True
    assert good_pydantic.is_valid is True
    assert good_pydantic.strict_pydantic_verified is True
