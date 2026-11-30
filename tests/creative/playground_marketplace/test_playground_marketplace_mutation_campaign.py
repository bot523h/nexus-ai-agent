"""Popperian Mutation Campaign (60/60 True Source Mutations) for the PUBG-style
appearance marketplace package (``nexus_ai_agent.creative.playground_marketplace``).

Executes 60 distinct implementation mutations (M001–M060, 12 per module × 5
modules) loaded via ``importlib.util.spec_from_file_location`` without evicting
C-extensions (``numpy``, ``av``) from ``sys.modules`` (Golden Rule #3).
Proves 100% (60/60) mutation kill rate (0 survivors) on an oracle that passes
on the unmutated baseline. Each oracle pins an exact contract — a known-answer
value, a fail-closed refusal, or a boundary decision — never a tolerance
loose enough to let the mutant squeak through.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
MP_SRC = REPO_ROOT / "src" / "nexus_ai_agent" / "creative" / "playground_marketplace"
MP_PKG = "nexus_ai_agent.creative.playground_marketplace"


#: Every mutant module is written beside its source module (the modules resolve
#: sibling assets through ``Path(__file__).parents[2]``, so a ``/tmp`` copy would
#: break import-time path math) and carries this prefix so residue is greppable.
_MUTANT_PREFIX = ".marketplace_mutant_"


def _unlink_mutants() -> list[Path]:
    """Delete mutant modules; return what was found (empty means the package is clean)."""
    found = sorted(MP_SRC.glob(f"{_MUTANT_PREFIX}*"))
    for path in found:
        path.unlink(missing_ok=True)
    return found


@pytest.fixture(scope="module", autouse=True)
def _mutant_hygiene() -> Iterator[None]:
    """The campaign may not leave a single mutant module inside the package.

    ``load_mutated_module`` already unlinks in a ``finally``, which covers an
    assertion or an oracle failure. It cannot cover a killed interpreter, so the
    campaign also clears residue on entry and fails loudly on residue at exit —
    a leftover ``.marketplace_mutant_*`` file inside ``src/`` would otherwise be
    collected as production code by every later run.
    """
    _unlink_mutants()
    yield
    residue = _unlink_mutants()
    assert residue == [], f"mutation campaign left mutant modules in the package: {residue}"


def load_mutated_module(
    source_filename: str,
    old_fragment: str,
    new_fragment: str,
    mutant_id: str,
) -> Any:
    """Create and load a dynamically mutated module under a unique module name.

    CRUCIAL (Golden Rule #3): preserves all C-extensions in sys.modules.
    """
    src_file = MP_SRC / source_filename
    source_code = src_file.read_text(encoding="utf-8")
    if old_fragment not in source_code:
        raise ValueError(
            f"Mutant {mutant_id}: old_fragment not found in {source_filename}:\n{old_fragment}"
        )
    mutated_code = source_code.replace(old_fragment, new_fragment, 1)

    # IMPORTANT: the mutant must be a *sibling* of the source module —
    # ``DEFAULT_PWA_CLIENT_JS_PATH`` resolves via ``Path(__file__).parents[2]``,
    # so a /tmp file would break import-time path math.
    mod_stem = src_file.stem
    mod_name = f"marketplace_mutant_{mutant_id.lower()}"
    tmp_path = MP_SRC / f".{mod_name}_{mod_stem}.py"
    tmp_path.write_text(mutated_code, encoding="utf-8")

    try:
        spec = importlib.util.spec_from_file_location(mod_name, tmp_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load spec for mutant {mutant_id}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        return mod
    finally:
        tmp_path.unlink(missing_ok=True)


def run_mutation_kill_probe(
    source_filename: str,
    old_fragment: str,
    new_fragment: str,
    mutant_id: str,
    oracle: Callable[[Any], None],
) -> None:
    """Prove oracle passes on baseline module and is killed (fails) on mutated module."""
    mod_stem = Path(source_filename).stem
    baseline_mod = importlib.import_module(f"{MP_PKG}.{mod_stem}")
    oracle(baseline_mod)

    mutant_mod = load_mutated_module(source_filename, old_fragment, new_fragment, mutant_id)
    try:
        oracle(mutant_mod)
        killed = False
    except Exception:
        killed = True
    except BaseException as exc:
        if "Failed" in type(exc).__name__:
            killed = True
        else:
            raise
    assert killed, f"Mutant {mutant_id} survived oracle!"


def _fresh_catalog() -> Any:
    from nexus_ai_agent.creative.playground_marketplace import build_default_marketplace_catalog

    return build_default_marketplace_catalog()


def _install_device(tmp_path: Path, pack_ids: tuple[str, ...] = ("core_appearance_essential_v1",)):
    from nexus_ai_agent.creative.playground_marketplace import DevicePwaPackInstaller

    device = DevicePwaPackInstaller(
        device_root=tmp_path / "device",
        catalog=_fresh_catalog(),
        quota_limit_bytes=64 * 1024 * 1024,
    )
    for pack_id in pack_ids:
        device.download_pack_chunked(pack_id, chunk_size_bytes=512)
    return device


def _install_intent(tmp_path: Path):
    from nexus_ai_agent.creative.playground_marketplace import (
        AppearanceCreativeIntent,
        SignedDeviceAssetHandoffToken,
    )

    device = _install_device(tmp_path)
    intent = AppearanceCreativeIntent(
        intent_id="mutation-intent",
        project_id="mutation-project",
        base_revision_id="rev-mutation-0001",
        target_rig="morpheus.human.v2",
        preferred_asset_ids=("skin.pore.essential.001", "hair.bob.essential.001"),
        residency_mode="SIGNED_UPLOAD_HANDOFF",
    )
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="mutation-token",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[a.content_hash for p in device.catalog.list_packs() for a in p.assets],
        key_ring=device.catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    return device, intent, token


def _fresh_token(mod, **overrides: Any) -> Any:
    kwargs: dict[str, Any] = {
        "token_id": "mutation-token",
        "project_id": "mutation-project",
        "base_revision_id": "rev-mutation-0001",
        "authorized_hashes": ["0" * 64, "1" * 64],
        "key_ring": _fresh_catalog().key_ring,
        "expires_at_epoch_s": 1_800_000_000,
    }
    kwargs.update(overrides)
    return mod.SignedDeviceAssetHandoffToken.issue(**kwargs)


# ── appearance_catalog.py MUTATIONS: M001–M012 ─────────────────────────────


def test_m001_kill_rfc6962_leaf_prefix() -> None:
    """M001: leaf-hash domain separator 0x00 -> 0x01 breaks RFC 6962 KAT."""

    def oracle(mod: Any) -> None:
        digest = mod.compute_rfc6962_leaf_hash("hair.bob.essential.001", "11" * 32).hex()
        assert digest == "630fc6b0c017e5c64b340bc54ba71b137367d5f35b42bf443bd6524e696ba603"

    run_mutation_kill_probe(
        "appearance_catalog.py",
        '_LEAF_PREFIX: Final[bytes] = b"\\x00"',
        '_LEAF_PREFIX: Final[bytes] = b"\\x01"',
        "M001",
        oracle,
    )


def test_m002_kill_rfc6962_node_prefix() -> None:
    """M002: node-hash domain separator 0x01 -> 0x02 breaks root KAT."""

    def oracle(mod: Any) -> None:
        leaves = [("a.b.c", "11" * 32), ("d.e.f", "22" * 32), ("g.h.i", "33" * 32)]
        assert mod.compute_rfc6962_merkle_root(leaves) == (
            "93b10d95458e2ce1364fef5254d938b3bd9c5324957a63fd738b35417d3c4598"
        )

    run_mutation_kill_probe(
        "appearance_catalog.py",
        '_NODE_PREFIX: Final[bytes] = b"\\x01"',
        '_NODE_PREFIX: Final[bytes] = b"\\x02"',
        "M002",
        oracle,
    )


def test_m003_kill_rfc6962_odd_node_promotion() -> None:
    """M003: dropping odd-node promotion corrupts the root for odd leaf counts."""

    def oracle(mod: Any) -> None:
        leaves = [("a.b.c", "11" * 32), ("d.e.f", "22" * 32), ("g.h.i", "33" * 32)]
        assert mod.compute_rfc6962_merkle_root(leaves) == (
            "93b10d95458e2ce1364fef5254d938b3bd9c5324957a63fd738b35417d3c4598"
        )

    run_mutation_kill_probe(
        "appearance_catalog.py",
        "            next_level.append(level[-1])",
        "            pass",
        "M003",
        oracle,
    )


def test_m004_kill_seed_parameter_bool_rejection() -> None:
    """M004: accepting bool seed params corrupts deterministic hydrators."""

    def oracle(mod: Any) -> None:
        from nexus_ai_agent.creative.playground_marketplace import AppearanceCatalogError

        with pytest.raises(AppearanceCatalogError):
            mod._validate_seed_parameters({"strand_count": True})

    run_mutation_kill_probe(
        "appearance_catalog.py",
        "if isinstance(val, bool) or isinstance(val, float):",
        "if isinstance(val, float):",
        "M004",
        oracle,
    )


def test_m005_kill_descriptor_zero_size_boundary() -> None:
    """M005: allowing size_bytes == 0 overflows downstream byte accounting."""

    def oracle(mod: Any) -> None:

        from nexus_ai_agent.creative.playground_marketplace import AppearanceCatalogError

        catalog = _fresh_catalog()
        desc = catalog.get_pack("core_appearance_essential_v1").assets[0]
        with pytest.raises(AppearanceCatalogError):
            mod.AppearanceAssetDescriptor(
                **{**{f: getattr(desc, f) for f in desc.__dataclass_fields__}, "size_bytes": 0}
            )

    run_mutation_kill_probe(
        "appearance_catalog.py",
        "not _is_strict_int(self.size_bytes) or self.size_bytes <= 0",
        "not _is_strict_int(self.size_bytes) or self.size_bytes < 0",
        "M005",
        oracle,
    )


def test_m006_kill_unknown_seed_recipe_acceptance() -> None:
    """M006: flipping the unknown-recipe guard bricks every valid descriptor."""

    def oracle(mod: Any) -> None:
        catalog = _fresh_catalog()
        desc = catalog.get_pack("core_appearance_essential_v1").assets[0]
        rebuilt = mod.AppearanceAssetDescriptor(
            **{f: getattr(desc, f) for f in desc.__dataclass_fields__}
        )
        assert rebuilt.seed_recipe_id == desc.seed_recipe_id

    run_mutation_kill_probe(
        "appearance_catalog.py",
        "if self.seed_recipe_id not in SEED_RECIPE_IDS:",
        "if self.seed_recipe_id in SEED_RECIPE_IDS:",
        "M006",
        oracle,
    )


def test_m007_kill_seed_integer_range_guard() -> None:
    """M007: `or` -> `and` lets out-of-range seed parameters hydrate garbage."""

    def oracle(mod: Any) -> None:
        from nexus_ai_agent.creative.playground_marketplace import AppearanceCatalogError

        with pytest.raises(AppearanceCatalogError):
            mod.AppearanceSeedHydratorV2._req_int({"n": 11}, "n", lo=0, hi=10)

    run_mutation_kill_probe(
        "appearance_catalog.py",
        "if val < lo or val > hi:",
        "if val < lo and val > hi:",
        "M007",
        oracle,
    )


def test_m008_kill_merkle_proof_error_swallow() -> None:
    """M008: returning True on leaf-construction failure forges inclusions."""

    def oracle(mod: Any) -> None:
        assert mod.verify_merkle_inclusion_proof("bad id", "0" * 64, "0" * 64, ()) is False

    run_mutation_kill_probe(
        "appearance_catalog.py",
        "    except AppearanceCatalogError:\n        return False",
        "    except AppearanceCatalogError:\n        return True",
        "M008",
        oracle,
    )


def test_m009_kill_mandatory_type_guard_flip() -> None:
    """M009: flipped mandatory bool guard lets a non-bool core bundle through."""

    def oracle(mod: Any) -> None:

        from nexus_ai_agent.creative.playground_marketplace import AppearanceCatalogError

        catalog = _fresh_catalog()
        bundle = catalog.get_pack("core_appearance_essential_v1")
        with pytest.raises(AppearanceCatalogError):
            mod.SignedAppearancePackBundle(
                **{
                    **{f: getattr(bundle, f) for f in bundle.__dataclass_fields__},
                    "mandatory": "yes",
                }
            )

    run_mutation_kill_probe(
        "appearance_catalog.py",
        "if not isinstance(self.mandatory, bool):",
        "if isinstance(self.mandatory, bool):",
        "M009",
        oracle,
    )


def test_m010_kill_core_tier_mandatory_enforcement() -> None:
    """M010: flipping core/mandatory coupling lets unsigned core bundles exist."""

    def oracle(mod: Any) -> None:
        from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
            AppearanceCategory,
            AppearanceSubcategory,
            PackKind,
            RenderProfileKind,
            build_appearance_asset_descriptor,
        )

        asset = build_appearance_asset_descriptor(
            asset_id="mut.core.001",
            pack_id="mut_core_v1",
            title_fa="تست",
            title_en="Mutation Core",
            category=AppearanceCategory.HAIR,
            subcategory=AppearanceSubcategory.STRAIGHT_BOB,
            version="1.0.0",
            license_id="NAGAR-STUDIO-COMMERCIAL-V1",
            compatible_rigs=("morpheus.human.v2",),
            texture_resolution=(16, 16),
            dependencies=(),
            render_profile=RenderProfileKind.MARSCHNER_COSSERAT_HAIR,
            seed_recipe_id="cosserat_hair_bundle_v2",
            seed_parameters={
                "strand_count": 4,
                "vertices_per_strand": 4,
                "curl_frequency_milli": 500,
                "curl_radius_microns": 2000,
                "cuticle_tilt_deg_milli": 2000,
                "melanin_milli": 700,
                "pheomelanin_milli": 100,
                "strand_length_microns": 150000,
                "style_seed": "mut_core_001",
            },
        )
        resigned = mod.SignedAppearancePackBundle.sign_and_create(
            pack_id="mut_core_v1",
            pack_kind=PackKind.RESOURCE_PACK,
            title_fa="تست",
            title_en="Mutation Core",
            tier="core",
            version="1.0.0",
            mandatory=True,
            assets=(asset,),
            key_ring=_fresh_catalog().key_ring,
        )
        assert resigned.mandatory is True

    run_mutation_kill_probe(
        "appearance_catalog.py",
        'if self.tier == "core" and not self.mandatory:',
        'if self.tier == "core" and self.mandatory:',
        "M010",
        oracle,
    )


def test_m011_kill_resource_pack_boundary_flip() -> None:
    """M011: boundary flip rejects every legitimate RESOURCE_PACK."""

    def oracle(mod: Any) -> None:
        from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import PackKind

        mod.assert_resource_pack_boundary(
            PackKind.RESOURCE_PACK,
            payload_metadata={"title": "clean"},
            filenames=("asset.bin",),
        )

    run_mutation_kill_probe(
        "appearance_catalog.py",
        "kind is not PackKind.RESOURCE_PACK",
        "kind is PackKind.RESOURCE_PACK",
        "M011",
        oracle,
    )


def test_m012_kill_bundle_sort_order_inversion() -> None:
    """M012: inverted sortedness guard rejects every valid sorted bundle."""

    def oracle(mod: Any) -> None:
        catalog = _fresh_catalog()
        bundle = catalog.get_pack("core_appearance_essential_v1")
        rebuilt = mod.SignedAppearancePackBundle(
            **{f: getattr(bundle, f) for f in bundle.__dataclass_fields__}
        )
        assert rebuilt.hmac_signature == bundle.hmac_signature

    run_mutation_kill_probe(
        "appearance_catalog.py",
        "if ids != sorted(ids) or len(set(ids)) != len(ids):",
        "if ids == sorted(ids) or len(set(ids)) != len(ids):",
        "M012",
        oracle,
    )


# ── appearance_resolver.py MUTATIONS: M013–M024 ────────────────────────────


def test_m013_kill_residency_mode_gate_flip() -> None:
    """M013: flipped residency guard rejects every legitimate SERVER_CAS intent."""

    def oracle(mod: Any) -> None:
        intent = mod.AppearanceCreativeIntent(
            intent_id="m013",
            project_id="m013-project",
            base_revision_id="rev-m013",
            target_rig="morpheus.human.v2",
            residency_mode="SERVER_CAS",
        )
        assert intent.residency_mode == "SERVER_CAS"

    run_mutation_kill_probe(
        "appearance_resolver.py",
        "if self.residency_mode not in RESIDENCY_MODES:",
        "if self.residency_mode in RESIDENCY_MODES:",
        "M013",
        oracle,
    )


def test_m014_kill_traversal_guard_inversion() -> None:
    """M014: flipped '..' guard bricks every clean token containing no '..'."""

    def oracle(mod: Any) -> None:
        assert mod._require_clean_token("name", "cleanToken_1") == "cleanToken_1"

    run_mutation_kill_probe(
        "appearance_resolver.py",
        '"/" in value or "\\\\" in value or ".." in value or "\\x00" in value',
        '"/" in value or "\\\\" in value or ".." not in value or "\\x00" in value',
        "M014",
        oracle,
    )


def test_m015_kill_handoff_expiry_boundary() -> None:
    """M015: `>=` -> `>` lets a token verify at the exact expiry instant."""

    def oracle(mod: Any) -> None:
        key_ring = _fresh_catalog().key_ring
        token = _fresh_token(mod, expires_at_epoch_s=1_800_000_000)
        assert (
            token.verify(
                key_ring,
                project_id="mutation-project",
                base_revision_id="rev-mutation-0001",
                required_hashes=["0" * 64],
                now_epoch_s=1_800_000_000,
            )
            is False
        )

    run_mutation_kill_probe(
        "appearance_resolver.py",
        "if now_ts >= self.expires_at_epoch_s:",
        "if now_ts > self.expires_at_epoch_s:",
        "M015",
        oracle,
    )


def test_m016_kill_handoff_project_compare_negation() -> None:
    """M016: negated project compare accepts exactly the wrong project."""

    def oracle(mod: Any) -> None:
        key_ring = _fresh_catalog().key_ring
        token = _fresh_token(mod)
        assert (
            token.verify(
                key_ring,
                project_id="mutation-project",
                base_revision_id="rev-mutation-0001",
                required_hashes=["0" * 64],
                now_epoch_s=1_700_000_000,
            )
            is True
        )

    run_mutation_kill_probe(
        "appearance_resolver.py",
        "if not hmac.compare_digest(self.project_id, project_id):",
        "if hmac.compare_digest(self.project_id, project_id):",
        "M016",
        oracle,
    )


def test_m017_kill_handoff_subset_authorization_flip() -> None:
    """M017: flipped subset guard rejects every properly authorized subset."""

    def oracle(mod: Any) -> None:
        key_ring = _fresh_catalog().key_ring
        token = _fresh_token(mod)
        assert (
            token.verify(
                key_ring,
                project_id="mutation-project",
                base_revision_id="rev-mutation-0001",
                required_hashes=["0" * 64],
                now_epoch_s=1_700_000_000,
            )
            is True
        )

    run_mutation_kill_probe(
        "appearance_resolver.py",
        "if not set(required_hashes).issubset(set(self.authorized_hashes)):",
        "if set(required_hashes).issubset(set(self.authorized_hashes)):",
        "M017",
        oracle,
    )


def test_m018_kill_handoff_signature_negation() -> None:
    """M018: negated HMAC compare accepts exactly the wrong signature."""

    def oracle(mod: Any) -> None:
        key_ring = _fresh_catalog().key_ring
        token = _fresh_token(mod)
        assert (
            token.verify(
                key_ring,
                project_id="mutation-project",
                base_revision_id="rev-mutation-0001",
                required_hashes=["0" * 64],
                now_epoch_s=1_700_000_000,
            )
            is True
        )

    run_mutation_kill_probe(
        "appearance_resolver.py",
        "return hmac.compare_digest(expected_sig, self.hmac_signature)",
        "return not hmac.compare_digest(expected_sig, self.hmac_signature)",
        "M018",
        oracle,
    )


def test_m019_kill_kubelka_munk_denominator() -> None:
    """M019: minus in the two-flux denominator breaks the reflectance KAT."""

    def oracle(mod: Any) -> None:
        r_km, t_km, r_comp = mod.evaluate_kubelka_munk_layer(
            np.array([0.6, 0.5, 0.4]),
            np.array([0.05, 0.08, 0.12]),
            np.array([0.2, 0.3, 0.4]),
            0.75,
        )
        assert np.allclose(r_km, (0.125869, 0.17372113, 0.21267323), atol=1e-9)
        assert np.allclose(t_km, (0.83735924, 0.76817023, 0.70162634), atol=1e-9)
        assert np.allclose(r_comp, (0.58093881, 0.49682923, 0.42789368), atol=1e-9)

    run_mutation_kill_probe(
        "appearance_resolver.py",
        "a_c * sinh_u + b_c * cosh_u",
        "a_c * sinh_u - b_c * cosh_u",
        "M019",
        oracle,
    )


def test_m020_kill_kubelka_munk_scattering_floor() -> None:
    """M020: zero scattering floor produces NaN chroma — KAT diverges."""

    def oracle(mod: Any) -> None:
        r_km, t_km, r_comp = mod.evaluate_kubelka_munk_layer(
            np.full(3, 0.5),
            np.array([0.1, 0.2, 0.3]),
            np.array([0.0, 0.0, 0.0]),
            0.5,
        )
        assert (
            np.all(np.isfinite(r_km)) and np.all(np.isfinite(t_km)) and np.all(np.isfinite(r_comp))
        )
        assert np.allclose(t_km, (0.95122895, 0.90483697, 0.86070755), atol=1e-9)

    run_mutation_kill_probe(
        "appearance_resolver.py",
        "s_safe = np.maximum(s_rgb, 1e-6)",
        "s_safe = np.maximum(s_rgb, 0.0)",
        "M020",
        oracle,
    )


def test_m021_kill_resample_short_circuit_or() -> None:
    """M021: `and` -> `or` returns un-resampled grids for single-axis changes."""

    def oracle(mod: Any) -> None:
        grid = np.arange(12, dtype=np.float64).reshape(4, 3)
        out = mod._resample_nearest_grid(grid, 4, 6)
        assert out.shape == (4, 6)

    run_mutation_kill_probe(
        "appearance_resolver.py",
        "if src_h == target_h and src_w == target_w:",
        "if src_h == target_h or src_w == target_w:",
        "M021",
        oracle,
    )


def test_m022_kill_handoff_required_status_forgery() -> None:
    """M022: forging the refusal as RESOLVED would seal unauthorized renders."""

    def oracle(mod: Any) -> None:
        from nexus_ai_agent.creative.playground_marketplace import DevicePwaPackInstaller

        with tempfile.TemporaryDirectory() as td:
            device = DevicePwaPackInstaller(
                device_root=Path(td) / "device",
                catalog=_fresh_catalog(),
                quota_limit_bytes=64 * 1024 * 1024,
            )
            try:
                device.download_pack_chunked("core_appearance_essential_v1", chunk_size_bytes=512)
                resolver = mod.AppearanceAssetResolver(device)
                intent = mod.AppearanceCreativeIntent(
                    intent_id="m022",
                    project_id="m022-project",
                    base_revision_id="rev-m022",
                    target_rig="morpheus.human.v2",
                    preferred_asset_ids=("skin.pore.essential.001",),
                    residency_mode="SIGNED_UPLOAD_HANDOFF",
                )
                result = resolver.resolve(intent)  # no handoff token -> must refuse
                assert result.status != "RESOLVED"
            finally:
                device.close()

    run_mutation_kill_probe(
        "appearance_resolver.py",
        'status="BLOCKED_HANDOFF_TOKEN_REQUIRED",',
        'status="RESOLVED",',
        "M022",
        oracle,
    )


def test_m023_kill_light_direction_validation() -> None:
    """M023: accepting a zero light_dir produces NaN shading — refusal must hold."""

    def oracle(mod: Any) -> None:
        from nexus_ai_agent.creative.playground_marketplace import AppearanceSynthesisError

        with tempfile.TemporaryDirectory() as td:
            device, intent, token = _install_intent(Path(td))
            try:
                resolved = mod.AppearanceAssetResolver(device).resolve(intent, handoff_token=token)
                assert resolved.status == "RESOLVED"
                synth = mod.MorpheusPortraitAppearanceSynthesizer(device)
                frame = np.full((8, 8, 3), 0.5)
                mask = np.ones((8, 8))
                with pytest.raises(AppearanceSynthesisError):
                    synth.synthesize(
                        frame, mask, mask, resolved.resolved_refs, light_dir=(0.0, 0.0, 0.0)
                    )
            finally:
                device.close()

    src = (MP_SRC / "appearance_resolver.py").read_text(encoding="utf-8")
    assert "light_dir must be a non-zero finite 3-vector" in src
    run_mutation_kill_probe(
        "appearance_resolver.py",
        'raise AppearanceSynthesisError("light_dir must be a non-zero finite 3-vector")',
        "light_dir = (0.35, 0.45, 0.82)",
        "M023",
        oracle,
    )


def test_m024_kill_handoff_residency_inversion() -> None:
    """M024: inverted residency set demands handoff for SERVER_CAS (legitimate)."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            device = _install_device(Path(td))
            try:
                resolver = mod.AppearanceAssetResolver(device)
                intent = mod.AppearanceCreativeIntent(
                    intent_id="m024",
                    project_id="m024-project",
                    base_revision_id="rev-m024",
                    target_rig="morpheus.human.v2",
                    preferred_asset_ids=("skin.pore.essential.001",),
                    residency_mode="SERVER_CAS",
                )
                result = resolver.resolve(intent)  # SERVER_CAS needs no handoff
                assert result.status == "RESOLVED"
            finally:
                device.close()

    run_mutation_kill_probe(
        "appearance_resolver.py",
        'if self._execution_locus == "SERVER" and intent.residency_mode in (',
        'if self._execution_locus == "SERVER" and intent.residency_mode not in (',
        "M024",
        oracle,
    )


# ── device_pwa_installer.py MUTATIONS: M025–M036 ───────────────────────────


def test_m025_kill_semver_equal_inversion() -> None:
    """M025: `<` -> `<=` makes equal versions compare as older."""

    def oracle(mod: Any) -> None:
        assert mod.compare_semver("1.0.0", "1.0.0") == 0

    run_mutation_kill_probe(
        "device_pwa_installer.py",
        "    if ta < tb:",
        "    if ta <= tb:",
        "M025",
        oracle,
    )


def test_m026_kill_part_resume_truncation_inversion() -> None:
    """M026: inverted tail truncation keeps stale bytes after resume."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            part = Path(td) / "asset.part"
            mod._write_bytes_nofollow(part, b"AAAAAAAAAA")
            mod._append_bytes_at_offset_nofollow(part, 4, b"BBBB")
            assert part.read_bytes() == b"AAAABBBB"

    run_mutation_kill_probe(
        "device_pwa_installer.py",
        "if current_size != offset:",
        "if current_size == offset:",
        "M026",
        oracle,
    )


def test_m027_kill_symlink_write_refusal_removed() -> None:
    """M027: removing the symlink refusal lets a symlink redirect O_TRUNC."""

    def oracle(mod: Any) -> None:

        from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
            DeviceInstallerError,
        )

        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "real.bin"
            target.write_bytes(b"original")
            link = Path(td) / "link.bin"
            link.symlink_to(target)
            with pytest.raises(DeviceInstallerError):
                mod._write_bytes_nofollow(link, b"hijack")
            assert target.read_bytes() == b"original"

    run_mutation_kill_probe(
        "device_pwa_installer.py",
        "    if path.is_symlink():\n"
        '        raise DeviceInstallerError(f"Refusing symlink target write: {path}")',
        "    pass",
        "M027",
        oracle,
    )


def test_m028_kill_innerhtml_sink_allowlist() -> None:
    """M028: dropping innerHTML from the deny-list seals an XSS vector as valid."""

    def oracle(mod: Any) -> None:

        js = (
            "export class PubgResourceGateController {}\n"
            + "const x = '<div>';\nel.innerHTML = x;\n"
        )
        with tempfile.TemporaryDirectory() as td:
            js_path = Path(td) / "client.js"
            js_path.write_text(js, encoding="utf-8")
            report = mod.validate_pwa_client_js_contract(js_path)
            assert report.valid is False
            assert any("innerHTML" in problem for problem in report.problems)

    run_mutation_kill_probe(
        "device_pwa_installer.py",
        '("innerHTML", "outerHTML", "eval(", "new Function")',
        '("outerHTML", "eval(", "new Function")',
        "M028",
        oracle,
    )


def test_m029_kill_zero_quota_acceptance() -> None:
    """M029: accepting quota_limit_bytes=0 disables the quota fail-closed gate."""

    def oracle(mod: Any) -> None:

        from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
            DeviceInstallerError,
        )

        with tempfile.TemporaryDirectory() as td:
            with pytest.raises(DeviceInstallerError):
                mod.DevicePwaPackInstaller(
                    device_root=Path(td) / "device",
                    catalog=_fresh_catalog(),
                    quota_limit_bytes=0,
                )

    run_mutation_kill_probe(
        "device_pwa_installer.py",
        "if isinstance(quota_limit_bytes, bool) or quota_limit_bytes <= 0:\n"
        '            raise DeviceInstallerError("quota_limit_bytes must be a positive int")',
        "if isinstance(quota_limit_bytes, bool):\n"
        '            raise DeviceInstallerError("quota_limit_bytes must be a positive int")',
        "M029",
        oracle,
    )


def test_m030_kill_lease_expiry_zeroing() -> None:
    """M030: zero-length leases expire instantly and cannot pin an in-flight render."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            device = mod.DevicePwaPackInstaller(
                device_root=Path(td) / "device",
                catalog=_fresh_catalog(),
                quota_limit_bytes=64 * 1024 * 1024,
            )
            try:
                device.download_pack_chunked("core_appearance_essential_v1", chunk_size_bytes=512)
                version = device.catalog.get_pack("core_appearance_essential_v1").version
                lease = device.acquire_render_lease(
                    "core_appearance_essential_v1", version, "m030-owner", 3600
                )
                assert lease.expires_at_epoch_s > lease.acquired_at_epoch_s
            finally:
                device.close()

    run_mutation_kill_probe(
        "device_pwa_installer.py",
        "expires_at_epoch_s=now_ts + ttl_seconds,",
        "expires_at_epoch_s=now_ts,",
        "M030",
        oracle,
    )


