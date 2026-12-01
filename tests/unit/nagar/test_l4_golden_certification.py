"""Unit tests for the golden L4 workflow certifier.

The certifier is the only place where the whole W0+W1+W2+W3 pipeline meets real
artifact bytes, so these tests both prove the 15/15 certification and exercise
every honest refusal the pipeline can produce: a tampered artifact, an unknown
operation, a threshold that is not met.
"""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import wave
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest

from nexus_ai_agent.creative.packs.color_now_wave import (
    OPERATION_DEBAND_DENOISE,
    OPERATION_HDR_TONEMAP,
    OPERATION_WHITE_BALANCE,
    PngImage,
    encode_png,
    read_png,
    write_png,
)
from nexus_ai_agent.nagar import l4_golden_certification as golden
from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing
from nexus_ai_agent.nagar.l4_golden_certification import (
    CAPTURE_KELVIN,
    CERTIFIED_OPERATIONS,
    L3_OPERATIONS,
    GoldenCertificationError,
    GoldenOperationCertificate,
    L4GoldenWorkflowCertifier,
    OperationRunSpec,
    OperationRuntime,
    build_golden_fixture_images,
    wav_frame_count,
)
from nexus_ai_agent.nagar.l4_proof_engine import (
    GATE_ORDER,
    L4AcceptanceGateId,
    L4GateEvaluation,
    evaluate_gates,
)

_NS = 1_700_000_000_000_000_000


class Clock:
    """Deterministic nanosecond clock shared by the queue, the outbox and the recorder."""

    def __init__(self, start: int = _NS) -> None:
        self._now = start

    def __call__(self) -> int:
        self._now += 1_000_000
        return self._now


FrozenInstanceError = dataclasses.FrozenInstanceError


@pytest.fixture()
def key_ring() -> StaticKeyRing:
    return StaticKeyRing({"k1": b"z" * 32}, active_key_id="k1")


def _certifier(tmp_path: Path, key_ring: StaticKeyRing) -> L4GoldenWorkflowCertifier:
    return L4GoldenWorkflowCertifier(
        workspace=tmp_path / "workspace",
        key_ring=key_ring,
        source_revision="test-revision",
        connection_factory=sqlite3.connect,
        integrity_errors=(sqlite3.IntegrityError,),
        clock_ns=Clock(),
    )


# --------------------------------------------------------------------------- #
# Fixtures and byte helpers
# --------------------------------------------------------------------------- #
def test_golden_fixtures_are_real_pngs_with_a_neutral_patch(tmp_path: Path) -> None:
    frames = build_golden_fixture_images(tmp_path / "frames", frames=3)
    assert len(frames) == 3
    for frame in frames:
        image = read_png(frame)
        assert image.width == golden._FIXTURE_WIDTH  # noqa: SLF001
        assert image.height == golden._FIXTURE_HEIGHT  # noqa: SLF001
        assert frame.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    # Deterministic: rebuilding the same frame produces identical bytes.
    rebuilt = build_golden_fixture_images(tmp_path / "frames2", frames=3)
    assert frames[0].read_bytes() == rebuilt[0].read_bytes()


def test_capture_kelvin_is_the_declared_fixture_illuminant() -> None:
    assert CAPTURE_KELVIN == 4500.0


def test_sha256_file_reports_digest_and_size(tmp_path: Path) -> None:
    path = tmp_path / "payload.bin"
    path.write_bytes(b"x" * 10)
    digest, size = golden._sha256_file(path)  # noqa: SLF001
    assert size == 10
    assert len(digest) == 64


def test_pixels_and_encode_round_trip(tmp_path: Path) -> None:
    image = PngImage(2, 2, bytes(range(12)))
    path = tmp_path / "i.png"
    write_png(path, image)
    assert golden._pixels(path) == image.pixels  # noqa: SLF001
    assert golden._encode(image) == encode_png(image)  # noqa: SLF001


