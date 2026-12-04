"""NAGAR Engine Federation (NEF) integration bridge for the marketplace.

The PUBG-style appearance marketplace exercises two engines from the NAGAR
Engine Federation (PR #373):

* **MORPHEUS identity** (``nagar.morpheus.identity.v1``, operation
  ``nef.visual.identity_lock``) — the multi-physics appearance synthesis lane:
  Procrustes-locked landmarks, bone and albedo locks for the rendered crowd
  rigs the marketplace dresses;
* **PROMETHEUS governance** (``nagar.prometheus.governance.v1``, operation
  ``nef.verify.governance_seal``) — the counterfactual sealing lane: PSNR
  admission, RFC 6962 Merkle sealing and quarantine of sub-threshold
  artifacts for the sealed studio media the marketplace hands off.

This module exposes the federated verification check mounted on the live
Studio API. It builds the *real* NEF fleet, registers both lane engines in a
fresh registry and proves — deterministically, without executing an engine —
that each lane is ABI-compatible, discoverable through the federation index
and pre-flightable under the marketplace's resource budget. A ``PASS`` means
"the federation admits this deployment for both lanes"; it never manufactures
engine output, and it reads nothing from the network.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from nexus_ai_agent.api.auth_first_route import AuthFirstRoute
from nexus_ai_agent.api.studio_session import require_studio_caller
from nexus_ai_agent.creative.federation import (
    ENGINE_ABI_VERSION,
    NEF_DOMAIN_PREFIX,
    ColorimetricProfile,
    EngineExecutionRequest,
    EngineOutputClass,
    NagarEngineFederationRegistry,
    RationalMediaTimebase,
    build_engine_fleet,
    canonical_digest,
    jsonable_value,
)

NEF_BRIDGE_SCHEMA = "nexus.playground_marketplace.nef_bridge.v1"
MORPHEUS_ENGINE_ID = "nagar.morpheus.identity.v1"
PROMETHEUS_ENGINE_ID = "nagar.prometheus.governance.v1"
#: The marketplace's two dependency lanes, in dependency order.
MARKETPLACE_FEDERATED_LANES = (MORPHEUS_ENGINE_ID, PROMETHEUS_ENGINE_ID)

#: Generous but honest host budget: the synthesis lane is the hungrier one.
_PROBE_HARDWARE: dict[str, object] = {
    "ram_mb": 16384,
    "vram_mb": 8192,
    "gpu_available": True,
    "allow_network_egress": False,
}


def _probe_request(operation_id: str, engine_id: str) -> EngineExecutionRequest:
    """A minimal, side-effect-free probe order for the preflight gate.

    The preflight gate reads only the request envelope, the hardware mapping
    and the injected kernel set — it never touches the filesystem, the
    network or an engine — so the probe paths are deliberately not sandboxes.
    """
    parameters = {"probe": "playground-marketplace-nef-bridge", "engine_id": engine_id}
    return EngineExecutionRequest(
        execution_id=f"probe-{engine_id}",
        project_id="playground-marketplace",
        tenant_id="nagar-studio",
        base_revision_id="rev-marketplace-bridge",
        operation_id=operation_id,
        output_class=EngineOutputClass.EXECUTION,
        input_asset_paths=(),
        input_asset_digests=(),
        authorized_asset_root="/",
        staging_output_dir="/tmp",
        parameters=parameters,
        parameters_digest=canonical_digest(jsonable_value(parameters)),
        timebase=RationalMediaTimebase(frame_rate_num=24),
        color_profile=ColorimetricProfile(),
        idempotency_key=f"probe-{operation_id}",
        fencing_epoch=0,
        deadline_ms=10_000,
        seed=0,
    )


def federated_marketplace_check() -> dict[str, Any]:
    """Prove both marketplace lanes are admitted by the NEF on this host.

    Deterministic by construction: no clock, no randomness, no I/O — the
    response carries the SHA-256 of its own canonical body for tamper
    evidence, and identical hosts answer byte-identically.
    """
    fleet = build_engine_fleet()
    by_id = {adapter.manifest.engine_id: adapter for adapter in fleet}
    registry = NagarEngineFederationRegistry()

    lanes: list[dict[str, Any]] = []
    admitted = True
    for engine_id in MARKETPLACE_FEDERATED_LANES:
        lane: dict[str, Any] = {"engine_id": engine_id}
        adapter = by_id.get(engine_id)
        if adapter is None:
            lane.update(
                present=False,
                discoverable=False,
                preflight="blocked",
                epistemic_state="blocked",
                preflight_reason="engine_missing_from_fleet",
            )
            admitted = False
            lanes.append(lane)
            continue
        registry.register(adapter)
        manifest = adapter.manifest
        operation_id = manifest.supported_operations[0]
        discoverable = any(
            manifest.engine_id == other.engine_id
            for other in registry.engines_for_operation(operation_id)
        )
        report = registry.preflight_engine(
            engine_id,
            _probe_request(operation_id, engine_id),
            dict(_PROBE_HARDWARE),
            manifest.required_kernels,
        )
        ready = report.ready and discoverable
        admitted = admitted and ready
        lane.update(
            present=True,
            engine_version=manifest.engine_version,
            engine_family=manifest.family.value,
            abi_version=manifest.abi_version,
            determinism=manifest.determinism.value,
            operation_id=operation_id,
            discoverable=discoverable,
            preflight="pass" if report.ready else "blocked",
            epistemic_state=report.epistemic_state.value,
            preflight_reason=report.reason,
        )
        lanes.append(lane)

    body: dict[str, Any] = {
        "schema": NEF_BRIDGE_SCHEMA,
        "nef_domain_prefix": NEF_DOMAIN_PREFIX.decode("ascii", errors="strict").replace("\x00", ""),
        "abi_version": ENGINE_ABI_VERSION,
        "fleet_size": len(fleet),
        "lanes": lanes,
        "status": "PASS" if admitted else "BLOCKED",
    }
    body["digest"] = canonical_digest(jsonable_value(body))
    return body


router = APIRouter(
    prefix="/api/playground-marketplace",
    tags=["playground-marketplace-federation"],
    dependencies=[Depends(require_studio_caller)],
    route_class=AuthFirstRoute,
)


@router.get("/federation/verify")
def federation_verify() -> dict[str, Any]:
    """Federated readiness check for the marketplace's two NEF lanes."""
    return federated_marketplace_check()
