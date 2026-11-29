#!/usr/bin/env python3
"""Wave 6 — N=3 latency benchmark for the PUBG-style appearance marketplace.

Six paths are measured against the *shipped* package with real objects on a
real disk (real SQLite with WAL, real files, real HTTP-206 range slicing,
real HMAC, real MP4/WAV/passport artifacts):

  (a) ``catalog_build_and_verify`` — default marketplace catalog build plus
      RFC 6962 / HMAC signature verification of every canonical pack
  (b) ``pack_install_chunked_206`` — full install of the six canonical packs
      through ``DevicePwaPackInstaller`` (quota check, CAS, SQLite state)
  (c) ``handoff_token_issue_and_resolve`` — signed device handoff token
      issue plus resolver ``RESOLVED`` path
  (d) ``morpheus_appearance_synthesis`` — MORPHEUS Wu-Tang-style multi-physics
      appearance synthesis over the resolved refs (24x24 frame)
  (e) ``bridge_counterfactual_seal_verify`` — PROMETHEUS bridge base universe,
      U1 counterfactual branch evaluation and passport re-verification
  (f) ``l4_verifier_full_chain`` — ``verify_playground_marketplace_l4`` full
      acceptance chain, the headline SURFACE_PROVEN measurement

Three independent trials are run.  Every trial re-creates its working
directory from scratch, so a trial cannot be warmed by the previous one, and
the report carries the per-trial samples *and* the pooled nearest-rank
median / p95 / standard deviation rather than a single cherry-picked number.

Why N=3 and not N=1
-------------------
A single timing is not a measurement.  The spread across trials is the part
of the number that matters: a p95 far above the median means the path has a
scheduling tail, and a stddev near zero across three fresh directories is the
only evidence that the median is reproducible at all.  Three is the smallest
N that can show a spread; it is stated plainly rather than dressed up as a
significance test, which three samples cannot support.

The report is bound to the exact git SHA of the worktree, suffixed ``-dirty``
when the worktree has uncommitted changes, so a number can never be quoted
against a tree it was not measured on.

Usage::

    python scripts/benchmark_wave6_playground_marketplace.py             # N=3
    python scripts/benchmark_wave6_playground_marketplace.py --trials 5
    python scripts/benchmark_wave6_playground_marketplace.py --out-dir /tmp/bench

Exit code 0 means "every path was measured in every trial".  A path that
raises is reported as an error, not silently skipped, and the process exits 1.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:  # pragma: no cover - import bootstrap
    sys.path.insert(0, str(ROOT / "src"))

REPORT_SCHEMA = "nexus.playground_marketplace.wave6_benchmark.v1"
BENCH_SIGNING_KEY = "wave6-benchmark-signing-key-0123456789abcdef"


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


def _time_call(fn: Any) -> float:
    started = time.perf_counter()
    fn()
    return (time.perf_counter() - started) * 1000.0


def _one_trial(base: Path) -> dict[str, float]:
    """Run every path once against a fresh directory tree."""
    from fractions import Fraction

    import numpy as np

    from nexus_ai_agent.creative.playground_marketplace import (
        AppearanceAssetResolver,
        AppearanceCreativeIntent,
        CounterfactualInterventionSpec,
        DevicePwaPackInstaller,
        MorpheusPortraitAppearanceSynthesizer,
        PrometheusStudioProductBridge,
        SignedDeviceAssetHandoffToken,
        build_default_marketplace_catalog,
        verify_playground_marketplace_l4,
    )
    from nexus_ai_agent.creative.playground_marketplace.appearance_catalog import (
        CANONICAL_PACK_IDS,
    )

    base.mkdir(parents=True, mode=0o700, exist_ok=False)
    metrics: dict[str, float] = {}

    # (a) catalog build + signature verification
    holder: dict[str, Any] = {}

    def _catalog() -> Any:
        catalog = build_default_marketplace_catalog()
        for bundle in catalog.list_packs():
            bundle.verify_signatures(catalog.key_ring)
        holder["catalog"] = catalog

    metrics["catalog_build_and_verify_ms"] = _time_call(_catalog)
    catalog = holder["catalog"]

    device_root = base / "device"
    output_root = base / "output"
    packs = catalog.list_packs()

    with DevicePwaPackInstaller(
        device_root=device_root, catalog=catalog, quota_limit_bytes=64 * 1024 * 1024
    ) as installer:
        # (b) chunked install over HTTP 206 range slices, quota + CAS + SQLite
        def _install_all() -> None:
            for pack_id in CANONICAL_PACK_IDS:
                report = installer.download_pack_chunked(pack_id, chunk_size_bytes=4096)
                if report.state.value != "ACTIVE":
                    raise RuntimeError(f"pack {pack_id} did not reach ACTIVE: {report.state}")

        metrics["pack_install_chunked_206_ms"] = _time_call(_install_all)

        # (c) handoff token issue + resolve
        resolver = AppearanceAssetResolver(installer)
        intent = AppearanceCreativeIntent(
            intent_id="bench-intent",
            project_id="bench-project",
            base_revision_id="rev-bench-0001",
            target_rig="morpheus.human.v2",
            preferred_asset_ids=(
                "skin.pore.essential.001",
                "hair.bob.essential.001",
                "lut.anamorphic.essential.001",
                "wardrobe.silk.iridescent.001",
                "grime.scar.cinematic.001",
            ),
            residency_mode="SIGNED_UPLOAD_HANDOFF",
        )

        def _issue_and_resolve() -> None:
            token = SignedDeviceAssetHandoffToken.issue(
                token_id="bench-token",
                project_id=intent.project_id,
                base_revision_id=intent.base_revision_id,
                authorized_hashes=[a.content_hash for p in packs for a in p.assets],
                key_ring=catalog.key_ring,
                expires_at_epoch_s=2**31 - 1,
            )
            resolved = resolver.resolve(intent, handoff_token=token)
            if resolved.status != "RESOLVED":
                raise RuntimeError(f"resolve did not return RESOLVED: {resolved.status}")
            holder["resolved"] = resolved

        metrics["handoff_token_issue_and_resolve_ms"] = _time_call(_issue_and_resolve)
        resolved = holder["resolved"]

        # (d) MORPHEUS multi-physics appearance synthesis over resolved refs
        rng = np.random.default_rng(11)
        frame = rng.uniform(0.1, 0.9, size=(24, 24, 3)).astype(np.float64)
        face = np.zeros((24, 24))
        face[6:18, 6:18] = 1.0
        hair = np.zeros((24, 24))
        hair[0:6, 4:20] = 1.0
        synth = MorpheusPortraitAppearanceSynthesizer(installer)

        def _synthesise() -> None:
            out = synth.synthesize(frame, face, hair, resolved.resolved_refs)
            if not out.km_energy_bounded or not out.airy_reflectance_bounded:
                raise RuntimeError("synthesis left the energy/reflectance bounds")

        metrics["morpheus_appearance_synthesis_ms"] = _time_call(_synthesise)

    # (e) PROMETHEUS bridge: base universe + U1 branch + passport re-verify
    with PrometheusStudioProductBridge(
        output_root, signing_key=BENCH_SIGNING_KEY, project_id="bench-project"
    ) as bridge:
        holder2: dict[str, Any] = {}

        def _branch_and_seal() -> None:
            base_universe = bridge.create_base_universe()
            spec = CounterfactualInterventionSpec(
                intervention_id="U1",
                timestamp_q=Fraction(1, 2),
                key_light_azimuth_deg=120.0,
                rain_intensity=0.3,
                rain_particle_count=16,
            )
            report = bridge.evaluate_counterfactuals(
                base_universe.universe_id, (spec,), side=16, frames=2, fps=8
            )
            if report.passport.verifier_status != "PASS":
                raise RuntimeError(f"passport did not PASS: {report.passport.verifier_status}")
            holder2["report"] = report

        metrics["bridge_counterfactual_seal_ms"] = _time_call(_branch_and_seal)
        report = holder2["report"]

        def _requarantine() -> None:
            status = bridge.verify_and_quarantine_on_tamper(
                report.passport.passport_path, report.mp4_path
            )
            if status != "VERIFIED":
                raise RuntimeError(f"passport re-verification failed: {status}")

        metrics["passport_reverify_ms"] = _time_call(_requarantine)

    # (f) headline SURFACE_PROVEN chain
    def _verify() -> None:
        report_l4 = verify_playground_marketplace_l4(
            workspace=base / "l4-verifier", signing_key=BENCH_SIGNING_KEY
        )
        if not report_l4.passed:
            raise RuntimeError("L4 verifier reported failure")

    metrics["l4_verifier_full_chain_ms"] = _time_call(_verify)
    return metrics


def _source_head() -> str:
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    dirty = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return f"{sha}-dirty" if dirty else sha


def run_trials(*, trials: int) -> dict[str, Any]:
    per_metric: dict[str, list[float]] = {}
    per_trial: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="nexus_wave6_benchmark_") as scratch:
        scratch_path = Path(scratch)
        for index in range(1, trials + 1):
            trial_dir = scratch_path / f"trial-{index}"
            try:
                metrics = _one_trial(trial_dir)
                ok, error = True, None
            except Exception as exc:  # reported, not swallowed
                metrics, ok, error = {}, False, f"{type(exc).__name__}: {exc}"
            per_trial.append({"trial": index, "ok": ok, "error": error, "metrics_ms": metrics})
            for name, value in metrics.items():
                per_metric.setdefault(name, []).append(value)
            shutil.rmtree(trial_dir, ignore_errors=True)

    summary = {name: _summarise(samples) for name, samples in sorted(per_metric.items())}
    overall_ok = all(t["ok"] for t in per_trial) and bool(summary)
    return {
        "schema": REPORT_SCHEMA,
        "source_head": _source_head(),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "trials": trials,
        "unit": "milliseconds",
        "overall_ok": overall_ok,
        "summary": summary,
        "per_trial": per_trial,
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Playground Marketplace — Wave 6 N=3 latency benchmark",
        "",
        f"- `HEAD` SHA: `{report['source_head']}`",
        f"- Trials: **{report['trials']}**",
        f"- Measured at: {report['generated_at']} on CPython {sys.version_info.major}."
        f"{sys.version_info.minor}.{sys.version_info.micro}",
        "",
        "| # | Path | Trials | Median (ms) | p95 (ms) | Stddev (ms) | Min | Max |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for index, (name, stats) in enumerate(report["summary"].items()):
        letter = chr(ord("a") + index)
        lines.append(
            f"| {letter} | `{name.removesuffix('_ms')}` | {int(stats['n'])} "
            f"| {stats['median_ms']:.3f} | {stats['p95_ms']:.3f} | {stats['stddev_ms']:.3f} "
            f"| {stats['min_ms']:.3f} | {stats['max_ms']:.3f} |"
        )
    lines += [
        "",
        "Each trial runs in its own fresh temporary directory, so a later trial is",
        "never warmed by an earlier one.  `p95` is nearest-rank over the pooled",
        "samples (with N=3 that is the maximum observation, which is the honest",
        "answer: an interpolated p95 at N=3 is a number no measurement supports).",
        "",
        "**Read the spread, not the point estimate.**  N=3: `max` is the largest of 3",
        "samples and `p95` is by construction the same number, so neither is a tail",
        "estimate -- they are a sample bound.  The three numbers that carry",
        "information at this N are `min` (best case the path can reach), `median` and",
        "`stddev` (how reproducible it is).  A larger N would be needed to make any",
        "p95 claim, and this report does not make one.",
        "",
        "## Per-trial samples (ms)",
        "",
    ]
    for name, samples in sorted(report["summary"].items()):
        detail = ", ".join(
            f"trial{t['trial']}: {t['metrics_ms'].get(name, float('nan')):.3f}"
            for t in report["per_trial"]
        )
        lines.append(f"- `{name.removesuffix('_ms')}` — {detail}")
    failures = [t for t in report["per_trial"] if not t["ok"]]
    if failures:
        lines += ["", "## Failures", ""]
        for t in failures:
            lines.append(f"- trial {t['trial']}: {t['error']}")
    verdict = "PASS" if report["overall_ok"] else "FAIL"
    lines += [
        "",
        f"**Overall: {verdict}** — every path measured in every trial."
        if report["overall_ok"]
        else f"**Overall: {verdict}** — see failures above.",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--out-dir", type=Path, default=ROOT / "docs" / "audits" / "benchmarks")
    args = parser.parse_args()
    if args.trials < 1:
        parser.error("--trials must be >= 1")

    report = run_trials(trials=args.trials)
    stem = f"wave6_playground_marketplace_{report['source_head'][:12].removesuffix('-dirty')}"
    json_path = args.out_dir / f"{stem}.json"
    md_path = args.out_dir / f"{stem}.md"
    args.out_dir.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    sys.stdout.write(json.dumps(report, indent=2, sort_keys=True) + "\n")
    return 0 if report["overall_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
