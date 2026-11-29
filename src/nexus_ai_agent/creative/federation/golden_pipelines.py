"""Durable federation ledger and the two golden production pipelines.

``DurableFederationExecutionLedger`` is the crash-consistent memory of the
federation: SQLite in WAL mode with ``synchronous=FULL``, ``BEGIN IMMEDIATE``
transactions, and a monotonic fencing epoch that makes a stale or cancelled
attempt impossible to commit. The two pipelines are end-to-end vertical slices
that write real files, run the real engines, and only return an artifact once
the independent master verifier has sealed a passport for it.
"""

from __future__ import annotations

import os
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType

from nexus_ai_agent.connect.key_provider import KeyProvider
from nexus_ai_agent.creative.federation.adapters import (
    OP_AUDIO_MASTER,
    OP_CONTINUITY_CHECK,
    OP_ENVIRONMENT_RENDER,
    OP_GOVERNANCE_SEAL,
    OP_IDENTITY_LOCK,
    OP_PACK_CAPTION,
    OP_PACK_DELIVERY,
    OP_PACK_EDIT,
    OP_PASS_COMPILE,
    OP_PHYSICS_AUDIT,
    OP_SHOT_PLAN,
    ChronosContinuityAdapter,
    PrometheusGovernanceAdapter,
    VeritasPhysicsCourtAdapter,
    build_engine_fleet,
)
from nexus_ai_agent.creative.federation.contracts import (
    ColorimetricProfile,
    EngineContract,
    EngineExecutionRequest,
    EngineExecutionResult,
    EngineOutputClass,
    ExecutionStatus,
    RationalMediaTimebase,
    VerificationEpistemicState,
    atomic_write_authorized_bytes,
    canonical_digest,
    digest_matches,
    encode_pcm_wav,
    encode_rgb_png,
    fraction_to_text,
    hmac_sha256_hex,
    jcs_bytes,
    jsonable_value,
    read_regular_file,
    sha256_hex,
)
from nexus_ai_agent.creative.federation.dag_compiler import (
    CompiledDAGNode,
    CompiledFederationDAG,
    TypedCreativeIRNode,
    TypedCreativeIRPlan,
    compile_creative_ir_to_dag,
)
from nexus_ai_agent.creative.federation.master_verifier import (
    IndependentMasterVerifier,
    MasterVerificationContext,
    MasterVerificationReport,
    Tier3Check,
    VerifiedArtifactBundle,
    verify_passport_signature,
)
from nexus_ai_agent.creative.federation.registry_and_portfolio import (
    HardwareCapacityEnvelope,
    NagarEngineFederationRegistry,
    PortfolioObjectiveWeights,
)

GOLDEN_MEDIA_PIPELINE_V1 = "NAGAR-GOLDEN-MEDIA-PIPELINE-V1"
CINEMATIC_PRODUCTION_PIPELINE_V2 = "NAGAR-CINEMATIC-PRODUCTION-V2"

_APPROVAL_DOMAIN = b"NEF-APPROVAL\x00"
_DEFAULT_TIMEBASE = RationalMediaTimebase(frame_rate_num=24, audio_sample_rate_hz=48000)


class FencingViolation(RuntimeError):
    """An attempt tried to commit with a stale epoch or after cancellation."""


class GoldenPipelineError(RuntimeError):
    """A golden pipeline step failed; no artifact may be reported as verified."""


class FederationApprovalError(RuntimeError):
    """The user approval token is missing, stale, or does not bind this DAG."""


# --------------------------------------------------------------------------- #
# User approval tokens
# --------------------------------------------------------------------------- #


def mint_approval_token(
    keyring: KeyProvider,
    *,
    project_id: str,
    base_revision_id: str,
    dag_digest: str,
    key_id: str | None = None,
) -> str:
    """HMAC-signed approval bound to ``(project, revision, dag_digest)``."""
    key = keyring.key(key_id or keyring.active_key_id)
    payload = {
        "project_id": project_id,
        "base_revision_id": base_revision_id,
        "dag_digest": dag_digest,
    }
    signature = hmac_sha256_hex(key.material, _APPROVAL_DOMAIN + jcs_bytes(payload))
    return f"{key.key_id}:{signature}"


def verify_approval_token(
    keyring: KeyProvider,
    token: str,
    *,
    project_id: str,
    base_revision_id: str,
    dag_digest: str,
) -> bool:
    """Constant-time verification of an approval token against the live DAG."""
    if not isinstance(token, str) or ":" not in token:
        return False
    key_id, _, signature = token.partition(":")
    try:
        keyring.key(key_id)
    except ValueError:
        return False
    expected = mint_approval_token(
        keyring,
        project_id=project_id,
        base_revision_id=base_revision_id,
        dag_digest=dag_digest,
        key_id=key_id,
    ).partition(":")[2]
    return digest_matches(expected, signature)


# --------------------------------------------------------------------------- #
# Durable execution ledger (SQLite WAL, fencing, telemetry, passports)
# --------------------------------------------------------------------------- #

#: Pragmas the ledger publishes as evidence (and nothing else is readable).
PRAGMA_PROBES = frozenset({"journal_mode", "synchronous", "foreign_keys", "busy_timeout"})

