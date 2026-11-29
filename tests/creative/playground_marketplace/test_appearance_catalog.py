"""Wave 1 — appearance catalog, seed hydrator V2, Merkle & HTTP 206 streamer tests."""

from __future__ import annotations

import hashlib

import pytest

from nexus_ai_agent.creative.playground_marketplace import appearance_catalog as ac

EXPECTED_PACKS = 6
EXPECTED_ASSETS = 19


@pytest.fixture(scope="module")
def catalog() -> ac.AppearanceMarketplaceCatalog:
    return ac.build_default_marketplace_catalog()


def test_catalog_builds_canonical_packs(catalog) -> None:
    packs = catalog.list_packs()
    assert len(packs) == EXPECTED_PACKS
    assert tuple(p.pack_id for p in packs) == tuple(sorted(ac.CANONICAL_PACK_IDS))
    assert sum(len(p.assets) for p in packs) == EXPECTED_ASSETS


def test_catalog_summary_totals(catalog) -> None:
    summary = catalog.to_catalog_summary()
    assert summary["total_packs"] == EXPECTED_PACKS
    assert summary["total_assets"] == EXPECTED_ASSETS
    assert summary["total_catalog_bytes"] > 0
    assert len(summary["packs"]) == EXPECTED_PACKS


def test_hydrate_descriptor_roundtrip_deterministic(catalog) -> None:
    for bundle in catalog.list_packs():
        for asset in bundle.assets:
            first = ac.AppearanceSeedHydratorV2.hydrate_descriptor(asset)
            second = ac.AppearanceSeedHydratorV2.hydrate_descriptor(asset)
            assert first == second
            assert hashlib.sha256(first).hexdigest() == asset.content_hash
            assert len(first) == asset.size_bytes


def test_seed_hydrator_recipes_cover_all_kinds() -> None:
    assert len(ac.SEED_RECIPE_IDS) >= 6


def test_hydrator_rejects_unknown_parameter(catalog) -> None:
    descriptor = catalog.list_packs()[0].assets[0]
    with pytest.raises(ac.AppearanceCatalogError):
        ac.AppearanceSeedHydratorV2.hydrate(descriptor.seed_recipe_id, {"bogus_key": 1}, (64, 64))


def test_hydrator_rejects_bad_int_type() -> None:
    with pytest.raises(ac.AppearanceCatalogError):
        ac.AppearanceSeedHydratorV2.hydrate(
            "cosserat_hair_bundle_v2", {"seed_milli": "not-an-int"}, (64, 64)
        )


def test_bundle_signature_verifies(catalog) -> None:
    for bundle in catalog.list_packs():
        assert bundle.verify_signatures(catalog.key_ring) is True


def test_bundle_signature_detects_tamper(catalog) -> None:
    import dataclasses

    bundle = catalog.list_packs()[0]
    tampered = dataclasses.replace(bundle, hmac_signature="0" * 64)
    with pytest.raises(ac.CatalogSignatureError):
        tampered.verify_signatures(catalog.key_ring)


def test_bundle_merkle_root_enforced_at_construction(catalog) -> None:
    import dataclasses

    bundle = catalog.list_packs()[0]
    # The frozen bundle refuses to exist with a Merkle root that does not
    # match its asset leaves — tampering is impossible, not merely detectable.
    with pytest.raises(ac.AppearanceCatalogError):
        dataclasses.replace(bundle, merkle_root="0" * 64)


def test_verify_signatures_unknown_key_id(catalog, monkeypatch) -> None:
    from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing

    bundle = catalog.list_packs()[0]
    foreign = StaticKeyRing({"other": b"x" * 32}, active_key_id="other")
    with pytest.raises(ac.CatalogSignatureError):
        bundle.verify_signatures(foreign)


def test_require_ed25519_enforced(catalog) -> None:
    bundle = catalog.list_packs()[0]
    if bundle.ed25519_signature is None:
        with pytest.raises(ac.CatalogSignatureError):
            bundle.verify_signatures(catalog.key_ring, require_ed25519=True)
    else:
        assert bundle.verify_signatures(catalog.key_ring, require_ed25519=True) is True


def test_merkle_inclusion_proof_roundtrip(catalog) -> None:
    for bundle in catalog.list_packs():
        for asset in bundle.assets:
            proof = bundle.build_merkle_inclusion_proof(asset.asset_id)
            assert ac.verify_merkle_inclusion_proof(
                asset.asset_id, asset.content_hash, bundle.merkle_root, proof
            )


