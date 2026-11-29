"""The 3-tier independent master verifier and the artifact passport v2.

An engine's own word is never the last word. ``IndependentMasterVerifier`` runs
three *independent* tiers over the candidate bytes on disk:

* Tier 1 ``Integrity`` — reopen the file, re-hash it, compare in constant time,
  and re-parse the container (PNG chunks/CRC, RIFF sizes, JSON shape);
* Tier 2 ``Semantic`` — exact rational duration conservation, the audio sample
  lock, loudness postconditions and caption cue integrity;
* Tier 3 ``Physical/Perceptual`` — the VERITAS court, the CHRONOS continuity
  probe and PROMETHEUS governance, each of them a real adapter run.

Only a unanimous ``PASS`` can be promoted to
:attr:`EngineOutputClass.VERIFIED_ARTIFACT`, and promotion is the one place in
the platform allowed to construct that output class.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from types import MappingProxyType

from nexus_ai_agent.connect.key_provider import KeyProvider
from nexus_ai_agent.creative.federation.adapters import bs1770_loudness
from nexus_ai_agent.creative.federation.contracts import (
    EngineContract,
    EngineExecutionRequest,
    EngineExecutionResult,
    EngineOutputClass,
    ExecutionStatus,
    VerificationEpistemicState,
    authorize_regular_file,
    canonical_digest,
    decode_pcm_wav,
    decode_rgb_png,
    digest_matches,
    fraction_from_text,
    hmac_sha256_hex,
    jcs_bytes,
    jsonable_value,
    parse_wav_header,
    read_regular_file,
    sha256_hex,
)

TIER_INTEGRITY = "Integrity"
TIER_SEMANTIC = "Semantic"
TIER_PHYSICAL = "PhysicalPerceptual"

_MANDATORY_TIERS = (TIER_INTEGRITY, TIER_SEMANTIC)


class FederationVerificationError(RuntimeError):
    """A candidate could not be promoted; the reason is never softened."""


@dataclass(frozen=True)
class TierReport:
    """One tier's verdict plus the checks it actually performed."""

    tier: str
    state: VerificationEpistemicState
    checks: tuple[str, ...] = ()
    diagnostics: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.tier not in (TIER_INTEGRITY, TIER_SEMANTIC, TIER_PHYSICAL):
            raise ValueError(f"unknown verification tier {self.tier!r}")
        if not isinstance(self.state, VerificationEpistemicState):
            raise TypeError("state must be a VerificationEpistemicState")
        if not isinstance(self.checks, tuple) or not isinstance(self.diagnostics, tuple):
            raise TypeError("checks and diagnostics must be tuples")

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "tier": self.tier,
            "state": self.state.value,
            "checks": list(self.checks),
            "diagnostics": list(self.diagnostics),
        }


@dataclass(frozen=True)
class Tier3Check:
    """One real verification-adapter run that feeds the physical tier."""

    name: str
    adapter: EngineContract
    request: EngineExecutionRequest

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("a tier-3 check needs a name")
        if not isinstance(self.request, EngineExecutionRequest):
            raise TypeError("request must be an EngineExecutionRequest")


@dataclass(frozen=True)
class MasterVerificationContext:
    """Everything the verifier is allowed to compare the candidate against."""

    expected_duration: Fraction | None = None
    expected_audio_samples: int | None = None
    expected_loudness_lufs: float | None = None
    loudness_tolerance_lu: float = 0.1
    expected_caption_cues: int | None = None
    caption_cues: tuple[tuple[Fraction, Fraction, str], ...] = ()
    tier3_checks: tuple[Tier3Check, ...] = ()

    def __post_init__(self) -> None:
        if self.expected_duration is not None and not isinstance(self.expected_duration, Fraction):
            raise TypeError("expected_duration must be an exact Fraction")
        if self.expected_audio_samples is not None and (
            isinstance(self.expected_audio_samples, bool)
            or not isinstance(self.expected_audio_samples, int)
        ):
            raise TypeError("expected_audio_samples must be an int")
        if self.expected_caption_cues is not None and (
            isinstance(self.expected_caption_cues, bool)
            or not isinstance(self.expected_caption_cues, int)
        ):
            raise TypeError("expected_caption_cues must be an int")
        if not isinstance(self.loudness_tolerance_lu, float):
            raise TypeError("loudness_tolerance_lu must be a float")
        for cue in self.caption_cues:
            if len(cue) != 3:
                raise ValueError("caption cues are (start, end, text) triples")


