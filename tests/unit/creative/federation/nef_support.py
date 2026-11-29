"""Shared helpers for the NEF federation test suites (no fixtures, pure helpers)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from nexus_ai_agent.creative.federation.contracts import (
    ColorimetricProfile,
    EngineExecutionRequest,
    EngineOutputClass,
    RationalMediaTimebase,
    atomic_write_authorized_bytes,
    canonical_digest,
    encode_pcm_wav,
    encode_rgb_png,
    jsonable_value,
    sha256_hex,
)

TIMEBASE = RationalMediaTimebase(frame_rate_num=24, audio_sample_rate_hz=48000)
PROFILE = ColorimetricProfile()


@dataclass(frozen=True)
class Sandbox:
    """An authorised asset root plus a private staging directory."""

    assets: Path
    staging: Path

    @classmethod
    def create(cls, root: Path) -> Sandbox:
        assets = root / "assets"
        staging = root / "staging"
        assets.mkdir(parents=True, exist_ok=True)
        staging.mkdir(parents=True, exist_ok=True)
        return cls(assets=assets.resolve(), staging=staging.resolve())

    def ingest(self, name: str, data: bytes) -> tuple[str, str]:
        path = self.assets / name
        digest, _size = atomic_write_authorized_bytes(data, str(path), str(self.assets))
        return str(path), digest


def request(
    operation_id: str,
    parameters: dict[str, object],
    *,
    sandbox: Sandbox,
    inputs: tuple[tuple[str, str], ...] = (),
    output_class: EngineOutputClass = EngineOutputClass.EXECUTION,
    timebase: RationalMediaTimebase = TIMEBASE,
    color: ColorimetricProfile = PROFILE,
    execution_id: str = "exec-1",
    fencing_epoch: int = 1,
    deadline_ms: int = 60000,
    seed: int = 0,
) -> EngineExecutionRequest:
    return EngineExecutionRequest(
        execution_id=execution_id,
        project_id="project-nef",
        tenant_id="tenant-nef",
        base_revision_id="rev-1",
        operation_id=operation_id,
        output_class=output_class,
        input_asset_paths=tuple(path for path, _ in inputs),
        input_asset_digests=tuple(digest for _, digest in inputs),
        authorized_asset_root=str(sandbox.assets),
        staging_output_dir=str(sandbox.staging),
        parameters=parameters,
        parameters_digest=canonical_digest(jsonable_value(parameters)),
        timebase=timebase,
        color_profile=color,
        idempotency_key=f"idem-{operation_id}",
        fencing_epoch=fencing_epoch,
        deadline_ms=deadline_ms,
        seed=seed,
    )


def frame(width: int = 8, height: int = 6, colour: tuple[int, int, int] = (40, 60, 80)) -> bytes:
    """A flat-colour RGB PNG frame."""
    row = bytes(colour) * width
    return encode_rgb_png(width, height, [row] * height)


def gradient(width: int = 8, height: int = 6, seed: int = 0) -> bytes:
    rows: list[bytes] = []
    for y_index in range(height):
        row = bytearray()
        for x_index in range(width):
            row.extend(
                (
                    (seed * 3 + x_index) % 200 + 20,
                    (seed * 5 + y_index) % 180 + 30,
                    (seed * 7 + x_index + y_index) % 160 + 40,
                )
            )
        rows.append(bytes(row))
    return encode_rgb_png(width, height, rows)


def tone(
    sample_count: int,
    *,
    sample_rate: int = 48000,
    frequency_hz: float = 440.0,
    amplitude: float = 0.1,
    phase: float = 0.0,
) -> list[int]:
    """Deterministic 16-bit PCM sine samples with an explicit phase."""
    return [
        int(
            round(
                amplitude
                * 32767.0
                * math.sin(2.0 * math.pi * frequency_hz * index / sample_rate + phase)
            )
        )
        for index in range(sample_count)
    ]


def wav(samples: list[int], *, sample_rate: int = 48000, channels: int = 1) -> bytes:
    return encode_pcm_wav(samples, sample_rate=sample_rate, channels=channels)


def digests(*payloads: bytes) -> tuple[str, ...]:
    return tuple(sha256_hex(payload) for payload in payloads)


def quarters(*values: int) -> tuple[Fraction, ...]:
    return tuple(Fraction(value, 4) for value in values)
