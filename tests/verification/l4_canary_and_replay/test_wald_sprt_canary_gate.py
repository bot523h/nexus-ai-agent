"""Wave 8 — Property & Statistical Invariant Tests for WaldSPRTCanaryGate."""

from __future__ import annotations

import math

import pytest

from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
    CanaryDecision,
    WaldSPRTCanaryGate,
    WaldSPRTConfig,
    evaluate_latency_distribution_shift,
    evaluate_multi_window_burn_rate,
    evaluate_wald_sprt,
    evaluate_wald_sprt_stream,
    kolmogorov_smirnov_two_sample,
    wasserstein_1_distance,
)


def test_wald_sprt_thresholds_and_exact_log_likelihood_decisions() -> None:
    cfg = WaldSPRTConfig(p0=0.005, p1=0.05, alpha=0.01, beta=0.01, min_observations=30)
    expected_a = math.log((1.0 - 0.01) / 0.01)
    expected_b = math.log(0.01 / (1.0 - 0.01))
    assert cfg.upper_boundary_a == pytest.approx(expected_a, rel=1e-12)
    assert cfg.lower_boundary_b == pytest.approx(expected_b, rel=1e-12)

    # 1. Zero observations -> CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE
    res_zero = evaluate_wald_sprt(observations=0, failures=0, config=cfg)
    assert res_zero.decision == CanaryDecision.CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE
    assert res_zero.log_likelihood_ratio == 0.0

    # 2. Sufficiently many clean observations -> PROMOTE_CANARY
    res_promote = evaluate_wald_sprt(observations=120, failures=0, config=cfg)
    assert res_promote.log_likelihood_ratio <= cfg.lower_boundary_b
    assert res_promote.decision == CanaryDecision.PROMOTE_CANARY
    assert res_promote.to_dict()["decision"] == "PROMOTE_CANARY"

    # 3. Clean observations crossing B, but fewer than min_observations -> CONTINUE
    cfg_strict_min = WaldSPRTConfig(p0=0.01, p1=0.30, alpha=0.05, beta=0.05, min_observations=50)
    res_under_min = evaluate_wald_sprt(observations=15, failures=0, config=cfg_strict_min)
    assert res_under_min.log_likelihood_ratio <= cfg_strict_min.lower_boundary_b
    assert res_under_min.decision == CanaryDecision.CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE

    # 4. Elevated failure rate -> ABORT_REGRESSION
    res_abort = evaluate_wald_sprt(observations=40, failures=6, config=cfg)
    assert res_abort.log_likelihood_ratio >= cfg.upper_boundary_a
    assert res_abort.decision == CanaryDecision.ABORT_REGRESSION


def test_wald_sprt_config_and_input_validation_errors() -> None:
    with pytest.raises(ValueError):
        WaldSPRTConfig(p0=0.05, p1=0.01)
    with pytest.raises(ValueError):
        WaldSPRTConfig(alpha=0.5)
    with pytest.raises(ValueError):
        WaldSPRTConfig(beta=0.0)
    with pytest.raises(ValueError):
        WaldSPRTConfig(min_observations=0)
    with pytest.raises(TypeError):
        WaldSPRTConfig(p0=True)  # type: ignore[arg-type]

    cfg = WaldSPRTConfig()
    with pytest.raises(ValueError):
        evaluate_wald_sprt(observations=5, failures=6, config=cfg)
    with pytest.raises(TypeError):
        evaluate_wald_sprt(observations=True, failures=0, config=cfg)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        evaluate_wald_sprt(observations=5, failures=0, config="bad")  # type: ignore[arg-type]


def test_wald_sprt_sequential_stream_early_stopping() -> None:
    cfg = WaldSPRTConfig(p0=0.005, p1=0.08, alpha=0.01, beta=0.01, min_observations=10)
    burst_stream = [True, True, True, True, True] + [False] * 45
    res_burst = evaluate_wald_sprt_stream(burst_stream, cfg)
    assert res_burst.decision == CanaryDecision.ABORT_REGRESSION
    assert res_burst.observations < 50

    res_empty = evaluate_wald_sprt_stream([], cfg)
    assert res_empty.decision == CanaryDecision.CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE

    clean_stream = [False] * 120
    res_clean = evaluate_wald_sprt_stream(clean_stream, cfg)
    assert res_clean.decision == CanaryDecision.PROMOTE_CANARY
    assert res_clean.observations >= 10

    with pytest.raises(TypeError):
        evaluate_wald_sprt_stream([1], cfg)  # type: ignore[list-item]