@dataclass(frozen=True)
class MasterVerificationReport:
    """The synthesized five-state verdict over all three tiers."""

    verdict: VerificationEpistemicState
    tiers: tuple[TierReport, ...]
    merkle_root: str | None = None
    quarantined: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.verdict, VerificationEpistemicState):
            raise TypeError("verdict must be a VerificationEpistemicState")
        if not self.tiers:
            raise ValueError("a report needs at least one tier")

    def tier(self, name: str) -> TierReport:
        for report in self.tiers:
            if report.tier == name:
                return report
        raise KeyError(f"unknown tier {name!r}")

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "verdict": self.verdict.value,
            "tiers": [tier.to_jcs_dict() for tier in self.tiers],
            "merkle_root": self.merkle_root,
            "quarantined": list(self.quarantined),
            "reasons": list(self.reasons),
        }


def synthesize_verdict(tiers: Sequence[TierReport]) -> VerificationEpistemicState:
    """BLOCKED > VIOLATED > UNOBSERVED (mandatory) > PARTIAL > PASS."""
    by_name = {tier.tier: tier.state for tier in tiers}
    if any(state is VerificationEpistemicState.BLOCKED for state in by_name.values()):
        return VerificationEpistemicState.BLOCKED
    if any(state is VerificationEpistemicState.VIOLATED for state in by_name.values()):
        return VerificationEpistemicState.VIOLATED
    if any(by_name.get(name) is not VerificationEpistemicState.PASS for name in _MANDATORY_TIERS):
        return VerificationEpistemicState.UNOBSERVED
    if by_name.get(TIER_PHYSICAL) is not VerificationEpistemicState.PASS:
        return VerificationEpistemicState.PARTIAL
    return VerificationEpistemicState.PASS


@dataclass(frozen=True)
class FederationArtifactPassport:
    """The signed, self-describing record of one verified artifact."""

    identity: Mapping[str, object] = field(compare=False)
    inputs: Mapping[str, object] = field(compare=False)
    plan: Mapping[str, object] = field(compare=False)
    execution: Mapping[str, object] = field(compare=False)
    verification: Mapping[str, object] = field(compare=False)
    provenance: Mapping[str, object] = field(compare=False)
    release: Mapping[str, object] = field(compare=False)
    passport_digest: str = ""
    passport_version: str = "2.0"

    def __post_init__(self) -> None:
        for name in (
            "identity",
            "inputs",
            "plan",
            "execution",
            "verification",
            "provenance",
            "release",
        ):
            value = getattr(self, name)
            if not isinstance(value, Mapping):
                raise TypeError(f"passport {name} must be a mapping")
            object.__setattr__(self, name, MappingProxyType(dict(value)))
        if not self.passport_digest:
            object.__setattr__(self, "passport_digest", canonical_digest(self.signed_payload()))

    def signed_payload(self) -> dict[str, object]:
        """The exact bytes the release signature covers (JCS-canonicalised)."""
        return {
            "passport_version": self.passport_version,
            "identity": jsonable_value(self.identity),
            "inputs": jsonable_value(self.inputs),
            "plan": jsonable_value(self.plan),
            "execution": jsonable_value(self.execution),
            "verification": jsonable_value(self.verification),
            "provenance": jsonable_value(self.provenance),
        }

    def to_jcs_dict(self) -> dict[str, object]:
        payload = self.signed_payload()
        payload["release"] = jsonable_value(self.release)
        payload["passport_digest"] = self.passport_digest
        return payload


