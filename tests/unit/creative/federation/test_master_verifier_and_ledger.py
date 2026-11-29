"""3-tier master verifier, passport, and durable ledger proofs."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import pytest

from nexus_ai_agent.connect.key_provider import StaticKeyRing
from nexus_ai_agent.creative.federation.adapters import (
    OP_AUDIO_MASTER,
    OP_PACK_CAPTION,
    AethelDirectorAdapter,
    OmegaAcousticsAdapter,
    OperationalPackFederationAdapter,
)
from nexus_ai_agent.creative.federation.contracts import (
    EngineExecutionResult,
    EngineOutputClass,
    ExecutionStatus,
    VerificationEpistemicState,
    sha256_hex,
)
from nexus_ai_agent.creative.federation.golden_pipelines import (
    DurableFederationExecutionLedger,
    FencingViolation,
)
from nexus_ai_agent.creative.federation.master_verifier import (
    TIER_INTEGRITY,
    TIER_PHYSICAL,
    TIER_SEMANTIC,
    FederationArtifactPassport,
    FederationVerificationError,
    IndependentMasterVerifier,
    MasterVerificationContext,
    MasterVerificationReport,
    Tier3Check,
    TierReport,
    VerifiedArtifactBundle,
    artifact_kind,
    srt_cue_pairs,
    srt_timestamp_to_fraction,
    synthesize_verdict,
    verify_passport_signature,
)


@pytest.fixture()
def keyring() -> StaticKeyRing:
    return StaticKeyRing({"primary": bytes(range(32))}, active_key_id="primary")


@pytest.fixture()
def sandbox(tmp_path: Path) -> object:
    from nef_support import Sandbox

    return Sandbox.create(tmp_path)


@pytest.fixture()
def omega_run(sandbox: object) -> tuple[object, object, object]:
    from nef_support import tone, wav

    audio = sandbox.ingest("verifier-master.wav", wav(tone(12000, amplitude=0.1)))  # type: ignore[attr-defined]
    request = _request(
        sandbox, OP_AUDIO_MASTER, {"audio_input_index": 0, "target_lufs": -16.0}, (audio,)
    )
    result = OmegaAcousticsAdapter().execute(request)
    assert result.status is ExecutionStatus.SUCCEEDED
    return request, result, sandbox


def _request(
    sandbox: object,
    operation_id: str,
    parameters: dict[str, object],
    inputs: tuple[tuple[str, str], ...] = (),
    **kwargs: object,
) -> object:
    from nef_support import request

    return request(operation_id, parameters, sandbox=sandbox, inputs=inputs, **kwargs)  # type: ignore[arg-type]


def _verifier(keyring: StaticKeyRing) -> IndependentMasterVerifier:
    return IndependentMasterVerifier(keyring)


def _ok_context(sandbox: object) -> MasterVerificationContext:
    from nexus_ai_agent.creative.federation.adapters import (
        OP_PHYSICS_AUDIT,
        VeritasPhysicsCourtAdapter,
    )

    law_request = _request(
        sandbox,
        OP_PHYSICS_AUDIT,
        {
            "law_id": "duration_lock",
            "measurement": [0.01],
            "covariance": [[1e-6]],
            "jacobian": [1.0],
            "threshold": 0.05,
        },
        execution_id="verifier-tier3",
    )
    return MasterVerificationContext(
        expected_duration=Fraction(1, 4),
        expected_audio_samples=12000,
        expected_loudness_lufs=-16.0,
        loudness_tolerance_lu=0.1,
        tier3_checks=(Tier3Check("veritas", VeritasPhysicsCourtAdapter(), law_request),),  # type: ignore[arg-type]
    )


def _tier(name: str, state: VerificationEpistemicState) -> TierReport:
    return TierReport(name, state)


def test_artifact_kind_classifies_every_shipped_container() -> None:
    from nef_support import frame, gradient, wav

    assert artifact_kind(frame()) == "PNG"
    assert artifact_kind(wav([0, 1], sample_rate=48000)) == "WAV"
    assert artifact_kind(b'{"a": 1}') == "JSON"
    assert artifact_kind(b"1\n00:00:00,000 --> 00:00:00,125\nhi\n") == "SRT"
    assert artifact_kind(b"[Script Info]\n[Events]\nDialogue: 0\n") == "ASS"
    assert artifact_kind(b"\xff\xfe\x00binary") == "UNKNOWN"
    assert artifact_kind(gradient()) == "PNG"


def test_srt_timecode_helpers_are_exact() -> None:
    assert srt_timestamp_to_fraction("01:02:03,500") == Fraction(3723) + Fraction(1, 2)
    assert srt_timestamp_to_fraction("00:00:01.250") == Fraction(5, 4)
    assert srt_timestamp_to_fraction("00:00:00") == Fraction(0)
    pairs = srt_cue_pairs(
        b"1\n00:00:00,000 --> 00:00:01,500\nhello\n\n2\n00:00:02,000 --> 00:00:03,000\nbye\n"
    )
    assert pairs == ((Fraction(0), Fraction(3, 2)), (Fraction(2), Fraction(3)))


def test_verifier_promotes_a_real_master(
    omega_run: tuple[object, object, object], keyring: StaticKeyRing
) -> None:
    request, result, _sandbox = omega_run
    bundle = _verifier(keyring).verify_and_seal(request, result, _ok_context(_sandbox))  # type: ignore[arg-type]
    assert isinstance(bundle, VerifiedArtifactBundle)
    assert bundle.output_class is EngineOutputClass.VERIFIED_ARTIFACT
    assert bundle.verdict is VerificationEpistemicState.PASS
    assert verify_passport_signature(bundle.passport, keyring)
    passport = bundle.passport
    assert passport.release["key_id"] == "primary"
    assert passport.release["algorithm"] == "HMAC-SHA256"
    assert passport.provenance["jcs"] == "RFC8785"
    assert passport.passport_digest.startswith("sha256:")
    assert passport.to_jcs_dict()["release"]["signature"] == passport.release["signature"]
    assert bundle.to_jcs_dict()["output_class"] == "VERIFIED_ARTIFACT"


def test_tier_one_detects_tampering(
    omega_run: tuple[object, object, object], keyring: StaticKeyRing
) -> None:
    request, result, _sandbox = omega_run
    verifier = _verifier(keyring)
    good = verifier.verify(request, result, _ok_context(_sandbox))  # type: ignore[arg-type]
    assert good.tier(TIER_INTEGRITY).state is VerificationEpistemicState.PASS
    assert "container:WAV" in good.tier(TIER_INTEGRITY).checks

    artifact = Path(str(result.candidate_artifact_path))  # type: ignore[attr-defined]
    original = artifact.read_bytes()
    tampered = bytearray(original)
    tampered[-1] ^= 0xFF
    artifact.write_bytes(bytes(tampered))
    broken = verifier.verify(request, result, _ok_context(_sandbox))  # type: ignore[arg-type]
    assert broken.tier(TIER_INTEGRITY).state is VerificationEpistemicState.VIOLATED
    assert "Integrity:sha256_mismatch" in broken.reasons
    artifact.write_bytes(original)
    declared = replace(result, candidate_size_bytes=len(original) + 1)
    oversize = verifier.verify(request, declared, _ok_context(_sandbox))  # type: ignore[arg-type]
    assert oversize.tier(TIER_INTEGRITY).state is VerificationEpistemicState.VIOLATED
    assert any("size_mismatch" in reason for reason in oversize.reasons)


def test_tier_two_proves_semantic_postconditions(
    omega_run: tuple[object, object, object], keyring: StaticKeyRing
) -> None:
    request, result, _sandbox = omega_run
    verifier = _verifier(keyring)
    off_duration = verifier.verify(
        request,
        result,
        MasterVerificationContext(expected_duration=Fraction(1, 3)),  # type: ignore[arg-type]
    )
    assert off_duration.tier(TIER_SEMANTIC).state is VerificationEpistemicState.VIOLATED
    assert any("duration_not_conserved" in reason for reason in off_duration.reasons)
    off_samples = verifier.verify(
        request,
        result,
        MasterVerificationContext(expected_audio_samples=11000),  # type: ignore[arg-type]
    )
    assert any("sample_lock_violated" in reason for reason in off_samples.reasons)
    off_loudness = verifier.verify(
        request,
        result,
        MasterVerificationContext(  # type: ignore[arg-type]
            expected_loudness_lufs=-8.0, loudness_tolerance_lu=0.1
        ),
    )
    assert any("loudness_out_of_tolerance" in reason for reason in off_loudness.reasons)
    unobserved = verifier.verify(request, result, MasterVerificationContext())  # type: ignore[arg-type]
    assert unobserved.tier(TIER_SEMANTIC).state is VerificationEpistemicState.UNOBSERVED
    assert unobserved.verdict is VerificationEpistemicState.UNOBSERVED
    with pytest.raises(FederationVerificationError, match="refusing to promote"):
        verifier.promote_to_verified_artifact(request, result, unobserved)  # type: ignore[arg-type]


def test_tier_two_checks_caption_cues(sandbox: object, keyring: StaticKeyRing) -> None:
    from nef_support import wav

    cues = [
        {"start": "0/1", "end": "1/8", "text": "الف"},
        {"start": "1/8", "end": "1/4", "text": "ب"},
    ]
    request = _request(
        sandbox, OP_PACK_CAPTION, {"format": "srt", "cues": cues}, execution_id="caption-check"
    )
    result = OperationalPackFederationAdapter("CAPTION").execute(request)  # type: ignore[arg-type]
    verifier = _verifier(keyring)
    context = MasterVerificationContext(
        expected_caption_cues=2,
        caption_cues=((Fraction(0), Fraction(1, 8), "الف"), (Fraction(1, 8), Fraction(1, 4), "ب")),
    )
    report = verifier.verify(request, result, context)  # type: ignore[arg-type]
    assert report.tier(TIER_INTEGRITY).state is VerificationEpistemicState.PASS
    assert report.tier(TIER_SEMANTIC).state is VerificationEpistemicState.PASS
    assert "caption_cues_non_overlapping" in report.tier(TIER_SEMANTIC).checks
    wrong_count = verifier.verify(
        request,
        result,
        MasterVerificationContext(expected_caption_cues=3),  # type: ignore[arg-type]
    )
    assert any("caption_cue_count" in reason for reason in wrong_count.reasons)
    overlapping = verifier.verify(
        request,
        result,
        MasterVerificationContext(  # type: ignore[arg-type]
            caption_cues=((Fraction(0), Fraction(1, 4), "a"), (Fraction(1, 8), Fraction(1, 2), "b"))
        ),
    )
    assert any("overlaps_previous" in reason for reason in overlapping.reasons)
    assert wav([0], sample_rate=48000)


def test_synthesized_verdict_precedence() -> None:
    passing = (
        _tier(TIER_INTEGRITY, VerificationEpistemicState.PASS),
        _tier(TIER_SEMANTIC, VerificationEpistemicState.PASS),
        _tier(TIER_PHYSICAL, VerificationEpistemicState.PASS),
    )
    assert synthesize_verdict(list(passing)) is VerificationEpistemicState.PASS
    partial = (passing[0], passing[1], _tier(TIER_PHYSICAL, VerificationEpistemicState.UNOBSERVED))
    assert synthesize_verdict(list(partial)) is VerificationEpistemicState.PARTIAL
    mandatory_unobserved = (passing[0], _tier(TIER_SEMANTIC, VerificationEpistemicState.UNOBSERVED))
    assert synthesize_verdict(list(mandatory_unobserved)) is VerificationEpistemicState.UNOBSERVED
    violated = (passing[0], _tier(TIER_SEMANTIC, VerificationEpistemicState.VIOLATED))
    assert synthesize_verdict(list(violated)) is VerificationEpistemicState.VIOLATED
    blocked = (
        _tier(TIER_INTEGRITY, VerificationEpistemicState.BLOCKED),
        passing[1],
        passing[2],
    )
    assert synthesize_verdict(list(blocked)) is VerificationEpistemicState.BLOCKED


def test_report_and_context_validation() -> None:
    report = MasterVerificationReport(
        verdict=VerificationEpistemicState.PASS,
        tiers=(_tier(TIER_INTEGRITY, VerificationEpistemicState.PASS),),
    )
    assert report.to_jcs_dict()["verdict"] == "PASS"
    with pytest.raises(KeyError, match="unknown tier"):
        report.tier(TIER_PHYSICAL)
    with pytest.raises(TypeError, match="verdict must be a VerificationEpistemicState"):
        MasterVerificationReport(
            verdict="PASS", tiers=(_tier(TIER_INTEGRITY, VerificationEpistemicState.PASS),)
        )  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="at least one tier"):
        MasterVerificationReport(verdict=VerificationEpistemicState.PASS, tiers=())
    with pytest.raises(ValueError, match="unknown verification tier"):
        TierReport("Nonsense", VerificationEpistemicState.PASS)
    with pytest.raises(TypeError, match="state must be a VerificationEpistemicState"):
        TierReport(TIER_INTEGRITY, "PASS")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="must be tuples"):
        TierReport(TIER_INTEGRITY, VerificationEpistemicState.PASS, checks=["a"])  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="expected_duration must be an exact Fraction"):
        MasterVerificationContext(expected_duration=0.25)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="expected_audio_samples must be an int"):
        MasterVerificationContext(expected_audio_samples=True)
    with pytest.raises(TypeError, match="expected_caption_cues must be an int"):
        MasterVerificationContext(expected_caption_cues=1.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="loudness_tolerance_lu must be a float"):
        MasterVerificationContext(loudness_tolerance_lu=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="caption cues are"):
        MasterVerificationContext(caption_cues=((Fraction(0), Fraction(1)),))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="tier-3 check needs a name"):
        Tier3Check("", AethelDirectorAdapter(), object())  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="request must be an EngineExecutionRequest"):
        Tier3Check("x", AethelDirectorAdapter(), object())  # type: ignore[arg-type]


def test_verified_bundle_rejects_unsealed_states(
    omega_run: tuple[object, object, object], keyring: StaticKeyRing
) -> None:
    request, result, _sandbox = omega_run
    bundle = _verifier(keyring).verify_and_seal(request, result, _ok_context(_sandbox))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="always a VERIFIED_ARTIFACT"):
        VerifiedArtifactBundle(
            artifact_path=bundle.artifact_path,
            artifact_digest=bundle.artifact_digest,
            artifact_size_bytes=bundle.artifact_size_bytes,
            verdict=bundle.verdict,
            passport=bundle.passport,
            output_class=EngineOutputClass.EXECUTION,
            execution_id="e",
            engine_id="nagar.omega.acoustics.v1",
        )
    with pytest.raises(ValueError, match="only be sealed on a PASS verdict"):
        VerifiedArtifactBundle(
            artifact_path=bundle.artifact_path,
            artifact_digest=bundle.artifact_digest,
            artifact_size_bytes=bundle.artifact_size_bytes,
            verdict=VerificationEpistemicState.UNOBSERVED,
            passport=bundle.passport,
            execution_id="e",
            engine_id="nagar.omega.acoustics.v1",
        )
    with pytest.raises(ValueError, match="execution_id must be non-empty"):
        VerifiedArtifactBundle(
            artifact_path=bundle.artifact_path,
            artifact_digest=bundle.artifact_digest,
            artifact_size_bytes=bundle.artifact_size_bytes,
            verdict=bundle.verdict,
            passport=bundle.passport,
        )
    with pytest.raises(ValueError, match="must be non-empty"):
        VerifiedArtifactBundle(
            artifact_path=bundle.artifact_path,
            artifact_digest=bundle.artifact_digest,
            artifact_size_bytes=0,
            verdict=bundle.verdict,
            passport=bundle.passport,
            execution_id="e",
            engine_id="x",
        )


def test_passport_signature_is_tamper_evident(
    omega_run: tuple[object, object, object], keyring: StaticKeyRing
) -> None:
    request, result, _sandbox = omega_run
    bundle = _verifier(keyring).verify_and_seal(request, result, _ok_context(_sandbox))  # type: ignore[arg-type]
    passport = bundle.passport
    assert verify_passport_signature(passport, keyring)
    forged = FederationArtifactPassport(
        identity={**dict(passport.identity), "engine_version": "9.9.9"},
        inputs=passport.inputs,
        plan=passport.plan,
        execution=passport.execution,
        verification=passport.verification,
        provenance=passport.provenance,
        release=passport.release,
    )
    assert not verify_passport_signature(forged, keyring)
    assert forged.passport_digest != passport.passport_digest
    without_signature = FederationArtifactPassport(
        identity=passport.identity,
        inputs=passport.inputs,
        plan=passport.plan,
        execution=passport.execution,
        verification=passport.verification,
        provenance=passport.provenance,
        release={},
    )
    assert not verify_passport_signature(without_signature, keyring)
    unknown_key = FederationArtifactPassport(
        identity=passport.identity,
        inputs=passport.inputs,
        plan=passport.plan,
        execution=passport.execution,
        verification=passport.verification,
        provenance=passport.provenance,
        release={"key_id": "ghost", "signature": "00"},
    )
    assert not verify_passport_signature(unknown_key, keyring)
    with pytest.raises(TypeError, match="passport identity must be a mapping"):
        FederationArtifactPassport(
            identity=[],
            inputs={},
            plan={},
            execution={},
            verification={},
            provenance={},
            release={},
        )  # type: ignore[arg-type]


def test_verifier_type_and_key_guards(
    omega_run: tuple[object, object, object], keyring: StaticKeyRing
) -> None:
    request, result, _sandbox = omega_run
    verifier = _verifier(keyring)
    with pytest.raises(TypeError, match="keyring must satisfy the KeyProvider protocol"):
        IndependentMasterVerifier(object())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        IndependentMasterVerifier(keyring, signing_key_id="ghost")
    with pytest.raises(TypeError, match="request must be an EngineExecutionRequest"):
        verifier.verify("request", result, _ok_context(_sandbox))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="result must be an EngineExecutionResult"):
        verifier.verify(request, "result", _ok_context(_sandbox))  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="context must be a MasterVerificationContext"):
        verifier.verify(request, result, {})  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="report must be a MasterVerificationReport"):
        verifier.promote_to_verified_artifact(request, result, {})  # type: ignore[arg-type]
    assert verifier.signing_key_id == "primary"


def test_failed_candidates_are_never_promoted(
    omega_run: tuple[object, object, object], keyring: StaticKeyRing
) -> None:
    request, result, _sandbox = omega_run
    blocked = EngineExecutionResult(
        execution_id=result.execution_id,  # type: ignore[attr-defined]
        engine_id=result.engine_id,  # type: ignore[attr-defined]
        engine_version=result.engine_version,  # type: ignore[attr-defined]
        output_class=EngineOutputClass.EXECUTION,
        status=ExecutionStatus.BLOCKED,
        execution_key=result.execution_key,  # type: ignore[attr-defined]
        fencing_epoch=result.fencing_epoch,  # type: ignore[attr-defined]
        candidate_artifact_path=None,
        candidate_artifact_digest=None,
        candidate_size_bytes=0,
        evidence_payload={},
        evidence_digest=result.evidence_digest,  # type: ignore[attr-defined]
        epistemic_verdict=VerificationEpistemicState.BLOCKED,
    )
    report = _verifier(keyring).verify(request, blocked, _ok_context(_sandbox))  # type: ignore[arg-type]
    assert report.verdict is VerificationEpistemicState.BLOCKED
    assert report.reasons == ("candidate_status:BLOCKED",)
    with pytest.raises(FederationVerificationError):
        _verifier(keyring).promote_to_verified_artifact(request, blocked, report)  # type: ignore[arg-type]
    cancelled = EngineExecutionResult(
        execution_id="x",
        engine_id="y",
        engine_version="1",
        output_class=EngineOutputClass.EXECUTION,
        status=ExecutionStatus.CANCELLED,
        execution_key="sha256:k",
        fencing_epoch=1,
        candidate_artifact_path=None,
        candidate_artifact_digest=None,
        candidate_size_bytes=0,
        evidence_payload={},
        evidence_digest="sha256:e",
        epistemic_verdict=VerificationEpistemicState.UNOBSERVED,
    )
    cancelled_report = _verifier(keyring).verify(request, cancelled, _ok_context(_sandbox))  # type: ignore[arg-type]
    assert cancelled_report.verdict is VerificationEpistemicState.BLOCKED
    assert cancelled_report.reasons == ("candidate_status:CANCELLED",)


def test_tier_one_rejects_unreadable_and_unknown_containers(
    sandbox: object, keyring: StaticKeyRing
) -> None:
    from nef_support import wav

    asset = sandbox.ingest("tier1.bin", wav([0, 1], sample_rate=48000))  # type: ignore[attr-defined]
    request = _request(sandbox, OP_AUDIO_MASTER, {"audio_input_index": 0}, (asset,))
    staged = Path(sandbox.staging) / "candidate.bin"  # type: ignore[attr-defined]
    staged.write_bytes(b"plain text")
    result = EngineExecutionResult(
        execution_id="tier1",
        engine_id="nagar.omega.acoustics.v1",
        engine_version="1.0.0",
        output_class=EngineOutputClass.EXECUTION,
        status=ExecutionStatus.SUCCEEDED,
        execution_key="sha256:k",
        fencing_epoch=1,
        candidate_artifact_path=str(staged),
        candidate_artifact_digest=sha256_hex(b"plain text"),
        candidate_size_bytes=10,
        evidence_payload={},
        evidence_digest="sha256:e",
        epistemic_verdict=VerificationEpistemicState.PASS,
    )
    report = _verifier(keyring).verify(request, result, MasterVerificationContext())  # type: ignore[arg-type]
    assert "Integrity:unrecognised_container" in report.reasons

    symlink = Path(sandbox.staging) / "link.bin"  # type: ignore[attr-defined]
    symlink.symlink_to(staged)
    linked = EngineExecutionResult(
        execution_id="tier1",
        engine_id="nagar.omega.acoustics.v1",
        engine_version="1.0.0",
        output_class=EngineOutputClass.EXECUTION,
        status=ExecutionStatus.SUCCEEDED,
        execution_key="sha256:k",
        fencing_epoch=1,
        candidate_artifact_path=str(symlink),
        candidate_artifact_digest=sha256_hex(b"plain text"),
        candidate_size_bytes=10,
        evidence_payload={},
        evidence_digest="sha256:e",
        epistemic_verdict=VerificationEpistemicState.PASS,
    )
    linked_report = _verifier(keyring).verify(request, linked, MasterVerificationContext())  # type: ignore[arg-type]
    assert any("unreadable_candidate" in reason for reason in linked_report.reasons)

    messy = Path(sandbox.staging) / "messy.json"  # type: ignore[attr-defined]
    messy.write_text("{not json", encoding="utf-8")
    messy_result = EngineExecutionResult(
        execution_id="tier1",
        engine_id="nagar.omega.acoustics.v1",
        engine_version="1.0.0",
        output_class=EngineOutputClass.EXECUTION,
        status=ExecutionStatus.SUCCEEDED,
        execution_key="sha256:k",
        fencing_epoch=1,
        candidate_artifact_path=str(messy),
        candidate_artifact_digest=sha256_hex(b"{not json"),
        candidate_size_bytes=9,
        evidence_payload={},
        evidence_digest="sha256:e",
        epistemic_verdict=VerificationEpistemicState.PASS,
    )
    messy_report = _verifier(keyring).verify(request, messy_result, MasterVerificationContext())  # type: ignore[arg-type]
    assert any("container_invalid" in reason for reason in messy_report.reasons)


def test_ledger_durability_and_fencing(tmp_path: Path) -> None:
    path = tmp_path / "ledger.sqlite3"
    with DurableFederationExecutionLedger(path) as ledger:
        assert ledger.path == str(path)
        assert ledger.pragma("journal_mode").lower() == "wal"
        assert ledger.pragma("synchronous") == "2"
        assert ledger.pragma("foreign_keys") == "1"
        assert ledger.pragma("busy_timeout") == "5000"
        with pytest.raises(ValueError, match="not a durability pragma"):
            ledger.pragma("user_version")
        ledger.register_job(
            "job-1",
            pipeline="NAGAR-GOLDEN-MEDIA-PIPELINE-V1",
            project_id="p",
            base_revision_id="r1",
            dag_digest="sha256:dag",
        )
        assert ledger.current_epoch("job-1") == 1
        assert ledger.job_status("job-1") == "RUNNING"
        assert ledger.advance_epoch("job-1", 3) == 3
        with pytest.raises(FencingViolation, match="behind the current epoch"):
            ledger.advance_epoch("job-1", 2)
        with pytest.raises(KeyError, match="unknown job"):
            ledger.current_epoch("ghost")
        with pytest.raises(KeyError, match="unknown job"):
            ledger.job_status("ghost")
        with pytest.raises(KeyError, match="unknown job"):
            ledger.advance_epoch("ghost", 9)
        with pytest.raises(KeyError, match="unknown job"):
            ledger.cancel_job("ghost")
        with pytest.raises(FencingViolation, match="stale fencing epoch"):
            ledger.begin_attempt(
                attempt_id="stale",
                job_id="job-1",
                node_id="edit",
                engine_id="e",
                idempotency_key="k",
                fencing_epoch=2,
            )
        with pytest.raises(KeyError, match="unknown job"):
            ledger.begin_attempt(
                attempt_id="ghost",
                job_id="ghost",
                node_id="edit",
                engine_id="e",
                idempotency_key="k",
                fencing_epoch=1,
            )
        ledger.begin_attempt(
            attempt_id="attempt-1",
            job_id="job-1",
            node_id="edit",
            engine_id="e",
            idempotency_key="k",
            fencing_epoch=3,
        )
        assert ledger.attempt_status("attempt-1") == "STARTED"
        ledger.commit_attempt("attempt-1", output_digest="sha256:out")
        assert ledger.attempt_status("attempt-1") == "COMMITTED"
        assert ledger.committed_attempts("job-1") == ("edit",)
        with pytest.raises(KeyError, match="unknown attempt"):
            ledger.commit_attempt("ghost", output_digest="sha256:out")
        with pytest.raises(KeyError, match="unknown attempt"):
            ledger.attempt_status("ghost")
        ledger.record_telemetry("job-1", node_id="edit", execution_duration_ms=12, output_bytes=64)
        ledger.record_telemetry("job-1", node_id="verify", verification_duration_ms=3)
        totals = ledger.telemetry_totals("job-1")
        assert totals["rows"] == 2
        assert totals["execution_duration_ms"] == 12
        assert totals["output_bytes"] == 64
        ledger.record_passport(
            passport_digest="sha256:passport",
            job_id="job-1",
            artifact_digest="sha256:artifact",
            merkle_root="ab" * 32,
            signature="sig",
        )
        assert ledger.passport_signature("sha256:passport") == "sig"
        assert ledger.passport_signature("sha256:missing") is None
    reopened = sqlite3.connect(str(path))
    try:
        assert reopened.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert reopened.execute("SELECT status FROM federation_jobs").fetchone()[0] == "RUNNING"
    finally:
        reopened.close()


def test_ledger_refuses_late_publish_after_cancel(tmp_path: Path) -> None:
    with DurableFederationExecutionLedger(tmp_path / "ledger.sqlite3") as ledger:
        ledger.register_job(
            "job-2",
            pipeline="NAGAR-GOLDEN-MEDIA-PIPELINE-V1",
            project_id="p",
            base_revision_id="r1",
            dag_digest="sha256:dag",
        )
        ledger.begin_attempt(
            attempt_id="late",
            job_id="job-2",
            node_id="edit",
            engine_id="e",
            idempotency_key="k",
            fencing_epoch=1,
        )
        epoch = ledger.cancel_job("job-2")
        assert epoch == 2
        assert ledger.job_status("job-2") == "CANCELLED"
        with pytest.raises(FencingViolation, match="stale fencing epoch"):
            ledger.commit_attempt("late", output_digest="sha256:out")
        with pytest.raises(FencingViolation, match="cancelled"):
            ledger.begin_attempt(
                attempt_id="later",
                job_id="job-2",
                node_id="edit",
                engine_id="e",
                idempotency_key="k",
                fencing_epoch=2,
            )
        ledger.cancel_attempt("late")
        assert ledger.attempt_status("late") == "CANCELLED"


def test_ledger_cancelled_attempt_cannot_commit(tmp_path: Path) -> None:
    with DurableFederationExecutionLedger(tmp_path / "ledger.sqlite3") as ledger:
        ledger.register_job(
            "job-3",
            pipeline="NAGAR-CINEMATIC-PRODUCTION-V2",
            project_id="p",
            base_revision_id="r1",
            dag_digest="sha256:dag",
        )
        ledger.begin_attempt(
            attempt_id="cancelled",
            job_id="job-3",
            node_id="aethel",
            engine_id="e",
            idempotency_key="k",
            fencing_epoch=1,
        )
        ledger.cancel_attempt("cancelled")
        with pytest.raises(FencingViolation, match="after cancellation"):
            ledger.commit_attempt("cancelled", output_digest="sha256:out")
        ledger.complete_job("job-3")
        assert ledger.job_status("job-3") == "COMPLETED"


def test_json_artifact_duration_and_caption_observation(
    sandbox: object, keyring: StaticKeyRing
) -> None:
    from nef_support import wav

    from nexus_ai_agent.creative.federation.adapters import OP_PACK_DELIVERY

    master = sandbox.ingest("verifier-master-2.wav", wav([0] * 12000, sample_rate=48000))  # type: ignore[attr-defined]
    request = _request(
        sandbox,
        OP_PACK_DELIVERY,
        {"timeline_name": "t", "duration": "1/4"},
        (master,),
    )
    result = OperationalPackFederationAdapter("DELIVERY").execute(request)  # type: ignore[arg-type]
    assert result.status is ExecutionStatus.SUCCEEDED
    report = _verifier(keyring).verify(
        request,
        result,
        MasterVerificationContext(expected_duration=Fraction(1, 4)),  # type: ignore[arg-type]
    )
    assert report.tier(TIER_INTEGRITY).state is VerificationEpistemicState.PASS
    assert "rate" not in json.dumps(report.to_jcs_dict(), ensure_ascii=False)
