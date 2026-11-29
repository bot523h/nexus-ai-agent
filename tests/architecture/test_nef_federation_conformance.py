"""Conformance guard for the NAGAR Engine Federation (NEF).

The federation is the one place a new capability is supposed to become reachable
without a channel adapter, so this guard asserts the structural promises rather
than any single behaviour:

* every shipped engine satisfies the :class:`EngineContract` protocol, publishes
  a determinism tier, a bounded resource profile and a versioned ABI;
* the ``VERIFIED_ARTIFACT`` construction lock holds — no engine adapter can mint
  one, only :meth:`IndependentMasterVerifier.promote_to_verified_artifact`;
* every operation the two golden pipelines use is served by a registered engine;
* the federation never imports a channel adapter (``bot``/``telegram``) and never
  reaches around the versioned provenance surface to ``provenance.jcs``;
* the package re-exports exactly what ``__all__`` promises.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from nexus_ai_agent.creative import federation
from nexus_ai_agent.creative.federation import (
    ENGINE_ABI_VERSION,
    EngineContract,
    EngineExecutionResult,
    EngineFamily,
    EngineManifest,
    EngineOutputClass,
    EngineResourceProfile,
    ExecutionStatus,
    VerificationEpistemicState,
    VerifiedArtifactBundle,
    build_engine_fleet,
    default_registry,
)
from nexus_ai_agent.creative.federation.adapters import (
    OP_AUDIO_MASTER,
    OP_CONTINUITY_CHECK,
    OP_ENVIRONMENT_RENDER,
    OP_GOVERNANCE_SEAL,
    OP_IDENTITY_LOCK,
    OP_PACK_CAPTION,
    OP_PACK_DELIVERY,
    OP_PACK_EDIT,
    OP_PASS_COMPILE,
    OP_PHYSICS_AUDIT,
    OP_SHOT_PLAN,
)

FEDERATION_DIR = Path(federation.__file__).parent
PIPELINE_OPERATIONS = (
    OP_PACK_EDIT,
    OP_PACK_CAPTION,
    OP_AUDIO_MASTER,
    OP_CONTINUITY_CHECK,
    OP_PACK_DELIVERY,
    OP_SHOT_PLAN,
    OP_PASS_COMPILE,
    OP_ENVIRONMENT_RENDER,
    OP_IDENTITY_LOCK,
    OP_PHYSICS_AUDIT,
    OP_GOVERNANCE_SEAL,
)


def test_every_engine_satisfies_the_contract() -> None:
    fleet = build_engine_fleet()
    assert fleet, "the federation ships an empty fleet"
    for adapter in fleet:
        assert isinstance(adapter, EngineContract), adapter
        manifest = adapter.manifest
        assert isinstance(manifest, EngineManifest)
        assert manifest.engine_id.startswith("nagar."), manifest.engine_id
        assert manifest.engine_version.count(".") == 2
        assert manifest.abi_version == ENGINE_ABI_VERSION
        assert isinstance(manifest.family, EngineFamily)
        assert manifest.supported_operations
        assert manifest.determinism.__class__.__name__ == "DeterminismTier"
        profile = manifest.resource_profile
        assert isinstance(profile, EngineResourceProfile)
        assert profile.cpu_cores >= 1
        assert profile.ram_mb >= 0
        assert profile.vram_mb >= 0
        assert profile.estimated_latency_ms >= 0.0
        assert 0.0 <= profile.base_failure_risk <= 1.0
        assert 0.0 <= profile.quality_mean <= 1.0
        assert profile.quality_std >= 0.0
        assert adapter.execute.__func__ is not None  # type: ignore[attr-defined]


def test_engine_ids_and_operations_are_unique() -> None:
    fleet = build_engine_fleet()
    engine_ids = [adapter.manifest.engine_id for adapter in fleet]
    assert len(engine_ids) == len(set(engine_ids))
    operations: dict[str, list[str]] = {}
    for adapter in fleet:
        for operation in adapter.manifest.supported_operations:
            operations.setdefault(operation, []).append(adapter.manifest.engine_id)
    assert set(PIPELINE_OPERATIONS) <= set(operations), sorted(
        set(PIPELINE_OPERATIONS) - set(operations)
    )
    for operation in PIPELINE_OPERATIONS:
        assert len(operations[operation]) == 1, (operation, operations[operation])


def test_a_registered_engine_serves_every_pipeline_operation() -> None:
    registry = default_registry()
    for operation in PIPELINE_OPERATIONS:
        manifests = registry.engines_for_operation(operation)
        assert len(manifests) == 1, (operation, [m.engine_id for m in manifests])
        assert registry.get(manifests[0].engine_id).manifest.engine_id == manifests[0].engine_id


def test_verified_artifact_construction_is_locked() -> None:
    with pytest.raises(ValueError, match="may never emit VERIFIED_ARTIFACT"):
        EngineExecutionResult(
            execution_id="x",
            engine_id="nagar.pack.edit.v1",
            engine_version="1.0.0",
            output_class=EngineOutputClass.VERIFIED_ARTIFACT,
            status=ExecutionStatus.SUCCEEDED,
            execution_key="sha256:k",
            fencing_epoch=1,
            candidate_artifact_path="/tmp/x.json",
            candidate_artifact_digest="sha256:d",
            candidate_size_bytes=1,
            evidence_payload={},
            evidence_digest="sha256:e",
            epistemic_verdict=VerificationEpistemicState.PASS,
        )
    with pytest.raises(ValueError, match="only be sealed on a PASS verdict"):
        VerifiedArtifactBundle(
            artifact_path="/tmp/x.json",
            artifact_digest="sha256:d",
            artifact_size_bytes=1,
            verdict=VerificationEpistemicState.PARTIAL,
            passport=object(),  # type: ignore[arg-type]
            execution_id="x",
            engine_id="nagar.pack.edit.v1",
        )


def test_no_engine_module_can_mint_a_verified_artifact() -> None:
    """AST proof: no engine module builds a result or bundle claiming VERIFIED."""

    offenders: list[str] = []
    for path in sorted(FEDERATION_DIR.glob("*.py")):
        if path.name in {"master_verifier.py", "__init__.py", "contracts.py"}:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for call in ast.walk(tree):
            if not isinstance(call, ast.Call):
                continue
            name = getattr(call.func, "id", None) or getattr(call.func, "attr", None)
            if name == "VerifiedArtifactBundle":
                offenders.append(f"{path.name}:{call.lineno}:VerifiedArtifactBundle")
            for keyword in call.keywords:
                if (
                    keyword.arg == "output_class"
                    and isinstance(keyword.value, ast.Attribute)
                    and keyword.value.attr == "VERIFIED_ARTIFACT"
                ):
                    offenders.append(f"{path.name}:{call.lineno}:output_class=VERIFIED_ARTIFACT")
    assert not offenders, offenders


def test_federation_never_imports_a_channel_adapter() -> None:
    offenders: list[str] = []
    for path in sorted(FEDERATION_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            module = None
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
            elif isinstance(node, ast.Import):
                module = ",".join(alias.name for alias in node.names)
            if module and ("nexus_ai_agent.bot" in module or "telegram" in module):
                offenders.append(f"{path.name}:{module}")
    assert not offenders, offenders


def test_federation_uses_the_versioned_provenance_surface() -> None:
    offenders: list[str] = []
    for path in sorted(FEDERATION_DIR.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module.endswith("provenance.jcs") or node.module == "rfc8785":
                    offenders.append(f"{path.name}:{node.module}")
    assert not offenders, offenders


def test_public_surface_matches_dunder_all() -> None:
    assert set(federation.__all__) == {
        name for name in federation.__all__ if hasattr(federation, name)
    }
    assert len(federation.__all__) == len(set(federation.__all__))
    for required in (
        "EngineContract",
        "NagarEngineFederationRegistry",
        "compile_creative_ir_to_dag",
        "IndependentMasterVerifier",
        "DurableFederationExecutionLedger",
        "run_golden_media_pipeline_v1",
        "run_cinematic_production_pipeline_v2",
        "VerifiedArtifactBundle",
    ):
        assert required in federation.__all__, required


def test_every_federation_module_documents_itself() -> None:
    for path in sorted(FEDERATION_DIR.glob("*.py")):
        module = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        assert ast.get_docstring(module), f"{path.name} has no module docstring"