def test_wasserstein_1_metric_axioms_and_translation_invariance() -> None:
    p = [12.0, 15.0, 18.0, 21.0, 24.0, 30.0]
    q = [x + 7.5 for x in p]
    r = [10.0, 14.0, 19.0, 22.0, 29.0, 35.0, 41.0]

    assert wasserstein_1_distance(p, p) == pytest.approx(0.0, abs=1e-12)
    assert wasserstein_1_distance(p, q) == pytest.approx(7.5, rel=1e-12)
    assert wasserstein_1_distance(p, r) == pytest.approx(wasserstein_1_distance(r, p), rel=1e-12)
    assert wasserstein_1_distance(p, r) <= (
        wasserstein_1_distance(p, q) + wasserstein_1_distance(q, r) + 1e-12
    )

    with pytest.raises(ValueError):
        wasserstein_1_distance([], [1.0])
    with pytest.raises(ValueError):
        wasserstein_1_distance([-1.0], [1.0])
    with pytest.raises(ValueError):
        wasserstein_1_distance([float("nan")], [1.0])


def test_kolmogorov_smirnov_two_sample_statistic_and_critical_values() -> None:
    a = [10.0 + 0.5 * i for i in range(40)]
    b_same = [10.0 + 0.5 * i for i in range(40)]
    b_shifted = [100.0 + 0.5 * i for i in range(40)]

    ks_same = kolmogorov_smirnov_two_sample(a, b_same, alpha=0.01)
    assert ks_same.statistic_d == 0.0
    expected_c = math.sqrt(-0.5 * math.log(0.01 / 2.0))
    assert ks_same.critical_value == pytest.approx(expected_c * math.sqrt(80.0 / 1600.0), rel=1e-4)
    assert ks_same.rejected_null is False
    assert ks_same.asymptotic_p_value == 1.0

    ks_shift = kolmogorov_smirnov_two_sample(a, b_shifted, alpha=0.01)
    assert ks_shift.statistic_d == pytest.approx(1.0, rel=1e-12)
    assert ks_shift.rejected_null is True
    assert ks_shift.asymptotic_p_value < 0.01
    assert ks_shift.to_dict()["rejected_null"] is True

    with pytest.raises(ValueError):
        kolmogorov_smirnov_two_sample(a, b_same, alpha=0.0)


