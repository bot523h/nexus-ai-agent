"""Wave 4 — PROMETHEUS Studio product bridge: specs, physics helpers, sealing & quarantine."""

from __future__ import annotations

import json
import os
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest

from nexus_ai_agent.creative.episode_causality_lab import (
    SCHEMA_VERSION,
    Character,
    Episode,
    Location,
    Prop,
    Scene,
    StoryDocument,
    TimeOfDay,
)
from nexus_ai_agent.creative.playground_marketplace import prometheus_studio_bridge as bridge_mod
from nexus_ai_agent.creative.playground_marketplace.prometheus_studio_bridge import (
    QUARANTINE_STATUS,
    VERIFIED_STATUS,
    BridgeError,
    CounterfactualInterventionSpec,
    PrometheusStudioProductBridge,
    adjoint_inverse_cinema_jacobian_norm,
    compute_spd_riemannian_distance,
    eyring_t60,
    sabine_t60,
    wasserstein1_1d,
)


def _story_document() -> StoryDocument:
    return StoryDocument(
        schema_version=SCHEMA_VERSION,
        characters=(Character(id="alice"), Character(id="bob")),
        props=(Prop(id="gun"),),
        locations=(Location(id="room"), Location(id="street")),
        episodes=(Episode(id="ep1", order_index=0),),
        scenes=(
            Scene(
                id="sc1",
                episode_id="ep1",
                location_id="room",
                order_index=0,
                time_of_day=TimeOfDay.DAY,
            ),
            Scene(
                id="sc2",
                episode_id="ep1",
                location_id="street",
                order_index=1,
                time_of_day=TimeOfDay.NIGHT,
            ),
        ),
        initial_facts=(),
        events=(),
        temporal_constraints=(),
        beats=(),
        shot_candidates=(),
    )


def _evaluate(bridge: PrometheusStudioProductBridge, **kwargs):
    base = bridge.create_base_universe()
    spec = CounterfactualInterventionSpec(
        intervention_id="U1",
        timestamp_q=Fraction(1, 2),
        key_light_azimuth_deg=120.0,
        rain_intensity=0.25,
        rain_particle_count=16,
    )
    params = {"side": 16, "frames": 2, "fps": 8}
    params.update(kwargs)
    return bridge.evaluate_counterfactuals(base.universe_id, (spec,), **params), base


# --- CounterfactualInterventionSpec validation --------------------------------------


def test_spec_minimal_valid() -> None:
    spec = CounterfactualInterventionSpec(intervention_id="U1", timestamp_q=Fraction(3, 2))
    assert spec.intervention_id == "U1"
    assert spec.timestamp_q == Fraction(3, 2)
    payload = spec.to_dict()
    assert payload["timestamp_q"] == "3/2"
    assert payload["rain_intensity"] == 0.0


def test_spec_int_timestamp_coerced() -> None:
    spec = CounterfactualInterventionSpec(intervention_id="U2", timestamp_q=2)  # type: ignore[arg-type]
    assert spec.timestamp_q == Fraction(2, 1)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"intervention_id": "U9", "timestamp_q": Fraction(1)},
        {"intervention_id": "U1", "timestamp_q": 1.5},
        {"intervention_id": "U1", "timestamp_q": True},
        {"intervention_id": "U1", "timestamp_q": "3/2"},
        {"intervention_id": "U1", "timestamp_q": Fraction(-1, 2)},
    ],
)
def test_spec_rejects_bad_interventions_and_time(kwargs) -> None:
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(**kwargs)


def test_spec_rejects_bad_squeeze() -> None:
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), anamorphic_squeeze=1.5
        )
    spec = CounterfactualInterventionSpec(
        intervention_id="U1", timestamp_q=Fraction(1), anamorphic_squeeze=2.0
    )
    assert spec.anamorphic_squeeze == 2.0


def test_spec_rejects_bad_fog_and_staging() -> None:
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), fog_anisotropy_g=1.0
        )
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), target_staging_proxemics_m=0.0
        )
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), inverse_target_t60_sec=-1.0
        )


def test_spec_rejects_bad_rain() -> None:
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), rain_intensity=1.5
        )
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), rain_particle_count=True
        )  # type: ignore[arg-type]
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), rain_particle_count=-1
        )


def test_spec_rejects_bad_cdl_vectors() -> None:
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), cdl_slope=(1.0, 1.0)
        )
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), cdl_offset=(0.0, float("nan"), 0.0)
        )
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), cdl_slope=(-1.0, 1.0, 1.0)
        )
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), cdl_power=(0.0, 1.0, 1.0)
        )


def test_spec_rejects_bad_saturation_and_obstacle() -> None:
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), cdl_saturation=float("inf")
        )
    with pytest.raises(BridgeError):
        CounterfactualInterventionSpec(
            intervention_id="U1", timestamp_q=Fraction(1), camera_obstacle_pos=(1.0, 2.0)
        )  # type: ignore[arg-type]