def test_m031_kill_core_uninstall_refusal_flip() -> None:
    """M031: flipped core guard lets the mandatory core pack be uninstalled."""

    def oracle(mod: Any) -> None:

        from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
            DeviceInstallerError,
        )

        with tempfile.TemporaryDirectory() as td:
            device = mod.DevicePwaPackInstaller(
                device_root=Path(td) / "device",
                catalog=_fresh_catalog(),
                quota_limit_bytes=64 * 1024 * 1024,
            )
            try:
                with pytest.raises(DeviceInstallerError):
                    device.uninstall_pack("core_appearance_essential_v1")
            finally:
                device.close()

    run_mutation_kill_probe(
        "device_pwa_installer.py",
        "if pack_id == CORE_MANDATORY_PACK_ID and not allow_core_uninstall:",
        "if pack_id == CORE_MANDATORY_PACK_ID and allow_core_uninstall:",
        "M031",
        oracle,
    )


def test_m032_kill_cas_gc_pin_inversion() -> None:
    """M032: inverted pin check garbage-collects CAS blobs pinned by ACTIVE packs."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            device = mod.DevicePwaPackInstaller(
                device_root=Path(td) / "device",
                catalog=_fresh_catalog(),
                quota_limit_bytes=64 * 1024 * 1024,
            )
            try:
                device.download_pack_chunked("core_appearance_essential_v1", chunk_size_bytes=512)
                _bundle = device.catalog.get_pack("core_appearance_essential_v1")
                cas_before = {p.name for p in device.cas_dir.iterdir()}
                report = device.garbage_collect_cas()
                cas_after = {p.name for p in device.cas_dir.iterdir()}
                assert cas_after == cas_before  # nothing referenced may vanish
                assert report.deleted_hashes == ()
            finally:
                device.close()

    run_mutation_kill_probe(
        "device_pwa_installer.py",
        "if chash in pinned_hashes:",
        "if chash not in pinned_hashes:",
        "M032",
        oracle,
    )


def test_m033_kill_http206_enforcement() -> None:
    """M033: status-check inversion lets HTTP 200 be treated as a range slice."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            device = mod.DevicePwaPackInstaller(
                device_root=Path(td) / "device",
                catalog=_fresh_catalog(),
                quota_limit_bytes=64 * 1024 * 1024,
            )
            try:

                class _FakeChunk:
                    status_code = 200
                    payload = b"x" * 32
                    slice_sha256 = "f" * 64

                device._streamer.stream_range = lambda *a, **k: _FakeChunk()
                with pytest.raises(mod.DeviceInstallerError, match="Expected HTTP 206"):
                    device.download_pack_chunked(
                        "core_appearance_essential_v1", chunk_size_bytes=512
                    )
            finally:
                device.close()

    run_mutation_kill_probe(
        "device_pwa_installer.py",
        "if chunk.status_code != 206:",
        "if chunk.status_code == 206:",
        "M033",
        oracle,
    )


