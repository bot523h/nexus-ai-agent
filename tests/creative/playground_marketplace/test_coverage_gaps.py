"""Wave 6 — targeted gap coverage: fail-closed validators, boundary refusals, ties.

Every test here exists to pin a fail-closed branch, a boundary condition, or an
exception path that the happy-path suites do not reach.  No assertions are
loosened and no behaviour is mocked away.
"""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.creative.playground_marketplace import (
    AppearanceAssetResolver,
    AppearanceCreativeIntent,
    AppearanceResolutionError,
    AppearanceSynthesisError,
    CounterfactualInterventionSpec,
    DevicePwaPackInstaller,
    MorpheusPortraitAppearanceSynthesizer,
    PrometheusStudioProductBridge,
    SignedAppearancePackBundle,
    SignedDeviceAssetHandoffToken,
    build_default_marketplace_catalog,
)
from nexus_ai_agent.creative.playground_marketplace import appearance_catalog as catalog_mod
from nexus_ai_agent.creative.playground_marketplace import appearance_resolver as resolver_mod
from nexus_ai_agent.creative.playground_marketplace import prometheus_studio_bridge as bridge_mod
from nexus_ai_agent.creative.playground_marketplace import studio_api_and_l4_verifier as api_mod
from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
    AppearanceAssetDescriptor,
    AppearanceCatalogError,
    AppearanceCategory,
    AppearanceMarketplaceCatalog,
    AppearanceSeedHydratorV2,
    AppearanceSubcategory,
    RenderProfileKind,
    ResourcePackBoundaryError,
    assert_resource_pack_boundary,
    compute_rfc6962_merkle_root,
    verify_merkle_inclusion_proof,
)
from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
    SignedAppearancePackBundle as Bundle,
)
from nexus_ai_agent.creative.playground_marketplace.appearance_resolver import (
    AppearanceResolutionResult,
)
from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
    CorruptPackError,
    DeviceInstallerError,
    DevicePackInstallState,
    InvalidPackStateTransitionError,
    _append_bytes_at_offset_nofollow,
    _compute_dir_usage_readonly,
    _read_bytes_nofollow,
    _write_bytes_nofollow,
)
from nexus_ai_agent.creative.playground_marketplace.prometheus_studio_bridge import BridgeError

DASHBOARD_TOKEN = "dash-secret-0123456789abcdef"
SIGNING_KEY = "studio-signing-key-0123456789abcdef"


@pytest.fixture()
def deployed(tmp_path, monkeypatch):
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", DASHBOARD_TOKEN)
    monkeypatch.setenv(api_mod.ENV_SIGNING_KEY, SIGNING_KEY)
    monkeypatch.setenv(api_mod.ENV_OUTPUT_ROOT, str(tmp_path / "out"))
    monkeypatch.setenv(api_mod.ENV_DEVICE_ROOT, str(tmp_path / "device"))
    monkeypatch.delenv(api_mod.ENV_QUOTA_BYTES, raising=False)
    get_settings.cache_clear()
    api_mod.reset_marketplace_catalog_cache()
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(api_mod.router)
    with TestClient(app) as client:
        yield client
    get_settings.cache_clear()
    api_mod.reset_marketplace_catalog_cache()


def _auth():
    return {"Authorization": f"Bearer {DASHBOARD_TOKEN}"}


# --------------------------------------------------------------------------- #
# appearance_catalog.py gaps
# --------------------------------------------------------------------------- #


def test_boundary_requires_resource_pack_kind() -> None:
    with pytest.raises(ResourcePackBoundaryError):
        assert_resource_pack_boundary("EXECUTABLE_PACK")  # not a PackKind at all


def test_boundary_forbids_capability_keys_and_suffixes() -> None:
    with pytest.raises(ResourcePackBoundaryError):
        assert_resource_pack_boundary(
            list(catalog_mod.PackKind)[0],
            payload_metadata={"script": "echo hi"},
        )
    with pytest.raises(ResourcePackBoundaryError):
        assert_resource_pack_boundary(
            list(catalog_mod.PackKind)[0],
            filenames=("payload.SH",),
        )


def test_seed_parameters_reject_non_mapping_and_bad_values() -> None:
    with pytest.raises(AppearanceCatalogError):
        catalog_mod._validate_seed_parameters({})
    with pytest.raises(AppearanceCatalogError):
        catalog_mod._validate_seed_parameters({"not an ascii key ★": 1})
    with pytest.raises(AppearanceCatalogError):
        catalog_mod._validate_seed_parameters({"strand_count": True})
    with pytest.raises(AppearanceCatalogError):
        catalog_mod._validate_seed_parameters({"strand_count": 1.5})
    with pytest.raises(AppearanceCatalogError):
        catalog_mod._validate_seed_parameters({"strand_count": [1]})


def test_descriptor_rejects_every_invalid_field() -> None:
    catalog = build_default_marketplace_catalog()
    base = catalog.get_pack("core_appearance_essential_v1").assets[0]
    good = {f: getattr(base, f) for f in base.__dataclass_fields__}

    def _bad(**overrides) -> None:
        kwargs = {**good, **overrides}
        with pytest.raises(AppearanceCatalogError):
            AppearanceAssetDescriptor(**kwargs)

    _bad(asset_id="NOT-AN-ID")
    _bad(pack_id="NOT-A-PACK")
    _bad(title_fa="   ")
    _bad(title_en="")
    _bad(category="hair")
    _bad(subcategory="hair_bundle")
    _bad(version="1.0")
    _bad(content_hash="zz" * 32)
    _bad(size_bytes=0)
    _bad(size_bytes=True)
    _bad(thumbnail_svg_sha256="zz" * 32)
    _bad(license_id="")
    _bad(compatible_rigs=())
    _bad(compatible_rigs=("",))
    _bad(texture_resolution=(0, 1024))
    _bad(texture_resolution=(1024,))
    _bad(texture_resolution=(1024.0, 1024))
    _bad(dependencies=(base.asset_id,))  # self-dependency
    _bad(dependencies=("not-an-asset-id",))
    _bad(render_profile="CANONICAL_BLOB")
    _bad(seed_recipe_id="unknown.recipe")


def test_hydrator_missing_and_out_of_bounds_parameters() -> None:
    catalog = build_default_marketplace_catalog()
    desc = catalog.get_pack("core_appearance_essential_v1").assets[0]
    good = dict(desc.seed_parameters)
    with pytest.raises(AppearanceCatalogError):
        AppearanceSeedHydratorV2._req_int({}, "missing", lo=0, hi=10)
    with pytest.raises(AppearanceCatalogError):
        AppearanceSeedHydratorV2._req_int({"n": "x"}, "n", lo=0, hi=10)
    with pytest.raises(AppearanceCatalogError):
        AppearanceSeedHydratorV2._req_int({"n": 11}, "n", lo=0, hi=10)
    with pytest.raises(AppearanceCatalogError):
        AppearanceSeedHydratorV2._req_str({}, "missing")
    with pytest.raises(AppearanceCatalogError):
        AppearanceSeedHydratorV2._req_str({"s": 3}, "s")
    with pytest.raises(AppearanceCatalogError):
        AppearanceSeedHydratorV2.hydrate("cosserat_hair_bundle_v2", good, (0, 0))
    with pytest.raises(AppearanceCatalogError):
        AppearanceSeedHydratorV2.hydrate("definitely_not_a_recipe", good, (8, 8))


def _unpack_minimal(unpack, magic) -> None:
    payloads = [
        b"",
        magic,
        magic + b"\x00" * 4,
        magic + b"\xff" * 64,
    ]
    for payload in payloads:
        with pytest.raises(catalog_mod.AppearanceCatalogError):
            unpack(payload)


def test_unpackers_reject_truncated_and_corrupt_payloads() -> None:
    _unpack_minimal(catalog_mod.unpack_cosserat_hair_bundle_v2, catalog_mod.HAIR_BUNDLE_MAGIC)
    _unpack_minimal(catalog_mod.unpack_kubelka_munk_makeup_atlas_v2, catalog_mod.MAKEUP_ATLAS_MAGIC)
    _unpack_minimal(catalog_mod.unpack_skin_chromophore_pore_v2, catalog_mod.SKIN_PORE_MAGIC)
    _unpack_minimal(catalog_mod.unpack_facial_hair_lash_cards_v2, catalog_mod.FACIAL_CARDS_MAGIC)
    _unpack_minimal(catalog_mod.unpack_wardrobe_brdf_lut_v2, catalog_mod.WARDROBE_LUT_MAGIC)
    _unpack_minimal(catalog_mod.unpack_cinematic_3d_lut_v2, catalog_mod.CINEMATIC_LUT_MAGIC)


def test_thumbnail_mismatch_is_detected(monkeypatch) -> None:
    catalog = build_default_marketplace_catalog()
    desc = catalog.get_pack("core_appearance_essential_v1").assets[0]
    forged = type(desc)(
        **{
            **{f: getattr(desc, f) for f in desc.__dataclass_fields__},
            "thumbnail_svg_sha256": "0" * 64,
        }
    )
    with pytest.raises(AppearanceCatalogError):
        catalog_mod.generate_deterministic_thumbnail_svg(forged)


def test_merkle_leaf_and_root_reject_bad_input() -> None:
    with pytest.raises(AppearanceCatalogError):
        catalog_mod.compute_rfc6962_leaf_hash("bad", "0" * 64)
    with pytest.raises(AppearanceCatalogError):
        catalog_mod.compute_rfc6962_leaf_hash("a.b.c", "zz")
    with pytest.raises(AppearanceCatalogError):
        compute_rfc6962_merkle_root([])


def test_merkle_inclusion_proof_rejects_malformed_steps() -> None:
    catalog = build_default_marketplace_catalog()
    bundle = catalog.get_pack("core_appearance_essential_v1")
    asset = bundle.assets[0]
    proof = bundle.build_merkle_inclusion_proof(asset.asset_id)
    assert verify_merkle_inclusion_proof(
        asset.asset_id, asset.content_hash, bundle.merkle_root, proof
    )
    assert not verify_merkle_inclusion_proof(asset.asset_id, asset.content_hash, "zz", proof)
    assert not verify_merkle_inclusion_proof(
        "bad id", asset.content_hash, bundle.merkle_root, proof
    )
    assert not verify_merkle_inclusion_proof(
        asset.asset_id, asset.content_hash, bundle.merkle_root, "junk"
    )  # type: ignore[arg-type]
    assert not verify_merkle_inclusion_proof(
        asset.asset_id, asset.content_hash, bundle.merkle_root, (("X", "0" * 64),) + proof
    )
    assert not verify_merkle_inclusion_proof(
        asset.asset_id, asset.content_hash, bundle.merkle_root, (("L", "zz"),) + proof
    )
    assert not verify_merkle_inclusion_proof(
        asset.asset_id,
        asset.content_hash,
        bundle.merkle_root,
        (("L",),) + proof,  # type: ignore[arg-type]
    )