@dataclass(frozen=True)
class VerifiedArtifactBundle:
    """The sealed promotion: the only carrier of ``VERIFIED_ARTIFACT``."""

    artifact_path: str
    artifact_digest: str
    artifact_size_bytes: int
    verdict: VerificationEpistemicState
    passport: FederationArtifactPassport
    output_class: EngineOutputClass = EngineOutputClass.VERIFIED_ARTIFACT
    execution_id: str = ""
    engine_id: str = ""

    def __post_init__(self) -> None:
        if self.output_class is not EngineOutputClass.VERIFIED_ARTIFACT:
            raise ValueError("a VerifiedArtifactBundle is always a VERIFIED_ARTIFACT")
        if self.verdict is not VerificationEpistemicState.PASS:
            raise ValueError("an artifact can only be sealed on a PASS verdict")
        for attribute in ("artifact_path", "artifact_digest", "execution_id", "engine_id"):
            if not getattr(self, attribute):
                raise ValueError(f"{attribute} must be non-empty")
        if self.artifact_size_bytes <= 0:
            raise ValueError("a verified artifact must be non-empty")

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "output_class": self.output_class.value,
            "artifact_path": self.artifact_path,
            "artifact_digest": self.artifact_digest,
            "artifact_size_bytes": self.artifact_size_bytes,
            "verdict": self.verdict.value,
            "execution_id": self.execution_id,
            "engine_id": self.engine_id,
            "passport": self.passport.to_jcs_dict(),
        }


def artifact_kind(payload: bytes) -> str:
    """Classify a candidate by its leading bytes and shape."""
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if payload.startswith(b"RIFF"):
        return "WAV"
    stripped = payload.lstrip()
    if stripped.startswith(b"{"):
        return "JSON"
    if stripped.startswith(b"[Script Info]") or b"Dialogue:" in payload:
        return "ASS"
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return "UNKNOWN"
    if " --> " in text and text.lstrip()[:1].isdigit():
        return "SRT"
    return "UNKNOWN"


def srt_timestamp_to_fraction(text: str) -> Fraction:
    """Parse an SRT ``HH:MM:SS,mmm`` stamp back into exact seconds."""
    stamp = text.strip()
    clock, _, milliseconds = stamp.partition(",") if "," in stamp else stamp.partition(".")
    hours, minutes, seconds = clock.split(":")
    total_ms = int(milliseconds) if milliseconds else 0
    return Fraction(int(hours) * 3600 + int(minutes) * 60 + int(seconds)) + Fraction(total_ms, 1000)


def srt_cue_pairs(payload: bytes) -> tuple[tuple[Fraction, Fraction], ...]:
    """Every cue interval in an SRT track, in file order."""
    text = payload.decode("utf-8")
    pairs: list[tuple[Fraction, Fraction]] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if " --> " not in line:
            continue
        start, _, end = line.partition(" --> ")
        pairs.append((srt_timestamp_to_fraction(start), srt_timestamp_to_fraction(end)))
    return tuple(pairs)


