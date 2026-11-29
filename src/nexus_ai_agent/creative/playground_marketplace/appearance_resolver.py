"""Wave 3: Fail-Closed AI AppearanceAssetResolver & Real-Compute MORPHEUS + Portrait Synthesizer.

Implements:
* ``AppearanceCreativeIntent``, ``SignedDeviceAssetHandoffToken``,
  ``TypedAppearanceAssetRef``, and ``AppearanceResolutionResult``.
* ``AppearanceAssetResolver``: fail-closed resolution querying ONLY packs in
  ``DevicePackInstallState.ACTIVE``, re-verifying CAS SHA-256 + RFC 6962 Merkle
  inclusion proofs + rig compatibility + active license + signed device handoff
  tokens (via constant-time ``hmac.compare_digest``), and pinning active render
  leases.
* ``MorpheusPortraitAppearanceSynthesizer``: real-compute multi-physics pixel
  synthesis across:
  - Physics Model A: Kubelka-Munk two-flux multi-layer makeup optics ($K(\lambda)$,
    $S(\lambda)$, hyperbolic reflectance $R_{KM}$ & transmittance $T_{KM}$,
    infinite inter-reflection composite over base skin + Fresnel gloss).
  - Physics Model B: Discrete Cosserat strand construction + Marschner dual-cone
    hair fiber scattering ($R$ at $-2\alpha$, $TT$ at $+\alpha$, $TRT$ at
    $+3\alpha$ with eumelanin/pheomelanin $\sigma_a(\lambda)$).
  - Physics Model C: Spectral skin chromophore subsurface scattering
    ($\mu_a(\lambda)$ over Eumelanin, Pheomelanin, $\text{HbO}_2$, $\text{Hb}$ +
    separable dipole diffusion convolution + tangent-space micro-pore normals).
  - Physics Model D: Wave-optics Airy thin-film iridescence + Estevez-Kulla
    Charlie microfiber sheen BRDF.
  - Physics Model E: Hydrated ASC-CDL + trilinear 3D Cube LUT grading.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final, cast

import numpy as np
from numpy.typing import NDArray

from nexus_ai_agent.creative.chronos.weather_and_grading import (
    apply_asc_cdl_and_3d_lut,
    parse_cube_lut,
)
from nexus_ai_agent.creative.morpheus.cosserat_hair_marschner_brdf import (
    HairMaterialProperties,
    build_cosserat_hair_strand,
    evaluate_marschner_brdf,
)
from nexus_ai_agent.creative.morpheus.iridescence_microfiber_cloth_brdf import (
    MicrofiberSheenProperties,
    ThinFilmProperties,
    evaluate_airy_thin_film_reflectance,
    evaluate_cloth_iridescent_sheen_brdf,
)
from nexus_ai_agent.creative.morpheus.spectral_skin_chromophore_sss import (
    ChromophoreProperties,
    convolve_separable_sss_screen_buffer,
    evaluate_skin_chromophore_profile,
)
from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
    APPEARANCE_ASSET_ID_RE,
    FACIAL_CARDS_MAGIC,
    HAIR_BUNDLE_MAGIC,
    SHA256_HEX_RE,
    AppearanceAssetDescriptor,
    AppearanceCategory,
    AppearanceSubcategory,
    RenderProfileKind,
    unpack_cinematic_3d_lut_v2,
    unpack_cosserat_hair_bundle_v2,
    unpack_facial_hair_lash_cards_v2,
    unpack_kubelka_munk_makeup_atlas_v2,
    unpack_skin_chromophore_pore_v2,
    unpack_wardrobe_brdf_lut_v2,
    verify_merkle_inclusion_proof,
)
from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
    CorruptPackError,
    DevicePackInstallState,
    DevicePwaPackInstaller,
)
from nexus_ai_agent.nagar.ibpc.approval_mac import KeyProvider
from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme

__all__ = [
    "RESIDENCY_MODES",
    "AppearanceCreativeIntent",
    "AppearanceResolutionError",
    "AppearanceResolutionResult",
    "AppearanceAssetResolver",
    "AppearanceSynthesisError",
    "AppearanceSynthesisOutput",
    "MorpheusPortraitAppearanceSynthesizer",
    "SignedDeviceAssetHandoffToken",
    "TypedAppearanceAssetRef",
    "evaluate_kubelka_munk_layer",
]

FloatArray = NDArray[np.float64]

RESIDENCY_MODES: Final[frozenset[str]] = frozenset(
    {"DEVICE_OPFS", "SERVER_CAS", "SIGNED_UPLOAD_HANDOFF"}
)
_HANDOFF_DOMAIN: Final[bytes] = b"NAGAR/DEVICE_ASSET_HANDOFF/v1\x00"

# Spectral molar/specific absorption baselines for hair keratin (R=650, G=550, B=450 nm)
_EUMELANIN_SIGMA_RGB: Final[FloatArray] = np.array([0.42, 0.78, 1.45], dtype=np.float64)
_PHEOMELANIN_SIGMA_RGB: Final[FloatArray] = np.array([0.14, 0.56, 1.32], dtype=np.float64)


class AppearanceResolutionError(ValueError):
    """Typed error for malformed creative appearance intent or handoff tokens."""


class AppearanceSynthesisError(ValueError):
    """Typed fail-closed error for invalid frames, masks, or unverified asset refs."""


def _require_clean_token(name: str, value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AppearanceResolutionError(f"{name} must be a non-empty string")
    if "/" in value or "\\" in value or ".." in value or "\x00" in value:
        raise AppearanceResolutionError(f"{name} forbids path separators or traversal: {value!r}")
    return value


# --------------------------------------------------------------------------- #
# Creative Intent, Signed Handoff Token & Typed Asset Reference
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class AppearanceCreativeIntent:
    """Immutable AI creative request for appearance assets."""

    intent_id: str
    project_id: str
    base_revision_id: str
    target_rig: str
    requested_categories: tuple[AppearanceCategory, ...] = ()
    requested_subcategories: tuple[AppearanceSubcategory, ...] = ()
    preferred_asset_ids: tuple[str, ...] = ()
    style_tags: tuple[str, ...] = ()
    residency_mode: str = "SERVER_CAS"

    def __post_init__(self) -> None:
        _require_clean_token("intent_id", self.intent_id)
        _require_clean_token("project_id", self.project_id)
        _require_clean_token("base_revision_id", self.base_revision_id)
        _require_clean_token("target_rig", self.target_rig)
        if self.residency_mode not in RESIDENCY_MODES:
            raise AppearanceResolutionError(
                f"residency_mode must be one of {sorted(RESIDENCY_MODES)}, "
                f"got {self.residency_mode!r}"
            )
        if not isinstance(self.requested_categories, tuple) or not all(
            isinstance(c, AppearanceCategory) for c in self.requested_categories
        ):
            raise AppearanceResolutionError(
                "requested_categories must be a tuple of AppearanceCategory"
            )
        if not isinstance(self.requested_subcategories, tuple) or not all(
            isinstance(s, AppearanceSubcategory) for s in self.requested_subcategories
        ):
            raise AppearanceResolutionError(
                "requested_subcategories must be a tuple of AppearanceSubcategory"
            )
        if not isinstance(self.preferred_asset_ids, tuple):
            raise AppearanceResolutionError("preferred_asset_ids must be a tuple")
        for aid in self.preferred_asset_ids:
            _require_clean_token("preferred_asset_id", aid)
            if not APPEARANCE_ASSET_ID_RE.fullmatch(aid):
                raise AppearanceResolutionError(f"invalid preferred_asset_id format: {aid!r}")
        if not isinstance(self.style_tags, tuple) or not all(
            isinstance(t, str) and bool(t.strip()) for t in self.style_tags
        ):
            raise AppearanceResolutionError("style_tags must be a tuple of non-empty strings")

    def to_dict(self) -> dict[str, Any]:
        return {
            "intent_id": self.intent_id,
            "project_id": self.project_id,
            "base_revision_id": self.base_revision_id,
            "target_rig": self.target_rig,
            "requested_categories": [c.value for c in self.requested_categories],
            "requested_subcategories": [s.value for s in self.requested_subcategories],
            "preferred_asset_ids": list(self.preferred_asset_ids),
            "style_tags": list(self.style_tags),
            "residency_mode": self.residency_mode,
        }


@dataclass(frozen=True)
class SignedDeviceAssetHandoffToken:
    """Cryptographic proof that a mobile PWA client authorized/uploaded exact CAS hashes."""

    token_id: str
    project_id: str
    base_revision_id: str
    authorized_hashes: tuple[str, ...]
    key_id: str
    expires_at_epoch_s: int
    hmac_signature: str

    def __post_init__(self) -> None:
        _require_clean_token("token_id", self.token_id)
        _require_clean_token("project_id", self.project_id)
        _require_clean_token("base_revision_id", self.base_revision_id)
        _require_clean_token("key_id", self.key_id)
        if isinstance(self.expires_at_epoch_s, bool) or not isinstance(
            self.expires_at_epoch_s, int
        ):
            raise AppearanceResolutionError("expires_at_epoch_s must be an int")
        if not self.authorized_hashes or not all(
            isinstance(h, str) and bool(SHA256_HEX_RE.fullmatch(h)) for h in self.authorized_hashes
        ):
            raise AppearanceResolutionError("authorized_hashes must be non-empty 64-hex digests")
        if not isinstance(self.hmac_signature, str) or not SHA256_HEX_RE.fullmatch(
            self.hmac_signature
        ):
            raise AppearanceResolutionError("hmac_signature must be 64-hex digest")

    def _unsigned_payload(self) -> dict[str, Any]:
        return {
            "schema": "nagar.device.asset_handoff.v1",
            "token_id": self.token_id,
            "project_id": self.project_id,
            "base_revision_id": self.base_revision_id,
            "authorized_hashes": sorted(set(self.authorized_hashes)),
            "key_id": self.key_id,
            "expires_at_epoch_s": self.expires_at_epoch_s,
        }

    @classmethod
    def issue(
        cls,
        *,
        token_id: str,
        project_id: str,
        base_revision_id: str,
        authorized_hashes: Sequence[str],
        key_ring: KeyProvider,
        expires_at_epoch_s: int,
    ) -> SignedDeviceAssetHandoffToken:
        ordered = tuple(sorted(set(authorized_hashes)))
        key_id = key_ring.active_key_id
        key_mat = key_ring.key(key_id).material
        body = {
            "schema": "nagar.device.asset_handoff.v1",
            "token_id": token_id,
            "project_id": project_id,
            "base_revision_id": base_revision_id,
            "authorized_hashes": list(ordered),
            "key_id": key_id,
            "expires_at_epoch_s": expires_at_epoch_s,
        }
        sig = hmac.new(
            key_mat,
            _HANDOFF_DOMAIN
            + canonicalization.canonical_bytes(body, CanonicalizationScheme.JCS_RFC8785_V2),
            hashlib.sha256,
        ).hexdigest()
        return cls(
            token_id=token_id,
            project_id=project_id,
            base_revision_id=base_revision_id,
            authorized_hashes=ordered,
            key_id=key_id,
            expires_at_epoch_s=expires_at_epoch_s,
            hmac_signature=sig,
        )

    def verify(
        self,
        key_ring: KeyProvider,
        *,
        project_id: str,
        base_revision_id: str,
        required_hashes: Sequence[str],
        now_epoch_s: int | None = None,
    ) -> bool:
        now_ts = int(time.time()) if now_epoch_s is None else now_epoch_s
        if now_ts >= self.expires_at_epoch_s:
            return False
        if not hmac.compare_digest(self.project_id, project_id):
            return False
        if not hmac.compare_digest(self.base_revision_id, base_revision_id):
            return False
        if not set(required_hashes).issubset(set(self.authorized_hashes)):
            return False
        try:
            key_mat = key_ring.key(self.key_id).material
        except Exception:
            return False
        expected_sig = hmac.new(
            key_mat,
            _HANDOFF_DOMAIN
            + canonicalization.canonical_bytes(
                self._unsigned_payload(), CanonicalizationScheme.JCS_RFC8785_V2
            ),
            hashlib.sha256,
        ).hexdigest()
        return hmac.compare_digest(expected_sig, self.hmac_signature)


@dataclass(frozen=True)
class TypedAppearanceAssetRef:
    """Immutable, Merkle-verified, lease-pinned token authorizing one asset in a render."""

    asset_id: str
    pack_id: str
    version: str
    content_hash: str
    merkle_root: str
    merkle_proof: tuple[tuple[str, str], ...]
    license_id: str
    render_profile: RenderProfileKind
    compatible_rig: str
    lease_id: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "pack_id": self.pack_id,
            "version": self.version,
            "content_hash": self.content_hash,
            "merkle_root": self.merkle_root,
            "merkle_proof": [[d, h] for d, h in self.merkle_proof],
            "license_id": self.license_id,
            "render_profile": self.render_profile.value,
            "compatible_rig": self.compatible_rig,
            "lease_id": self.lease_id,
        }


@dataclass(frozen=True)
class AppearanceResolutionResult:
    """Structured fail-closed outcome of resolving an AI AppearanceCreativeIntent."""

    status: str
    intent_id: str
    resolved_refs: tuple[TypedAppearanceAssetRef, ...]
    missing_pack_ids: tuple[str, ...]
    detail: str

    @property
    def ok(self) -> bool:
        return self.status == "RESOLVED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "ok": self.ok,
            "intent_id": self.intent_id,
            "resolved_refs": [r.to_dict() for r in self.resolved_refs],
            "missing_pack_ids": list(self.missing_pack_ids),
            "detail": self.detail,
        }


# --------------------------------------------------------------------------- #
# Fail-Closed AppearanceAssetResolver
# --------------------------------------------------------------------------- #


class AppearanceAssetResolver:
    """Resolves AI creative intent strictly against ACTIVE verified packs in OPFS/CAS."""

    def __init__(
        self,
        installer: DevicePwaPackInstaller,
        *,
        allowed_licenses: frozenset[str] = frozenset({"NAGAR-STUDIO-COMMERCIAL-V1"}),
        execution_locus: str = "SERVER",
        lease_ttl_seconds: int = 300,
    ) -> None:
        if execution_locus not in ("DEVICE", "SERVER"):
            raise AppearanceResolutionError(
                f"execution_locus must be 'DEVICE' or 'SERVER', got {execution_locus!r}"
            )
        self._installer = installer
        self._allowed_licenses = allowed_licenses
        self._execution_locus = execution_locus
        self._lease_ttl_seconds = lease_ttl_seconds

    def resolve(
        self,
        intent: AppearanceCreativeIntent,
        *,
        handoff_token: SignedDeviceAssetHandoffToken | None = None,
        now_epoch_s: int | None = None,
    ) -> AppearanceResolutionResult:
        catalog = self._installer.catalog
        selected: list[AppearanceAssetDescriptor] = []
        seen_ids: set[str] = set()

        # 1. Explicit preferred_asset_ids (+ transitive dependencies)
        for aid in intent.preferred_asset_ids:
            try:
                _bundle, desc = catalog.find_asset(aid)
            except KeyError:
                return AppearanceResolutionResult(
                    status="BLOCKED_NO_MATCHING_ASSETS",
                    intent_id=intent.intent_id,
                    resolved_refs=(),
                    missing_pack_ids=(),
                    detail=f"Unknown catalog asset_id {aid!r}",
                )
            if desc.asset_id not in seen_ids:
                selected.append(desc)
                seen_ids.add(desc.asset_id)
            for dep_id in desc.dependencies:
                if dep_id not in seen_ids:
                    _dep_b, dep_desc = catalog.find_asset(dep_id)
                    selected.append(dep_desc)
                    seen_ids.add(dep_desc.asset_id)

        # 2. Subcategory matches
        for subcat in intent.requested_subcategories:
            matches = catalog.filter_assets(subcategory=subcat)
            if matches and matches[0].asset_id not in seen_ids:
                selected.append(matches[0])
                seen_ids.add(matches[0].asset_id)

        # 3. Category matches (prefer ACTIVE packs first if multiple packs cover a category)
        for cat in intent.requested_categories:
            if any(d.category is cat for d in selected):
                continue
            cat_matches = catalog.filter_assets(category=cat)
            active_first = sorted(
                cat_matches,
                key=lambda d: (
                    0 if self._installer.get_active_pack_record(d.pack_id) is not None else 1,
                    d.asset_id,
                ),
            )
            if active_first and active_first[0].asset_id not in seen_ids:
                selected.append(active_first[0])
                seen_ids.add(active_first[0].asset_id)

        if not selected:
            return AppearanceResolutionResult(
                status="BLOCKED_NO_MATCHING_ASSETS",
                intent_id=intent.intent_id,
                resolved_refs=(),
                missing_pack_ids=(),
                detail="No catalog assets matched the creative intent",
            )

        # 4. Fail-closed ACTIVE pack gate
        missing_packs: set[str] = set()
        for desc in selected:
            active_rec = self._installer.get_active_pack_record(desc.pack_id)
            if active_rec is None or active_rec.state is not DevicePackInstallState.ACTIVE:
                missing_packs.add(desc.pack_id)
        if missing_packs:
            ordered_missing = tuple(sorted(missing_packs))
            return AppearanceResolutionResult(
                status="BLOCKED_PACK_NOT_INSTALLED",
                intent_id=intent.intent_id,
                resolved_refs=(),
                missing_pack_ids=ordered_missing,
                detail=f"Required appearance pack(s) not ACTIVE: {ordered_missing}",
            )

        # 5. Rig & license gate
        for desc in selected:
            if intent.target_rig not in desc.compatible_rigs:
                return AppearanceResolutionResult(
                    status="BLOCKED_RIG_INCOMPATIBLE",
                    intent_id=intent.intent_id,
                    resolved_refs=(),
                    missing_pack_ids=(),
                    detail=(
                        f"Asset {desc.asset_id} does not support rig {intent.target_rig!r} "
                        f"(compatible: {desc.compatible_rigs})"
                    ),
                )
            if desc.license_id not in self._allowed_licenses:
                return AppearanceResolutionResult(
                    status="BLOCKED_LICENSE_INACTIVE",
                    intent_id=intent.intent_id,
                    resolved_refs=(),
                    missing_pack_ids=(),
                    detail=f"License {desc.license_id!r} is not active for {desc.asset_id}",
                )

        # 6. CAS SHA-256 & RFC 6962 Merkle proof re-verification
        verified_proofs: dict[str, tuple[tuple[str, str], ...]] = {}
        for desc in selected:
            bundle = catalog.get_pack(desc.pack_id)
            active_rec = self._installer.get_active_pack_record(desc.pack_id)
            assert active_rec is not None
            try:
                _ = self._installer.read_verified_cas_blob(desc.content_hash)
                proof = bundle.build_merkle_inclusion_proof(desc.asset_id)
            except (CorruptPackError, KeyError) as exc:
                return AppearanceResolutionResult(
                    status="BLOCKED_ASSET_INTEGRITY_FAILURE",
                    intent_id=intent.intent_id,
                    resolved_refs=(),
                    missing_pack_ids=(),
                    detail=f"CAS integrity failure for {desc.asset_id}: {exc}",
                )
            if not hmac.compare_digest(active_rec.merkle_root, bundle.merkle_root) or not (
                verify_merkle_inclusion_proof(
                    desc.asset_id, desc.content_hash, active_rec.merkle_root, proof
                )
            ):
                return AppearanceResolutionResult(
                    status="BLOCKED_ASSET_INTEGRITY_FAILURE",
                    intent_id=intent.intent_id,
                    resolved_refs=(),
                    missing_pack_ids=(),
                    detail=f"RFC 6962 Merkle proof invalid for {desc.asset_id}",
                )
            verified_proofs[desc.asset_id] = proof

        # 7. Device-to-Server Residency Handoff Gate
        if self._execution_locus == "SERVER" and intent.residency_mode in (
            "DEVICE_OPFS",
            "SIGNED_UPLOAD_HANDOFF",
        ):
            required_hashes = [d.content_hash for d in selected]
            if handoff_token is None or not handoff_token.verify(
                catalog.key_ring,
                project_id=intent.project_id,
                base_revision_id=intent.base_revision_id,
                required_hashes=required_hashes,
                now_epoch_s=now_epoch_s,
            ):
                return AppearanceResolutionResult(
                    status="BLOCKED_HANDOFF_TOKEN_REQUIRED",
                    intent_id=intent.intent_id,
                    resolved_refs=(),
                    missing_pack_ids=(),
                    detail="Server render of DEVICE_OPFS assets requires verified handoff token",
                )

        # 8. Acquire render leases & mint TypedAppearanceAssetRef tokens
        leases_by_pack: dict[str, str] = {}
        refs: list[TypedAppearanceAssetRef] = []
        for desc in selected:
            active_rec = self._installer.get_active_pack_record(desc.pack_id)
            assert active_rec is not None
            if desc.pack_id not in leases_by_pack:
                lease = self._installer.acquire_render_lease(
                    desc.pack_id,
                    active_rec.version,
                    lease_owner=f"intent:{intent.intent_id}",
                    ttl_seconds=self._lease_ttl_seconds,
                    now_epoch_s=now_epoch_s,
                )
                leases_by_pack[desc.pack_id] = lease.lease_id
            refs.append(
                TypedAppearanceAssetRef(
                    asset_id=desc.asset_id,
                    pack_id=desc.pack_id,
                    version=active_rec.version,
                    content_hash=desc.content_hash,
                    merkle_root=active_rec.merkle_root,
                    merkle_proof=verified_proofs[desc.asset_id],
                    license_id=desc.license_id,
                    render_profile=desc.render_profile,
                    compatible_rig=intent.target_rig,
                    lease_id=leases_by_pack[desc.pack_id],
                )
            )

        return AppearanceResolutionResult(
            status="RESOLVED",
            intent_id=intent.intent_id,
            resolved_refs=tuple(refs),
            missing_pack_ids=(),
            detail=f"Resolved {len(refs)} verified appearance asset(s)",
        )


# --------------------------------------------------------------------------- #
# Real-Compute MORPHEUS + Portrait Multi-Physics Appearance Synthesizer
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class AppearanceSynthesisOutput:
    """Output frame and physical invariants from MORPHEUS + Portrait appearance synthesis."""

    synthesized_frame_rgb: FloatArray
    km_energy_bounded: bool
    marschner_lobe_energy: float
    sss_chromophore_delta_e: float
    airy_reflectance_bounded: bool
    psnr_vs_base_db: float
    consumed_assets: tuple[TypedAppearanceAssetRef, ...]


def evaluate_kubelka_munk_layer(
    base_skin_rgb: FloatArray,
    k_rgb: FloatArray,
    s_rgb: FloatArray,
    thickness_d: float,
) -> tuple[FloatArray, FloatArray, FloatArray]:
    """Exact two-flux Kubelka-Munk pigment layer reflectance, transmittance, and composite.

    For each spectral band c in {R, G, B}:
        a_c = 1 + K_c / S_c,  b_c = sqrt(a_c^2 - 1)
        R_KM,c(d) = 1 / (a_c + b_c * coth(b_c * S_c * d))
                  = sinh(u_c) / (a_c * sinh(u_c) + b_c * cosh(u_c))
        T_KM,c(d) = b_c / (a_c * sinh(u_c) + b_c * cosh(u_c))
        R_comp,c  = R_KM,c + (T_KM,c^2 * R_skin,c) / (1 - R_KM,c * R_skin,c)
    """
    s_safe = np.maximum(s_rgb, 1e-6)
    k_safe = np.maximum(k_rgb, 1e-6)
    a_c = 1.0 + (k_safe / s_safe)
    b_c = np.sqrt(np.maximum(a_c * a_c - 1.0, 1e-12))
    u_c = np.clip(b_c * s_safe * max(thickness_d, 1e-6), 1e-8, 25.0)
    sinh_u = np.sinh(u_c)
    cosh_u = np.cosh(u_c)
    denom = np.maximum(a_c * sinh_u + b_c * cosh_u, 1e-12)
    r_km = sinh_u / denom
    t_km = b_c / denom

    r_skin = np.clip(base_skin_rgb, 0.0, 1.0)
    inter_denom = np.maximum(1.0 - r_km * r_skin, 1e-9)
    r_composite = r_km + (t_km * t_km * r_skin) / inter_denom
    return (
        np.asarray(r_km, dtype=np.float64),
        np.asarray(t_km, dtype=np.float64),
        np.asarray(np.clip(r_composite, 0.0, 1.0), dtype=np.float64),
    )


def _resample_nearest_grid(grid: FloatArray, target_h: int, target_w: int) -> FloatArray:
    src_h, src_w = grid.shape[0], grid.shape[1]
    if src_h == target_h and src_w == target_w:
        return grid
    y_idx = np.minimum((np.arange(target_h) * src_h) // target_h, src_h - 1)
    x_idx = np.minimum((np.arange(target_w) * src_w) // target_w, src_w - 1)
    return np.asarray(grid[np.ix_(y_idx, x_idx)], dtype=np.float64)


class MorpheusPortraitAppearanceSynthesizer:
    """Executes real Kubelka-Munk, Marschner/Cosserat, Spectral SSS & Airy/Charlie optics."""

    def __init__(self, installer: DevicePwaPackInstaller) -> None:
        self._installer = installer

    def _validate_inputs(
        self,
        frame_rgb: FloatArray,
        face_mask: FloatArray,
        hair_mask: FloatArray,
        wardrobe_mask: FloatArray | None,
    ) -> tuple[int, int]:
        if (
            frame_rgb.ndim != 3
            or frame_rgb.shape[2] != 3
            or frame_rgb.shape[0] < 2
            or frame_rgb.shape[1] < 2
            or frame_rgb.dtype != np.float64
        ):
            raise AppearanceSynthesisError(
                "frame_rgb must be float64 array of shape (H>=2, W>=2, 3)"
            )
        if np.any(~np.isfinite(frame_rgb)) or np.any(frame_rgb < 0.0) or np.any(frame_rgb > 1.0):
            raise AppearanceSynthesisError("frame_rgb must be finite and within [0.0, 1.0]")
        h, w = int(frame_rgb.shape[0]), int(frame_rgb.shape[1])
        for name, mask in (("face_mask", face_mask), ("hair_mask", hair_mask)):
            if mask.shape != (h, w) or np.any(~np.isfinite(mask)):
                raise AppearanceSynthesisError(f"{name} must be finite with shape {(h, w)}")
            if np.any(mask < 0.0) or np.any(mask > 1.0):
                raise AppearanceSynthesisError(f"{name} values must be within [0.0, 1.0]")
        if wardrobe_mask is not None and (
            wardrobe_mask.shape != (h, w)
            or np.any(~np.isfinite(wardrobe_mask))
            or np.any(wardrobe_mask < 0.0)
            or np.any(wardrobe_mask > 1.0)
        ):
            raise AppearanceSynthesisError(
                f"wardrobe_mask must be finite in [0.0, 1.0] with shape {(h, w)}"
            )
        return h, w

    def _load_verified_asset_bytes(self, ref: TypedAppearanceAssetRef) -> bytes:
        active_rec = self._installer.get_active_pack_record(ref.pack_id)
        if (
            active_rec is None
            or active_rec.state is not DevicePackInstallState.ACTIVE
            or active_rec.version != ref.version
        ):
            raise AppearanceSynthesisError(
                f"Refused synthesis: pack {ref.pack_id}@{ref.version} is not ACTIVE"
            )
        if not self._installer.has_active_lease(ref.pack_id, ref.version):
            raise AppearanceSynthesisError(
                f"Refused synthesis: pack {ref.pack_id}@{ref.version} has no active render lease"
            )
        if not verify_merkle_inclusion_proof(
            ref.asset_id, ref.content_hash, active_rec.merkle_root, ref.merkle_proof
        ):
            raise AppearanceSynthesisError(
                f"Refused synthesis: Merkle inclusion proof invalid for {ref.asset_id}"
            )
        try:
            return self._installer.read_verified_cas_blob(ref.content_hash)
        except CorruptPackError as exc:
            raise AppearanceSynthesisError(
                f"CAS verification failed for {ref.asset_id}: {exc}"
            ) from exc

    def synthesize(
        self,
        frame_rgb: FloatArray,
        face_mask: FloatArray,
        hair_mask: FloatArray,
        resolved_refs: tuple[TypedAppearanceAssetRef, ...],
        *,
        wardrobe_mask: FloatArray | None = None,
        light_dir: tuple[float, float, float] = (0.35, 0.45, 0.82),
    ) -> AppearanceSynthesisOutput:
        h, w = self._validate_inputs(frame_rgb, face_mask, hair_mask, wardrobe_mask)
        l_vec = np.asarray(light_dir, dtype=np.float64)
        l_norm = float(np.linalg.norm(l_vec))
        if l_norm < 1e-9 or not np.all(np.isfinite(l_vec)):
            raise AppearanceSynthesisError("light_dir must be a non-zero finite 3-vector")
        l_unit = l_vec / l_norm
        v_unit = np.array([0.0, 0.0, 1.0], dtype=np.float64)
        half_vec = l_unit + v_unit
        half_unit = half_vec / max(float(np.linalg.norm(half_vec)), 1e-9)

        working = frame_rgb.copy()
        km_energy_bounded = True
        marschner_energy_accum = 0.0
        sss_delta_e_accum = 0.0
        airy_bounded = True

        eff_wardrobe_mask = (
            wardrobe_mask
            if wardrobe_mask is not None
            else np.clip((1.0 - face_mask) * (1.0 - hair_mask), 0.0, 1.0)
        )

        for ref in resolved_refs:
            payload = self._load_verified_asset_bytes(ref)

            if ref.render_profile is RenderProfileKind.SPECTRAL_CHROMOPHORE_SSS:
                working, delta_e = self._apply_skin_sss(
                    working, face_mask, payload, l_unit=l_unit, half_unit=half_unit
                )
                sss_delta_e_accum += delta_e

            elif ref.render_profile is RenderProfileKind.KUBELKA_MUNK_MAKEUP_LAYER:
                working, km_ok = self._apply_kubelka_munk_makeup(
                    working, face_mask, payload, half_unit=half_unit
                )
                km_energy_bounded = km_energy_bounded and km_ok

            elif ref.render_profile is RenderProfileKind.MARSCHNER_COSSERAT_HAIR:
                working, lobe_e = self._apply_marschner_hair(
                    working,
                    hair_mask=hair_mask,
                    face_mask=face_mask,
                    payload=payload,
                    l_unit=l_unit,
                    v_unit=v_unit,
                )
                marschner_energy_accum += lobe_e

            elif ref.render_profile is RenderProfileKind.AIRY_CHARLIE_WARDROBE_BRDF:
                working, w_ok = self._apply_airy_charlie_wardrobe(
                    working, eff_wardrobe_mask, payload, l_unit=l_unit, v_unit=v_unit
                )
                airy_bounded = airy_bounded and w_ok

            elif ref.render_profile is RenderProfileKind.ASC_CDL_3D_LUT:
                working = self._apply_cinematic_lut(working, payload)

        working = np.asarray(np.clip(working, 0.0, 1.0), dtype=np.float64)
        mse = float(np.mean((working - frame_rgb) ** 2))
        psnr_db = 99.0 if mse <= 1e-12 else float(10.0 * math.log10(1.0 / mse))

        return AppearanceSynthesisOutput(
            synthesized_frame_rgb=working,
            km_energy_bounded=km_energy_bounded,
            marschner_lobe_energy=float(marschner_energy_accum),
            sss_chromophore_delta_e=float(sss_delta_e_accum),
            airy_reflectance_bounded=airy_bounded,
            psnr_vs_base_db=psnr_db,
            consumed_assets=resolved_refs,
        )

    def _apply_kubelka_munk_makeup(
        self,
        frame: FloatArray,
        face_mask: FloatArray,
        payload: bytes,
        *,
        half_unit: FloatArray,
    ) -> tuple[FloatArray, bool]:
        h, w = frame.shape[0], frame.shape[1]
        atlas = unpack_kubelka_munk_makeup_atlas_v2(payload)
        k_grid = (
            np.asarray(atlas.k_rgb_q16, dtype=np.float64).reshape(atlas.height, atlas.width, 3)
            / 10_000.0
        )
        s_grid = (
            np.asarray(atlas.s_rgb_q16, dtype=np.float64).reshape(atlas.height, atlas.width, 3)
            / 10_000.0
        )
        a_grid = (
            np.asarray(atlas.alpha_q16, dtype=np.float64).reshape(atlas.height, atlas.width)
            / 65535.0
        )

        k_res = _resample_nearest_grid(k_grid, h, w)
        s_res = _resample_nearest_grid(s_grid, h, w)
        alpha_res = _resample_nearest_grid(a_grid[:, :, None], h, w)[:, :, 0]
        thickness_d = atlas.pigment_thickness_um * 0.01

        r_km, t_km, r_comp = evaluate_kubelka_munk_layer(frame, k_res, s_res, thickness_d)
        bounded = bool(
            np.all((r_km >= 0.0) & (r_km <= 1.0))
            and np.all((t_km >= 0.0) & (t_km <= 1.0))
            and np.all((r_km + t_km) <= 1.0 + 1e-9)
        )

        # Specular Fresnel micro-gloss highlight from gloss IOR
        ior = atlas.gloss_ior_milli / 1000.0
        f0 = ((ior - 1.0) / (ior + 1.0)) ** 2
        n_dot_h = float(np.clip(half_unit[2], 0.0, 1.0))
        fresnel_gloss = f0 * (n_dot_h**24) * 0.35

        weight = np.clip(face_mask * alpha_res, 0.0, 1.0)[:, :, None]
        blended = frame * (1.0 - weight) + np.clip(r_comp + fresnel_gloss, 0.0, 1.0) * weight
        return np.asarray(np.clip(blended, 0.0, 1.0), dtype=np.float64), bounded

    def _apply_skin_sss(
        self,
        frame: FloatArray,
        face_mask: FloatArray,
        payload: bytes,
        *,
        l_unit: FloatArray,
        half_unit: FloatArray,
    ) -> tuple[FloatArray, float]:
        h, w = frame.shape[0], frame.shape[1]
        skin = unpack_skin_chromophore_pore_v2(payload)
        props = ChromophoreProperties(
            melanin_fraction=min(0.45, max(0.005, skin.melanin_base_milli / 1000.0)),
            eumelanin_ratio=min(0.99, max(0.05, skin.eumelanin_ratio_milli / 1000.0)),
            blood_fraction=min(0.15, max(0.002, skin.blood_base_milli / 1000.0)),
            oxygenation_ratio=min(0.99, max(0.45, skin.oxygenation_milli / 1000.0)),
        )
        profile = evaluate_skin_chromophore_profile(props)

        normals_raw = (
            np.asarray(skin.pore_normals_q16, dtype=np.float64).reshape(skin.height, skin.width, 3)
            - 32768.0
        ) / 32767.0
        normals_res = _resample_nearest_grid(normals_raw, h, w)
        n_len = np.maximum(np.linalg.norm(normals_res, axis=-1, keepdims=True), 1e-8)
        normals_unit = normals_res / n_len

        depth_z = np.where(face_mask > 0.01, 500.0, 0.0)
        sss_buffer = convolve_separable_sss_screen_buffer(
            irradiance_rgb=frame * profile.diffuse_reflectance_a[None, None, :],
            diffuse_mean_free_path_mm=profile.diffuse_mean_free_path_mm,
            depth_z=depth_z,
            world_normal=normals_unit,
            pixel_size_mm=0.35,
            max_radius_pixels=4,
        )

        # Lambertian + Blinn-Phong micro-pore shading
        n_dot_l = np.clip(np.sum(normals_unit * l_unit[None, None, :], axis=-1), 0.0, 1.0)
        n_dot_h = np.clip(np.sum(normals_unit * half_unit[None, None, :], axis=-1), 0.0, 1.0)
        pore_spec = 0.04 * (n_dot_h**32)
        shaded_skin = np.clip(
            0.55 * frame
            + 0.45 * sss_buffer * (0.7 + 0.3 * n_dot_l[:, :, None])
            + pore_spec[:, :, None],
            0.0,
            1.0,
        )
        m3 = face_mask[:, :, None]
        out = frame * (1.0 - m3) + shaded_skin * m3
        delta_e = float(np.sqrt(np.mean((out - frame) ** 2)) * 100.0)
        return np.asarray(np.clip(out, 0.0, 1.0), dtype=np.float64), delta_e

    def _apply_marschner_hair(
        self,
        frame: FloatArray,
        *,
        hair_mask: FloatArray,
        face_mask: FloatArray,
        payload: bytes,
        l_unit: FloatArray,
        v_unit: FloatArray,
    ) -> tuple[FloatArray, float]:
        h, w = frame.shape[0], frame.shape[1]
        if payload[:6] == HAIR_BUNDLE_MAGIC:
            bundle_data = unpack_cosserat_hair_bundle_v2(payload)
            c_eu = bundle_data.melanin_milli / 1000.0
            c_pheo = bundle_data.pheomelanin_milli / 1000.0
            alpha_tilt_rad = math.radians(bundle_data.cuticle_tilt_deg_milli / 1000.0)
            verts_m = np.asarray(bundle_data.vertices_microns[0], dtype=np.float64) * 1e-6
            strand = build_cosserat_hair_strand(verts_m, strand_id=0)
            rep_tangent = strand.tangents[len(strand.tangents) // 2]
            active_mask = hair_mask
        elif payload[:6] == FACIAL_CARDS_MAGIC:
            cards_data = unpack_facial_hair_lash_cards_v2(payload)
            c_eu = cards_data.melanin_milli / 1000.0
            c_pheo = (1.0 - c_eu) * 0.25
            alpha_tilt_rad = math.radians(2.0)
            pts_m = np.asarray(cards_data.bezier_control_microns[0], dtype=np.float64) * 1e-6
            strand = build_cosserat_hair_strand(pts_m, strand_id=0)
            rep_tangent = strand.tangents[0]
            active_mask = np.clip(0.5 * hair_mask + 0.35 * face_mask, 0.0, 1.0)
        else:
            raise AppearanceSynthesisError("Unsupported Marschner hair payload magic")

        sigma_a = c_eu * _EUMELANIN_SIGMA_RGB + c_pheo * _PHEOMELANIN_SIGMA_RGB
        mat = HairMaterialProperties(
            cuticle_tilt_rad=max(0.005, alpha_tilt_rad),
            ior=1.55,
            absorption=sigma_a,
        )
        base_eval = evaluate_marschner_brdf(rep_tangent, l_unit, v_unit, mat)

        # Synthesize spatial longitudinal R (-2*alpha), TT (+alpha), and TRT (+3*alpha) glints
        y_coords = np.linspace(-0.45, 0.45, h, dtype=np.float64)[:, None]
        x_coords = np.linspace(-0.45, 0.45, w, dtype=np.float64)[None, :]
        theta_h_map = y_coords + 0.12 * np.sin(x_coords * 18.0)

        m_r = np.exp(-((theta_h_map - (-2.0 * alpha_tilt_rad)) ** 2) / (2.0 * (0.09**2)))
        m_tt = np.exp(-((theta_h_map - (1.0 * alpha_tilt_rad)) ** 2) / (2.0 * (0.06**2)))
        m_trt = np.exp(-((theta_h_map - (3.0 * alpha_tilt_rad)) ** 2) / (2.0 * (0.15**2)))

        fiber_albedo = np.exp(-1.35 * sigma_a)
        trt_tint = np.exp(-2.4 * sigma_a)
        strand_tex = 0.85 + 0.15 * np.cos(x_coords * 42.0 + y_coords * 8.0)

        hair_rgb = (
            fiber_albedo[None, None, :] * strand_tex[:, :, None] * 0.55
            + m_r[:, :, None] * 0.22
            + m_tt[:, :, None] * fiber_albedo[None, None, :] * 0.14
            + m_trt[:, :, None] * trt_tint[None, None, :] * 0.20
        )
        hair_rgb = np.clip(hair_rgb, 0.0, 1.0)
        m3 = active_mask[:, :, None]
        out = frame * (1.0 - m3) + (0.35 * frame + 0.65 * hair_rgb) * m3
        lobe_energy = float(np.mean(base_eval.total_radiance) + np.mean(hair_rgb))
        return np.asarray(np.clip(out, 0.0, 1.0), dtype=np.float64), lobe_energy

    def _apply_airy_charlie_wardrobe(
        self,
        frame: FloatArray,
        wardrobe_mask: FloatArray,
        payload: bytes,
        *,
        l_unit: FloatArray,
        v_unit: FloatArray,
    ) -> tuple[FloatArray, bool]:
        h, w = frame.shape[0], frame.shape[1]
        lut = unpack_wardrobe_brdf_lut_v2(payload)
        film = ThinFilmProperties(
            n1_ambient=1.0,
            n2_film=lut.film_ior_milli / 1000.0,
            n3_substrate=lut.substrate_ior_milli / 1000.0,
            thickness_nm=float(lut.thickness_nm),
        )
        roughness = min(1.0, max(0.02, lut.roughness_milli / 1000.0))
        airy_0 = evaluate_airy_thin_film_reflectance(0.25, film)
        sheen = MicrofiberSheenProperties(
            sheen_color=np.clip(airy_0 * 0.85 + 0.15, 0.0, 1.0),
            roughness=roughness,
        )
        cloth_sample = evaluate_cloth_iridescent_sheen_brdf(
            normal=np.array([0.0, 0.0, 1.0], dtype=np.float64),
            view_dir=v_unit,
            light_dir=l_unit,
            film=film,
            sheen=sheen,
            light_radiance=np.ones(3, dtype=np.float64),
        )
        bounded = bool(
            np.all(
                (cloth_sample.airy_reflectance_rgb >= 0.0)
                & (cloth_sample.airy_reflectance_rgb <= 1.0)
            )
        )

        # Spatial drape fold modulation across wardrobe pixels
        x_lin = np.linspace(-0.6, 0.6, w, dtype=np.float64)[None, :]
        y_lin = np.linspace(0.0, 1.0, h, dtype=np.float64)[:, None]
        theta_h = np.clip(0.35 + 0.35 * np.sin(x_lin * 10.0 + y_lin * 4.0), 0.05, 1.45)
        sin_th = np.sin(theta_h)
        charlie_lobe = ((2.0 + 1.0 / roughness) * (sin_th ** (1.0 / roughness))) / (2.0 * math.pi)
        charlie_norm = np.clip(charlie_lobe * 0.12, 0.0, 0.45)

        irid_rgb = np.clip(
            0.55 * frame
            + 0.30 * cloth_sample.airy_reflectance_rgb[None, None, :]
            + charlie_norm[:, :, None] * sheen.sheen_color[None, None, :],
            0.0,
            1.0,
        )
        m3 = wardrobe_mask[:, :, None]
        out = frame * (1.0 - m3) + irid_rgb * m3
        return np.asarray(np.clip(out, 0.0, 1.0), dtype=np.float64), bounded

    def _apply_cinematic_lut(self, frame: FloatArray, payload: bytes) -> FloatArray:
        slope_m, offset_m, power_m, cube_text = unpack_cinematic_3d_lut_v2(payload)
        cube_lut = parse_cube_lut(cube_text)
        graded = apply_asc_cdl_and_3d_lut(
            frame,
            slope=(slope_m[0] / 1000.0, slope_m[1] / 1000.0, slope_m[2] / 1000.0),
            offset=(offset_m[0] / 1000.0, offset_m[1] / 1000.0, offset_m[2] / 1000.0),
            power=(power_m[0] / 1000.0, power_m[1] / 1000.0, power_m[2] / 1000.0),
            saturation=1.0,
            lut=cube_lut,
        )
        return cast(FloatArray, np.clip(graded, 0.0, 1.0))