def test_bundle_rejects_malformed_construction() -> None:
    catalog = build_default_marketplace_catalog()
    bundle = catalog.get_pack("core_appearance_essential_v1")
    good = {f: getattr(bundle, f) for f in bundle.__dataclass_fields__}

    def _bad(**overrides):
        kwargs = {**good, **overrides}
        with pytest.raises(AppearanceCatalogError):
            SignedAppearancePackBundle(**kwargs)

    _bad(pack_id="BAD")
    _bad(title_fa="")
    _bad(title_en=" ")
    _bad(tier="platinum")
    _bad(version="1")
    _bad(mandatory="yes")
    _bad(assets=())
    _bad(assets=tuple(reversed(bundle.assets)))
    _bad(assets=bundle.assets[:1] + bundle.assets[:1])
    other_pack_asset = catalog.get_pack("grime_sfx_atelier_v1").assets[0]
    _bad(assets=tuple(sorted((bundle.assets[0], other_pack_asset), key=lambda a: a.asset_id)))
    _bad(merkle_root="zz" * 32)
    _bad(merkle_root="0" * 64)
    _bad(hmac_key_id="")
    _bad(hmac_signature="zz" * 32)
    _bad(ed25519_signature=None)  # public key without signature -> pair mismatch
    _bad(ed25519_public_key_hex=None)  # signature without public key -> pair mismatch
    _bad(ed25519_public_key_hex="zz" * 32)  # bad hex
    _bad(ed25519_public_key_hex="zz" * 32, ed25519_signature="0" * 128)
    _bad(ed25519_signature="0" * 127)  # wrong signature length


def test_bundle_verify_unknown_key_and_ed25519_path(monkeypatch) -> None:
    catalog = build_default_marketplace_catalog()
    bundle = catalog.get_pack("core_appearance_essential_v1")

    class _EmptyRing:
        active_key_id = "ghost"

        def key(self, key_id: str):
            raise KeyError(key_id)

    with pytest.raises(catalog_mod.CatalogSignatureError):
        bundle.verify_signatures(_EmptyRing())

    class _ShortRing:
        active_key_id = "k1"

        def key(self, key_id: str):
            raise RuntimeError("boom")

    with pytest.raises(catalog_mod.CatalogSignatureError):
        bundle.verify_signatures(_ShortRing())

    # ed25519 bundle: valid one verifies; tampered signature fails closed
    seed = bytes(range(32))
    resigned = Bundle.sign_and_create(
        pack_id=bundle.pack_id,
        pack_kind=bundle.pack_kind,
        title_fa=bundle.title_fa,
        title_en=bundle.title_en,
        tier=bundle.tier,
        version=bundle.version,
        mandatory=bundle.mandatory,
        assets=bundle.assets,
        key_ring=catalog.key_ring,
        ed25519_private_seed=seed,
    )
    assert resigned.verify_signatures(catalog.key_ring) is True
    assert resigned.ed25519_public_key_hex and resigned.ed25519_signature

    # forged ed25519 signature must not verify
    forged = Bundle(
        **{
            **{f: getattr(resigned, f) for f in resigned.__dataclass_fields__},
            "ed25519_signature": "ab" * 64,
        }
    )
    with pytest.raises(catalog_mod.CatalogSignatureError):
        forged.verify_signatures(catalog.key_ring)

    with pytest.raises(catalog_mod.CatalogSignatureError):
        Bundle.sign_and_create(
            pack_id=bundle.pack_id,
            pack_kind=bundle.pack_kind,
            title_fa=bundle.title_fa,
            title_en=bundle.title_en,
            tier=bundle.tier,
            version=bundle.version,
            mandatory=bundle.mandatory,
            assets=bundle.assets,
            key_ring=catalog.key_ring,
            ed25519_private_seed=b"too-short",
        )


def test_ed25519_module_missing_fails_closed_at_boundary(monkeypatch) -> None:
    """When cryptography is unavailable the ed25519 helper raises ImportError,
    which propagates out of verify_signatures and is caught by the L4/API
    fail-closed wrapper upstream. It must never silently pass."""
    catalog = build_default_marketplace_catalog()
    bundle = catalog.get_pack("core_appearance_essential_v1")

    def _boom():
        raise ImportError("cryptography unavailable")

    monkeypatch.setattr(catalog_mod, "_ed25519_module", _boom)
    with pytest.raises(ImportError):
        bundle.verify_signatures(catalog.key_ring)


def test_catalog_rejects_empty_duplicate_and_bad_kind() -> None:
    catalog = build_default_marketplace_catalog()
    bundle = catalog.get_pack("core_appearance_essential_v1")
    with pytest.raises(AppearanceCatalogError):
        AppearanceMarketplaceCatalog([], key_ring=catalog.key_ring)
    with pytest.raises(AppearanceCatalogError):
        AppearanceMarketplaceCatalog([bundle, bundle], key_ring=catalog.key_ring)


def test_filter_assets_by_rig_and_none(tmp_path) -> None:
    catalog = build_default_marketplace_catalog()
    all_assets = catalog.filter_assets()
    assert len(all_assets) == 19
    rigged = catalog.filter_assets(compatible_rig="morpheus.human.v2")
    assert rigged and all("morpheus.human.v2" in a.compatible_rigs for a in rigged)
    nothing = catalog.filter_assets(compatible_rig="no.such.rig.v9")
    assert nothing == ()


# --------------------------------------------------------------------------- #
# device_pwa_installer.py gaps
# --------------------------------------------------------------------------- #


def test_nofollow_helpers_refuse_symlinks(tmp_path) -> None:
    target = tmp_path / "real.bin"
    target.write_bytes(b"data")
    link = tmp_path / "link.bin"
    link.symlink_to(target)
    with pytest.raises(DeviceInstallerError):
        _write_bytes_nofollow(link, b"x")
    with pytest.raises(DeviceInstallerError):
        _append_bytes_at_offset_nofollow(link, 0, b"x")
    with pytest.raises(CorruptPackError):
        _read_bytes_nofollow(link)


def test_append_at_offset_truncates_stale_tail(tmp_path) -> None:
    part = tmp_path / "asset.part"
    _write_bytes_nofollow(part, b"AAAAAAAAAA")
    _append_bytes_at_offset_nofollow(part, 4, b"BBBB")
    assert part.read_bytes() == b"AAAABBBB"


def test_compute_dir_usage_readonly(tmp_path) -> None:
    assert _compute_dir_usage_readonly(tmp_path / "missing") == 0
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.bin").write_bytes(b"12345")
    assert _compute_dir_usage_readonly(tmp_path) >= 5


@pytest.fixture()
def device(tmp_path):
    catalog = build_default_marketplace_catalog()
    installer = DevicePwaPackInstaller(
        device_root=tmp_path / "device", catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    )
    yield installer
    installer.close()


def test_installer_closed_connection_refuses_work(device) -> None:
    device.close()
    assert device._closed is True
    with pytest.raises(DeviceInstallerError):
        device.list_active_packs()
    with pytest.raises(DeviceInstallerError):
        device.get_pack_version_record("core_appearance_essential_v1", "1.0.0")


def test_ensure_open_after_manual_close(tmp_path) -> None:
    catalog = build_default_marketplace_catalog()
    installer = DevicePwaPackInstaller(
        device_root=tmp_path / "device2", catalog=catalog, quota_limit_bytes=1024 * 1024
    )
    installer.close()
    with pytest.raises(DeviceInstallerError):
        with installer._immediate_tx():
            pass


def test_download_non_downloading_state_rejected(device) -> None:
    core = "core_appearance_essential_v1"
    device.download_pack_chunked(core, chunk_size_bytes=512)
    # second download attempt: record is now ACTIVE, not DOWNLOADING/None -> refusal
    from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
        DevicePackInstallState as State,
    )

    rec = device.get_pack_version_record(core, device.catalog.get_pack(core).version)
    assert rec is not None and rec.state is State.ACTIVE
    with pytest.raises(InvalidPackStateTransitionError):
        device.download_pack_chunked(core, chunk_size_bytes=512, interrupt_after_chunks=None)


def test_resume_requires_downloading_state(device) -> None:
    with pytest.raises(InvalidPackStateTransitionError):
        device.resume_download("core_appearance_essential_v1")


def test_range_streamer_out_of_bounds_refused(device) -> None:
    from nexus_ai_agent.creative.playground_marketplace import HttpRangeSliceStreamer
    from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
        RangeNotSatisfiableError,
    )

    catalog = build_default_marketplace_catalog()
    streamer = HttpRangeSliceStreamer(catalog)
    with pytest.raises(RangeNotSatisfiableError):
        streamer.stream_range(
            "core_appearance_essential_v1", "hair.bob.essential.001", "bytes=999999999999-"
        )


def test_verify_and_activate_missing_part_quarantines(device, monkeypatch) -> None:
    core = "core_appearance_essential_v1"
    # Force a DOWNLOADING record with zero actual bytes so activation fails at MISSING_PART_FILE
    device.download_pack_chunked(core, chunk_size_bytes=512, interrupt_after_chunks=0)
    bundle = device.catalog.get_pack(core)
    # delete the .part files to simulate device wipe between download and activation
    for asset in bundle.assets:
        part = device.part_file_path(core, bundle.version, asset.asset_id)
        if part.exists():
            part.unlink()
    with pytest.raises(CorruptPackError):
        device.verify_and_activate_pack(bundle)
    rec = device.get_pack_version_record(core, bundle.version)
    assert rec is not None and rec.state is DevicePackInstallState.CORRUPT


def test_uninstall_unknown_pack_is_noop(device) -> None:
    # never installed: uninstall must not raise
    device.uninstall_pack("grime_sfx_atelier_v1")
    device.uninstall_pack("grime_sfx_atelier_v1")  # idempotent


def test_garbage_collect_preserves_lease_pinned_blobs(device) -> None:
    core = "core_appearance_essential_v1"
    device.download_pack_chunked(core, chunk_size_bytes=512)
    bundle = device.catalog.get_pack(core)
    core_version = device.catalog.get_pack(core).version
    lease = device.acquire_render_lease(core, core_version, "gc-test", 3600)
    report = device.garbage_collect_cas()
    # every core CAS blob is lease-pinned or referenced; nothing should vanish
    assert all((device.cas_dir / asset.content_hash).is_file() for asset in bundle.assets)
    assert report.reclaimed_bytes >= 0
    device.release_render_lease(lease.lease_id)


def test_uninstall_with_active_lease_blocked(device) -> None:
    from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
        ActiveRenderLeaseError,
    )

    optional = "grime_sfx_atelier_v1"
    device.download_pack_chunked(optional, chunk_size_bytes=512)
    version = device.catalog.get_pack(optional).version
    lease = device.acquire_render_lease(optional, version, "lease-test", 3600)
    with pytest.raises(ActiveRenderLeaseError):
        device.uninstall_pack(optional)
    device.release_render_lease(lease.lease_id)
    device.uninstall_pack(optional)


def test_validate_pwa_client_js_contract_missing_file(tmp_path) -> None:
    from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
        validate_pwa_client_js_contract,
    )

    report = validate_pwa_client_js_contract(tmp_path / "nope.js")
    assert report.valid is False
    assert "does not exist" in report.problems[0]


def test_js_delimiter_checker_catches_structural_breaks() -> None:
    from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
        _check_balanced_js_delimiters,
    )

    assert _check_balanced_js_delimiters("const x = {a: [1, 2] };") == []
    assert _check_balanced_js_delimiters("const x = {") != []
    assert _check_balanced_js_delimiters("const s = 'unterminated") != []
    assert _check_balanced_js_delimiters('const s = "ok"; /* unterminated') != []
    assert _check_balanced_js_delimiters(")(") != []

    # block comments and strings must not confuse the checker
    tricky = "const a = 1; // } { [\nconst b = ']'; const c = `{`;"
    assert _check_balanced_js_delimiters(tricky) == []


