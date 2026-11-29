"""Wave 3 — fail-closed AppearanceAssetResolver & MORPHEUS appearance synthesizer tests."""

from __future__ import annotations

import dataclasses
import time
from pathlib import Path

import numpy as np
import pytest

from nexus_ai_agent.creative.playground_marketplace import appearance_catalog as ac
from nexus_ai_agent.creative.playground_marketplace import appearance_resolver as ar
from nexus_ai_agent.creative.playground_marketplace.appearance_resolver import (
    AppearanceAssetResolver,
    AppearanceCreativeIntent,
    AppearanceResolutionError,
    AppearanceSynthesisError,
    MorpheusPortraitAppearanceSynthesizer,
    SignedDeviceAssetHandoffToken,
    evaluate_kubelka_munk_layer,
)
from nexus_ai_agent.creative.playground_marketplace.device_pwa_installer import (
    DevicePwaPackInstaller,
)
from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
    CANONICAL_PACK_IDS,
)

EXPECTED_REFS = (
    "skin.pore.essential.001",
    "hair.bob.essential.001",
    "lut.anamorphic.essential.001",
    "grime.scar.cinematic.001",
    "wardrobe.silk.iridescent.001",
)


@pytest.fixture(scope="module")
def catalog() -> ac.AppearanceMarketplaceCatalog:
    return ac.build_default_marketplace_catalog()


@pytest.fixture()
def device(tmp_path: Path, catalog):
    installer = DevicePwaPackInstaller(
        device_root=tmp_path / "device",
        catalog=catalog,
        quota_limit_bytes=64 * 1024 * 1024,
    )
    yield installer
    installer.close()


def install_all(device) -> None:
    for pack_id in CANONICAL_PACK_IDS:
        device.download_pack_chunked(pack_id, chunk_size_bytes=8192)


def make_intent(**overrides) -> AppearanceCreativeIntent:
    fields = {
        "intent_id": "intent-1",
        "project_id": "project-1",
        "base_revision_id": "rev-0001",
        "target_rig": "morpheus.human.v2",
        "preferred_asset_ids": EXPECTED_REFS[:3],  # all in core pack
        "residency_mode": "SERVER_CAS",
    }
    fields.update(overrides)
    return AppearanceCreativeIntent(**fields)


# --- intent validation -------------------------------------------------------------


@pytest.mark.parametrize(
    "field,value",
    [
        ("intent_id", ""),
        ("intent_id", "bad/id"),
        ("project_id", ".."),
        ("base_revision_id", "x\x00y"),
        ("target_rig", "  "),
    ],
)
def test_intent_rejects_unclean_tokens(field, value) -> None:
    with pytest.raises(AppearanceResolutionError):
        make_intent(**{field: value})


def test_intent_rejects_bad_residency_mode() -> None:
    with pytest.raises(AppearanceResolutionError):
        make_intent(residency_mode="DEVICE_CAS")


def test_intent_rejects_non_enum_categories() -> None:
    with pytest.raises(AppearanceResolutionError):
        make_intent(requested_categories=("hair",))


def test_intent_rejects_bad_preferred_asset_id_format() -> None:
    with pytest.raises(AppearanceResolutionError):
        make_intent(preferred_asset_ids=("INVALID ASSET ID!",))


def test_intent_to_dict_roundtrip() -> None:
    intent = make_intent()
    payload = intent.to_dict()
    assert payload["intent_id"] == "intent-1"
    assert payload["residency_mode"] == "SERVER_CAS"


# --- pre-install fail-closed ------------------------------------------------------


def test_resolve_blocked_when_pack_not_installed(device) -> None:
    resolver = AppearanceAssetResolver(device)
    result = resolver.resolve(make_intent())
    assert result.status == "BLOCKED_PACK_NOT_INSTALLED"
    assert set(result.missing_pack_ids) == {"core_appearance_essential_v1"}


def test_resolve_unknown_preferred_asset_blocks(device, catalog) -> None:
    install_all(device)
    resolver = AppearanceAssetResolver(device)
    result = resolver.resolve(make_intent(preferred_asset_ids=("no.such.asset.001",)))
    assert result.status == "BLOCKED_NO_MATCHING_ASSETS"


def test_resolve_no_matches_blocks(device) -> None:
    install_all(device)
    resolver = AppearanceAssetResolver(device)
    intent = make_intent(preferred_asset_ids=(), requested_categories=(), requested_subcategories=())
    result = resolver.resolve(intent)
    assert result.status == "BLOCKED_NO_MATCHING_ASSETS"


