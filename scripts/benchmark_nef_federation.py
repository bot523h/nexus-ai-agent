#!/usr/bin/env python3
"""N=3 real-compute benchmark for the NAGAR Engine Federation (NEF).

Six workloads are timed over three independent trials each; the report prints
``min``, ``median``, ``mean``, the sample standard deviation and ``max`` in
milliseconds, bound to the commit under test.  Every workload exercises the
shipped code paths — no stubs, no mocks, real artefacts on a real filesystem:

W1  portfolio optimisation + Kahn DAG compilation of a 500-node graph
W2  AETHEL (200 shots, 180°/30° laws) + ATLAS optics + MORPHEUS Procrustes
W3  OMEGA BS.1770-4 loudness/true-peak mastering + CHRONOS CIEDE2000 continuity
W4  VERITAS GUM covariance proof + PROMETHEUS RFC 6962 Merkle tree (1,000 leaves)
W5  ``NAGAR-GOLDEN-MEDIA-PIPELINE-V1`` end to end (PNG + WAV -> master + OTIO + passport)
W6  ``NAGAR-CINEMATIC-PRODUCTION-V2`` end to end (eight-engine sequence + passport)

Usage::

    python scripts/benchmark_nef_federation.py [--trials 3] [--json PATH]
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
from collections.abc import Callable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from nexus_ai_agent.creative.federation import (  # noqa: E402
    OP_PACK_EDIT,
    OP_SHOT_PLAN,
    AethelDirectorAdapter,
    ColorimetricProfile,
    EngineExecutionRequest,
    EngineOutputClass,
    RationalMediaTimebase,
    TypedCreativeIRNode,
    TypedCreativeIRPlan,
    beer_lambert_transmittance,
    ciede2000,
    circle_of_confusion_mm,
    compile_creative_ir_to_dag,
    default_hardware,
    default_registry,
    default_weights,
    gradient_frame,
    gum_first_order,
    henyey_greenstein_phase,
    mint_approval_token,
    orthogonal_procrustes_residual,
    rfc6962_merkle_root,
    run_cinematic_production_pipeline_v2,
    run_golden_media_pipeline_v1,
    validate_psd_matrix,
)

TRIAL_TARGETS = 3


def _sha256_label(payload: bytes) -> str:
    import hashlib

    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _request(
    operation_id: str,
    parameters: dict[str, object],
    *,
    root: Path,
    inputs: tuple[tuple[str, str], ...] = (),
) -> EngineExecutionRequest:
    sandbox_assets = root / "assets"
    staging = root / "staging"
    sandbox_assets.mkdir(parents=True, exist_ok=True)
    staging.mkdir(parents=True, exist_ok=True)
    return EngineExecutionRequest(
        execution_id="bench-exec",
        project_id="bench-project",
        tenant_id="bench-tenant",
        base_revision_id="bench-rev",
        operation_id=operation_id,
        output_class=EngineOutputClass.EXECUTION,
        input_asset_paths=tuple(path for path, _digest in inputs),
        input_asset_digests=tuple(digest for _path, digest in inputs),
        authorized_asset_root=str(sandbox_assets.resolve()),
        staging_output_dir=str(staging.resolve()),
        parameters=parameters,
        parameters_digest=_sha256_label(json.dumps(parameters, sort_keys=True).encode()),
        timebase=RationalMediaTimebase(frame_rate_num=24, frame_rate_den=1),
        color_profile=ColorimetricProfile(),
        idempotency_key="bench-idem",
        fencing_epoch=3,
        deadline_ms=60000,
        seed=7,
    )


def _workload_dag_compile(root: Path) -> dict[str, object]:
    """W1 — portfolio optimisation + Kahn compilation of a 500-node graph."""
    nodes: list[TypedCreativeIRNode] = []
    timebase = RationalMediaTimebase(frame_rate_num=24, frame_rate_den=1)
    color = ColorimetricProfile()
    fan_out = 25
    for index in range(500):
        dependencies: tuple[str, ...] = ()
        if index >= fan_out:
            dependencies = (f"n{index - fan_out:04d}",)
        nodes.append(
            TypedCreativeIRNode(
                node_id=f"n{index:04d}",
                operation_id=OP_PACK_EDIT,
                dependencies=dependencies,
                input_media_kind="VIDEO",
                output_media_kind="VIDEO",
                timebase=timebase,
                color_profile=color,
                parameters={"clips": []},
            )
        )
    plan = TypedCreativeIRPlan(plan_id="bench-dag", nodes=tuple(nodes))
    dag = compile_creative_ir_to_dag(
        plan,
        registry=default_registry(),
        hardware=default_hardware(),
        weights=default_weights(),
        injected_kernels=frozenset({"scene_neural_kernel", "portrait_neural_kernel"}),
    )
    return {
        "nodes": len(dag.nodes),
        "levels": len(dag.levels),
        "peak_wavefront_ram_mb": dag.peak_wavefront_ram_mb,
        # EV-1: this is an analytic model of the declared node budgets, never a
        # measured RSS.  The sibling field makes that impossible to misread.
        "peak_wavefront_ram_mb_basis": dag.peak_wavefront_ram_basis,
        "dag_digest": dag.dag_digest,
    }


def _workload_physical_engines(root: Path) -> dict[str, object]:
    """W2 — AETHEL 3-shot scenes (201 shots, 180°/30° laws) + ATLAS optics + MORPHEUS."""
    shots_per_scene = 3
    scene_count = 67
    angles = (0.35, 1.05, 1.75)  # 20°/60°/100°: 40° apart, all on one side of the axis
    for scene in range(scene_count):
        shots = [
            {
                "shot_id": f"{scene:03d}-{index}",
                "camera": [math.cos(a) * 2.0, math.sin(a) * 2.0],
                "frames": 2,
            }
            for index, a in enumerate(angles)
        ]
        request = _request(
            OP_SHOT_PLAN,
            {
                "scene_id": f"BENCH-{scene:03d}",
                "axis_normal": [0.0, 1.0],
                "subject_midpoint": [0.0, 0.0],
                "shots": shots,
            },
            root=root / f"scene-{scene:03d}",
        )
        result = AethelDirectorAdapter().execute(request)
        if result.status.value != "SUCCEEDED":
            raise SystemExit(f"W2 aethel failed: {result.diagnostics}")

    transmittance = beer_lambert_transmittance([0.02] * 256)
    phase = henyey_greenstein_phase(0.5, 0.3)
    coc = circle_of_confusion_mm(
        focal_length_mm=50.0, f_number=2.8, focus_distance_m=2.0, subject_distance_m=3.0
    )
    reference = [[float(row), float(row % 5) * 0.5, float(row * row % 7)] for row in range(24)]
    posed = [[value + 0.01 for value in row] for row in reference]
    residual, condition = orthogonal_procrustes_residual(reference, posed)
    return {
        "shots": scene_count * shots_per_scene,
        "transmittance": round(transmittance, 9),
        "phase": round(phase, 9),
        "coc_mm": round(coc, 9),
        "procrustes_residual": round(residual, 9),
        "procrustes_condition": round(condition, 9),
    }


def _workload_audio_and_continuity(root: Path) -> dict[str, object]:
    """W3 — OMEGA mastering kernel + CHRONOS colour/continuity primitives."""
    from nexus_ai_agent.creative.federation.adapters import bs1770_loudness, true_peak_dbtp

    samples = int(48000 * 0.5)
    mono = [math.sin(2.0 * math.pi * 440.0 * index / 48000) * 0.4 for index in range(samples)]
    channels = [mono, [value * 0.9 for value in mono]]
    lufs, _ = bs1770_loudness(channels, 48000)
    peak = true_peak_dbtp(channels)
    labs = [
        (52.0 + 0.01 * index, 12.0 - 0.001 * index, -8.0 + 0.002 * index) for index in range(64)
    ]
    deltas = [ciede2000(labs[index], labs[index + 1]) for index in range(len(labs) - 1)]
    frame = gradient_frame(48, 27, 3)
    return {
        "lufs": round(lufs, 6),
        "true_peak_dbtp": round(peak, 6),
        "max_delta_e00": round(max(deltas), 6),
        "frame_bytes": len(frame),
    }


def _workload_trust_and_governance(root: Path) -> dict[str, object]:
    """W4 — VERITAS GUM covariance proof + PROMETHEUS RFC 6962 Merkle tree."""
    size = 12
    covariance = [[1.0 if row == column else 0.05 for column in range(size)] for row in range(size)]
    spectrum = validate_psd_matrix(covariance)
    jacobian = [0.5] * size
    _estimate, variance = gum_first_order([0.0] * size, covariance, jacobian)
    leaves = [b"artifact-%04d" % index for index in range(1000)]
    root_hash = rfc6962_merkle_root(leaves)
    return {
        "lambda_min": round(min(spectrum), 9),
        "combined_variance": round(float(variance), 9),
        "merkle_leaves": len(leaves),
        "merkle_root": root_hash,
    }


def _keyring() -> object:
    from nexus_ai_agent.connect.key_provider import StaticKeyRing

    return StaticKeyRing({"bench": bytes(range(32))}, active_key_id="bench")


def _workload_golden_v1(root: Path) -> dict[str, object]:
    keyring = _keyring()
    result = run_golden_media_pipeline_v1(
        workspace_root=root / "v1",
        keyring=keyring,  # type: ignore[arg-type]
        approver=lambda dag: mint_approval_token(
            keyring,  # type: ignore[arg-type]
            project_id="project-return-protocol",
            base_revision_id="rev-0001",
            dag_digest=dag.dag_digest,
        ),
    )
    return {
        "pipeline": result.pipeline,
        "verdict": result.report.verdict.value,
        "nodes": len(result.node_digests),
        "merkle_root": result.report.merkle_root,
    }


def _workload_cinematic_v2(root: Path) -> dict[str, object]:
    keyring = _keyring()
    result = run_cinematic_production_pipeline_v2(
        workspace_root=root / "v2",
        keyring=keyring,  # type: ignore[arg-type]
        approver=lambda dag: mint_approval_token(
            keyring,  # type: ignore[arg-type]
            project_id="project-return-protocol",
            base_revision_id="rev-0002",
            dag_digest=dag.dag_digest,
        ),
    )
    return {
        "pipeline": result.pipeline,
        "verdict": result.report.verdict.value,
        "nodes": len(result.node_digests),
        "merkle_root": result.report.merkle_root,
    }


WORKLOADS: tuple[tuple[str, str, Callable[[Path], dict[str, object]]], ...] = (
    ("W1", "portfolio + Kahn DAG compilation (500 nodes)", _workload_dag_compile),
    (
        "W2",
        "AETHEL 201 shots (67 scenes) + ATLAS optics + MORPHEUS Procrustes",
        _workload_physical_engines,
    ),
    ("W3", "OMEGA BS.1770-4 mastering + CHRONOS CIEDE2000", _workload_audio_and_continuity),
    ("W4", "VERITAS GUM covariance + PROMETHEUS Merkle (1,000)", _workload_trust_and_governance),
    ("W5", "NAGAR-GOLDEN-MEDIA-PIPELINE-V1 end to end", _workload_golden_v1),
    ("W6", "NAGAR-CINEMATIC-PRODUCTION-V2 end to end", _workload_cinematic_v2),
)


def _git(*args: str) -> str:
    result = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def _head_sha() -> tuple[str, bool]:
    """The exact commit measured, and whether the worktree was dirty.

    A bare SHA cannot distinguish a measurement of the commit from one of an
    uncommitted edit on top of it, which is how earlier federation artifacts
    ended up naming a revision that never existed in git.
    """
    sha = _git("rev-parse", "HEAD") or "unknown"
    dirty = bool(_git("status", "--porcelain"))
    return (f"{sha}-dirty" if dirty else sha), dirty


def _stats(samples: list[float]) -> dict[str, float]:
    return {
        "min_ms": min(samples),
        "median_ms": statistics.median(samples),
        "mean_ms": statistics.mean(samples),
        "sd_ms": statistics.stdev(samples) if len(samples) > 1 else 0.0,
        "max_ms": max(samples),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=TRIAL_TARGETS)
    parser.add_argument("--json", default=None, help="write the raw measurements here")
    args = parser.parse_args()
    if args.trials < 1:
        print("--trials must be >= 1")
        return 2

    head, dirty = _head_sha()
    print(f"NEF benchmark — HEAD {head} — N={args.trials}")
    print(
        f"{'workload':10} {'min ms':>10} {'median ms':>11} {'mean ms':>10} "
        f"{'sd ms':>9} {'max ms':>9}  detail"
    )
    rows: list[dict[str, object]] = []
    failures = 0
    for workload_id, label, runner in WORKLOADS:
        samples: list[float] = []
        detail: dict[str, object] = {}
        workload_failed = False
        for trial in range(args.trials):
            sandbox = Path(tempfile.mkdtemp(prefix=f"nef-bench-{workload_id}-{trial}-"))
            try:
                started = time.perf_counter()
                detail = runner(sandbox)
                samples.append((time.perf_counter() - started) * 1000.0)
            except Exception as error:  # noqa: BLE001 - a benchmark must report, not crash
                failures += 1
                workload_failed = True
                detail = {"error": f"{type(error).__name__}: {error}"}
                break
            finally:
                shutil.rmtree(sandbox, ignore_errors=True)
        stats = _stats(samples) if samples and not workload_failed else {}
        rows.append({"workload": workload_id, "label": label, "stats": stats, "detail": detail})
        if stats:
            print(
                f"{workload_id:10} {stats['min_ms']:10.2f} {stats['median_ms']:11.2f} "
                f"{stats['mean_ms']:10.2f} {stats['sd_ms']:9.2f} {stats['max_ms']:9.2f}  {label}"
            )
        else:
            print(f"{workload_id:10} {'FAILED':>10}  {label}: {detail}")

    report = {
        "head_sha": head,
        "worktree_dirty": dirty,
        "trials": args.trials,
        "python": sys.version.split()[0],
        "workloads": rows,
        "failures": failures,
    }
    if args.json:
        Path(args.json).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