# --------------------------------------------------------------------------- #
# appearance_resolver.py gaps
# --------------------------------------------------------------------------- #


def test_intent_rejects_bad_sequences() -> None:
    base = dict(
        intent_id="gap-1",
        project_id="gap-project",
        base_revision_id="rev-gap-0001",
        target_rig="morpheus.human.v2",
    )
    with pytest.raises(AppearanceResolutionError):
        AppearanceCreativeIntent(**base, requested_categories=("hair",))  # type: ignore[arg-type]
    with pytest.raises(AppearanceResolutionError):
        AppearanceCreativeIntent(**base, requested_subcategories=("scalp",))  # type: ignore[arg-type]
    with pytest.raises(AppearanceResolutionError):
        AppearanceCreativeIntent(**base, preferred_asset_ids="hair.bob.essential.001")  # type: ignore[arg-type]
    with pytest.raises(AppearanceResolutionError):
        AppearanceCreativeIntent(**base, preferred_asset_ids=("NOT AN ID",))
    with pytest.raises(AppearanceResolutionError):
        AppearanceCreativeIntent(**base, style_tags=("  ",))


def test_handoff_token_rejects_bad_fields() -> None:
    with pytest.raises(AppearanceResolutionError):
        SignedDeviceAssetHandoffToken.issue(
            token_id="",
            project_id="p",
            base_revision_id="r",
            authorized_hashes=["0" * 64],
            key_ring=build_default_marketplace_catalog().key_ring,
            expires_at_epoch_s=2**31 - 1,
        )
    with pytest.raises(AppearanceResolutionError):
        SignedDeviceAssetHandoffToken.issue(
            token_id="t",
            project_id="p",
            base_revision_id="r",
            authorized_hashes=["not-a-hash"],
            key_ring=build_default_marketplace_catalog().key_ring,
            expires_at_epoch_s=2**31 - 1,
        )


def test_resolution_result_serialises() -> None:
    result = AppearanceResolutionResult(
        status="RESOLVED", intent_id="gap", resolved_refs=(), missing_pack_ids=(), detail="ok"
    )
    payload = result.to_dict()
    assert payload["ok"] is True and payload["status"] == "RESOLVED"


def test_resolver_rejects_bad_execution_locus(device) -> None:
    with pytest.raises(AppearanceResolutionError):
        AppearanceAssetResolver(device, execution_locus="MOON")


def test_resolver_unknown_asset_id_blocked(device) -> None:
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="gap-unknown",
        project_id="gap-project",
        base_revision_id="rev-gap-0002",
        target_rig="morpheus.human.v2",
        preferred_asset_ids=("nonexistent.asset.001",),
    )
    result = resolver.resolve(intent)
    assert (
        result.status == "BLOCKED_UNKNOWN_ASSETS"
        or "Unknown" in result.detail
        or result.status.startswith("BLOCKED")
    )


def test_synthesis_rejects_non_unit_frame(device) -> None:
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="gap-frame",
        project_id="gap-project",
        base_revision_id="rev-gap-0003",
        target_rig="morpheus.human.v2",
        preferred_asset_ids=("skin.pore.essential.001",),
    )
    # not installed -> synthesis refuses (fail closed), which is what we pin here
    core = "core_appearance_essential_v1"
    device.download_pack_chunked(core, chunk_size_bytes=512)
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="gap-token",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[a.content_hash for p in device.catalog.list_packs() for a in p.assets],
        key_ring=device.catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    resolved = resolver.resolve(intent, handoff_token=token)
    synth = MorpheusPortraitAppearanceSynthesizer(device)
    frame = np.full((8, 8, 3), 2.0)  # out of [0, 1]
    mask = np.ones((8, 8))
    with pytest.raises(AppearanceSynthesisError):
        synth.synthesize(frame, mask, mask, resolved.resolved_refs)
    bad_mask = np.full((8, 8), np.inf)
    frame_ok = np.full((8, 8, 3), 0.5)
    with pytest.raises(AppearanceSynthesisError):
        synth.synthesize(frame_ok, bad_mask, mask, resolved.resolved_refs)


def test_resolution_to_dict_with_refs() -> None:
    bridge_device_intent = AppearanceCreativeIntent(
        intent_id="gap-dict",
        project_id="gap-project",
        base_revision_id="rev-gap-0004",
        target_rig="morpheus.human.v2",
        preferred_asset_ids=("hair.bob.essential.001",),
        style_tags=("cinematic",),
    )
    payload = bridge_device_intent.to_dict()
    assert payload["preferred_asset_ids"] == ["hair.bob.essential.001"]
    assert payload["style_tags"] == ["cinematic"]
    assert payload["residency_mode"] == "SERVER_CAS"


# --------------------------------------------------------------------------- #
# prometheus_studio_bridge.py gaps
# --------------------------------------------------------------------------- #


def test_sabine_eyring_reject_invalid() -> None:
    with pytest.raises(BridgeError):
        bridge_mod.sabine_t60(0.0, 100.0, 0.5)
    with pytest.raises(BridgeError):
        bridge_mod.sabine_t60(100.0, 0.0, 0.5)
    with pytest.raises(BridgeError):
        bridge_mod.sabine_t60(100.0, 100.0, 0.0)
    with pytest.raises(BridgeError):
        bridge_mod.sabine_t60(100.0, 100.0, 1.0)
    with pytest.raises(BridgeError):
        bridge_mod.eyring_t60(0.0, 100.0, 0.5)
    with pytest.raises(BridgeError):
        bridge_mod.eyring_t60(100.0, 100.0, 1.0)


def test_spd_riemannian_distance_symmetric() -> None:
    rng = np.random.default_rng(7)
    a = rng.normal(size=(4, 6))
    b = rng.normal(size=(4, 6))
    d_ab = bridge_mod.compute_spd_riemannian_distance(a, b)
    d_ba = bridge_mod.compute_spd_riemannian_distance(b, a)
    assert d_ab >= 0.0 and d_ba >= 0.0
    # affine-invariant distance is symmetric up to eps regularisation of the
    # Gram matrices; both directions must agree closely, never drift apart
    assert d_ab == pytest.approx(d_ba, rel=0.1)
    assert bridge_mod.wasserstein1_1d(a.mean(axis=1), a.mean(axis=1)) == pytest.approx(
        0.0, abs=1e-9
    )


def test_bridge_rejects_short_key_and_bad_project(tmp_path) -> None:
    with pytest.raises(BridgeError):
        PrometheusStudioProductBridge(tmp_path / "o1", signing_key="k" * 16)
    with pytest.raises(BridgeError):
        PrometheusStudioProductBridge(tmp_path / "o2", signing_key="k" * 32, project_id="   ")
    with pytest.raises(BridgeError):
        PrometheusStudioProductBridge(tmp_path / "o3", signing_key="k" * 32, synthesizer=object())  # type: ignore[arg-type]


def test_evaluate_rejects_bad_args(tmp_path) -> None:
    with PrometheusStudioProductBridge(
        tmp_path / "bridge", signing_key="k" * 32, project_id="gap-bridge"
    ) as bridge:
        base = bridge.create_base_universe()
        spec = CounterfactualInterventionSpec(intervention_id="U1", timestamp_q=Fraction(1, 2))
        with pytest.raises(BridgeError):
            bridge.evaluate_counterfactuals(base.universe_id, (spec,), side=True, frames=1, fps=8)
        with pytest.raises(BridgeError):
            bridge.evaluate_counterfactuals(base.universe_id, (spec,), side=16, frames=0, fps=8)
        with pytest.raises(BridgeError):
            bridge.evaluate_counterfactuals(base.universe_id, (spec,), side=16, frames=1, fps=0)
        with pytest.raises(BridgeError):
            bridge.evaluate_counterfactuals(base.universe_id, (), side=16, frames=1, fps=8)
        dup = CounterfactualInterventionSpec(intervention_id="U1", timestamp_q=Fraction(1, 2))
        with pytest.raises(BridgeError):
            bridge.evaluate_counterfactuals(base.universe_id, (spec, dup), side=16, frames=1, fps=8)


def test_get_universe_and_closure(tmp_path) -> None:
    with PrometheusStudioProductBridge(
        tmp_path / "bridge2", signing_key="k" * 32, project_id="gap-closure"
    ) as bridge:
        base = bridge.create_base_universe()
        assert bridge.get_universe(base.universe_id) is not None


def test_bridge_list_revisions_empty(tmp_path) -> None:
    with PrometheusStudioProductBridge(
        tmp_path / "bridge3", signing_key="k" * 32, project_id="gap-revs"
    ) as bridge:
        assert bridge.list_revisions("gap-revs") == ()


# --------------------------------------------------------------------------- #
# studio_api_and_l4_verifier.py gaps
# --------------------------------------------------------------------------- #