def test_latency_shift_burn_rate_and_integrated_canary_gate() -> None:
    baseline = [20.0 + (i % 5) * 0.4 for i in range(50)]
    canary_good = [20.1 + (i % 5) * 0.4 for i in range(50)]
    canary_bad = [45.0 + (i % 5) * 0.4 for i in range(50)]

    shift_good = evaluate_latency_distribution_shift(
        baseline, canary_good, max_relative_w1_shift=0.25, ks_alpha=0.01
    )
    assert shift_good.regression_detected is False

    shift_bad = evaluate_latency_distribution_shift(
        baseline, canary_bad, max_relative_w1_shift=0.25, ks_alpha=0.01
    )
    assert shift_bad.regression_detected is True
    assert shift_bad.ks_result.rejected_null is True

    slo_clean, windows_clean, gum_clean = evaluate_multi_window_burn_rate(
        short_window_failures=0,
        short_window_total=1000,
        long_window_failures=0,
        long_window_total=6000,
        canary_latencies_ms=canary_good,
    )
    assert slo_clean == "HEALTHY"
    assert len(windows_clean) == 2
    assert gum_clean == "PASS"

    slo_crit, windows_crit, _ = evaluate_multi_window_burn_rate(
        short_window_failures=25,
        short_window_total=200,
        long_window_failures=60,
        long_window_total=1200,
        canary_latencies_ms=canary_bad,
    )
    assert slo_crit in {"CRITICAL_PAGE_BURN", "BUDGET_EXHAUSTED_FREEZE"}
    assert windows_crit[0].burn_rate > 14.4

    gate = WaldSPRTCanaryGate(
        sprt_config=WaldSPRTConfig(p0=0.001, p1=0.02, alpha=0.01, beta=0.01, min_observations=30),
        max_relative_w1_shift=0.25,
    )
    assert gate.sprt_config.min_observations == 30

    # Branch 1: PROMOTE_CANARY
    rep_promote = gate.evaluate(
        operation_id="video.PromoteOp",
        canary_observations=300,
        canary_failures=0,
        baseline_latencies_ms=baseline,
        canary_latencies_ms=canary_good,
        short_window_observations=300,
        long_window_observations=1800,
    )
    assert rep_promote.overall_decision == CanaryDecision.PROMOTE_CANARY
    assert rep_promote.to_dict()["overall_decision"] == "PROMOTE_CANARY"

    # Branch 2: Latency shift forces ABORT_REGRESSION even with 0 failures
    rep_lat_abort = gate.evaluate(
        operation_id="video.LatShiftOp",
        canary_observations=300,
        canary_failures=0,
        baseline_latencies_ms=baseline,
        canary_latencies_ms=canary_bad,
        short_window_observations=300,
        long_window_observations=1800,
    )
    assert rep_lat_abort.overall_decision == CanaryDecision.ABORT_REGRESSION
    assert "LATENCY_DISTRIBUTION_REGRESSION" in rep_lat_abort.reasons

    # Branch 3: Insufficient observations keeps CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE
    rep_continue = gate.evaluate(
        operation_id="video.ContinueOp",
        canary_observations=10,
        canary_failures=0,
        baseline_latencies_ms=baseline[:5],
        canary_latencies_ms=canary_good[:5],
        short_window_observations=10,
        long_window_observations=60,
    )
    assert rep_continue.overall_decision == CanaryDecision.CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE

    # Branch 4: Multi-window burn rate forces ABORT_REGRESSION even when SPRT is inconclusive
    wide_sprt_gate = WaldSPRTCanaryGate(
        sprt_config=WaldSPRTConfig(
            p0=0.01, p1=0.50, alpha=0.0001, beta=0.0001, min_observations=30
        ),
        slo_target=0.9999,
    )
    rep_burn_abort = wide_sprt_gate.evaluate(
        operation_id="video.BurnAbortOp",
        canary_observations=50,
        canary_failures=2,
        baseline_latencies_ms=baseline,
        canary_latencies_ms=canary_good,
        short_window_observations=50,
        long_window_failures=8,
        long_window_observations=300,
    )
    assert rep_burn_abort.overall_decision == CanaryDecision.ABORT_REGRESSION

    # Under-sampled latency arrays trigger LATENCY_INSUFFICIENT_SAMPLES hold
    lat_under = evaluate_latency_distribution_shift(
        [18.0, 18.5, 19.0], [18.1, 18.4, 19.1], min_latency_samples=10
    )
    assert lat_under.insufficient_samples is True
    rep_lat_hold = wide_sprt_gate.evaluate(
        operation_id="video.UnderSampledLat",
        canary_observations=500,
        canary_failures=0,
        baseline_latencies_ms=[18.0, 18.5, 19.0],
        canary_latencies_ms=[18.1, 18.4, 19.1],
        short_window_observations=500,
        long_window_observations=3000,
    )
    assert rep_lat_hold.overall_decision == CanaryDecision.CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE
    assert "LATENCY_INSUFFICIENT_SAMPLES" in rep_lat_hold.reasons


