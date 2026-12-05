"""Studio production-DR surface for the Wave 7 multi-host / catalog runtime.

Four authenticated operations under ``/api/studio/v2/production-dr``:

* ``GET  /status`` — the deterministic fingerprint of the Wave 7 runtime (the
  20 catalog operation ids, the 21 scientific kernel ids and the five PWA
  scenario ids with their registry digests). Never a verification verdict.
* ``POST /execute-restore-drill`` — populate a fenced ledger, capture a
  Chandy-Lamport consistent cut, replicate it with per-chunk AEAD-256-GCM +
  HKDF into a clean-room object store and run the clean-room restore drill.
  Fails closed (HTTP 500) when a requested tamper is *not* refused.
* ``POST /execute-catalog-op`` — run one of the 20 real portrait/scene catalog
  operations on a deterministic synthetic frame and return the PNG artifact,
  its deterministic SHA-256 and a verified version-2 ``ArtifactPassport``.
* ``POST /verify-pwa-conformance`` — run the five deterministic PWA
  offline/206-range conformance scenarios against the shipped ``sw.js`` shell
  and the PWA client contract.

Every route depends on ``require_studio_caller`` (503 unconfigured / 401
unauthenticated before any validation).

The heavy ``creative.catalog_runtime_closure`` / ``execution.multihost_fencing_and_dr``
packages are imported **inside** the route functions — AST-guarded by
``tests/architecture/test_scientific_and_catalog_reachability.py`` — so the
minimal-dependency CI jobs import this router (and therefore ``api/app.py``)
without numpy, Pillow, ``cryptography`` or ``rfc8785``. Nothing at module scope
pulls in either package; the only project import is the Studio gate.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final, Literal, cast

from fastapi import APIRouter, Body, Depends, HTTPException, Request

from nexus_ai_agent.api.auth_first import auth_first_route_class, authenticate_studio_caller
from nexus_ai_agent.api.studio_session import require_studio_caller

PRODUCTION_DR_PREFIX: Final = "/api/studio/v2/production-dr"
SURFACE: Final = "studio-production-dr"

#: The DR environment this surface can honestly claim: the in-process AEAD
#: CAS emulator. A live-cloud label requires a transport that declares live
#: credentials (``remote_cas_dr_verifier`` enforces that invariant).
DR_ENVIRONMENT_CLASS: Final[Literal["CLEAN_ROOM_AEAD_CAS_VERIFIED"]] = (
    "CLEAN_ROOM_AEAD_CAS_VERIFIED"
)

SignerAlgorithm = Literal["hmac-sha256", "ed25519"]
TamperKind = Literal["truncate", "bit_flip", "drop", "network_error"]

SIGNER_ALGORITHMS: Final[tuple[str, ...]] = ("hmac-sha256", "ed25519")
TAMPER_KINDS: Final[tuple[str, ...]] = ("truncate", "bit_flip", "drop", "network_error")

_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_MIN_CHUNK_BYTES = 256
_MAX_CHUNK_BYTES = 262_144
_MAX_EVENTS = 256
_PASSPORT_KEY_ID = "studio-production-dr-catalog-v1"

router = APIRouter(
    prefix=PRODUCTION_DR_PREFIX,
    tags=[SURFACE],
    # AF-1: authenticate before the body is parsed (401 before 422).
    route_class=auth_first_route_class(authenticate_studio_caller),
)

# ---------------------------------------------------------------------------
# request bodies
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RestoreDrillRequestBody:
    backup_id: str
    bucket: str
    event_count: int
    chunk_size: int
    signer: str
    tamper: str | None
    tamper_chunk: int


@dataclass(frozen=True)
class CatalogOpRequestBody:
    operation_id: str
    project_id: str
    job_id: str
    tenant_id: str


@dataclass(frozen=True)
class PwaConformanceRequestBody:
    scenarios: tuple[str, ...]


def _identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.match(value):
        raise HTTPException(status_code=400, detail=f"invalid_{name}")
    return value


def _bounded_int(value: object, name: str, *, default: int, low: int, high: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise HTTPException(status_code=400, detail=f"invalid_{name}")
    if not low <= value <= high:
        raise HTTPException(status_code=400, detail=f"{name}_out_of_range")
    return value


def _one_of(value: object, name: str, allowed: tuple[str, ...]) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in allowed:
        raise HTTPException(status_code=400, detail=f"invalid_{name}")
    return value


def _parse_restore_drill_body(payload: Mapping[str, object]) -> RestoreDrillRequestBody:
    if not isinstance(payload, Mapping):  # pragma: no cover - FastAPI guarantees a mapping
        raise HTTPException(status_code=400, detail="invalid_body")
    signer = _one_of(payload.get("signer"), "signer", SIGNER_ALGORITHMS) or "ed25519"
    return RestoreDrillRequestBody(
        backup_id=_identifier(payload.get("backup_id"), "backup_id"),
        bucket=_identifier(payload.get("bucket"), "bucket"),
        event_count=_bounded_int(
            payload.get("event_count"), "event_count", default=12, low=1, high=_MAX_EVENTS
        ),
        chunk_size=_bounded_int(
            payload.get("chunk_size"),
            "chunk_size",
            default=1024,
            low=_MIN_CHUNK_BYTES,
            high=_MAX_CHUNK_BYTES,
        ),
        signer=signer,
        tamper=_one_of(payload.get("tamper"), "tamper", TAMPER_KINDS),
        tamper_chunk=_bounded_int(
            payload.get("tamper_chunk"), "tamper_chunk", default=0, low=0, high=4096
        ),
    )


def _parse_catalog_op_body(payload: Mapping[str, object]) -> CatalogOpRequestBody:
    if not isinstance(payload, Mapping):  # pragma: no cover - FastAPI guarantees a mapping
        raise HTTPException(status_code=400, detail="invalid_body")
    return CatalogOpRequestBody(
        operation_id=_identifier(payload.get("operation_id"), "operation_id"),
        project_id=_identifier(payload.get("project_id", "catalog-runtime-closure"), "project_id"),
        job_id=_identifier(payload.get("job_id", SURFACE), "job_id"),
        tenant_id=_identifier(payload.get("tenant_id", "tenant-nexus"), "tenant_id"),
    )


def _parse_pwa_body(payload: Mapping[str, object]) -> PwaConformanceRequestBody:
    if not isinstance(payload, Mapping):  # pragma: no cover - FastAPI guarantees a mapping
        raise HTTPException(status_code=400, detail="invalid_body")
    raw = payload.get("scenarios")
    if raw is None:
        return PwaConformanceRequestBody(scenarios=())
    if not isinstance(raw, (list, tuple)) or not raw:
        raise HTTPException(status_code=400, detail="invalid_scenarios")
    scenarios: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item:
            raise HTTPException(status_code=400, detail="invalid_scenarios")
        scenarios.append(item)
    return PwaConformanceRequestBody(scenarios=tuple(scenarios))


def _require_tenant_scope(request: Request, tenant_id: str) -> None:
    """Reject a cross-tenant request *after* authentication and validation."""
    claimed = request.headers.get("x-nexus-tenant")
    if claimed is not None and claimed != tenant_id:
        raise HTTPException(status_code=403, detail="tenant_mismatch")


# ---------------------------------------------------------------------------
# GET /status
# ---------------------------------------------------------------------------


@router.get("/status", dependencies=[Depends(require_studio_caller)])
async def production_dr_status() -> dict[str, object]:
    """Fingerprint the Wave 7 runtime: ids and registry digests, never a verdict."""
    from nexus_ai_agent.creative.catalog_runtime_closure import (
        omega_atlas_unified_dispatcher as dispatcher_module,
    )
    from nexus_ai_agent.creative.catalog_runtime_closure import (
        portrait_pipeline_executor as portrait,
    )
    from nexus_ai_agent.creative.catalog_runtime_closure import (
        pwa_offline_range_conformance as pwa,
    )
    from nexus_ai_agent.creative.catalog_runtime_closure import (
        scene_pipeline_executor as scene,
    )
    from nexus_ai_agent.execution.multihost_fencing_and_dr import (
        fenced_lease_consensus as fencing,
    )

    dispatcher = dispatcher_module.OmegaAtlasScientificDispatcher()
    catalog_ids = portrait.PORTRAIT_OPERATION_IDS + scene.SCENE_OPERATION_IDS
    kernel_ids = dispatcher.kernel_ids()
    scenario_ids = pwa.PWA_SCENARIO_IDS
    return {
        "surface": SURFACE,
        "dr_environment_class": DR_ENVIRONMENT_CLASS,
        "catalog": {
            "operation_count": len(catalog_ids),
            "operation_ids": list(catalog_ids),
            "composite_sha256": _ids_digest(catalog_ids),
        },
        "scientific": {
            "kernel_count": len(kernel_ids),
            "kernel_ids": list(kernel_ids),
            "portfolio_sha256": dispatcher.portfolio_sha256(),
        },
        "pwa": {
            "scenario_count": len(scenario_ids),
            "scenario_ids": list(scenario_ids),
            "composite_sha256": _ids_digest(scenario_ids),
        },
        "fencing": {
            "package": "execution.multihost_fencing_and_dr",
            "ledger": fencing.FencedLeaseLedger.__name__,
            "lamport_rule": "L(e) = max(L_local, L_msg) + 1",
            "stale_token_rejection": fencing.ABA_SPLIT_BRAIN_PREVENTED,
            "takeover_surface": "attempt_fenced_takeover",
            "commit_surface": "verify_and_advance_storage_fence",
        },
    }


def _ids_digest(ids: tuple[str, ...]) -> str:
    return hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# POST /execute-restore-drill
# ---------------------------------------------------------------------------


def _populate_ledger(ledger: Any, event_count: int) -> int:
    """Record ``event_count`` causally chained events, their blobs and outbox rows."""
    from nexus_ai_agent.execution.multihost_fencing_and_dr import (
        chandy_lamport_snapshot as snapshot_module,
    )

    previous: str | None = None
    states = (
        snapshot_module.OutboxState.PENDING,
        snapshot_module.OutboxState.SENT,
        snapshot_module.OutboxState.ACKED,
    )
    for index in range(event_count):
        payload = f"wave7-event-{index}".encode()
        blob = ledger.record_blob(data=payload, epoch_id=1, committed=True)
        event = ledger.record_event(
            event_id=f"evt-{index:04d}",
            event_type=(
                snapshot_module.EventType.BLOB_COMMIT
                if index % 2
                else snapshot_module.EventType.STATE_COMMIT
            ),
            resource_key=f"resource/{index % 3}",
            payload=payload,
            depends_on=previous,
            epoch_id=1,
        )
        previous = event.event_id
        ledger.record_outbox_message(
            message_id=f"msg-{index:04d}",
            resource_key=event.resource_key,
            blob_sha256=blob.blob_sha256,
            state=states[index % len(states)],
            epoch_id=1,
        )
    return event_count


@router.post("/execute-restore-drill", dependencies=[Depends(require_studio_caller)])
async def execute_restore_drill(
    payload: Mapping[str, object] = Body(default_factory=dict),
) -> dict[str, object]:
    """Snapshot → AEAD replication → clean-room restore drill, fail-closed."""
    body = _parse_restore_drill_body(payload)

    from nexus_ai_agent.connect.key_provider import StaticKeyRing
    from nexus_ai_agent.execution.multihost_fencing_and_dr import (
        chandy_lamport_snapshot as snapshot_module,
    )
    from nexus_ai_agent.execution.multihost_fencing_and_dr import (
        remote_cas_dr_verifier as dr_module,
    )

    workspace = Path(tempfile.mkdtemp(prefix="nexus-production-dr-"))
    try:
        ledger = snapshot_module.SnapshotLedger(workspace / "ledger.sqlite3")
        try:
            _populate_ledger(ledger, body.event_count)
            cut = ledger.capture_snapshot(destination_dir=workspace / "snapshot")
            verification = ledger.verify_snapshot(cut)
        finally:
            ledger.close()

        # Ephemeral per-drill key material: the KEK, the HMAC key and the
        # Ed25519 seed never leave this request and are never logged.
        key_id = "wave7-drill-kek"
        ring = StaticKeyRing({key_id: secrets.token_bytes(32)}, active_key_id=key_id)
        signer: Any
        if body.signer == "ed25519":
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

            signer = dr_module.Ed25519ManifestSigner(Ed25519PrivateKey.generate())
        else:
            signer = dr_module.HmacManifestSigner(secrets.token_bytes(32))

        store = dr_module.LocalObjectStoreEmulator(part_size=body.chunk_size * 2)
        replicator = dr_module.RemoteCasReplicator(
            key_provider=ring,
            transport=store,
            signer=signer,
            chunk_size=body.chunk_size,
            environment_class=DR_ENVIRONMENT_CLASS,
        )
        manifest = replicator.create_backup(
            source_dir=cut.sqlite_backup_path.parent,
            bucket=body.bucket,
            backup_id=body.backup_id,
            snapshot_sha256=cut.snapshot_sha256,
            source_event_count=len(cut.cut_event_ids),
            created_at_ns=cut.captured_wall_ns,
            source_label=SURFACE,
        )
        chunk_count = len(manifest.manifest.chunks)

        tamper_outcome: dict[str, object] | None = None
        if body.tamper is not None:
            if body.tamper_chunk >= chunk_count:
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "tamper_chunk_out_of_range",
                        "tamper_chunk": body.tamper_chunk,
                        "chunk_count": chunk_count,
                    },
                )
            store.inject_fault(
                dr_module.DrFault(
                    kind=dr_module.DrFaultKind[body.tamper.upper()],
                    key_contains=f"{body.backup_id}/chunks/chunk-{body.tamper_chunk:06d}.bin",
                )
            )

        drill: dict[str, object] | None = None
        refused = False
        error_type = ""
        if body.tamper is not None:
            try:
                dr_module.execute_clean_room_restore_drill(
                    manifest,
                    remote_store=store,
                    target_dir=workspace / "restore",
                    key_provider=ring,
                    signer=signer,
                    live_event_count=len(cut.cut_event_ids),
                )
            except dr_module.DrReplicationError as error:
                refused = True
                error_type = type(error).__name__
            tamper_outcome = {
                "kind": body.tamper,
                "chunk": body.tamper_chunk,
                "refused": refused,
                "error_type": error_type,
            }
            if not refused:
                # The verifier accepted tampered ciphertext: a defect, never a verdict.
                raise HTTPException(
                    status_code=500,
                    detail={"code": "tamper_not_detected", "tamper": tamper_outcome},
                )
        else:
            report = dr_module.execute_clean_room_restore_drill(
                manifest,
                remote_store=store,
                target_dir=workspace / "restore",
                key_provider=ring,
                signer=signer,
                live_event_count=len(cut.cut_event_ids),
            )
            drill = dict(report.to_dict())
            drill.pop("target_dir", None)
            if not report.passed:
                raise HTTPException(
                    status_code=409, detail={"code": "restore_drill_failed", "report": drill}
                )

        return {
            "surface": SURFACE,
            "verdict": "FAIL_CLOSED_VERIFIED" if body.tamper is not None else "RESTORE_VERIFIED",
            "dr_environment_class": DR_ENVIRONMENT_CLASS,
            "snapshot": {
                "snapshot_id": cut.snapshot_id,
                "cut_lamport": cut.cut_lamport,
                "event_count": len(cut.cut_event_ids),
                "outbox_messages": len(cut.outbox_messages),
                "cas_blobs": len(cut.cas_blobs),
                "sqlite_backup_sha256": cut.sqlite_backup_sha256,
                "sqlite_backup_bytes": cut.sqlite_backup_bytes,
                "snapshot_sha256": cut.snapshot_sha256,
                "independent_verification": asdict(verification),
            },
            "replication": {
                "backup_id": manifest.manifest.backup_id,
                "bucket": manifest.manifest.bucket,
                "chunk_count": chunk_count,
                "total_plaintext_bytes": manifest.manifest.total_plaintext_bytes,
                "aead": manifest.manifest.aead,
                "kdf": manifest.manifest.kdf,
                "signature_algorithm": manifest.algorithm,
                "merkle_root_hex": manifest.manifest.merkle_root_hex,
                "objects_written": store.put_count,
            },
            "tamper": tamper_outcome,
            "drill": drill,
        }
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


# ---------------------------------------------------------------------------
# POST /execute-catalog-op
# ---------------------------------------------------------------------------


# PROCESS_EPHEMERAL by decision (see _passport_signing_key): the key exists only in
# this interpreter's memory. It seals a passport and re-verifies it inside the same
# request (execute_catalog_op); the server never persists a passport, never accepts
# one for verification, and never hands the key out -- so nothing that would need
# the same key survives a restart or reaches another replica. A passport checked
# under another process's key (or after a restart) MUST fail; tests prove both.
_PASSPORT_KEY: bytes | None = None


def _passport_signing_key() -> bytes:
    """Return this process's catalog-passport sealing key, minting it on first use.

    Scope: PROCESS_EPHEMERAL. ``secrets.token_bytes(32)`` once per process, kept
    only in module memory: never persisted, never logged, never returned to a
    client (responses carry ``passport_key_id`` / ``passport_key_scope`` only).
    The only verification site is the request that minted the passport
    (``execute_catalog_op`` -> ``_verify_catalog_passport``), so no restart or
    other replica ever has to verify a passport sealed here. A passport checked
    under a different process's key is rejected by its HMAC -- intended
    behaviour, not a key-rotation gap.
    """
    global _PASSPORT_KEY  # one lazily minted process-wide secret
    if _PASSPORT_KEY is None:
        _PASSPORT_KEY = secrets.token_bytes(32)
    return _PASSPORT_KEY


def _verify_catalog_passport(passport: Mapping[str, Any], png_bytes: bytes, key: bytes) -> bool:
    """Re-verify the passport the executor sealed against the exact PNG bytes."""
    from nexus_ai_agent.creative.artifact_passport import PassportError, verify_artifact_passport

    workspace = Path(tempfile.mkdtemp(prefix="nexus-catalog-op-"))
    try:
        artifact = workspace / str(passport["output_rel_path"])
        artifact.parent.mkdir(parents=True, exist_ok=True)
        artifact.write_bytes(png_bytes)
        passport_path = workspace / "passport.json"
        passport_path.write_text(
            json.dumps(dict(passport), sort_keys=True, separators=(",", ":")), encoding="utf-8"
        )
        try:
            check = verify_artifact_passport(passport_path, artifact, key, min_version=2)
        except PassportError:
            return False
        return check.passport == dict(passport)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


@router.post("/execute-catalog-op", dependencies=[Depends(require_studio_caller)])
async def execute_catalog_op(
    request: Request, payload: Mapping[str, object] = Body(default_factory=dict)
) -> dict[str, object]:
    """Run one real catalog operation and return the artifact + verified passport."""
    body = _parse_catalog_op_body(payload)
    _require_tenant_scope(request, body.tenant_id)

    from nexus_ai_agent.creative.catalog_runtime_closure import (
        portrait_pipeline_executor as portrait,
    )
    from nexus_ai_agent.creative.catalog_runtime_closure import (
        scene_pipeline_executor as scene,
    )

    operation_id = body.operation_id
    if operation_id in frozenset(portrait.PORTRAIT_OPERATION_IDS):
        frame: Any = portrait.synthetic_portrait_subject(size=96, seed=11)
        execute: Any = portrait.execute_portrait_operation
        family = "portrait"
        frame_meta: dict[str, object] = {
            "kind": "synthetic_portrait_subject",
            "size": 96,
            "seed": 11,
        }
    elif operation_id in frozenset(scene.SCENE_OPERATION_IDS):
        frame = scene.synthetic_scene_subject(width=128, height=96, seed=5)
        execute = scene.execute_scene_operation
        family = "scene"
        frame_meta = {"kind": "synthetic_scene_subject", "width": 128, "height": 96, "seed": 5}
    else:
        raise HTTPException(status_code=400, detail={"code": "unknown_catalog_operation"})

    signing_key = _passport_signing_key()
    try:
        result = execute(
            operation_id,
            frame,
            signing_key=signing_key,
            job_id=body.job_id,
            project_id=body.project_id,
            require_pass=True,
        )
    except (portrait.PortraitInvariantError, scene.SceneInvariantError) as error:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "catalog_operation_failed_verification",
                "operation_id": error.operation_id,
                "violations": list(error.violations),
            },
        ) from error

    passport: Mapping[str, Any] = dict(result.passport or {})
    png_bytes: bytes = bytes(result.png_bytes)
    passport_verified = bool(passport) and _verify_catalog_passport(
        passport, png_bytes, signing_key
    )
    if not passport_verified:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "passport_verification_failed",
                "operation_id": operation_id,
            },
        )

    return {
        "surface": SURFACE,
        "operation_id": operation_id,
        "family": family,
        "project_id": body.project_id,
        "job_id": body.job_id,
        "frame": frame_meta,
        "input_sha256": result.input_sha256,
        "output_sha256": result.output_sha256,
        "output_size_bytes": int(result.png_bytes_size),
        "png_base64": base64.b64encode(png_bytes).decode("ascii"),
        "metrics": dict(sorted(result.metrics.items())),
        "violations": list(result.violations),
        "passed": bool(result.passed),
        "elapsed_ns": int(result.elapsed_ns),
        "passport": passport,
        "passport_verified": True,
        "passport_key_id": _PASSPORT_KEY_ID,
        "passport_key_scope": "process",
    }


# ---------------------------------------------------------------------------
# POST /verify-pwa-conformance
# ---------------------------------------------------------------------------


@router.post("/verify-pwa-conformance", dependencies=[Depends(require_studio_caller)])
async def verify_pwa_conformance(
    payload: Mapping[str, object] = Body(default_factory=dict),
) -> dict[str, object]:
    """Run the deterministic PWA offline/206-range conformance scenarios."""
    body = _parse_pwa_body(payload)

    from nexus_ai_agent.creative.catalog_runtime_closure import (
        pwa_offline_range_conformance as pwa,
    )

    scenarios = body.scenarios or tuple(pwa.PWA_SCENARIO_IDS)
    unknown = sorted(set(scenarios) - set(pwa.PWA_SCENARIO_IDS))
    if unknown:
        raise HTTPException(
            status_code=400, detail={"code": "unknown_pwa_scenario", "unknown": unknown}
        )
    try:
        report = pwa.run_pwa_conformance(scenarios=cast("Sequence[pwa.PwaScenarioId]", scenarios))
    except pwa.PwaConformanceError as error:
        raise HTTPException(status_code=400, detail=f"invalid_scenarios:{error}") from error
    document: dict[str, object] = {"surface": SURFACE, **report.to_dict()}
    if not report.all_passed:
        raise HTTPException(
            status_code=409, detail={"code": "pwa_conformance_failed", "report": document}
        )
    return document


# ---------------------------------------------------------------------------
# mounting
# ---------------------------------------------------------------------------


def production_dr_routes_installed(app: Any) -> bool:
    """True when ``app`` already serves this surface.

    Older FastAPI flattens an included router into ``APIRoute`` objects (matched
    by path); FastAPI >= 0.100 keeps a lazy ``_IncludedRouter`` wrapper whose
    ``original_router`` is the router that was included. Both spellings count.
    """
    status_path = f"{PRODUCTION_DR_PREFIX}/status"
    for route in app.routes:
        if getattr(route, "path", None) == status_path:
            return True
        if getattr(route, "original_router", None) is router:
            return True
    return False


def install_production_dr_routes(app: Any) -> None:
    """Mount the production-DR routes on ``app`` exactly once (idempotent)."""
    if production_dr_routes_installed(app):
        return
    app.include_router(router)


__all__ = [
    "DR_ENVIRONMENT_CLASS",
    "PRODUCTION_DR_PREFIX",
    "SURFACE",
    "CatalogOpRequestBody",
    "PwaConformanceRequestBody",
    "RestoreDrillRequestBody",
    "install_production_dr_routes",
    "production_dr_routes_installed",
    "router",
]
