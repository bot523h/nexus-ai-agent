"""AST-isolated independent L4 trial & canary verifier (Deliverable D6).

Recomputes SHA-256 output/receipt uniqueness, Wald SPRT log-likelihood ratio,
exact 1-D Wasserstein-1 & two-sample Kolmogorov-Smirnov latency shift, multi-window
SRE burn rates, and JCGM 100:2008 GUM expanded uncertainty directly from raw trial
and canary records without importing ``l4_certification_orchestrator``.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
    ReplayTrialMeasurement,
    compute_gum_uncertainty,
    kahan_neumaier_sum,
)
from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
    CanaryBurnRateWindowSummary,
    CanaryDecision,
    WaldSPRTConfig,
    evaluate_latency_distribution_shift,
    evaluate_wald_sprt,
)

__all__ = [
    "IndependentVerificationReport",
    "verify_independent_l4_trial_evidence",
]


def _is_valid_sha256_hex(value: str) -> bool:
    if len(value) != 64:
        return False
    return all(ch in "0123456789abcdef" for ch in value)


@dataclass(frozen=True)
class IndependentVerificationReport:
    """Non-circular verification verdict recomputed strictly from raw trial & canary inputs."""

    verdict: str
    reasons: tuple[str, ...]
    recomputed_w1_ms: float
    recomputed_sprt_llr: float
    recomputed_canary_gum_u_ms: float
    recomputed_trial_gum_u_ms: float
    unique_output_hashes: tuple[str, ...]
    unique_receipt_hashes: tuple[str, ...]


def verify_independent_l4_trial_evidence(
    *,
    trials: Sequence[ReplayTrialMeasurement],
    min_required_trials: int,
    zero_resource_leaks: bool,
    real_runtime_handler_invoked: bool,
    authority_bridge_verified: bool,
    atomic_publish_verified: bool,
    stage_disk_verified: bool,
    canary_observations: int,
    canary_failures: int,
    baseline_latencies_ms: Sequence[float],
    canary_latencies_ms: Sequence[float],
    burn_windows: Sequence[CanaryBurnRateWindowSummary],
    telemetry_stale: bool,
    slo_target_p95_ms: float,
    sprt_config: WaldSPRTConfig | None = None,
    max_relative_w1_shift: float = 0.25,
    ks_alpha: float = 0.01,
) -> IndependentVerificationReport:
    """Independently recompute replay determinism, W1/KS, SPRT, burn rate, and GUM."""
    violated_reasons: list[str] = []
    unobserved_reasons: list[str] = []

    effective_min_trials = max(3, min_required_trials)
    if len(trials) < effective_min_trials:
        unobserved_reasons.append("INSUFFICIENT_REPLAY_TRIALS")

    out_hashes: list[str] = []
    rec_hashes: list[str] = []
    trial_latencies_ms: list[float] = []
    for trial in trials:
        if not trial.succeeded:
            violated_reasons.append("TRIAL_EXECUTION_FAILED")
        if not _is_valid_sha256_hex(trial.output_artifact_sha256):
            violated_reasons.append("INVALID_OUTPUT_SHA256")
        else:
            out_hashes.append(trial.output_artifact_sha256)
        if not _is_valid_sha256_hex(trial.receipt_jcs_sha256):
            violated_reasons.append("INVALID_RECEIPT_SHA256")
        else:
            rec_hashes.append(trial.receipt_jcs_sha256)
        trial_latencies_ms.append(float(trial.latency_ns) / 1_000_000.0)

    unique_out = tuple(dict.fromkeys(out_hashes))
    unique_rec = tuple(dict.fromkeys(rec_hashes))
    if len(trials) > 0 and (len(unique_out) != 1 or len(unique_rec) != 1):
        violated_reasons.append("NON_DETERMINISTIC_REPLAY_HASH_DRIFT")

    if not zero_resource_leaks:
        violated_reasons.append("RESOURCE_LEAK_DETECTED")
    if not real_runtime_handler_invoked or not authority_bridge_verified:
        violated_reasons.append("RUNTIME_HANDLER_OR_AUTHORITY_UNVERIFIED")
    if not atomic_publish_verified or not stage_disk_verified:
        violated_reasons.append("ATOMIC_PUBLISH_OR_STAGE_UNVERIFIED")

    sprt = evaluate_wald_sprt(
        observations=canary_observations,
        failures=canary_failures,
        config=sprt_config or WaldSPRTConfig(),
    )
    if sprt.decision == CanaryDecision.ABORT_REGRESSION:
        violated_reasons.append("SPRT_REJECT_H0")
    elif sprt.decision != CanaryDecision.PROMOTE_CANARY:
        unobserved_reasons.append("SPRT_INCONCLUSIVE")

    lat_shift = evaluate_latency_distribution_shift(
        baseline_latencies_ms,
        canary_latencies_ms,
        max_relative_w1_shift=max_relative_w1_shift,
        ks_alpha=ks_alpha,
    )
    if lat_shift.regression_detected:
        violated_reasons.append("LATENCY_SHIFT_REGRESSION")
    elif lat_shift.insufficient_samples:
        unobserved_reasons.append("LATENCY_INSUFFICIENT_SAMPLES")

    if telemetry_stale:
        violated_reasons.append("TELEMETRY_WINDOW_STALE")
    if len(burn_windows) != 2:
        unobserved_reasons.append("MISSING_DUAL_BURN_WINDOWS")
    else:
        for w in burn_windows:
            if w.total <= 0:
                unobserved_reasons.append(f"ZERO_OBSERVATION_WINDOW_{w.label}")
            else:
                limit = 14.4 if w.label == "short_1h" else 6.0
                if w.burn_rate >= limit:
                    violated_reasons.append(f"BURN_RATE_EXCEEDED_{w.label}")

    gum_canary = compute_gum_uncertainty(
        canary_latencies_ms,
        threshold=slo_target_p95_ms,
        threshold_direction="MAX",
    )
    gum_trial = compute_gum_uncertainty(
        trial_latencies_ms,
        threshold=slo_target_p95_ms,
        threshold_direction="MAX",
    )
    canary_mean = (
        kahan_neumaier_sum(canary_latencies_ms) / float(len(canary_latencies_ms))
        if len(canary_latencies_ms) > 0
        else math.inf
    )
    trial_mean = (
        kahan_neumaier_sum(trial_latencies_ms) / float(len(trial_latencies_ms))
        if len(trial_latencies_ms) > 0
        else math.inf
    )

    if gum_canary.epistemic_state == "VIOLATED" or (
        canary_mean + gum_canary.expanded_uncertainty > slo_target_p95_ms
    ):
        violated_reasons.append("CANARY_GUM_SLO_VIOLATED")
    elif gum_canary.sample_count < 3 or gum_canary.expanded_uncertainty <= 0.0:
        unobserved_reasons.append("CANARY_GUM_ZERO_JITTER_OR_UNDERSAMPLED")
    elif gum_canary.epistemic_state != "PASS":
        unobserved_reasons.append("CANARY_GUM_STRADDLES_SLO")

    if gum_trial.epistemic_state == "VIOLATED" or (
        trial_mean + gum_trial.expanded_uncertainty > slo_target_p95_ms
    ):
        violated_reasons.append("TRIAL_GUM_SLO_VIOLATED")
    elif gum_trial.sample_count < 3:
        unobserved_reasons.append("TRIAL_GUM_UNDERSAMPLED")

    if violated_reasons:
        verdict = "VIOLATED"
        reasons = tuple(violated_reasons + unobserved_reasons)
    elif unobserved_reasons:
        verdict = "UNOBSERVED"
        reasons = tuple(unobserved_reasons)
    else:
        verdict = "PASS"
        reasons = ("INDEPENDENT_VERIFIER_ALL_CHECKS_PASSED",)

    return IndependentVerificationReport(
        verdict=verdict,
        reasons=reasons,
        recomputed_w1_ms=lat_shift.w1_distance_ms,
        recomputed_sprt_llr=sprt.log_likelihood_ratio,
        recomputed_canary_gum_u_ms=gum_canary.expanded_uncertainty,
        recomputed_trial_gum_u_ms=gum_trial.expanded_uncertainty,
        unique_output_hashes=unique_out,
        unique_receipt_hashes=unique_rec,
    )
