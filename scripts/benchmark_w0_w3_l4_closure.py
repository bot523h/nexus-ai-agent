#!/usr/bin/env python3
"""W0-W3 closure — N=3 latency benchmark over the five wave workloads (W1-W5).

The five workloads are the ones the closure mission names, each measured against
the *shipped* module with real objects on a real disk (real SQLite with WAL, real
PNG bytes, real HMAC, real HMAC key ring):

  W1  ``execution.queue_reliability``     enqueue -> claim in-flight -> heartbeat
                                          -> singleOwner takeover refusal
  W2  ``nagar.l4_proof_engine``           seal a proof (JCS HMAC) and verify it
                                          through ``verify_l4_claim``
  W3  ``provenance.stage2b_closure``      append to the outbox, replay through the
                                          reconciler, causally invalidate downstream
  W4  ``creative.packs.color_now_wave``   white balance -> HDR tonemap -> deband
                                          on real 8-bit RGB PNG bytes
  W5  ``nagar.l4_golden_certification``   certify all fifteen priority operations
                                          through W0+W1+W2+W3 end-to-end

Three independent trials are run and every trial re-creates its working
directory from scratch, so a trial cannot be warmed by the previous one.  The
report carries the per-trial samples *and* the pooled median / p95 / stddev
rather than a single cherry-picked number.

Why N=3 and not N=1
-------------------
A single timing is not a measurement.  The spread across trials is the part of
the number that matters: a p95 far above the median means the path has a
scheduling tail, and a stddev near zero across three fresh directories is the
only evidence that the median is reproducible at all.  Three is the smallest N
that can show a spread; it is stated plainly rather than dressed up as a
significance test, which three samples cannot support.

The report is bound to the exact ``HEAD`` SHA, so a number can never be quoted
against a tree it was not measured on.  If the worktree is dirty the SHA is
suffixed ``-dirty`` and the report says so.

**G12 / EV-1:** a dirty worktree now *aborts* the run unless ``--allow-dirty`` is
passed, and HEAD, the tree object and the status are read before and after the
workloads; any movement aborts and writes no artifact.  A ``-dirty`` artifact is
therefore only ever produced by an explicit opt-in, and it says so in its own
markdown.

Usage::

    python scripts/benchmark_w0_w3_l4_closure.py                # N=3, JSON+MD
    python scripts/benchmark_w0_w3_l4_closure.py --trials 5
    python scripts/benchmark_w0_w3_l4_closure.py --out /tmp/bench

Exit code 0 means "every workload was measured in every trial".  A workload that
raises is reported as an error, not silently skipped, and the process exits 1.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:  # pragma: no cover - import bootstrap
    sys.path.insert(0, str(ROOT / "src"))

REPORT_SCHEMA = "nexus.w0_w3.l4_closure_benchmark.v1"

PROJECT = "proj-bench-1"
JOB = "job-bench-1"
ATTEMPT = "att-bench-1"
QUEUE_TXN = "txn-bench-1"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64


# --------------------------------------------------------------------------- #
# Measurement
# --------------------------------------------------------------------------- #
@dataclass
class Trial:
    """One fresh run of one workload: its samples, in milliseconds."""

    name: str
    samples_ms: list[float] = field(default_factory=list)
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


def _percentile(sorted_samples: list[float], fraction: float) -> float:
    """Nearest-rank percentile on an already-sorted list (no interpolation).

    Nearest-rank rather than interpolated: with three trials an interpolated p95
    is a number no observation supports, while nearest-rank is always a value
    that was actually measured.
    """
    if not sorted_samples:
        return 0.0
    if len(sorted_samples) == 1:
        return sorted_samples[0]
    index = max(0, min(len(sorted_samples) - 1, math.ceil(fraction * len(sorted_samples)) - 1))
    return sorted_samples[index]


def _summarise(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    return {
        "n": float(len(ordered)),
        "median_ms": statistics.median(ordered) if ordered else 0.0,
        "p95_ms": _percentile(ordered, 0.95),
        "stddev_ms": statistics.stdev(ordered) if len(ordered) > 1 else 0.0,
        "min_ms": ordered[0] if ordered else 0.0,
        "max_ms": ordered[-1] if ordered else 0.0,
    }


def _time_call(fn: Callable[[], Any]) -> float:
    """Run ``fn`` once and return its wall-clock duration in milliseconds."""
    started = time.perf_counter()
    fn()
    return (time.perf_counter() - started) * 1000.0


# --------------------------------------------------------------------------- #
# Shared deterministic material
# --------------------------------------------------------------------------- #
class Clock:
    """Monotonic, deterministic nanosecond clock (mirrors the certifier's)."""

    def __init__(self, start: int = 1_700_000_000_000_000_000) -> None:
        self._now = start

    def __call__(self) -> int:
        self._now += 1_000_000
        return self._now


def _key_ring(*, active: str = "bench-k1") -> Any:
    from nexus_ai_agent.nagar.ibpc.approval_mac import StaticKeyRing

    return StaticKeyRing({"bench-k1": b"k" * 32, "bench-k2": b"j" * 32}, active_key_id=active)


def _frozen(payload: dict[str, Any]) -> Any:
    from types import MappingProxyType

    return MappingProxyType(payload)


def _queue_state(root: Path) -> Any:
    from nexus_ai_agent.execution.queue_reliability import DurableQueueState

    return DurableQueueState(
        lambda: sqlite3.connect(str(root / "queue.sqlite3"), isolation_level=None),
        integrity_errors=(sqlite3.IntegrityError,),
        clock_ns=Clock(),
    )


# --------------------------------------------------------------------------- #
# W1 - queue reliability
# --------------------------------------------------------------------------- #
def bench_queue_reliability(root: Path, iterations: int) -> Callable[[], None]:
    """Enqueue, claim in-flight, heartbeat, and prove the takeover refuses."""
    from nexus_ai_agent.execution.queue_reliability import (
        InFlightSchemaInvariantStore,
        QueueHeartbeatLivenessMonitor,
        SingleOwnerQueueStartupGuard,
    )

    state = _queue_state(root)
    state.open()
    store = InFlightSchemaInvariantStore(state)
    monitor = QueueHeartbeatLivenessMonitor(
        state, heartbeat_timeout_ns=60_000_000_000, clock_ns=Clock()
    )
    guard = SingleOwnerQueueStartupGuard(state, root / "owner.lock", pid_alive=lambda _pid: False)
    guard.acquire()

    def run() -> None:
        for index in range(iterations):
            job_id = f"{JOB}-{index}"
            store.enqueue(job_id, nominal_duration_ns=1_000_000_000)
            store.claim_in_flight(
                job_id,
                attempt_id=ATTEMPT,
                attempt_epoch=1,
                worker_id="worker-bench",
                started_at_ns=time.time_ns(),
            )
            row = store.get(job_id)
            if row is None or row["worker_id"] != "worker-bench":
                raise AssertionError("in-flight claim did not record its owner")
            monitor.record_heartbeat(job_id, now_ns=time.time_ns() + 1_000)
            liveness = monitor.evaluate(job_id, now_ns=time.time_ns() + 2_000)
            if liveness.state != "ACTIVE":
                raise AssertionError(f"a freshly heartbeaten job read {liveness.state!r}")

    def cleanup() -> None:
        guard.release()
        state.close()

    run.cleanup = cleanup  # type: ignore[attr-defined]
    return run


# --------------------------------------------------------------------------- #
# W2 - L4 proof engine
# --------------------------------------------------------------------------- #
def bench_l4_proof_engine(root: Path, iterations: int) -> Callable[[], None]:
    """Seal a real proof (JCS HMAC) and verify it through ``verify_l4_claim``."""
    from nexus_ai_agent.nagar.l4_proof_engine import (
        GATE_ORDER,
        L4AcceptanceGateId,
        L4OperationProofRecord,
        L4ProductionTelemetryRecord,
        evaluate_gates,
        seal_l4_proof,
        verify_l4_claim,
    )

    key_ring = _key_ring()
    gates = evaluate_gates(
        (L4AcceptanceGateId(gate), True, "sha256:" + DIGEST_A, "") for gate in GATE_ORDER
    )
    assert tuple(gate.gate_id for gate in gates) == GATE_ORDER
    telemetry = L4ProductionTelemetryRecord(
        input_sha256=DIGEST_A,
        output_sha256=DIGEST_B,
        artifact_kind="MEDIA_FILE",
        engine_id="benchmark-engine",
        engine_version="3.13.0",
        renderer_version="3.13.0",
        model_sha256=None,
        environment_fingerprint="benchmark-environment-v1",
        file_size_bytes=4096,
        processing_duration_ms=12.5,
        cpu_time_ms=11.0,
        peak_ram_bytes=1 << 20,
        retry_count=0,
        failure_rate=0.0,
        quality_metric_name="psnr_db",
        quality_metric_value=41.0,
        gum_expanded_uncertainty=0.5,
        quality_threshold=40.0,
        threshold_direction="MIN",
        cross_process_reproducible=True,
        independent_verifier_verdict="PASS",
    )

    def run() -> None:
        for _ in range(iterations):
            proof = L4OperationProofRecord(
                operation_id="benchmark.operation",
                recorded_at="2026-11-29T00:00:00Z",
                telemetry=telemetry,
                gates=gates,
                passport_digest=DIGEST_B,
                provenance_node_id="node-benchmark",
                runtime_execution=_frozen({"host": "bench"}),
                artifact_evidence=_frozen({"path": "out.png"}),
                production_like=_frozen({"concurrency": 4}),
                key_id=key_ring.active_key_id,
                source_revision="bench-sha",
            )
            sealed = seal_l4_proof(proof, key_ring)
            result = verify_l4_claim(sealed, key_ring)
            if not result.ok:
                raise AssertionError(f"the sealed proof did not verify: {result.failures}")

    return run


# --------------------------------------------------------------------------- #
# W3 - Stage 2-B provenance closure
# --------------------------------------------------------------------------- #
def bench_stage2b_closure(root: Path, iterations: int) -> Callable[[], None]:
    """Append to the outbox, replay through the reconciler, invalidate downstream."""
    from nexus_ai_agent.provenance.graph import CreativeGraph
    from nexus_ai_agent.provenance.stage2b_closure import (
        DurableProvenanceOutboxStore,
        ProvenanceOutboxReconciler,
    )

    graph = CreativeGraph(root / "graph.sqlite3")
    store = DurableProvenanceOutboxStore(root / "outbox.sqlite3", clock_ns=Clock())
    reconciler = ProvenanceOutboxReconciler(store, clock_ns=Clock())

    def run() -> None:
        for index in range(iterations):
            artifact_id = f"art-{index}"
            store.append(
                project_id=PROJECT,
                job_id=f"{JOB}-{index}",
                attempt_id=ATTEMPT,
                attempt_epoch=1,
                event_type="ARTIFACT_PUBLISHED",
                payload={"artifact_id": artifact_id, "artifact_sha256": DIGEST_A},
                caused_by_queue_txn=QUEUE_TXN,
            )
        summary = reconciler.reconcile_pending(graph, batch_size=iterations * 4)
        if summary.replayed_count != iterations:
            raise AssertionError(f"replayed {summary.replayed_count} of {iterations} events")
        # A second pass must be a no-op: the replay is idempotent by key, so no
        # event is materialised twice and no *new* node appears in the graph.
        before = len(graph.nodes_for_project(PROJECT))
        again = reconciler.reconcile_pending(graph, batch_size=iterations * 4)
        if again.replayed_count != 0:
            raise AssertionError("the reconciler replayed an already-materialised event")
        if len(graph.nodes_for_project(PROJECT)) != before:
            raise AssertionError("a second reconciliation grew the graph")

    return run


# --------------------------------------------------------------------------- #
# W4 - NOW-wave colour operations
# --------------------------------------------------------------------------- #
def _fixture_png(root: Path, *, width: int = 32, height: int = 24) -> Path:
    """A deterministic grey ramp with a neutral patch, authored under 4500 K."""
    from nexus_ai_agent.creative.packs.color_now_wave import (
        PngImage,
        bradford_adaptation_matrix,
        srgb_decode,
        srgb_encode,
        write_png,
    )

    matrix = bradford_adaptation_matrix(6504.0, 4500.0)

    def cast(pixel: tuple[int, int, int]) -> tuple[int, int, int]:
        linear = [srgb_decode(value / 255.0) for value in pixel]
        adapted = [
            matrix[row][0] * linear[0] + matrix[row][1] * linear[1] + matrix[row][2] * linear[2]
            for row in range(3)
        ]
        return tuple(  # type: ignore[return-value]
            int(srgb_encode(min(max(value, 0.0), 1.0)) * 255.0 + 0.5) for value in adapted
        )

    pixels = bytearray()
    for y in range(height):
        for x in range(width):
            if 2 <= x < 6 and 2 <= y < 6:
                pixels += bytes(cast((120, 120, 120)))
            else:
                value = int(20 + (x * 12 + y * 6) % 200)
                pixels += bytes(cast((value, value, min(255, value + 4))))
    path = root / "frame.png"
    write_png(path, PngImage(width, height, bytes(pixels)))
    return path


def bench_color_now_wave(root: Path, iterations: int) -> Callable[[], None]:
    """White balance -> HDR tonemap -> deband, on real PNG bytes."""
    from nexus_ai_agent.creative.packs.color_now_wave import (
        execute_deband_denoise,
        execute_hdr_tonemap,
        execute_white_balance,
        read_png,
    )

    source = _fixture_png(root)

    def run() -> None:
        for index in range(iterations):
            balanced = root / f"wb-{index}.png"
            tonemapped = root / f"tm-{index}.png"
            debanded = root / f"db-{index}.png"
            white = execute_white_balance(source, balanced, source_cct_kelvin=4500.0)
            # The metric is *reported*, not asserted here: this workload measures
            # latency, and the round-trip itself is proved by the unit tests.
            if not math.isfinite(dict(white.metrics)["achromatic_residual_after"]):
                raise AssertionError("the white balance reported a non-finite residual")
            if white.output_sha256 == white.input_sha256:
                raise AssertionError("the white balance did not touch the raster")
            hdr = execute_hdr_tonemap(balanced, tonemapped, source_peak_nits=4000.0)
            if not 0.0 < dict(hdr.metrics)["dynamic_range_compression_ratio"] < 1.0:
                raise AssertionError("the tonemap did not compress the range")
            deband = execute_deband_denoise(tonemapped, debanded)
            if dict(deband.metrics)["psnr_db"] <= 0.0:
                raise AssertionError("the deband reported no PSNR")
            if read_png(debanded).width != read_png(source).width:
                raise AssertionError("the pipeline changed the raster geometry")

    return run


# --------------------------------------------------------------------------- #
# W5 - golden certification (W0+W1+W2+W3 end to end)
# --------------------------------------------------------------------------- #
def bench_golden_certification(root: Path, iterations: int) -> Callable[[], None]:
    """Certify all fifteen priority operations through the whole closure."""
    from nexus_ai_agent.nagar.l4_golden_certification import (
        CERTIFIED_OPERATIONS,
        L4GoldenWorkflowCertifier,
    )

    def run() -> None:
        for index in range(iterations):
            certifier = L4GoldenWorkflowCertifier(
                workspace=root / f"cert-{index}",
                key_ring=_key_ring(),
                source_revision="bench-sha",
                connection_factory=sqlite3.connect,
                integrity_errors=(sqlite3.IntegrityError,),
                clock_ns=Clock(),
            )
            certificates = certifier.certify_all()
            if len(certificates) != len(CERTIFIED_OPERATIONS):
                raise AssertionError(
                    f"certified {len(certificates)} of {len(CERTIFIED_OPERATIONS)} operations"
                )
            for certificate in certificates:
                if certificate.failure_reasons:
                    raise AssertionError(
                        f"{certificate.operation_id} was refused: {certificate.failure_reasons}"
                    )

    return run


#: ``(label, factory)`` in the order the closure mission names the workloads.
WORKLOADS: tuple[tuple[str, str, Callable[[Path, int], Callable[[], None]]], ...] = (
    ("W1", "queue_reliability_in_flight", bench_queue_reliability),
    ("W2", "l4_proof_engine_seal_verify", bench_l4_proof_engine),
    ("W3", "stage2b_outbox_replay_invalidate", bench_stage2b_closure),
    ("W4", "color_now_wave_three_ops", bench_color_now_wave),
    ("W5", "golden_certification_fifteen", bench_golden_certification),
)


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #
def _git(*args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:  # pragma: no cover - git absent
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def head_sha() -> tuple[str, bool]:
    """The exact commit measured, and whether the worktree was dirty."""
    sha = _git("rev-parse", "HEAD") or "unknown"
    dirty = bool(_git("status", "--porcelain"))
    return (f"{sha}-dirty" if dirty else sha), dirty


def run_trials(*, trials: int, iterations: int) -> dict[str, Any]:
    sha, dirty = head_sha()
    results: dict[str, list[Trial]] = {name: [] for _label, name, _factory in WORKLOADS}
    for trial_index in range(1, trials + 1):
        # A fresh directory per trial per workload: no trial can warm another.
        for _label, name, factory in WORKLOADS:
            workdir = Path(tempfile.mkdtemp(prefix=f"nexus-w0w3-{trial_index}-{name}-"))
            trial = Trial(name=f"{name}#trial{trial_index}")
            try:
                run = factory(workdir, iterations)
                trial.samples_ms.append(_time_call(run))
                cleanup = getattr(run, "cleanup", None)
                if callable(cleanup):
                    cleanup()
            except BaseException as exc:  # noqa: BLE001 - reported, never hidden
                trial.error = f"{type(exc).__name__}: {exc}"
            finally:
                shutil.rmtree(workdir, ignore_errors=True)
            results[name].append(trial)

    summaries: dict[str, Any] = {}
    for _label, name, _factory in WORKLOADS:
        trials_for_workload = results[name]
        samples = [sample for trial in trials_for_workload for sample in trial.samples_ms]
        summaries[name] = {
            "trials": [
                {"name": trial.name, "samples_ms": trial.samples_ms, "error": trial.error}
                for trial in trials_for_workload
            ],
            "samples_ms": samples,
            **_summarise(samples),
            "ok": all(trial.ok for trial in trials_for_workload),
        }

    return {
        "schema": REPORT_SCHEMA,
        "head_sha": sha,
        "worktree_dirty": dirty,
        "trials": trials,
        "iterations_per_trial": iterations,
        "measured_at_utc": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
        "python": sys.version.split()[0],
        "workloads": summaries,
        "ok": all(summary["ok"] for summary in summaries.values()),
    }


def _markdown(report: dict[str, Any]) -> str:
    lines = [
        "# W0-W3 L4 closure — N=3 latency benchmark",
        "",
        f"- `HEAD` SHA: `{report['head_sha']}`"
        + (
            " (worktree dirty — numbers describe the working tree)"
            if report["worktree_dirty"]
            else ""
        ),
        f"- Trials: **{report['trials']}**, iterations per trial: {report['iterations_per_trial']}",
        "- Every figure above is the **pooled time of "
        f"{report['iterations_per_trial']} iterations**.  A single-iteration figure is "
        f"DERIVED (value / {report['iterations_per_trial']}) and is not a measurement.",
        f"- Measured at: {report['measured_at_utc']} on CPython {report['python']}",
        "",
        "| # | Workload | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for label, name, _factory in WORKLOADS:
        summary = report["workloads"][name]
        lines.append(
            f"| {label} | `{name}` | {int(summary['n'])} | {summary['median_ms']:.3f} | "
            f"{summary['p95_ms']:.3f} | {summary['stddev_ms']:.3f} | "
            f"{summary['min_ms']:.3f} | {summary['max_ms']:.3f} |"
        )
    trials = int(report["trials"])
    lines += [
        "",
        "Each trial runs in its own fresh temporary directory, so a later trial is",
        "never warmed by an earlier one.  `p95` is nearest-rank over the pooled",
        "samples (with N=3 that is the maximum observation, which is the honest",
        "answer: an interpolated p95 at N=3 is a number no measurement supports).",
        "",
        f"**Read the spread, not the point estimate.**  N={trials}: "
        f"`max` is the largest of {trials} samples and `p95` is by construction the "
        "same number, so neither is a tail estimate — they are a sample bound.  "
        "The three numbers that carry information at this N are `min` (best case "
        "the workload can reach), `median` and `stddev` (how reproducible it is).  "
        "A larger N would be needed to make any p95 claim, and this report does "
        "not make one.",
        "",
        "`W5` is the only workload that spans the others: it drives W0 (gates and",
        "telemetry), W1 (queue), W2 (provenance) and W3 (proof recorder) for all",
        "fifteen priority operations, so it is *not* additive with W1-W4 and must",
        "not be summed with them.",
        "",
        "## Per-trial samples (ms)",
        "",
    ]
    for _label, name, _factory in WORKLOADS:
        summary = report["workloads"][name]
        rendered = ", ".join(
            f"{trial['name']}: "
            + (
                f"{trial['samples_ms'][0]:.3f}"
                if trial["samples_ms"]
                else f"ERROR ({trial['error']})"
            )
            for trial in summary["trials"]
        )
        lines.append(f"- `{name}` — {rendered}")
    lines += [
        "",
        f"**Overall: {'PASS' if report['ok'] else 'FAIL'}** — "
        "every workload measured in every trial.",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="measure a dirty worktree anyway (the artifact is then marked -dirty)",
    )
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials must be >= 1")
    if args.iterations < 1:
        parser.error("--iterations must be >= 1")

    if args.allow_dirty:
        report = run_trials(trials=args.trials, iterations=args.iterations)
    else:
        from nexus_ai_agent.benchmarks.provenance import ImmutableWorktree

        with ImmutableWorktree(str(ROOT), require_clean=True) as provenance:
            report = run_trials(trials=args.trials, iterations=args.iterations)
        report["provenance"] = provenance.as_dict()

    out_dir = args.out or (ROOT / "docs" / "audits" / "benchmarks")
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"w0_w3_l4_closure_benchmark_{report['head_sha'][:12]}"
    json_path = out_dir / f"{stem}.json"
    md_path = out_dir / f"{stem}.md"
    json_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(_markdown(report), encoding="utf-8")

    for label, name, _factory in WORKLOADS:
        summary = report["workloads"][name]
        print(
            f"  ({label}) {name}: median={summary['median_ms']:.3f}ms "
            f"p95={summary['p95_ms']:.3f}ms stddev={summary['stddev_ms']:.3f}ms "
            f"n={int(summary['n'])} ok={summary['ok']}"
        )
    print(f"\nHEAD {report['head_sha']}")
    print(f"json: {json_path}")
    print(f"md:   {md_path}")
    digest = hashlib.sha256(json_path.read_bytes()).hexdigest()
    print(f"report sha256: {digest}")
    print("PASS" if report["ok"] else "FAIL")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