def test_m034_kill_transition_guard_inversion() -> None:
    """M034: inverted allow-list rejects every legal transition."""

    def oracle(mod: Any) -> None:
        mod.assert_valid_pack_transition(
            mod.DevicePackInstallState.INSTALLED, mod.DevicePackInstallState.ACTIVE
        )

    run_mutation_kill_probe(
        "device_pwa_installer.py",
        "if target not in allowed:",
        "if target in allowed:",
        "M034",
        oracle,
    )


def test_m035_kill_gate_boundary_ne() -> None:
    """M035: `<` -> `<=` marks an exactly-current core pack as needing update."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            device = mod.DevicePwaPackInstaller(
                device_root=Path(td) / "device",
                catalog=_fresh_catalog(),
                quota_limit_bytes=64 * 1024 * 1024,
            )
            try:
                device.download_pack_chunked("core_appearance_essential_v1", chunk_size_bytes=512)
            finally:
                device.close()
            gate = mod.PubgStyleDeviceResourceGate(
                device_root=Path(td) / "device",
                catalog=_fresh_catalog(),
                quota_limit_bytes=64 * 1024 * 1024,
                min_core_version="1.0.0",
            )
            assert gate.inspect_device_gate().gate_status == "READY"

    run_mutation_kill_probe(
        "device_pwa_installer.py",
        "if compare_semver(active_core_ver, required_ver) < 0:",
        "if compare_semver(active_core_ver, required_ver) <= 0:",
        "M035",
        oracle,
    )


def test_m036_kill_lease_liveness_sql_flip() -> None:
    """M036: `>` -> `<` in the lease liveness query honours expired leases."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            device = mod.DevicePwaPackInstaller(
                device_root=Path(td) / "device",
                catalog=_fresh_catalog(),
                quota_limit_bytes=64 * 1024 * 1024,
            )
            try:
                device.download_pack_chunked("core_appearance_essential_v1", chunk_size_bytes=512)
                version = device.catalog.get_pack("core_appearance_essential_v1").version
                device.acquire_render_lease(
                    "core_appearance_essential_v1", version, "m036-owner", 3600
                )
                assert device.has_active_lease("core_appearance_essential_v1", version) is True
            finally:
                device.close()

    run_mutation_kill_probe(
        "device_pwa_installer.py",
        '" WHERE pack_id = ? AND version = ? AND expires_at_epoch_s > ? LIMIT 1"',
        '" WHERE pack_id = ? AND version = ? AND expires_at_epoch_s < ? LIMIT 1"',
        "M036",
        oracle,
    )