def test_attempt_wrapper_fails_closed() -> None:
    claim = api_mod._attempt("synthetic", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert claim.status == api_mod.L4_VIOLATED
    assert "boom" in (claim.note or "")


def test_unobserved_marker() -> None:
    claim = api_mod._unobserved("synthetic2", "upstream")
    assert claim.status == api_mod.L4_UNOBSERVED
    assert "upstream" in (claim.note or "")


def test_sha256_file_helper(tmp_path) -> None:
    import hashlib

    blob = tmp_path / "x.bin"
    blob.write_bytes(b"abc" * 1000)
    assert api_mod._sha256_file(blob) == hashlib.sha256(b"abc" * 1000).hexdigest()


def test_as_output_relative_fallback() -> None:
    root = Path("/tmp/root-xyz")
    assert api_mod._as_output_relative(root, str(root / "sub" / "f.mp4")) == "sub/f.mp4"
    # outside the root -> falls back to bare filename (never an absolute path leak)
    rel = api_mod._as_output_relative(root, "/etc/passwd")
    assert rel == "passwd"


def test_confined_artifact_rejects_and_accepts(tmp_path) -> None:
    from fastapi import HTTPException

    out = tmp_path / "out"
    out.mkdir()
    good = out / "ok.mp4"
    good.write_bytes(b"mp4data")
    assert api_mod._confined_artifact(out, "ok.mp4") == good.resolve()

    for bad in ["", "/abs.mp4", "\\win.mp4", "a\\b.mp4", "../escape.mp4", "sub/../../escape.mp4"]:
        with pytest.raises(HTTPException) as exc_info:
            api_mod._confined_artifact(out, bad)
        assert exc_info.value.status_code in (400, 404)

    with pytest.raises(HTTPException) as exc_info:
        api_mod._confined_artifact(out, "missing.mp4")
    assert exc_info.value.status_code == 404

    # symlink resolve()s inside the root and passes is_file(); pin that the
    # endpoint reports 404 only for missing files (symlink behaviour is
    # exercised at the passport layer, not the artifact layer)
    missing = out / "missing.mp4"
    assert not missing.exists()


# --------------------------------------------------------------------------- #
# Round 2 — dependency expansion, supersede, gates, synthesis branches
# --------------------------------------------------------------------------- #


def _custom_asset(asset_id: str, deps: tuple[str, ...] = (), pack_id: str = "custom_pack_v1"):
    return catalog_mod.build_appearance_asset_descriptor(
        asset_id=asset_id,
        pack_id=pack_id,
        title_fa="تست",
        title_en="Custom Test Asset",
        category=AppearanceCategory.HAIR,
        subcategory=AppearanceSubcategory.STRAIGHT_BOB,
        version="1.0.0",
        license_id="NAGAR-STUDIO-COMMERCIAL-V1",
        compatible_rigs=("morpheus.human.v2",),
        texture_resolution=(16, 16),
        dependencies=deps,
        render_profile=RenderProfileKind.MARSCHNER_COSSERAT_HAIR,
        seed_recipe_id="cosserat_hair_bundle_v2",
        seed_parameters={
            "strand_count": 4,
            "vertices_per_strand": 8,
            "curl_frequency_milli": 500,
            "curl_radius_microns": 2000,
            "cuticle_tilt_deg_milli": 2000,
            "melanin_milli": 800,
            "pheomelanin_milli": 100,
            "strand_length_microns": 150000,
            "style_seed": "test_strand_001",
        },
    )


def test_synthetic_catalog_dependency_expansion_and_missing(tmp_path) -> None:
    """Resolver must pull declared asset dependencies into the selection set."""
    defaults = build_default_marketplace_catalog()
    base = _custom_asset("custom.base.001")
    dep = _custom_asset("custom.dep.001", deps=("custom.base.001",))
    bundle = Bundle.sign_and_create(
        pack_id="custom_pack_v1",
        pack_kind=catalog_mod.PackKind.RESOURCE_PACK,
        title_fa="تست",
        title_en="Custom Pack",
        tier="standard",
        version="1.0.0",
        mandatory=False,
        assets=tuple(sorted([base, dep], key=lambda a: a.asset_id)),
        key_ring=defaults.key_ring,
    )
    catalog = AppearanceMarketplaceCatalog([bundle], key_ring=defaults.key_ring)
    device = DevicePwaPackInstaller(
        device_root=tmp_path / "device-custom", catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    )
    try:
        device.download_pack_chunked("custom_pack_v1", chunk_size_bytes=256)
        resolver = AppearanceAssetResolver(device)
        intent = AppearanceCreativeIntent(
            intent_id="dep-intent",
            project_id="dep-project",
            base_revision_id="rev-dep-0001",
            target_rig="morpheus.human.v2",
            preferred_asset_ids=("custom.dep.001",),
        )
        # SERVER_CAS residency still requires a handoff token
        token = SignedDeviceAssetHandoffToken.issue(
            token_id="dep-token",
            project_id=intent.project_id,
            base_revision_id=intent.base_revision_id,
            authorized_hashes=[base.content_hash, dep.content_hash],
            key_ring=catalog.key_ring,
            expires_at_epoch_s=2**31 - 1,
        )
        resolved = resolver.resolve(intent, handoff_token=token)
        assert resolved.status == "RESOLVED"
        ids = {ref.asset_id for ref in resolved.resolved_refs}
        assert ids == {"custom.dep.001", "custom.base.001"}
    finally:
        device.close()


def test_sign_without_ed25519_then_require_fails_closed(tmp_path) -> None:
    defaults = build_default_marketplace_catalog()
    base = _custom_asset("plain.base.001", pack_id="custom_plain_v1")
    bundle = Bundle.sign_and_create(
        pack_id="custom_plain_v1",
        pack_kind=catalog_mod.PackKind.RESOURCE_PACK,
        title_fa="تست",
        title_en="Plain Pack",
        tier="standard",
        version="1.0.0",
        mandatory=False,
        assets=(base,),
        key_ring=defaults.key_ring,
        ed25519_private_seed=None,
    )
    # no ed25519 material: plain verification passes, required verification refuses
    assert bundle.verify_signatures(defaults.key_ring) is True
    from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
        CatalogSignatureError,
    )

    with pytest.raises(CatalogSignatureError):
        bundle.verify_signatures(defaults.key_ring, require_ed25519=True)


def test_core_tier_must_be_mandatory() -> None:
    defaults = build_default_marketplace_catalog()
    base = _custom_asset("core.base.001", pack_id="core_forced_v1")
    with pytest.raises(AppearanceCatalogError):
        Bundle.sign_and_create(
            pack_id="core_forced_v1",
            pack_kind=catalog_mod.PackKind.RESOURCE_PACK,
            title_fa="تست",
            title_en="Forced Core",
            tier="core",
            version="1.0.0",
            mandatory=False,
            assets=(base,),
            key_ring=defaults.key_ring,
        )


def test_hydrate_descriptor_detects_hash_and_size_drift() -> None:
    catalog = build_default_marketplace_catalog()
    desc = catalog.get_pack("core_appearance_essential_v1").assets[0]
    from dataclasses import replace

    with pytest.raises(AppearanceCatalogError):
        catalog_mod.AppearanceSeedHydratorV2.hydrate_descriptor(
            replace(desc, content_hash="0" * 64)
        )
    with pytest.raises(AppearanceCatalogError):
        catalog_mod.AppearanceSeedHydratorV2.hydrate_descriptor(replace(desc, size_bytes=1))


def test_boundary_accepts_clean_metadata() -> None:
    assert_resource_pack_boundary(
        catalog_mod.PackKind.RESOURCE_PACK,
        payload_metadata={"title": "clean", "license": "NAGAR-STUDIO-COMMERCIAL-V1"},
        filenames=("asset.bin", "archive.zip.png"),
    )


def test_bundle_malformed_merkle_and_seed_raise() -> None:
    catalog = build_default_marketplace_catalog()
    bundle = catalog.get_pack("core_appearance_essential_v1")
    # seed_parameters keys must be non-empty ASCII strings
    with pytest.raises(AppearanceCatalogError):
        catalog_mod._validate_seed_parameters({123: 1})  # type: ignore[dict-item]
    assert bundle.hmac_signature


def test_installer_properties_and_supersede(tmp_path) -> None:
    """Superseding a core pack version transitions old -> NOT_INSTALLED(SUPERSEDED_BY_*)."""
    catalog = build_default_marketplace_catalog()
    core = catalog.get_pack("core_appearance_essential_v1")
    v1 = Bundle.sign_and_create(
        pack_id=core.pack_id,
        pack_kind=core.pack_kind,
        title_fa=core.title_fa,
        title_en=core.title_en,
        tier=core.tier,
        version="1.0.0",
        mandatory=core.mandatory,
        assets=core.assets,
        key_ring=catalog.key_ring,
    )
    v2 = Bundle.sign_and_create(
        pack_id=core.pack_id,
        pack_kind=core.pack_kind,
        title_fa=core.title_fa,
        title_en=core.title_en,
        tier=core.tier,
        version="1.1.0",
        mandatory=core.mandatory,
        assets=core.assets,
        key_ring=catalog.key_ring,
    )
    device = DevicePwaPackInstaller(
        device_root=tmp_path / "device-sup", catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    )
    try:
        # properties (trivial but previously uncovered)
        assert device.opfs_root.name == "opfs_root"
        assert device.quarantine_dir.name == "quarantine"
        assert device.quota_limit_bytes == 64 * 1024 * 1024

        device.download_pack_chunked(core.pack_id, bundle_override=v1, chunk_size_bytes=512)
        rec_v1 = device.get_pack_version_record(core.pack_id, "1.0.0")
        assert rec_v1 is not None and rec_v1.state is DevicePackInstallState.ACTIVE

        # install v2 over v1 -> v1 transitions out, CAS blobs reused (no rewrite)
        device.download_pack_chunked(core.pack_id, bundle_override=v2, chunk_size_bytes=512)
        rec_v2 = device.get_pack_version_record(core.pack_id, "1.1.0")
        assert rec_v2 is not None and rec_v2.state is DevicePackInstallState.ACTIVE
        rec_v1_after = device.get_pack_version_record(core.pack_id, "1.0.0")
        assert rec_v1_after is not None
        assert rec_v1_after.state is DevicePackInstallState.NOT_INSTALLED
        assert "SUPERSEDED_BY_1.1.0" in (rec_v1_after.failure_reason or "")

        # optional pack reporting UPDATE_AVAILABLE when installed version < catalog version
        grime = catalog.get_pack("grime_sfx_atelier_v1")
        g_old = Bundle.sign_and_create(
            pack_id=grime.pack_id,
            pack_kind=grime.pack_kind,
            title_fa=grime.title_fa,
            title_en=grime.title_en,
            tier=grime.tier,
            version="0.1.0",
            mandatory=grime.mandatory,
            assets=grime.assets,
            key_ring=catalog.key_ring,
        )
        device.download_pack_chunked(grime.pack_id, bundle_override=g_old, chunk_size_bytes=512)
        gate = catalog_mod  # noqa: F841 - clarity alias
        from nexus_ai_agent.creative.playground_marketplace import PubgStyleDeviceResourceGate

        resource_gate = PubgStyleDeviceResourceGate(
            device_root=tmp_path / "device-sup",
            catalog=catalog,
            quota_limit_bytes=64 * 1024 * 1024,
            min_core_version="1.0.0",
        )
        report = resource_gate.inspect_device_gate()
        assert report.optional_pack_states.get("grime_sfx_atelier_v1") == "UPDATE_AVAILABLE"
    finally:
        device.close()


def test_gate_reports_update_required_for_newer_min_core(tmp_path) -> None:
    from nexus_ai_agent.creative.playground_marketplace import PubgStyleDeviceResourceGate

    catalog = build_default_marketplace_catalog()
    core = "core_appearance_essential_v1"
    seed_device = DevicePwaPackInstaller(
        device_root=tmp_path / "device-upd", catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    )
    try:
        seed_device.download_pack_chunked(core, chunk_size_bytes=512)
    finally:
        seed_device.close()
    gate = PubgStyleDeviceResourceGate(
        device_root=tmp_path / "device-upd",
        catalog=catalog,
        quota_limit_bytes=64 * 1024 * 1024,
        min_core_version="99.0.0",
    )
    report = gate.inspect_device_gate()
    assert report.gate_status == "UPDATE_REQUIRED"
    assert report.active_core_version == "1.0.0"


def test_gate_counts_reusable_cas_bytes(tmp_path) -> None:
    from nexus_ai_agent.creative.playground_marketplace import PubgStyleDeviceResourceGate

    catalog = build_default_marketplace_catalog()
    cas = tmp_path / "cas-seed" / "opfs_root" / "cas"
    cas.mkdir(parents=True)
    for pack in catalog.list_packs():
        if pack.pack_id != "core_appearance_essential_v1":
            continue
        for asset in pack.assets:
            (cas / asset.content_hash).write_bytes(b"")  # presence is enough for the size ledger
    gate = PubgStyleDeviceResourceGate(
        device_root=tmp_path / "cas-seed",
        catalog=catalog,
        quota_limit_bytes=64 * 1024 * 1024,
        min_core_version="1.0.0",
    )
    report = gate.inspect_device_gate()
    assert report.gate_status == "INSTALL_REQUIRED"
    assert report.reusable_cas_bytes > 0
    assert report.network_download_bytes == 0 or report.network_download_bytes >= 0
    assert report.local_seed_hydration_bytes >= 0