def test_resolve_rig_incompatible_blocks(device) -> None:
    install_all(device)
    resolver = AppearanceAssetResolver(device)
    result = resolver.resolve(make_intent(target_rig="incompatible.rig.v9"))
    assert result.status == "BLOCKED_RIG_INCOMPATIBLE"


def test_resolve_license_inactive_blocks(device) -> None:
    install_all(device)
    resolver = AppearanceAssetResolver(device, allowed_licenses=frozenset(set()))
    result = resolver.resolve(make_intent())
    assert result.status == "BLOCKED_LICENSE_INACTIVE"


def test_resolve_cas_corruption_blocks(device, catalog) -> None:
    install_all(device)
    core = catalog.get_pack("core_appearance_essential_v1")
    asset = core.assets[0]
    blob = device.cas_dir / asset.content_hash
    blob.write_bytes(blob.read_bytes() + b"tamper")
    resolver = AppearanceAssetResolver(device)
    result = resolver.resolve(make_intent(preferred_asset_ids=(asset.asset_id,)))
    assert result.status == "BLOCKED_ASSET_INTEGRITY_FAILURE"


# --- happy path + leases -----------------------------------------------------------


def test_resolve_succeeds_after_install(device) -> None:
    install_all(device)
    resolver = AppearanceAssetResolver(device)
    intent = make_intent(
        preferred_asset_ids=EXPECTED_REFS,
        requested_subcategories=(ac.AppearanceSubcategory.STRAIGHT_BOB,),
    )
    result = resolver.resolve(intent)
    assert result.status == "RESOLVED", result.detail
    resolved_ids = {ref.asset_id for ref in result.resolved_refs}
    assert set(EXPECTED_REFS) <= resolved_ids
    assert all(device.has_active_lease(ref.pack_id, ref.version) for ref in result.resolved_refs)
    # Every ref carries a verifiable Merkle proof.
    from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
        verify_merkle_inclusion_proof,
    )

    for ref in result.resolved_refs:
        assert verify_merkle_inclusion_proof(
            ref.asset_id, ref.content_hash, ref.merkle_root, ref.merkle_proof
        )


def test_resolve_preferred_asset_unknown_subcategory_passthrough(device) -> None:
    install_all(device)
    resolver = AppearanceAssetResolver(device)
    intent = make_intent(
        preferred_asset_ids=(),
        requested_subcategories=(ac.AppearanceSubcategory.BEARD_FULL_GROOM,),
    )
    result = resolver.resolve(intent)
    assert result.status == "RESOLVED"
    assert any(ref.asset_id == "facial.beard.groom.001" for ref in result.resolved_refs)


def test_resolve_requested_category(device) -> None:
    install_all(device)
    resolver = AppearanceAssetResolver(device)
    intent = make_intent(
        preferred_asset_ids=(),
        requested_categories=(ac.AppearanceCategory.WARDROBE,),
    )
    result = resolver.resolve(intent)
    assert result.status == "RESOLVED"
    assert any(ref.render_profile is ac.RenderProfileKind.AIRY_CHARLIE_WARDROBE_BRDF for ref in result.resolved_refs)


# --- handoff token gate -------------------------------------------------------------


def test_signed_upload_handoff_requires_token(device, catalog) -> None:
    install_all(device)
    resolver = AppearanceAssetResolver(device)
    intent = make_intent(residency_mode="SIGNED_UPLOAD_HANDOFF")
    blocked = resolver.resolve(intent)
    assert blocked.status == "BLOCKED_HANDOFF_TOKEN_REQUIRED"
    core = catalog.get_pack("core_appearance_essential_v1")
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="tok-1",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[a.content_hash for a in core.assets],
        key_ring=catalog.key_ring,
        expires_at_epoch_s=int(time.time()) + 600,
    )
    resolved = resolver.resolve(intent, handoff_token=token)
    assert resolved.status == "RESOLVED", resolved.detail


def test_handoff_token_expired_rejected(device, catalog) -> None:
    install_all(device)
    resolver = AppearanceAssetResolver(device)
    intent = make_intent(residency_mode="SIGNED_UPLOAD_HANDOFF")
    core = catalog.get_pack("core_appearance_essential_v1")
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="tok-2",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[a.content_hash for a in core.assets],
        key_ring=catalog.key_ring,
        expires_at_epoch_s=int(time.time()) - 10,
    )
    result = resolver.resolve(intent, handoff_token=token)
    assert result.status == "BLOCKED_HANDOFF_TOKEN_REQUIRED"