# ── prometheus_studio_bridge.py MUTATIONS: M037–M048 ───────────────────────


def test_m037_kill_sabine_constant() -> None:
    """M037: Sabine constant 0.161 -> 0.164 breaks the T60 known-answer test."""

    def oracle(mod: Any) -> None:
        assert mod.sabine_t60(100.0, 50.0, 0.5) == pytest.approx(0.644, rel=1e-12)

    run_mutation_kill_probe(
        "prometheus_studio_bridge.py",
        "return float(0.161 * volume_m3 / (surface_m2 * absorption))",
        "return float(0.164 * volume_m3 / (surface_m2 * absorption))",
        "M037",
        oracle,
    )


def test_m038_kill_eyring_absorption_complement() -> None:
    """M038: dropping the 1-alpha complement inverts the Eyring decay law."""

    def oracle(mod: Any) -> None:
        assert mod.eyring_t60(100.0, 50.0, 0.3) == pytest.approx(0.9027827871623956, rel=1e-12)

    run_mutation_kill_probe(
        "prometheus_studio_bridge.py",
        "-surface_m2 * math.log(1.0 - absorption)",
        "-surface_m2 * math.log(absorption)",
        "M038",
        oracle,
    )


def test_m039_kill_wasserstein_mean_to_max() -> None:
    """M039: mean -> max inflates the measured causal divergence 1.7x."""

    def oracle(mod: Any) -> None:
        a = np.array([0.0, 0.0, 0.0, 10.0])
        b = np.array([0.0, 5.0, 5.0, 10.0])
        assert mod.wasserstein1_1d(a, b) == pytest.approx(3.326810176125245, rel=1e-9)

    run_mutation_kill_probe(
        "prometheus_studio_bridge.py",
        "return float(np.mean(np.abs(qa - qb)))",
        "return float(np.max(np.abs(qa - qb)))",
        "M039",
        oracle,
    )