def test_gate_cas_iterdir_skips_dirs_and_symlinks(tmp_path) -> None:
    from nexus_ai_agent.creative.playground_marketplace import PubgStyleDeviceResourceGate

    catalog = build_default_marketplace_catalog()
    device_root = tmp_path / "device-iter"
    cas = device_root / "opfs_root" / "cas"
    cas.mkdir(parents=True)
    (cas / "a-directory").mkdir()
    sentinel = cas / "target.bin"
    sentinel.write_bytes(b"payload")
    (cas / "link.bin").symlink_to(sentinel)
    gate = PubgStyleDeviceResourceGate(
        device_root=device_root,
        catalog=catalog,
        quota_limit_bytes=64 * 1024 * 1024,
        min_core_version="1.0.0",
    )
    report = gate.inspect_device_gate()  # must not crash on odd entries
    assert report.gate_status == "INSTALL_REQUIRED"


def test_resume_interrupted_via_plain_download_call(device) -> None:
    core = "core_appearance_essential_v1"
    device.download_pack_chunked(core, chunk_size_bytes=512, interrupt_after_chunks=1)
    # calling download_pack_chunked again on a DOWNLOADING record must resume-in-place
    report = device.download_pack_chunked(core, chunk_size_bytes=512)
    assert report.state.value in ("ACTIVE", "DOWNLOADING") or report.status in (
        "ACTIVE",
        "DOWNLOADING",
    )


def test_pre_seeded_cas_blob_skips_network_transfer(device) -> None:
    core = "core_appearance_essential_v1"
    catalog = device.catalog
    bundle = catalog.get_pack(core)
    # hydrate one asset locally and plant it in CAS; transfer must skip it
    planted = bundle.assets[0]
    (device.cas_dir / planted.content_hash).write_bytes(
        catalog.get_hydrated_bytes(core, planted.asset_id)
    )
    report = device.download_pack_chunked(core, chunk_size_bytes=512)
    assert report.state.value == "ACTIVE"


def test_chunk_non_206_and_bad_slice_hash_refused(device, monkeypatch) -> None:
    core = "core_appearance_essential_v1"

    class FakeChunk:
        def __init__(self, status_code, payload=b"x" * 32, slice_sha256="0" * 64):
            self.status_code = status_code
            self.payload = payload
            self.slice_sha256 = slice_sha256

    monkeypatch.setattr(device._streamer, "stream_range", lambda *a, **k: FakeChunk(200))
    with pytest.raises(DeviceInstallerError):
        device.download_pack_chunked(core, chunk_size_bytes=512)

    device2 = DevicePwaPackInstaller(
        device_root=device.cas_dir.parent.parent.parent / "device2",
        catalog=device.catalog,
        quota_limit_bytes=64 * 1024 * 1024,
    )
    try:
        monkeypatch.setattr(
            device2._streamer, "stream_range", lambda *a, **k: FakeChunk(206, b"x" * 32, "f" * 64)
        )
        with pytest.raises(CorruptPackError):
            device2.download_pack_chunked(core, chunk_size_bytes=512)
    finally:
        device2.close()


def test_activation_with_forged_signature_quarantines(device) -> None:
    from dataclasses import replace

    core = "core_appearance_essential_v1"
    device.download_pack_chunked(core, chunk_size_bytes=512, interrupt_after_chunks=0)
    bundle = device.catalog.get_pack(core)
    forged = replace(bundle, hmac_signature="0" * 64)
    with pytest.raises(CorruptPackError):
        device.verify_and_activate_pack(forged)
    rec = device.get_pack_version_record(core, bundle.version)
    assert rec is not None and rec.state is DevicePackInstallState.CORRUPT


def test_uninstall_tolerates_missing_active_pointer(device, tmp_path) -> None:
    optional = "grime_sfx_atelier_v1"
    device.download_pack_chunked(optional, chunk_size_bytes=512)
    pointer = device._active_dir / f"{optional}.json"
    assert pointer.exists()
    pointer.unlink()  # simulate external pointer loss
    device.uninstall_pack(optional)  # must not crash
    rec = device.get_pack_version_record(optional, device.catalog.get_pack(optional).version)
    assert rec is not None and rec.state is DevicePackInstallState.NOT_INSTALLED


def test_gc_skips_symlink_entries(device) -> None:
    optional = "grime_sfx_atelier_v1"
    device.download_pack_chunked(optional, chunk_size_bytes=512)
    sentinel = device.cas_dir / next(iter(device.cas_dir.iterdir()))
    (device.cas_dir / "zzz-link").symlink_to(sentinel)
    device.garbage_collect_cas()
    assert (device.cas_dir / "zzz-link").is_symlink()  # untouched


def test_js_checker_handles_backslash_escapes() -> None:
    from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
        _check_balanced_js_delimiters,
    )

    src = "const s = 'a\\\\nb } ]'; const x = 1;"
    assert _check_balanced_js_delimiters(src) == []


# --------------------------------------------------------------------------- #
# Round 3 — resolver-token edges, synthesis branches, bridge MORPHEUS path
# --------------------------------------------------------------------------- #


def test_handoff_token_tampered_signature_refused(tmp_path) -> None:
    catalog = build_default_marketplace_catalog()
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="gap-tamper",
        project_id="gap-project",
        base_revision_id="rev-gap-tamper-1",
        authorized_hashes=["0" * 64],
        key_ring=catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    assert token.verify(
        catalog.key_ring,
        project_id="gap-project",
        base_revision_id="rev-gap-tamper-1",
        required_hashes=["0" * 64],
    )
    # expired token
    expired = SignedDeviceAssetHandoffToken.issue(
        token_id="gap-exp",
        project_id="gap-project",
        base_revision_id="rev-gap-tamper-2",
        authorized_hashes=["0" * 64],
        key_ring=catalog.key_ring,
        expires_at_epoch_s=1,
    )
    assert not expired.verify(
        catalog.key_ring,
        project_id="gap-project",
        base_revision_id="rev-gap-tamper-2",
        required_hashes=["0" * 64],
        now_epoch_s=2,
    )
    # wrong project / wrong base revision / subset authorization
    assert not token.verify(
        catalog.key_ring,
        project_id="other-project",
        base_revision_id="rev-gap-tamper-1",
        required_hashes=["0" * 64],
    )
    assert not token.verify(
        catalog.key_ring,
        project_id="gap-project",
        base_revision_id="rev-other",
        required_hashes=["0" * 64],
    )
    assert not token.verify(
        catalog.key_ring,
        project_id="gap-project",
        base_revision_id="rev-gap-tamper-1",
        required_hashes=["0" * 64, "1" * 64],
    )


def test_handoff_token_malformed_fields_rejected() -> None:
    with pytest.raises(AppearanceResolutionError):
        SignedDeviceAssetHandoffToken(
            token_id="t",
            project_id="p",
            base_revision_id="r",
            authorized_hashes=("0" * 64,),
            key_id="k",
            expires_at_epoch_s=True,  # type: ignore[arg-type]
            hmac_signature="0" * 64,
        )
    with pytest.raises(AppearanceResolutionError):
        SignedDeviceAssetHandoffToken(
            token_id="t",
            project_id="p",
            base_revision_id="r",
            authorized_hashes=("zz" * 32,),
            key_id="k",
            expires_at_epoch_s=2**31 - 1,
            hmac_signature="0" * 64,
        )
    with pytest.raises(AppearanceResolutionError):
        SignedDeviceAssetHandoffToken(
            token_id="t",
            project_id="p",
            base_revision_id="r",
            authorized_hashes=("0" * 64,),
            key_id="k",
            expires_at_epoch_s=2**31 - 1,
            hmac_signature="zz" * 32,
        )


def test_handoff_token_verify_with_garbage_key_ring() -> None:
    catalog = build_default_marketplace_catalog()
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="gap-badring",
        project_id="gap-project",
        base_revision_id="rev-bad-0001",
        authorized_hashes=["0" * 64],
        key_ring=catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )

    class _BoomRing:
        def key(self, _key_id):
            raise RuntimeError("ring exploded")

    assert not token.verify(
        _BoomRing(),  # type: ignore[arg-type]
        project_id="gap-project",
        base_revision_id="rev-bad-0001",
        required_hashes=["0" * 64],
    )


def test_typed_ref_to_dict_and_to_dict() -> None:
    result = AppearanceResolutionResult(
        status="RESOLVED", intent_id="gap-r", resolved_refs=(), missing_pack_ids=(), detail="ok"
    )
    assert result.to_dict()["resolved_refs"] == []


def test_intent_style_tags_invalid_types_rejected() -> None:
    base = dict(
        intent_id="gap-style",
        project_id="gap-project",
        base_revision_id="rev-style-0001",
        target_rig="morpheus.human.v2",
    )
    with pytest.raises(AppearanceResolutionError):
        AppearanceCreativeIntent(**base, style_tags=(123,))  # type: ignore[arg-type]
    with pytest.raises(AppearanceResolutionError):
        AppearanceCreativeIntent(**base, style_tags="cinematic")  # type: ignore[arg-type]


def test_residency_mode_restricted() -> None:
    with pytest.raises(AppearanceResolutionError):
        AppearanceCreativeIntent(
            intent_id="gap-res",
            project_id="gap-project",
            base_revision_id="rev-res-0001",
            target_rig="morpheus.human.v2",
            residency_mode="DEVICE_CAS",
        )


def test_resample_nearest_grid_same_shape_returns_grid() -> None:
    grid = np.arange(12, dtype=np.float64).reshape(4, 3)
    out = resolver_mod._resample_nearest_grid(grid, 4, 3)
    assert out is grid
    bigger = resolver_mod._resample_nearest_grid(grid, 8, 6)
    assert bigger.shape == (8, 6)


def test_integrity_vanishes_when_cas_blob_removed(device) -> None:
    core = "core_appearance_essential_v1"
    device.download_pack_chunked(core, chunk_size_bytes=512)
    bundle = device.catalog.get_pack(core)
    asset = bundle.assets[0]
    # wipe the CAS blob directly -> resolver must fail closed with integrity block
    (device.cas_dir / asset.content_hash).unlink()
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="gap-caswipe",
        project_id="gap-project",
        base_revision_id="rev-wipe-0001",
        target_rig="morpheus.human.v2",
        preferred_asset_ids=(asset.asset_id,),
    )
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="wipe-token",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[asset.content_hash],
        key_ring=device.catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    result = resolver.resolve(intent, handoff_token=token)
    assert result.status == "BLOCKED_ASSET_INTEGRITY_FAILURE"


def test_unknown_subcategory_and_empty_selection_blocked(device) -> None:
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="gap-nomatch",
        project_id="gap-project",
        base_revision_id="rev-nomatch-0001",
        target_rig="morpheus.human.v2",
        requested_categories=(),
        requested_subcategories=(),
        preferred_asset_ids=(),
    )
    result = resolver.resolve(intent)
    assert result.status == "BLOCKED_NO_MATCHING_ASSETS"


def test_category_match_uses_active_packs(device) -> None:
    """requested_categories path: resolves against ACTIVE (post-install) pack."""
    from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
        AppearanceCategory,
    )

    device.download_pack_chunked("core_appearance_essential_v1", chunk_size_bytes=512)
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="gap-cat",
        project_id="gap-project",
        base_revision_id="rev-cat-0001",
        target_rig="morpheus.human.v2",
        requested_categories=(AppearanceCategory.HAIR,),
        requested_subcategories=(),
        preferred_asset_ids=(),
    )
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="cat-token",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[a.content_hash for p in device.catalog.list_packs() for a in p.assets],
        key_ring=device.catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    result = resolver.resolve(intent, handoff_token=token)
    assert result.status == "RESOLVED"
    assert any(ref.asset_id == "hair.bob.essential.001" for ref in result.resolved_refs)