def test_spec_to_atlas_intervention_and_roundtrip() -> None:
    spec = CounterfactualInterventionSpec(
        intervention_id="U3",
        timestamp_q=Fraction(5, 4),
        key_light_azimuth_deg=90.0,
        rain_intensity=0.5,
    )
    atlas = spec.to_atlas_intervention()
    assert atlas.fork_time == pytest.approx(1.25)
    assert atlas.key_light_azimuth_deg == 90.0
    payload = spec.to_dict()
    assert payload["intervention_id"] == "U3"
    assert payload["timestamp_q"] == "5/4"


# --- physics helpers -----------------------------------------------------------------


def test_wasserstein_identical_is_zero() -> None:
    samples = np.linspace(0.0, 1.0, 64)
    assert wasserstein1_1d(samples, samples.copy()) == pytest.approx(0.0, abs=1e-12)


def test_wasserstein_shifted_distribution_is_positive() -> None:
    a = np.linspace(0.0, 1.0, 64)
    b = np.linspace(2.0, 3.0, 64)
    assert wasserstein1_1d(a, b) == pytest.approx(2.0, rel=1e-2)


def test_wasserstein_rejects_empty() -> None:
    with pytest.raises(BridgeError):
        wasserstein1_1d(np.array([]), np.array([1.0]))


def test_rt60_sabine_and_eyring_positive() -> None:
    sab = sabine_t60(100.0, 60.0, 0.4)
    eyr = eyring_t60(100.0, 60.0, 0.4)
    assert sab > 0.0 and eyr > 0.0
    assert sab == pytest.approx(0.161 * 100.0 / (60.0 * 0.4), rel=1e-6)
    # high absorption: the models must diverge (they assume different physics)
    sab_hi = sabine_t60(100.0, 60.0, 0.95)
    eyr_hi = eyring_t60(100.0, 60.0, 0.95)
    assert abs(sab_hi - eyr_hi) > 0.01


def test_spd_riemannian_distance_properties() -> None:
    rng = np.random.default_rng(7)
    a = rng.normal(size=(12, 3))
    b = rng.normal(size=(12, 3))
    d_aa = compute_spd_riemannian_distance(a, a.copy())
    d_ab = compute_spd_riemannian_distance(a, b)
    d_ba = compute_spd_riemannian_distance(b, a)
    assert d_aa == pytest.approx(0.0, abs=1e-6)
    assert d_ab > 0.0
    assert d_ab == pytest.approx(d_ba, rel=1e-6)


def test_spd_riemannian_distance_rejects_mismatched_shapes() -> None:
    with pytest.raises(BridgeError):
        compute_spd_riemannian_distance(np.zeros((4, 3)), np.zeros((4, 2)))


def test_adjoint_jacobian_norm() -> None:
    base = np.zeros((8, 3))
    pert = np.ones((8, 3))
    norm = adjoint_inverse_cinema_jacobian_norm(base, pert, delta=0.5)
    assert norm == pytest.approx(np.linalg.norm(np.full((8, 3), 2.0), ord="fro"))
    with pytest.raises(BridgeError):
        adjoint_inverse_cinema_jacobian_norm(base, pert, delta=0.0)
    with pytest.raises(BridgeError):
        adjoint_inverse_cinema_jacobian_norm(base, np.zeros((4, 3)), delta=1.0)


# --- bridge lifecycle & evaluation ---------------------------------------------------


def test_bridge_requires_signing_key(tmp_path) -> None:
    with pytest.raises(BridgeError):
        PrometheusStudioProductBridge(tmp_path / "o", signing_key="short")


def test_bridge_rejects_blank_project_id(tmp_path) -> None:
    with pytest.raises(BridgeError):
        PrometheusStudioProductBridge(tmp_path / "o", signing_key="k" * 32, project_id="  ")


def test_bridge_evaluate_seals_media_and_revision(tmp_path) -> None:
    with PrometheusStudioProductBridge(tmp_path / "out", signing_key="k" * 32) as bridge:
        report, base = _evaluate(bridge)
        assert Path(report.mp4_path).is_file()
        assert Path(report.wav_path).is_file()
        assert Path(report.png_path).is_file()
        assert Path(report.mp4_path).stat().st_size > 0
        assert report.passport.verifier_status == "PASS"
        assert report.port_hamiltonian_passive is True
        assert report.episode_causality_status == "NOT_RUN"
        assert len(report.receipts) == 1
        receipt = report.receipts[0]
        assert receipt.both_passive is True
        assert receipt.visual_divergence_nonzero is True
        assert receipt.wasserstein1 >= 0.0
        revision = bridge.get_revision(report.revision_id)
        assert revision is not None
        assert revision["passport_sha256"]
        assert revision["mp4_sha256"]
        listing = bridge.list_revisions("playground-project")
        assert any(r["revision_id"] == report.revision_id for r in listing)
        payload = report.to_dict()
        json.dumps(payload)  # fully JSON-serialisable
        wav_bytes = Path(report.wav_path).read_bytes()
        assert wav_bytes[:4] == b"RIFF"