def test_handoff_token_wrong_project_rejected(device, catalog) -> None:
    install_all(device)
    resolver = AppearanceAssetResolver(device)
    intent = make_intent(residency_mode="SIGNED_UPLOAD_HANDOFF")
    core = catalog.get_pack("core_appearance_essential_v1")
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="tok-3",
        project_id="someone-else",
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[a.content_hash for a in core.assets],
        key_ring=catalog.key_ring,
        expires_at_epoch_s=int(time.time()) + 600,
    )
    result = resolver.resolve(intent, handoff_token=token)
    assert result.status == "BLOCKED_HANDOFF_TOKEN_REQUIRED"


def test_handoff_token_authorizes_subset_only(device, catalog) -> None:
    install_all(device)
    resolver = AppearanceAssetResolver(device)
    intent = make_intent(
        residency_mode="SIGNED_UPLOAD_HANDOFF",
        preferred_asset_ids=EXPECTED_REFS,
    )
    # Token authorizes only the LUT asset, not everything the resolver picked.
    lut = next(a for a in catalog.get_pack("core_appearance_essential_v1").assets if a.asset_id == "lut.anamorphic.essential.001")
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="tok-4",
        project_id=intent.project_id,
        base_revision_id=intent.base_revision_id,
        authorized_hashes=[lut.content_hash],
        key_ring=catalog.key_ring,
        expires_at_epoch_s=int(time.time()) + 600,
    )
    result = resolver.resolve(intent, handoff_token=token)
    assert result.status == "BLOCKED_HANDOFF_TOKEN_REQUIRED"


def test_token_issue_verifies_and_serialises(catalog) -> None:
    core = catalog.get_pack("core_appearance_essential_v1")
    now = int(time.time())
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="tok-5",
        project_id="p",
        base_revision_id="r",
        authorized_hashes=[a.content_hash for a in core.assets],
        key_ring=catalog.key_ring,
        expires_at_epoch_s=now + 300,
    )
    assert token.verify(
        catalog.key_ring,
        project_id="p",
        base_revision_id="r",
        required_hashes=[core.assets[0].content_hash],
        now_epoch_s=now,
    )
    assert not token.verify(
        catalog.key_ring,
        project_id="q",
        base_revision_id="r",
        required_hashes=[core.assets[0].content_hash],
        now_epoch_s=now,
    )
    # Signature is over the JCS payload and stable across hash orderings.
    same = SignedDeviceAssetHandoffToken.issue(
        token_id="tok-5",
        project_id="p",
        base_revision_id="r",
        authorized_hashes=[a.content_hash for a in reversed(core.assets)],
        key_ring=catalog.key_ring,
        expires_at_epoch_s=now + 300,
    )
    assert same.hmac_signature == token.hmac_signature


def test_token_verify_rejects_foreign_key(catalog) -> None:
    from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing

    core = catalog.get_pack("core_appearance_essential_v1")
    now = int(time.time())
    token = SignedDeviceAssetHandoffToken.issue(
        token_id="tok-6",
        project_id="p",
        base_revision_id="r",
        authorized_hashes=[core.assets[0].content_hash],
        key_ring=catalog.key_ring,
        expires_at_epoch_s=now + 300,
    )
    foreign = StaticKeyRing({"other": b"y" * 32}, active_key_id="other")
    assert not token.verify(
        foreign,
        project_id="p",
        base_revision_id="r",
        required_hashes=[core.assets[0].content_hash],
        now_epoch_s=now,
    )


# --- Kubelka-Munk exact law ---------------------------------------------------------


def test_kubelka_munk_layer_bounded_and_physical() -> None:
    base = np.full((4, 4, 3), 0.6)
    k = np.array([0.2, 0.3, 0.4])
    s = np.array([1.0, 1.0, 1.0])
    r_km, t_km, composite = evaluate_kubelka_munk_layer(base, k, s, thickness_d=0.5)
    assert r_km.shape == (3,)
    assert np.all(r_km >= 0.0) and np.all(r_km < 1.0)
    assert np.all(t_km >= 0.0) and np.all(t_km < 1.0)
    assert np.all(composite <= 1.0) and np.all(composite >= 0.0)
    # zero thickness ⇒ R->0
    r0, t0, _ = evaluate_kubelka_munk_layer(base, k, s, thickness_d=0.0)
    assert np.all(r0 < r_km + 1e-6)


# --- synthesizer --------------------------------------------------------------------