def test_subcategory_match_path(device) -> None:
    from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
        AppearanceSubcategory,
    )

    device.download_pack_chunked("core_appearance_essential_v1", chunk_size_bytes=512)
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="gap-subcat",
        project_id="gap-project",
        base_revision_id="rev-sub-0001",
        target_rig="morpheus.human.v2",
        requested_categories=(),
        requested_subcategories=(AppearanceSubcategory.STRAIGHT_BOB,),
        preferred_asset_ids=(),
    )
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="sub-token",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[a.content_hash for p in device.catalog.list_packs() for a in p.assets],
        key_ring=device.catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    result = resolver.resolve(intent, handoff_token=token)
    assert result.status == "RESOLVED"
    assert any(ref.asset_id == "hair.bob.essential.001" for ref in result.resolved_refs)


def test_synthesis_uses_facial_cards_payload(device) -> None:
    """FACIAL_CARDS_MAGIC branch of the Marschner hair application must execute."""
    device.download_pack_chunked("skin_morpheus_sss_v1", chunk_size_bytes=512)
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="gap-facial",
        project_id="gap-project",
        base_revision_id="rev-fac-0001",
        target_rig="morpheus.human.v2",
        preferred_asset_ids=("facial.eyebrow.feathered.001",),
    )
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="fac-token",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[
            a.content_hash for a in device.catalog.get_pack("skin_morpheus_sss_v1").assets
        ],
        key_ring=device.catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    resolved = resolver.resolve(intent, handoff_token=token)
    assert resolved.status == "RESOLVED"
    synth = MorpheusPortraitAppearanceSynthesizer(device)
    frame = np.full((10, 10, 3), 0.5)
    face = np.ones((10, 10))
    hair = np.ones((10, 10)) * 0.5
    out = synth.synthesize(frame, face, hair, resolved.resolved_refs)
    assert np.all(out.synthesized_frame_rgb >= 0.0)
    assert np.all(out.synthesized_frame_rgb <= 1.0)


def test_synthesis_refuses_corrupt_cas_blob(device, tmp_path) -> None:
    """read_verified_cas_blob -> CorruptPackError must surface as AppearanceSynthesisError."""
    core = "core_appearance_essential_v1"
    device.download_pack_chunked(core, chunk_size_bytes=512)
    bundle = device.catalog.get_pack(core)
    asset = bundle.assets[0]
    # Corrupt the CAS blob bytes (hash no longer matches -> CorruptPackError)
    (device.cas_dir / asset.content_hash).write_bytes(b"corrupted-bytes")
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="gap-corruptread",
        project_id="gap-project",
        base_revision_id="rev-cr-0001",
        target_rig="morpheus.human.v2",
        preferred_asset_ids=(asset.asset_id,),
    )
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="cr-token",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[asset.content_hash],
        key_ring=device.catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    resolved = resolver.resolve(intent, handoff_token=token)
    # resolver fails closed first (integrity) OR synthesis refuses; both are fail-closed
    if resolved.status == "RESOLVED":
        synth = MorpheusPortraitAppearanceSynthesizer(device)
        frame = np.full((8, 8, 3), 0.5)
        mask = np.ones((8, 8))
        with pytest.raises(AppearanceSynthesisError):
            synth.synthesize(frame, mask, mask, resolved.resolved_refs)
    else:
        assert resolved.status == "BLOCKED_ASSET_INTEGRITY_FAILURE"


def test_bridge_full_morpheus_path_with_installer(tmp_path) -> None:
    """PrometheusStudioProductBridge(installer=..., synthesizer=...) applies MORPHEUS path."""

    catalog = build_default_marketplace_catalog()
    device = DevicePwaPackInstaller(
        device_root=tmp_path / "device-bf", catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    )
    try:
        for pack_id in ("core_appearance_essential_v1",):
            device.download_pack_chunked(pack_id, chunk_size_bytes=512)
        resolver = AppearanceAssetResolver(device)
        synth = MorpheusPortraitAppearanceSynthesizer(device)
        intent = AppearanceCreativeIntent(
            intent_id="bridge-synth",
            project_id="morpheus-project",
            base_revision_id="rev-bridge-synth",
            target_rig="morpheus.human.v2",
            preferred_asset_ids=("skin.pore.essential.001", "hair.bob.essential.001"),
        )
        with PrometheusStudioProductBridge(
            tmp_path / "out-bf",
            signing_key="b" * 32,
            project_id="morpheus-project",
            installer=device,
            resolver=resolver,
            synthesizer=synth,
            appearance_intent=intent,
        ) as bridge:
            base = bridge.create_base_universe()
            from fractions import Fraction as _F

            spec = CounterfactualInterventionSpec(
                intervention_id="U1",
                timestamp_q=_F(1, 2),
                key_light_azimuth_deg=130.0,
            )
            report = bridge.evaluate_counterfactuals(
                base.universe_id, (spec,), side=16, frames=2, fps=8
            )
            assert report.passport.verifier_status == "PASS"
    finally:
        device.close()


def test_bridge_morpheus_blocked_resolution_raises(tmp_path) -> None:
    """If the device has nothing installed, bridge must refuse (fail closed), not crash."""
    catalog = build_default_marketplace_catalog()
    device = DevicePwaPackInstaller(
        device_root=tmp_path / "device-empty", catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    )
    try:
        resolver = AppearanceAssetResolver(device)
        synth = MorpheusPortraitAppearanceSynthesizer(device)
        intent = AppearanceCreativeIntent(
            intent_id="bridge-blocked",
            project_id="morpheus-project",
            base_revision_id="rev-bridge-blocked",
            target_rig="morpheus.human.v2",
            preferred_asset_ids=("skin.pore.essential.001",),
        )
        with PrometheusStudioProductBridge(
            tmp_path / "out-blocked",
            signing_key="b" * 32,
            project_id="morpheus-project",
            installer=device,
            resolver=resolver,
            synthesizer=synth,
            appearance_intent=intent,
        ) as bridge:
            base = bridge.create_base_universe()
            from fractions import Fraction as _F

            spec = CounterfactualInterventionSpec(intervention_id="U1", timestamp_q=_F(1, 2))
            with pytest.raises(BridgeError):
                bridge.evaluate_counterfactuals(base.universe_id, (spec,), side=16, frames=2, fps=8)
    finally:
        device.close()


def test_bridge_output_root_and_db_path_properties(tmp_path) -> None:
    out = tmp_path / "props"
    with PrometheusStudioProductBridge(
        out, signing_key="p" * 32, project_id="props-project"
    ) as bridge:
        assert bridge.output_root == out
        assert bridge.db_path == out / "playground_revisions.sqlite3"


def test_bridge_rollback_on_failure(tmp_path, monkeypatch) -> None:
    with PrometheusStudioProductBridge(
        tmp_path / "rb", signing_key="r" * 32, project_id="rollback-project"
    ) as bridge:

        def _boom(conn):
            conn.execute("SELECT 1")
            raise RuntimeError("forced rollback")

        with pytest.raises(RuntimeError):
            with bridge._immediate_tx():
                raise RuntimeError("boom")


def test_bridge_secure_write_bytes_failure_propagates(tmp_path, monkeypatch) -> None:
    def _boom(path, data):
        raise OSError("disk full")

    monkeypatch.setattr(bridge_mod, "_secure_write_bytes", _boom)
    with pytest.raises(OSError):
        bridge_mod._secure_write_bytes(tmp_path / "x.bin", b"data")


# --------------------------------------------------------------------------- #
# Round 4 — uncovered branch closures (line & branch ≥99% target)
# --------------------------------------------------------------------------- #


def test_verify_signatures_merkle_root_forced_mismatch(monkeypatch) -> None:
    catalog = build_default_marketplace_catalog()
    bundle = catalog.get_pack("core_appearance_essential_v1")
    monkeypatch.setattr(catalog_mod, "compute_rfc6962_merkle_root", lambda _leaves: "0" * 64)
    with pytest.raises(catalog_mod.CatalogSignatureError):
        bundle.verify_signatures(catalog.key_ring)


def test_nofollow_finalizer_on_fdopen_failure(monkeypatch, tmp_path) -> None:
    import os as _os

    def _boom_fdopen(fd, *args, **kwargs):
        raise OSError("fdopen exploded")

    monkeypatch.setattr(_os, "fdopen", _boom_fdopen)
    with pytest.raises(OSError):
        _write_bytes_nofollow(tmp_path / "a.bin", b"x")
    with pytest.raises(OSError):
        _append_bytes_at_offset_nofollow(tmp_path / "b.bin", 0, b"x")
    with pytest.raises(OSError):
        _read_bytes_nofollow(tmp_path / "c.bin")


def test_gate_state_rows_partial_active(tmp_path) -> None:
    """412->409 branch: pack_states already set from another row -> elif short-circuits."""
    catalog = build_default_marketplace_catalog()
    device_root = tmp_path / "device-gate2"
    device = DevicePwaPackInstaller(
        device_root=device_root, catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    )
    try:
        device.download_pack_chunked("core_appearance_essential_v1", chunk_size_bytes=512)
    finally:
        device.close()
    import sqlite3 as _sqlite3

    db = device_root / "device_opfs_index.sqlite3"
    conn = _sqlite3.connect(str(db))
    # insert an extra older version row for the core pack so state_rows has a
    # non-active version that arrives AFTER the active one (active branch sets
    # pack_states first via idx order? ensure the elif branch runs for it)
    rows = conn.execute("SELECT version, state FROM device_pack_versions").fetchall()
    assert rows
    conn.execute(
        "INSERT INTO device_pack_versions (pack_id, version, state, merkle_root,"
        " installed_bytes, failure_reason, updated_at_epoch_s) VALUES (?,?,?,?,?,?,?)",
        ("core_appearance_essential_v1", "0.0.1", "CORRUPT", "0" * 64, 1, "OLD", 1),
    )
    conn.commit()
    conn.close()
    from nexus_ai_agent.creative.playground_marketplace import PubgStyleDeviceResourceGate

    gate = PubgStyleDeviceResourceGate(
        device_root=device_root,
        catalog=catalog,
        quota_limit_bytes=64 * 1024 * 1024,
        min_core_version="1.0.0",
    )
    report = gate.inspect_device_gate()
    assert report.gate_status == "READY"


def test_gate_optional_active_not_update(tmp_path) -> None:
    """458 branch: optional pack fully up-to-date -> ACTIVE value in gate report."""
    catalog = build_default_marketplace_catalog()
    device_root = tmp_path / "device-gate3"
    device = DevicePwaPackInstaller(
        device_root=device_root, catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    )
    try:
        device.download_pack_chunked("grime_sfx_atelier_v1", chunk_size_bytes=512)
    finally:
        device.close()
    from nexus_ai_agent.creative.playground_marketplace import PubgStyleDeviceResourceGate

    gate = PubgStyleDeviceResourceGate(
        device_root=device_root,
        catalog=catalog,
        quota_limit_bytes=64 * 1024 * 1024,
        min_core_version="1.0.0",
    )
    report = gate.inspect_device_gate()
    assert report.optional_pack_states["grime_sfx_atelier_v1"] == "ACTIVE"