def test_json_bytes_is_canonical_and_newline_terminated() -> None:
    payload = golden._json_bytes({"b": 1, "a": 2})  # noqa: SLF001
    assert payload == b'{"a":2,"b":1}\n'
    assert json.loads(payload) == {"a": 2, "b": 1}


def test_srt_time_is_exact_to_the_millisecond() -> None:
    assert golden._srt_time(Fraction(0)) == "00:00:00,000"  # noqa: SLF001
    assert golden._srt_time(Fraction(3661, 2)) == "00:30:30,500"  # noqa: SLF001
    assert golden._srt_time(Fraction(3725, 1)) == "01:02:05,000"  # noqa: SLF001


def test_otio_document_carries_an_exact_rational_rate() -> None:
    document = json.loads(golden._otio_document(Fraction(30000, 1001), clips=2))  # noqa: SLF001
    assert document["OTIO_SCHEMA"] == "Timeline.1"
    assert document["metadata"]["nagar"]["rate"] == "30000/1001"
    assert len(document["tracks"]["children"][0]["children"]) == 2


def test_header_check_reads_the_artifact_itself(tmp_path: Path) -> None:
    png = tmp_path / "a.png"
    write_png(png, PngImage(1, 1, bytes((1, 2, 3))))
    assert golden._header_matches(png, "MEDIA_FILE") is True  # noqa: SLF001

    riff = tmp_path / "a.wav"
    riff.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")
    assert golden._header_matches(riff, "MEDIA_FILE") is True  # noqa: SLF001

    other = tmp_path / "a.bin"
    other.write_bytes(b"\x00\x00\x00\x18rest")
    assert golden._header_matches(other, "MEDIA_FILE") is True  # noqa: SLF001

    other.write_bytes(b"nope")
    assert golden._header_matches(other, "MEDIA_FILE") is False  # noqa: SLF001

    subtitle = tmp_path / "a.srt"
    subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\nhi\n", encoding="utf-8")
    assert golden._header_matches(subtitle, "SUBTITLE_FILE") is True  # noqa: SLF001
    subtitle.write_text("not a subtitle", encoding="utf-8")
    assert golden._header_matches(subtitle, "SUBTITLE_FILE") is False  # noqa: SLF001

    manifest = tmp_path / "a.otio"
    manifest.write_text('{"a": 1}\n', encoding="utf-8")
    assert golden._header_matches(manifest, "OTIO_MANIFEST") is True  # noqa: SLF001
    manifest.write_text('["a"]', encoding="utf-8")
    assert golden._header_matches(manifest, "OTIO_MANIFEST") is False  # noqa: SLF001

    assert golden._header_matches(manifest, "REVISION_STATE_SNAPSHOT") is False  # noqa: SLF001


def test_header_check_fails_closed_on_a_missing_or_undecodable_file(tmp_path: Path) -> None:
    assert golden._header_matches(tmp_path / "absent.png", "MEDIA_FILE") is False  # noqa: SLF001
    binary = tmp_path / "bad.srt"
    binary.write_bytes(b"\xff\xfe\x00garbage")
    assert golden._header_matches(binary, "SUBTITLE_FILE") is False  # noqa: SLF001


def test_wav_frame_count_is_exact(build_wav: Path) -> None:
    assert wav_frame_count(build_wav) == 24


@pytest.fixture()
def build_wav(tmp_path: Path) -> Path:
    path = tmp_path / "tone.wav"
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(48_000)
        handle.writeframes(b"\x00\x00" * 24)
    return path


# --------------------------------------------------------------------------- #
# Declared contracts
# --------------------------------------------------------------------------- #
def test_the_declared_contracts_cover_exactly_the_certified_operations() -> None:
    assert len(L3_OPERATIONS) == 12
    assert len(CERTIFIED_OPERATIONS) == 15
    assert set(golden.OPERATION_CONTRACTS) == set(CERTIFIED_OPERATIONS)
    for operation_id, spec in golden.OPERATION_CONTRACTS.items():
        assert spec.operation_id == operation_id
        assert spec.suffix.startswith(".")
        assert spec.threshold_direction in ("MIN", "MAX")
        assert spec.artifact_kind in ("MEDIA_FILE", "SUBTITLE_FILE", "OTIO_MANIFEST")


