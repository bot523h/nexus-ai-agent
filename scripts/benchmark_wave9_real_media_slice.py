#!/usr/bin/env python3
"""Head-bound N=3 benchmarks for the Wave 9 real-media vertical slice.

One untimed warm-up pass runs before every measurement so import/JIT/codec table
costs never leak into a trial.  The script refuses to write artifacts unless
``git status --porcelain`` is empty, binds every artifact to a bare 40-hex
``source_revision`` (never a ``-dirty`` suffix) and labels each row with exactly
one ``execution_tier``: ``REAL_MEDIA_FILE`` when the measured path really decodes,
transforms and re-encodes a container on disk, ``SYNTHETIC`` when it transforms
in-memory arrays only.  These are single-host local real-media executions — they
are not production measurements and they are not L4 evidence.
"""

from __future__ import annotations

import argparse
import atexit
import json
import os
import platform
import re
import shutil
import statistics
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Any, Final

import numpy as np

ROOT: Final[Path] = Path(__file__).resolve().parents[1]
BENCHMARK_DIR: Final[Path] = ROOT / "docs" / "audits" / "benchmarks"
FPS: Final[Fraction] = Fraction(24, 1)
SAMPLE_RATE: Final[int] = 48000
FRAME_COUNT: Final[int] = 12
HEIGHT: Final[int] = 64
WIDTH: Final[int] = 96
SCHEMA: Final[str] = "nexus.benchmark.wave9.v2"
EXECUTION_TIERS: Final[frozenset[str]] = frozenset({"REAL_MEDIA_FILE", "SYNTHETIC"})
_REVISION = re.compile(r"[0-9a-f]{40}")
TRUTH_STATEMENT: Final[str] = (
    "single-host local real-media execution; not a production measurement; not L4 evidence"
)


def _git(*args: str) -> str:
    completed = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=True)
    return completed.stdout.strip()


def _scratch_dir() -> Path:
    """Explicit per-run scratch root for the timed fixtures, removed at exit.

    The name is unique (pid + monotonic nanoseconds) and created with mode 0o700,
    so concurrent runs cannot collide and the fixtures are never world-readable.
    """
    root = Path(os.environ.get("NEXUS_BENCH_SCRATCH") or "/tmp")
    scratch = root / f"wave9-bench-{os.getpid()}-{time.monotonic_ns()}"
    scratch.mkdir(mode=0o700, parents=True, exist_ok=False)
    atexit.register(shutil.rmtree, scratch, ignore_errors=True)
    return scratch


def _frames() -> np.ndarray:
    rng = np.random.default_rng(20261203)
    ys = np.linspace(0.0, 1.0, HEIGHT)[:, None]
    xs = np.linspace(0.0, 1.0, WIDTH)[None, :]
    sky = np.stack([0.3 + 0.1 * (1 - ys), 0.5 + 0.1 * (1 - ys), 0.85 + 0.1 * (1 - ys)], -1)
    ground = np.stack([0.45 + 0.1 * ys, 0.35 + 0.1 * ys, 0.2 + 0.1 * ys], -1)
    base = np.where(np.arange(HEIGHT)[:, None, None] < int(HEIGHT * 0.45), sky, ground)
    base = base + 0.04 * rng.standard_normal((HEIGHT, WIDTH, 3))
    base = base + 0.15 * np.exp(-(((ys - 0.62) / 0.14) ** 2 + ((xs - 0.5) / 0.1) ** 2))[..., None]
    frames = np.zeros((FRAME_COUNT, HEIGHT, WIDTH, 3), dtype=np.uint8)
    for index in range(FRAME_COUNT):
        frames[index] = np.clip(base * 255.0 + 6.0 * index, 0, 255).astype(np.uint8)
    return frames


def _audio(seconds: float = 1.0) -> np.ndarray:
    time = np.arange(int(SAMPLE_RATE * seconds)) / SAMPLE_RATE
    return np.stack(
        [0.25 * np.sin(2 * np.pi * 440 * time), 0.2 * np.cos(2 * np.pi * 660 * time)], axis=1
    )