def test_merkle_inclusion_proof_rejects_wrong_hash(catalog) -> None:
    bundle = catalog.list_packs()[0]
    asset = bundle.assets[0]
    proof = bundle.build_merkle_inclusion_proof(asset.asset_id)
    assert not ac.verify_merkle_inclusion_proof(asset.asset_id, "0" * 64, bundle.merkle_root, proof)
    assert not ac.verify_merkle_inclusion_proof(asset.asset_id, asset.content_hash, "0" * 64, proof)
    assert not ac.verify_merkle_inclusion_proof(
        asset.asset_id, asset.content_hash, bundle.merkle_root, ()
    )


def test_merkle_proof_unknown_asset_raises(catalog) -> None:
    bundle = catalog.list_packs()[0]
    with pytest.raises(KeyError):
        bundle.build_merkle_inclusion_proof("no.such.asset")


def test_compute_merkle_root_single_leaf() -> None:
    root = ac.compute_rfc6962_merkle_root([("test.asset.001", "b" * 64)])
    leaf = ac.compute_rfc6962_leaf_hash("test.asset.001", "b" * 64)
    assert root == leaf.hex()


def test_compute_merkle_root_empty_raises() -> None:
    with pytest.raises(ac.AppearanceCatalogError):
        ac.compute_rfc6962_merkle_root([])


def test_leaf_hash_domain_separation() -> None:
    leaf = ac.compute_rfc6962_leaf_hash("test.asset.001", "b" * 64)
    assert len(leaf) == 32
    internal = ac._rfc6962_node_hash(leaf, leaf)
    assert internal != leaf
    # RFC 6962 leaf/internal domain separation: SHA256(0x00 || …) != SHA256(0x01 || …)
    raw_leaf = hashlib.sha256(b"\x00test.asset.001:" + b"b" * 64).digest()
    assert leaf == raw_leaf


def test_thumbnail_svg_deterministic(catalog) -> None:
    descriptor = catalog.list_packs()[0].assets[0]
    first = ac.generate_deterministic_thumbnail_svg(descriptor)
    second = ac.generate_deterministic_thumbnail_svg(descriptor)
    assert first == second
    assert first.startswith(b"<svg") or b"<svg" in first


def test_boundary_allows_resource_pack() -> None:
    ac.assert_resource_pack_boundary(ac.PackKind.RESOURCE_PACK)


def test_boundary_rejects_capability_pack() -> None:
    with pytest.raises(ac.ResourcePackBoundaryError):
        ac.assert_resource_pack_boundary(ac.PackKind.CAPABILITY_PACK)


def test_boundary_rejects_forbidden_metadata() -> None:
    with pytest.raises(ac.ResourcePackBoundaryError):
        ac.assert_resource_pack_boundary(
            ac.PackKind.RESOURCE_PACK, payload_metadata={"entrypoints": ["x.py"]}
        )


def test_boundary_rejects_executable_suffix() -> None:
    with pytest.raises(ac.ResourcePackBoundaryError):
        ac.assert_resource_pack_boundary(ac.PackKind.RESOURCE_PACK, filenames=["evil.exe"])


def test_boundary_rejects_non_packkind() -> None:
    with pytest.raises(ac.ResourcePackBoundaryError):
        ac.assert_resource_pack_boundary("RESOURCE_PACK")  # type: ignore[arg-type]


def test_find_asset(catalog) -> None:
    bundle, desc = catalog.find_asset("hair.bob.essential.001")
    assert desc.asset_id == "hair.bob.essential.001"
    with pytest.raises(KeyError):
        catalog.find_asset("no.such.asset")


def test_filter_assets_by_category_and_subcategory(catalog) -> None:
    hair = catalog.filter_assets(category=ac.AppearanceCategory.HAIR)
    assert hair and all(a.category is ac.AppearanceCategory.HAIR for a in hair)
    sub = catalog.filter_assets(subcategory=ac.AppearanceSubcategory.STRAIGHT_BOB)
    assert sub and all(a.subcategory is ac.AppearanceSubcategory.STRAIGHT_BOB for a in sub)
    rigged = catalog.filter_assets(compatible_rig="morpheus.human.v2")
    assert rigged and all("morpheus.human.v2" in a.compatible_rigs for a in rigged)


