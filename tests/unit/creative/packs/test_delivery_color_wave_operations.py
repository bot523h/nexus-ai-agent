"""The NOW-wave ``color.*`` operations as registered ``nexus.color.delivery`` capabilities.

``creative/packs/color_now_wave.py`` measures real PNG bytes, but until this wave
nothing registered its three catalogue rows, so ``color.white_balance``,
``color.hdr_tonemap`` and ``color.deband_denoise`` stayed ``L0`` (design-only) with
no capability, no typed contract and no permission level. These tests pin the
registration, the typed contract and the deterministic derived-asset record.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Literal

import pytest
from pydantic import BaseModel, ValidationError

from nexus_ai_agent.creative.packs.delivery.models import (
    DELIVERY_PACKAGE_ID,
    DebandDenoiseInput,
    HdrTonemapInput,
    WhiteBalanceInput,
)
from nexus_ai_agent.creative.packs.delivery.operations import (
    _deband_denoise,
    _hdr_tonemap,
    _white_balance,
    register_delivery_operations,
)
from nexus_ai_agent.creative.packs.runtime import build_runtime_registry
from nexus_ai_agent.creative.studio.capabilities import (
    CapabilityRegistry,
    OperationContext,
    OperationOutcome,
)
from nexus_ai_agent.creative.studio.models import (
    AssetRecord,
    CommandValidationError,
    PermissionLevel,
    Project,
    Timeline,
    TypedCommand,
    new_project,
)

COLOR_WAVE_OPERATIONS = ("color.white_balance", "color.hdr_tonemap", "color.deband_denoise")

MediaKind = Literal["video", "audio", "image", "caption"]
Handler = Callable[[Project, OperationContext], "OperationOutcome"]
ContractModel = type[BaseModel]

MANIFEST_PATH = (
    Path(__file__).resolve().parents[4]
    / "src/nexus_ai_agent/creative/packs/delivery/pack.manifest.json"
)


def _project(*assets: AssetRecord) -> Project:
    timeline = Timeline(timeline_id="tl_color_wave", duration_us=4_000_000)
    project = new_project("p_color_wave", "Colour Wave", timeline)
    return project.model_copy(update={"assets": list(assets)})


def _clip(asset_id: str = "frame_01", media_kind: MediaKind = "image") -> AssetRecord:
    return AssetRecord(
        asset_id=asset_id,
        media_kind=media_kind,
        content_sha256="sha256:" + "a" * 64,
        duration_us=0,
    )


def _context(
    payload: dict[str, object], operation: str = "color.white_balance"
) -> OperationContext:
    return OperationContext(
        command=TypedCommand(command_id="cmd_color_wave", operation=operation),
        input_data=dict(payload),
        history=(),
    )


def test_the_three_wave_operations_are_in_the_runtime_registry() -> None:
    registry = build_runtime_registry()
    for operation_id in COLOR_WAVE_OPERATIONS:
        spec = registry.get_spec(operation_id)
        assert spec.deterministic is True, operation_id
        assert spec.permission_level is PermissionLevel.REVERSIBLE, operation_id
        assert spec.required_packs == (DELIVERY_PACKAGE_ID,), operation_id
        assert spec.input_model.model_config.get("extra") == "forbid", operation_id
        # A named handler, never a lambda: the truth engine's L1 rule.
        assert not spec.handler.__name__.startswith("<lambda>"), operation_id


def test_the_pack_manifest_declares_them() -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    for operation_id in COLOR_WAVE_OPERATIONS:
        assert operation_id in manifest["capabilities"], operation_id


def test_the_registry_refuses_a_second_registration() -> None:
    """Composition is not discovery: a duplicate id is a loud failure, not a silent overwrite."""
    registry = CapabilityRegistry()
    register_delivery_operations(registry)
    assert set(COLOR_WAVE_OPERATIONS).issubset(set(registry.list_operations()))
    with pytest.raises(ValueError, match="duplicate operation"):
        register_delivery_operations(registry)


@pytest.mark.parametrize(
    ("handler", "payload", "operation_id", "suffix"),
    [
        (
            _white_balance,
            {"clip_asset_id": "frame_01", "source_cct_kelvin": 4500.0},
            "color.white_balance",
            "white_balance",
        ),
        (_hdr_tonemap, {"clip_asset_id": "frame_01"}, "color.hdr_tonemap", "hdr_tonemap"),
        (
            _deband_denoise,
            {"clip_asset_id": "frame_01"},
            "color.deband_denoise",
            "deband_denoise",
        ),
    ],
)
def test_handlers_derive_a_deterministic_child_asset(
    handler: Handler,
    payload: dict[str, object],
    operation_id: str,
    suffix: str,
) -> None:
    project = _project(_clip())

    first = handler(project, _context(payload, operation_id))
    second = handler(project, _context(payload, operation_id))

    record = first.project.assets[-1]
    assert record.asset_id == f"frame_01_{suffix}"
    assert record.media_kind == "image"
    assert record.parent_asset_ids == ("frame_01",)
    assert record.content_sha256 == second.project.assets[-1].content_sha256
    assert first.output["content_sha256"] == record.content_sha256
    assert record.provenance["source_asset_id"] == "frame_01"
    assert record.provenance["processor"] == f"nagar.color.{suffix}.v1"
    # Every measured parameter is recorded, and the payload echoes the same values.
    assert first.output["parameters"]
    for name, value in first.output["parameters"].items():
        assert record.provenance[name] == value


def test_parameters_change_the_derived_digest() -> None:
    project = _project(_clip())
    low = _white_balance(
        project,
        _context({"clip_asset_id": "frame_01", "source_cct_kelvin": 3000.0}, "color.white_balance"),
    )
    high = _white_balance(
        project,
        _context({"clip_asset_id": "frame_01", "source_cct_kelvin": 9000.0}, "color.white_balance"),
    )
    assert low.output["content_sha256"] != high.output["content_sha256"]


def test_unknown_clip_is_a_typed_refusal() -> None:
    project = _project(_clip())
    with pytest.raises(CommandValidationError, match="unknown clip asset"):
        _hdr_tonemap(project, _context({"clip_asset_id": "missing"}, "color.hdr_tonemap"))


def test_audio_asset_is_a_typed_refusal() -> None:
    project = _project(_clip("voice_01", media_kind="audio"))
    with pytest.raises(CommandValidationError, match="requires an image or video asset"):
        _deband_denoise(project, _context({"clip_asset_id": "voice_01"}, "color.deband_denoise"))


def test_output_asset_id_is_honoured() -> None:
    project = _project(_clip())
    outcome = _deband_denoise(
        project,
        _context(
            {"clip_asset_id": "frame_01", "output_asset_id": "frame_01_clean"},
            "color.deband_denoise",
        ),
    )
    assert outcome.project.assets[-1].asset_id == "frame_01_clean"


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (WhiteBalanceInput, {"clip_asset_id": "frame_01", "source_cct_kelvin": 1000.0}),
        (HdrTonemapInput, {"clip_asset_id": "frame_01", "target_sdr_nits": 500.0}),
        (DebandDenoiseInput, {"clip_asset_id": "frame_01", "range_sigma": 0.9}),
    ],
)
def test_contract_bounds_mirror_the_executor_guards(
    model: ContractModel, payload: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(payload)


def test_contract_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        WhiteBalanceInput.model_validate(
            {"clip_asset_id": "frame_01", "source_cct_kelvin": 5000.0, "nonsense": 1}
        )