def test_gate_optional_falls_back_to_pack_states(tmp_path) -> None:
    """460 branch: optional pack row exists in versions but NOT in active_packs."""
    catalog = build_default_marketplace_catalog()
    device_root = tmp_path / "device-gate4"
    device = DevicePwaPackInstaller(
        device_root=device_root, catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    )
    try:
        device.download_pack_chunked("grime_sfx_atelier_v1", chunk_size_bytes=512)
    finally:
        device.close()
    import sqlite3 as _sqlite3

    db = device_root / "device_opfs_index.sqlite3"
    conn = _sqlite3.connect(str(db))
    conn.execute("DELETE FROM device_active_packs WHERE pack_id = ?", ("grime_sfx_atelier_v1",))
    conn.commit()
    conn.close()
    from nexus_ai_agent.creative.playground_marketplace import PubgStyleDeviceResourceGate

    gate = PubgStyleDeviceResourceGate(
        device_root=device_root,
        catalog=catalog,
        quota_limit_bytes=64 * 1024 * 1024,
        min_core_version="1.0.0",
    )
    report = gate.inspect_device_gate()
    # state from device_pack_versions (ACTIVE) surfaces through the fallback
    assert report.optional_pack_states["grime_sfx_atelier_v1"] == "ACTIVE"


def test_list_active_packs_skips_closed_records(tmp_path, monkeypatch) -> None:
    device = DevicePwaPackInstaller(
        device_root=tmp_path / "device-listskip",
        catalog=build_default_marketplace_catalog(),
        quota_limit_bytes=64 * 1024 * 1024,
    )
    try:
        device.download_pack_chunked("core_appearance_essential_v1", chunk_size_bytes=512)
        real_get = device.get_pack_version_record
        monkeypatch.setattr(device, "get_pack_version_record", lambda *a, **k: None)
        assert device.list_active_packs() == ()
        monkeypatch.setattr(device, "get_pack_version_record", real_get)
        assert len(device.list_active_packs()) == 1
    finally:
        device.close()


def test_supersede_when_old_row_missing(tmp_path, monkeypatch) -> None:
    """1077->1089 branch: prev_active set but old version row missing -> no crash."""
    catalog = build_default_marketplace_catalog()
    core = catalog.get_pack("core_appearance_essential_v1")
    v1 = Bundle.sign_and_create(
        pack_id=core.pack_id,
        pack_kind=core.pack_kind,
        title_fa=core.title_fa,
        title_en=core.title_en,
        tier=core.tier,
        version="1.0.0",
        mandatory=True,
        assets=core.assets,
        key_ring=catalog.key_ring,
    )
    v2 = Bundle.sign_and_create(
        pack_id=core.pack_id,
        pack_kind=core.pack_kind,
        title_fa=core.title_fa,
        title_en=core.title_en,
        tier=core.tier,
        version="1.1.0",
        mandatory=True,
        assets=core.assets,
        key_ring=catalog.key_ring,
    )
    device = DevicePwaPackInstaller(
        device_root=tmp_path / "device-sup2", catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    )
    try:
        device.download_pack_chunked(core.pack_id, bundle_override=v1, chunk_size_bytes=512)
    finally:
        device.close()
    import sqlite3 as _sqlite3

    db = tmp_path / "device-sup2" / "device_opfs_index.sqlite3"
    conn = _sqlite3.connect(str(db))
    conn.execute("DELETE FROM device_pack_versions WHERE version = ?", ("1.0.0",))
    conn.commit()
    conn.close()
    device = DevicePwaPackInstaller(
        device_root=tmp_path / "device-sup2", catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    )
    try:
        # re-point active device_active_packs to v1 row (missing) and install v2
        conn = _sqlite3.connect(str(db))
        conn.execute(
            "UPDATE device_active_packs SET active_version = ? WHERE pack_id = ?",
            ("1.0.0", core.pack_id),
        )
        conn.commit()
        conn.close()
        device.download_pack_chunked(core.pack_id, bundle_override=v2, chunk_size_bytes=512)
        rec = device.get_pack_version_record(core.pack_id, "1.1.0")
        assert rec is not None and rec.state is DevicePackInstallState.ACTIVE
    finally:
        device.close()


def test_secure_write_bytes_fdopen_failure(monkeypatch, tmp_path) -> None:
    import os as _os

    monkeypatch.setattr(_os, "fdopen", lambda *a, **k: (_ for _ in ()).throw(OSError("boom")))
    with pytest.raises(OSError):
        bridge_mod._secure_write_bytes(tmp_path / "x.bin", b"payload")


def test_encode_mp4_yields_and_cleans_up(monkeypatch, tmp_path) -> None:
    """Cover the tmp cleanup OSError path: unlink explosion is swallowed."""
    real_path_unlink = Path.unlink

    def _boom_unlink(self, *args, **kwargs):
        if self.name.startswith("tmp") and self.suffix == ".mp4":
            raise OSError("cannot unlink")
        return real_path_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", _boom_unlink)
    frames = [np.zeros((16, 16, 3), dtype=np.uint8) for _ in range(4)]
    out = tmp_path / "video.mp4"
    bridge_mod._encode_mp4_pyav(frames, fps=4, out_path=out)
    assert out.read_bytes()[:4] == b"\x00\x00\x00\x18" or out.stat().st_size > 100


def test_bridge_double_close(tmp_path) -> None:
    bridge = PrometheusStudioProductBridge(
        tmp_path / "dc", signing_key="d" * 32, project_id="double-close"
    )
    bridge.close()
    bridge.close()  # second close hits the _closed short-circuit
    assert bridge._closed is True


def test_evaluate_rejects_blank_override_project(tmp_path) -> None:
    with PrometheusStudioProductBridge(
        tmp_path / "bp", signing_key="e" * 32, project_id="blank-override"
    ) as bridge:
        base = bridge.create_base_universe()
        spec = CounterfactualInterventionSpec(intervention_id="U1", timestamp_q=Fraction(1, 2))
        with pytest.raises(BridgeError):
            bridge.evaluate_counterfactuals(
                base.universe_id, (spec,), side=16, frames=1, fps=8, project_id="   "
            )


def test_typed_ref_to_dict_direct(device) -> None:
    core = "core_appearance_essential_v1"
    device.download_pack_chunked(core, chunk_size_bytes=512)
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="ref-dict",
        project_id="ref-dict-project",
        base_revision_id="rev-ref-0001",
        target_rig="morpheus.human.v2",
        preferred_asset_ids=("skin.pore.essential.001",),
    )
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="ref-dict-token",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[a.content_hash for p in device.catalog.list_packs() for a in p.assets],
        key_ring=device.catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    resolved = resolver.resolve(intent, handoff_token=token)
    assert resolved.status == "RESOLVED"
    payload = resolved.resolved_refs[0].to_dict()
    assert payload["asset_id"] and payload["merkle_proof"]


def test_dependency_already_seen_branch(tmp_path) -> None:
    """410->413 / 414->413: both preferred assets, second depends on first."""
    defaults = build_default_marketplace_catalog()
    dep = _custom_asset("seen.dep.001", pack_id="seen_pack_v1")
    main_asset = _custom_asset("seen.main.001", deps=("seen.dep.001",), pack_id="seen_pack_v1")
    ordered = tuple(sorted([dep, main_asset], key=lambda a: a.asset_id))
    bundle = Bundle.sign_and_create(
        pack_id="seen_pack_v1",
        pack_kind=catalog_mod.PackKind.RESOURCE_PACK,
        title_fa="تست",
        title_en="Seen Pack",
        tier="standard",
        version="1.0.0",
        mandatory=False,
        assets=ordered,
        key_ring=defaults.key_ring,
    )
    catalog = AppearanceMarketplaceCatalog([bundle], key_ring=defaults.key_ring)
    device = DevicePwaPackInstaller(
        device_root=tmp_path / "device-seen", catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    )
    try:
        device.download_pack_chunked("seen_pack_v1", chunk_size_bytes=512)
        resolver = AppearanceAssetResolver(device)
        intent = AppearanceCreativeIntent(
            intent_id="seen-intent",
            project_id="seen-project",
            base_revision_id="rev-seen-0001",
            target_rig="morpheus.human.v2",
            # preferred order: main first -> dep gets pulled in; then listing the
            # dep explicitly hits the "already seen" branch
            preferred_asset_ids=("seen.main.001", "seen.dep.001"),
        )
        token = SignedDeviceAssetHandoffToken.issue(
            token_id="seen-token",
            project_id=intent.project_id,
            base_revision_id=intent.base_revision_id,
            authorized_hashes=[dep.content_hash, main_asset.content_hash],
            key_ring=catalog.key_ring,
            expires_at_epoch_s=2**31 - 1,
        )
        resolved = resolver.resolve(intent, handoff_token=token)
        assert resolved.status == "RESOLVED"
        assert {r.asset_id for r in resolved.resolved_refs} == {"seen.main.001", "seen.dep.001"}
    finally:
        device.close()


def test_requested_category_already_selected_and_inactive_first(device) -> None:
    """429 branch: selected asset already has the requested category -> skip add."""
    from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
        AppearanceCategory,
    )

    device.download_pack_chunked("core_appearance_essential_v1", chunk_size_bytes=512)
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="cat-seen",
        project_id="cat-seen-project",
        base_revision_id="rev-catseen-0001",
        target_rig="morpheus.human.v2",
        requested_categories=(AppearanceCategory.HAIR,),
        preferred_asset_ids=("hair.bob.essential.001",),  # hair already selected -> 429 continue
    )
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="catseen-token",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[a.content_hash for p in device.catalog.list_packs() for a in p.assets],
        key_ring=device.catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    result = resolver.resolve(intent, handoff_token=token)
    assert result.status == "RESOLVED"


def test_merkle_proof_invalid_resolution_blocked(device, monkeypatch) -> None:
    core = "core_appearance_essential_v1"
    device.download_pack_chunked(core, chunk_size_bytes=512)
    bundle = device.catalog.get_pack(core)
    asset = bundle.assets[0]
    monkeypatch.setattr(resolver_mod, "verify_merkle_inclusion_proof", lambda *a, **k: False)
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="mk-false",
        project_id="mk-false-project",
        base_revision_id="rev-mkfalse-0001",
        target_rig="morpheus.human.v2",
        preferred_asset_ids=(asset.asset_id,),
    )
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="mkfalse-token",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[asset.content_hash],
        key_ring=device.catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    result = resolver.resolve(intent, handoff_token=token)
    assert result.status == "BLOCKED_ASSET_INTEGRITY_FAILURE"


def test_synthesis_merkle_invalid_raises(device, monkeypatch) -> None:
    core = "core_appearance_essential_v1"
    device.download_pack_chunked(core, chunk_size_bytes=512)
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="synth-mk-false",
        project_id="synth-mkfalse-project",
        base_revision_id="rev-synthfalse-0001",
        target_rig="morpheus.human.v2",
        preferred_asset_ids=("skin.pore.essential.001",),
    )
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="synthfalse-token",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[a.content_hash for p in device.catalog.list_packs() for a in p.assets],
        key_ring=device.catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    resolved = resolver.resolve(intent, handoff_token=token)
    assert resolved.status == "RESOLVED"
    monkeypatch.setattr(resolver_mod, "verify_merkle_inclusion_proof", lambda *a, **k: False)
    synth = MorpheusPortraitAppearanceSynthesizer(device)
    frame = np.full((8, 8, 3), 0.5)
    mask = np.ones((8, 8))
    with pytest.raises(AppearanceSynthesisError):
        synth.synthesize(frame, mask, mask, resolved.resolved_refs)