def test_m040_kill_spd_distance_sqrt_elision() -> None:
    """M040: dropping the final sqrt returns squared Riemannian distance."""

    def oracle(mod: Any) -> None:
        rng = np.random.default_rng(7)
        a = rng.normal(size=(4, 6))
        b = rng.normal(size=(4, 6))
        assert mod.compute_spd_riemannian_distance(a, b) == pytest.approx(
            28.525963473259193, rel=1e-9
        )

    run_mutation_kill_probe(
        "prometheus_studio_bridge.py",
        "return float(np.sqrt(np.sum(np.log(evals_mid) ** 2)))",
        "return float(np.sum(np.log(evals_mid) ** 2))",
        "M040",
        oracle,
    )


def test_m041_kill_bool_timestamp_acceptance() -> None:
    """M041: dropping the bool arm lets True slip through as timestamp Fraction(1)."""

    def oracle(mod: Any) -> None:
        with pytest.raises(mod.BridgeError):
            mod.CounterfactualInterventionSpec(intervention_id="U1", timestamp_q=True)

    run_mutation_kill_probe(
        "prometheus_studio_bridge.py",
        "if isinstance(raw_time, bool) or isinstance(raw_time, float):",
        "if isinstance(raw_time, float):",
        "M041",
        oracle,
    )