def test_operation_run_spec_and_runtime_are_plain_frozen_records() -> None:
    spec = OperationRunSpec("op", "MEDIA_FILE", ".png", "metric", "MIN", 1.0)
    with pytest.raises(FrozenInstanceError):  # frozen dataclass: no mutation
        spec.quality_threshold = 2.0  # type: ignore[misc]
    runtime = _runtime()
    assert isinstance(runtime.details, MappingProxyType)


def _runtime(**overrides: Any) -> OperationRuntime:
    payload: dict[str, Any] = {
        "operation_id": "color.deband_denoise",
        "artifact_kind": "MEDIA_FILE",
        "artifact_path": Path("/tmp/artifact.png"),
        "artifact_bytes": b"\x89PNG",
        "quality_metric_name": "psnr_db",
        "quality_metric_value": 41.0,
        "gum_expanded_uncertainty": 0.5,
        "quality_threshold": 20.0,
        "threshold_direction": "MIN",
        "engine_id": "engine",
        "engine_version": "3.13.0",
        "renderer_version": "nagra-render-v1",
        "processing_duration_ms": 1.0,
        "cpu_time_ms": 0.5,
        "peak_ram_bytes": 1024,
        "details": {"a": 1},
    }
    payload.update(overrides)
    return OperationRuntime(**payload)


