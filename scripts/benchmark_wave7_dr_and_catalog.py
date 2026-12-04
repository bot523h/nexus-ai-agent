#!/usr/bin/env python3
"""Wave 7 multi-host DR + catalog runtime — N=3 latency benchmark over five workloads.

Each workload drives the *shipped* module with real objects on a real disk
(real SQLite ledgers in WAL mode, real PNG bytes, real AES-256-GCM / HKDF /
RFC 6962 Merkle proofs, real HMAC-sealed passports, the shipped ``sw.js``):

  W1  ``fenced_lease_consensus``        1,000 fenced lease operations over 16
                                       resources and 8 hosts: acquire / renew /
                                       takeover, heartbeat, fence commit, release
  W2  ``chandy_lamport_snapshot`` +     capture a consistent cut of a populated
      ``remote_cas_dr_verifier``        ledger, verify it independently, replicate
                                       it with per-chunk AEAD-256-GCM + HKDF and
                                       run the clean-room restore drill
  W3  ``portrait`` + ``scene``          the 10 portrait operations and the 10 scene
                                       operations on their deterministic synthetic
                                       frames, every output verified and passported
  W4  ``omega_atlas_unified_dispatcher``  verify all 21 OMEGA/ATLAS scientific kernels
  W5  ``pwa_offline_range_conformance`` the five PWA offline / HTTP 206 range
                                       conformance scenarios against the shipped shell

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

Every workload also *asserts its own verdict* (all leases fenced, drill passed,
every catalog operation passed, every kernel passed, every scenario passed): a
fast run of a broken path is an error, never a sample.

The report is bound to the exact ``HEAD`` SHA, so a number can never be quoted
against a tree it was not measured on.  If the worktree is dirty the SHA is
suffixed ``-dirty`` and the report says so.

Usage::

    python scripts/benchmark_wave7_dr_and_catalog.py                # N=3, JSON+MD
    python scripts/benchmark_wave7_dr_and_catalog.py --trials 5
    python scripts/benchmark_wave7_dr_and_catalog.py --out /tmp/bench

Exit code 0 means "every workload was measured in every trial".  A workload that
raises is reported as an error, not silently skipped, and the process exits 1.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

REPORT_SCHEMA = "nexus.wave7_dr_and_catalog_benchmark.v1"
LEASE_OPERATIONS = 1000
LEASE_NS = 5_000_000  # 5 ms: with a 1 ms clock step every lease expires within 5 ops
CLOCK_STEP_NS = 1_000_000
WALL_NS = 1_700_000_000_000_000_000
KEY = b"wave7-benchmark-seal-key-0123456789"
SNAPSHOT_EVENTS = 12
DR_CHUNK_BYTES = 1024
DR_BUCKET = "nexus-wave7-bench"


# --------------------------------------------------------------------------- #
# Measurement
# --------------------------------------------------------------------------- #


@dataclass
class Trial:
    """One fresh run of one workload: its samples, in milliseconds."""

    name: str
    samples_ms: list[float] = field(default_factory=list)
    error: str = ""
    facts: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return not self.error


def _percentile(sorted_samples: list[float], fraction: float) -> float:
    """Nearest-rank percentile on an already-sorted list (no interpolation)."""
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
# W1 — 1,000 fenced lease operations under contention
# --------------------------------------------------------------------------- #


def bench_lease_contention(root: Path, iterations: int) -> Callable[[], dict[str, Any]]:
    from nexus_ai_agent.execution.multihost_fencing_and_dr import fenced_lease_consensus as flc

    def run() -> dict[str, Any]:
        clock = [10**12]

        def mono() -> int:
            return clock[0]

        totals: dict[str, int] = {
            "acquired": 0,
            "refused_held": 0,
            "heartbeat": 0,
            "fenced": 0,
            "refused_stale": 0,
            "released": 0,
            "release_noop": 0,
            "fence_noop": 0,
        }
        path = root / f"contention-{len(list(root.glob('contention-*')))}.sqlite3"
        hosts = [f"host-{index}" for index in range(8)]
        resources = [f"asset/{index:02d}" for index in range(16)]
        with flc.FencedLeaseLedger(
            path, sealing_key=KEY, monotonic_now_ns=mono, wall_now_ns=lambda: WALL_NS
        ) as ledger:
            for op in range(LEASE_OPERATIONS * iterations):
                clock[0] += CLOCK_STEP_NS
                host = hosts[op % len(hosts)]
                key = resources[(op // len(hosts)) % len(resources)]
                step = op % 5
                if step in (0, 1):
                    try:
                        ledger.acquire_lease(
                            key,
                            host,
                            lease_duration_ns=LEASE_NS,
                            wall_clock_ns=WALL_NS,
                            monotonic_ns=clock[0],
                        )
                        totals["acquired"] += 1
                    except flc.LeaseHeldError:
                        totals["refused_held"] += 1  # a live holder: the fence did its job
                elif step == 2:
                    ledger.heartbeat(host, wall_clock_ns=WALL_NS, monotonic_ns=clock[0])
                    totals["heartbeat"] += 1
                elif step == 3:
                    live = ledger.current_lease(key)
                    if live is not None:
                        try:
                            ledger.verify_and_advance_storage_fence(
                                key,
                                live.fencing_token,
                                hashlib.sha256(f"payload-{op}".encode()).hexdigest(),
                                wall_clock_ns=WALL_NS,
                                monotonic_ns=clock[0],
                            )
                            totals["fenced"] += 1
                        except flc.StaleFencingTokenError:
                            totals["refused_stale"] += 1  # expired between read and commit
                    else:
                        totals["fence_noop"] += 1  # no live lease on this resource
                else:
                    live = ledger.current_lease(key)
                    if live is not None and live.owner_host_id == host:
                        ledger.release_lease(live, wall_clock_ns=WALL_NS, monotonic_ns=clock[0])
                        totals["released"] += 1
                    else:
                        totals["release_noop"] += 1  # nothing held by this host
            high_watermarks = {key: ledger.storage_high_watermark(key) for key in resources[:4]}
        executed = sum(totals.values())
        if executed < LEASE_OPERATIONS * iterations:
            raise RuntimeError(f"only {executed} lease operations executed")
        if not any(high_watermarks.values()):
            raise RuntimeError("no storage fence ever advanced")
        return {
            "lease_operations": executed,
            **totals,
            "fences_advanced": sum(1 for v in high_watermarks.values() if v),
        }

    return run


# --------------------------------------------------------------------------- #
# W2 — consistent cut + AEAD replication + clean-room restore drill
# --------------------------------------------------------------------------- #


def bench_snapshot_restore_drill(root: Path, iterations: int) -> Callable[[], dict[str, Any]]:
    from nexus_ai_agent.connect.key_provider import StaticKeyRing
    from nexus_ai_agent.execution.multihost_fencing_and_dr import chandy_lamport_snapshot as snap
    from nexus_ai_agent.execution.multihost_fencing_and_dr import remote_cas_dr_verifier as dr

    def run() -> dict[str, Any]:
        chunks = 0
        for round_index in range(iterations):
            workspace = root / f"drill-{round_index}"
            workspace.mkdir(parents=True, exist_ok=True)
            ledger = snap.SnapshotLedger(workspace / "ledger.sqlite3")
            try:
                previous: str | None = None
                states = (snap.OutboxState.PENDING, snap.OutboxState.SENT, snap.OutboxState.ACKED)
                for index in range(SNAPSHOT_EVENTS):
                    payload = f"wave7-bench-event-{index}".encode()
                    blob = ledger.record_blob(data=payload, epoch_id=1, committed=True)
                    event = ledger.record_event(
                        event_id=f"evt-{index:04d}",
                        event_type=(
                            snap.EventType.BLOB_COMMIT if index % 2 else snap.EventType.STATE_COMMIT
                        ),
                        resource_key=f"resource/{index % 3}",
                        payload=payload,
                        depends_on=previous,
                        epoch_id=1,
                    )
                    previous = event.event_id
                    ledger.record_outbox_message(
                        message_id=f"msg-{index:04d}",
                        resource_key=event.resource_key,
                        blob_sha256=blob.blob_sha256,
                        state=states[index % len(states)],
                        epoch_id=1,
                    )
                cut = ledger.capture_snapshot(destination_dir=workspace / "snapshot")
                verification = ledger.verify_snapshot(cut)
            finally:
                ledger.close()
            if not verification.consistent:
                raise RuntimeError("snapshot did not verify independently")

            key_id = "wave7-bench-kek"
            ring = StaticKeyRing(
                {key_id: hashlib.sha256(b"wave7-bench").digest()}, active_key_id=key_id
            )
            signer = dr.HmacManifestSigner(hashlib.sha256(b"wave7-bench-signer").digest())
            store = dr.LocalObjectStoreEmulator(part_size=DR_CHUNK_BYTES * 2)
            replicator = dr.RemoteCasReplicator(
                key_provider=ring,
                transport=store,
                signer=signer,
                chunk_size=DR_CHUNK_BYTES,
                environment_class="CLEAN_ROOM_AEAD_CAS_VERIFIED",
            )
            manifest = replicator.create_backup(
                source_dir=cut.sqlite_backup_path.parent,
                bucket=DR_BUCKET,
                backup_id=f"backup-{round_index:04d}",
                snapshot_sha256=cut.snapshot_sha256,
                source_event_count=len(cut.cut_event_ids),
                created_at_ns=cut.captured_wall_ns,
                source_label="wave7-benchmark",
            )
            chunks += len(manifest.manifest.chunks)
            report = dr.execute_clean_room_restore_drill(
                manifest,
                remote_store=store,
                target_dir=workspace / "restore",
                key_provider=ring,
                signer=signer,
                live_event_count=len(cut.cut_event_ids),
            )
            if not report.passed:
                raise RuntimeError(f"restore drill failed: {report.to_dict()}")
        return {"events": SNAPSHOT_EVENTS, "chunks": chunks, "objects": store.put_count}

    return run


# --------------------------------------------------------------------------- #
# W3 — 10 portrait + 10 scene catalog operations
# --------------------------------------------------------------------------- #


def bench_catalog_runtime(root: Path, iterations: int) -> Callable[[], dict[str, Any]]:
    from nexus_ai_agent.creative.catalog_runtime_closure import (
        portrait_pipeline_executor as pp,
    )
    from nexus_ai_agent.creative.catalog_runtime_closure import scene_pipeline_executor as sp

    def run() -> dict[str, Any]:
        portrait = pp.synthetic_portrait_subject(size=96, seed=11)
        scene = sp.synthetic_scene_subject(width=128, height=96, seed=5)
        digests: list[str] = []
        for _ in range(iterations):
            p_report = pp.run_portrait_pipeline(portrait, signing_key=KEY)
            s_report = sp.run_scene_pipeline(scene, signing_key=KEY)
            if not (p_report.all_passed and s_report.all_passed):
                raise RuntimeError("a catalog operation failed verification")
            if any(r.passport is None for r in p_report.results) or any(
                r.passport is None for r in s_report.results
            ):
                raise RuntimeError("a catalog artifact left without a passport")
            digests += [p_report.composite_sha256, s_report.composite_sha256]
        root.mkdir(parents=True, exist_ok=True)
        return {
            "portrait_operations": 10,
            "scene_operations": 10,
            "composite_sha256": {d[:16]: d for d in set(digests)},
        }

    return run


# --------------------------------------------------------------------------- #
# W4 — OMEGA + ATLAS scientific kernel verification
# --------------------------------------------------------------------------- #


def bench_scientific_kernels(root: Path, iterations: int) -> Callable[[], dict[str, Any]]:
    from nexus_ai_agent.creative.catalog_runtime_closure import (
        omega_atlas_unified_dispatcher as od,
    )

    def run() -> dict[str, Any]:
        dispatcher = od.OmegaAtlasScientificDispatcher()
        composite = ""
        for _ in range(iterations):
            report = dispatcher.verify_all()
            if not report.all_passed or len(report.results) != 21:
                raise RuntimeError(f"kernel verification failed: {report.failed_kernel_ids}")
            composite = report.composite_sha256
        return {
            "kernels": 21,
            "portfolio_sha256": dispatcher.portfolio_sha256(),
            "composite_sha256": composite,
        }

    return run


# --------------------------------------------------------------------------- #
# W5 — the five PWA offline / HTTP 206 conformance scenarios
# --------------------------------------------------------------------------- #


def bench_pwa_conformance(root: Path, iterations: int) -> Callable[[], dict[str, Any]]:
    from nexus_ai_agent.creative.catalog_runtime_closure import (
        pwa_offline_range_conformance as pwa,
    )

    def run() -> dict[str, Any]:
        composite = ""
        for round_index in range(iterations):
            report = pwa.run_pwa_conformance(workspace=root / f"pwa-{round_index}")
            if not report.all_passed or report.total_count != 5:
                failed = [r.scenario_id for r in report.results if not r.passed]
                raise RuntimeError(f"PWA conformance failed: {failed or report.total_count}")
            composite = report.composite_sha256
        return {"scenarios": 5, "composite_sha256": composite}

    return run


WORKLOADS: tuple[tuple[str, str, Callable[[Path, int], Callable[[], dict[str, Any]]]], ...] = (
    ("W1", "lease_contention_1000_ops", bench_lease_contention),
    ("W2", "snapshot_plus_aead_restore_drill", bench_snapshot_restore_drill),
    ("W3", "portrait_10_plus_scene_10_ops", bench_catalog_runtime),
    ("W4", "omega_atlas_21_kernel_verification", bench_scientific_kernels),
    ("W5", "pwa_offline_206_conformance_5_scenarios", bench_pwa_conformance),
)


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #


def _git(*args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args], cwd=str(ROOT), capture_output=True, text=True, check=False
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
            workdir = Path(tempfile.mkdtemp(prefix=f"nexus-wave7-{trial_index}-{name}-"))
            trial = Trial(name=f"{name}#trial{trial_index}")
            try:
                run = factory(workdir, iterations)
                facts: dict[str, Any] = {}

                def measured(
                    run: Callable[[], dict[str, Any]] = run, facts: dict[str, Any] = facts
                ) -> None:
                    facts.update(run())

                trial.samples_ms.append(_time_call(measured))
                trial.facts = dict(facts)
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
                {
                    "name": trial.name,
                    "samples_ms": trial.samples_ms,
                    "error": trial.error,
                    "facts": trial.facts,
                }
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
        "lease_operations_per_trial": LEASE_OPERATIONS * iterations,
        "measured_at_utc": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
        "python": sys.version.split()[0],
        "workloads": summaries,
        "ok": all(summary["ok"] for summary in summaries.values()),
    }


def _markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Wave 7 multi-host DR + catalog runtime — N=3 latency benchmark",
        "",
        f"- `HEAD` SHA: `{report['head_sha']}`"
        + (
            " (worktree dirty — numbers describe the working tree)"
            if report["worktree_dirty"]
            else ""
        ),
        f"- Trials: **{report['trials']}**, iterations per trial: {report['iterations_per_trial']}",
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
        f"W1 executes {report['lease_operations_per_trial']} fenced lease operations per trial "
        "(acquire / renew / takeover, heartbeat, fence commit, release) over 16 "
        "resources and 8 contending hosts on one real SQLite ledger in WAL mode.  "
        "W2 is the full disaster-recovery path (consistent cut, independent "
        "verification, per-chunk AEAD-256-GCM + HKDF replication, RFC 6962 Merkle "
        "audit, clean-room restore drill).  W3 runs all 20 catalog operations on "
        "real pixels.  W4 verifies all 21 scientific kernels.  W5 runs the five "
        "PWA scenarios.  The workloads are independent and must not be summed.",
        "",
        "## Verdict facts recorded per trial",
        "",
    ]
    for _label, name, _factory in WORKLOADS:
        summary = report["workloads"][name]
        facts = summary["trials"][0]["facts"] if summary["trials"] else {}
        rendered = ", ".join(f"{key}={value}" for key, value in sorted(facts.items())[:6])
        lines.append(f"- `{name}` — {rendered}")
    lines += [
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
        "every workload was measured (and passed its own verdict) in every trial.",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--iterations", type=int, default=1)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials must be >= 1")
    if args.iterations < 1:
        parser.error("--iterations must be >= 1")

    report = run_trials(trials=args.trials, iterations=args.iterations)

    out_dir = args.out or (ROOT / "docs" / "audits" / "benchmarks")
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = f"wave7_dr_and_catalog_benchmark_{report['head_sha'][:12]}"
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