def test_bridge_evaluate_with_story_document_runs_causality(tmp_path) -> None:
    with PrometheusStudioProductBridge(tmp_path / "out", signing_key="k" * 32) as bridge:
        base = bridge.create_base_universe()
        spec = CounterfactualInterventionSpec(
            intervention_id="U2", timestamp_q=Fraction(1, 4), rain_intensity=0.4
        )
        report = bridge.evaluate_counterfactuals(
            base.universe_id,
            (spec,),
            side=16,
            frames=2,
            fps=8,
            story_document=_story_document(),
        )
        assert report.episode_causality_status not in ("", "NOT_RUN")


def test_bridge_check_episode_causality_returns_status(tmp_path) -> None:
    with PrometheusStudioProductBridge(tmp_path / "out", signing_key="k" * 32) as bridge:
        result = bridge.check_episode_causality(_story_document())
        assert "status" in result


@pytest.mark.parametrize(
    "kwargs",
    [
        {"side": 15},
        {"side": 16, "frames": 0},
        {"side": 16, "fps": 0},
        {"side": True},
    ],
)
def test_bridge_evaluate_bounds(tmp_path, kwargs) -> None:
    with PrometheusStudioProductBridge(tmp_path / "out", signing_key="k" * 32) as bridge:
        base = bridge.create_base_universe()
        spec = CounterfactualInterventionSpec(intervention_id="U1", timestamp_q=Fraction(1))
        with pytest.raises(BridgeError):
            bridge.evaluate_counterfactuals(base.universe_id, (spec,), **kwargs)


def test_bridge_evaluate_rejects_empty_and_duplicate_specs(tmp_path) -> None:
    with PrometheusStudioProductBridge(tmp_path / "out", signing_key="k" * 32) as bridge:
        base = bridge.create_base_universe()
        spec = CounterfactualInterventionSpec(intervention_id="U1", timestamp_q=Fraction(1))
        with pytest.raises(BridgeError):
            bridge.evaluate_counterfactuals(base.universe_id, (), side=16, frames=1)
        with pytest.raises(BridgeError):
            bridge.evaluate_counterfactuals(base.universe_id, (spec, spec), side=16, frames=1)


def test_bridge_evaluate_unknown_universe_raises(tmp_path) -> None:
    with PrometheusStudioProductBridge(tmp_path / "out", signing_key="k" * 32) as bridge:
        spec = CounterfactualInterventionSpec(intervention_id="U1", timestamp_q=Fraction(1))
        from nexus_ai_agent.creative.atlas.prometheus_studio_playground import PlaygroundError

        with pytest.raises(PlaygroundError):
            bridge.evaluate_counterfactuals("no-such-universe", (spec,), side=16, frames=1)


def test_bridge_quarantine_on_tamper(tmp_path) -> None:
    with PrometheusStudioProductBridge(tmp_path / "out", signing_key="k" * 32) as bridge:
        report, _ = _evaluate(bridge)
        status = bridge.verify_and_quarantine_on_tamper(
            report.passport.passport_path, report.mp4_path
        )
        assert status == VERIFIED_STATUS
        # now corrupt and re-verify
        mp4 = Path(report.mp4_path)
        with mp4.open("ab") as handle:
            handle.write(b"\x00")
        status = bridge.verify_and_quarantine_on_tamper(
            report.passport.passport_path, report.mp4_path
        )
        assert status == QUARANTINE_STATUS
        assert not mp4.exists()
        assert not Path(report.passport.passport_path).exists()


def test_bridge_quarantine_missing_files_returns_tamper(tmp_path) -> None:
    with PrometheusStudioProductBridge(tmp_path / "out", signing_key="k" * 32) as bridge:
        status = bridge.verify_and_quarantine_on_tamper(
            tmp_path / "nope" / "passport.json", tmp_path / "nope" / "movie.mp4"
        )
        assert status == QUARANTINE_STATUS


def test_bridge_get_revision_unknown_returns_none(tmp_path) -> None:
    with PrometheusStudioProductBridge(tmp_path / "out", signing_key="k" * 32) as bridge:
        assert bridge.get_revision("nope") is None
        assert bridge.list_revisions("empty-project") == ()


def test_secure_write_bytes_refuses_symlink_parent_file(tmp_path) -> None:
    target = tmp_path / "target.bin"
    real = tmp_path / "real.bin"
    real.write_bytes(b"old")
    os.symlink(real, target)
    with pytest.raises(OSError):
        bridge_mod._secure_write_bytes(target, b"new-bytes")
    # the real file must be untouched through the symlink
    assert real.read_bytes() == b"old"