def test_m042_kill_anamorphic_allowlist_inversion() -> None:
    """M042: inverted allowlist rejects the one legal anamorphic squeeze."""

    def oracle(mod: Any) -> None:
        from fractions import Fraction

        spec = mod.CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1, 2), anamorphic_squeeze=2.0
        )
        assert spec.anamorphic_squeeze == 2.0

    run_mutation_kill_probe(
        "prometheus_studio_bridge.py",
        "self.anamorphic_squeeze not in _scatter.ANAMORPHIC_SQUEEZES",
        "self.anamorphic_squeeze in _scatter.ANAMORPHIC_SQUEEZES",
        "M042",
        oracle,
    )


def test_m043_kill_fog_boundary_gte() -> None:
    """M043: `>=` -> `>` admits the unphysical |g| == 1 singular fog."""

    def oracle(mod: Any) -> None:
        from fractions import Fraction

        with pytest.raises(mod.BridgeError):
            mod.CounterfactualInterventionSpec(
                intervention_id="U1", timestamp_q=Fraction(1, 2), fog_anisotropy_g=1.0
            )

    run_mutation_kill_probe(
        "prometheus_studio_bridge.py",
        "if self.fog_anisotropy_g is not None and abs(self.fog_anisotropy_g) >= 1.0:",
        "if self.fog_anisotropy_g is not None and abs(self.fog_anisotropy_g) > 1.0:",
        "M043",
        oracle,
    )