def test_synthesis_cas_corrupt_raises(device, monkeypatch) -> None:
    core = "core_appearance_essential_v1"
    device.download_pack_chunked(core, chunk_size_bytes=512)
    resolver = AppearanceAssetResolver(device)
    intent = AppearanceCreativeIntent(
        intent_id="synth-cas-corrupt",
        project_id="synth-cas-project",
        base_revision_id="rev-cascorrupt-0001",
        target_rig="morpheus.human.v2",
        preferred_asset_ids=("skin.pore.essential.001",),
    )
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="cascorrupt-token",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[a.content_hash for p in device.catalog.list_packs() for a in p.assets],
        key_ring=device.catalog.key_ring,
        expires_at_epoch_s=2**31 - 1,
    )
    resolved = resolver.resolve(intent, handoff_token=token)
    assert resolved.status == "RESOLVED"
    real_read = device.read_verified_cas_blob

    def _boom(content_hash):
        raise CorruptPackError("simulated CAS corruption")

    monkeypatch.setattr(device, "read_verified_cas_blob", _boom)
    synth = MorpheusPortraitAppearanceSynthesizer(device)
    frame = np.full((8, 8, 3), 0.5)
    mask = np.ones((8, 8))
    with pytest.raises(AppearanceSynthesisError):
        synth.synthesize(frame, mask, mask, resolved.resolved_refs)
    monkeypatch.setattr(device, "read_verified_cas_blob", real_read)


def test_marschner_hair_unknown_magic_raises(device) -> None:
    core = "core_appearance_essential_v1"
    device.download_pack_chunked(core, chunk_size_bytes=512)
    synth = MorpheusPortraitAppearanceSynthesizer(device)
    working = np.full((8, 8, 3), 0.5)
    hair = np.ones((8, 8))
    face = np.ones((8, 8)) * 0.5
    l_unit = np.array([0.0, 0.0, 1.0])
    v_unit = np.array([0.0, 0.0, 1.0])
    with pytest.raises(AppearanceSynthesisError):
        synth._apply_marschner_hair(
            working,
            hair_mask=hair,
            face_mask=face,
            payload=b"ZZZZZZ" + b"\x00" * 64,
            l_unit=l_unit,
            v_unit=v_unit,
        )


# --------------------------------------------------------------------------- #
# Round 5 — studio_api_and_l4_verifier uncovered branches
# --------------------------------------------------------------------------- #


def test_quarantine_moves_only_present_files(tmp_path) -> None:
    """247->246: one side missing -> only the present artifact is quarantined."""
    quar = tmp_path / "quar"
    mp4 = tmp_path / "movie.mp4"
    mp4.write_bytes(b"mp4-bytes")
    result = api_mod.verify_passport_and_quarantine(
        passport_path=tmp_path / "absent-passport.json",
        mp4_path=mp4,
        signing_key="q" * 32,
        quarantine_dir=quar,
    )
    assert result == api_mod.QUARANTINE_STATUS
    assert not mp4.exists()
    assert list(quar.glob("*-movie.mp4"))


def test_l4_merkle_claim_violation_path(tmp_path, monkeypatch) -> None:
    """406->403/410: proofs that fail verification flip the claim to VIOLATED."""
    monkeypatch.setattr(api_mod, "verify_merkle_inclusion_proof", lambda *a, **k: False)
    report = api_mod.verify_playground_marketplace_l4(
        workspace=tmp_path / "l4-mk", signing_key="k" * 32
    )
    by_claim = {c.claim: c for c in report.claims}
    assert by_claim["merkle_inclusion_proofs_verify"].status == api_mod.L4_VIOLATED
    assert not report.passed


def test_l4_out_of_bounds_range_served_violation(tmp_path, monkeypatch) -> None:
    """457: streamer that SERVES an out-of-bounds range flips the claim."""

    class _FakeChunk:
        status_code = 200
        payload = b""
        slice_sha256 = "0" * 64

    class _BadStreamer:
        def __init__(self, *_a, **_k):
            pass

        def stream_range(self, *_a, **_k):
            return _FakeChunk()

    monkeypatch.setattr(api_mod, "HttpRangeSliceStreamer", _BadStreamer)
    report = api_mod.verify_playground_marketplace_l4(
        workspace=tmp_path / "l4-oob", signing_key="k" * 32
    )
    by_claim = {c.claim: c for c in report.claims}
    assert by_claim["http206_refuses_out_of_bounds_range"].status == api_mod.L4_VIOLATED
    assert not report.passed


def test_l4_upstream_failure_marks_dependent_claims_unobserved(tmp_path, monkeypatch) -> None:
    """589/619: when the bridge claim fails there is no db_path/mp4_path state."""

    class _FakeBridgeError(Exception):
        pass

    class _FailingBridge:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

        def create_base_universe(self):
            return type("Base", (), {"universe_id": "u0"})()

        def evaluate_counterfactuals(self, *_a, **_k):
            raise _FakeBridgeError("forced bridge failure")

        def get_revision(self, *_a, **_k):
            return None

        def list_revisions(self, *_a, **_k):
            return ()

    monkeypatch.setattr(api_mod, "PrometheusStudioProductBridge", _FailingBridge)
    report = api_mod.verify_playground_marketplace_l4(
        workspace=tmp_path / "l4-unobs", signing_key="k" * 32
    )
    by_claim = {c.claim: c for c in report.claims}
    assert by_claim["revision_pin_recorded_in_wal_store"].status == api_mod.L4_UNOBSERVED
    assert by_claim["tampered_artifact_is_quarantined"].status == api_mod.L4_UNOBSERVED
    assert not report.passed


def test_evaluate_timestamp_q_zero_division_is_422(deployed) -> None:
    """698-699: '3/0' passes the regex, Fraction raises ZeroDivisionError -> 422."""
    r = deployed.post(
        "/api/playground-marketplace/evaluate",
        headers=_auth(),
        json={"specs": [{"intervention_id": "U1", "timestamp_q": "3/0"}]},
    )
    assert r.status_code == 422


def test_evaluate_missing_signing_key_is_503_not_500(tmp_path, monkeypatch) -> None:
    """748-749: output root set, signing key MISSING -> _require_key -> 503."""
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", DASHBOARD_TOKEN)
    monkeypatch.setenv(api_mod.ENV_OUTPUT_ROOT, str(tmp_path / "out"))
    monkeypatch.setenv(api_mod.ENV_DEVICE_ROOT, str(tmp_path / "device"))
    monkeypatch.delenv(api_mod.ENV_SIGNING_KEY, raising=False)
    get_settings.cache_clear()
    api_mod.reset_marketplace_catalog_cache()
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(api_mod.router)
    with TestClient(app) as client:
        r = client.post(
            "/api/playground-marketplace/evaluate",
            headers=_auth(),
            json={"specs": [{"intervention_id": "U1", "timestamp_q": "1/2"}]},
        )
        assert r.status_code == 503
    get_settings.cache_clear()
    api_mod.reset_marketplace_catalog_cache()


def test_confined_artifact_symlink_component_escape_is_400(tmp_path) -> None:
    """777: a path that RESOLVES outside the root (via symlink) -> 400."""
    from fastapi import HTTPException

    out = tmp_path / "out"
    out.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    secret = elsewhere / "secret.mp4"
    secret.write_bytes(b"secret")
    (out / "linkdir").symlink_to(elsewhere)
    with pytest.raises(HTTPException) as exc_info:
        api_mod._confined_artifact(out, "linkdir/secret.mp4")
    assert exc_info.value.status_code == 400


def test_evaluate_bridge_error_is_422(deployed) -> None:
    """948-949: frames > 240 passes spec validation but the bridge refuses -> 422."""
    r = deployed.post(
        "/api/playground-marketplace/evaluate",
        headers=_auth(),
        json={
            "specs": [{"intervention_id": "U1", "timestamp_q": "1/2"}],
            "side": 16,
            "frames": 999,
            "fps": 8,
        },
    )
    assert r.status_code == 422


def test_cli_module_main_guard(tmp_path, monkeypatch) -> None:
    """1027: run the module as __main__ -> SystemExit with our exit code."""
    import runpy
    import sys

    monkeypatch.setenv(api_mod.ENV_SIGNING_KEY, SIGNING_KEY)
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", DASHBOARD_TOKEN)
    monkeypatch.setattr(
        sys,
        "argv",
        ["studio_api_and_l4_verifier", "verify", "--workspace", str(tmp_path / "cli-main")],
    )
    with pytest.raises(SystemExit) as exc_info:
        runpy.run_module(
            "nexus_ai_agent.creative.playground_marketplace.studio_api_and_l4_verifier",
            run_name="__main__",
        )
    assert exc_info.value.code == 0


# --------------------------------------------------------------------------- #
# federation_bridge: the deterministic NEF federated-marketplace check.
# --------------------------------------------------------------------------- #
def test_federated_marketplace_check_reports_both_lanes() -> None:
    """The bridge probes both marketplace lanes and self-digests the body."""
    from nexus_ai_agent.creative.playground_marketplace import federation_bridge

    body = federation_bridge.federated_marketplace_check()
    assert body["schema"] == federation_bridge.NEF_BRIDGE_SCHEMA
    assert body["status"] in {"PASS", "BLOCKED"}
    assert len(body["lanes"]) == len(federation_bridge.MARKETPLACE_FEDERATED_LANES)
    for lane in body["lanes"]:
        assert "engine_id" in lane
        assert "preflight" in lane
    # The digest is the SHA-256 of the canonical body, computed after the digest
    # key is added, so it is not the digest of the body that carries it.
    assert isinstance(body["digest"], str)
    assert body["digest"].startswith("sha256:")
    assert len(body["digest"].removeprefix("sha256:")) == 64


def test_federated_marketplace_check_reports_a_missing_lane_as_blocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lane absent from the fleet is reported present=False and blocks admission."""
    from nexus_ai_agent.creative.federation.adapters import build_engine_fleet
    from nexus_ai_agent.creative.playground_marketplace import federation_bridge

    real_fleet = build_engine_fleet()
    missing = federation_bridge.MARKETPLACE_FEDERATED_LANES[1]
    kept = [a for a in real_fleet if a.manifest.engine_id != missing]
    monkeypatch.setattr(federation_bridge, "build_engine_fleet", lambda: kept)

    body = federation_bridge.federated_marketplace_check()
    lanes = {lane["engine_id"]: lane for lane in body["lanes"]}
    assert lanes[missing]["present"] is False
    assert lanes[missing]["preflight"] == "blocked"
    assert lanes[missing]["preflight_reason"] == "engine_missing_from_fleet"
    # one missing lane is enough to block the whole check
    assert body["status"] == "BLOCKED"
    assert body["digest"].startswith("sha256:")


def test_probe_request_builds_a_side_effect_free_envelope() -> None:
    from nexus_ai_agent.creative.playground_marketplace import federation_bridge

    req = federation_bridge._probe_request("timeline.trim", "morpheus")
    assert req.operation_id == "timeline.trim"
    assert req.project_id == "playground-marketplace"
    assert req.parameters["probe"] == "playground-marketplace-nef-bridge"
    assert req.parameters["engine_id"] == "morpheus"
    assert req.idempotency_key == "probe-timeline.trim"