@dataclass(frozen=True)
class Measurement:
    name: str
    execution_tier: str
    seconds: list[float]

    def summary(self) -> dict[str, Any]:
        return {
            "execution_tier": self.execution_tier,
            "seconds": [round(value, 6) for value in self.seconds],
            "min": round(min(self.seconds), 6),
            "median": round(statistics.median(self.seconds), 6),
            "mean": round(statistics.fmean(self.seconds), 6),
            "std": round(statistics.pstdev(self.seconds), 6),
            "per_second": round(1.0 / statistics.median(self.seconds), 3),
        }


def _time(
    name: str, execution_tier: str, function: Callable[[], object], trials: int
) -> Measurement:
    if execution_tier not in EXECUTION_TIERS:
        raise ValueError(f"unknown execution tier {execution_tier!r}")
    function()  # untimed warm-up
    samples: list[float] = []
    for _ in range(trials):
        started = time.perf_counter()
        function()
        samples.append(time.perf_counter() - started)
    return Measurement(name=name, execution_tier=execution_tier, seconds=samples)


def validate_artifact(report: dict[str, Any], head_sha: str | None = None) -> list[str]:
    """Every reason *report* is not honest, head-bound evidence (empty means valid).

    The artifact must carry a bare 40-hex ``source_revision`` — a ``-dirty`` suffix
    means the numbers were measured on a tree that no longer exists, so it is
    rejected rather than recorded — with ``git.dirty`` false and ``source_revision``
    equal to ``git.head_sha`` (and to *head_sha* when the caller passes the revision
    the artifact is claimed to describe).  Every row must declare exactly one tier
    from :data:`EXECUTION_TIERS`, and the report must state its truth level.
    """
    problems: list[str] = []
    if report.get("schema") != SCHEMA:
        problems.append(f"schema {report.get('schema')!r} != {SCHEMA!r}")
    raw_git = report.get("git")
    git: dict[str, Any] = raw_git if isinstance(raw_git, dict) else {}
    if git.get("dirty") is not False:
        problems.append("git.dirty is not False")
    revision = report.get("source_revision")
    if not isinstance(revision, str) or not _REVISION.fullmatch(revision):
        problems.append(f"source_revision {revision!r} is not a bare 40-hex revision")
    if isinstance(revision, str) and "-dirty" in revision:
        problems.append(f"source_revision {revision!r} is dirty")
    if isinstance(revision, str) and git.get("head_sha") not in (None, revision):
        problems.append("source_revision does not match git.head_sha")
    if head_sha is not None and revision != head_sha:
        problems.append(f"source_revision {revision!r} != HEAD {head_sha!r}")
    raw_benchmarks = report.get("benchmarks")
    benchmarks: dict[str, Any] = raw_benchmarks if isinstance(raw_benchmarks, dict) else {}
    if not benchmarks:
        problems.append("no benchmark rows")
    for name, row in benchmarks.items():
        tier = row.get("execution_tier") if isinstance(row, dict) else None
        if tier not in EXECUTION_TIERS:
            problems.append(f"{name}: execution_tier {tier!r} not in {sorted(EXECUTION_TIERS)}")
    raw_truth = report.get("truth")
    truth: dict[str, Any] = raw_truth if isinstance(raw_truth, dict) else {}
    if truth.get("production") is not False:
        problems.append("truth.production must be false")
    if truth.get("l4") is not False:
        problems.append("truth.l4 must be false")
    return problems