def _validate_container(kind: str, payload: bytes) -> tuple[int, str]:
    """Re-parse the container; returns ``(entropy_size, check_name)``."""
    if kind == "PNG":
        image = decode_rgb_png(payload)
        return len(image.rows), f"png:{image.width}x{image.height}"
    if kind == "WAV":
        rate, channels, width, frames = parse_wav_header(payload)
        wav = decode_pcm_wav(payload)
        if wav.frame_count != frames:
            raise ValueError(
                "WAV header and payload disagree on frame count"
            )  # pragma: no cover - defensive: unreachable by construction
        return frames, f"wav:{rate}Hz/{channels}ch/{width * 8}bit"
    if kind == "JSON":
        document = json.loads(payload.decode("utf-8"))
        if not isinstance(document, dict):
            raise ValueError(
                "JSON artifact must be an object"
            )  # pragma: no cover - defensive: unreachable by construction
        if "OTIO_SCHEMA" in document and not isinstance(document["OTIO_SCHEMA"], str):
            raise ValueError("OTIO_SCHEMA must be a string")
        return len(document), "json:object"
    if kind == "SRT":
        pairs = srt_cue_pairs(payload)
        if not pairs:
            raise ValueError("SRT track declares no cues")
        for start, end in pairs:
            if end <= start:
                raise ValueError("SRT cue has a non-positive duration")
        return len(pairs), "srt:track"
    if kind == "ASS":
        text = payload.decode("utf-8")
        if "[Events]" not in text or "Dialogue:" not in text:
            raise ValueError("ASS track is missing its events section")
        return text.count("Dialogue:"), "ass:track"
    raise ValueError(
        "unrecognised artifact container"
    )  # pragma: no cover - defensive: unreachable by construction


def _duration_of(kind: str, payload: bytes) -> tuple[Fraction | None, int | None, int | None]:
    """Best-effort ``(duration, frame_count, sample_rate)`` from real bytes."""
    if kind == "WAV":
        wav = decode_pcm_wav(payload)
        return Fraction(wav.frame_count, wav.sample_rate), wav.frame_count, wav.sample_rate
    if kind == "JSON":
        document = json.loads(payload.decode("utf-8"))
        for key in ("duration", "total_duration", "compiled_duration"):
            value = document.get(key)
            if isinstance(value, str) and "/" in value:
                return fraction_from_text(value), None, None
        for key in ("frame_count", "audio_frame_count"):
            value = document.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return None, value, None
    if kind == "SRT":
        pairs = srt_cue_pairs(payload)
        if pairs:
            return pairs[-1][1], len(pairs), None
    return None, None, None