def test_m044_kill_signing_key_length_boundary() -> None:
    """M044: `<` -> `<=` rejects an exactly-32-byte (legal) signing key."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            with mod.PrometheusStudioProductBridge(
                Path(td) / "out", signing_key="x" * 32, project_id="m044-project"
            ):
                pass

    run_mutation_kill_probe(
        "prometheus_studio_bridge.py",
        "if len(raw_key) < 32:",
        "if len(raw_key) <= 32:",
        "M044",
        oracle,
    )


def test_m045_kill_quarantine_mp4_elision() -> None:
    """M045: moving only the passport leaves the tampered MP4 in place."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            with mod.PrometheusStudioProductBridge(
                out, signing_key="k" * 32, project_id="m045-project"
            ) as bridge:
                base = bridge.create_base_universe()
                from fractions import Fraction

                spec = mod.CounterfactualInterventionSpec(
                    intervention_id="U1", timestamp_q=Fraction(1, 2)
                )
                report = bridge.evaluate_counterfactuals(
                    base.universe_id, (spec,), side=16, frames=1, fps=8
                )
                mp4_path = Path(report.mp4_path)
                with mp4_path.open("ab") as handle:
                    handle.write(b"\x00")  # tamper: SHA-256 no longer matches passport
                status = bridge.verify_and_quarantine_on_tamper(
                    report.passport.passport_path, report.mp4_path
                )
                assert status == mod.QUARANTINE_STATUS
                assert not mp4_path.exists(), "tampered MP4 must be quarantined, not left behind"

    run_mutation_kill_probe(
        "prometheus_studio_bridge.py",
        "            for source in (pp, mp):",
        "            for source in (pp,):",
        "M045",
        oracle,
    )


def test_m046_kill_o_nofollow_elision() -> None:
    """M046: dropping O_NOFOLLOW lets a symlink redirect sealed artifact writes."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            victim = Path(td) / "victim.png"
            victim.write_bytes(b"original")
            link = Path(td) / "link.png"
            link.symlink_to(victim)
            with pytest.raises(OSError):
                mod._secure_write_bytes(link, b"attacker")
            assert victim.read_bytes() == b"original"

    run_mutation_kill_probe(
        "prometheus_studio_bridge.py",
        'flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)',
        'flags |= getattr(os, "O_CLOEXEC", 0)',
        "M046",
        oracle,
    )


def test_m047_kill_duplicate_intervention_guard() -> None:
    """M047: inverted uniqueness guard rejects every legal multi-spec run."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            with mod.PrometheusStudioProductBridge(
                Path(td) / "out", signing_key="k" * 32, project_id="m047-project"
            ) as bridge:
                base = bridge.create_base_universe()
                from fractions import Fraction

                dup = mod.CounterfactualInterventionSpec(
                    intervention_id="U1", timestamp_q=Fraction(1, 2)
                )
                with pytest.raises(mod.BridgeError):
                    bridge.evaluate_counterfactuals(
                        base.universe_id, (dup, dup), side=16, frames=1, fps=8
                    )

    run_mutation_kill_probe(
        "prometheus_studio_bridge.py",
        "if len({s.intervention_id for s in specs}) != len(specs):",
        "if len({s.intervention_id for s in specs}) == len(specs):",
        "M047",
        oracle,
    )


def test_m048_kill_side_lower_bound_inversion() -> None:
    """M048: `16 <= side` -> `16 < side` rejects the legal minimal side=16."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            with mod.PrometheusStudioProductBridge(
                Path(td) / "out", signing_key="k" * 32, project_id="m048-project"
            ) as bridge:
                base = bridge.create_base_universe()
                from fractions import Fraction

                spec = mod.CounterfactualInterventionSpec(
                    intervention_id="U1", timestamp_q=Fraction(1, 2)
                )
                report = bridge.evaluate_counterfactuals(
                    base.universe_id, (spec,), side=16, frames=1, fps=8
                )
                assert report.passport.verifier_status == "PASS"

    run_mutation_kill_probe(
        "prometheus_studio_bridge.py",
        "not (16 <= side <= 256)",
        "not (16 < side <= 256)",
        "M048",
        oracle,
    )


# ── studio_api_and_l4_verifier.py MUTATIONS: M049–M060 ─────────────────────


def _api_mod() -> Any:
    import nexus_ai_agent.creative.playground_marketplace.studio_api_and_l4_verifier as api

    return api


def test_m049_kill_artifact_404_demotion() -> None:
    """M049: `or` -> `and` serves 200 for artifacts that do not exist."""

    def oracle(mod: Any) -> None:

        from fastapi import HTTPException

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            out.mkdir()
            with pytest.raises(HTTPException) as exc_info:
                mod._confined_artifact(out, "definitely-missing.mp4")
            assert exc_info.value.status_code == 404

    run_mutation_kill_probe(
        "studio_api_and_l4_verifier.py",
        "if target.is_symlink() or not target.is_file():",
        "if target.is_symlink() and not target.is_file():",
        "M049",
        oracle,
    )


def test_m050_kill_artifact_root_containment_weakening() -> None:
    """M050: `and` -> `or` rejects every direct child of the output root."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            out.mkdir()
            good = out / "ok.mp4"
            good.write_bytes(b"mp4")
            assert mod._confined_artifact(out, "ok.mp4") == good.resolve()

    run_mutation_kill_probe(
        "studio_api_and_l4_verifier.py",
        "if target != root_real and root_real not in target.parents:",
        "if target != root_real or root_real not in target.parents:",
        "M050",
        oracle,
    )


def test_m051_kill_output_relative_abs_path_leak() -> None:
    """M051: leaking the raw absolute path into API responses breaks the no-leak contract."""

    def oracle(mod: Any) -> None:
        root = Path("/tmp/some-root")
        rel = mod._as_output_relative(root, str(root / "sub" / "f.mp4"))
        assert rel == "sub/f.mp4"
        # outside root: bare filename only, never an absolute path
        leaked = mod._as_output_relative(root, "/etc/passwd")
        assert not leaked.startswith("/")
        assert "/" not in leaked

    run_mutation_kill_probe(
        "studio_api_and_l4_verifier.py",
        "        return candidate.name",
        "        return raw",
        "M051",
        oracle,
    )


def test_m052_kill_quarantine_verdict_forgery() -> None:
    """M052: reporting VERIFIED after a tamper quarantine seals forged evidence."""

    def oracle(mod: Any) -> None:

        from nexus_ai_agent.creative.playground_marketplace.prometheus_studio_bridge import (
            PrometheusStudioProductBridge,
        )

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "out"
            with PrometheusStudioProductBridge(
                out, signing_key="k" * 32, project_id="m052-project"
            ) as bridge:
                base = bridge.create_base_universe()
                from fractions import Fraction

                spec = None
                from nexus_ai_agent.creative.playground_marketplace import (
                    CounterfactualInterventionSpec,
                )

                spec = CounterfactualInterventionSpec(
                    intervention_id="U1", timestamp_q=Fraction(1, 2)
                )
                report = bridge.evaluate_counterfactuals(
                    base.universe_id, (spec,), side=16, frames=1, fps=8
                )
                mp4 = Path(report.mp4_path)
                with mp4.open("ab") as handle:
                    handle.write(b"\x00")  # tamper
                status = mod.verify_passport_and_quarantine(
                    passport_path=Path(report.passport.passport_path),
                    mp4_path=mp4,
                    signing_key=b"k" * 32,
                    quarantine_dir=Path(td) / "quar",
                )
                assert status == mod.QUARANTINE_STATUS

    run_mutation_kill_probe(
        "studio_api_and_l4_verifier.py",
        "                shutil.move(str(source), str(dest))\n        return QUARANTINE_STATUS",
        "                shutil.move(str(source), str(dest))\n        return VERIFIED_STATUS",
        "M052",
        oracle,
    )