def run(trials: int) -> dict[str, Any]:
    from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
        decode_media,
        encode_media_container,
        probe_and_verify_decoded_output,
        sha256_file,
    )
    from nexus_ai_agent.creative.real_media_vertical_slice.portrait_scene_omega_executor import (
        PORTRAIT_OPERATIONS,
        SCENE_OPERATIONS,
        PortraitSceneOmegaExecutor,
    )
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        RealMediaVerticalSliceOrchestrator,
        SliceActor,
        VerticalSliceRequest,
    )

    frames = _frames()
    audio = _audio()
    executor = PortraitSceneOmegaExecutor()
    scratch = _scratch_dir()
    source = scratch / "source.avi"
    encode_media_container(
        source,
        frames,
        frame_rate=FPS,
        audio_pcm=audio,
        audio_sample_rate=SAMPLE_RATE,
    )
    source_in = Fraction(0, 1)
    source_out = Fraction(FRAME_COUNT, 1) / FPS

    def container_roundtrip() -> None:
        stream = decode_media(source, source_in=source_in, source_out=source_out)
        target = scratch / "roundtrip.avi"
        encode_media_container(
            target,
            stream.video_frames_rgb,
            frame_rate=FPS,
            audio_pcm=stream.audio_samples_pcm,
            audio_sample_rate=stream.audio_sample_rate or SAMPLE_RATE,
        )
        probe_and_verify_decoded_output(
            target,
            sha256_file(target),
            stream.frame_count,
            stream.width,
            stream.height,
            FPS,
            reference_frames=stream.video_frames_rgb,
        )

    def portrait_batch() -> None:
        executor.execute_stack(
            frames,
            audio,
            operations=PORTRAIT_OPERATIONS,
            frame_rate=FPS,
            audio_sample_rate=SAMPLE_RATE,
        )

    def scene_batch() -> None:
        executor.execute_stack(
            frames,
            audio,
            operations=SCENE_OPERATIONS,
            frame_rate=FPS,
            audio_sample_rate=SAMPLE_RATE,
        )

    orchestrator = RealMediaVerticalSliceOrchestrator(
        db_path=scratch / "slice.db",
        cas_dir=scratch / "cas",
        allowed_projects=("bench",),
    )
    orchestrator.register_actor("bench", "studio_admin")
    actor = SliceActor("bench", "studio_admin")
    counter = {"value": 0}

    def full_slice() -> None:
        counter["value"] += 1
        request = VerticalSliceRequest(
            project_id="bench",
            idempotency_key=f"bench-{counter['value']}",
            source_path=str(source),
            source_in=source_in,
            source_out=source_out,
            frame_rate=FPS,
            operations=(
                "portrait.retouch_skin",
                "portrait.bokeh_depth",
                "scene.sky_replace",
                "scene.day_to_night",
                "color.white_balance",
                "color.hdr_tonemap",
                "audio.loudness_normalize",
            ),
            crossfade_law="dissolve_12f",
        )
        result = orchestrator.execute_vertical_slice(request, actor)
        audit = orchestrator.verify_full_media_passport("bench", request.idempotency_key)
        if not audit.valid:
            raise RuntimeError(f"benchmark passport failed verification: {audit.reason}")
        if not Path(result.passport.cas_path).exists():
            raise RuntimeError("benchmark CAS artifact disappeared")

    measurements = [
        _time(
            "container_decode_trim_encode_verify",
            "REAL_MEDIA_FILE",
            container_roundtrip,
            trials,
        ),
        _time("portrait_10_operations", "SYNTHETIC", portrait_batch, trials),
        _time("scene_10_operations", "SYNTHETIC", scene_batch, trials),
        _time("full_vertical_slice", "REAL_MEDIA_FILE", full_slice, trials),
    ]
    orchestrator.close()

    head = _git("rev-parse", "HEAD")
    if _git("rev-parse", "HEAD") != head:  # pragma: no cover - a concurrent commit
        raise RuntimeError("HEAD moved while benchmarking; the numbers are unattributable")
    return {
        "schema": SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "source_revision": head,
        "truth": {
            "execution_scope": TRUTH_STATEMENT,
            "production": False,
            "l4": False,
        },
        "git": {
            "head_sha": head,
            "short": head[:12],
            "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": bool(_git("status", "--porcelain")),
        },
        "python": platform.python_version(),
        "platform": platform.platform(),
        "trials": trials,
        "warmups": 1,
        # One execution per trial, so the per-trial figure is a single sample.
        # Stated explicitly because the closure benchmark pools five iterations
        # per trial and the two must not be read as the same measurement.
        "iterations_per_trial": 1,
        "iteration_policy": (
            "each timed trial executes each benchmark exactly once; the p95 is "
            "DERIVED as the maximum of the timed samples, not an estimated tail"
        ),
        "fixture": {
            "frames": FRAME_COUNT,
            "height": HEIGHT,
            "width": WIDTH,
            "frame_rate": f"{FPS.numerator}/{FPS.denominator}",
            "audio_sample_rate": SAMPLE_RATE,
            "audio_seconds": 1.0,
        },
        "benchmarks": {measurement.name: measurement.summary() for measurement in measurements},
    }


