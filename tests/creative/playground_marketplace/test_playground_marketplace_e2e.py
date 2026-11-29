"""Wave 6 — end-to-end: catalog → install → resolve → MORPHEUS synthesis → sealing.

This is the executable L4 (SURFACE_PROVEN) chain for the PUBG-style appearance
marketplace: every step goes through the *public* package surface, exactly
what the studio app does, and the run is hermetic (tmp_path only).
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from nexus_ai_agent.creative.playground_marketplace import (
    AppearanceAssetResolver,
    AppearanceCreativeIntent,
    DevicePwaPackInstaller,
    MorpheusPortraitAppearanceSynthesizer,
    PrometheusStudioProductBridge,
    SignedDeviceAssetHandoffToken,
    build_default_marketplace_catalog,
    verify_playground_marketplace_l4,
)
from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import CANONICAL_PACK_IDS
from fractions import Fraction

from nexus_ai_agent.creative.playground_marketplace import CounterfactualInterventionSpec


def test_full_marketplace_chain_end_to_end(tmp_path) -> None:
    catalog = build_default_marketplace_catalog()

    # 1. Catalog: 6 canonical signed packs / 19 assets.
    packs = catalog.list_packs()
    assert len(packs) == 6
    assert sum(len(p.assets) for p in packs) == 19
    for bundle in packs:
        bundle.verify_signatures(catalog.key_ring)

    device_root = tmp_path / "device"
    output_root = tmp_path / "output"

    # 2. Device: chunked install of every pack via HTTP 206 range slices.
    with DevicePwaPackInstaller(
        device_root=device_root, catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    ) as installer:
        for pack_id in CANONICAL_PACK_IDS:
            report = installer.download_pack_chunked(pack_id, chunk_size_bytes=2048)
            assert report.state.value == "ACTIVE"
        assert len(installer.list_active_packs()) == 6

        # 3. Resolve AI creative intent against ACTIVE verified packs.
        resolver = AppearanceAssetResolver(installer)
        intent = AppearanceCreativeIntent(
            intent_id="e2e-intent",
            project_id="e2e-project",
            base_revision_id="rev-e2e-0001",
            target_rig="morpheus.human.v2",
            preferred_asset_ids=(
                "skin.pore.essential.001",
                "hair.bob.essential.001",
                "lut.anamorphic.essential.001",
                "wardrobe.silk.iridescent.001",
                "grime.scar.cinematic.001",
            ),
            residency_mode="SIGNED_UPLOAD_HANDOFF",
        )
        # without a handoff token the SERVER render is refused
        assert resolver.resolve(intent).status == "BLOCKED_HANDOFF_TOKEN_REQUIRED"
        token = SignedDeviceAssetHandoffToken.issue(
            token_id="e2e-token",
            project_id=intent.project_id,
            base_revision_id=intent.base_revision_id,
            authorized_hashes=[a.content_hash for p in packs for a in p.assets],
            key_ring=catalog.key_ring,
            expires_at_epoch_s=2**31 - 1,
        )
        resolved = resolver.resolve(intent, handoff_token=token)
        assert resolved.status == "RESOLVED", resolved.detail

        # 4. MORPHEUS/Portrait multi-physics synthesis over the resolved refs.
        rng = np.random.default_rng(11)
        h, w = 24, 24
        frame = rng.uniform(0.1, 0.9, size=(h, w, 3)).astype(np.float64)
        face = np.zeros((h, w))
        face[6:18, 6:18] = 1.0
        hair = np.zeros((h, w))
        hair[0:6, 4:20] = 1.0
        synth = MorpheusPortraitAppearanceSynthesizer(installer)
        out = synth.synthesize(frame, face, hair, resolved.resolved_refs)
        assert out.km_energy_bounded is True
        assert out.airy_reflectance_bounded is True
        assert np.all(out.synthesized_frame_rgb >= 0.0)
        assert np.all(out.synthesized_frame_rgb <= 1.0)

    # 5. PROMETHEUS bridge: U0 + counterfactual branch into sealed studio media.
    with PrometheusStudioProductBridge(
        output_root, signing_key="e2e-signing-key-0123456789abcdef", project_id="e2e-project"
    ) as bridge:
        base = bridge.create_base_universe()
        spec = CounterfactualInterventionSpec(
            intervention_id="U1",
            timestamp_q=Fraction(1, 2),
            key_light_azimuth_deg=120.0,
            rain_intensity=0.3,
            rain_particle_count=16,
        )
        report = bridge.evaluate_counterfactuals(
            base.universe_id, (spec,), side=16, frames=2, fps=8
        )
        assert report.passport.verifier_status == "PASS"
        assert Path(report.mp4_path).is_file()
        assert bridge.get_revision(report.revision_id) is not None
        status = bridge.verify_and_quarantine_on_tamper(
            report.passport.passport_path, report.mp4_path
        )
        assert status == "VERIFIED"

    # 6. Executable L4 verifier passes on a fresh scratch workspace.
    l4 = verify_playground_marketplace_l4(
        workspace=tmp_path / "l4-proof", signing_key="e2e-signing-key-0123456789abcdef"
    )
    failures = [c.to_dict() for c in l4.claims if c.status != "PASS"]
    assert l4.passed, failures

    # 7. The L4 report is JSON-serialisable evidence.
    json.dumps(l4.to_dict())
