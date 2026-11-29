"""Wave 1: NAGAR PUBG-Style Appearance Catalog, Seed Hydrator V2 & HTTP 206 Streamer.

Provides:
* Strict architectural boundary separating ``CAPABILITY_PACK`` (executable code)
  from ``RESOURCE_PACK`` (pure content-addressed appearance data).
* Frozen, deeply immutable schemas for appearance categories, subcategories,
  render profiles, asset descriptors, and RFC 6962 Merkle-signed pack bundles.
* ``AppearanceSeedHydratorV2``: bit-exact, zero-float Q16/integer procedural
  synthesis across all 6 appearance recipes (Cosserat hair bundles, Kubelka-Munk
  spectral makeup atlases, skin chromophore & micro-pore maps, facial hair/lash
  Bezier cards, Airy/Charlie wardrobe BRDF LUTs, and ASC-CDL 3D Cube LUTs) plus
  deterministic UTF-8 SVG preview badges.
* ``SignedAppearancePackBundle`` & ``AppearanceMarketplaceCatalog``: RFC 6962
  Merkle inclusion proofs + RFC 8785 JCS manifest signing with ``StaticKeyRing``
  HMAC-SHA256 and optional Ed25519 asymmetric verification.
* ``HttpRangeSliceStreamer``: RFC 9110 HTTP ``206 Partial Content`` byte-range
  slice streamer failing closed with ``RangeNotSatisfiableError`` (HTTP ``416``)
  on malformed or out-of-bounds byte ranges.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import re
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from math import isqrt
from types import MappingProxyType
from typing import Any, Final, cast

from cryptography.exceptions import InvalidSignature

from nexus_ai_agent.nagar.ibpc.approval_mac import KeyProvider, StaticKeyRing
from nexus_ai_agent.provenance import canonicalization
from nexus_ai_agent.provenance.canonicalization import CanonicalizationScheme
from nexus_ai_agent.storage.resource_packs.pack_manifest import (
    PackTier,
    ResourceBlobEntry,
    ResourcePackManifest,
    build_manifest,
)
from nexus_ai_agent.storage.resource_packs.seed_hydrator import bake_lut3d_cube

__all__ = [
    "APPEARANCE_ASSET_ID_RE",
    "CANONICAL_PACK_IDS",
    "DEFAULT_MARKETPLACE_KEY_ID",
    "SEED_RECIPE_IDS",
    "SEMVER_RE",
    "AppearanceAssetDescriptor",
    "AppearanceCatalogError",
    "AppearanceCategory",
    "AppearanceMarketplaceCatalog",
    "AppearanceSeedHydratorV2",
    "AppearanceSubcategory",
    "CatalogSignatureError",
    "CosseratHairBundleData",
    "FacialHairCardsData",
    "HttpRangeSliceStreamer",
    "KubelkaMunkAtlasData",
    "PackKind",
    "RangeNotSatisfiableError",
    "RangeStreamChunk",
    "RenderProfileKind",
    "ResourcePackBoundaryError",
    "SignedAppearancePackBundle",
    "SkinChromophorePoreData",
    "WardrobeBrdfLutData",
    "assert_resource_pack_boundary",
    "build_appearance_asset_descriptor",
    "build_default_marketplace_catalog",
    "compute_rfc6962_leaf_hash",
    "compute_rfc6962_merkle_root",
    "generate_deterministic_thumbnail_svg",
    "unpack_cinematic_3d_lut_v2",
    "unpack_cosserat_hair_bundle_v2",
    "unpack_facial_hair_lash_cards_v2",
    "unpack_kubelka_munk_makeup_atlas_v2",
    "unpack_skin_chromophore_pore_v2",
    "unpack_wardrobe_brdf_lut_v2",
    "verify_merkle_inclusion_proof",
]

APPEARANCE_ASSET_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9_]+(\.[a-z0-9_]+){2,}$")
PACK_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
SEMVER_RE: Final[re.Pattern[str]] = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"
)
SHA256_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}$")
ED25519_SIG_HEX_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{128}$")
RANGE_HEADER_RE: Final[re.Pattern[str]] = re.compile(r"^bytes=([0-9]+)-([0-9]*)$")

_FORBIDDEN_EXECUTABLE_SUFFIXES: Final[tuple[str, ...]] = (
    ".py",
    ".pyc",
    ".pyo",
    ".pyd",
    ".so",
    ".dll",
    ".dylib",
    ".wasm",
    ".js",
    ".mjs",
    ".cjs",
    ".sh",
    ".bash",
    ".exe",
    ".bat",
)
_FORBIDDEN_CAPABILITY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "capabilities",
        "capability_descriptors",
        "entrypoints",
        "executable",
        "handler",
        "callable",
        "command_handlers",
        "python_module",
    }
)

_LEAF_PREFIX: Final[bytes] = b"\x00"
_NODE_PREFIX: Final[bytes] = b"\x01"
_MANIFEST_SIGNING_DOMAIN: Final[bytes] = b"NAGAR/APPEARANCE_PACK_MANIFEST/v2\x00"
DEFAULT_MARKETPLACE_KEY_ID: Final[str] = "marketplace-hmac-v1"
_DEFAULT_DEV_HMAC_SECRET: Final[bytes] = hashlib.sha256(
    b"nagar-studio-appearance-marketplace-default-kek-v1"
).digest()

HAIR_BUNDLE_MAGIC: Final[bytes] = b"NGRH\x00\x02"
MAKEUP_ATLAS_MAGIC: Final[bytes] = b"NGRM\x00\x02"
SKIN_PORE_MAGIC: Final[bytes] = b"NGRS\x00\x02"
FACIAL_CARDS_MAGIC: Final[bytes] = b"NGRF\x00\x02"
WARDROBE_LUT_MAGIC: Final[bytes] = b"NGRW\x00\x02"
CINEMATIC_LUT_MAGIC: Final[bytes] = b"NGRL\x00\x02"

SEED_RECIPE_IDS: Final[frozenset[str]] = frozenset(
    {
        "cosserat_hair_bundle_v2",
        "kubelka_munk_makeup_atlas_v2",
        "skin_chromophore_pore_v2",
        "facial_hair_lash_cards_v2",
        "wardrobe_brdf_lut_v2",
        "cinematic_3d_lut_v2",
    }
)

CANONICAL_PACK_IDS: Final[tuple[str, ...]] = (
    "core_appearance_essential_v1",
    "hair_cinema_collection_v1",
    "makeup_editorial_pro_v1",
    "skin_morpheus_sss_v1",
    "wardrobe_iridescent_v1",
    "grime_sfx_atelier_v1",
)


# --------------------------------------------------------------------------- #
# Errors & Boundary Guards
# --------------------------------------------------------------------------- #


class AppearanceCatalogError(ValueError):
    """Base typed error for catalog, hydration, Merkle, or range violations."""


class ResourcePackBoundaryError(AppearanceCatalogError):
    """Raised when executable capabilities or code attempt to enter a RESOURCE_PACK."""


class CatalogSignatureError(AppearanceCatalogError):
    """Raised when HMAC-SHA256 or Ed25519 pack signature verification fails."""


class RangeNotSatisfiableError(AppearanceCatalogError):
    """HTTP 416 Range Not Satisfiable refusal."""

    status_code: int

    def __init__(self, message: str, *, total_size: int) -> None:
        super().__init__(message)
        self.status_code = 416
        self.total_size = total_size
        self.content_range = f"bytes */{total_size}"


class PackKind(str, Enum):
    """Strict architectural distinction between code capabilities and pure data packs."""

    CAPABILITY_PACK = "CAPABILITY_PACK"
    RESOURCE_PACK = "RESOURCE_PACK"


def assert_resource_pack_boundary(
    kind: PackKind,
    *,
    payload_metadata: Mapping[str, object] | None = None,
    filenames: Sequence[str] = (),
) -> None:
    """Enforce that resource marketplace packs never carry executable capabilities or code."""
    if not isinstance(kind, PackKind) or kind is not PackKind.RESOURCE_PACK:
        raise ResourcePackBoundaryError(
            f"Appearance marketplace requires PackKind.RESOURCE_PACK, got {kind!r}"
        )
    if payload_metadata is not None:
        forbidden_present = sorted(_FORBIDDEN_CAPABILITY_KEYS.intersection(payload_metadata.keys()))
        if forbidden_present:
            raise ResourcePackBoundaryError(
                f"RESOURCE_PACK forbids executable/capability keys: {forbidden_present}"
            )
    for filename in filenames:
        lower_name = filename.lower()
        if any(lower_name.endswith(ext) for ext in _FORBIDDEN_EXECUTABLE_SUFFIXES):
            raise ResourcePackBoundaryError(
                f"RESOURCE_PACK forbids executable artifact suffix: {filename!r}"
            )


# --------------------------------------------------------------------------- #
# Enums & Immutable Descriptors
# --------------------------------------------------------------------------- #


class AppearanceCategory(str, Enum):
    HAIR = "hair"
    MAKEUP = "makeup"
    SKIN = "skin"
    GRIME_FX = "grime_fx"
    FACIAL_FEATURES = "facial_features"
    WARDROBE = "wardrobe"
    COLOR_LUT = "color_lut"


class AppearanceSubcategory(str, Enum):
    CURLY_LONG = "curly_long"
    STRAIGHT_BOB = "straight_bob"
    WAVY_CINEMATIC = "wavy_cinematic"
    BRAIDED_CROWN = "braided_crown"
    LIPSTICK_SATIN = "lipstick_satin"
    EYESHADOW_SMOKY = "eyeshadow_smoky"
    EYELINER_WINGED = "eyeliner_winged"
    CONTOUR_SCULPT = "contour_sculpt"
    BLUSH_DEWY = "blush_dewy"
    PORE_MICRO_NORMAL = "pore_micro_normal"
    CHROMOPHORE_MELANIN_MAP = "chromophore_melanin_map"
    CINEMATIC_SCAR = "cinematic_scar"
    RAIN_WETNESS_MASK = "rain_wetness_mask"
    BEARD_FULL_GROOM = "beard_full_groom"
    EYELASH_VOLUME_ARC = "eyelash_volume_arc"
    EYEBROW_FEATHERED = "eyebrow_feathered"
    SILK_IRIDESCENT_DRAPE = "silk_iridescent_drape"
    VELVET_CHARLIE_SHEEN = "velvet_charlie_sheen"
    ANAMORPHIC_TEAL_ORANGE_LUT = "anamorphic_teal_orange_lut"


class RenderProfileKind(str, Enum):
    MARSCHNER_COSSERAT_HAIR = "MARSCHNER_COSSERAT_HAIR"
    KUBELKA_MUNK_MAKEUP_LAYER = "KUBELKA_MUNK_MAKEUP_LAYER"
    SPECTRAL_CHROMOPHORE_SSS = "SPECTRAL_CHROMOPHORE_SSS"
    AIRY_CHARLIE_WARDROBE_BRDF = "AIRY_CHARLIE_WARDROBE_BRDF"
    ASC_CDL_3D_LUT = "ASC_CDL_3D_LUT"


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_seed_parameters(params: Mapping[str, int | str]) -> Mapping[str, int | str]:
    if not isinstance(params, Mapping) or not params:
        raise AppearanceCatalogError("seed_parameters must be a non-empty mapping")
    frozen: dict[str, int | str] = {}
    for key in sorted(params.keys()):
        if not isinstance(key, str) or not key.strip() or not key.isascii():
            raise AppearanceCatalogError(f"seed_parameters key must be non-empty ASCII: {key!r}")
        val: object = params[key]
        if isinstance(val, bool) or isinstance(val, float):
            raise AppearanceCatalogError(
                f"seed_parameters[{key!r}] must be int or str "
                f"(no float/bool), got {type(val).__name__}"
            )
        if not (_is_strict_int(val) or isinstance(val, str)):
            raise AppearanceCatalogError(
                f"seed_parameters[{key!r}] must be int or str, got {type(val).__name__}"
            )
        frozen[key] = cast(int | str, val)
    return MappingProxyType(frozen)


@dataclass(frozen=True)
class AppearanceAssetDescriptor:
    """Immutable content-addressed descriptor for one downloadable appearance asset."""

    asset_id: str
    pack_id: str
    title_fa: str
    title_en: str
    category: AppearanceCategory
    subcategory: AppearanceSubcategory
    version: str
    content_hash: str
    size_bytes: int
    thumbnail_svg_sha256: str
    license_id: str
    compatible_rigs: tuple[str, ...]
    texture_resolution: tuple[int, int]
    dependencies: tuple[str, ...]
    render_profile: RenderProfileKind
    seed_recipe_id: str
    seed_parameters: Mapping[str, int | str]

    def __post_init__(self) -> None:
        if not isinstance(self.asset_id, str) or not APPEARANCE_ASSET_ID_RE.fullmatch(
            self.asset_id
        ):
            raise AppearanceCatalogError(f"invalid asset_id: {self.asset_id!r}")
        if not isinstance(self.pack_id, str) or not PACK_ID_RE.fullmatch(self.pack_id):
            raise AppearanceCatalogError(f"invalid pack_id: {self.pack_id!r}")
        if not isinstance(self.title_fa, str) or not self.title_fa.strip():
            raise AppearanceCatalogError("title_fa must be a non-empty string")
        if not isinstance(self.title_en, str) or not self.title_en.strip():
            raise AppearanceCatalogError("title_en must be a non-empty string")
        if not isinstance(self.category, AppearanceCategory):
            raise AppearanceCatalogError(f"invalid category: {self.category!r}")
        if not isinstance(self.subcategory, AppearanceSubcategory):
            raise AppearanceCatalogError(f"invalid subcategory: {self.subcategory!r}")
        if not isinstance(self.version, str) or not SEMVER_RE.fullmatch(self.version):
            raise AppearanceCatalogError(
                f"version must be strict MAJOR.MINOR.PATCH: {self.version!r}"
            )
        if not isinstance(self.content_hash, str) or not SHA256_HEX_RE.fullmatch(self.content_hash):
            raise AppearanceCatalogError("content_hash must be 64 lowercase hex chars")
        if not _is_strict_int(self.size_bytes) or self.size_bytes <= 0:
            raise AppearanceCatalogError("size_bytes must be a positive int")
        if not isinstance(self.thumbnail_svg_sha256, str) or not SHA256_HEX_RE.fullmatch(
            self.thumbnail_svg_sha256
        ):
            raise AppearanceCatalogError("thumbnail_svg_sha256 must be 64 lowercase hex chars")
        if not isinstance(self.license_id, str) or not self.license_id.strip():
            raise AppearanceCatalogError("license_id must be a non-empty string")
        if (
            not isinstance(self.compatible_rigs, tuple)
            or not self.compatible_rigs
            or not all(isinstance(r, str) and bool(r.strip()) for r in self.compatible_rigs)
        ):
            raise AppearanceCatalogError("compatible_rigs must be a non-empty tuple of strings")
        if (
            not isinstance(self.texture_resolution, tuple)
            or len(self.texture_resolution) != 2
            or not _is_strict_int(self.texture_resolution[0])
            or not _is_strict_int(self.texture_resolution[1])
            or self.texture_resolution[0] <= 0
            or self.texture_resolution[1] <= 0
        ):
            raise AppearanceCatalogError("texture_resolution must be (width > 0, height > 0) ints")
        if not isinstance(self.dependencies, tuple) or not all(
            isinstance(dep, str)
            and bool(APPEARANCE_ASSET_ID_RE.fullmatch(dep))
            and dep != self.asset_id
            for dep in self.dependencies
        ):
            raise AppearanceCatalogError("dependencies must be valid distinct asset_id strings")
        if not isinstance(self.render_profile, RenderProfileKind):
            raise AppearanceCatalogError(f"invalid render_profile: {self.render_profile!r}")
        if self.seed_recipe_id not in SEED_RECIPE_IDS:
            raise AppearanceCatalogError(f"unknown seed_recipe_id: {self.seed_recipe_id!r}")
        object.__setattr__(self, "seed_parameters", _validate_seed_parameters(self.seed_parameters))

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "pack_id": self.pack_id,
            "title_fa": self.title_fa,
            "title_en": self.title_en,
            "category": self.category.value,
            "subcategory": self.subcategory.value,
            "version": self.version,
            "content_hash": self.content_hash,
            "size_bytes": self.size_bytes,
            "thumbnail_svg_sha256": self.thumbnail_svg_sha256,
            "license_id": self.license_id,
            "compatible_rigs": list(self.compatible_rigs),
            "texture_resolution": [self.texture_resolution[0], self.texture_resolution[1]],
            "dependencies": list(self.dependencies),
            "render_profile": self.render_profile.value,
            "seed_recipe_id": self.seed_recipe_id,
            "seed_parameters": dict(self.seed_parameters),
        }


# --------------------------------------------------------------------------- #
# Deterministic Integer Math & Procedural Seed Hydrator V2
# --------------------------------------------------------------------------- #

_Q16_ONE: Final[int] = 1 << 16  # 65536
_MILLI_TWO_PI: Final[int] = 6283  # 2*pi * 1000


def _sin_q16_from_phase_milli(phase_milli_rad: int) -> int:
    """Bit-exact integer sine approximation in [-65536, 65536] (zero floating-point)."""
    mod = phase_milli_rad % _MILLI_TWO_PI
    half_pi = 1571
    pi_milli = 3142
    sign = 1
    if mod >= pi_milli:
        mod -= pi_milli
        sign = -1
    if mod > half_pi:
        mod = pi_milli - mod
    # Bhaskara I rational sine approximation in pure integer arithmetic:
    # sin(x) ~= 16 * x * (pi - x) / (5 * pi^2 - 4 * x * (pi - x))
    prod = mod * (pi_milli - mod)
    num = 16 * prod * _Q16_ONE
    den = 5 * pi_milli * pi_milli - 4 * prod
    val = num // max(den, 1)
    return sign * max(0, min(_Q16_ONE, val))


def _cos_q16_from_phase_milli(phase_milli_rad: int) -> int:
    return _sin_q16_from_phase_milli(phase_milli_rad + 1571)


def _det_u32(seed_text: str, index: int) -> int:
    digest = hashlib.sha256(f"{seed_text}:{index}".encode()).digest()
    return int.from_bytes(digest[:4], "big")


@dataclass(frozen=True)
class CosseratHairBundleData:
    strand_count: int
    vertices_per_strand: int
    curl_frequency_milli: int
    curl_radius_microns: int
    melanin_milli: int
    pheomelanin_milli: int
    cuticle_tilt_deg_milli: int
    vertices_microns: tuple[tuple[tuple[int, int, int], ...], ...]
    bishop_twist_milli_rad: tuple[tuple[int, ...], ...]


@dataclass(frozen=True)
class KubelkaMunkAtlasData:
    height: int
    width: int
    pigment_thickness_um: int
    gloss_ior_milli: int
    k_rgb_q16: tuple[int, ...]
    s_rgb_q16: tuple[int, ...]
    alpha_q16: tuple[int, ...]


@dataclass(frozen=True)
class SkinChromophorePoreData:
    height: int
    width: int
    melanin_base_milli: int
    eumelanin_ratio_milli: int
    blood_base_milli: int
    oxygenation_milli: int
    melanin_hemoglobin_q16: tuple[int, ...]
    pore_normals_q16: tuple[int, ...]


@dataclass(frozen=True)
class FacialHairCardsData:
    card_count: int
    melanin_milli: int
    bezier_control_microns: tuple[tuple[tuple[int, int, int], ...], ...]
    taper_q16: tuple[int, ...]
    density_q16: tuple[int, ...]


@dataclass(frozen=True)
class WardrobeBrdfLutData:
    thickness_nm: int
    film_ior_milli: int
    substrate_ior_milli: int
    roughness_milli: int
    angle_samples: int
    airy_phase_milli_rad: tuple[int, ...]
    charlie_sheen_q16: tuple[int, ...]


class AppearanceSeedHydratorV2:
    """Bit-exact procedural binary asset hydrator operating strictly on integer recipes."""

    @staticmethod
    def _req_int(params: Mapping[str, int | str], key: str, *, lo: int, hi: int) -> int:
        if key not in params:
            raise AppearanceCatalogError(f"missing required seed parameter {key!r}")
        raw = params[key]
        if not _is_strict_int(raw):
            raise AppearanceCatalogError(f"seed parameter {key!r} must be strict int")
        val = cast(int, raw)
        if val < lo or val > hi:
            raise AppearanceCatalogError(f"seed parameter {key!r}={val} outside [{lo}, {hi}]")
        return val

    @staticmethod
    def _req_str(params: Mapping[str, int | str], key: str) -> str:
        if key not in params:
            raise AppearanceCatalogError(f"missing required seed parameter {key!r}")
        raw = params[key]
        if not isinstance(raw, str) or not raw.strip():
            raise AppearanceCatalogError(f"seed parameter {key!r} must be non-empty str")
        return raw

    @classmethod
    def hydrate(
        cls, recipe_id: str, params: Mapping[str, int | str], texture_resolution: tuple[int, int]
    ) -> bytes:
        validated = _validate_seed_parameters(params)
        width, height = texture_resolution
        if not _is_strict_int(width) or not _is_strict_int(height) or width <= 0 or height <= 0:
            raise AppearanceCatalogError("texture_resolution must contain positive ints")

        if recipe_id == "cosserat_hair_bundle_v2":
            return cls._hydrate_cosserat_hair(validated)
        if recipe_id == "kubelka_munk_makeup_atlas_v2":
            return cls._hydrate_kubelka_munk_makeup(validated, width=width, height=height)
        if recipe_id == "skin_chromophore_pore_v2":
            return cls._hydrate_skin_chromophore_pore(validated, width=width, height=height)
        if recipe_id == "facial_hair_lash_cards_v2":
            return cls._hydrate_facial_hair_cards(validated)
        if recipe_id == "wardrobe_brdf_lut_v2":
            return cls._hydrate_wardrobe_brdf_lut(validated)
        if recipe_id == "cinematic_3d_lut_v2":
            return cls._hydrate_cinematic_3d_lut(validated)
        raise AppearanceCatalogError(f"unsupported seed_recipe_id: {recipe_id!r}")

    @classmethod
    def hydrate_descriptor(cls, descriptor: AppearanceAssetDescriptor) -> bytes:
        payload = cls.hydrate(
            descriptor.seed_recipe_id,
            descriptor.seed_parameters,
            descriptor.texture_resolution,
        )
        observed_hash = hashlib.sha256(payload).hexdigest()
        if not hmac.compare_digest(observed_hash, descriptor.content_hash):
            raise AppearanceCatalogError(
                f"hydrated SHA-256 mismatch for {descriptor.asset_id}: "
                f"{observed_hash} != {descriptor.content_hash}"
            )
        if len(payload) != descriptor.size_bytes:
            raise AppearanceCatalogError(
                f"hydrated size mismatch for {descriptor.asset_id}: "
                f"{len(payload)} != {descriptor.size_bytes}"
            )
        return payload

    @classmethod
    def _hydrate_cosserat_hair(cls, params: Mapping[str, int | str]) -> bytes:
        strand_count = cls._req_int(params, "strand_count", lo=4, hi=512)
        verts_per_strand = cls._req_int(params, "vertices_per_strand", lo=4, hi=64)
        curl_freq_milli = cls._req_int(params, "curl_frequency_milli", lo=0, hi=50_000)
        curl_radius_um = cls._req_int(params, "curl_radius_microns", lo=0, hi=50_000)
        length_um = cls._req_int(params, "strand_length_microns", lo=10_000, hi=900_000)
        melanin_milli = cls._req_int(params, "melanin_milli", lo=0, hi=1000)
        pheomelanin_milli = cls._req_int(params, "pheomelanin_milli", lo=0, hi=1000)
        cuticle_tilt_milli = cls._req_int(params, "cuticle_tilt_deg_milli", lo=0, hi=15_000)
        style_seed = cls._req_str(params, "style_seed")

        out = bytearray(HAIR_BUNDLE_MAGIC)
        out.extend(
            struct.pack(
                ">7I",
                strand_count,
                verts_per_strand,
                curl_freq_milli,
                curl_radius_um,
                melanin_milli,
                pheomelanin_milli,
                cuticle_tilt_milli,
            )
        )
        step_y_um = length_um // max(verts_per_strand - 1, 1)
        for s_idx in range(strand_count):
            jitter_u32 = _det_u32(style_seed, s_idx)
            root_x_um = int((jitter_u32 & 0xFFFF) - 32768) * 2
            root_z_um = int(((jitter_u32 >> 16) & 0xFFFF) - 32768) * 2
            phase_offset = int(jitter_u32 % _MILLI_TWO_PI)
            for v_idx in range(verts_per_strand):
                phase = phase_offset + (v_idx * curl_freq_milli) // max(verts_per_strand - 1, 1)
                dx = (curl_radius_um * _cos_q16_from_phase_milli(phase)) >> 16
                dz = (curl_radius_um * _sin_q16_from_phase_milli(phase)) >> 16
                vx = root_x_um + dx
                vy = -v_idx * step_y_um
                vz = root_z_um + dz
                twist_milli = (phase + s_idx * 37) % _MILLI_TWO_PI
                out.extend(struct.pack(">4i", vx, vy, vz, twist_milli))
        return bytes(out)

    @classmethod
    def _hydrate_kubelka_munk_makeup(
        cls, params: Mapping[str, int | str], *, width: int, height: int
    ) -> bytes:
        k_r = cls._req_int(params, "k_r_milli", lo=1, hi=65_000)
        k_g = cls._req_int(params, "k_g_milli", lo=1, hi=65_000)
        k_b = cls._req_int(params, "k_b_milli", lo=1, hi=65_000)
        s_r = cls._req_int(params, "s_r_milli", lo=1, hi=65_000)
        s_g = cls._req_int(params, "s_g_milli", lo=1, hi=65_000)
        s_b = cls._req_int(params, "s_b_milli", lo=1, hi=65_000)
        thickness_um = cls._req_int(params, "pigment_thickness_um", lo=1, hi=500)
        gloss_ior_milli = cls._req_int(params, "gloss_ior_milli", lo=1000, hi=2500)
        feather_milli = cls._req_int(params, "feather_falloff_milli", lo=50, hi=1000)
        region_code = cls._req_str(params, "region_code")

        out = bytearray(MAKEUP_ATLAS_MAGIC)
        out.extend(struct.pack(">4I", height, width, thickness_um, gloss_ior_milli))
        cx = max(width - 1, 1)
        cy = max(height - 1, 1)
        region_bias = int(_det_u32(region_code, 0) & 0xFF)
        for y in range(height):
            dy_norm = abs(2 * y - cy) * 1000 // cy
            for x in range(width):
                dx_norm = abs(2 * x - cx) * 1000 // cx
                radial_sq = (dx_norm * dx_norm + dy_norm * dy_norm) // 1000
                radial = isqrt(radial_sq * 1000)
                raw_alpha = max(0, 1000 - (radial * feather_milli) // 1000)
                alpha_u16 = min(65535, (raw_alpha * 65535) // 1000)
                micro_mod = 960 + int((_det_u32(region_code, y * width + x + region_bias)) % 81)
                kr_u16 = min(65535, (k_r * micro_mod) // 1000)
                kg_u16 = min(65535, (k_g * micro_mod) // 1000)
                kb_u16 = min(65535, (k_b * micro_mod) // 1000)
                sr_u16 = min(65535, (s_r * micro_mod) // 1000)
                sg_u16 = min(65535, (s_g * micro_mod) // 1000)
                sb_u16 = min(65535, (s_b * micro_mod) // 1000)
                out.extend(
                    struct.pack(
                        ">7H",
                        kr_u16,
                        kg_u16,
                        kb_u16,
                        sr_u16,
                        sg_u16,
                        sb_u16,
                        alpha_u16,
                    )
                )
        return bytes(out)

    @classmethod
    def _hydrate_skin_chromophore_pore(
        cls, params: Mapping[str, int | str], *, width: int, height: int
    ) -> bytes:
        mel_milli = cls._req_int(params, "melanin_base_milli", lo=5, hi=450)
        eu_milli = cls._req_int(params, "eumelanin_ratio_milli", lo=50, hi=990)
        blood_milli = cls._req_int(params, "blood_base_milli", lo=2, hi=150)
        ox_milli = cls._req_int(params, "oxygenation_milli", lo=450, hi=990)
        pore_depth_milli = cls._req_int(params, "pore_depth_milli", lo=10, hi=1000)
        pore_seed = cls._req_str(params, "pore_seed")

        out = bytearray(SKIN_PORE_MAGIC)
        out.extend(
            struct.pack(
                ">6I",
                height,
                width,
                mel_milli,
                eu_milli,
                blood_milli,
                ox_milli,
            )
        )
        for y in range(height):
            for x in range(width):
                h_val = _det_u32(pore_seed, y * width + x)
                mel_pert = min(65535, 30000 + int(h_val & 0x1FFF))
                hb_pert = min(65535, 30000 + int((h_val >> 13) & 0x1FFF))
                # Tangent-space normal perturbation (nx, ny in [-pore_depth, +pore_depth], nz > 0)
                sx = ((int((h_val >> 4) & 0xFF) - 128) * pore_depth_milli) // 128
                sy = ((int((h_val >> 12) & 0xFF) - 128) * pore_depth_milli) // 128
                sz = 1000
                norm_len = max(1, isqrt(sx * sx + sy * sy + sz * sz))
                nx_u16 = min(65535, max(0, ((sx * 32767) // norm_len) + 32768))
                ny_u16 = min(65535, max(0, ((sy * 32767) // norm_len) + 32768))
                nz_u16 = min(65535, max(0, ((sz * 32767) // norm_len) + 32768))
                out.extend(struct.pack(">5H", mel_pert, hb_pert, nx_u16, ny_u16, nz_u16))
        return bytes(out)

    @classmethod
    def _hydrate_facial_hair_cards(cls, params: Mapping[str, int | str]) -> bytes:
        card_count = cls._req_int(params, "card_count", lo=4, hi=512)
        arc_span_um = cls._req_int(params, "arc_span_microns", lo=1_000, hi=120_000)
        fiber_length_um = cls._req_int(params, "fiber_length_microns", lo=1_000, hi=150_000)
        curvature_milli = cls._req_int(params, "curvature_milli", lo=0, hi=2_000)
        melanin_milli = cls._req_int(params, "melanin_milli", lo=0, hi=1_000)
        groom_seed = cls._req_str(params, "groom_seed")

        out = bytearray(FACIAL_CARDS_MAGIC)
        out.extend(struct.pack(">2I", card_count, melanin_milli))
        for c_idx in range(card_count):
            u_milli = (c_idx * 1000) // max(card_count - 1, 1)
            base_x = ((u_milli - 500) * arc_span_um) // 1000
            jitter = int(_det_u32(groom_seed, c_idx) & 0x3FF) - 512
            for pt_idx in range(4):
                frac_milli = (pt_idx * 1000) // 3
                px = base_x + jitter + (frac_milli * curvature_milli) // 10
                py = (frac_milli * fiber_length_um) // 1000
                pz = (frac_milli * frac_milli * curvature_milli) // 1_000_000
                out.extend(struct.pack(">3i", px, py, pz))
            taper_u16 = min(65535, 45000 + int(_det_u32(groom_seed, c_idx + 10_000) % 20_000))
            density_u16 = min(65535, 38000 + int(_det_u32(groom_seed, c_idx + 20_000) % 25_000))
            out.extend(struct.pack(">2H", taper_u16, density_u16))
        return bytes(out)

    @classmethod
    def _hydrate_wardrobe_brdf_lut(cls, params: Mapping[str, int | str]) -> bytes:
        thickness_nm = cls._req_int(params, "thickness_nm", lo=20, hi=1800)
        film_ior_milli = cls._req_int(params, "film_ior_milli", lo=1100, hi=2400)
        substrate_ior_milli = cls._req_int(params, "substrate_ior_milli", lo=1200, hi=2600)
        roughness_milli = cls._req_int(params, "roughness_milli", lo=20, hi=1000)
        angle_samples = cls._req_int(params, "angle_samples", lo=8, hi=128)

        out = bytearray(WARDROBE_LUT_MAGIC)
        out.extend(
            struct.pack(
                ">5I",
                thickness_nm,
                film_ior_milli,
                substrate_ior_milli,
                roughness_milli,
                angle_samples,
            )
        )
        for idx in range(angle_samples):
            theta_milli = (idx * 1571) // max(angle_samples - 1, 1)
            cos_q16 = max(1, _cos_q16_from_phase_milli(theta_milli))
            sin_q16 = max(0, _sin_q16_from_phase_milli(theta_milli))
            # Optical path difference 2 * n_film * d_nm * cos(theta) + lambda/2 (at 550nm)
            opd_nm_milli = (2 * film_ior_milli * thickness_nm * cos_q16) >> 16
            phase_milli = ((opd_nm_milli * _MILLI_TWO_PI) // (550 * 1000)) + 3142
            # Charlie microfiber sheen integer curve proportional to sin(theta)^(1/r)
            sheen_base = (sin_q16 * (2000 - roughness_milli)) // 2000
            sheen_u16 = min(65535, max(0, sheen_base))
            out.extend(struct.pack(">IH", phase_milli, sheen_u16))
        return bytes(out)

    @classmethod
    def _hydrate_cinematic_3d_lut(cls, params: Mapping[str, int | str]) -> bytes:
        grid_size = cls._req_int(params, "grid_size", lo=4, hi=33)
        temp_mired = cls._req_int(params, "temperature_mired_shift", lo=-200, hi=200)
        contrast_milli = cls._req_int(params, "contrast_milli", lo=500, hi=2000)
        saturation_milli = cls._req_int(params, "saturation_milli", lo=0, hi=2000)
        hue_deg_milli = cls._req_int(params, "hue_deg_milli", lo=-180_000, hi=180_000)
        slope_r_milli = cls._req_int(params, "slope_r_milli", lo=500, hi=2000)
        slope_g_milli = cls._req_int(params, "slope_g_milli", lo=500, hi=2000)
        slope_b_milli = cls._req_int(params, "slope_b_milli", lo=500, hi=2000)
        offset_r_milli = cls._req_int(params, "offset_r_milli", lo=-250, hi=250)
        offset_g_milli = cls._req_int(params, "offset_g_milli", lo=-250, hi=250)
        offset_b_milli = cls._req_int(params, "offset_b_milli", lo=-250, hi=250)
        power_r_milli = cls._req_int(params, "power_r_milli", lo=500, hi=2000)
        power_g_milli = cls._req_int(params, "power_g_milli", lo=500, hi=2000)
        power_b_milli = cls._req_int(params, "power_b_milli", lo=500, hi=2000)
        title = cls._req_str(params, "lut_title")

        temperature_k = max(1500, min(15000, 6500 + temp_mired * 25))
        cube_bytes = bake_lut3d_cube(
            {
                "title": title,
                "size": grid_size,
                "temperature_k": temperature_k,
                "contrast_milli": contrast_milli,
                "midpoint_milli": 500,
                "chroma_milli": saturation_milli,
                "hue_shift_mdeg": hue_deg_milli,
            }
        )
        header = bytearray(CINEMATIC_LUT_MAGIC)
        header.extend(
            struct.pack(
                ">3i3i3iI",
                slope_r_milli,
                slope_g_milli,
                slope_b_milli,
                offset_r_milli,
                offset_g_milli,
                offset_b_milli,
                power_r_milli,
                power_g_milli,
                power_b_milli,
                len(cube_bytes),
            )
        )
        header.extend(cube_bytes)
        return bytes(header)


# --------------------------------------------------------------------------- #
# Unpackers for Real-Compute Physics Kernels (Wave 3 & Wave 4)
# --------------------------------------------------------------------------- #


def unpack_cosserat_hair_bundle_v2(payload: bytes) -> CosseratHairBundleData:
    if len(payload) < 34 or payload[:6] != HAIR_BUNDLE_MAGIC:
        raise AppearanceCatalogError("invalid cosserat_hair_bundle_v2 header")
    (
        strand_count,
        verts_per_strand,
        curl_freq_milli,
        curl_radius_um,
        melanin_milli,
        pheomelanin_milli,
        cuticle_tilt_milli,
    ) = struct.unpack(">7I", payload[6:34])
    expected_len = 34 + strand_count * verts_per_strand * 16
    if len(payload) != expected_len:
        raise AppearanceCatalogError("truncated or padded cosserat_hair_bundle_v2 payload")
    offset = 34
    strands_verts: list[tuple[tuple[int, int, int], ...]] = []
    strands_twists: list[tuple[int, ...]] = []
    for _ in range(strand_count):
        v_list: list[tuple[int, int, int]] = []
        t_list: list[int] = []
        for _ in range(verts_per_strand):
            vx, vy, vz, twist = struct.unpack(">4i", payload[offset : offset + 16])
            offset += 16
            v_list.append((vx, vy, vz))
            t_list.append(twist)
        strands_verts.append(tuple(v_list))
        strands_twists.append(tuple(t_list))
    return CosseratHairBundleData(
        strand_count=strand_count,
        vertices_per_strand=verts_per_strand,
        curl_frequency_milli=curl_freq_milli,
        curl_radius_microns=curl_radius_um,
        melanin_milli=melanin_milli,
        pheomelanin_milli=pheomelanin_milli,
        cuticle_tilt_deg_milli=cuticle_tilt_milli,
        vertices_microns=tuple(strands_verts),
        bishop_twist_milli_rad=tuple(strands_twists),
    )


def unpack_kubelka_munk_makeup_atlas_v2(payload: bytes) -> KubelkaMunkAtlasData:
    if len(payload) < 22 or payload[:6] != MAKEUP_ATLAS_MAGIC:
        raise AppearanceCatalogError("invalid kubelka_munk_makeup_atlas_v2 header")
    height, width, thickness_um, gloss_ior_milli = struct.unpack(">4I", payload[6:22])
    pixel_count = height * width
    expected_len = 22 + pixel_count * 14
    if len(payload) != expected_len:
        raise AppearanceCatalogError("invalid kubelka_munk_makeup_atlas_v2 size")
    k_vals: list[int] = []
    s_vals: list[int] = []
    a_vals: list[int] = []
    offset = 22
    for _ in range(pixel_count):
        kr, kg, kb, sr, sg, sb, alpha = struct.unpack(">7H", payload[offset : offset + 14])
        offset += 14
        k_vals.extend((kr, kg, kb))
        s_vals.extend((sr, sg, sb))
        a_vals.append(alpha)
    return KubelkaMunkAtlasData(
        height=height,
        width=width,
        pigment_thickness_um=thickness_um,
        gloss_ior_milli=gloss_ior_milli,
        k_rgb_q16=tuple(k_vals),
        s_rgb_q16=tuple(s_vals),
        alpha_q16=tuple(a_vals),
    )


def unpack_skin_chromophore_pore_v2(payload: bytes) -> SkinChromophorePoreData:
    if len(payload) < 30 or payload[:6] != SKIN_PORE_MAGIC:
        raise AppearanceCatalogError("invalid skin_chromophore_pore_v2 header")
    height, width, mel_milli, eu_milli, blood_milli, ox_milli = struct.unpack(">6I", payload[6:30])
    pixel_count = height * width
    expected_len = 30 + pixel_count * 10
    if len(payload) != expected_len:
        raise AppearanceCatalogError("invalid skin_chromophore_pore_v2 size")
    mh_vals: list[int] = []
    n_vals: list[int] = []
    offset = 30
    for _ in range(pixel_count):
        mel_p, hb_p, nx, ny, nz = struct.unpack(">5H", payload[offset : offset + 10])
        offset += 10
        mh_vals.extend((mel_p, hb_p))
        n_vals.extend((nx, ny, nz))
    return SkinChromophorePoreData(
        height=height,
        width=width,
        melanin_base_milli=mel_milli,
        eumelanin_ratio_milli=eu_milli,
        blood_base_milli=blood_milli,
        oxygenation_milli=ox_milli,
        melanin_hemoglobin_q16=tuple(mh_vals),
        pore_normals_q16=tuple(n_vals),
    )


def unpack_facial_hair_lash_cards_v2(payload: bytes) -> FacialHairCardsData:
    if len(payload) < 14 or payload[:6] != FACIAL_CARDS_MAGIC:
        raise AppearanceCatalogError("invalid facial_hair_lash_cards_v2 header")
    card_count, melanin_milli = struct.unpack(">2I", payload[6:14])
    expected_len = 14 + card_count * 52
    if len(payload) != expected_len:
        raise AppearanceCatalogError("invalid facial_hair_lash_cards_v2 size")
    cards: list[tuple[tuple[int, int, int], ...]] = []
    tapers: list[int] = []
    densities: list[int] = []
    offset = 14
    for _ in range(card_count):
        pts: list[tuple[int, int, int]] = []
        for _ in range(4):
            px, py, pz = struct.unpack(">3i", payload[offset : offset + 12])
            offset += 12
            pts.append((px, py, pz))
        taper_u16, density_u16 = struct.unpack(">2H", payload[offset : offset + 4])
        offset += 4
        cards.append(tuple(pts))
        tapers.append(taper_u16)
        densities.append(density_u16)
    return FacialHairCardsData(
        card_count=card_count,
        melanin_milli=melanin_milli,
        bezier_control_microns=tuple(cards),
        taper_q16=tuple(tapers),
        density_q16=tuple(densities),
    )


def unpack_wardrobe_brdf_lut_v2(payload: bytes) -> WardrobeBrdfLutData:
    if len(payload) < 26 or payload[:6] != WARDROBE_LUT_MAGIC:
        raise AppearanceCatalogError("invalid wardrobe_brdf_lut_v2 header")
    thickness_nm, film_ior_milli, substrate_ior_milli, roughness_milli, angle_samples = (
        struct.unpack(">5I", payload[6:26])
    )
    expected_len = 26 + angle_samples * 6
    if len(payload) != expected_len:
        raise AppearanceCatalogError("invalid wardrobe_brdf_lut_v2 size")
    phases: list[int] = []
    sheens: list[int] = []
    offset = 26
    for _ in range(angle_samples):
        phase_milli, sheen_u16 = struct.unpack(">IH", payload[offset : offset + 6])
        offset += 6
        phases.append(phase_milli)
        sheens.append(sheen_u16)
    return WardrobeBrdfLutData(
        thickness_nm=thickness_nm,
        film_ior_milli=film_ior_milli,
        substrate_ior_milli=substrate_ior_milli,
        roughness_milli=roughness_milli,
        angle_samples=angle_samples,
        airy_phase_milli_rad=tuple(phases),
        charlie_sheen_q16=tuple(sheens),
    )


def unpack_cinematic_3d_lut_v2(
    payload: bytes,
) -> tuple[tuple[int, int, int], tuple[int, int, int], tuple[int, int, int], str]:
    if len(payload) < 46 or payload[:6] != CINEMATIC_LUT_MAGIC:
        raise AppearanceCatalogError("invalid cinematic_3d_lut_v2 header")
    unpacked = struct.unpack(">3i3i3iI", payload[6:46])
    slope_milli = (unpacked[0], unpacked[1], unpacked[2])
    offset_milli = (unpacked[3], unpacked[4], unpacked[5])
    power_milli = (unpacked[6], unpacked[7], unpacked[8])
    cube_len = unpacked[9]
    if len(payload) != 46 + cube_len:
        raise AppearanceCatalogError("invalid cinematic_3d_lut_v2 cube payload length")
    cube_text = payload[46:].decode("utf-8")
    return slope_milli, offset_milli, power_milli, cube_text


# --------------------------------------------------------------------------- #
# Deterministic Thumbnail SVG Generator
# --------------------------------------------------------------------------- #


def _escape_xml(text: str) -> str:
    return (
        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    )


def _render_svg_bytes(
    *,
    asset_id: str,
    category: AppearanceCategory,
    subcategory: AppearanceSubcategory,
    title_en: str,
    version: str,
    content_hash: str,
) -> bytes:
    accent_hex = content_hash[:6]
    secondary_hex = content_hash[6:12]
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="128" height="128">'
        f'<rect width="128" height="128" rx="16" fill="#{accent_hex}"/>'
        f'<circle cx="64" cy="52" r="28" fill="#{secondary_hex}" opacity="0.85"/>'
        f'<text x="64" y="96" font-size="10" text-anchor="middle" fill="#ffffff">'
        f"{_escape_xml(category.value)}:{_escape_xml(subcategory.value)}</text>"
        f'<text x="64" y="112" font-size="8" text-anchor="middle" fill="#f0f0f0">'
        f"{_escape_xml(title_en)} v{_escape_xml(version)} ({_escape_xml(asset_id[:16])})</text>"
        "</svg>"
    )
    return svg.encode("utf-8")


def generate_deterministic_thumbnail_svg(descriptor: AppearanceAssetDescriptor) -> bytes:
    """Synthesize a deterministic UTF-8 SVG preview icon matching ``thumbnail_svg_sha256``."""
    svg_bytes = _render_svg_bytes(
        asset_id=descriptor.asset_id,
        category=descriptor.category,
        subcategory=descriptor.subcategory,
        title_en=descriptor.title_en,
        version=descriptor.version,
        content_hash=descriptor.content_hash,
    )
    digest = hashlib.sha256(svg_bytes).hexdigest()
    if not hmac.compare_digest(digest, descriptor.thumbnail_svg_sha256):
        raise AppearanceCatalogError(
            f"SVG thumbnail SHA-256 mismatch for {descriptor.asset_id}: "
            f"{digest} != {descriptor.thumbnail_svg_sha256}"
        )
    return svg_bytes


def build_appearance_asset_descriptor(
    *,
    asset_id: str,
    pack_id: str,
    title_fa: str,
    title_en: str,
    category: AppearanceCategory,
    subcategory: AppearanceSubcategory,
    version: str,
    license_id: str,
    compatible_rigs: tuple[str, ...],
    texture_resolution: tuple[int, int],
    dependencies: tuple[str, ...],
    render_profile: RenderProfileKind,
    seed_recipe_id: str,
    seed_parameters: Mapping[str, int | str],
) -> AppearanceAssetDescriptor:
    """Hydrate payload deterministically, compute SHA-256 & SVG digest, and freeze descriptor."""
    payload = AppearanceSeedHydratorV2.hydrate(seed_recipe_id, seed_parameters, texture_resolution)
    content_hash = hashlib.sha256(payload).hexdigest()
    svg_bytes = _render_svg_bytes(
        asset_id=asset_id,
        category=category,
        subcategory=subcategory,
        title_en=title_en,
        version=version,
        content_hash=content_hash,
    )
    svg_sha256 = hashlib.sha256(svg_bytes).hexdigest()
    return AppearanceAssetDescriptor(
        asset_id=asset_id,
        pack_id=pack_id,
        title_fa=title_fa,
        title_en=title_en,
        category=category,
        subcategory=subcategory,
        version=version,
        content_hash=content_hash,
        size_bytes=len(payload),
        thumbnail_svg_sha256=svg_sha256,
        license_id=license_id,
        compatible_rigs=compatible_rigs,
        texture_resolution=texture_resolution,
        dependencies=dependencies,
        render_profile=render_profile,
        seed_recipe_id=seed_recipe_id,
        seed_parameters=seed_parameters,
    )


# --------------------------------------------------------------------------- #
# RFC 6962 Merkle Tree & Inclusion Proofs
# --------------------------------------------------------------------------- #


def compute_rfc6962_leaf_hash(asset_id: str, content_hash: str) -> bytes:
    """RFC 6962 domain-separated leaf hash: ``SHA256(0x00 || asset_id || ':' || content_hash)``."""
    if not isinstance(asset_id, str) or not APPEARANCE_ASSET_ID_RE.fullmatch(asset_id):
        raise AppearanceCatalogError(f"invalid asset_id for Merkle leaf: {asset_id!r}")
    if not isinstance(content_hash, str) or not SHA256_HEX_RE.fullmatch(content_hash):
        raise AppearanceCatalogError(f"invalid content_hash for Merkle leaf: {content_hash!r}")
    leaf_material = _LEAF_PREFIX + asset_id.encode("utf-8") + b":" + content_hash.encode("utf-8")
    return hashlib.sha256(leaf_material).digest()


def _rfc6962_node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(_NODE_PREFIX + left + right).digest()


def compute_rfc6962_merkle_root(leaves: Sequence[tuple[str, str]]) -> str:
    """Compute RFC 6962 Merkle root hex over ``(asset_id, content_hash)`` pairs."""
    if not leaves:
        raise AppearanceCatalogError("cannot compute pack Merkle root over empty asset list")
    level = [compute_rfc6962_leaf_hash(asset_id, chash) for asset_id, chash in leaves]
    while len(level) > 1:
        next_level: list[bytes] = []
        for idx in range(0, len(level) - 1, 2):
            next_level.append(_rfc6962_node_hash(level[idx], level[idx + 1]))
        if len(level) % 2 == 1:
            # RFC 6962 odd-node promotion (never duplicate the last leaf/node)
            next_level.append(level[-1])
        level = next_level
    return level[0].hex()


def verify_merkle_inclusion_proof(
    asset_id: str,
    content_hash: str,
    merkle_root: str,
    proof: tuple[tuple[str, str], ...],
) -> bool:
    """Independently verify an RFC 6962 Merkle inclusion proof in constant time."""
    if not isinstance(merkle_root, str) or not SHA256_HEX_RE.fullmatch(merkle_root):
        return False
    try:
        current = compute_rfc6962_leaf_hash(asset_id, content_hash)
    except AppearanceCatalogError:
        return False
    raw_proof: object = proof
    if not isinstance(raw_proof, tuple):
        return False
    for raw_step in raw_proof:
        if not isinstance(raw_step, tuple) or len(raw_step) != 2:
            return False
        direction, sibling_hex = raw_step
        if direction not in ("L", "R"):
            return False
        if not isinstance(sibling_hex, str) or not SHA256_HEX_RE.fullmatch(sibling_hex):
            return False
        sibling_bytes = bytes.fromhex(sibling_hex)
        if direction == "L":
            current = _rfc6962_node_hash(sibling_bytes, current)
        else:
            current = _rfc6962_node_hash(current, sibling_bytes)
    return hmac.compare_digest(current.hex(), merkle_root)


# --------------------------------------------------------------------------- #
# Signed Appearance Pack Bundle & Ed25519 / StaticKeyRing Verification
# --------------------------------------------------------------------------- #


def _ed25519_module() -> Any:
    return importlib.import_module("cryptography.hazmat.primitives.asymmetric.ed25519")


@dataclass(frozen=True)
class SignedAppearancePackBundle:
    """RFC 6962 Merkle-sealed, RFC 8785 JCS-signed ResourcePack bundle."""

    pack_id: str
    pack_kind: PackKind
    title_fa: str
    title_en: str
    tier: PackTier
    version: str
    mandatory: bool
    assets: tuple[AppearanceAssetDescriptor, ...]
    merkle_root: str
    hmac_key_id: str
    hmac_signature: str
    ed25519_public_key_hex: str | None = None
    ed25519_signature: str | None = None

    def __post_init__(self) -> None:
        assert_resource_pack_boundary(
            self.pack_kind,
            filenames=tuple(f"{a.asset_id}.bin" for a in self.assets),
        )
        if not isinstance(self.pack_id, str) or not PACK_ID_RE.fullmatch(self.pack_id):
            raise AppearanceCatalogError(f"invalid pack_id: {self.pack_id!r}")
        if not isinstance(self.title_fa, str) or not self.title_fa.strip():
            raise AppearanceCatalogError("title_fa must be non-empty")
        if not isinstance(self.title_en, str) or not self.title_en.strip():
            raise AppearanceCatalogError("title_en must be non-empty")
        if self.tier not in ("core", "standard", "cinema_hd"):
            raise AppearanceCatalogError(f"invalid tier: {self.tier!r}")
        if not isinstance(self.version, str) or not SEMVER_RE.fullmatch(self.version):
            raise AppearanceCatalogError(f"invalid semver version: {self.version!r}")
        if not isinstance(self.mandatory, bool):
            raise AppearanceCatalogError("mandatory must be bool")
        if self.tier == "core" and not self.mandatory:
            raise AppearanceCatalogError("core pack tier must be mandatory")
        if not isinstance(self.assets, tuple) or not self.assets:
            raise AppearanceCatalogError("assets must be a non-empty tuple")
        ids = [a.asset_id for a in self.assets]
        if ids != sorted(ids) or len(set(ids)) != len(ids):
            raise AppearanceCatalogError("assets must be strictly sorted with unique asset_ids")
        if any(a.pack_id != self.pack_id for a in self.assets):
            raise AppearanceCatalogError("all assets in bundle must carry matching pack_id")
        if not isinstance(self.merkle_root, str) or not SHA256_HEX_RE.fullmatch(self.merkle_root):
            raise AppearanceCatalogError("merkle_root must be 64 lowercase hex chars")
        expected_root = compute_rfc6962_merkle_root(
            [(a.asset_id, a.content_hash) for a in self.assets]
        )
        if not hmac.compare_digest(expected_root, self.merkle_root):
            raise AppearanceCatalogError("bundle merkle_root does not match asset leaves")
        if not isinstance(self.hmac_key_id, str) or not self.hmac_key_id.strip():
            raise AppearanceCatalogError("hmac_key_id must be non-empty")
        if not isinstance(self.hmac_signature, str) or not SHA256_HEX_RE.fullmatch(
            self.hmac_signature
        ):
            raise AppearanceCatalogError("hmac_signature must be 64 lowercase hex chars")
        if (self.ed25519_public_key_hex is None) != (self.ed25519_signature is None):
            raise AppearanceCatalogError(
                "ed25519_public_key_hex and ed25519_signature must be provided together"
            )
        if self.ed25519_public_key_hex is not None and not SHA256_HEX_RE.fullmatch(
            self.ed25519_public_key_hex
        ):
            raise AppearanceCatalogError("ed25519_public_key_hex must be 64 lowercase hex chars")
        if self.ed25519_signature is not None and not ED25519_SIG_HEX_RE.fullmatch(
            self.ed25519_signature
        ):
            raise AppearanceCatalogError("ed25519_signature must be 128 lowercase hex chars")

    @property
    def total_bytes(self) -> int:
        return sum(a.size_bytes for a in self.assets)

    def get_asset(self, asset_id: str) -> AppearanceAssetDescriptor:
        for asset in self.assets:
            if asset.asset_id == asset_id:
                return asset
        raise KeyError(f"asset {asset_id!r} not in pack {self.pack_id!r}")

    def canonical_unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema": "nagar.appearance.pack_bundle.v2",
            "pack_id": self.pack_id,
            "pack_kind": self.pack_kind.value,
            "title_fa": self.title_fa,
            "title_en": self.title_en,
            "tier": self.tier,
            "version": self.version,
            "mandatory": self.mandatory,
            "merkle_root": self.merkle_root,
            "total_bytes": self.total_bytes,
            "assets": [a.to_dict() for a in self.assets],
        }

    def signing_bytes(self) -> bytes:
        return _MANIFEST_SIGNING_DOMAIN + canonicalization.canonical_bytes(
            self.canonical_unsigned_dict(), CanonicalizationScheme.JCS_RFC8785_V2
        )

    def build_merkle_inclusion_proof(self, asset_id: str) -> tuple[tuple[str, str], ...]:
        target_idx: int | None = None
        level: list[bytes] = []
        for idx, asset in enumerate(self.assets):
            level.append(compute_rfc6962_leaf_hash(asset.asset_id, asset.content_hash))
            if asset.asset_id == asset_id:
                target_idx = idx
        if target_idx is None:
            raise KeyError(f"asset {asset_id!r} not found in pack {self.pack_id!r}")

        proof: list[tuple[str, str]] = []
        curr_idx = target_idx
        while len(level) > 1:
            if curr_idx % 2 == 0:
                if curr_idx + 1 < len(level):
                    proof.append(("R", level[curr_idx + 1].hex()))
            else:
                proof.append(("L", level[curr_idx - 1].hex()))
            next_level: list[bytes] = []
            for idx in range(0, len(level) - 1, 2):
                next_level.append(_rfc6962_node_hash(level[idx], level[idx + 1]))
            if len(level) % 2 == 1:
                next_level.append(level[-1])
            curr_idx //= 2
            level = next_level
        return tuple(proof)

    def verify_signatures(
        self,
        key_ring: KeyProvider,
        *,
        require_ed25519: bool = False,
    ) -> bool:
        """Verify JCS manifest HMAC-SHA256 via StaticKeyRing and optional Ed25519 signature."""
        expected_root = compute_rfc6962_merkle_root(
            [(a.asset_id, a.content_hash) for a in self.assets]
        )
        if not hmac.compare_digest(expected_root, self.merkle_root):
            raise CatalogSignatureError("Merkle root mismatch during signature verification")

        message = self.signing_bytes()
        try:
            key = key_ring.key(self.hmac_key_id)
        except Exception as exc:
            raise CatalogSignatureError(f"unknown HMAC key_id {self.hmac_key_id!r}") from exc
        computed_hmac = hmac.new(key.material, message, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(computed_hmac, self.hmac_signature):
            raise CatalogSignatureError(f"HMAC-SHA256 mismatch for pack {self.pack_id!r}")

        if require_ed25519 and (
            self.ed25519_public_key_hex is None or self.ed25519_signature is None
        ):
            raise CatalogSignatureError(f"Ed25519 signature required for pack {self.pack_id!r}")

        if self.ed25519_public_key_hex is not None and self.ed25519_signature is not None:
            ed25519 = _ed25519_module()
            pub_bytes = bytes.fromhex(self.ed25519_public_key_hex)
            sig_bytes = bytes.fromhex(self.ed25519_signature)
            try:
                pub_key = ed25519.Ed25519PublicKey.from_public_bytes(pub_bytes)
                pub_key.verify(sig_bytes, message)
            except (InvalidSignature, ValueError) as exc:
                raise CatalogSignatureError(
                    f"Ed25519 signature verification failed for pack {self.pack_id!r}"
                ) from exc
        return True

    def to_storage_resource_pack_manifest(self) -> ResourcePackManifest:
        """Bridge to canonical ``storage.resource_packs.ResourcePackManifest``."""
        entries = [
            ResourceBlobEntry(
                relative_path=f"assets/{asset.category.value}/{asset.asset_id}.bin",
                sha256=asset.content_hash,
                size_bytes=asset.size_bytes,
                acquisition_mode="remote_blob",
            )
            for asset in self.assets
        ]
        return build_manifest(
            pack_id=self.pack_id,
            title_fa=self.title_fa,
            tier=self.tier,
            version=self.version,
            entries=entries,
            mandatory=self.mandatory,
        )

    def to_dict(self) -> dict[str, Any]:
        base = self.canonical_unsigned_dict()
        base["hmac_key_id"] = self.hmac_key_id
        base["hmac_signature"] = self.hmac_signature
        base["ed25519_public_key_hex"] = self.ed25519_public_key_hex
        base["ed25519_signature"] = self.ed25519_signature
        return base

    @classmethod
    def sign_and_create(
        cls,
        *,
        pack_id: str,
        pack_kind: PackKind,
        title_fa: str,
        title_en: str,
        tier: PackTier,
        version: str,
        mandatory: bool,
        assets: Sequence[AppearanceAssetDescriptor],
        key_ring: KeyProvider,
        ed25519_private_seed: bytes | None = None,
    ) -> SignedAppearancePackBundle:
        assert_resource_pack_boundary(pack_kind)
        ordered = tuple(sorted(assets, key=lambda a: a.asset_id))
        merkle_root = compute_rfc6962_merkle_root([(a.asset_id, a.content_hash) for a in ordered])
        unsigned_payload = {
            "schema": "nagar.appearance.pack_bundle.v2",
            "pack_id": pack_id,
            "pack_kind": pack_kind.value,
            "title_fa": title_fa,
            "title_en": title_en,
            "tier": tier,
            "version": version,
            "mandatory": mandatory,
            "merkle_root": merkle_root,
            "total_bytes": sum(a.size_bytes for a in ordered),
            "assets": [a.to_dict() for a in ordered],
        }
        signing_payload = _MANIFEST_SIGNING_DOMAIN + canonicalization.canonical_bytes(
            unsigned_payload, CanonicalizationScheme.JCS_RFC8785_V2
        )
        key_id = key_ring.active_key_id
        key_mat = key_ring.key(key_id).material
        hmac_sig = hmac.new(key_mat, signing_payload, hashlib.sha256).hexdigest()

        ed_pub_hex: str | None = None
        ed_sig_hex: str | None = None
        if ed25519_private_seed is not None:
            if len(ed25519_private_seed) != 32:
                raise CatalogSignatureError("ed25519_private_seed must be 32 bytes")
            ed25519 = _ed25519_module()
            priv = ed25519.Ed25519PrivateKey.from_private_bytes(ed25519_private_seed)
            pub_raw = cast(bytes, priv.public_key().public_bytes_raw())
            sig_raw = cast(bytes, priv.sign(signing_payload))
            ed_pub_hex = pub_raw.hex()
            ed_sig_hex = sig_raw.hex()

        return cls(
            pack_id=pack_id,
            pack_kind=pack_kind,
            title_fa=title_fa,
            title_en=title_en,
            tier=tier,
            version=version,
            mandatory=mandatory,
            assets=ordered,
            merkle_root=merkle_root,
            hmac_key_id=key_id,
            hmac_signature=hmac_sig,
            ed25519_public_key_hex=ed_pub_hex,
            ed25519_signature=ed_sig_hex,
        )


# --------------------------------------------------------------------------- #
# HTTP 206 Partial Content Range Streamer
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RangeStreamChunk:
    """RFC 9110 HTTP 206 Partial Content slice with slice & full-blob hashes."""

    status_code: int
    pack_id: str
    asset_id: str
    start_byte: int
    end_byte: int
    total_size: int
    content_range: str
    payload: bytes
    slice_sha256: str
    total_sha256: str
    merkle_root: str


class AppearanceMarketplaceCatalog:
    """Authoritative catalog of signed PUBG-style on-demand appearance resource packs."""

    def __init__(
        self,
        bundles: Sequence[SignedAppearancePackBundle],
        *,
        key_ring: KeyProvider,
    ) -> None:
        if not bundles:
            raise AppearanceCatalogError("catalog requires at least one pack bundle")
        self._key_ring = key_ring
        by_id: dict[str, SignedAppearancePackBundle] = {}
        payload_cache: dict[tuple[str, str], bytes] = {}
        for bundle in bundles:
            assert_resource_pack_boundary(bundle.pack_kind)
            bundle.verify_signatures(key_ring)
            if bundle.pack_id in by_id:
                raise AppearanceCatalogError(f"duplicate pack_id in catalog: {bundle.pack_id!r}")
            by_id[bundle.pack_id] = bundle
            for asset in bundle.assets:
                payload_cache[(bundle.pack_id, asset.asset_id)] = (
                    AppearanceSeedHydratorV2.hydrate_descriptor(asset)
                )
        self._bundles: Mapping[str, SignedAppearancePackBundle] = MappingProxyType(by_id)
        self._payload_cache: Mapping[tuple[str, str], bytes] = MappingProxyType(payload_cache)

    @property
    def key_ring(self) -> KeyProvider:
        return self._key_ring

    def list_packs(self) -> tuple[SignedAppearancePackBundle, ...]:
        return tuple(self._bundles[pid] for pid in sorted(self._bundles.keys()))

    def get_pack(self, pack_id: str) -> SignedAppearancePackBundle:
        if pack_id not in self._bundles:
            raise KeyError(f"unknown appearance pack {pack_id!r}")
        return self._bundles[pack_id]

    def find_asset(
        self, asset_id: str
    ) -> tuple[SignedAppearancePackBundle, AppearanceAssetDescriptor]:
        for bundle in self.list_packs():
            for asset in bundle.assets:
                if asset.asset_id == asset_id:
                    return bundle, asset
        raise KeyError(f"unknown appearance asset {asset_id!r}")

    def get_hydrated_bytes(self, pack_id: str, asset_id: str) -> bytes:
        key = (pack_id, asset_id)
        if key not in self._payload_cache:
            raise KeyError(f"unknown (pack_id, asset_id): {key!r}")
        return self._payload_cache[key]

    def filter_assets(
        self,
        *,
        category: AppearanceCategory | None = None,
        subcategory: AppearanceSubcategory | None = None,
        compatible_rig: str | None = None,
    ) -> tuple[AppearanceAssetDescriptor, ...]:
        results: list[AppearanceAssetDescriptor] = []
        for bundle in self.list_packs():
            for asset in bundle.assets:
                if category is not None and asset.category is not category:
                    continue
                if subcategory is not None and asset.subcategory is not subcategory:
                    continue
                if compatible_rig is not None and compatible_rig not in asset.compatible_rigs:
                    continue
                results.append(asset)
        return tuple(results)

    def to_catalog_summary(self) -> dict[str, Any]:
        packs = self.list_packs()
        return {
            "total_packs": len(packs),
            "total_assets": sum(len(p.assets) for p in packs),
            "total_catalog_bytes": sum(p.total_bytes for p in packs),
            "packs": [p.to_dict() for p in packs],
        }


class HttpRangeSliceStreamer:
    """RFC 9110 HTTP 206 Partial Content byte-range streamer over verified catalog blobs."""

    def __init__(self, catalog: AppearanceMarketplaceCatalog) -> None:
        self._catalog = catalog

    def stream_range(self, pack_id: str, asset_id: str, range_header: str) -> RangeStreamChunk:
        bundle = self._catalog.get_pack(pack_id)
        descriptor = bundle.get_asset(asset_id)
        full_bytes = self._catalog.get_hydrated_bytes(pack_id, asset_id)
        total_size = len(full_bytes)

        if not isinstance(range_header, str):
            raise RangeNotSatisfiableError("Range header must be a string", total_size=total_size)
        match = RANGE_HEADER_RE.fullmatch(range_header)
        if match is None:
            raise RangeNotSatisfiableError(
                f"Malformed HTTP Range header: {range_header!r}", total_size=total_size
            )
        start = int(match.group(1))
        end_str = match.group(2)
        if start < 0 or start >= total_size:
            raise RangeNotSatisfiableError(
                f"Range start {start} >= total_size {total_size}", total_size=total_size
            )
        if end_str == "":
            end = total_size - 1
        else:
            parsed_end = int(end_str)
            if parsed_end < start:
                raise RangeNotSatisfiableError(
                    f"Range start {start} > end {parsed_end}", total_size=total_size
                )
            end = min(parsed_end, total_size - 1)

        slice_bytes = full_bytes[start : end + 1]
        return RangeStreamChunk(
            status_code=206,
            pack_id=pack_id,
            asset_id=asset_id,
            start_byte=start,
            end_byte=end,
            total_size=total_size,
            content_range=f"bytes {start}-{end}/{total_size}",
            payload=slice_bytes,
            slice_sha256=hashlib.sha256(slice_bytes).hexdigest(),
            total_sha256=descriptor.content_hash,
            merkle_root=bundle.merkle_root,
        )


# --------------------------------------------------------------------------- #
# Canonical 6-Pack PUBG-Style Appearance Catalog Factory
# --------------------------------------------------------------------------- #


def build_default_marketplace_catalog(
    *,
    key_ring: KeyProvider | None = None,
    ed25519_private_seed: bytes | None = None,
) -> AppearanceMarketplaceCatalog:
    """Build the 6 canonical signed resource packs spanning all 19 appearance subcategories."""
    effective_ring: KeyProvider = (
        key_ring
        if key_ring is not None
        else StaticKeyRing(
            {DEFAULT_MARKETPLACE_KEY_ID: _DEFAULT_DEV_HMAC_SECRET},
            active_key_id=DEFAULT_MARKETPLACE_KEY_ID,
        )
    )
    ed_seed = (
        ed25519_private_seed
        if ed25519_private_seed is not None
        else hashlib.sha256(b"nagar-marketplace-ed25519-seed-v1").digest()
    )
    rigs = ("morpheus.human.v2", "portrait.landmarks.68")
    lic = "NAGAR-STUDIO-COMMERCIAL-V1"

    # 1. Core Mandatory Pack (lightweight baseline assets across core categories)
    core_pack_id = "core_appearance_essential_v1"
    core_assets = (
        build_appearance_asset_descriptor(
            asset_id="skin.pore.essential.001",
            pack_id=core_pack_id,
            title_fa="پوست پایه استودیویی",
            title_en="Essential Studio Skin SSS",
            category=AppearanceCategory.SKIN,
            subcategory=AppearanceSubcategory.PORE_MICRO_NORMAL,
            version="1.0.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.SPECTRAL_CHROMOPHORE_SSS,
            seed_recipe_id="skin_chromophore_pore_v2",
            seed_parameters={
                "melanin_base_milli": 55,
                "eumelanin_ratio_milli": 750,
                "blood_base_milli": 22,
                "oxygenation_milli": 780,
                "pore_depth_milli": 180,
                "pore_seed": "core_skin_001",
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="hair.bob.essential.001",
            pack_id=core_pack_id,
            title_fa="موی کوتاه پایه",
            title_en="Essential Straight Bob",
            category=AppearanceCategory.HAIR,
            subcategory=AppearanceSubcategory.STRAIGHT_BOB,
            version="1.0.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.MARSCHNER_COSSERAT_HAIR,
            seed_recipe_id="cosserat_hair_bundle_v2",
            seed_parameters={
                "strand_count": 12,
                "vertices_per_strand": 8,
                "curl_frequency_milli": 400,
                "curl_radius_microns": 300,
                "strand_length_microns": 180_000,
                "melanin_milli": 650,
                "pheomelanin_milli": 180,
                "cuticle_tilt_deg_milli": 2000,
                "style_seed": "core_bob_001",
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="lut.anamorphic.essential.001",
            pack_id=core_pack_id,
            title_fa="تصحیح رنگ پایه سینمایی",
            title_en="Essential Anamorphic Teal-Orange LUT",
            category=AppearanceCategory.COLOR_LUT,
            subcategory=AppearanceSubcategory.ANAMORPHIC_TEAL_ORANGE_LUT,
            version="1.0.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(8, 8),
            dependencies=(),
            render_profile=RenderProfileKind.ASC_CDL_3D_LUT,
            seed_recipe_id="cinematic_3d_lut_v2",
            seed_parameters={
                "grid_size": 5,
                "temperature_mired_shift": -12,
                "contrast_milli": 1120,
                "saturation_milli": 1080,
                "hue_deg_milli": 4000,
                "slope_r_milli": 1040,
                "slope_g_milli": 1000,
                "slope_b_milli": 970,
                "offset_r_milli": 5,
                "offset_g_milli": 0,
                "offset_b_milli": 8,
                "power_r_milli": 980,
                "power_g_milli": 1000,
                "power_b_milli": 1020,
                "lut_title": "NAGAR Essential Teal Orange",
            },
        ),
    )

    # 2. Optional Hair Cinema Collection Pack
    hair_pack_id = "hair_cinema_collection_v1"
    hair_assets = (
        build_appearance_asset_descriptor(
            asset_id="hair.curly.long.001",
            pack_id=hair_pack_id,
            title_fa="موی فر بلند سینمایی",
            title_en="Cinematic Long Curly Hair",
            category=AppearanceCategory.HAIR,
            subcategory=AppearanceSubcategory.CURLY_LONG,
            version="1.2.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(32, 32),
            dependencies=(),
            render_profile=RenderProfileKind.MARSCHNER_COSSERAT_HAIR,
            seed_recipe_id="cosserat_hair_bundle_v2",
            seed_parameters={
                "strand_count": 24,
                "vertices_per_strand": 12,
                "curl_frequency_milli": 18_500,
                "curl_radius_microns": 8_500,
                "strand_length_microns": 420_000,
                "melanin_milli": 480,
                "pheomelanin_milli": 320,
                "cuticle_tilt_deg_milli": 2200,
                "style_seed": "cinema_curly_long_001",
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="hair.wavy.cinematic.001",
            pack_id=hair_pack_id,
            title_fa="موی موج‌دار استودیویی",
            title_en="Cinematic Wavy Hair",
            category=AppearanceCategory.HAIR,
            subcategory=AppearanceSubcategory.WAVY_CINEMATIC,
            version="1.2.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(32, 32),
            dependencies=(),
            render_profile=RenderProfileKind.MARSCHNER_COSSERAT_HAIR,
            seed_recipe_id="cosserat_hair_bundle_v2",
            seed_parameters={
                "strand_count": 20,
                "vertices_per_strand": 10,
                "curl_frequency_milli": 7_200,
                "curl_radius_microns": 5_000,
                "strand_length_microns": 360_000,
                "melanin_milli": 260,
                "pheomelanin_milli": 540,
                "cuticle_tilt_deg_milli": 1900,
                "style_seed": "cinema_wavy_001",
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="hair.braided.crown.001",
            pack_id=hair_pack_id,
            title_fa="بافت تاج سلطنتی",
            title_en="Royal Braided Crown",
            category=AppearanceCategory.HAIR,
            subcategory=AppearanceSubcategory.BRAIDED_CROWN,
            version="1.2.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(32, 32),
            dependencies=(),
            render_profile=RenderProfileKind.MARSCHNER_COSSERAT_HAIR,
            seed_recipe_id="cosserat_hair_bundle_v2",
            seed_parameters={
                "strand_count": 28,
                "vertices_per_strand": 10,
                "curl_frequency_milli": 24_000,
                "curl_radius_microns": 4_200,
                "strand_length_microns": 310_000,
                "melanin_milli": 820,
                "pheomelanin_milli": 110,
                "cuticle_tilt_deg_milli": 2400,
                "style_seed": "cinema_braid_001",
            },
        ),
    )

    # 3. Optional Makeup Editorial Pro Pack
    makeup_pack_id = "makeup_editorial_pro_v1"
    makeup_assets = (
        build_appearance_asset_descriptor(
            asset_id="makeup.lipstick.satin.001",
            pack_id=makeup_pack_id,
            title_fa="رژ لب ساتن یاقوتی",
            title_en="Ruby Satin Lipstick",
            category=AppearanceCategory.MAKEUP,
            subcategory=AppearanceSubcategory.LIPSTICK_SATIN,
            version="1.1.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.KUBELKA_MUNK_MAKEUP_LAYER,
            seed_recipe_id="kubelka_munk_makeup_atlas_v2",
            seed_parameters={
                "k_r_milli": 1200,
                "k_g_milli": 14_500,
                "k_b_milli": 18_200,
                "s_r_milli": 9_800,
                "s_g_milli": 3_400,
                "s_b_milli": 3_100,
                "pigment_thickness_um": 38,
                "gloss_ior_milli": 1490,
                "feather_falloff_milli": 680,
                "region_code": "lips_satin_ruby",
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="makeup.eyeshadow.smoky.001",
            pack_id=makeup_pack_id,
            title_fa="سایه چشم دودی سینمایی",
            title_en="Editorial Smoky Eyeshadow",
            category=AppearanceCategory.MAKEUP,
            subcategory=AppearanceSubcategory.EYESHADOW_SMOKY,
            version="1.1.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.KUBELKA_MUNK_MAKEUP_LAYER,
            seed_recipe_id="kubelka_munk_makeup_atlas_v2",
            seed_parameters={
                "k_r_milli": 11_200,
                "k_g_milli": 12_400,
                "k_b_milli": 9_600,
                "s_r_milli": 4_200,
                "s_g_milli": 4_100,
                "s_b_milli": 5_300,
                "pigment_thickness_um": 24,
                "gloss_ior_milli": 1380,
                "feather_falloff_milli": 520,
                "region_code": "eyelid_smoky_obsidian",
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="makeup.eyeliner.winged.001",
            pack_id=makeup_pack_id,
            title_fa="خط چشم بالدار مشکی",
            title_en="Precision Winged Eyeliner",
            category=AppearanceCategory.MAKEUP,
            subcategory=AppearanceSubcategory.EYELINER_WINGED,
            version="1.1.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.KUBELKA_MUNK_MAKEUP_LAYER,
            seed_recipe_id="kubelka_munk_makeup_atlas_v2",
            seed_parameters={
                "k_r_milli": 24_000,
                "k_g_milli": 24_500,
                "k_b_milli": 23_800,
                "s_r_milli": 2_200,
                "s_g_milli": 2_200,
                "s_b_milli": 2_400,
                "pigment_thickness_um": 45,
                "gloss_ior_milli": 1520,
                "feather_falloff_milli": 840,
                "region_code": "eyeliner_wing_carbon",
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="makeup.contour.sculpt.001",
            pack_id=makeup_pack_id,
            title_fa="کانتور حجم‌دهنده چهره",
            title_en="Sculpting Warm Contour",
            category=AppearanceCategory.MAKEUP,
            subcategory=AppearanceSubcategory.CONTOUR_SCULPT,
            version="1.1.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.KUBELKA_MUNK_MAKEUP_LAYER,
            seed_recipe_id="kubelka_munk_makeup_atlas_v2",
            seed_parameters={
                "k_r_milli": 6_400,
                "k_g_milli": 9_100,
                "k_b_milli": 12_800,
                "s_r_milli": 6_800,
                "s_g_milli": 5_600,
                "s_b_milli": 4_400,
                "pigment_thickness_um": 18,
                "gloss_ior_milli": 1350,
                "feather_falloff_milli": 420,
                "region_code": "cheek_hollow_contour",
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="makeup.blush.dewy.001",
            pack_id=makeup_pack_id,
            title_fa="رژگونه شبنمی گلبهی",
            title_en="Dewy Peach Rose Blush",
            category=AppearanceCategory.MAKEUP,
            subcategory=AppearanceSubcategory.BLUSH_DEWY,
            version="1.1.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.KUBELKA_MUNK_MAKEUP_LAYER,
            seed_recipe_id="kubelka_munk_makeup_atlas_v2",
            seed_parameters={
                "k_r_milli": 2_100,
                "k_g_milli": 8_900,
                "k_b_milli": 10_400,
                "s_r_milli": 8_600,
                "s_g_milli": 5_200,
                "s_b_milli": 4_900,
                "pigment_thickness_um": 16,
                "gloss_ior_milli": 1460,
                "feather_falloff_milli": 390,
                "region_code": "malar_dewy_blush",
            },
        ),
    )

    # 4. Optional Skin Morpheus SSS & Facial Features Pack
    skin_pack_id = "skin_morpheus_sss_v1"
    skin_assets = (
        build_appearance_asset_descriptor(
            asset_id="skin.chromophore.melanin.001",
            pack_id=skin_pack_id,
            title_fa="نقشه ملانین و هموگلوبین مورفئوس",
            title_en="Morpheus Spectral Chromophore Map",
            category=AppearanceCategory.SKIN,
            subcategory=AppearanceSubcategory.CHROMOPHORE_MELANIN_MAP,
            version="1.1.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(20, 20),
            dependencies=(),
            render_profile=RenderProfileKind.SPECTRAL_CHROMOPHORE_SSS,
            seed_recipe_id="skin_chromophore_pore_v2",
            seed_parameters={
                "melanin_base_milli": 115,
                "eumelanin_ratio_milli": 810,
                "blood_base_milli": 28,
                "oxygenation_milli": 820,
                "pore_depth_milli": 310,
                "pore_seed": "morpheus_sss_olive_001",
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="facial.beard.groom.001",
            pack_id=skin_pack_id,
            title_fa="ریش کلاسیک آراسته",
            title_en="Full Groomed Cinema Beard",
            category=AppearanceCategory.FACIAL_FEATURES,
            subcategory=AppearanceSubcategory.BEARD_FULL_GROOM,
            version="1.1.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.MARSCHNER_COSSERAT_HAIR,
            seed_recipe_id="facial_hair_lash_cards_v2",
            seed_parameters={
                "card_count": 24,
                "arc_span_microns": 85_000,
                "fiber_length_microns": 28_000,
                "curvature_milli": 420,
                "melanin_milli": 760,
                "groom_seed": "beard_full_groom_001",
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="facial.eyelash.arc.001",
            pack_id=skin_pack_id,
            title_fa="مژه پرپشت قوسی",
            title_en="Volume Arc Eyelashes",
            category=AppearanceCategory.FACIAL_FEATURES,
            subcategory=AppearanceSubcategory.EYELASH_VOLUME_ARC,
            version="1.1.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.MARSCHNER_COSSERAT_HAIR,
            seed_recipe_id="facial_hair_lash_cards_v2",
            seed_parameters={
                "card_count": 18,
                "arc_span_microns": 28_000,
                "fiber_length_microns": 11_000,
                "curvature_milli": 950,
                "melanin_milli": 920,
                "groom_seed": "eyelash_volume_arc_001",
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="facial.eyebrow.feathered.001",
            pack_id=skin_pack_id,
            title_fa="ابروی هاشور طبیعی",
            title_en="Feathered Editorial Eyebrows",
            category=AppearanceCategory.FACIAL_FEATURES,
            subcategory=AppearanceSubcategory.EYEBROW_FEATHERED,
            version="1.1.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.MARSCHNER_COSSERAT_HAIR,
            seed_recipe_id="facial_hair_lash_cards_v2",
            seed_parameters={
                "card_count": 16,
                "arc_span_microns": 42_000,
                "fiber_length_microns": 9_000,
                "curvature_milli": 310,
                "melanin_milli": 790,
                "groom_seed": "eyebrow_feathered_001",
            },
        ),
    )

    # 5. Optional Wardrobe Iridescent & Charlie Sheen Pack
    wardrobe_pack_id = "wardrobe_iridescent_v1"
    wardrobe_assets = (
        build_appearance_asset_descriptor(
            asset_id="wardrobe.silk.iridescent.001",
            pack_id=wardrobe_pack_id,
            title_fa="حریر رنگین‌کمانی فیزیکی",
            title_en="Airy Iridescent Silk Drape",
            category=AppearanceCategory.WARDROBE,
            subcategory=AppearanceSubcategory.SILK_IRIDESCENT_DRAPE,
            version="1.0.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.AIRY_CHARLIE_WARDROBE_BRDF,
            seed_recipe_id="wardrobe_brdf_lut_v2",
            seed_parameters={
                "thickness_nm": 430,
                "film_ior_milli": 1420,
                "substrate_ior_milli": 1620,
                "roughness_milli": 180,
                "angle_samples": 32,
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="wardrobe.velvet.charlie.001",
            pack_id=wardrobe_pack_id,
            title_fa="مخمل میکروفایبر استودیویی",
            title_en="Charlie Microfiber Velvet Sheen",
            category=AppearanceCategory.WARDROBE,
            subcategory=AppearanceSubcategory.VELVET_CHARLIE_SHEEN,
            version="1.0.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.AIRY_CHARLIE_WARDROBE_BRDF,
            seed_recipe_id="wardrobe_brdf_lut_v2",
            seed_parameters={
                "thickness_nm": 120,
                "film_ior_milli": 1360,
                "substrate_ior_milli": 1550,
                "roughness_milli": 480,
                "angle_samples": 32,
            },
        ),
    )

    # 6. Optional Grime & SFX Atelier Pack
    grime_pack_id = "grime_sfx_atelier_v1"
    grime_assets = (
        build_appearance_asset_descriptor(
            asset_id="grime.scar.cinematic.001",
            pack_id=grime_pack_id,
            title_fa="زخم و گریم سینمایی",
            title_en="Cinematic Prosthetic Scar Layer",
            category=AppearanceCategory.GRIME_FX,
            subcategory=AppearanceSubcategory.CINEMATIC_SCAR,
            version="1.0.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.KUBELKA_MUNK_MAKEUP_LAYER,
            seed_recipe_id="kubelka_munk_makeup_atlas_v2",
            seed_parameters={
                "k_r_milli": 4_200,
                "k_g_milli": 15_400,
                "k_b_milli": 17_800,
                "s_r_milli": 7_100,
                "s_g_milli": 3_900,
                "s_b_milli": 3_600,
                "pigment_thickness_um": 55,
                "gloss_ior_milli": 1410,
                "feather_falloff_milli": 760,
                "region_code": "prosthetic_scar_bridge",
            },
        ),
        build_appearance_asset_descriptor(
            asset_id="grime.rain.wetness.001",
            pack_id=grime_pack_id,
            title_fa="لایه خیسی باران کرونوس",
            title_en="CHRONOS Rain Wetness Specular Mask",
            category=AppearanceCategory.GRIME_FX,
            subcategory=AppearanceSubcategory.RAIN_WETNESS_MASK,
            version="1.0.0",
            license_id=lic,
            compatible_rigs=rigs,
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.KUBELKA_MUNK_MAKEUP_LAYER,
            seed_recipe_id="kubelka_munk_makeup_atlas_v2",
            seed_parameters={
                "k_r_milli": 350,
                "k_g_milli": 380,
                "k_b_milli": 410,
                "s_r_milli": 1_800,
                "s_g_milli": 1_850,
                "s_b_milli": 1_950,
                "pigment_thickness_um": 12,
                "gloss_ior_milli": 1333,
                "feather_falloff_milli": 280,
                "region_code": "chronos_rain_film",
            },
        ),
    )

    bundles = (
        SignedAppearancePackBundle.sign_and_create(
            pack_id=core_pack_id,
            pack_kind=PackKind.RESOURCE_PACK,
            title_fa="بسته ضروری ظاهر استودیو",
            title_en="Core Appearance Essential Pack",
            tier="core",
            version="1.0.0",
            mandatory=True,
            assets=core_assets,
            key_ring=effective_ring,
            ed25519_private_seed=ed_seed,
        ),
        SignedAppearancePackBundle.sign_and_create(
            pack_id=hair_pack_id,
            pack_kind=PackKind.RESOURCE_PACK,
            title_fa="مجموعه موی سینمایی",
            title_en="Hair Cinema Collection Pack",
            tier="cinema_hd",
            version="1.2.0",
            mandatory=False,
            assets=hair_assets,
            key_ring=effective_ring,
            ed25519_private_seed=ed_seed,
        ),
        SignedAppearancePackBundle.sign_and_create(
            pack_id=makeup_pack_id,
            pack_kind=PackKind.RESOURCE_PACK,
            title_fa="مجموعه آرایش حرفه‌ای ادیتوریال",
            title_en="Makeup Editorial Pro Pack",
            tier="standard",
            version="1.1.0",
            mandatory=False,
            assets=makeup_assets,
            key_ring=effective_ring,
            ed25519_private_seed=ed_seed,
        ),
        SignedAppearancePackBundle.sign_and_create(
            pack_id=skin_pack_id,
            pack_kind=PackKind.RESOURCE_PACK,
            title_fa="بسته پوست و اجزای چهره مورفئوس",
            title_en="Skin Morpheus SSS & Facial Features Pack",
            tier="cinema_hd",
            version="1.1.0",
            mandatory=False,
            assets=skin_assets,
            key_ring=effective_ring,
            ed25519_private_seed=ed_seed,
        ),
        SignedAppearancePackBundle.sign_and_create(
            pack_id=wardrobe_pack_id,
            pack_kind=PackKind.RESOURCE_PACK,
            title_fa="بسته پارچه و لباس رنگین‌کمانی",
            title_en="Wardrobe Iridescent & Velvet Pack",
            tier="standard",
            version="1.0.0",
            mandatory=False,
            assets=wardrobe_assets,
            key_ring=effective_ring,
            ed25519_private_seed=ed_seed,
        ),
        SignedAppearancePackBundle.sign_and_create(
            pack_id=grime_pack_id,
            pack_kind=PackKind.RESOURCE_PACK,
            title_fa="کارگاه گریم و جلوه‌های ویژه",
            title_en="Grime & SFX Atelier Pack",
            tier="standard",
            version="1.0.0",
            mandatory=False,
            assets=grime_assets,
            key_ring=effective_ring,
            ed25519_private_seed=ed_seed,
        ),
    )
    return AppearanceMarketplaceCatalog(bundles, key_ring=effective_ring)