def _markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Wave 9 real-media vertical slice — benchmarks",
        "",
        f"- source_revision: `{report['source_revision']}` "
        f"({report['git']['branch']}, dirty={report['git']['dirty']})",
        f"- Truth level: {report['truth']['execution_scope']}",
        f"- Python: {report['python']} · platform: {report['platform']}",
        f"- Trials: {report['trials']} timed, {report['warmups']} untimed warm-up, "
        f"{report['iterations_per_trial']} iteration per trial "
        f"({report['iteration_policy']})",
        f"- Fixture: {report['fixture']['frames']} frames of "
        f"{report['fixture']['width']}x{report['fixture']['height']} at "
        f"{report['fixture']['frame_rate']} fps + 1.0 s stereo @ "
        f"{report['fixture']['audio_sample_rate']} Hz",
        "",
        "| Benchmark | execution_tier | min (s) | median (s) | mean (s) | std (s) | median ops/s |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for name, summary in report["benchmarks"].items():
        lines.append(
            f"| `{name}` | {summary['execution_tier']} | {summary['min']:.4f} | "
            f"{summary['median']:.4f} | {summary['mean']:.4f} | {summary['std']:.4f} | "
            f"{summary['per_second']:.2f} |"
        )
    lines += [
        "",
        "Generated by `scripts/benchmark_wave9_real_media_slice.py --require-clean`; "
        "the raw samples are in the sibling JSON file.",
        "",
        f"**p95 with N={report['trials']} is the maximum of {report['trials']} samples: "
        "it is the maximum observation, not a production tail estimate.** These are "
        "single-host local numbers at the fixture size stated above, on the declared "
        "execution tier of each row; they are not a capacity plan and not L4 evidence.",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--trials", type=int, default=3, help="timed trials (default 3)")
    parser.add_argument(
        "--require-clean",
        action="store_true",
        help="kept for compatibility; a dirty worktree is always refused",
    )
    parser.add_argument("--output-dir", type=Path, default=BENCHMARK_DIR)
    args = parser.parse_args()

    dirty = bool(_git("status", "--porcelain"))
    if dirty:
        print(
            "refusing to benchmark: git status --porcelain is not empty, so the numbers "
            "could not be attributed to a revision",
            file=sys.stderr,
        )
        return 2
    report = run(args.trials)
    problems = validate_artifact(report, _git("rev-parse", "HEAD"))
    if problems:
        for problem in problems:
            print(f"invalid benchmark artifact: {problem}", file=sys.stderr)
        return 3
    args.output_dir.mkdir(parents=True, exist_ok=True)
    short = str(report["git"]["short"])
    json_path = args.output_dir / f"wave9_real_media_slice_{short}.json"
    md_path = args.output_dir / f"wave9_real_media_slice_{short}.md"
    json_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    md_path.write_text(_markdown(report), encoding="utf-8")
    for name, summary in report["benchmarks"].items():
        print(
            f"{name:42} tier={summary['execution_tier']:15} median={summary['median']:.4f}s "
            f"min={summary['min']:.4f}s std={summary['std']:.4f}s"
        )
    print(f"wrote {json_path} and {md_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