def _frame() -> np.ndarray:
    h, w = 24, 24
    yy, xx = np.meshgrid(
        np.linspace(0.1, 0.9, h), np.linspace(0.1, 0.9, w), indexing="ij"
    )
    return np.stack([yy, xx, (yy + xx) / 2.0], axis=-1).astype(np.float64)


def _masks():
    frame = _frame()
    face = np.zeros((24, 24))
    face[6:18, 6:18] = 1.0
    hair = np.zeros((24, 24))
    hair[0:6, 4:20] = 1.0
    return frame, face, hair


def _resolved_refs(device, catalog):
    install_all(device)
    resolver = AppearanceAssetResolver(device)
    result = resolver.resolve(make_intent(preferred_asset_ids=EXPECTED_REFS))
    assert result.status == "RESOLVED", result.detail
    return result.resolved_refs


def test_synthesizer_end_to_end_roundtrip(device, catalog) -> None:
    refs = _resolved_refs(device, catalog)
    frame, face, hair = _masks()
    synth = MorpheusPortraitAppearanceSynthesizer(device)
    out = synth.synthesize(frame, face, hair, refs)
    assert out.synthesized_frame_rgb.shape == frame.shape
    assert out.km_energy_bounded is True
    assert out.airy_reflectance_bounded is True
    assert np.isfinite(out.psnr_vs_base_db)
    assert np.all(out.synthesized_frame_rgb >= 0.0)
    assert np.all(out.synthesized_frame_rgb <= 1.0)
    assert {r.asset_id for r in out.consumed_assets} == set(EXPECTED_REFS)


def test_synthesizer_rejects_bad_light_dir(device, catalog) -> None:
    refs = _resolved_refs(device, catalog)
    frame, face, hair = _masks()
    synth = MorpheusPortraitAppearanceSynthesizer(device)
    with pytest.raises(AppearanceSynthesisError):
        synth.synthesize(frame, face, hair, refs, light_dir=(0.0, 0.0, 0.0))


@pytest.mark.parametrize(
    "mutate",
    [
        lambda f, fa, ha: (f.astype(np.float32), fa, ha),
        lambda f, fa, ha: (np.clip(f * 2.0, 0, 2.0), fa, ha),
        lambda f, fa, ha: (f, fa[:12], ha),
        lambda f, fa, ha: (f, fa, ha + 2.0),
    ],
)
def test_synthesizer_rejects_bad_inputs(device, catalog, mutate) -> None:
    refs = _resolved_refs(device, catalog)
    frame, face, hair = _masks()
    frame2, face2, hair2 = mutate(frame.copy(), face.copy(), hair.copy())
    synth = MorpheusPortraitAppearanceSynthesizer(device)
    with pytest.raises(AppearanceSynthesisError):
        synth.synthesize(frame2, face2, hair2, refs)


def test_synthesizer_rejects_invalid_wardrobe_mask(device, catalog) -> None:
    refs = _resolved_refs(device, catalog)
    frame, face, hair = _masks()
    synth = MorpheusPortraitAppearanceSynthesizer(device)
    bad_wardrobe = np.full((12, 12), 0.5)
    with pytest.raises(AppearanceSynthesisError):
        synth.synthesize(frame, face, hair, refs, wardrobe_mask=bad_wardrobe)


def test_synthesizer_refuses_without_lease(device, catalog) -> None:
    refs = _resolved_refs(device, catalog)
    frame, face, hair = _masks()
    with device._immediate_tx() as conn:
        conn.execute("DELETE FROM device_render_leases")
    synth = MorpheusPortraitAppearanceSynthesizer(device)
    with pytest.raises(AppearanceSynthesisError):
        synth.synthesize(frame, face, hair, refs)


def test_synthesizer_refuses_tampered_merkle_proof(device, catalog) -> None:
    refs = _resolved_refs(device, catalog)
    frame, face, hair = _masks()
    tampered = tuple(dataclasses.replace(refs[0], merkle_proof=()) for _ in refs[:1]) + tuple(refs[1:])
    synth = MorpheusPortraitAppearanceSynthesizer(device)
    with pytest.raises(AppearanceSynthesisError):
        synth.synthesize(frame, face, hair, tampered)


def test_synthesizer_refuses_wrong_version_ref(device, catalog) -> None:
    refs = _resolved_refs(device, catalog)
    frame, face, hair = _masks()
    tampered = (dataclasses.replace(refs[0], version="9.9.9"), *refs[1:])
    synth = MorpheusPortraitAppearanceSynthesizer(device)
    with pytest.raises(AppearanceSynthesisError):
        synth.synthesize(frame, face, hair, tampered)