def test_get_hydrated_bytes_unknown_raises(catalog) -> None:
    with pytest.raises(KeyError):
        catalog.get_hydrated_bytes("nope", "nope")


def test_pack_to_storage_manifest(catalog) -> None:
    bundle = catalog.list_packs()[0]
    manifest = bundle.to_storage_resource_pack_manifest()
    assert manifest is not None


def test_bundle_to_dict_contains_signature_fields(catalog) -> None:
    bundle = catalog.list_packs()[0]
    payload = bundle.to_dict()
    assert payload["hmac_signature"]
    assert payload["merkle_root"]


def test_bundle_signing_bytes_stable(catalog) -> None:
    bundle = catalog.list_packs()[0]
    assert bundle.signing_bytes() == bundle.signing_bytes()
    assert isinstance(bundle.canonical_unsigned_dict(), dict)


def test_total_bytes(catalog) -> None:
    bundle = catalog.list_packs()[0]
    assert bundle.total_bytes == sum(a.size_bytes for a in bundle.assets)


def test_descriptor_to_dict_is_json_safe(catalog) -> None:
    import json

    descriptor = catalog.list_packs()[0].assets[0]
    json.dumps(descriptor.to_dict())


# --- HTTP 206 streamer ----------------------------------------------------------


def test_streamer_full_and_partial(catalog) -> None:
    streamer = ac.HttpRangeSliceStreamer(catalog)
    bundle = catalog.get_pack("core_appearance_essential_v1")
    asset = bundle.assets[0]
    full = catalog.get_hydrated_bytes(bundle.pack_id, asset.asset_id)
    total = len(full)
    chunk = streamer.stream_range(bundle.pack_id, asset.asset_id, f"bytes=0-{total - 1}")
    assert chunk.status_code == 206
    assert chunk.payload == full
    assert chunk.content_range == f"bytes 0-{total - 1}/{total}"
    tail = streamer.stream_range(bundle.pack_id, asset.asset_id, f"bytes={total - 10}-")
    assert tail.payload == full[-10:]
    open_ended = streamer.stream_range(bundle.pack_id, asset.asset_id, "bytes=0-")
    assert open_ended.end_byte == total - 1


def test_streamer_slice_hashes(catalog) -> None:
    streamer = ac.HttpRangeSliceStreamer(catalog)
    bundle = catalog.get_pack("core_appearance_essential_v1")
    asset = bundle.assets[0]
    chunk = streamer.stream_range(bundle.pack_id, asset.asset_id, "bytes=0-9")
    assert chunk.slice_sha256 == hashlib.sha256(chunk.payload).hexdigest()
    assert chunk.total_sha256 == asset.content_hash


@pytest.mark.parametrize(
    "bad",
    ["", "bytes=", "bytes=10-5", "rows=0-5", "bytes=-5-10", "bytes=999999999-", "bytes=0-1-2"],
)
def test_streamer_rejects_malformed(catalog, bad: str) -> None:
    streamer = ac.HttpRangeSliceStreamer(catalog)
    with pytest.raises(ac.RangeNotSatisfiableError):
        streamer.stream_range("core_appearance_essential_v1", "hair.bob.essential.001", bad)


def test_streamer_rejects_non_string_range(catalog) -> None:
    streamer = ac.HttpRangeSliceStreamer(catalog)
    with pytest.raises(ac.RangeNotSatisfiableError):
        streamer.stream_range("core_appearance_essential_v1", "hair.bob.essential.001", 123)  # type: ignore[arg-type]


def test_range_not_satisfiable_carries_total_size(catalog) -> None:
    streamer = ac.HttpRangeSliceStreamer(catalog)
    try:
        streamer.stream_range(
            "core_appearance_essential_v1", "hair.bob.essential.001", "bytes=999999-"
        )
    except ac.RangeNotSatisfiableError as exc:
        assert exc.total_size > 0
    else:  # pragma: no cover - defensive
        raise AssertionError("expected RangeNotSatisfiableError")


def test_end_beyond_total_is_clamped(catalog) -> None:
    streamer = ac.HttpRangeSliceStreamer(catalog)
    bundle = catalog.get_pack("core_appearance_essential_v1")
    asset = bundle.assets[0]
    total = len(catalog.get_hydrated_bytes(bundle.pack_id, asset.asset_id))
    chunk = streamer.stream_range(bundle.pack_id, asset.asset_id, f"bytes=0-{total + 5000}")
    assert chunk.end_byte == total - 1