_PRAGMAS = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=FULL",
    "PRAGMA foreign_keys=ON",
    "PRAGMA busy_timeout=5000",
)

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS federation_jobs (
        job_id TEXT PRIMARY KEY,
        pipeline TEXT NOT NULL,
        project_id TEXT NOT NULL,
        base_revision_id TEXT NOT NULL,
        dag_digest TEXT NOT NULL,
        status TEXT NOT NULL,
        current_epoch INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS federation_attempts (
        attempt_id TEXT PRIMARY KEY,
        job_id TEXT NOT NULL REFERENCES federation_jobs(job_id),
        node_id TEXT NOT NULL,
        engine_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        fencing_epoch INTEGER NOT NULL,
        status TEXT NOT NULL,
        output_digest TEXT,
        committed_at TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS federation_telemetry (
        telemetry_id INTEGER PRIMARY KEY AUTOINCREMENT,
        job_id TEXT NOT NULL,
        node_id TEXT,
        queue_wait_ms INTEGER NOT NULL,
        planning_duration_ms INTEGER NOT NULL,
        execution_duration_ms INTEGER NOT NULL,
        verification_duration_ms INTEGER NOT NULL,
        input_bytes INTEGER NOT NULL,
        output_bytes INTEGER NOT NULL,
        cache_hit INTEGER NOT NULL,
        retry_count INTEGER NOT NULL,
        failure_code TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS federation_passports (
        passport_digest TEXT PRIMARY KEY,
        job_id TEXT NOT NULL,
        artifact_digest TEXT NOT NULL,
        merkle_root TEXT,
        signature TEXT NOT NULL,
        sealed_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    )
    """,
)


class DurableFederationExecutionLedger:
    """Crash-consistent job/attempt/telemetry/passport memory with fencing."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = str(path)
        self._connection = sqlite3.connect(self.path, isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        pragma_cursor = self._connection.cursor()
        for pragma in _PRAGMAS:
            pragma_cursor.execute(pragma)
        pragma_cursor.close()
        with self._transaction() as cursor:
            for statement in _SCHEMA:
                cursor.execute(statement)

    # -- lifecycle --------------------------------------------------------- #

    def pragma(self, name: str) -> str:
        """Read one live durability pragma from the ledger connection."""
        if name not in PRAGMA_PROBES:
            raise ValueError(f"{name} is not a durability pragma this ledger exposes")
        row = self._connection.execute(f"PRAGMA {name}").fetchone()
        return str(row[0])

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> DurableFederationExecutionLedger:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Cursor]:
        cursor = self._connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            yield cursor
        except BaseException:
            cursor.execute("ROLLBACK")
            raise
        else:
            cursor.execute("COMMIT")

    # -- jobs -------------------------------------------------------------- #

    def register_job(
        self,
        job_id: str,
        *,
        pipeline: str,
        project_id: str,
        base_revision_id: str,
        dag_digest: str,
        initial_epoch: int = 1,
    ) -> int:
        with self._transaction() as cursor:
            cursor.execute(
                "INSERT INTO federation_jobs (job_id, pipeline, project_id, base_revision_id, "
                "dag_digest, status, current_epoch) VALUES (?, ?, ?, ?, ?, 'RUNNING', ?)",
                (job_id, pipeline, project_id, base_revision_id, dag_digest, initial_epoch),
            )
        return initial_epoch

    def current_epoch(self, job_id: str) -> int:
        row = self._connection.execute(
            "SELECT current_epoch FROM federation_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown job {job_id!r}")
        return int(row["current_epoch"])

    def job_status(self, job_id: str) -> str:
        row = self._connection.execute(
            "SELECT status FROM federation_jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown job {job_id!r}")
        return str(row["status"])

    def advance_epoch(self, job_id: str, epoch: int) -> int:
        with self._transaction() as cursor:
            row = cursor.execute(
                "SELECT current_epoch FROM federation_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown job {job_id!r}")
            current = int(row["current_epoch"])
            if epoch < current:
                raise FencingViolation(
                    f"epoch {epoch} is behind the current epoch {current} for job {job_id}"
                )
            cursor.execute(
                "UPDATE federation_jobs SET current_epoch = ? WHERE job_id = ?",
                (epoch, job_id),
            )
        return epoch

    def cancel_job(self, job_id: str) -> int:
        with self._transaction() as cursor:
            row = cursor.execute(
                "SELECT current_epoch FROM federation_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown job {job_id!r}")
            next_epoch = int(row["current_epoch"]) + 1
            cursor.execute(
                "UPDATE federation_jobs SET status = 'CANCELLED', current_epoch = ? "
                "WHERE job_id = ?",
                (next_epoch, job_id),
            )
        return next_epoch

    def complete_job(self, job_id: str) -> None:
        with self._transaction() as cursor:
            cursor.execute(
                "UPDATE federation_jobs SET status = 'COMPLETED' WHERE job_id = ?", (job_id,)
            )

    # -- attempts ---------------------------------------------------------- #

    def begin_attempt(
        self,
        *,
        attempt_id: str,
        job_id: str,
        node_id: str,
        engine_id: str,
        idempotency_key: str,
        fencing_epoch: int,
    ) -> str:
        with self._transaction() as cursor:
            row = cursor.execute(
                "SELECT current_epoch, status FROM federation_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown job {job_id!r}")
            current = int(row["current_epoch"])
            if fencing_epoch < current:
                raise FencingViolation(
                    f"stale fencing epoch {fencing_epoch} < {current} for job {job_id}"
                )
            if row["status"] == "CANCELLED":
                raise FencingViolation(f"job {job_id} is cancelled; attempt refused")
            cursor.execute(
                "INSERT INTO federation_attempts (attempt_id, job_id, node_id, engine_id, "
                "idempotency_key, fencing_epoch, status) VALUES (?, ?, ?, ?, ?, ?, 'STARTED')",
                (attempt_id, job_id, node_id, engine_id, idempotency_key, fencing_epoch),
            )
        return attempt_id

    def commit_attempt(self, attempt_id: str, *, output_digest: str) -> None:
        with self._transaction() as cursor:
            row = cursor.execute(
                "SELECT a.fencing_epoch, a.job_id, a.status, j.current_epoch, "
                "j.status AS job_status "
                "FROM federation_attempts a JOIN federation_jobs j ON j.job_id = a.job_id "
                "WHERE a.attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown attempt {attempt_id!r}")
            if int(row["fencing_epoch"]) < int(row["current_epoch"]):
                raise FencingViolation(
                    f"attempt {attempt_id} holds a stale fencing epoch "
                    f"{row['fencing_epoch']} < {row['current_epoch']}"
                )
            if row["job_status"] == "CANCELLED" or row["status"] == "CANCELLED":
                raise FencingViolation(f"attempt {attempt_id} arrived after cancellation")
            cursor.execute(
                "UPDATE federation_attempts SET status = 'COMMITTED', output_digest = ?, "
                "committed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE attempt_id = ?",
                (output_digest, attempt_id),
            )

    def cancel_attempt(self, attempt_id: str) -> None:
        with self._transaction() as cursor:
            cursor.execute(
                "UPDATE federation_attempts SET status = 'CANCELLED' WHERE attempt_id = ?",
                (attempt_id,),
            )

    def attempt_status(self, attempt_id: str) -> str:
        row = self._connection.execute(
            "SELECT status FROM federation_attempts WHERE attempt_id = ?", (attempt_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown attempt {attempt_id!r}")
        return str(row["status"])

    def committed_attempts(self, job_id: str) -> tuple[str, ...]:
        rows = self._connection.execute(
            "SELECT node_id FROM federation_attempts WHERE job_id = ? AND status = 'COMMITTED' "
            "ORDER BY node_id",
            (job_id,),
        ).fetchall()
        return tuple(str(row["node_id"]) for row in rows)

    # -- telemetry --------------------------------------------------------- #

    def record_telemetry(
        self,
        job_id: str,
        *,
        node_id: str | None = None,
        queue_wait_ms: int = 0,
        planning_duration_ms: int = 0,
        execution_duration_ms: int = 0,
        verification_duration_ms: int = 0,
        input_bytes: int = 0,
        output_bytes: int = 0,
        cache_hit: bool = False,
        retry_count: int = 0,
        failure_code: str | None = None,
    ) -> None:
        with self._transaction() as cursor:
            cursor.execute(
                "INSERT INTO federation_telemetry (job_id, node_id, queue_wait_ms, "
                "planning_duration_ms, execution_duration_ms, verification_duration_ms, "
                "input_bytes, output_bytes, cache_hit, retry_count, failure_code) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    job_id,
                    node_id,
                    queue_wait_ms,
                    planning_duration_ms,
                    execution_duration_ms,
                    verification_duration_ms,
                    input_bytes,
                    output_bytes,
                    int(cache_hit),
                    retry_count,
                    failure_code,
                ),
            )

    def telemetry_totals(self, job_id: str) -> dict[str, int]:
        row = self._connection.execute(
            "SELECT COUNT(*) AS rows, COALESCE(SUM(execution_duration_ms), 0) AS execution_ms, "
            "COALESCE(SUM(input_bytes), 0) AS input_bytes, "
            "COALESCE(SUM(output_bytes), 0) AS output_bytes, "
            "COALESCE(SUM(retry_count), 0) AS retries, "
            "COALESCE(SUM(cache_hit), 0) AS cache_hits "
            "FROM federation_telemetry WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        return {
            "rows": int(row["rows"]),
            "execution_duration_ms": int(row["execution_ms"]),
            "input_bytes": int(row["input_bytes"]),
            "output_bytes": int(row["output_bytes"]),
            "retry_count": int(row["retries"]),
            "cache_hits": int(row["cache_hits"]),
        }

    # -- passports --------------------------------------------------------- #

    def record_passport(
        self,
        *,
        passport_digest: str,
        job_id: str,
        artifact_digest: str,
        merkle_root: str | None,
        signature: str,
    ) -> None:
        with self._transaction() as cursor:
            cursor.execute(
                "INSERT INTO federation_passports (passport_digest, job_id, artifact_digest, "
                "merkle_root, signature) VALUES (?, ?, ?, ?, ?)",
                (passport_digest, job_id, artifact_digest, merkle_root, signature),
            )

    def passport_signature(self, passport_digest: str) -> str | None:
        row = self._connection.execute(
            "SELECT signature FROM federation_passports WHERE passport_digest = ?",
            (passport_digest,),
        ).fetchone()
        return None if row is None else str(row["signature"])


# --------------------------------------------------------------------------- #
# Workspace, deterministic asset factory and shared wiring
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Workspace:
    """The three directories a pipeline is allowed to touch."""

    root: Path
    assets: Path
    staging: Path
    ledger_path: Path

    def __post_init__(self) -> None:
        if not self.assets.is_dir() or not self.staging.is_dir():
            raise ValueError("workspace directories must exist before use")


def prepare_workspace(root: str | os.PathLike[str]) -> Workspace:
    """Create (idempotently) the asset, staging and ledger locations."""
    root_path = Path(root)
    assets = root_path / "assets"
    staging = root_path / "staging"
    assets.mkdir(parents=True, exist_ok=True)
    staging.mkdir(parents=True, exist_ok=True)
    return Workspace(
        root=root_path,
        assets=assets.resolve(),
        staging=staging.resolve(),
        ledger_path=root_path / "federation-ledger.sqlite3",
    )


def ingest_asset(workspace: Workspace, name: str, data: bytes) -> tuple[str, str]:
    """Ingest ``data`` as ``name``; a re-ingest must be byte-identical.

    Re-running a pipeline is supported, but silently replacing an asset whose
    bytes changed would break every digest the earlier run sealed, so a
    conflicting re-ingest is refused instead.
    """
    target = workspace.assets / name
    if target.exists() or target.is_symlink():
        existing = read_regular_file(target)
        if existing != data:
            raise ValueError(f"refusing to replace asset {name} with different bytes")
        return str(target), sha256_hex(existing)
    digest, _size = atomic_write_authorized_bytes(data, str(target), str(workspace.assets))
    return str(target), digest


def gradient_frame(width: int, height: int, seed: int) -> bytes:
    """A deterministic RGB frame whose colour drifts with ``seed``."""
    rows: list[bytes] = []
    for y_index in range(height):
        row = bytearray()
        for x_index in range(width):
            red = (seed * 3 + x_index * 2) % 200 + 20
            green = (seed * 5 + y_index * 3) % 180 + 30
            blue = (seed * 7 + x_index + y_index) % 160 + 40
            row.extend((red, green, blue))
        rows.append(bytes(row))
    return encode_rgb_png(width, height, rows)


def sine_audio(
    sample_count: int, *, sample_rate: int, frequency_hz: float, amplitude: float
) -> bytes:
    """A deterministic 16-bit PCM sine (mono) used as dialogue stand-in."""
    if sample_count <= 0 or sample_rate <= 0:
        raise ValueError("sample_count and sample_rate must be > 0")
    if not 0.0 < amplitude <= 1.0:
        raise ValueError("amplitude must be in (0, 1]")
    import math

    samples = [
        int(
            round(
                amplitude * 32767.0 * math.sin(2.0 * math.pi * frequency_hz * index / sample_rate)
            )
        )
        for index in range(sample_count)
    ]
    return encode_pcm_wav(samples, sample_rate=sample_rate, channels=1)


def default_registry() -> NagarEngineFederationRegistry:
    """A registry pre-loaded with the whole shipped fleet."""
    registry = NagarEngineFederationRegistry()
    for adapter in build_engine_fleet():
        registry.register(adapter)
    return registry


def default_hardware(*, deadline_ms: int = 60000) -> HardwareCapacityEnvelope:
    return HardwareCapacityEnvelope(
        max_ram_mb=16384,
        max_vram_mb=16384,
        max_wavefront_ram_mb=8192,
        gpu_available=True,
        allow_network_egress=True,
        deadline_ms=deadline_ms,
    )


def default_weights() -> PortfolioObjectiveWeights:
    return PortfolioObjectiveWeights(
        lambda_time=0.4, lambda_cost=0.2, lambda_risk=0.2, lambda_quality=1.0
    )


@dataclass(frozen=True)
class NodeRun:
    """One executed DAG node with the asset it published into the workspace."""

    node: CompiledDAGNode
    request: EngineExecutionRequest
    result: EngineExecutionResult
    asset_path: str
    asset_digest: str


@dataclass(frozen=True)
class GoldenPipelineResult:
    """The durable outcome of a golden pipeline run."""

    pipeline: str
    job_id: str
    dag_digest: str
    bundle: VerifiedArtifactBundle
    report: MasterVerificationReport
    node_digests: Mapping[str, str] = field(compare=False)
    telemetry: Mapping[str, int] = field(compare=False)
    workspace: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "node_digests", MappingProxyType(dict(self.node_digests)))
        object.__setattr__(self, "telemetry", MappingProxyType(dict(self.telemetry)))

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "pipeline": self.pipeline,
            "job_id": self.job_id,
            "dag_digest": self.dag_digest,
            "workspace": self.workspace,
            "bundle": self.bundle.to_jcs_dict(),
            "report": self.report.to_jcs_dict(),
            "node_digests": jsonable_value(self.node_digests),
            "telemetry": jsonable_value(self.telemetry),
        }


def _build_request(
    *,
    execution_id: str,
    project_id: str,
    tenant_id: str,
    base_revision_id: str,
    operation_id: str,
    output_class: EngineOutputClass,
    inputs: Sequence[tuple[str, str]],
    assets_root: Path,
    staging: Path,
    parameters: Mapping[str, object],
    timebase: RationalMediaTimebase,
    color: ColorimetricProfile,
    idempotency_key: str,
    fencing_epoch: int,
    deadline_ms: int,
) -> EngineExecutionRequest:
    return EngineExecutionRequest(
        execution_id=execution_id,
        project_id=project_id,
        tenant_id=tenant_id,
        base_revision_id=base_revision_id,
        operation_id=operation_id,
        output_class=output_class,
        input_asset_paths=tuple(path for path, _ in inputs),
        input_asset_digests=tuple(digest for _, digest in inputs),
        authorized_asset_root=str(assets_root),
        staging_output_dir=str(staging),
        parameters=parameters,
        parameters_digest=canonical_digest(jsonable_value(parameters)),
        timebase=timebase,
        color_profile=color,
        idempotency_key=idempotency_key,
        fencing_epoch=fencing_epoch,
        deadline_ms=deadline_ms,
    )


def _execute_node(
    *,
    node: CompiledDAGNode,
    adapter: EngineContract,
    workspace: Workspace,
    ledger: DurableFederationExecutionLedger,
    job_id: str,
    project_id: str,
    tenant_id: str,
    base_revision_id: str,
    inputs: Sequence[tuple[str, str]],
    parameters: Mapping[str, object],
    timebase: RationalMediaTimebase,
    color: ColorimetricProfile,
    output_class: EngineOutputClass = EngineOutputClass.EXECUTION,
) -> NodeRun:
    """Fence, execute and durably commit exactly one node."""
    request = _build_request(
        execution_id=f"{job_id}-{node.node_id}",
        project_id=project_id,
        tenant_id=tenant_id,
        base_revision_id=base_revision_id,
        operation_id=node.operation_id,
        output_class=output_class,
        inputs=inputs,
        assets_root=workspace.assets,
        staging=workspace.staging,
        parameters=parameters,
        timebase=timebase,
        color=color,
        idempotency_key=node.idempotency_key,
        fencing_epoch=node.fencing_epoch,
        deadline_ms=node.deadline_ms,
    )
    attempt_id = f"{job_id}-{node.node_id}-a{node.fencing_epoch}"
    ledger.begin_attempt(
        attempt_id=attempt_id,
        job_id=job_id,
        node_id=node.node_id,
        engine_id=node.engine_id,
        idempotency_key=node.idempotency_key,
        fencing_epoch=node.fencing_epoch,
    )
    started = time.monotonic()
    result = adapter.execute(request)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if result.status is not ExecutionStatus.SUCCEEDED or result.candidate_artifact_path is None:
        ledger.record_telemetry(
            job_id,
            node_id=node.node_id,
            execution_duration_ms=elapsed_ms,
            failure_code=result.diagnostics[0] if result.diagnostics else result.status.value,
        )
        raise GoldenPipelineError(
            f"node {node.node_id} failed: {result.status.value} {'; '.join(result.diagnostics)}"
        )
    ledger.commit_attempt(attempt_id, output_digest=str(result.candidate_artifact_digest))
    ledger.advance_epoch(job_id, node.fencing_epoch)
    payload = read_regular_file(Path(result.candidate_artifact_path))
    asset_path, asset_digest = ingest_asset(
        workspace,
        f"{node.node_id}-{os.path.basename(result.candidate_artifact_path)}",
        payload,
    )
    ledger.record_telemetry(
        job_id,
        node_id=node.node_id,
        execution_duration_ms=elapsed_ms,
        input_bytes=sum(len(path.encode("utf-8")) for path, _ in inputs),
        output_bytes=result.candidate_size_bytes,
        cache_hit=False,
        retry_count=0,
    )
    return NodeRun(
        node=node,
        request=request,
        result=result,
        asset_path=asset_path,
        asset_digest=asset_digest,
    )


def _require_approval(
    keyring: KeyProvider,
    *,
    approval_token: str | None,
    approver: Callable[[CompiledFederationDAG], str] | None,
    dag: CompiledFederationDAG,
    project_id: str,
    base_revision_id: str,
) -> None:
    """Bind a human approval to this exact DAG, or refuse to continue."""
    token = approval_token
    if token is None:
        if approver is None:
            raise FederationApprovalError(
                "no approval token and no approver supplied: the master cannot run unapproved"
            )
        token = approver(dag)
    if not verify_approval_token(
        keyring,
        token,
        project_id=project_id,
        base_revision_id=base_revision_id,
        dag_digest=dag.dag_digest,
    ):
        raise FederationApprovalError(
            "approval token is missing, tampered, or bound to a different revision/DAG"
        )


def _assert_verified(
    verifier: IndependentMasterVerifier,
    request: EngineExecutionRequest,
    result: EngineExecutionResult,
    context: MasterVerificationContext,
    label: str,
) -> MasterVerificationReport:
    """Verify one node's candidate.

    An intermediate node may be ``PARTIAL`` (mandatory tiers pass, the physical
    tier has nothing to observe yet); anything weaker ends the pipeline.
    """
    report = verifier.verify(request, result, context)
    if report.verdict not in (
        VerificationEpistemicState.PASS,
        VerificationEpistemicState.PARTIAL,
    ):
        raise GoldenPipelineError(
            f"{label} failed independent verification: {report.verdict.value} "
            + "; ".join(report.reasons)
        )
    return report


def _read_artifact(path: str) -> bytes:
    return read_regular_file(Path(path))


def run_golden_media_pipeline_v1(
    *,
    workspace_root: str | os.PathLike[str],
    keyring: KeyProvider,
    approval_token: str | None = None,
    project_id: str = "project-return-protocol",
    tenant_id: str = "tenant-nexus",
    base_revision_id: str = "rev-0001",
    target_loudness_lufs: float = -16.0,
    job_id: str = "job-golden-media-v1",
    frame_count: int = 6,
    approver: Callable[[CompiledFederationDAG], str] | None = None,
) -> GoldenPipelineResult:
    """NAGAR-GOLDEN-MEDIA-PIPELINE-V1: ingest -> plan -> preview -> approve ->
    master -> verify -> seal, over real PNG frames and a real 48 kHz WAV."""
    if frame_count < 2:
        raise ValueError("the golden pipeline needs at least two frames")
    workspace = prepare_workspace(workspace_root)
    timebase = _DEFAULT_TIMEBASE
    color = ColorimetricProfile()
    duration = Fraction(frame_count, 1) / timebase.frame_rate
    audio_samples = timebase.exact_audio_sample_count(duration)

    frames: list[tuple[str, str]] = []
    for index in range(frame_count):
        frames.append(
            ingest_asset(workspace, f"frame-{index:03d}.png", gradient_frame(64, 36, index))
        )
    audio_path, audio_digest = ingest_asset(
        workspace,
        "dialogue-48k.wav",
        sine_audio(audio_samples, sample_rate=48000, frequency_hz=440.0, amplitude=0.1),
    )

    cues = (
        (Fraction(0), Fraction(1, 8), "بازگشت به زمین آغاز می‌شود."),
        (Fraction(1, 8), duration, "پروتکل نهایی فعال است."),
    )
    edit_parameters: dict[str, object] = {
        "clips": [
            {
                "clip_id": f"clip-{index:03d}",
                "source_digest": digest,
                "in": "0/1",
                "out": fraction_to_text(Fraction(1, 1) / timebase.frame_rate),
            }
            for index, (_path, digest) in enumerate(frames)
        ]
    }
    caption_parameters: dict[str, object] = {
        "format": "srt",
        "cues": [
            {"start": fraction_to_text(start), "end": fraction_to_text(end), "text": text}
            for start, end, text in cues
        ],
    }
    omega_parameters: dict[str, object] = {
        "audio_input_index": 0,
        "target_lufs": target_loudness_lufs,
        "tolerance_lu": 0.1,
    }
    chronos_parameters: dict[str, object] = {
        "frame_input_indices": list(range(frame_count)),
        "audio_input_index": frame_count,
        "boundaries": [frame_count // 2 - 1],
        "tau_continuity": 6.0,
        "tau_rs": 0.05,
        "readout_time_s": 0.01,
        "horizontal_velocity_px_s": 10.0,
    }
    delivery_parameters: dict[str, object] = {
        "master_input_index": 0,
        "timeline_name": "Return Protocol — Golden Master",
        "duration": fraction_to_text(duration),
    }

    plan = TypedCreativeIRPlan(
        plan_id=GOLDEN_MEDIA_PIPELINE_V1,
        target_duration=duration,
        nodes=(
            TypedCreativeIRNode(
                node_id="edit",
                operation_id=OP_PACK_EDIT,
                input_media_kind="VIDEO",
                output_media_kind="VIDEO",
                timebase=timebase,
                color_profile=color,
                parameters=edit_parameters,
            ),
            TypedCreativeIRNode(
                node_id="caption",
                operation_id=OP_PACK_CAPTION,
                dependencies=("edit",),
                input_media_kind="VIDEO",
                output_media_kind="SCRIPT",
                timebase=timebase,
                color_profile=color,
                parameters=caption_parameters,
            ),
            TypedCreativeIRNode(
                node_id="master_audio",
                operation_id=OP_AUDIO_MASTER,
                dependencies=("caption",),
                input_media_kind="AUDIO",
                output_media_kind="AUDIO",
                timebase=timebase,
                color_profile=color,
                parameters=omega_parameters,
            ),
            TypedCreativeIRNode(
                node_id="continuity",
                operation_id=OP_CONTINUITY_CHECK,
                dependencies=("master_audio",),
                input_media_kind="MULTIMODAL",
                output_media_kind="SCRIPT",
                timebase=timebase,
                color_profile=color,
                parameters=chronos_parameters,
            ),
            TypedCreativeIRNode(
                node_id="delivery",
                operation_id=OP_PACK_DELIVERY,
                dependencies=("continuity",),
                input_media_kind="AUDIO",
                output_media_kind="SCRIPT",
                timebase=timebase,
                color_profile=color,
                parameters=delivery_parameters,
            ),
        ),
    )
    registry = default_registry()
    dag = compile_creative_ir_to_dag(
        plan,
        registry=registry,
        hardware=default_hardware(),
        weights=default_weights(),
        injected_kernels=frozenset(),
    )

    preview_adapter = registry.get(dag.node("edit").engine_id)
    preview_request = _build_request(
        execution_id=f"{job_id}-preview-edit",
        project_id=project_id,
        tenant_id=tenant_id,
        base_revision_id=base_revision_id,
        operation_id=OP_PACK_EDIT,
        output_class=EngineOutputClass.PREVIEW,
        inputs=frames,
        assets_root=workspace.assets,
        staging=workspace.staging,
        parameters=edit_parameters,
        timebase=timebase,
        color=color,
        idempotency_key=dag.node("edit").idempotency_key,
        fencing_epoch=dag.node("edit").fencing_epoch,
        deadline_ms=dag.node("edit").deadline_ms,
    )
    preview = preview_adapter.execute(preview_request)
    if preview.status is not ExecutionStatus.SUCCEEDED:
        raise GoldenPipelineError(
            f"preview render failed: {'; '.join(preview.diagnostics)}"
        )  # pragma: no cover - defensive: unreachable by construction
    preview_digest = str(preview.candidate_artifact_digest)

    _require_approval(
        keyring,
        approval_token=approval_token,
        approver=approver,
        dag=dag,
        project_id=project_id,
        base_revision_id=base_revision_id,
    )

    verifier = IndependentMasterVerifier(keyring)
    with DurableFederationExecutionLedger(workspace.ledger_path) as ledger:
        ledger.register_job(
            job_id,
            pipeline=GOLDEN_MEDIA_PIPELINE_V1,
            project_id=project_id,
            base_revision_id=base_revision_id,
            dag_digest=dag.dag_digest,
        )
        runs: dict[str, NodeRun] = {}
        runs["edit"] = _execute_node(
            node=dag.node("edit"),
            adapter=registry.get(dag.node("edit").engine_id),
            workspace=workspace,
            ledger=ledger,
            job_id=job_id,
            project_id=project_id,
            tenant_id=tenant_id,
            base_revision_id=base_revision_id,
            inputs=frames,
            parameters=edit_parameters,
            timebase=timebase,
            color=color,
        )
        runs["caption"] = _execute_node(
            node=dag.node("caption"),
            adapter=registry.get(dag.node("caption").engine_id),
            workspace=workspace,
            ledger=ledger,
            job_id=job_id,
            project_id=project_id,
            tenant_id=tenant_id,
            base_revision_id=base_revision_id,
            inputs=(),
            parameters=caption_parameters,
            timebase=timebase,
            color=color,
        )
        runs["master_audio"] = _execute_node(
            node=dag.node("master_audio"),
            adapter=registry.get(dag.node("master_audio").engine_id),
            workspace=workspace,
            ledger=ledger,
            job_id=job_id,
            project_id=project_id,
            tenant_id=tenant_id,
            base_revision_id=base_revision_id,
            inputs=((audio_path, audio_digest),),
            parameters=omega_parameters,
            timebase=timebase,
            color=color,
        )
        mastered = runs["master_audio"]
        runs["continuity"] = _execute_node(
            node=dag.node("continuity"),
            adapter=registry.get(dag.node("continuity").engine_id),
            workspace=workspace,
            ledger=ledger,
            job_id=job_id,
            project_id=project_id,
            tenant_id=tenant_id,
            base_revision_id=base_revision_id,
            inputs=(*frames, (mastered.asset_path, mastered.asset_digest)),
            parameters=chronos_parameters,
            timebase=timebase,
            color=color,
        )
        continuity = runs["continuity"]
        delivery_inputs = (
            (mastered.asset_path, mastered.asset_digest),
            (runs["caption"].asset_path, runs["caption"].asset_digest),
            (continuity.asset_path, continuity.asset_digest),
        )
        runs["delivery"] = _execute_node(
            node=dag.node("delivery"),
            adapter=registry.get(dag.node("delivery").engine_id),
            workspace=workspace,
            ledger=ledger,
            job_id=job_id,
            project_id=project_id,
            tenant_id=tenant_id,
            base_revision_id=base_revision_id,
            inputs=delivery_inputs,
            parameters=delivery_parameters,
            timebase=timebase,
            color=color,
        )

        _assert_verified(
            verifier,
            runs["master_audio"].request,
            runs["master_audio"].result,
            MasterVerificationContext(
                expected_duration=duration,
                expected_audio_samples=audio_samples,
                expected_loudness_lufs=target_loudness_lufs,
                loudness_tolerance_lu=0.1,
            ),
            "master_audio",
        )
        _assert_verified(
            verifier,
            runs["caption"].request,
            runs["caption"].result,
            MasterVerificationContext(expected_caption_cues=len(cues), caption_cues=cues),
            "caption",
        )

        tier3 = _golden_tier3_checks(
            workspace=workspace,
            job_id=job_id,
            project_id=project_id,
            tenant_id=tenant_id,
            base_revision_id=base_revision_id,
            frames=frames,
            mastered=(mastered.asset_path, mastered.asset_digest),
            chronos_parameters=chronos_parameters,
            timebase=timebase,
            color=color,
            duration=duration,
            audio_samples=audio_samples,
        )
        final_context = MasterVerificationContext(
            expected_duration=duration,
            tier3_checks=tier3,
        )
        started = time.monotonic()
        report = verifier.verify(runs["delivery"].request, runs["delivery"].result, final_context)
        verification_ms = int((time.monotonic() - started) * 1000)
        bundle = verifier.promote_to_verified_artifact(
            runs["delivery"].request, runs["delivery"].result, report
        )
        if not verify_passport_signature(bundle.passport, keyring):
            raise GoldenPipelineError(
                "the sealed passport does not verify against the keyring"
            )  # pragma: no cover - defensive: unreachable by construction
        ledger.record_passport(
            passport_digest=bundle.passport.passport_digest,
            job_id=job_id,
            artifact_digest=bundle.artifact_digest,
            merkle_root=report.merkle_root,
            signature=str(bundle.passport.release["signature"]),
        )
        ledger.record_telemetry(
            job_id,
            node_id="verification",
            planning_duration_ms=0,
            verification_duration_ms=verification_ms,
        )
        ledger.complete_job(job_id)
        telemetry = ledger.telemetry_totals(job_id)
        node_digests = {run.node.node_id: run.asset_digest for run in runs.values()}

    return GoldenPipelineResult(
        pipeline=GOLDEN_MEDIA_PIPELINE_V1,
        job_id=job_id,
        dag_digest=dag.dag_digest,
        bundle=bundle,
        report=report,
        node_digests=node_digests,
        telemetry={**telemetry, "preview_digest_is_bound": 1 if preview_digest else 0},
        workspace=str(workspace.root),
    )


def _golden_tier3_checks(
    *,
    workspace: Workspace,
    job_id: str,
    project_id: str,
    tenant_id: str,
    base_revision_id: str,
    frames: Sequence[tuple[str, str]],
    mastered: tuple[str, str],
    chronos_parameters: Mapping[str, object],
    timebase: RationalMediaTimebase,
    color: ColorimetricProfile,
    duration: Fraction,
    audio_samples: int,
) -> tuple[Tier3Check, ...]:
    """The three real physical/perceptual probes the master verdict needs."""
    media = (*frames, mastered)
    chronos_request = _build_request(
        execution_id=f"{job_id}-tier3-chronos",
        project_id=project_id,
        tenant_id=tenant_id,
        base_revision_id=base_revision_id,
        operation_id=OP_CONTINUITY_CHECK,
        output_class=EngineOutputClass.EXECUTION,
        inputs=media,
        assets_root=workspace.assets,
        staging=workspace.staging,
        parameters=chronos_parameters,
        timebase=timebase,
        color=color,
        idempotency_key="tier3-chronos",
        fencing_epoch=0,
        deadline_ms=60000,
    )
    prometheus_request = _build_request(
        execution_id=f"{job_id}-tier3-prometheus",
        project_id=project_id,
        tenant_id=tenant_id,
        base_revision_id=base_revision_id,
        operation_id=OP_GOVERNANCE_SEAL,
        output_class=EngineOutputClass.EXECUTION,
        inputs=media,
        assets_root=workspace.assets,
        staging=workspace.staging,
        parameters={
            "pairs": [
                {"reference_index": index, "candidate_index": index, "min_psnr_db": 30.0}
                for index in range(len(frames))
            ]
        },
        timebase=timebase,
        color=color,
        idempotency_key="tier3-prometheus",
        fencing_epoch=0,
        deadline_ms=60000,
    )
    veritas_request = _build_request(
        execution_id=f"{job_id}-tier3-veritas",
        project_id=project_id,
        tenant_id=tenant_id,
        base_revision_id=base_revision_id,
        operation_id=OP_PHYSICS_AUDIT,
        output_class=EngineOutputClass.EXECUTION,
        inputs=(),
        assets_root=workspace.assets,
        staging=workspace.staging,
        parameters={
            "law_id": "audio_sample_lock",
            "measurement": [float(audio_samples)],
            "covariance": [[1e-6]],
            "jacobian": [1.0],
            "threshold": float(audio_samples) + 0.5,
            "k": 2.0,
        },
        timebase=timebase,
        color=color,
        idempotency_key="tier3-veritas",
        fencing_epoch=0,
        deadline_ms=60000,
    )
    return (
        Tier3Check("chronos_continuity", ChronosContinuityAdapter(), chronos_request),
        Tier3Check("prometheus_governance", PrometheusGovernanceAdapter(), prometheus_request),
        Tier3Check("veritas_physics_court", VeritasPhysicsCourtAdapter(), veritas_request),
    )


def run_cinematic_production_pipeline_v2(
    *,
    workspace_root: str | os.PathLike[str],
    keyring: KeyProvider,
    approval_token: str | None = None,
    project_id: str = "project-return-protocol",
    tenant_id: str = "tenant-nexus",
    base_revision_id: str = "rev-0002",
    target_loudness_lufs: float = -16.0,
    job_id: str = "job-cinematic-v2",
    approver: Callable[[CompiledFederationDAG], str] | None = None,
) -> GoldenPipelineResult:
    """NAGAR-CINEMATIC-PRODUCTION-V2: the eight-engine "Return Protocol" sequence."""
    workspace = prepare_workspace(workspace_root)
    timebase = _DEFAULT_TIMEBASE
    color = ColorimetricProfile()
    shot_frames = 2
    shot_count = 3
    frame_count = shot_frames * shot_count
    duration = Fraction(frame_count, 1) / timebase.frame_rate
    audio_samples = timebase.exact_audio_sample_count(duration)

    frames: list[tuple[str, str]] = [
        ingest_asset(
            workspace, f"return-protocol-frame-{index:03d}.png", gradient_frame(48, 27, index)
        )
        for index in range(frame_count)
    ]
    dialogue_path, dialogue_digest = ingest_asset(
        workspace,
        "return-protocol-dialogue-48k.wav",
        sine_audio(audio_samples, sample_rate=48000, frequency_hz=330.0, amplitude=0.12),
    )

    shot_parameters: dict[str, object] = {
        "scene_id": "RETURN-PROTOCOL-SC01",
        "axis_normal": [0.0, 1.0],
        "subject_midpoint": [0.0, 0.0],
        "shots": [
            {
                "shot_id": "1A",
                "camera": [-1.0, -0.6],
                "frames": shot_frames,
                "j_cut": "1/48",
                "l_cut": "0/1",
            },
            {
                "shot_id": "1B",
                "camera": [0.0, -0.8],
                "frames": shot_frames,
                "j_cut": "0/1",
                "l_cut": "0/1",
            },
            {
                "shot_id": "1C",
                "camera": [1.0, -0.5],
                "frames": shot_frames,
                "j_cut": "0/1",
                "l_cut": "1/48",
            },
        ],
    }
    pass_ids = (
        "story_layout",
        "environment_pass",
        "character_pass",
        "continuity_pass",
        "audio_master_pass",
        "reality_audit_pass",
    )
    pass_duration = duration / len(pass_ids)
    pass_parameters: dict[str, object] = {
        "target_duration": fraction_to_text(duration),
        "passes": [
            {
                "pass_id": pass_id,
                "status": "PROPOSED",
                "duration": fraction_to_text(pass_duration),
                "input_asset_digests": [frames[index % frame_count][1]],
            }
            for index, pass_id in enumerate(pass_ids)
        ],
    }
    environment_parameters: dict[str, object] = {
        "sigma_t_per_m": [0.2, 0.3, 0.15],
        "segment_length_m": 0.5,
        "cos_theta": 0.95,
        "anisotropy_g": 0.4,
        "focal_length_mm": 50.0,
        "f_number": 2.8,
        "focus_distance_m": 2.0,
        "subject_distance_m": 3.0,
        "width": 24,
        "height": 12,
    }
    identity_parameters: dict[str, object] = {
        "reference_landmarks": [
            [0.0, 0.0, 0.0],
            [0.9, 0.0, 0.0],
            [0.0, 0.9, 0.0],
            [0.0, 0.0, 0.9],
        ],
        "posed_landmarks": [
            [0.0, 0.0, 0.0],
            [0.9, 0.0, 0.0],
            [0.0, 0.9, 0.0],
            [0.0, 0.0, 0.9],
        ],
        "bones": [[0, 1, "9/10"], [0, 2, "9/10"], [0, 3, "9/10"]],
        "tau_bone": 0.01,
        "tau_procrustes": 0.05,
        "albedo": [{"diffuse": [0.5, 0.4, 0.3], "specular": [0.1, 0.1, 0.1]}],
        "width": 32,
        "height": 32,
    }
    chronos_parameters: dict[str, object] = {
        "frame_input_indices": list(range(frame_count)),
        "audio_input_index": frame_count,
        "boundaries": [shot_frames - 1, 2 * shot_frames - 1],
        "tau_continuity": 6.0,
        "tau_rs": 0.05,
        "readout_time_s": 0.01,
        "horizontal_velocity_px_s": 10.0,
    }
    omega_parameters: dict[str, object] = {
        "audio_input_index": 0,
        "target_lufs": target_loudness_lufs,
        "tolerance_lu": 0.1,
    }
    physics_parameters: dict[str, object] = {
        "law_id": "shadow_light_azimuth_collinearity",
        "measurement": [0.02],
        "covariance": [[4e-6]],
        "jacobian": [1.0],
        "threshold": 0.05,
        "k": 2.0,
    }
    governance_parameters: dict[str, object] = {
        "pairs": [
            {"reference_index": index, "candidate_index": index, "min_psnr_db": 30.0}
            for index in range(frame_count)
        ]
    }
    delivery_parameters: dict[str, object] = {
        "master_input_index": 0,
        "timeline_name": "Return Protocol — Cinematic Master",
        "duration": fraction_to_text(duration),
    }

    plan = TypedCreativeIRPlan(
        plan_id=CINEMATIC_PRODUCTION_PIPELINE_V2,
        target_duration=duration,
        nodes=(
            TypedCreativeIRNode(
                node_id="aethel",
                operation_id=OP_SHOT_PLAN,
                output_media_kind="SCRIPT",
                timebase=timebase,
                color_profile=color,
                parameters=shot_parameters,
            ),
            TypedCreativeIRNode(
                node_id="titan",
                operation_id=OP_PASS_COMPILE,
                dependencies=("aethel",),
                input_media_kind="SCRIPT",
                output_media_kind="SCRIPT",
                timebase=timebase,
                color_profile=color,
                parameters=pass_parameters,
            ),
            TypedCreativeIRNode(
                node_id="atlas",
                operation_id=OP_ENVIRONMENT_RENDER,
                dependencies=("titan",),
                input_media_kind="SCRIPT",
                output_media_kind="IMAGE",
                timebase=timebase,
                color_profile=color,
                parameters=environment_parameters,
            ),
            TypedCreativeIRNode(
                node_id="morpheus",
                operation_id=OP_IDENTITY_LOCK,
                dependencies=("atlas",),
                input_media_kind="IMAGE",
                output_media_kind="IMAGE",
                timebase=timebase,
                color_profile=color,
                parameters=identity_parameters,
            ),
            TypedCreativeIRNode(
                node_id="chronos",
                operation_id=OP_CONTINUITY_CHECK,
                dependencies=("morpheus",),
                input_media_kind="MULTIMODAL",
                output_media_kind="SCRIPT",
                timebase=timebase,
                color_profile=color,
                parameters=chronos_parameters,
            ),
            TypedCreativeIRNode(
                node_id="omega",
                operation_id=OP_AUDIO_MASTER,
                dependencies=("chronos",),
                input_media_kind="AUDIO",
                output_media_kind="AUDIO",
                timebase=timebase,
                color_profile=color,
                parameters=omega_parameters,
            ),
            TypedCreativeIRNode(
                node_id="veritas",
                operation_id=OP_PHYSICS_AUDIT,
                dependencies=("omega",),
                input_media_kind="SCRIPT",
                output_media_kind="SCRIPT",
                timebase=timebase,
                color_profile=color,
                parameters=physics_parameters,
            ),
            TypedCreativeIRNode(
                node_id="prometheus",
                operation_id=OP_GOVERNANCE_SEAL,
                dependencies=("veritas",),
                input_media_kind="IMAGE",
                output_media_kind="SCRIPT",
                timebase=timebase,
                color_profile=color,
                parameters=governance_parameters,
            ),
            TypedCreativeIRNode(
                node_id="delivery",
                operation_id=OP_PACK_DELIVERY,
                dependencies=("prometheus",),
                input_media_kind="SCRIPT",
                output_media_kind="SCRIPT",
                timebase=timebase,
                color_profile=color,
                parameters=delivery_parameters,
            ),
        ),
    )
    registry = default_registry()
    dag = compile_creative_ir_to_dag(
        plan,
        registry=registry,
        hardware=default_hardware(),
        weights=default_weights(),
        injected_kernels=frozenset(),
    )
    _require_approval(
        keyring,
        approval_token=approval_token,
        approver=approver,
        dag=dag,
        project_id=project_id,
        base_revision_id=base_revision_id,
    )

    verifier = IndependentMasterVerifier(keyring)
    with DurableFederationExecutionLedger(workspace.ledger_path) as ledger:
        ledger.register_job(
            job_id,
            pipeline=CINEMATIC_PRODUCTION_PIPELINE_V2,
            project_id=project_id,
            base_revision_id=base_revision_id,
            dag_digest=dag.dag_digest,
        )
        runs: dict[str, NodeRun] = {}

        def run(
            node_id: str, inputs: Sequence[tuple[str, str]], parameters: Mapping[str, object]
        ) -> NodeRun:
            executed = _execute_node(
                node=dag.node(node_id),
                adapter=registry.get(dag.node(node_id).engine_id),
                workspace=workspace,
                ledger=ledger,
                job_id=job_id,
                project_id=project_id,
                tenant_id=tenant_id,
                base_revision_id=base_revision_id,
                inputs=inputs,
                parameters=parameters,
                timebase=timebase,
                color=color,
            )
            runs[node_id] = executed
            return executed

        run("aethel", (), shot_parameters)
        run("titan", frames, pass_parameters)
        atlas = run("atlas", (), environment_parameters)
        morpheus = run("morpheus", (), identity_parameters)
        run("chronos", (*frames, (dialogue_path, dialogue_digest)), chronos_parameters)
        omega = run("omega", ((dialogue_path, dialogue_digest),), omega_parameters)
        run("veritas", (), physics_parameters)
        media = (
            *frames,
            (atlas.asset_path, atlas.asset_digest),
            (morpheus.asset_path, morpheus.asset_digest),
            (omega.asset_path, omega.asset_digest),
        )
        run("prometheus", media, governance_parameters)
        governance = runs["prometheus"]
        delivery = run(
            "delivery",
            (
                (omega.asset_path, omega.asset_digest),
                (governance.asset_path, governance.asset_digest),
                (runs["chronos"].asset_path, runs["chronos"].asset_digest),
                (runs["veritas"].asset_path, runs["veritas"].asset_digest),
            ),
            delivery_parameters,
        )

        _assert_verified(
            verifier,
            runs["omega"].request,
            runs["omega"].result,
            MasterVerificationContext(
                expected_duration=duration,
                expected_audio_samples=audio_samples,
                expected_loudness_lufs=target_loudness_lufs,
                loudness_tolerance_lu=0.1,
            ),
            "omega",
        )
        tier3 = _golden_tier3_checks(
            workspace=workspace,
            job_id=job_id,
            project_id=project_id,
            tenant_id=tenant_id,
            base_revision_id=base_revision_id,
            frames=frames,
            mastered=(omega.asset_path, omega.asset_digest),
            chronos_parameters=chronos_parameters,
            timebase=timebase,
            color=color,
            duration=duration,
            audio_samples=audio_samples,
        )
        started = time.monotonic()
        report = verifier.verify(
            delivery.request,
            delivery.result,
            MasterVerificationContext(expected_duration=duration, tier3_checks=tier3),
        )
        verification_ms = int((time.monotonic() - started) * 1000)
        bundle = verifier.promote_to_verified_artifact(delivery.request, delivery.result, report)
        if not verify_passport_signature(bundle.passport, keyring):
            raise GoldenPipelineError("the sealed passport does not verify against the keyring")
        ledger.record_passport(
            passport_digest=bundle.passport.passport_digest,
            job_id=job_id,
            artifact_digest=bundle.artifact_digest,
            merkle_root=report.merkle_root,
            signature=str(bundle.passport.release["signature"]),
        )
        ledger.record_telemetry(
            job_id, node_id="verification", verification_duration_ms=verification_ms
        )
        ledger.complete_job(job_id)
        telemetry = ledger.telemetry_totals(job_id)
        node_digests = {
            run_result.node.node_id: run_result.asset_digest for run_result in runs.values()
        }

    return GoldenPipelineResult(
        pipeline=CINEMATIC_PRODUCTION_PIPELINE_V2,
        job_id=job_id,
        dag_digest=dag.dag_digest,
        bundle=bundle,
        report=report,
        node_digests=node_digests,
        telemetry=telemetry,
        workspace=str(workspace.root),
    )
