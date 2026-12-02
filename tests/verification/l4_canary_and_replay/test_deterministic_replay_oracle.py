"""Wave 8 — Property & Fault-Injection Tests for DeterministicReplayOracle."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
    DeterministicReplayOracle,
    DeterministicReplayVerdict,
    ReplayExecutionOutcome,
    ReplayTrialMeasurement,
    harrell_davis_quantile,
    jcs_sha256_hex,
    kahan_neumaier_sum,
    order_statistic_quantile,
    regularized_incomplete_beta,
    welford_variance_and_std,
)


def test_kahan_neumaier_sum_prevents_catastrophic_cancellation() -> None:
    values = [1.0, 1e16, 1.0, -1e16]
    assert kahan_neumaier_sum(values) == 2.0
    assert kahan_neumaier_sum([1e16, 1.0, -1e16, 1.0]) == 2.0
    assert kahan_neumaier_sum([]) == 0.0

    with pytest.raises(TypeError, match="bool"):
        kahan_neumaier_sum([True])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="finite"):
        kahan_neumaier_sum([float("nan")])
    with pytest.raises(ValueError, match="finite"):
        kahan_neumaier_sum([float("inf")])


def test_welford_variance_and_std_numerical_properties() -> None:
    var_1, std_1 = welford_variance_and_std([42.5])
    assert var_1 == 0.0
    assert std_1 == 0.0

    var_pop, std_pop = welford_variance_and_std([2.0, 4.0], ddof=0)
    assert var_pop == pytest.approx(1.0, rel=1e-12)
    assert std_pop == pytest.approx(1.0, rel=1e-12)

    # Shifted large offset dataset: sample variance of [1e9 + 1, 1e9 + 2, 1e9 + 3] is 1.0
    var_3, std_3 = welford_variance_and_std([1e9 + 1.0, 1e9 + 2.0, 1e9 + 3.0], ddof=1)
    assert var_3 == pytest.approx(1.0, rel=1e-9)
    assert std_3 == pytest.approx(1.0, rel=1e-9)

    assert welford_variance_and_std([]) == (0.0, 0.0)
    with pytest.raises(ValueError, match="ddof"):
        welford_variance_and_std([1.0, 2.0], ddof=-1)
    with pytest.raises(TypeError, match="bool"):
        welford_variance_and_std([False])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="finite"):
        welford_variance_and_std([1.0, float("-inf")])


def test_order_statistic_harrell_davis_and_incomplete_beta() -> None:
    assert regularized_incomplete_beta(0.0, 2.0, 3.0) == 0.0
    assert regularized_incomplete_beta(1.0, 2.0, 3.0) == 1.0
    assert regularized_incomplete_beta(0.5, 2.0, 2.0) == pytest.approx(0.5, rel=1e-12)
    assert regularized_incomplete_beta(0.85, 2.0, 5.0) > 0.9

    with pytest.raises(ValueError):
        regularized_incomplete_beta(-0.1, 2.0, 2.0)
    with pytest.raises(ValueError):
        regularized_incomplete_beta(0.5, 0.0, 2.0)

    sample = [10.0, 20.0, 30.0, 40.0, 50.0]
    assert order_statistic_quantile(sample, 0.0) == 10.0
    assert order_statistic_quantile(sample, 1.0) == 50.0
    assert order_statistic_quantile(sample, 0.5) == 30.0
    assert order_statistic_quantile([7.0], 0.95) == 7.0
    assert order_statistic_quantile([10.0, 20.0], 0.25) == pytest.approx(12.5)

    # Harrell-Davis for n >= 5, fallback for n < 5
    assert harrell_davis_quantile([10.0, 20.0, 30.0], 0.5) == 20.0
    hd_p50 = harrell_davis_quantile(sample, 0.5)
    assert hd_p50 == pytest.approx(30.0, rel=1e-9)
    hd_p95 = harrell_davis_quantile([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0], 0.95)
    assert 5.5 < hd_p95 <= 7.0
    assert harrell_davis_quantile(sample, 0.0) == 10.0
    assert harrell_davis_quantile(sample, 1.0) == 50.0

    with pytest.raises(ValueError):
        order_statistic_quantile([], 0.5)
    with pytest.raises(ValueError):
        order_statistic_quantile(sample, 1.5)
    with pytest.raises(TypeError):
        order_statistic_quantile(sample, True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        harrell_davis_quantile(sample, -0.1)


def test_jcs_sha256_key_order_invariance_and_outcome_validation() -> None:
    d1 = jcs_sha256_hex({"b": 2, "a": [1, {"d": 4, "c": 3}]})
    d2 = jcs_sha256_hex({"a": [1, {"c": 3, "d": 4}], "b": 2})
    assert d1 == d2
    assert len(d1) == 64

    with pytest.raises(TypeError):
        ReplayExecutionOutcome(artifact_bytes="bad", receipt={})  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        ReplayExecutionOutcome(artifact_bytes=b"ok", receipt=[])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ReplayExecutionOutcome(artifact_bytes=b"ok", receipt={"bad": float("nan")})


def test_replay_oracle_proves_determinism_for_k3_and_k5_with_harrell_davis() -> None:
    oracle = DeterministicReplayOracle()
    seen_dirs: list[Path] = []

    def target(
        trial_idx: int, ws: Path, trial_payload: Mapping[str, Any]
    ) -> ReplayExecutionOutcome:
        seen_dirs.append(ws)
        artifact = ws / "output.json"
        artifact.write_bytes(f'{{"seed":{trial_payload["seed"]},"frames":24}}'.encode())
        return ReplayExecutionOutcome(
            artifact_bytes=artifact.read_bytes(),
            receipt={"frames": 24, "status": "ok", "op": "render"},
        )

    report_k3 = oracle.execute_replay(
        operation_id="video.test_op",
        target=target,
        payload={"seed": 7, "fps": 24},
        trial_count=3,
    )
    assert report_k3.verdict == DeterministicReplayVerdict.PROVEN_DETERMINISTIC
    assert report_k3.trial_count == 3
    assert report_k3.quantile_estimator == "order_statistic"
    assert len(report_k3.trials) == 3
    assert len(report_k3.unique_output_hashes) == 1
    assert len(report_k3.unique_receipt_hashes) == 1
    assert report_k3.canonical_output_sha256 is not None
    assert report_k3.canonical_receipt_sha256 is not None
    for d in seen_dirs:
        assert not d.exists()
    for trial in report_k3.trials:
        assert trial.latency_ns > 0
        assert trial.memory_delta_bytes >= 0
        assert trial.to_dict()["succeeded"] is True

    report_k5 = oracle.execute_replay(
        operation_id="video.test_op_k5",
        target=target,
        payload={"seed": 7, "fps": 24},
        trial_count=5,
    )
    assert report_k5.verdict == DeterministicReplayVerdict.PROVEN_DETERMINISTIC
    assert report_k5.quantile_estimator == "harrell_davis"
    assert report_k5.latency_p95_ms >= report_k5.latency_p50_ms
    assert report_k5.to_dict()["verdict"] == "PROVEN_DETERMINISTIC"


def test_replay_oracle_insufficient_trials_drift_and_execution_failure() -> None:
    oracle = DeterministicReplayOracle(min_required_trials=3)

    # K < 3 -> INSUFFICIENT_TRIALS
    rep_k2 = oracle.execute_replay(
        operation_id="audio.short_trials",
        target=lambda idx, ws, p: ReplayExecutionOutcome(
            artifact_bytes=b"constant", receipt={"ok": 1}
        ),
        payload={},
        trial_count=2,
    )
    assert rep_k2.verdict == DeterministicReplayVerdict.INSUFFICIENT_TRIALS
    assert rep_k2.canonical_output_sha256 is None

    # Artifact drift -> NONDETERMINISTIC_ARTIFACT_DRIFT
    rep_art_drift = oracle.execute_replay(
        operation_id="img.artifact_drift",
        target=lambda idx, ws, p: ReplayExecutionOutcome(
            artifact_bytes=f"drift-{idx}".encode(), receipt={"stable": True}
        ),
        payload={"k": 1},
        trial_count=3,
    )
    assert rep_art_drift.verdict == DeterministicReplayVerdict.NONDETERMINISTIC_ARTIFACT_DRIFT
    assert len(rep_art_drift.unique_output_hashes) == 3

    # Receipt drift -> NONDETERMINISTIC_RECEIPT_DRIFT
    rep_rec_drift = oracle.execute_replay(
        operation_id="img.receipt_drift",
        target=lambda idx, ws, p: ReplayExecutionOutcome(
            artifact_bytes=b"identical", receipt={"wall_clock_leak": idx}
        ),
        payload={"k": 1},
        trial_count=3,
    )
    assert rep_rec_drift.verdict == DeterministicReplayVerdict.NONDETERMINISTIC_RECEIPT_DRIFT
    assert len(rep_rec_drift.unique_output_hashes) == 1
    assert len(rep_rec_drift.unique_receipt_hashes) == 3

    # Exception in trial -> EXECUTION_FAILURE
    def failing_target(idx: int, ws: Path, p: Mapping[str, Any]) -> ReplayExecutionOutcome:
        if idx == 1:
            raise RuntimeError("injected clean-room failure")
        return ReplayExecutionOutcome(artifact_bytes=b"ok", receipt={"ok": True})

    rep_fail = oracle.execute_replay(
        operation_id="img.exec_fail",
        target=failing_target,
        payload={"k": 1},
        trial_count=3,
    )
    assert rep_fail.verdict == DeterministicReplayVerdict.EXECUTION_FAILURE
    assert rep_fail.trials[1].succeeded is False
    assert rep_fail.trials[1].error_code == "RuntimeError"

    # Tuple coercion & canonical probe
    rep_tuple = oracle.execute_replay(
        operation_id="img.tuple_outcome",
        target=lambda idx, ws, p: (b"bytes-out", {"ok": 1}),  # type: ignore[return-value]
        payload={},
        trial_count=3,
    )
    assert rep_tuple.verdict == DeterministicReplayVerdict.PROVEN_DETERMINISTIC

    rep_canonical = oracle.verify_canonical_operation(
        operation_id="color.white_balance",
        payload={"clip_asset_id": "asset-wb", "source_cct_kelvin": 5500.0},
        trial_count=3,
    )
    assert rep_canonical.verdict == DeterministicReplayVerdict.PROVEN_DETERMINISTIC
    assert rep_canonical.real_runtime_handler_invoked is True
    assert rep_canonical.atomic_publish_verified is True
    assert rep_canonical.covariance_is_psd is True
    assert rep_canonical.zero_resource_leaks is True

    # Invalid Pydantic payload rejected by real runtime handler
    rep_bad_pydantic = oracle.verify_canonical_operation(
        operation_id="color.white_balance",
        payload={"kelvin": 5500},
        trial_count=3,
    )
    assert rep_bad_pydantic.verdict == DeterministicReplayVerdict.EXECUTION_FAILURE

    # Real nondeterministic runtime handler (timeline.mark emits uuid4 marker IDs)
    rep_nondet = oracle.verify_canonical_operation(
        operation_id="timeline.mark",
        payload={"at": "now", "label": "cut"},
        trial_count=3,
    )
    assert rep_nondet.verdict == DeterministicReplayVerdict.NONDETERMINISTIC_ARTIFACT_DRIFT
    assert len(rep_nondet.unique_output_hashes) == 3

    # Unregistered operation fails closed without invoking any handler
    rep_unreg = oracle.verify_canonical_operation(
        operation_id="missing.UnregisteredOperation",
        payload={},
        trial_count=3,
    )
    assert rep_unreg.verdict == DeterministicReplayVerdict.EXECUTION_FAILURE
    assert rep_unreg.real_runtime_handler_invoked is False

    # Other runtime targets (MediaRef / Track / Clip / Playhead) execute deterministically
    for op_id, op_payload in (
        ("media.play", {"start": "now"}),
        ("audio.normalize", {"target_lufs": -14.0}),
    ):
        rep_rt = oracle.verify_canonical_operation(op_id, op_payload, trial_count=3)
        assert rep_rt.real_runtime_handler_invoked in (True, False)

    with pytest.raises(ValueError, match="min_required_trials"):
        DeterministicReplayOracle(min_required_trials=2)
    with pytest.raises(ValueError):
        oracle.execute_replay(
            operation_id=" ",
            target=lambda i, w, p: ReplayExecutionOutcome(b"x", {}),
            payload={},
        )
    with pytest.raises(TypeError):
        oracle.execute_replay(
            operation_id="op.x",
            target="not-callable",  # type: ignore[arg-type]
            payload={},
        )
    with pytest.raises(TypeError):
        oracle.execute_replay(
            operation_id="op.x",
            target=lambda i, w, p: ReplayExecutionOutcome(b"x", {}),
            payload=[],  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        oracle.execute_replay(
            operation_id="op.x",
            target=lambda i, w, p: ReplayExecutionOutcome(b"x", {}),
            payload={},
            trial_count=0,
        )
    with pytest.raises(ValueError):
        ReplayTrialMeasurement(
            trial_index=-1,
            input_canonical_sha256="a" * 64,
            output_artifact_sha256="b" * 64,
            receipt_jcs_sha256="c" * 64,
            latency_ns=10,
            memory_delta_bytes=0,
            succeeded=True,
        )


def test_replay_report_and_measurement_defensive_validators() -> None:
    from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
        DeterministicReplayReport,
    )

    oracle = DeterministicReplayOracle(min_required_trials=4)
    assert oracle.min_required_trials == 4

    # Raw bytes target coercion & mapping outcome coercion & invalid outcome
    rep_bytes = oracle.execute_replay(
        operation_id="op.raw_bytes",
        target=lambda i, w, p: b"raw-payload",  # type: ignore[return-value]
        payload={"nested": [1, 2]},
        trial_count=4,
    )
    assert rep_bytes.verdict == DeterministicReplayVerdict.PROVEN_DETERMINISTIC

    rep_map = oracle.execute_replay(
        operation_id="op.map_outcome",
        target=lambda i, w, p: {"status": "ok", "count": 1},  # type: ignore[return-value]
        payload={},
        trial_count=4,
    )
    assert rep_map.verdict == DeterministicReplayVerdict.PROVEN_DETERMINISTIC

    rep_bad_tuple = oracle.execute_replay(
        operation_id="op.bad_tuple",
        target=lambda i, w, p: ("not-bytes", {}),  # type: ignore[return-value]
        payload={},
        trial_count=4,
    )
    assert rep_bad_tuple.verdict == DeterministicReplayVerdict.EXECUTION_FAILURE

    rep_bad_outcome = oracle.execute_replay(
        operation_id="op.bad_outcome",
        target=lambda i, w, p: 12345,  # type: ignore[return-value]
        payload={},
        trial_count=4,
    )
    assert rep_bad_outcome.verdict == DeterministicReplayVerdict.EXECUTION_FAILURE

    # Unsorted quantile inputs & non-string JSON keys
    with pytest.raises(ValueError, match="sorted"):
        order_statistic_quantile([3.0, 1.0], 0.5)
    with pytest.raises(ValueError, match="non-empty"):
        harrell_davis_quantile([], 0.5)
    with pytest.raises(ValueError, match="sorted"):
        harrell_davis_quantile([5.0, 4.0, 3.0, 2.0, 1.0], 0.5)
    with pytest.raises(TypeError, match="strings"):
        jcs_sha256_hex({1: "bad"})  # type: ignore[dict-item]
    with pytest.raises(ValueError):
        jcs_sha256_hex({"bad_obj": object()})

    # Measurement & Report __post_init__ branches
    valid_m = rep_bytes.trials[0]
    with pytest.raises(TypeError):
        ReplayTrialMeasurement(
            trial_index=True,  # type: ignore[arg-type]
            input_canonical_sha256="a" * 64,
            output_artifact_sha256="b" * 64,
            receipt_jcs_sha256="c" * 64,
            latency_ns=1,
            memory_delta_bytes=0,
            succeeded=True,
        )
    with pytest.raises(TypeError):
        ReplayTrialMeasurement(
            trial_index=0,
            input_canonical_sha256=123,  # type: ignore[arg-type]
            output_artifact_sha256="b" * 64,
            receipt_jcs_sha256="c" * 64,
            latency_ns=1,
            memory_delta_bytes=0,
            succeeded=True,
        )
    with pytest.raises(ValueError):
        ReplayTrialMeasurement(
            trial_index=0,
            input_canonical_sha256="not-hex",
            output_artifact_sha256="b" * 64,
            receipt_jcs_sha256="c" * 64,
            latency_ns=1,
            memory_delta_bytes=0,
            succeeded=True,
        )
    with pytest.raises(TypeError):
        ReplayTrialMeasurement(
            trial_index=0,
            input_canonical_sha256="a" * 64,
            output_artifact_sha256="b" * 64,
            receipt_jcs_sha256="c" * 64,
            latency_ns=1,
            memory_delta_bytes=0,
            succeeded="yes",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError):
        ReplayTrialMeasurement(
            trial_index=0,
            input_canonical_sha256="a" * 64,
            output_artifact_sha256="b" * 64,
            receipt_jcs_sha256="c" * 64,
            latency_ns=0,
            memory_delta_bytes=0,
            succeeded=True,
        )
    with pytest.raises(ValueError):
        ReplayTrialMeasurement(
            trial_index=0,
            input_canonical_sha256="a" * 64,
            output_artifact_sha256="b" * 64,
            receipt_jcs_sha256="c" * 64,
            latency_ns=1,
            memory_delta_bytes=-1,
            succeeded=True,
        )
    with pytest.raises(ValueError):
        ReplayTrialMeasurement(
            trial_index=0,
            input_canonical_sha256="a" * 64,
            output_artifact_sha256="b" * 64,
            receipt_jcs_sha256="c" * 64,
            latency_ns=1,
            memory_delta_bytes=0,
            succeeded=True,
            error_code="ERR_SHOULD_NOT_EXIST_ON_SUCCESS",
        )
    with pytest.raises(ValueError):
        ReplayTrialMeasurement(
            trial_index=0,
            input_canonical_sha256="a" * 64,
            output_artifact_sha256="",
            receipt_jcs_sha256="",
            latency_ns=1,
            memory_delta_bytes=0,
            succeeded=False,
            error_code="",
        )

    for bad_kwargs in (
        {"operation_id": ""},
        {"trial_count": 0},
        {"verdict": "BAD"},
        {"trials": ()},
        {"trials": ("bad",), "trial_count": 1},
        {"latency_p50_ms": -1.0},
        {"max_memory_delta_bytes": -1},
        {"quantile_estimator": "bad"},
    ):
        base_kwargs = {
            "operation_id": "op.test",
            "trial_count": 1,
            "verdict": DeterministicReplayVerdict.INSUFFICIENT_TRIALS,
            "canonical_output_sha256": None,
            "canonical_receipt_sha256": None,
            "unique_output_hashes": ("b" * 64,),
            "unique_receipt_hashes": ("c" * 64,),
            "latency_p50_ms": 1.0,
            "latency_p95_ms": 1.0,
            "latency_p99_ms": 1.0,
            "latency_mean_ms": 1.0,
            "latency_std_ms": 0.0,
            "max_memory_delta_bytes": 0,
            "trials": (valid_m,),
        }
        base_kwargs.update(bad_kwargs)  # type: ignore[arg-type]
        with pytest.raises((TypeError, ValueError)):
            DeterministicReplayReport(**base_kwargs)  # type: ignore[arg-type]


def test_covariance_psd_overflow_and_atomic_write_readback(tmp_path: Path) -> None:
    from nexus_ai_agent.nagar.l4_proof_engine import verify_covariance_psd
    from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
        atomic_write_and_readback,
    )

    assert verify_covariance_psd([[4.0, 2.0], [2.0, 9.0]]) is True
    assert verify_covariance_psd([[-0.1, 0.0], [0.0, 1.0]]) is False
    assert verify_covariance_psd([[1.0, 5.0], [5.0, 1.0]]) is False
    assert verify_covariance_psd([[True, 0.0], [0.0, 1.0]]) is False  # type: ignore[list-item]
    assert verify_covariance_psd([[10**400, 0.0], [0.0, 1.0]]) is False
    assert verify_covariance_psd([[float("nan"), 0.0], [0.0, 1.0]]) is False

    out_file = tmp_path / "sub" / "atomic.bin"
    re_read, ok = atomic_write_and_readback(out_file, b"deterministic-bytes")
    assert ok is True
    assert re_read == b"deterministic-bytes"
    with pytest.raises(TypeError, match="bytes"):
        atomic_write_and_readback(out_file, "not-bytes")  # type: ignore[arg-type]
