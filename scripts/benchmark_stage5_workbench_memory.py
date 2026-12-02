#!/usr/bin/env python3
"""Stage 5 benchmark harness — six workloads, N=3 trials, commit-bound output.

The point of this script is not a big number.  It is that every number in
``docs/audits/benchmarks/`` can be traced to a commit and to a clean worktree:
the JSON records the measured ``HEAD`` SHA, the worktree state, the Python and
NumPy versions, and each trial's wall time, so a later reader can tell whether
a regression is real or a different machine.

Six workloads, one per invariant the Stage 5 waves ship:

1. ``timeline_1000_clip_nle`` — exact rational ripple/insert/verify algebra on a
   1 000-clip timeline (the drift-free claim).
2. ``viewer_bt2020_scopes_gamut`` — BT.2020 luma waveform, CbCr vectorscope and
   CIE 1976 gamut check on a 512x512 frame.
3. ``myers_revision_comparator`` — Myers O(ND) diff plus PSNR/SSIM/CIEDE2000
   over a 500-clip revision pair.
4. ``workbench_vertical_slice_e2e`` — Project -> Plan -> Pin -> Compile ->
   Verify -> Seal -> Decision against the SQLite WAL ledger.
5. ``pearl_counterfactual_joseph`` — 12-node linear-Gaussian chain, Joseph
   abduction + do() surgery + prediction, 200 repetitions.
6. ``lineage_reconciler_1000_nodes`` — orphan/clock-skew/digest reconciliation
   of a 1 000-node provenance DAG.

Usage::

    python scripts/benchmark_stage5_workbench_memory.py            # N=3 default
    python scripts/benchmark_stage5_workbench_memory.py --trials 5

Writes ``docs/audits/benchmarks/stage5_workbench_memory_<sha>.json`` and a
matching ``.md`` table.  Exit code 0 means every workload ran every trial.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import platform
import statistics
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_DIR = ROOT / "docs" / "audits" / "benchmarks"


@dataclass(frozen=True)
class Workload:
    name: str
    description: str
    run: Callable[[], Any]


def _timeline_clip(clip_id: str, start: Fraction, duration: Fraction) -> Any:
    from nexus_ai_agent.creative.studio_workbench.timeline_calculus import (
        CrossfadeLaw,
        RationalTime,
        RationalTimeSpan,
        TimelineClip,
        TrackKind,
    )

    return TimelineClip(
        clip_id=clip_id,
        asset_id=f"asset-{clip_id}",
        track_kind=TrackKind.VIDEO,
        source_span=RationalTimeSpan(
            RationalTime(Fraction(0), Fraction(24)),
            RationalTime(duration * 24, Fraction(24)),
        ),
        timeline_start=RationalTime(start * 24, Fraction(24)),
        audio_offset_j_l=RationalTime(Fraction(0), Fraction(24)),
        fade_in=RationalTime(Fraction(0), Fraction(24)),
        fade_out=RationalTime(Fraction(0), Fraction(24)),
        crossfade_law=CrossfadeLaw.EQUAL_POWER_CONSTANT_LOUDNESS,
        sha256_digest=hashlib.sha256(clip_id.encode()).hexdigest(),
    )


def _bench_timeline() -> Any:
    from nexus_ai_agent.creative.studio_workbench.timeline_calculus import RationalTimeline

    clips = tuple(
        _timeline_clip(f"c{index:04d}", Fraction(index), Fraction(1)) for index in range(1000)
    )
    timeline = RationalTimeline(clips)
    report = timeline.verify_timeline_invariants()
    ripple = timeline.ripple_insert(_timeline_clip("inserted", Fraction(500), Fraction(1)))
    deleted = ripple.ripple_delete("c0001")
    if not report.is_valid or len(deleted.clips) != 1000:
        raise RuntimeError("timeline invariant failed during benchmark")
    return {"digest": report.digest, "clips": len(deleted.clips)}


def _bench_viewer() -> Any:
    import numpy as np

    from nexus_ai_agent.creative.studio_workbench.media_viewer_geometry import (
        compute_luma_waveform,
        compute_rgb_parade,
        compute_vectorscope_cbcr,
        verify_cie1976_gamut_compliance,
    )

    rng = np.random.default_rng(20261130)
    frame = rng.integers(0, 256, size=(512, 512, 3), dtype=np.uint8)
    luma = compute_luma_waveform(frame, "BT2020")
    parade = compute_rgb_parade(frame)
    vectorscope = compute_vectorscope_cbcr(frame)
    gamut = verify_cie1976_gamut_compliance(frame, "BT2020")
    return {
        "mean_luma": round(luma.mean_luma, 6),
        "bands": len(parade.r_histogram),
        "grid": vectorscope.grid_size,
        "gamut": gamut.status.value,
    }


def _bench_comparator() -> Any:
    import numpy as np

    from nexus_ai_agent.creative.studio_workbench.revision_comparator import (
        compare_clip_sequences,
        compute_visual_revision_delta,
    )

    reference = tuple(f"clip-{index:04d}" for index in range(500))
    candidate = reference[:250] + ("inserted",) + reference[250:-1]
    ops = compare_clip_sequences(reference, candidate)
    frame = np.full((256, 256, 3), 128, dtype=np.uint8)
    frame[::2, ::2] = 200
    delta = compute_visual_revision_delta(frame, np.flip(frame, axis=1))
    return {"ops": len(ops), "psnr": round(float(delta.psnr_db), 4)}


#: Each vertical-slice trial needs its own idempotency key: the ledger is
#: durable across trials, so a repeated key would (correctly) replay the first
#: trial's sealed report instead of executing a fresh slice.
_VERTICAL_SLICE_RUNS = itertools.count(1)


def _bench_vertical_slice(tmp_dir: Path) -> Any:
    from nexus_ai_agent.creative.studio_workbench.workbench_orchestrator import (
        WorkbenchOrchestrator,
    )

    # Eight quarter-second clips: the slice renders the timeline's *full*
    # rational duration (2 s -> 48 frames at 24 fps) rather than a fixed six
    # frames, which is the policy under test, and the workload stays inside the
    # 1..1800 frame budget the executor enforces.
    clips = tuple(
        _timeline_clip(f"c{index:04d}", Fraction(index) / 4, Fraction(1, 4)) for index in range(8)
    )
    orchestrator = WorkbenchOrchestrator(
        tmp_dir / "bench.db",
        cas_dir=tmp_dir / "cas",
        signing_key="stage5-benchmark-signing-key-00000001",
    )
    key = f"bench-key-{next(_VERTICAL_SLICE_RUNS)}"
    try:
        report = orchestrator.execute_vertical_slice("bench-project", {"steps": 7}, clips, key)
        replay = orchestrator.execute_vertical_slice("bench-project", {"steps": 7}, clips, key)
        # The slice now renders, stores, re-reads, measures and seals; a replay
        # must return the *stored* sealed report, marked as the replay.
        if report.idempotent_replay is not False or replay.idempotent_replay is not True:
            raise RuntimeError("vertical slice replay marker mismatch during benchmark")
        if replay.passport != report.passport or report.decision != "accept":
            raise RuntimeError("vertical slice replay mismatch during benchmark")
        if not orchestrator.verify_sealed_passport("bench-project", key):
            raise RuntimeError("sealed passport does not verify during benchmark")
        return {"decision": report.decision, "digest": report.timeline_digest[:16]}
    finally:
        orchestrator.close()


def _bench_counterfactual() -> Any:
    from nexus_ai_agent.memory.causal_graph import CausalDAG
    from nexus_ai_agent.memory.counterfactual_engine import (
        CounterfactualEngine,
        LinearGaussianSCM,
    )

    nodes = tuple(f"v{index}" for index in range(12))
    edges = tuple((nodes[index], nodes[index + 1]) for index in range(len(nodes) - 1))
    dag = CausalDAG(nodes, edges)
    copes = {node: {} for node in nodes}
    for index in range(len(nodes) - 1):
        copes[nodes[index + 1]] = {nodes[index]: 1.0}
    scm = LinearGaussianSCM(
        nodes=nodes,
        coefficients=copes,
        noise_variances={node: 1.0 for node in nodes},
        topological_order=nodes,
    )
    engine = CounterfactualEngine(scm, dag)
    result: Any = None
    for _ in range(200):
        result = engine.infer_counterfactual({nodes[0]: 1.0}, {nodes[0]: 2.0}, nodes[-1], 100)
    return {"mu_y": round(float(result.mu_y), 6), "verdict": result.verdict.value}


def _bench_lineage() -> Any:
    from nexus_ai_agent.memory.lineage_reconciler import (
        LineageNode,
        LineageReconciler,
        compute_node_digest,
    )

    nodes = []
    for index in range(1000):
        parents = (f"n{index - 1}",) if index else ()
        timestamp = float(index)
        nodes.append(
            LineageNode(
                node_id=f"n{index}",
                parents=parents,
                digest=compute_node_digest(f"n{index}", parents, timestamp, "session-a"),
                timestamp=timestamp,
                session_id="session-a",
            )
        )
    report = LineageReconciler().reconcile(nodes, signing_key=b"benchmark-lineage-key-0000001")
    if not report.is_consistent:
        raise RuntimeError("lineage reconciliation reported an inconsistency")
    return {"nodes": report.total_nodes, "signature": report.signature[:16]}


def _workloads(tmp_dir: Path) -> tuple[Workload, ...]:
    return (
        Workload(
            "timeline_1000_clip_nle",
            "1,000-clip exact rational ripple insert/delete + conservation verify",
            _bench_timeline,
        ),
        Workload(
            "viewer_bt2020_scopes_gamut",
            "512x512 BT.2020 luma waveform, RGB parade, CbCr vectorscope, CIE 1976 gamut",
            _bench_viewer,
        ),
        Workload(
            "myers_revision_comparator",
            "Myers O(ND) over 500 clips + PSNR/SSIM/CIEDE2000 on a 256x256 frame pair",
            _bench_comparator,
        ),
        Workload(
            "workbench_vertical_slice_e2e",
            "Project->Plan->Pin->Compile->Verify->Seal->Decision with idempotent replay",
            lambda: _bench_vertical_slice(tmp_dir),
        ),
        Workload(
            "pearl_counterfactual_joseph",
            "12-node chain, Joseph abduction + do() surgery + prediction, 200 repetitions",
            _bench_counterfactual,
        ),
        Workload(
            "lineage_reconciler_1000_nodes",
            "1,000-node provenance DAG orphan/clock-skew/digest reconciliation",
            _bench_lineage,
        ),
    )


def _git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], cwd=str(ROOT), capture_output=True, text=True, check=False
        ).stdout.strip()
    except OSError:  # pragma: no cover - git is present in CI and dev
        return ""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--trials", type=int, default=3)
    args = parser.parse_args()
    if args.trials < 1:
        print("--trials must be >= 1", file=sys.stderr)
        return 2

    import numpy

    status = _git("status", "--porcelain")
    head_sha = _git("rev-parse", "HEAD")
    short_sha = head_sha[:12] if head_sha else "unknown"

    import tempfile

    results: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for workload in _workloads(tmp_dir):
            samples: list[float] = []
            detail: Any = None
            for _ in range(args.trials):
                started = time.perf_counter()
                detail = workload.run()
                samples.append(time.perf_counter() - started)
            results.append(
                {
                    "workload": workload.name,
                    "description": workload.description,
                    "trials_ms": [round(sample * 1000.0, 3) for sample in samples],
                    "median_ms": round(statistics.median(samples) * 1000.0, 3),
                    "min_ms": round(min(samples) * 1000.0, 3),
                    "max_ms": round(max(samples) * 1000.0, 3),
                    "detail": detail,
                }
            )
            print(
                f"{workload.name}: median {statistics.median(samples) * 1000.0:.1f} ms "
                f"({', '.join(f'{s * 1000.0:.1f}' for s in samples)})"
            )

    payload = {
        "suite": "stage5_workbench_memory",
        "version": "3.13.0",
        "measured_at": datetime.now(timezone.utc).isoformat(),
        "trials": args.trials,
        "git_head": head_sha or "unknown",
        "git_worktree_clean": status == "",
        "python": platform.python_version(),
        "platform": platform.platform(),
        "numpy": numpy.__version__,
        "results": results,
    }

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    json_path = OUTPUT_DIR / f"stage5_workbench_memory_{short_sha}.json"
    json_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    lines = [
        "# Stage 5 Workbench & Memory Benchmarks (v3.13.0)",
        "",
        f"- measured commit: `{head_sha or 'unknown'}`",
        f"- worktree clean at measurement: `{status == ''}`",
        f"- trials per workload: `{args.trials}` (median reported)",
        f"- environment: Python `{platform.python_version()}`, NumPy `{numpy.__version__}`",
        f"- platform: `{platform.platform()}`",
        "",
        "| Workload | Median (ms) | Min (ms) | Max (ms) | What it measures |",
        "| --- | ---: | ---: | ---: | --- |",
    ]
    for row in results:
        lines.append(
            f"| `{row['workload']}` | {row['median_ms']:.1f} | {row['min_ms']:.1f} | "
            f"{row['max_ms']:.1f} | {row['description']} |"
        )
    lines += [
        "",
        "Every number is bound to the commit above: `scripts/benchmark_stage5_workbench_memory.py`",
        "records `git rev-parse HEAD` and `git status --porcelain` at measurement time, so a",
        "`git_worktree_clean: false` entry is evidence that the run measured uncommitted code.",
        "",
    ]
    md_path = json_path.with_suffix(".md")
    md_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"\nwrote {json_path.relative_to(ROOT)} and {md_path.relative_to(ROOT)}")
    print(f"worktree clean at measurement: {status == ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