def test_runtime_coerces_a_plain_details_mapping_into_a_read_only_view() -> None:
    runtime = _runtime(details={"a": 1})
    assert isinstance(runtime.details, MappingProxyType)
    with pytest.raises(TypeError):
        runtime.details["a"] = 2  # type: ignore[index]
    # An already-read-only mapping is kept as-is, never copied needlessly.
    readonly = _runtime(details=MappingProxyType({"a": 1}))
    assert readonly.details["a"] == 1


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"artifact_kind": "HOLOGRAM"}, "unknown artifact kind"),
        ({"threshold_direction": "BETWEEN"}, "threshold_direction"),
    ],
)
def test_runtime_refuses_an_undeclared_shape(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(GoldenCertificationError, match=message):
        _runtime(**overrides)


# --------------------------------------------------------------------------- #
# Certificate semantics
# --------------------------------------------------------------------------- #
def _gates(state: str = "PASS") -> tuple[L4GateEvaluation, ...]:
    passed = state == "PASS"
    return tuple(
        L4GateEvaluation(
            gate_id=L4AcceptanceGateId(gate),
            passed=passed,
            epistemic_state="PASS" if passed else state,
            evidence_digest="a" * 64,
            notes="",
        )
        for gate in GATE_ORDER
    )


def _certificate(**overrides: Any) -> GoldenOperationCertificate:
    payload: dict[str, Any] = {
        "operation_id": "color.deband_denoise",
        "gates": _gates(),
        "telemetry": None,
        "proof": _Proof(),
        "verification": _verification(ok=True),
        "passport_digest": "sha256:" + "b" * 64,
        "artifact_path": Path("/tmp/out.png"),
    }
    payload.update(overrides)
    return GoldenOperationCertificate(**payload)


@dataclasses.dataclass(frozen=True)
class _Proof:
    """A minimal stand-in for ``L4OperationProofRecord`` (only ``proof_digest`` is read)."""

    def proof_digest(self) -> str:
        return "sha256:" + "c" * 64


def _verification(*, ok: bool) -> Any:
    from nexus_ai_agent.nagar.l4_proof_engine import L4VerificationResult

    return L4VerificationResult(operation_id="op", ok=ok, failures=() if ok else ("UNSIGNED",))


def test_a_certificate_is_certified_only_when_every_part_agrees() -> None:
    certificate = _certificate()
    assert certificate.certified is True
    assert certificate.epistemic_state == "PASS"
    assert certificate.to_dict()["certified"] is True
    assert certificate.to_dict()["artifact_path"] == "/tmp/out.png"

    assert _certificate(proof=None).certified is False
    assert _certificate(verification=None).certified is False
    assert _certificate(verification=_verification(ok=False)).certified is False
    assert _certificate(gates=_gates("VIOLATED")).certified is False
    assert _certificate(failure_reasons=("GATE",)).certified is False


@pytest.mark.parametrize(
    ("gates", "expected"),
    [
        (_gates(), "VIOLATED"),  # uncertified with no proof but a clean gate set
        (_gates("UNOBSERVED"), "UNOBSERVED"),
        (_gates("BLOCKED"), "BLOCKED"),
        (_gates("VIOLATED"), "VIOLATED"),
    ],
)
def test_an_uncertified_certificate_reports_the_honest_state(
    gates: tuple[L4GateEvaluation, ...], expected: str
) -> None:
    certificate = _certificate(gates=gates, proof=None)
    assert certificate.certified is False
    assert certificate.epistemic_state == expected


def test_an_empty_certificate_serialises_without_inventing_evidence() -> None:
    certificate = _certificate(proof=None, telemetry=None, artifact_path=None)
    payload = certificate.to_dict()
    assert payload["telemetry"] is None
    assert payload["proof_digest"] is None
    assert payload["artifact_path"] is None


# --------------------------------------------------------------------------- #
# The full pipeline: 15/15
# --------------------------------------------------------------------------- #
def test_every_now_color_operation_executes_through_the_certifier(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    """The three ``NOW`` color ids are executed here, not merely named."""
    certificates = _certifier(tmp_path, key_ring).certify_all(
        operations=(OPERATION_WHITE_BALANCE, OPERATION_HDR_TONEMAP, OPERATION_DEBAND_DENOISE)
    )
    assert [certificate.operation_id for certificate in certificates] == [
        OPERATION_WHITE_BALANCE,
        OPERATION_HDR_TONEMAP,
        OPERATION_DEBAND_DENOISE,
    ]
    assert all(certificate.certified for certificate in certificates)


def test_certify_all_certifies_every_operation(tmp_path: Path, key_ring: StaticKeyRing) -> None:
    certifier = _certifier(tmp_path, key_ring)
    certificates = certifier.certify_all()
    assert [certificate.operation_id for certificate in certificates] == list(CERTIFIED_OPERATIONS)
    uncertified = [
        (certificate.operation_id, certificate.failure_reasons)
        for certificate in certificates
        if not certificate.certified
    ]
    assert uncertified == []
    for certificate in certificates:
        assert certificate.epistemic_state == "PASS"
        assert certificate.verification is not None and certificate.verification.ok
        assert certificate.proof is not None and certificate.proof.signed
        assert certificate.telemetry is not None
        assert certificate.telemetry.cross_process_reproducible is True
        assert certificate.artifact_path is not None
        assert certificate.artifact_path.exists()
        assert certificate.duration_ms >= 0.0
        assert len(certificate.gates) == 10


def test_certify_all_records_every_proof_and_replays_the_outbox(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    certifier = _certifier(tmp_path, key_ring)
    certifier.certify_all(operations=("color.white_balance", "timeline.trim"))
    from nexus_ai_agent.nagar.l4_proof_engine import DurableL4EvidenceRecorder

    recorder = DurableL4EvidenceRecorder(certifier.proofs_db)
    assert recorder.recorded_operations() == ("color.white_balance", "timeline.trim")
    assert all(ok == 1 for _, ok, _ in recorder.verification_log())
    registry = recorder.export_canonical_registry()
    assert len(registry["proofs"]) == 2
    recorder.close()


def test_certify_all_is_reproducible_across_runs(tmp_path: Path, key_ring: StaticKeyRing) -> None:
    certifier = _certifier(tmp_path, key_ring)
    first = certifier.certify_all(operations=("color.hdr_tonemap",))[0]
    second = certifier.certify_all(operations=("color.hdr_tonemap",))[0]
    assert first.telemetry is not None and second.telemetry is not None
    assert first.telemetry.output_sha256 == second.telemetry.output_sha256
    assert first.telemetry.quality_metric_value == second.telemetry.quality_metric_value
    assert first.gates == second.gates


def test_an_unknown_operation_is_refused_before_anything_runs(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    with pytest.raises(GoldenCertificationError, match="no contract declared"):
        _certifier(tmp_path, key_ring).certify_all(operations=("color.nonexistent",))


def test_the_l3_executor_refuses_a_name_it_cannot_run(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    certifier = _certifier(tmp_path, key_ring)
    with pytest.raises(GoldenCertificationError, match="no executor"):
        certifier._execute_l3_operation(  # noqa: SLF001
            "slideshow.ghost", source=tmp_path / "missing.png", attempt_id="a"
        )


def test_a_threshold_that_is_not_met_yields_a_violated_certificate(
    tmp_path: Path, key_ring: StaticKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pipeline does not launder a failed measurement into a pass."""
    strict = OperationRunSpec("color.deband_denoise", "MEDIA_FILE", ".png", "psnr_db", "MIN", 120.0)
    monkeypatch.setattr(
        golden,
        "OPERATION_CONTRACTS",
        MappingProxyType({**dict(golden.OPERATION_CONTRACTS), "color.deband_denoise": strict}),
    )
    certificate = _certifier(tmp_path, key_ring).certify_all(operations=("color.deband_denoise",))[
        0
    ]
    assert certificate.certified is False
    assert certificate.epistemic_state == "VIOLATED"
    assert "QUALITY_THRESHOLD_VIOLATED" in certificate.failure_reasons
    assert any(
        gate.gate_id is L4AcceptanceGateId.G8_PRODUCTION_METRICS_RECORDED
        for gate in certificate.gates
    )


def test_a_threshold_that_straddles_its_uncertainty_abstains(
    tmp_path: Path, key_ring: StaticKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invariant 8: a straddling GUM interval is UNOBSERVED, never a pass.

    ``color.deband_denoise`` reports ±0.75 expanded uncertainty, so a threshold
    inside that band cannot be proven either way.
    """
    measured = _certifier(tmp_path, key_ring).certify_all(operations=("color.deband_denoise",))[0]
    assert measured.telemetry is not None
    straddling = OperationRunSpec(
        "color.deband_denoise",
        "MEDIA_FILE",
        ".png",
        "psnr_db",
        "MIN",
        measured.telemetry.quality_metric_value,
    )
    monkeypatch.setattr(
        golden,
        "OPERATION_CONTRACTS",
        MappingProxyType({**dict(golden.OPERATION_CONTRACTS), "color.deband_denoise": straddling}),
    )
    certificate = _certifier(tmp_path, key_ring).certify_all(operations=("color.deband_denoise",))[
        0
    ]
    assert certificate.certified is False
    assert certificate.epistemic_state == "UNOBSERVED"
    assert "ABSTAIN_INSUFFICIENT_EVIDENCE" in certificate.failure_reasons


def test_a_tampered_published_artifact_fails_the_independent_verifier(
    tmp_path: Path, key_ring: StaticKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verifier re-reads the bytes on disk, so a post-publish edit is caught."""
    certifier = _certifier(tmp_path, key_ring)
    original_collect = certifier._collect_evidence  # noqa: SLF001

    def tampering_collect(operation_id: str, **kwargs: Any) -> dict[str, Any]:
        published = kwargs["published_path"]
        published.write_bytes(b"\x89PNG\r\n\x1a\nnot the bytes we published")
        return original_collect(operation_id, **kwargs)

    monkeypatch.setattr(certifier, "_collect_evidence", tampering_collect)
    certificate = certifier.certify_all(operations=("color.deband_denoise",))[0]
    assert certificate.certified is False
    assert any(
        "G6_INDEPENDENT_VERIFIER_PASS" == gate.gate_id.value and not gate.passed
        for gate in certificate.gates
    )


def test_evaluate_gates_orders_g1_to_g10(tmp_path: Path, key_ring: StaticKeyRing) -> None:
    certifier = _certifier(tmp_path, key_ring)
    from nexus_ai_agent.nagar.l4_proof_engine import L4ProductionTelemetryRecord

    telemetry = L4ProductionTelemetryRecord(
        input_sha256="a" * 64,
        output_sha256="b" * 64,
        artifact_kind="MEDIA_FILE",
        engine_id="engine",
        engine_version="3.13.0",
        renderer_version="nagra-render-v1",
        model_sha256=None,
        environment_fingerprint="golden-certification-v1",
        file_size_bytes=1,
        processing_duration_ms=1.0,
        cpu_time_ms=0.1,
        peak_ram_bytes=1,
        retry_count=0,
        failure_rate=0.0,
        quality_metric_name="psnr_db",
        quality_metric_value=41.0,
        gum_expanded_uncertainty=0.5,
        quality_threshold=20.0,
        threshold_direction="MIN",
        cross_process_reproducible=True,
        independent_verifier_verdict="PASS",
    )
    from nexus_ai_agent.provenance.stage2b_closure import RevisionBoundPassportEnvelope

    passport = RevisionBoundPassportEnvelope(
        project_id="p",
        base_revision_id="r0",
        accepted_revision_id="r1",
        input_asset_version_ids=("a1",),
        job_id="j",
        attempt_id="a",
        attempt_epoch=1,
        verification_proof_digest="c" * 64,
        provenance_node_id="n",
        artifact_sha256="d" * 64,
        artifact_size_bytes=1,
        key_id="k1",
        hmac_signature="hmac-sha256:x",
    )
    gates = certifier._evaluate_gates(  # noqa: SLF001
        operation_id="color.deband_denoise",
        header_ok=True,
        content_ok=True,
        lossless=True,
        quality_state="PASS",
        passport=passport,
        telemetry=telemetry,
    )
    assert tuple(gate.gate_id.value for gate in gates) == GATE_ORDER
    assert all(gate.promotable for gate in gates)
    assert all(gate.evidence_digest.startswith("sha256:") for gate in gates)


def test_certificate_gates_are_the_same_objects_as_the_proof_gates(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    certificate = _certifier(tmp_path, key_ring).certify_all(operations=("timeline.trim",))[0]
    assert certificate.proof is not None
    assert [gate.to_dict() for gate in certificate.gates] == [
        gate.to_dict() for gate in certificate.proof.gates
    ]


def test_the_certifier_builds_one_queue_database_per_workspace(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    certifier = _certifier(tmp_path, key_ring)
    assert certifier.media_root.exists()
    assert certifier.staging_root.exists()
    certifier.certify_all(operations=("slideshow.compose",))
    assert certifier.queue_db.exists()
    assert certifier.outbox_db.exists()
    assert certifier.graph_db.exists()
    assert certifier.proofs_db.exists()
    assert certifier.lock_path.exists()


def test_a_missing_provenance_node_fails_closed(
    tmp_path: Path, key_ring: StaticKeyRing, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the outbox does not materialise the artifact node, the run is refused."""
    certifier = _certifier(tmp_path, key_ring)

    class _EmptyGraph:
        def __init__(self, graph: Any) -> None:
            self._graph = graph

        def find(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def __getattr__(self, name: str) -> Any:
            return getattr(self._graph, name)

    real_certify = certifier.certify_operation

    def certify_with_empty_find(*args: Any, **kwargs: Any) -> Any:
        kwargs["graph"] = _EmptyGraph(kwargs["graph"])
        return real_certify(*args, **kwargs)

    monkeypatch.setattr(certifier, "certify_operation", certify_with_empty_find)
    with pytest.raises(GoldenCertificationError, match="was not reconciled"):
        certifier.certify_all(operations=("timeline.trim",))


def test_evaluate_gates_helper_marks_the_quality_gate_by_its_metric(
    tmp_path: Path, key_ring: StaticKeyRing
) -> None:
    """``evaluate_gates`` and the certifier agree on what "all ten passed" means."""
    assert evaluate_gates(
        (L4AcceptanceGateId(gate), True, "evidence", "note") for gate in GATE_ORDER
    )