def test_canary_gate_defensive_validators_and_edge_branches() -> None:
    from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
        CanaryGateReport,
        KolmogorovSmirnovResult,
        LatencyShiftReport,
        WaldSPRTResult,
    )

    # SPRT abort branch inside WaldSPRTCanaryGate.evaluate
    gate = WaldSPRTCanaryGate(
        sprt_config=WaldSPRTConfig(p0=0.001, p1=0.05, alpha=0.01, beta=0.01, min_observations=10)
    )
    baseline = [20.0 + i * 0.2 for i in range(25)]
    rep_sprt_abort = gate.evaluate(
        operation_id="video.SprtAbort",
        canary_observations=40,
        canary_failures=10,
        baseline_latencies_ms=baseline,
        canary_latencies_ms=baseline,
        short_window_observations=40,
        long_window_observations=240,
    )
    assert rep_sprt_abort.overall_decision == CanaryDecision.ABORT_REGRESSION
    assert "SPRT_UPPER_BOUNDARY_EXCEEDED" in rep_sprt_abort.reasons

    # Warning burn rate branch (short window burn 3.0x >= 2.0x while 6h budget allowed=6.0 > 3)
    rep_warn = gate.evaluate(
        operation_id="video.WarnBurn",
        canary_observations=1000,
        canary_failures=0,
        baseline_latencies_ms=baseline,
        canary_latencies_ms=baseline,
        short_window_failures=3,
        short_window_total=1000,
        long_window_failures=3,
        long_window_total=6000,
    )
    assert "SLO_BURN_WARNING" in rep_warn.reasons

    # Latency-violated GUM branch inside evaluate_multi_window_burn_rate
    rep_gum_viol = gate.evaluate(
        operation_id="video.GumViolated",
        canary_observations=1000,
        canary_failures=0,
        baseline_latencies_ms=[500.0 + i for i in range(25)],
        canary_latencies_ms=[500.0 + i for i in range(25)],
        short_window_observations=1000,
        long_window_observations=6000,
    )
    assert rep_gum_viol.proof_engine_gum_state == "VIOLATED"
    assert "PROOF_ENGINE_GUM_VIOLATED" in rep_gum_viol.reasons

    # GUM indeterminate straddling latency SLO (249ms +- expanded uncertainty crosses 250ms)
    rep_gum_indet = gate.evaluate(
        operation_id="video.GumIndeterminate",
        canary_observations=1000,
        canary_failures=0,
        baseline_latencies_ms=[240.0 + i for i in range(20)],
        canary_latencies_ms=[240.0 + i for i in range(20)],
        short_window_observations=1000,
        long_window_observations=6000,
    )
    assert rep_gum_indet.proof_engine_gum_state == "UNOBSERVED"
    assert "PROOF_ENGINE_GUM_UNOBSERVED" in rep_gum_indet.reasons
    valid_cgr = CanaryGateReport(
        operation_id="op.ok",
        overall_decision=CanaryDecision.PROMOTE_CANARY,
        sprt=rep_warn.sprt,
        latency_shift=rep_warn.latency_shift,
        slo_burn_state="HEALTHY",
        burn_windows=rep_warn.burn_windows,
        proof_engine_gum_state="PASS",
        reasons=(),
        receipt_jcs_sha256="a" * 64,
        metadata={"plain": 1},
    )
    assert valid_cgr.metadata["plain"] == 1

    # Unequal KS tails where xs finishes before ys and vice versa + tiny D-stat
    ks_tail_y = kolmogorov_smirnov_two_sample([1.0, 2.0, 3.0], [1.0, 2.0, 10.0, 20.0])
    assert 0.0 < ks_tail_y.statistic_d <= 1.0
    ks_tail_x = kolmogorov_smirnov_two_sample([1.0, 2.0, 10.0, 20.0], [1.0, 2.0, 3.0])
    assert ks_tail_x.statistic_d == pytest.approx(ks_tail_y.statistic_d)

    # Validation error branches
    with pytest.raises(TypeError):
        evaluate_wald_sprt_stream([False], config="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        evaluate_wald_sprt(observations=-1, failures=0)
    with pytest.raises(ValueError):
        evaluate_latency_distribution_shift([10.0], [10.0], max_relative_w1_shift=0.0)
    with pytest.raises(ValueError):
        evaluate_latency_distribution_shift([10.0], [10.0], min_latency_samples=0)
    with pytest.raises(ValueError):
        evaluate_multi_window_burn_rate(
            short_window_failures=-1,
            short_window_total=10,
            long_window_failures=0,
            long_window_total=10,
        )
    with pytest.raises(ValueError):
        evaluate_multi_window_burn_rate(
            short_window_failures=11,
            short_window_total=10,
            long_window_failures=0,
            long_window_total=10,
        )
    with pytest.raises(ValueError):
        evaluate_multi_window_burn_rate(
            short_window_failures=0,
            short_window_total=10,
            long_window_failures=11,
            long_window_total=10,
        )
    with pytest.raises(ValueError):
        evaluate_multi_window_burn_rate(
            short_window_failures=0,
            short_window_total=10,
            long_window_failures=0,
            long_window_total=60,
            latency_slo_p95_ms=0.0,
        )
    with pytest.raises(TypeError):
        WaldSPRTCanaryGate(sprt_config="bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        gate.evaluate(
            operation_id="  ",
            canary_observations=10,
            canary_failures=0,
            baseline_latencies_ms=[10.0],
            canary_latencies_ms=[10.0],
        )

    # Dataclass __post_init__ checks
    for bad_sprt in (
        {"observations": -1},
        {"failures": 5, "observations": 2},
        {"min_observations": 0},
        {"decision": "BAD"},
    ):
        kw = {
            "observations": 10,
            "failures": 0,
            "empirical_failure_rate": 0.0,
            "log_likelihood_ratio": -1.0,
            "upper_boundary_a": 4.0,
            "lower_boundary_b": -4.0,
            "min_observations": 5,
            "decision": CanaryDecision.CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE,
        }
        kw.update(bad_sprt)
        with pytest.raises((TypeError, ValueError)):
            WaldSPRTResult(**kw)  # type: ignore[arg-type]

    for bad_ks in (
        {"statistic_d": 1.5},
        {"critical_value": 0.0},
        {"asymptotic_p_value": 1.5},
        {"alpha": 1.0},
        {"n_baseline": 0},
        {"m_canary": 0},
        {"rejected_null": "no"},
    ):
        kw_ks = {
            "statistic_d": 0.1,
            "critical_value": 0.3,
            "asymptotic_p_value": 0.5,
            "alpha": 0.01,
            "n_baseline": 10,
            "m_canary": 10,
            "rejected_null": False,
        }
        kw_ks.update(bad_ks)
        with pytest.raises((TypeError, ValueError)):
            KolmogorovSmirnovResult(**kw_ks)  # type: ignore[arg-type]

    valid_ks = kolmogorov_smirnov_two_sample([10.0] * 10, [10.0] * 10)
    with pytest.raises(ValueError):
        LatencyShiftReport(
            baseline_mean_ms=-1.0,
            canary_mean_ms=10.0,
            w1_distance_ms=0.0,
            relative_w1_shift=0.0,
            max_relative_w1_shift=0.25,
            ks_result=valid_ks,
            insufficient_samples=False,
            regression_detected=False,
        )
    with pytest.raises(TypeError):
        LatencyShiftReport(
            baseline_mean_ms=10.0,
            canary_mean_ms=10.0,
            w1_distance_ms=0.0,
            relative_w1_shift=0.0,
            max_relative_w1_shift=0.25,
            ks_result="bad",  # type: ignore[arg-type]
            insufficient_samples=False,
            regression_detected=False,
        )
    with pytest.raises(ValueError):
        CanaryGateReport(
            operation_id="",
            overall_decision=CanaryDecision.PROMOTE_CANARY,
            sprt=rep_warn.sprt,
            latency_shift=rep_warn.latency_shift,
            slo_burn_state="HEALTHY",
            burn_windows=rep_warn.burn_windows,
            proof_engine_gum_state="PASS",
            reasons=(),
            receipt_jcs_sha256="a" * 64,
            metadata={},
        )
    for bad_cgr in (
        {"overall_decision": "BAD"},
        {"sprt": "BAD"},
        {"latency_shift": "BAD"},
    ):
        cgr_kw = {
            "operation_id": "op.ok",
            "overall_decision": CanaryDecision.PROMOTE_CANARY,
            "sprt": rep_warn.sprt,
            "latency_shift": rep_warn.latency_shift,
            "slo_burn_state": "HEALTHY",
            "burn_windows": rep_warn.burn_windows,
            "proof_engine_gum_state": "PASS",
            "reasons": (),
            "receipt_jcs_sha256": "a" * 64,
            "metadata": {},
        }
        cgr_kw.update(bad_cgr)
        with pytest.raises((TypeError, ValueError)):
            CanaryGateReport(**cgr_kw)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        LatencyShiftReport(
            baseline_mean_ms=10.0,
            canary_mean_ms=10.0,
            w1_distance_ms=0.0,
            relative_w1_shift=0.0,
            max_relative_w1_shift=0.25,
            ks_result=valid_ks,
            insufficient_samples="no",  # type: ignore[arg-type]
            regression_detected=False,
        )


def test_wave4_multi_window_bounds_staleness_and_telemetry_hmac() -> None:
    from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
        CanaryDecision,
        WaldSPRTCanaryGate,
        evaluate_multi_window_burn_rate,
        sign_canary_telemetry,
        verify_canary_telemetry_signature,
    )

    # 1. long < short observation/failure invariants rejected fail-closed
    with pytest.raises(ValueError, match="long_window_total"):
        evaluate_multi_window_burn_rate(
            short_window_failures=0,
            short_window_total=500,
            long_window_failures=0,
            long_window_total=200,
        )
    with pytest.raises(ValueError, match="long_window_failures"):
        evaluate_multi_window_burn_rate(
            short_window_failures=5,
            short_window_total=500,
            long_window_failures=2,
            long_window_total=1000,
        )

    # 2. Invalid UTC window bounds & short_duration > long_duration rejected
    with pytest.raises(ValueError, match="strictly after"):
        evaluate_multi_window_burn_rate(
            short_window_failures=0,
            short_window_total=100,
            long_window_failures=0,
            long_window_total=600,
            short_window_start_utc="2026-11-30T10:00:00Z",
            short_window_end_utc="2026-11-30T09:00:00Z",
            long_window_start_utc="2026-11-30T04:00:00Z",
            long_window_end_utc="2026-11-30T10:00:00Z",
        )
    with pytest.raises(ValueError):
        evaluate_multi_window_burn_rate(
            short_window_failures=0,
            short_window_total=100,
            long_window_failures=0,
            long_window_total=600,
            short_window_start_utc="2026-11-30T01:00:00Z",
            short_window_end_utc="2026-11-30T10:00:00Z",
            long_window_start_utc="2026-11-30T08:00:00Z",
            long_window_end_utc="2026-11-30T10:00:00Z",
        )

    # 3. Stale window > max_staleness_seconds triggers ABORT_REGRESSION + TELEMETRY_WINDOW_STALE
    gate = WaldSPRTCanaryGate()
    baseline = [18.0 + (i % 5) * 0.2 for i in range(30)]
    stale_rep = gate.evaluate(
        operation_id="color.adjust_exposure",
        canary_observations=600,
        canary_failures=0,
        baseline_latencies_ms=baseline,
        canary_latencies_ms=baseline,
        short_window_failures=0,
        short_window_observations=600,
        long_window_failures=0,
        long_window_observations=3600,
        short_window_start_utc="2026-11-30T01:00:00Z",
        short_window_end_utc="2026-11-30T02:00:00Z",
        long_window_start_utc="2026-11-29T20:00:00Z",
        long_window_end_utc="2026-11-30T02:00:00Z",
        reference_now_utc="2026-11-30T05:00:00Z",
        max_staleness_seconds=3600.0,
    )
    assert stale_rep.overall_decision == CanaryDecision.ABORT_REGRESSION
    assert "TELEMETRY_WINDOW_STALE" in stale_rep.reasons
    assert stale_rep.metadata["telemetry_stale"] is True

    # Fresh window within max_staleness_seconds promotes cleanly
    fresh_rep = gate.evaluate(
        operation_id="color.adjust_exposure",
        canary_observations=600,
        canary_failures=0,
        baseline_latencies_ms=baseline,
        canary_latencies_ms=baseline,
        short_window_failures=0,
        short_window_observations=600,
        long_window_failures=0,
        long_window_observations=3600,
        short_window_start_utc="2026-11-30T04:00:00Z",
        short_window_end_utc="2026-11-30T05:00:00Z",
        long_window_start_utc="2026-11-29T23:00:00Z",
        long_window_end_utc="2026-11-30T05:00:00Z",
        reference_now_utc="2026-11-30T05:10:00Z",
        max_staleness_seconds=3600.0,
    )
    assert fresh_rep.overall_decision == CanaryDecision.PROMOTE_CANARY
    assert fresh_rep.metadata["telemetry_stale"] is False

    # 4. HMAC-SHA256 telemetry attestation signature verification
    secret = b"T" * 32
    payload = {"operation_id": "media.play", "canary_observations": 600, "canary_failures": 0}
    sig = sign_canary_telemetry(payload, secret=secret)
    assert verify_canary_telemetry_signature(payload, sig, secret=secret) is True
    assert (
        verify_canary_telemetry_signature(payload, sig.removeprefix("hmac-sha256:"), secret=secret)
        is True
    )
    assert verify_canary_telemetry_signature(payload, "", secret=secret) is False
    assert (
        verify_canary_telemetry_signature(
            {"operation_id": "media.play", "canary_observations": 601, "canary_failures": 0},
            sig,
            secret=secret,
        )
        is False
    )
    with pytest.raises(ValueError, match="16 bytes"):
        sign_canary_telemetry(payload, secret=b"short")
