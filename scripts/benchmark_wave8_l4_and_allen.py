#!/usr/bin/env python3
"""Wave 8 — N=3 Empirical Latency Benchmark for L4 Canary/Replay & Allen Algebra.

Measures six real end-to-end Wave 8 workloads across N=3 independent fresh
temporary directories (real SQLite WAL on disk, real Ed25519 + HMAC-SHA256,
real RFC 8785 JCS canonicalization, real 94-operation runtime registry, real
O(n^3) Allen path-consistency closure, and exact rational Fraction/RationalTime
non-linear trim calculus):

  W1  ``deterministic_replay_oracle``           K=5 isolated trials + Harrell-Davis quantiles
  W2  ``wald_sprt_canary_gate``                 Wald SPRT (N=600) + W_1/KS + 1h/6h SLO burn
  W3  ``universal_operation_surface_contract``  94-op live registry + JCS idempotency check
  W4  ``l4_certification_orchestrator``         SQLite WAL + Golden + Ed25519/HMAC L4 bundle
  W5  ``allen_interval_algebra``                16-node O(n^3) path closure + NTSC audit
  W6  ``nonlinear_trim_calculus``               Ripple/Roll/Slip/Slide + 3/4-pt + J/L split

Honest N=3 Statistical & Execution-Tier Disclosure
--------------------------------------------------
With N=3 independent trials, nearest-rank ``p95`` equals ``max`` by construction
and is a sample bound, never an extrapolated tail claim.  ``execution_tier`` is
``DETERMINISTIC_CANARY_REPLAY`` with ``live_multi_region_cluster_verified: false``.

Usage::

    python scripts/benchmark_wave8_l4_and_allen.py --require-clean
    python scripts/benchmark_wave8_l4_and_allen.py --out /tmp/bench_check
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

REPORT_SCHEMA = "nexus.wave8.l4_and_allen_benchmark.v1"
#: The only execution tier these numbers are measured in.  It is stated so a
#: reader can never mistake a single-host deterministic replay for a production
#: or multi-region measurement.
EXECUTION_TIER = "DETERMINISTIC_CANARY_REPLAY"
EXECUTION_TIERS = frozenset({EXECUTION_TIER})
#: A bare 40-hex revision.  Never ``<sha>-dirty``: a dirty tree has no revision.
REVISION_RE = re.compile(r"[0-9a-f]{40}")


@dataclass
class TrialMeasurement:
    """Latency samples (ms) recorded during one isolated trial directory run."""

    trial_name: str
    samples_ms: list[float] = field(default_factory=list)
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


def _nearest_rank_percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    idx = max(0, min(len(sorted_vals) - 1, math.ceil(q * len(sorted_vals)) - 1))
    return sorted_vals[idx]


def _summarise(samples: list[float]) -> dict[str, float]:
    ordered = sorted(samples)
    return {
        "n": float(len(ordered)),
        "median_ms": statistics.median(ordered) if ordered else 0.0,
        "p95_ms": _nearest_rank_percentile(ordered, 0.95),
        "stddev_ms": statistics.stdev(ordered) if len(ordered) > 1 else 0.0,
        "min_ms": ordered[0] if ordered else 0.0,
        "max_ms": ordered[-1] if ordered else 0.0,
    }


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def _git_state() -> tuple[str, bool]:
    """The exact 40-hex revision and whether the worktree is dirty.

    The revision is *always* bare hex (defect EV-1: it used to be
    ``<sha>-dirty``, a string that names no commit, so the artifact could not be
    head-bound).  Dirtiness is reported separately and refuses to produce an
    artifact at all — see :func:`validate_artifact`.
    """
    sha = _git("rev-parse", "HEAD")
    if not REVISION_RE.fullmatch(sha):
        raise RuntimeError(f"git rev-parse HEAD did not yield a 40-hex revision: {sha!r}")
    dirty = bool(_git("status", "--porcelain"))
    return sha, dirty


def validate_artifact(report: dict[str, Any], head_sha: str | None = None) -> list[str]:
    """Every reason *report* is not honest, head-bound evidence (empty means valid).

    Same contract as ``scripts/benchmark_wave9_real_media_slice.py``: a bare
    40-hex ``source_revision`` equal to ``git.head_sha``, ``git.dirty`` false, a
    declared execution tier on every row, and an explicit truth statement that
    claims neither production nor L4.
    """
    problems: list[str] = []
    if report.get("schema") != REPORT_SCHEMA:
        problems.append(f"schema {report.get('schema')!r} != {REPORT_SCHEMA!r}")
    raw_git = report.get("git")
    git: dict[str, Any] = raw_git if isinstance(raw_git, dict) else {}
    if git.get("dirty") is not False:
        problems.append("git.dirty is not False")
    revision = report.get("source_revision")
    if not isinstance(revision, str) or not REVISION_RE.fullmatch(revision):
        problems.append(f"source_revision {revision!r} is not a bare 40-hex revision")
    if isinstance(revision, str) and "-dirty" in revision:
        problems.append(f"source_revision {revision!r} is dirty")
    if isinstance(revision, str) and git.get("head_sha") not in (None, revision):
        problems.append("source_revision does not match git.head_sha")
    if head_sha is not None and revision != head_sha:
        problems.append(f"source_revision {revision!r} != HEAD {head_sha!r}")
    truth = report.get("truth")
    truth_block: dict[str, Any] = truth if isinstance(truth, dict) else {}
    if truth_block.get("production") is not False:
        problems.append("truth.production is not False")
    if truth_block.get("l4") is not False:
        problems.append("truth.l4 is not False")
    raw_workloads = report.get("workloads")
    workloads: dict[str, Any] = raw_workloads if isinstance(raw_workloads, dict) else {}
    if not workloads:
        problems.append("no workload rows")
    for name, row in workloads.items():
        tier = row.get("execution_tier") if isinstance(row, dict) else None
        if tier not in EXECUTION_TIERS:
            problems.append(f"{name}: execution_tier {tier!r} not in {sorted(EXECUTION_TIERS)}")
    return problems


# --------------------------------------------------------------------------- #
# Six Real Wave 8 Workloads
# --------------------------------------------------------------------------- #
def _workload_w1_replay_oracle(_workdir: Path) -> None:
    from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
        DeterministicReplayOracle,
        DeterministicReplayVerdict,
    )

    oracle = DeterministicReplayOracle(min_required_trials=3)
    report = oracle.verify_canonical_operation(
        "color.adjust_exposure",
        {"clip_asset_id": "bench-clip-01", "exposure_ev": 0.35},
        trial_count=5,
    )
    if report.verdict != DeterministicReplayVerdict.PROVEN_DETERMINISTIC:
        raise RuntimeError(f"unexpected replay verdict: {report.verdict}")


def _workload_w2_wald_canary_gate(_workdir: Path) -> None:
    from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
        CanaryDecision,
        WaldSPRTCanaryGate,
    )

    gate = WaldSPRTCanaryGate()
    baseline = [18.0 + (i % 11) * 0.35 for i in range(100)]
    canary = [18.1 + (i % 11) * 0.35 for i in range(100)]
    report = gate.evaluate(
        operation_id="color.adjust_exposure",
        canary_observations=600,
        canary_failures=0,
        baseline_latencies_ms=baseline,
        canary_latencies_ms=canary,
        short_window_failures=0,
        short_window_observations=1000,
        long_window_failures=0,
        long_window_observations=6000,
    )
    if report.overall_decision != CanaryDecision.PROMOTE_CANARY:
        raise RuntimeError(f"unexpected canary decision: {report.overall_decision}")


def _workload_w3_surface_contracts(_workdir: Path) -> None:
    from nexus_ai_agent.verification.l4_canary_and_replay import (
        UniversalSurfaceContractRegistry,
    )

    registry = UniversalSurfaceContractRegistry.from_runtime_registry(
        certified_l4_operations=("color.adjust_exposure",)
    )
    if len(registry.contracts) < 94:
        raise RuntimeError(f"expected >= 94 runtime contracts, got {len(registry.contracts)}")
    receipt = registry.validate_payload(
        "color.adjust_exposure",
        "bench-certifier",
        {"clip_asset_id": "asset-bench-001"},
        strict_pydantic=True,
    )
    if not receipt.valid:
        raise RuntimeError(f"contract validation failed: {receipt.violations}")


def _workload_w4_l4_orchestrator_wal(workdir: Path) -> None:
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorRole,
        ActorStatus,
        L4CertificationLedgerStore,
        verify_certification_bundle_signatures,
    )

    db_file = workdir / f"l4_bench_{time.time_ns()}.sqlite3"
    baseline = [19.0 + (i % 7) * 0.25 for i in range(40)]
    canary = [19.1 + (i % 7) * 0.25 for i in range(40)]
    with L4CertificationLedgerStore(db_file) as store:
        store.upsert_actor("bench-owner", role=ActorRole.OWNER, status=ActorStatus.ACTIVE)
        store.upsert_actor("bench-approver", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        store.record_approval(
            "color.adjust_exposure",
            {"clip_asset_id": "asset-bench-001"},
            "bench-approver",
        )
        bundle = store.certify_operation(
            actor_id="bench-owner",
            operation_id="color.adjust_exposure",
            payload={"clip_asset_id": "asset-bench-001"},
            canary_observations=600,
            canary_failures=0,
            short_window_observations=600,
            long_window_observations=3600,
            baseline_latencies_ms=baseline,
            canary_latencies_ms=canary,
            trial_count=3,
            run_golden_workflow=True,
        )
        if not bundle.certified:
            raise RuntimeError("expected L4 certification bundle to certify cleanly")
        if not verify_certification_bundle_signatures(bundle, key_ring=store.key_ring):
            raise RuntimeError("bundle dual-signature verification failed")


def _workload_w5_allen_algebra(_workdir: Path) -> None:
    from nexus_ai_agent.creative.editorial_interval_algebra.allen_interval_algebra import (
        AllenConstraintNetwork,
        AllenRelation,
        RationalTimeSpan,
        TimelineClipInterval,
        analyze_timeline_topology,
        make_rational_time,
    )

    net = AllenConstraintNetwork([f"clip_{i:02d}" for i in range(16)])
    for idx in range(15):
        rel = AllenRelation.MEETS if idx % 2 == 0 else AllenRelation.BEFORE
        net.add_constraint(f"clip_{idx:02d}", f"clip_{idx + 1:02d}", (rel,))
    closure = net.propagate_path_consistency()
    if not closure.is_consistent:
        raise RuntimeError("16-node chain unexpectedly inconsistent")

    ntsc = Fraction(1001, 24000)
    clips = [
        TimelineClipInterval(
            clip_id=f"c_{k}",
            span=RationalTimeSpan(
                make_rational_time(k * 48, ntsc),
                make_rational_time((k + 1) * 48, ntsc),
            ),
        )
        for k in range(12)
    ]
    audit = analyze_timeline_topology(clips)
    if not audit.span_conserved or len(audit.sample_accurate_cuts) != 11:
        raise RuntimeError("NTSC timeline topology audit conservation check failed")


def _workload_w6_nonlinear_trim_calculus(_workdir: Path) -> None:
    from nexus_ai_agent.creative.editorial_interval_algebra.allen_interval_algebra import (
        make_rational_time,
    )
    from nexus_ai_agent.creative.editorial_interval_algebra.nonlinear_trim_calculus import (
        EditorialClip,
        TrimEdge,
        apply_jl_split_edit,
        ripple_trim,
        roll_trim,
        slide_trim,
        slip_trim,
        solve_three_point_and_four_point_edit,
    )

    fps = Fraction(1, 24)
    c1 = EditorialClip(
        clip_id="c1",
        asset_id="a1",
        timeline_in=make_rational_time(0, fps),
        timeline_out=make_rational_time(100, fps),
        source_in=make_rational_time(24, fps),
        source_out=make_rational_time(124, fps),
        source_min_bound=make_rational_time(0, fps),
        source_max_bound=make_rational_time(240, fps),
    )
    c2 = EditorialClip(
        clip_id="c2",
        asset_id="a2",
        timeline_in=make_rational_time(100, fps),
        timeline_out=make_rational_time(200, fps),
        source_in=make_rational_time(24, fps),
        source_out=make_rational_time(124, fps),
        source_min_bound=make_rational_time(0, fps),
        source_max_bound=make_rational_time(240, fps),
    )
    c3 = EditorialClip(
        clip_id="c3",
        asset_id="a3",
        timeline_in=make_rational_time(200, fps),
        timeline_out=make_rational_time(300, fps),
        source_in=make_rational_time(24, fps),
        source_out=make_rational_time(124, fps),
        source_min_bound=make_rational_time(0, fps),
        source_max_bound=make_rational_time(240, fps),
    )
    timeline = (c1, c2, c3)
    r_res = ripple_trim(timeline, "c1", TrimEdge.OUT, make_rational_time(6, fps))
    ro_res = roll_trim(timeline, "c1", "c2", make_rational_time(6, fps))
    sl_res = slip_trim(timeline, "c2", make_rational_time(-4, fps))
    sd_res = slide_trim(timeline, "c1", "c2", "c3", make_rational_time(5, fps))
    sol = solve_three_point_and_four_point_edit(
        source_in=make_rational_time(0, fps),
        source_out=make_rational_time(96, fps),
        record_in=make_rational_time(0, fps),
        record_out=make_rational_time(48, fps),
    )
    jl = apply_jl_split_edit(
        left_clip=c1,
        right_clip=c2,
        audio_cut_offset=make_rational_time(-6, fps),
        crossfade_duration=make_rational_time(12, fps),
        left_rms_samples=[0.5 for _ in range(128)],
        right_rms_samples=[0.5 for _ in range(128)],
        rho=0.0,
    )
    if (
        ro_res.duration_delta.seconds != 0
        or sl_res.duration_delta.seconds != 0
        or sd_res.duration_delta.seconds != 0
        or r_res.duration_delta.seconds != Fraction(6, 24)
        or sol.playback_rate != Fraction(2, 1)
        or not jl.energy_conserved
    ):
        raise RuntimeError("non-linear trim invariant failed during benchmark")


WORKLOADS: tuple[tuple[str, str, Callable[[Path], None]], ...] = (
    ("W1", "deterministic_replay_oracle_k5", _workload_w1_replay_oracle),
    ("W2", "wald_sprt_w1_ks_slo_canary_gate", _workload_w2_wald_canary_gate),
    ("W3", "universal_surface_contracts_94_ops", _workload_w3_surface_contracts),
    ("W4", "l4_certification_orchestrator_wal_e2e", _workload_w4_l4_orchestrator_wal),
    ("W5", "allen_interval_algebra_16node_closure", _workload_w5_allen_algebra),
    ("W6", "nonlinear_trim_calculus_6ops_exact_q", _workload_w6_nonlinear_trim_calculus),
)


def run_benchmark(*, trials: int = 3, iterations_per_trial: int = 1) -> dict[str, Any]:
    head_sha, dirty = _git_state()
    per_workload: dict[str, list[TrialMeasurement]] = {name: [] for _, name, _ in WORKLOADS}

    # Run 1 untimed warm-up pass per workload so cold module import / runtime
    # registry / SQLite initialization does not skew Trial 1 of the N=3 run.
    for _label, name, fn in WORKLOADS:
        with tempfile.TemporaryDirectory(prefix=f"wave8_bench_warmup_{name}_") as warmup_raw:
            fn(Path(warmup_raw))

    for trial_idx in range(1, trials + 1):
        for _label, name, fn in WORKLOADS:
            with tempfile.TemporaryDirectory(
                prefix=f"wave8_bench_t{trial_idx}_{name}_"
            ) as workdir_raw:
                workdir = Path(workdir_raw)
                rec = TrialMeasurement(trial_name=f"trial_{trial_idx}")
                try:
                    for _ in range(iterations_per_trial):
                        t0 = time.perf_counter_ns()
                        fn(workdir)
                        elapsed_ms = float(time.perf_counter_ns() - t0) / 1_000_000.0
                        rec.samples_ms.append(elapsed_ms)
                except Exception as exc:  # noqa: BLE001
                    rec.error = f"{type(exc).__name__}: {exc}"
                per_workload[name].append(rec)

    summaries: dict[str, Any] = {}
    for _label, name, _fn in WORKLOADS:
        records = per_workload[name]
        pooled = [s for r in records for s in r.samples_ms]
        summaries[name] = {
            "trials": [
                {"name": r.trial_name, "samples_ms": r.samples_ms, "error": r.error}
                for r in records
            ],
            "samples_ms": pooled,
            "execution_tier": EXECUTION_TIER,
            **_summarise(pooled),
            "ok": all(r.ok for r in records),
        }

    return {
        "schema": REPORT_SCHEMA,
        "source_revision": head_sha,
        "head_sha": head_sha,
        "worktree_dirty": dirty,
        "git": {
            "head_sha": head_sha,
            "short": head_sha[:12],
            "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": dirty,
        },
        "truth": {
            "execution_scope": (
                "single-host deterministic canary replay; no production or multi-region claim"
            ),
            "production": False,
            "l4": False,
        },
        "execution_tier": EXECUTION_TIER,
        "live_multi_region_cluster_verified": False,
        "trials": trials,
        "iterations_per_trial": iterations_per_trial,
        "measured_at_utc": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime()),
        "python": sys.version.split()[0],
        "workloads": summaries,
        "ok": all(item["ok"] for item in summaries.values()),
    }


def _render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Wave 8 — L4 Canary/Replay & Allen Interval Algebra N=3 Latency Benchmark",
        "",
        f"- `source_revision`: `{report['source_revision']}` "
        f"(`{report['git']['branch']}`, dirty=`{report['git']['dirty']}`)",
        "- Head-bound: numbers measured on exactly this revision, no local change",
        f"- Truth: production=`{report['truth']['production']}`, "
        f"L4=`{report['truth']['l4']}` — {report['truth']['execution_scope']}",
        f"- Execution tier: `{report['execution_tier']}` "
        f"(`live_multi_region_cluster_verified={report['live_multi_region_cluster_verified']}`)",
        f"- Trials: **{report['trials']}** "
        f"(iterations per trial: **{report['iterations_per_trial']}**)",
        f"- Measured at: `{report['measured_at_utc']}` on CPython `{report['python']}`",
        "- Limit: N=3 deterministic single-host replay — **not a production tail estimate**",
        "  and not L4 evidence; the p95 shown is the observed 3-sample upper bound.",
        "",
        "| # | Workload | Samples | Median (ms) | p95 (ms) | Stddev (ms) | Min (ms) | Max (ms) |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for label, name, _fn in WORKLOADS:
        s = report["workloads"][name]
        lines.append(
            f"| {label} | `{name}` | {int(s['n'])} | {s['median_ms']:.3f} | "
            f"{s['p95_ms']:.3f} | {s['stddev_ms']:.3f} | "
            f"{s['min_ms']:.3f} | {s['max_ms']:.3f} |"
        )
    lines += [
        "",
        "## Methodological & Statistical Notes",
        "",
        f"- Each of the **N={report['trials']}** trials creates a fresh temporary directory",
        "  (fresh SQLite WAL database, fresh evidence ledger, fresh replay workspaces).",
        "- At **N=3**, nearest-rank `p95` equals `max` by construction and represents the",
        "  observed 3-trial sample upper bound rather than an extrapolated tail quantile.",
        "- All measurements execute in deterministic single-host sandbox geometry",
        "  (`execution_tier = DETERMINISTIC_CANARY_REPLAY`,",
        "  `live_multi_region_cluster_verified = false`).",
        "",
        "## Per-Trial Samples (ms)",
        "",
    ]
    for _label, name, _fn in WORKLOADS:
        s = report["workloads"][name]
        per_trial = ", ".join(
            f"{t['name']}: {t['samples_ms'][0]:.3f}"
            if t["samples_ms"]
            else f"{t['name']}: ERROR({t['error']})"
            for t in s["trials"]
        )
        lines.append(f"- `{name}` — {per_trial}")
    lines += [
        "",
        f"**Overall: {'PASS' if report['ok'] else 'FAIL'}**",
        "",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--iterations", type=int, default=1)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--output-json", type=Path, default=None)
    parser.add_argument("--output-md", type=Path, default=None)
    parser.add_argument(
        "--require-clean",
        action="store_true",
        help="fail closed if git status --porcelain is non-empty before writing artifacts",
    )
    args = parser.parse_args(argv)

    if args.trials < 3:
        parser.error("--trials must be >= 3")
    if args.iterations < 1:
        parser.error("--iterations must be >= 1")

    revision, is_dirty = _git_state()
    if is_dirty:
        print(
            "ERROR: worktree is dirty; git status --porcelain is not empty, so the "
            "numbers could not be attributed to a revision (#EV-1). Commit first.",
            file=sys.stderr,
        )
        return 2

    report = run_benchmark(trials=args.trials, iterations_per_trial=args.iterations)
    problems = validate_artifact(report, _git("rev-parse", "HEAD"))
    if problems:
        for problem in problems:
            print(f"invalid benchmark artifact: {problem}", file=sys.stderr)
        return 3
    if report["source_revision"] != revision:
        print(
            "ERROR: HEAD moved while benchmarking; the numbers are unattributable", file=sys.stderr
        )
        return 3
    out_dir = args.out if args.out is not None else (ROOT / "docs" / "benchmarks")
    out_dir.mkdir(parents=True, exist_ok=True)
    sha12 = str(report["head_sha"])[:12]
    stem = f"wave8_l4_and_allen_{sha12}"
    json_path = args.output_json if args.output_json is not None else (out_dir / f"{stem}.json")
    md_path = args.output_md if args.output_md is not None else (out_dir / f"{stem}.md")
    json_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.parent.mkdir(parents=True, exist_ok=True)

    json_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(_render_markdown(report), encoding="utf-8")

    for label, name, _fn in WORKLOADS:
        s = report["workloads"][name]
        print(
            f"  ({label}) {name}: median={s['median_ms']:.3f}ms "
            f"p95={s['p95_ms']:.3f}ms stddev={s['stddev_ms']:.3f}ms ok={s['ok']}"
        )
    digest = hashlib.sha256(json_path.read_bytes()).hexdigest()
    print(f"HEAD: {report['head_sha']}")
    print(f"JSON: {json_path} (sha256={digest[:16]})")
    print(f"MD:   {md_path}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
