"""Wave 5 — PUBG-style Appearance Marketplace studio API surface & L4 verifier.

Two deliverables live here, side by side:

* ``router`` — the ``/api/playground-marketplace`` HTTP surface. It is the
  user-reachable half of the marketplace: catalog browsing, byte-range (RFC
  9110 ``206 Partial Content``) appearance streaming, the zero-write device
  gate report, counterfactual studio evaluation and passport verification.
  Every route is authenticated by the *existing* studio caller gate
  (:func:`nexus_ai_agent.api.studio_session.require_studio_caller`); no second
  token system is introduced. No route accepts a server filesystem path from
  the caller; where an artifact is needed it is addressed relative to the
  deployment-configured output root and confined to it.

* :func:`verify_playground_marketplace_l4` — the executable L4
  (``SURFACE_PROVEN``) acceptance harness. It exercises the *entire* chain in a
  fresh scratch workspace — catalog → signatures/Merkle → HTTP 206 slicing →
  zero-write device gate → chunked install/activate → fail-closed resolver →
  PROMETHEUS bridge evaluation → WAL revision pinning → tamper quarantine —
  and reports one three-state claim (``PASS`` / ``VIOLATED`` / ``UNOBSERVED``)
  each. Any non-``PASS`` claim fails the harness.

Everything here fails closed: no configuration, no signing key, no artifact,
no ``PASS``. Configuration is read at call time, never cached at import.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Final

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field

from nexus_ai_agent.api.auth_first import auth_first_route_class, authenticate_studio_caller
from nexus_ai_agent.api.studio_session import require_studio_caller
from nexus_ai_agent.creative.artifact_passport import verify_artifact_passport
from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
    CANONICAL_PACK_IDS,
    AppearanceMarketplaceCatalog,
    HttpRangeSliceStreamer,
    RangeNotSatisfiableError,
    build_default_marketplace_catalog,
    verify_merkle_inclusion_proof,
)
from nexus_ai_agent.creative.playground_marketplace.appearance_resolver import (
    AppearanceAssetResolver,
    AppearanceCreativeIntent,
    SignedDeviceAssetHandoffToken,
)
from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
    CORE_MANDATORY_PACK_ID,
    DevicePackInstallState,
    DevicePwaPackInstaller,
    PubgStyleDeviceResourceGate,
)
from nexus_ai_agent.creative.playground_marketplace.prometheus_studio_bridge import (
    QUARANTINE_STATUS,
    VERIFIED_STATUS,
    BridgeError,
    CounterfactualInterventionSpec,
    PrometheusStudioProductBridge,
)

__all__ = [
    "DEFAULT_API_PROJECT_ID",
    "ENV_DEVICE_ROOT",
    "ENV_OUTPUT_ROOT",
    "ENV_QUOTA_BYTES",
    "ENV_SIGNING_KEY",
    "L4_PASS",
    "L4_UNOBSERVED",
    "L4_VIOLATED",
    "VERIFICATION_SCHEMA",
    "EvaluateCounterfactualsIn",
    "InterventionSpecIn",
    "MarketplaceL4Claim",
    "MarketplaceL4VerificationReport",
    "PassportVerifyIn",
    "PlaygroundMarketplaceApiError",
    "get_marketplace_catalog",
    "main",
    "playground_marketplace_device_root",
    "playground_marketplace_output_root",
    "playground_marketplace_quota_bytes",
    "playground_marketplace_signing_key",
    "reset_marketplace_catalog_cache",
    "router",
    "verify_passport_and_quarantine",
    "verify_playground_marketplace_l4",
]

VERIFICATION_SCHEMA: Final[str] = "pubg-appearance-marketplace-l4/1"
L4_PASS: Final[str] = "PASS"
L4_VIOLATED: Final[str] = "VIOLATED"
L4_UNOBSERVED: Final[str] = "UNOBSERVED"

ENV_DEVICE_ROOT: Final[str] = "NEXUS_PLAYGROUND_MARKETPLACE_DEVICE_ROOT"
ENV_OUTPUT_ROOT: Final[str] = "NEXUS_PLAYGROUND_MARKETPLACE_OUTPUT_ROOT"
ENV_QUOTA_BYTES: Final[str] = "NEXUS_PLAYGROUND_MARKETPLACE_QUOTA_BYTES"
ENV_SIGNING_KEY: Final[str] = "NEXUS_STUDIO_SIGNING_KEY"
DEFAULT_API_PROJECT_ID: Final[str] = "playground-api"
DEFAULT_QUOTA_BYTES: Final[int] = 64 * 1024 * 1024
MIN_SIGNING_KEY_BYTES: Final[int] = 32
_EXPECTED_PACK_COUNT: Final[int] = 6
_EXPECTED_ASSET_COUNT: Final[int] = 19

_PROJECT_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_ARTIFACT_REL_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,510}$")
_FRACTION_RE: Final[re.Pattern[str]] = re.compile(r"^[+-]?\d{1,10}(/[1-9]\d{0,9})?$")
_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")


class PlaygroundMarketplaceApiError(RuntimeError):
    """Typed fail-closed refusal from the appearance marketplace API layer."""


def _env_path(environ: Mapping[str, str], name: str) -> Path | None:
    raw = environ.get(name, "").strip()
    return Path(raw) if raw else None


def playground_marketplace_device_root(
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """The configured device root, or ``None`` when the deployment did not set one."""
    return _env_path(os.environ if environ is None else environ, ENV_DEVICE_ROOT)


def playground_marketplace_output_root(
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """The configured studio output root, or ``None`` when the deployment did not set one."""
    return _env_path(os.environ if environ is None else environ, ENV_OUTPUT_ROOT)


def playground_marketplace_quota_bytes(environ: Mapping[str, str] | None = None) -> int:
    """Device quota in bytes; falls back to the 64 MiB default, refuses junk."""
    env = os.environ if environ is None else environ
    raw = env.get(ENV_QUOTA_BYTES, "").strip()
    if not raw:
        return DEFAULT_QUOTA_BYTES
    try:
        quota = int(raw, 10)
    except ValueError as exc:
        raise PlaygroundMarketplaceApiError(
            f"{ENV_QUOTA_BYTES} must be a positive integer number of bytes, got {raw!r}"
        ) from exc
    if quota <= 0:
        raise PlaygroundMarketplaceApiError(
            f"{ENV_QUOTA_BYTES} must be a positive integer number of bytes, got {raw!r}"
        )
    return quota


def playground_marketplace_signing_key(
    environ: Mapping[str, str] | None = None,
) -> bytes:
    """The deployment HMAC signing key; refuses missing or short keys."""
    env = os.environ if environ is None else environ
    raw = env.get(ENV_SIGNING_KEY, "")
    key = raw.encode("utf-8")
    if len(key) < MIN_SIGNING_KEY_BYTES:
        raise PlaygroundMarketplaceApiError(
            f"{ENV_SIGNING_KEY} must be set and at least {MIN_SIGNING_KEY_BYTES} bytes"
        )
    return key


# --------------------------------------------------------------------------- #
# Catalog process cache (the canonical catalog is deterministic and signed)
# --------------------------------------------------------------------------- #

_CATALOG_LOCK = threading.RLock()
_CACHED_CATALOG: AppearanceMarketplaceCatalog | None = None
_CACHED_STREAMER: HttpRangeSliceStreamer | None = None


def get_marketplace_catalog() -> AppearanceMarketplaceCatalog:
    """Build (once per process) the canonical signed appearance catalog."""
    global _CACHED_CATALOG
    with _CATALOG_LOCK:
        if _CACHED_CATALOG is None:
            _CACHED_CATALOG = build_default_marketplace_catalog()
    return _CACHED_CATALOG


def _get_streamer() -> HttpRangeSliceStreamer:
    global _CACHED_STREAMER
    with _CATALOG_LOCK:
        if _CACHED_STREAMER is None:
            _CACHED_STREAMER = HttpRangeSliceStreamer(get_marketplace_catalog())
    return _CACHED_STREAMER


def reset_marketplace_catalog_cache() -> None:
    """Drop the cached catalog/streamer (tests and key-rotation reloads)."""
    global _CACHED_CATALOG, _CACHED_STREAMER
    with _CATALOG_LOCK:
        _CACHED_CATALOG = None
        _CACHED_STREAMER = None


# --------------------------------------------------------------------------- #
# Passport verification with fail-closed tamper quarantine
# --------------------------------------------------------------------------- #


def verify_passport_and_quarantine(
    *,
    passport_path: Path,
    mp4_path: Path,
    signing_key: bytes,
    quarantine_dir: Path,
) -> str:
    """Verify the sealed passport; on *any* failure quarantine both artifacts.

    Mirrors the contract of
    :meth:`PrometheusStudioProductBridge.verify_and_quarantine_on_tamper`
    without requiring (and without creating) a bridge/SQLite instance, so the
    API verify route never writes to the revision store. Returns
    ``VERIFIED`` on success and ``TAMPER_DETECTED_QUARANTINED`` otherwise.
    """
    pp = Path(passport_path)
    mp = Path(mp4_path)
    try:
        verify_artifact_passport(pp, mp, signing_key)
    except Exception:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        quarantine_dir = Path(quarantine_dir)
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        for source in (pp, mp):
            if source.is_file() and not source.is_symlink():
                dest = quarantine_dir / f"{stamp}-{source.name}"
                shutil.move(str(source), str(dest))
        return QUARANTINE_STATUS
    return VERIFIED_STATUS


# --------------------------------------------------------------------------- #
# L4 (SURFACE_PROVEN) acceptance harness
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class MarketplaceL4Claim:
    """One independently measured L4 acceptance claim."""

    claim: str
    status: str  # L4_PASS | L4_VIOLATED | L4_UNOBSERVED
    measured: float | None = None
    threshold: float | None = None
    note: str = ""

    def __post_init__(self) -> None:
        if self.status not in (L4_PASS, L4_VIOLATED, L4_UNOBSERVED):
            raise PlaygroundMarketplaceApiError(
                f"claim status must be PASS/VIOLATED/UNOBSERVED, got {self.status!r}"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim": self.claim,
            "status": self.status,
            "measured": self.measured,
            "threshold": self.threshold,
            "note": self.note,
        }


@dataclass(frozen=True)
class MarketplaceL4VerificationReport:
    """Aggregate of every L4 claim; ``passed`` requires all-PASS."""

    workspace: str
    artifact_dir: str
    claims: tuple[MarketplaceL4Claim, ...]
    created_at_utc: str
    schema: str = VERIFICATION_SCHEMA

    @property
    def passed(self) -> bool:
        return bool(self.claims) and all(c.status == L4_PASS for c in self.claims)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "created_at_utc": self.created_at_utc,
            "workspace": self.workspace,
            "artifact_dir": self.artifact_dir,
            "passed": self.passed,
            "claims": [c.to_dict() for c in self.claims],
        }


def _attempt(claim: str, fn: Callable[[], MarketplaceL4Claim]) -> MarketplaceL4Claim:
    try:
        produced = fn()
    except Exception as exc:  # fail closed: a crash is a violation, never a crash
        return MarketplaceL4Claim(
            claim=claim,
            status=L4_VIOLATED,
            note=f"{type(exc).__name__}: {exc}"[:400],
        )
    result: MarketplaceL4Claim = produced
    return result


def _unobserved(claim: str, upstream: str) -> MarketplaceL4Claim:
    return MarketplaceL4Claim(
        claim=claim,
        status=L4_UNOBSERVED,
        note=f"upstream claim not satisfied: {upstream}",
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(65_536), b""):
            digest.update(block)
    return digest.hexdigest()


def verify_playground_marketplace_l4(
    *,
    workspace: Path | str,
    signing_key: bytes | str,
) -> MarketplaceL4VerificationReport:
    """Run the full L4 acceptance chain inside a fresh scratch directory.

    The verifier never touches the caller's live device/output roots: it
    creates ``workspace/verify-<timestamp>-<rand>/`` and works entirely inside
    it. Artifacts (MP4, WAV, PNG, passport, SQLite WAL stores) are left behind
    as evidence. ``signing_key`` must be the deployment HMAC key (>= 32 bytes).
    """
    key = signing_key.encode("utf-8") if isinstance(signing_key, str) else bytes(signing_key)
    if len(key) < MIN_SIGNING_KEY_BYTES:
        raise PlaygroundMarketplaceApiError(
            f"signing_key must be at least {MIN_SIGNING_KEY_BYTES} bytes"
        )

    root = Path(workspace)
    root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    artifact_dir = root / f"verify-{stamp}-{os.urandom(4).hex()}"
    device_root = artifact_dir / "device"
    output_root = artifact_dir / "output"
    artifact_dir.mkdir(parents=True)

    state: dict[str, Any] = {}
    catalog_holder: dict[str, AppearanceMarketplaceCatalog] = {}

    def _catalog() -> AppearanceMarketplaceCatalog:
        if "catalog" not in catalog_holder:
            catalog_holder["catalog"] = build_default_marketplace_catalog()
        return catalog_holder["catalog"]

    def _claim_catalog() -> MarketplaceL4Claim:
        catalog = _catalog()
        packs = catalog.list_packs()
        total_assets = sum(len(p.assets) for p in packs)
        ok = len(packs) == _EXPECTED_PACK_COUNT and total_assets == _EXPECTED_ASSET_COUNT
        ok = ok and tuple(p.pack_id for p in packs) == tuple(sorted(CANONICAL_PACK_IDS))
        return MarketplaceL4Claim(
            claim="catalog_builds_canonical_six_packs",
            status=L4_PASS if ok else L4_VIOLATED,
            measured=float(total_assets),
            threshold=float(_EXPECTED_ASSET_COUNT),
            note=f"packs={len(packs)} assets={total_assets}",
        )

    def _claim_signatures() -> MarketplaceL4Claim:
        catalog = _catalog()
        verified = 0
        for bundle in catalog.list_packs():
            bundle.verify_signatures(catalog.key_ring)
            verified += 1
        return MarketplaceL4Claim(
            claim="pack_signatures_verify",
            status=L4_PASS if verified == len(catalog.list_packs()) else L4_VIOLATED,
            measured=float(verified),
            threshold=float(_EXPECTED_PACK_COUNT),
        )

    def _claim_merkle() -> MarketplaceL4Claim:
        catalog = _catalog()
        verified = 0
        for bundle in catalog.list_packs():
            first = bundle.assets[0]
            proof = bundle.build_merkle_inclusion_proof(first.asset_id)
            if verify_merkle_inclusion_proof(
                first.asset_id, first.content_hash, bundle.merkle_root, proof
            ):
                verified += 1
        return MarketplaceL4Claim(
            claim="merkle_inclusion_proofs_verify",
            status=L4_PASS if verified == _EXPECTED_PACK_COUNT else L4_VIOLATED,
            measured=float(verified),
            threshold=float(_EXPECTED_PACK_COUNT),
        )

    def _claim_http206_roundtrip() -> MarketplaceL4Claim:
        catalog = _catalog()
        bundle = catalog.get_pack(CORE_MANDATORY_PACK_ID)
        asset = bundle.assets[0]
        streamer = HttpRangeSliceStreamer(catalog)
        full_bytes = catalog.get_hydrated_bytes(bundle.pack_id, asset.asset_id)
        total = len(full_bytes)
        whole = streamer.stream_range(bundle.pack_id, asset.asset_id, f"bytes=0-{total - 1}")
        half = total // 2
        first = streamer.stream_range(bundle.pack_id, asset.asset_id, f"bytes=0-{half - 1}")
        second = streamer.stream_range(bundle.pack_id, asset.asset_id, f"bytes={half}-{total - 1}")
        reassembled = first.payload + second.payload
        ok = (
            whole.status_code == 206
            and whole.payload == full_bytes
            and reassembled == full_bytes
            and hmac.compare_digest(first.slice_sha256, hashlib.sha256(first.payload).hexdigest())
            and hmac.compare_digest(second.slice_sha256, hashlib.sha256(second.payload).hexdigest())
        )
        return MarketplaceL4Claim(
            claim="http206_roundtrip_byte_exact",
            status=L4_PASS if ok else L4_VIOLATED,
            measured=float(total),
            threshold=float(total),
            note=f"asset={asset.asset_id} slices={len(first.payload)}+{len(second.payload)}",
        )

    def _claim_http206_refuses_oob() -> MarketplaceL4Claim:
        catalog = _catalog()
        bundle = catalog.get_pack(CORE_MANDATORY_PACK_ID)
        asset = bundle.assets[0]
        streamer = HttpRangeSliceStreamer(catalog)
        try:
            streamer.stream_range(bundle.pack_id, asset.asset_id, "bytes=999999999999-")
        except RangeNotSatisfiableError as exc:
            return MarketplaceL4Claim(
                claim="http206_refuses_out_of_bounds_range",
                status=L4_PASS,
                note=f"total_size={exc.total_size}",
            )
        return MarketplaceL4Claim(
            claim="http206_refuses_out_of_bounds_range",
            status=L4_VIOLATED,
            note="out-of-bounds range was served instead of refused",
        )

    def _claim_zero_write_gate() -> MarketplaceL4Claim:
        gate = PubgStyleDeviceResourceGate(
            device_root=device_root,
            catalog=_catalog(),
            quota_limit_bytes=DEFAULT_QUOTA_BYTES,
        )
        report = gate.inspect_device_gate()
        created = list(device_root.rglob("*")) if device_root.exists() else []
        ok = report.gate_status == "INSTALL_REQUIRED" and not created
        return MarketplaceL4Claim(
            claim="device_gate_zero_write_reports_install_required",
            status=L4_PASS if ok else L4_VIOLATED,
            note=f"gate_status={report.gate_status} created_entries={len(created)}",
        )

    def _claim_install_activate() -> MarketplaceL4Claim:
        catalog = _catalog()
        bundle = catalog.get_pack(CORE_MANDATORY_PACK_ID)
        with DevicePwaPackInstaller(
            device_root=device_root,
            catalog=catalog,
            quota_limit_bytes=DEFAULT_QUOTA_BYTES,
        ) as installer:
            # A complete range transfer self-activates via verify_and_activate_pack.
            report = installer.download_pack_chunked(CORE_MANDATORY_PACK_ID, chunk_size_bytes=4096)
            active = installer.get_active_pack_record(CORE_MANDATORY_PACK_ID)
        gate = PubgStyleDeviceResourceGate(
            device_root=device_root,
            catalog=catalog,
            quota_limit_bytes=DEFAULT_QUOTA_BYTES,
        )
        gate_report = gate.inspect_device_gate()
        ok = (
            report.state is DevicePackInstallState.ACTIVE
            and active is not None
            and active.state is DevicePackInstallState.ACTIVE
            and gate_report.gate_status == "READY"
        )
        measured = float(active.installed_bytes) if active is not None else 0.0
        return MarketplaceL4Claim(
            claim="core_pack_download_install_activate_gate_ready",
            status=L4_PASS if ok else L4_VIOLATED,
            measured=measured,
            threshold=float(bundle.total_bytes),
            note=f"state={report.state.value} gate={gate_report.gate_status}",
        )

    def _claim_resolver_handoff() -> MarketplaceL4Claim:
        catalog = _catalog()
        bundle = catalog.get_pack(CORE_MANDATORY_PACK_ID)
        asset = bundle.assets[0]
        intent = AppearanceCreativeIntent(
            intent_id="l4-verify-intent",
            project_id="l4-verify-project",
            base_revision_id="l4-verify-revision-0001",
            target_rig="morpheus.human.v2",
            preferred_asset_ids=(asset.asset_id,),
            residency_mode="SIGNED_UPLOAD_HANDOFF",
        )
        with DevicePwaPackInstaller(
            device_root=device_root,
            catalog=catalog,
            quota_limit_bytes=DEFAULT_QUOTA_BYTES,
        ) as installer:
            resolver = AppearanceAssetResolver(installer)
            blocked = resolver.resolve(intent)
            token = SignedDeviceAssetHandoffToken.issue(
                token_id="l4-verify-token",
                project_id=intent.project_id,
                base_revision_id=intent.base_revision_id,
                authorized_hashes=[a.content_hash for a in bundle.assets],
                key_ring=catalog.key_ring,
                expires_at_epoch_s=int(time.time()) + 600,
            )
            resolved = resolver.resolve(intent, handoff_token=token)
        ok = blocked.status == "BLOCKED_HANDOFF_TOKEN_REQUIRED" and resolved.status == "RESOLVED"
        return MarketplaceL4Claim(
            claim="resolver_fail_closed_then_resolves_with_handoff_token",
            status=L4_PASS if ok else L4_VIOLATED,
            measured=float(len(resolved.resolved_refs)),
            threshold=1.0,
            note=f"blocked={blocked.status} resolved={resolved.status}",
        )

    def _claim_bridge_evaluate() -> MarketplaceL4Claim:
        with PrometheusStudioProductBridge(
            output_root,
            signing_key=key,
            project_id="l4-verify",
        ) as bridge:
            base = bridge.create_base_universe()
            spec = CounterfactualInterventionSpec(
                intervention_id="U1",
                timestamp_q=Fraction(1, 2),
                key_light_azimuth_deg=120.0,
                rain_intensity=0.25,
                rain_particle_count=16,
            )
            report = bridge.evaluate_counterfactuals(
                base.universe_id, (spec,), side=32, frames=4, fps=8
            )
            mp4_size = Path(report.mp4_path).stat().st_size
            state["mp4_path"] = report.mp4_path
            state["passport_path"] = report.passport.passport_path
            state["revision_id"] = report.revision_id
            state["db_path"] = str(bridge.db_path)
            ok = (
                mp4_size > 0
                and Path(report.wav_path).is_file()
                and Path(report.png_path).is_file()
                and report.port_hamiltonian_passive
                and report.passport.verifier_status == "PASS"
                and all(r.both_passive for r in report.receipts)
            )
        return MarketplaceL4Claim(
            claim="bridge_evaluates_passive_and_seals_media",
            status=L4_PASS if ok else L4_VIOLATED,
            measured=float(mp4_size),
            threshold=1.0,
            note=f"passport={report.passport.verifier_status} revision={report.revision_id[:16]}",
        )

    def _claim_revision_pin() -> MarketplaceL4Claim:
        db_path = state.get("db_path")
        revision_id = state.get("revision_id")
        if not db_path or not revision_id:
            return _unobserved(
                "revision_pin_recorded_in_wal_store", "bridge_evaluates_passive_and_seals_media"
            )
        uri = f"file:{Path(db_path).as_posix()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        try:
            row = conn.execute(
                "SELECT passport_sha256, mp4_sha256 FROM playground_revisions"
                " WHERE revision_id = ?",
                (revision_id,),
            ).fetchone()
        finally:
            conn.close()
        ok = (
            bool(row)
            and bool(_SHA256_RE.fullmatch(str(row[0])))
            and bool(_SHA256_RE.fullmatch(str(row[1])))
        )
        return MarketplaceL4Claim(
            claim="revision_pin_recorded_in_wal_store",
            status=L4_PASS if ok else L4_VIOLATED,
            note="playground_revisions row sealed with sha256 digests"
            if ok
            else "row missing/invalid",
        )

    def _claim_tamper_quarantine() -> MarketplaceL4Claim:
        mp4_path = state.get("mp4_path")
        passport_path = state.get("passport_path")
        if not mp4_path or not passport_path:
            return _unobserved(
                "tampered_artifact_is_quarantined", "bridge_evaluates_passive_and_seals_media"
            )
        mp4 = Path(mp4_path)
        with mp4.open("ab") as handle:
            handle.write(b"\x00")
        status = verify_passport_and_quarantine(
            passport_path=Path(passport_path),
            mp4_path=mp4,
            signing_key=key,
            quarantine_dir=output_root / "quarantine",
        )
        quarantined = (
            list((output_root / "quarantine").glob("*-quadrant_comparison.mp4"))
            if (output_root / "quarantine").is_dir()
            else []
        )
        ok = status == QUARANTINE_STATUS and not mp4.exists() and bool(quarantined)
        return MarketplaceL4Claim(
            claim="tampered_artifact_is_quarantined",
            status=L4_PASS if ok else L4_VIOLATED,
            note=f"status={status} quarantined={len(quarantined)}",
        )

    claims = [
        _attempt("catalog_builds_canonical_six_packs", _claim_catalog),
        _attempt("pack_signatures_verify", _claim_signatures),
        _attempt("merkle_inclusion_proofs_verify", _claim_merkle),
        _attempt("http206_roundtrip_byte_exact", _claim_http206_roundtrip),
        _attempt("http206_refuses_out_of_bounds_range", _claim_http206_refuses_oob),
        _attempt("device_gate_zero_write_reports_install_required", _claim_zero_write_gate),
        _attempt("core_pack_download_install_activate_gate_ready", _claim_install_activate),
        _attempt("resolver_fail_closed_then_resolves_with_handoff_token", _claim_resolver_handoff),
        _attempt("bridge_evaluates_passive_and_seals_media", _claim_bridge_evaluate),
        _attempt("revision_pin_recorded_in_wal_store", _claim_revision_pin),
        _attempt("tampered_artifact_is_quarantined", _claim_tamper_quarantine),
    ]

    return MarketplaceL4VerificationReport(
        workspace=str(root),
        artifact_dir=str(artifact_dir),
        claims=tuple(claims),
        created_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )


# --------------------------------------------------------------------------- #
# HTTP request/response models (strict, bounded, fail-closed)
# --------------------------------------------------------------------------- #


class InterventionSpecIn(BaseModel):
    """One counterfactual ``do(...)`` branch for the studio bridge."""

    model_config = ConfigDict(extra="forbid")

    intervention_id: str = Field(pattern=r"^U[123]$")
    timestamp_q: str = Field(min_length=1, max_length=32)  # exact fraction, e.g. "3/2"
    key_light_azimuth_deg: float | None = None
    anamorphic_squeeze: float | None = None
    fog_anisotropy_g: float | None = None
    target_staging_proxemics_m: float | None = None
    camera_obstacle_pos: tuple[float, float, float] | None = None
    inverse_target_t60_sec: float | None = None
    rain_intensity: float = Field(default=0.0, ge=0.0, le=1.0)
    rain_particle_count: int = Field(default=32, ge=0, le=512)
    cdl_slope: tuple[float, float, float] = (1.0, 1.0, 1.0)
    cdl_offset: tuple[float, float, float] = (0.0, 0.0, 0.0)
    cdl_power: tuple[float, float, float] = (1.0, 1.0, 1.0)
    cdl_saturation: float = Field(default=1.0, ge=0.0)

    def to_spec(self) -> CounterfactualInterventionSpec:
        raw = self.timestamp_q.strip()
        if not _FRACTION_RE.fullmatch(raw):
            raise PlaygroundMarketplaceApiError(
                f"timestamp_q must be an exact fraction like '3/2', got {raw!r}"
            )
        try:
            timestamp = Fraction(raw)
        except (ValueError, ZeroDivisionError) as exc:
            raise PlaygroundMarketplaceApiError(
                f"timestamp_q must be an exact fraction like '3/2', got {raw!r}"
            ) from exc
        return CounterfactualInterventionSpec(
            intervention_id=self.intervention_id,
            timestamp_q=timestamp,
            key_light_azimuth_deg=self.key_light_azimuth_deg,
            anamorphic_squeeze=self.anamorphic_squeeze,
            fog_anisotropy_g=self.fog_anisotropy_g,
            target_staging_proxemics_m=self.target_staging_proxemics_m,
            camera_obstacle_pos=self.camera_obstacle_pos,
            inverse_target_t60_sec=self.inverse_target_t60_sec,
            rain_intensity=self.rain_intensity,
            rain_particle_count=self.rain_particle_count,
            cdl_slope=self.cdl_slope,
            cdl_offset=self.cdl_offset,
            cdl_power=self.cdl_power,
            cdl_saturation=self.cdl_saturation,
        )


class EvaluateCounterfactualsIn(BaseModel):
    """Bounded evaluation request: 1-3 branches, small deterministic render."""

    model_config = ConfigDict(extra="forbid")

    specs: list[InterventionSpecIn] = Field(min_length=1, max_length=3)
    project_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
    side: int = Field(default=48, ge=16, le=128)
    frames: int = Field(default=8, ge=1, le=32)
    fps: int = Field(default=8, ge=1, le=30)


class PassportVerifyIn(BaseModel):
    """Artifacts addressed relative to the configured output root — never absolute paths."""

    model_config = ConfigDict(extra="forbid")

    passport_name: str = Field(min_length=1, max_length=512)
    mp4_name: str = Field(min_length=1, max_length=512)


def _unavailable(detail: str) -> HTTPException:
    return HTTPException(status_code=503, detail=detail)


def _require_key() -> bytes:
    try:
        return playground_marketplace_signing_key()
    except PlaygroundMarketplaceApiError as exc:
        raise _unavailable(str(exc)) from exc


def _require_output_root() -> Path:
    root = playground_marketplace_output_root()
    if root is None:
        raise _unavailable(f"{ENV_OUTPUT_ROOT} is not set")
    return root


def _as_output_relative(output_root: Path, raw: str) -> str:
    candidate = Path(raw)
    try:
        rel = candidate.resolve(strict=False).relative_to(output_root.resolve(strict=False))
        return rel.as_posix()
    except ValueError:
        return candidate.name


def _confined_artifact(output_root: Path, rel: str) -> Path:
    raw = rel.strip()
    if not raw or raw.startswith(("/", "\\")) or "\\" in raw:
        raise HTTPException(status_code=400, detail="invalid artifact name")
    if not _ARTIFACT_REL_RE.fullmatch(raw) or any(part == ".." for part in raw.split("/")):
        raise HTTPException(status_code=400, detail="invalid artifact name")
    root_real = output_root.resolve(strict=False)
    target = (root_real / raw).resolve(strict=False)
    if target != root_real and root_real not in target.parents:
        raise HTTPException(status_code=400, detail="artifact escapes the output root")
    if target.is_symlink() or not target.is_file():
        raise HTTPException(status_code=404, detail="artifact not found")
    return target


def _revision_rows(db_path: Path, project_id: str) -> list[dict[str, Any]]:
    if not db_path.is_file() or db_path.is_symlink():
        return []
    uri = f"file:{db_path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        rows = conn.execute(
            "SELECT revision_id, project_id, base_universe_id, branch_universe_ids_json,"
            " passport_sha256, mp4_sha256, created_at_utc"
            " FROM playground_revisions WHERE project_id = ? ORDER BY created_at_utc ASC",
            (project_id,),
        ).fetchall()
    finally:
        conn.close()
    out: list[dict[str, Any]] = []
    for row in rows:
        out.append(
            {
                "revision_id": str(row[0]),
                "project_id": str(row[1]),
                "base_universe_id": str(row[2]),
                "branch_universe_ids": json.loads(str(row[3])),
                "passport_sha256": str(row[4]),
                "mp4_sha256": str(row[5]),
                "created_at_utc": str(row[6]),
            }
        )
    return out


# --------------------------------------------------------------------------- #
# HTTP surface: /api/playground-marketplace (all routes authenticated)
# --------------------------------------------------------------------------- #

router = APIRouter(
    prefix="/api/playground-marketplace",
    tags=["playground-marketplace"],
    dependencies=[Depends(require_studio_caller)],
    # AF-1: authenticate before the body is parsed (401 before 422).
    route_class=auth_first_route_class(authenticate_studio_caller),
)


@router.get("/health")
def health() -> dict[str, Any]:
    catalog = get_marketplace_catalog()
    packs = catalog.list_packs()
    return {
        "status": "ok",
        "packs": len(packs),
        "assets": sum(len(p.assets) for p in packs),
        "device_root_configured": playground_marketplace_device_root() is not None,
        "output_root_configured": playground_marketplace_output_root() is not None,
    }


@router.get("/catalog")
def catalog_summary() -> dict[str, Any]:
    return get_marketplace_catalog().to_catalog_summary()


@router.get("/packs/{pack_id}")
def pack_detail(pack_id: str) -> dict[str, Any]:
    catalog = get_marketplace_catalog()
    try:
        bundle = catalog.get_pack(pack_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="appearance pack not found") from None
    payload: dict[str, Any] = bundle.to_dict()
    return payload


@router.get("/packs/{pack_id}/assets/{asset_id}/bytes")
def asset_bytes(
    pack_id: str,
    asset_id: str,
    range_header: str | None = Header(default=None, alias="Range"),
) -> Response:
    catalog = get_marketplace_catalog()
    try:
        bundle = catalog.get_pack(pack_id)
        asset = bundle.get_asset(asset_id)
        full = catalog.get_hydrated_bytes(pack_id, asset_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="appearance asset not found") from None

    base_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-store",
        "X-Content-Sha256": asset.content_hash,
    }
    if range_header is None:
        return Response(
            content=full,
            status_code=200,
            headers={**base_headers, "Content-Length": str(len(full))},
            media_type="application/octet-stream",
        )
    try:
        chunk = _get_streamer().stream_range(pack_id, asset_id, range_header)
    except RangeNotSatisfiableError as exc:
        return Response(
            content=b"",
            status_code=416,
            headers={"Content-Range": f"bytes */{exc.total_size}", "Accept-Ranges": "bytes"},
        )
    return Response(
        content=chunk.payload,
        status_code=206,
        headers={
            **base_headers,
            "Content-Range": chunk.content_range,
            "Content-Length": str(len(chunk.payload)),
            "X-Slice-Sha256": chunk.slice_sha256,
        },
        media_type="application/octet-stream",
    )


@router.get("/device/gate")
def device_gate() -> dict[str, Any]:
    device_root = playground_marketplace_device_root()
    if device_root is None:
        raise _unavailable(f"{ENV_DEVICE_ROOT} is not set")
    try:
        quota = playground_marketplace_quota_bytes()
    except PlaygroundMarketplaceApiError as exc:
        raise _unavailable(str(exc)) from exc
    gate = PubgStyleDeviceResourceGate(
        device_root=device_root,
        catalog=get_marketplace_catalog(),
        quota_limit_bytes=quota,
    )
    return gate.inspect_device_gate().to_dict()


@router.get("/revisions")
def revisions(
    project_id: str = Query(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$", max_length=128),
) -> dict[str, Any]:
    output_root = _require_output_root()
    db_path = output_root / "playground_revisions.sqlite3"
    return {"project_id": project_id, "revisions": _revision_rows(db_path, project_id)}


@router.post("/evaluate")
def evaluate_counterfactuals_route(body: EvaluateCounterfactualsIn) -> dict[str, Any]:
    output_root = _require_output_root()
    key = _require_key()
    try:
        specs = tuple(spec.to_spec() for spec in body.specs)
    except PlaygroundMarketplaceApiError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        with PrometheusStudioProductBridge(
            output_root,
            signing_key=key,
            project_id=body.project_id or DEFAULT_API_PROJECT_ID,
        ) as bridge:
            base = bridge.create_base_universe()
            report = bridge.evaluate_counterfactuals(
                base.universe_id,
                specs,
                side=body.side,
                frames=body.frames,
                fps=body.fps,
            )
    except BridgeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "status": "SEALED",
        "base_universe_id": report.base_universe_id,
        "branch_universe_ids": list(report.branch_universe_ids),
        "revision_id": report.revision_id,
        "receipts": [receipt.to_dict() for receipt in report.receipts],
        "artifacts": {
            "mp4": _as_output_relative(output_root, report.mp4_path),
            "wav": _as_output_relative(output_root, report.wav_path),
            "png": _as_output_relative(output_root, report.png_path),
            "passport": _as_output_relative(output_root, report.passport.passport_path),
        },
        "output_sha256": report.passport.output_sha256,
        "output_size_bytes": report.passport.output_size_bytes,
        "passport_verifier_status": report.passport.verifier_status,
        "port_hamiltonian_passive": report.port_hamiltonian_passive,
        "nash_is_nash": report.nash_is_nash,
        "camera_geodesic_distance": report.camera_geodesic_distance,
        "adjoint_jacobian_norm": report.adjoint_jacobian_norm,
        "episode_causality_status": report.episode_causality_status,
    }


@router.post("/passport/verify")
def passport_verify_route(body: PassportVerifyIn) -> dict[str, str]:
    output_root = _require_output_root()
    key = _require_key()
    passport = _confined_artifact(output_root, body.passport_name)
    mp4 = _confined_artifact(output_root, body.mp4_name)
    status = verify_passport_and_quarantine(
        passport_path=passport,
        mp4_path=mp4,
        signing_key=key,
        quarantine_dir=output_root / "quarantine",
    )
    return {"status": status}


# --------------------------------------------------------------------------- #
# CLI: python -m nexus_ai_agent.creative.playground_marketplace.studio_api_and_l4_verifier
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="PUBG-style appearance marketplace L4 (SURFACE_PROVEN) verifier",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    verify_cmd = sub.add_parser("verify", help="run the end-to-end L4 acceptance chain")
    verify_cmd.add_argument("--workspace", type=Path, required=True)
    verify_cmd.add_argument("--signing-key-env", default=ENV_SIGNING_KEY)
    args = parser.parse_args(argv)
    if args.command == "verify":
        raw = os.environ.get(args.signing_key_env, "")
        if len(raw.encode("utf-8")) < MIN_SIGNING_KEY_BYTES:
            print(
                json.dumps(
                    {
                        "schema": VERIFICATION_SCHEMA,
                        "passed": False,
                        "error": f"{args.signing_key_env} must be set and at least "
                        f"{MIN_SIGNING_KEY_BYTES} bytes",
                    }
                )
            )
            return 2
        report = verify_playground_marketplace_l4(
            workspace=args.workspace,
            signing_key=raw,
        )
        json.dump(report.to_dict(), sys.stdout, indent=2, sort_keys=True)
        sys.stdout.write("\n")
        return 0 if report.passed else 1
    return 2  # pragma: no cover - argparse enforces a known command


if __name__ == "__main__":
    raise SystemExit(main())