class IndependentMasterVerifier:
    """Runs the three independent tiers and seals a passport on unanimity."""

    def __init__(self, keyring: KeyProvider, *, signing_key_id: str | None = None) -> None:
        if not callable(getattr(keyring, "key", None)) or not isinstance(
            getattr(keyring, "active_key_id", None), str
        ):
            raise TypeError("keyring must satisfy the KeyProvider protocol")
        self._keyring = keyring
        self._signing_key_id = signing_key_id or keyring.active_key_id
        # Fail early if the signing key is absent from the ring.
        keyring.key(self._signing_key_id)

    @property
    def signing_key_id(self) -> str:
        return self._signing_key_id

    # -- tier 1 ------------------------------------------------------------ #

    def _tier_integrity(
        self, request: EngineExecutionRequest, result: EngineExecutionResult
    ) -> tuple[TierReport, bytes | None, str]:
        checks: list[str] = []
        if (  # pragma: no cover - the EngineExecutionResult lock forbids this state
            result.candidate_artifact_path is None or result.candidate_artifact_digest is None
        ):
            return (
                TierReport(
                    TIER_INTEGRITY,
                    VerificationEpistemicState.VIOLATED,
                    tuple(checks),
                    ("candidate_artifact_missing",),
                ),
                None,
                "UNKNOWN",
            )
        try:
            resolved = authorize_regular_file(
                result.candidate_artifact_path, request.staging_output_dir
            )
            payload = read_regular_file(resolved)
        except (OSError, ValueError) as exc:
            return (
                TierReport(
                    TIER_INTEGRITY,
                    VerificationEpistemicState.VIOLATED,
                    tuple(checks),
                    (f"unreadable_candidate:{exc}",),
                ),
                None,
                "UNKNOWN",
            )
        checks.append("path_proof")
        diagnostics: list[str] = []
        if len(payload) != result.candidate_size_bytes:
            diagnostics.append(f"size_mismatch:{len(payload)}!={result.candidate_size_bytes}")
        else:
            checks.append("size")
        actual_digest = sha256_hex(payload)
        if not digest_matches(actual_digest, result.candidate_artifact_digest):
            diagnostics.append("sha256_mismatch")
        else:
            checks.append("sha256")
        kind = artifact_kind(payload)
        if kind == "UNKNOWN":
            diagnostics.append("unrecognised_container")
        else:
            try:
                _validate_container(kind, payload)
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                diagnostics.append(f"container_invalid:{exc}")
            else:
                checks.append(f"container:{kind}")
        state = (
            VerificationEpistemicState.PASS
            if not diagnostics
            else VerificationEpistemicState.VIOLATED
        )
        return (
            TierReport(TIER_INTEGRITY, state, tuple(checks), tuple(diagnostics)),
            payload,
            kind,
        )

    # -- tier 2 ------------------------------------------------------------ #

    def _tier_semantic(
        self,
        payload: bytes,
        kind: str,
        context: MasterVerificationContext,
    ) -> TierReport:
        checks: list[str] = []
        diagnostics: list[str] = []
        duration, frame_count, _sample_rate = _duration_of(kind, payload)

        if context.expected_duration is not None:
            if duration is None:
                diagnostics.append("duration_unobserved")
            elif duration != context.expected_duration:
                diagnostics.append(
                    f"duration_not_conserved:{fraction_from_text(str(duration))}"
                    f"!={context.expected_duration}"
                )
            else:
                checks.append("rational_duration_conservation")

        if context.expected_audio_samples is not None:
            if kind != "WAV":
                diagnostics.append("audio_samples_unobserved")
            elif frame_count != context.expected_audio_samples:
                diagnostics.append(
                    f"sample_lock_violated:{frame_count}!={context.expected_audio_samples}"
                )
            else:
                checks.append("audio_sample_lock")

        if context.expected_loudness_lufs is not None:
            if kind != "WAV":
                diagnostics.append("loudness_unobserved")
            else:
                wav = decode_pcm_wav(payload)
                channels = [
                    [value / 32768.0 for value in wav.channel_samples(index)]
                    for index in range(wav.channels)
                ]
                measured, _ = bs1770_loudness(channels, wav.sample_rate)
                if abs(measured - context.expected_loudness_lufs) > (
                    context.loudness_tolerance_lu + 1e-9
                ):
                    diagnostics.append(
                        f"loudness_out_of_tolerance:{measured:.3f}"
                        f"!={context.expected_loudness_lufs:.3f}"
                    )
                else:
                    checks.append("loudness_target")

        if context.expected_caption_cues is not None or context.caption_cues:
            if kind not in ("SRT", "ASS"):
                diagnostics.append("caption_cues_unobserved")
            else:
                text = payload.decode("utf-8")
                cue_count = text.count(" --> ")
                expected = (
                    context.expected_caption_cues
                    if context.expected_caption_cues is not None
                    else len(context.caption_cues)
                )
                if cue_count != expected:
                    diagnostics.append(f"caption_cue_count:{cue_count}!={expected}")
                elif not text.strip():
                    diagnostics.append(
                        "caption_track_empty"
                    )  # pragma: no cover - defensive: unreachable by construction
                else:
                    checks.append("caption_cues_present")
                for index in range(1, len(context.caption_cues)):
                    if context.caption_cues[index][0] < context.caption_cues[index - 1][1]:
                        diagnostics.append(f"caption_cue_{index}_overlaps_previous")
                        break
                else:
                    if context.caption_cues:
                        checks.append("caption_cues_non_overlapping")

        if diagnostics:
            state = VerificationEpistemicState.VIOLATED
        elif checks:
            state = VerificationEpistemicState.PASS
        else:
            state = VerificationEpistemicState.UNOBSERVED
        return TierReport(TIER_SEMANTIC, state, tuple(checks), tuple(diagnostics))

    # -- tier 3 ------------------------------------------------------------ #

    def _tier_physical(self, context: MasterVerificationContext) -> tuple[TierReport, str | None]:
        if not context.tier3_checks:
            return (
                TierReport(
                    TIER_PHYSICAL,
                    VerificationEpistemicState.UNOBSERVED,
                    (),
                    ("no_tier3_checks_declared",),
                ),
                None,
            )
        checks: list[str] = []
        diagnostics: list[str] = []
        states: list[VerificationEpistemicState] = []
        merkle_root: str | None = None
        for check in context.tier3_checks:
            outcome = check.adapter.execute(check.request)
            states.append(outcome.epistemic_verdict)
            checks.append(f"{check.name}:{outcome.epistemic_verdict.value}")
            candidate_root = outcome.evidence_payload.get("merkle_root")
            if isinstance(candidate_root, str):
                merkle_root = candidate_root
            if outcome.epistemic_verdict is not VerificationEpistemicState.PASS:
                diagnostics.extend(f"{check.name}:{item}" for item in outcome.diagnostics)
        if any(state is VerificationEpistemicState.BLOCKED for state in states):
            state = VerificationEpistemicState.BLOCKED
        elif any(state is VerificationEpistemicState.VIOLATED for state in states):
            state = VerificationEpistemicState.VIOLATED
        elif any(state is VerificationEpistemicState.UNOBSERVED for state in states):
            state = VerificationEpistemicState.UNOBSERVED
        else:
            state = VerificationEpistemicState.PASS
        return (
            TierReport(TIER_PHYSICAL, state, tuple(checks), tuple(diagnostics)),
            merkle_root,
        )

    # -- orchestration ----------------------------------------------------- #

    def verify(
        self,
        request: EngineExecutionRequest,
        result: EngineExecutionResult,
        context: MasterVerificationContext,
    ) -> MasterVerificationReport:
        """Run all three tiers and synthesize the five-state verdict."""
        if not isinstance(request, EngineExecutionRequest):
            raise TypeError("request must be an EngineExecutionRequest")
        if not isinstance(result, EngineExecutionResult):
            raise TypeError("result must be an EngineExecutionResult")
        if not isinstance(context, MasterVerificationContext):
            raise TypeError("context must be a MasterVerificationContext")
        if result.status is not ExecutionStatus.SUCCEEDED:
            report = MasterVerificationReport(
                verdict=VerificationEpistemicState.BLOCKED,
                tiers=(
                    TierReport(
                        TIER_INTEGRITY,
                        VerificationEpistemicState.BLOCKED,
                        (),
                        (f"candidate_status:{result.status.value}",),
                    ),
                    TierReport(TIER_SEMANTIC, VerificationEpistemicState.UNOBSERVED),
                    TierReport(TIER_PHYSICAL, VerificationEpistemicState.UNOBSERVED),
                ),
                reasons=(f"candidate_status:{result.status.value}",),
            )
            return report
        integrity, payload, kind = self._tier_integrity(request, result)
        if payload is None or kind == "UNKNOWN":
            semantic = TierReport(TIER_SEMANTIC, VerificationEpistemicState.UNOBSERVED)
        elif integrity.state is not VerificationEpistemicState.PASS:
            # Unproven bytes carry no trustworthy semantics; do not parse them.
            semantic = TierReport(
                TIER_SEMANTIC,
                VerificationEpistemicState.UNOBSERVED,
                (),
                ("integrity_not_proven",),
            )
        else:
            semantic = self._tier_semantic(payload, kind, context)
        physical, merkle_root = self._tier_physical(context)
        tiers = (integrity, semantic, physical)
        verdict = synthesize_verdict(tiers)
        quarantined = tuple(f"{tier.tier}:{item}" for tier in tiers for item in tier.diagnostics)
        return MasterVerificationReport(
            verdict=verdict,
            tiers=tiers,
            merkle_root=merkle_root,
            quarantined=quarantined,
            reasons=tuple(f"{tier.tier}:{item}" for tier in tiers for item in tier.diagnostics),
        )

    # -- promotion --------------------------------------------------------- #

    def promote_to_verified_artifact(
        self,
        request: EngineExecutionRequest,
        result: EngineExecutionResult,
        report: MasterVerificationReport,
    ) -> VerifiedArtifactBundle:
        """Seal the passport. This is the only constructor of ``VERIFIED_ARTIFACT``."""
        if not isinstance(report, MasterVerificationReport):
            raise TypeError("report must be a MasterVerificationReport")
        if report.verdict is not VerificationEpistemicState.PASS:
            error = FederationVerificationError(
                f"refusing to promote a {report.verdict.value} candidate: "
                + "; ".join(report.reasons)
            )
            error.report = report  # type: ignore[attr-defined]
            raise error
        if (  # pragma: no cover - the EngineExecutionResult lock forbids this state
            result.candidate_artifact_path is None or result.candidate_artifact_digest is None
        ):
            raise FederationVerificationError("a PASS report without a candidate cannot be sealed")
        key = self._keyring.key(self._signing_key_id)
        blank_passport = FederationArtifactPassport(
            identity={
                "execution_id": result.execution_id,
                "engine_id": result.engine_id,
                "engine_version": result.engine_version,
                "artifact_digest": result.candidate_artifact_digest,
                "artifact_size_bytes": result.candidate_size_bytes,
                "project_id": request.project_id,
                "tenant_id": request.tenant_id,
                "base_revision_id": request.base_revision_id,
            },
            inputs={
                "asset_digests": list(request.input_asset_digests),
                "asset_count": len(request.input_asset_digests),
                "authorized_asset_root": request.authorized_asset_root,
            },
            plan={
                "operation_id": request.operation_id,
                "parameters_digest": request.parameters_digest,
                "timebase": request.timebase.to_jcs_dict(),
                "color_profile": request.color_profile.to_jcs_dict(),
                "output_class": request.output_class.value,
                "idempotency_key": request.idempotency_key,
                "fencing_epoch": request.fencing_epoch,
            },
            execution=result.to_jcs_dict(),
            verification=report.to_jcs_dict(),
            provenance={
                "merkle_root": report.merkle_root,
                "leaf_hash": sha256_hex(result.candidate_artifact_digest.encode("utf-8")),
                "jcs": "RFC8785",
            },
            release={},
        )
        signature = hmac_sha256_hex(
            key.material,
            canonical_bytes_of(blank_passport.signed_payload()),
        )
        passport = replace(
            blank_passport,
            release={
                "key_id": key.key_id,
                "algorithm": "HMAC-SHA256",
                "signature": signature,
                "signed_digest": blank_passport.passport_digest,
            },
        )
        return VerifiedArtifactBundle(
            artifact_path=result.candidate_artifact_path,
            artifact_digest=result.candidate_artifact_digest,
            artifact_size_bytes=result.candidate_size_bytes,
            verdict=report.verdict,
            passport=passport,
            execution_id=result.execution_id,
            engine_id=result.engine_id,
        )

    def verify_and_seal(
        self,
        request: EngineExecutionRequest,
        result: EngineExecutionResult,
        context: MasterVerificationContext,
    ) -> VerifiedArtifactBundle:
        """Verify the candidate and promote it, or fail closed."""
        report = self.verify(request, result, context)
        return self.promote_to_verified_artifact(request, result, report)


def canonical_bytes_of(payload: Mapping[str, object]) -> bytes:
    """RFC 8785 bytes of a passport payload (single canonicalisation point)."""
    return jcs_bytes(jsonable_value(payload))


def verify_passport_signature(passport: FederationArtifactPassport, keyring: KeyProvider) -> bool:
    """Re-verify a passport's HMAC against the key it names (constant time)."""
    key_id = passport.release.get("key_id")
    signature = passport.release.get("signature")
    if not isinstance(key_id, str) or not isinstance(signature, str):
        return False
    try:
        key = keyring.key(key_id)
    except ValueError:
        return False
    expected = hmac_sha256_hex(key.material, canonical_bytes_of(passport.signed_payload()))
    return digest_matches(expected, signature)