def test_m053_kill_attempt_fail_open() -> None:
    """M053: a crashing claim fn reported as PASS would fake an L4 pass."""

    def oracle(mod: Any) -> None:
        claim = mod._attempt("synthetic", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        assert claim.status == mod.L4_VIOLATED

    run_mutation_kill_probe(
        "studio_api_and_l4_verifier.py",
        '            status=L4_VIOLATED,\n            note=f"{type(exc).__name__}: {exc}"[:400],',
        '            status=L4_PASS,\n            note=f"{type(exc).__name__}: {exc}"[:400],',
        "M053",
        oracle,
    )


def test_m054_kill_report_all_pass_inversion() -> None:
    """M054: any() instead of all() seals a failing claim as a passing report."""

    def oracle(mod: Any) -> None:
        claims = (
            mod.MarketplaceL4Claim(claim="a", status=mod.L4_PASS),
            mod.MarketplaceL4Claim(claim="b", status=mod.L4_VIOLATED),
        )
        report = mod.MarketplaceL4VerificationReport(
            workspace="w", artifact_dir="a", claims=claims, created_at_utc="2026-11-29T00:00:00Z"
        )
        assert report.passed is False

    run_mutation_kill_probe(
        "studio_api_and_l4_verifier.py",
        "return bool(self.claims) and all(c.status == L4_PASS for c in self.claims)",
        "return bool(self.claims) and any(c.status == L4_PASS for c in self.claims)",
        "M054",
        oracle,
    )


def test_m055_kill_claim_status_guard_inversion() -> None:
    """M055: inverted claim-status guard accepts arbitrary status strings."""

    def oracle(mod: Any) -> None:
        mod.MarketplaceL4Claim(claim="ok", status=mod.L4_PASS)  # must not raise

    run_mutation_kill_probe(
        "studio_api_and_l4_verifier.py",
        "if self.status not in (L4_PASS, L4_VIOLATED, L4_UNOBSERVED):",
        "if self.status in (L4_PASS, L4_VIOLATED, L4_UNOBSERVED):",
        "M055",
        oracle,
    )


def test_m056_kill_cli_exit_code_swap() -> None:
    """M056: swapping 0/1 hides a failing L4 report behind a success exit code."""

    def oracle(mod: Any) -> None:

        os.environ[mod.ENV_SIGNING_KEY] = "k" * 32
        report = mod.MarketplaceL4VerificationReport(
            workspace="w",
            artifact_dir="a",
            claims=(mod.MarketplaceL4Claim(claim="a", status=mod.L4_PASS),),
            created_at_utc="2026-11-29T00:00:00Z",
        )
        original = mod.verify_playground_marketplace_l4
        mod.verify_playground_marketplace_l4 = lambda **_kw: report  # stub
        try:
            code = mod.main(["verify", "--workspace", "/tmp/m056-ws"])
        finally:
            mod.verify_playground_marketplace_l4 = original
            os.environ.pop(mod.ENV_SIGNING_KEY, None)
        assert code == 0

    run_mutation_kill_probe(
        "studio_api_and_l4_verifier.py",
        "return 0 if report.passed else 1",
        "return 1 if report.passed else 0",
        "M056",
        oracle,
    )


def test_m057_kill_cli_short_key_exit() -> None:
    """M057: `>` instead of `<` turns a missing signing key into exit 1/0."""

    def oracle(mod: Any) -> None:

        os.environ.pop(mod.ENV_SIGNING_KEY, None)
        original = mod.verify_playground_marketplace_l4
        mod.verify_playground_marketplace_l4 = lambda **_kw: (_ for _ in ()).throw(
            AssertionError("verifier must not run when the key is missing")
        )
        try:
            code = mod.main(["verify", "--workspace", "/tmp/m057-ws"])
        finally:
            mod.verify_playground_marketplace_l4 = original
        assert code == 2

    run_mutation_kill_probe(
        "studio_api_and_l4_verifier.py",
        'if len(raw.encode("utf-8")) < MIN_SIGNING_KEY_BYTES:',
        'if len(raw.encode("utf-8")) > MIN_SIGNING_KEY_BYTES:',
        "M057",
        oracle,
    )


def test_m058_kill_fraction_lazy_float_parse() -> None:
    """M058: float() coercion of the exact fraction string crashes '1/3' (ValueError)."""

    def oracle(mod: Any) -> None:
        from fractions import Fraction

        spec = mod.InterventionSpecIn(intervention_id="U1", timestamp_q="1/3").to_spec()
        assert spec.timestamp_q == Fraction(1, 3)

    run_mutation_kill_probe(
        "studio_api_and_l4_verifier.py",
        "            timestamp = Fraction(raw)",
        "            timestamp = Fraction(abs(float(raw)))",
        "M058",
        oracle,
    )


def test_m059_kill_quarantine_mp4_skip() -> None:
    """M059: quarantining only the passport leaves the tampered MP4 on disk."""

    def oracle(mod: Any) -> None:

        mp4 = Path(tempfile.mkdtemp()) / "movie.mp4"
        mp4.write_bytes(b"mp4")
        quar = Path(tempfile.mkdtemp()) / "quar"
        status = mod.verify_passport_and_quarantine(
            passport_path=mp4.parent / "absent.json",
            mp4_path=mp4,
            signing_key=b"k" * 32,
            quarantine_dir=quar,
        )
        assert status == mod.QUARANTINE_STATUS
        assert not mp4.exists()

    run_mutation_kill_probe(
        "studio_api_and_l4_verifier.py",
        "        for source in (pp, mp):",
        "        for source in (pp,):",
        "M059",
        oracle,
    )


def test_m060_kill_quarantine_symlink_move() -> None:
    """M060: `and` -> `or` moves a symlink artifact into quarantine."""

    def oracle(mod: Any) -> None:

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            victim = root / "victim.mp4"
            victim.write_bytes(b"mp4")
            link = root / "link.mp4"
            link.symlink_to(victim)
            passport = root / "absent.json"
            quar = root / "quar"
            status = mod.verify_passport_and_quarantine(
                passport_path=passport,
                mp4_path=link,
                signing_key=b"k" * 32,
                quarantine_dir=quar,
            )
            assert status == mod.QUARANTINE_STATUS
            # baseline refuses to move the symlink: it stays in place
            assert link.is_symlink()

    run_mutation_kill_probe(
        "studio_api_and_l4_verifier.py",
        "if source.is_file() and not source.is_symlink():",
        "if source.is_file() or not source.is_symlink():",
        "M060",
        oracle,
    )
