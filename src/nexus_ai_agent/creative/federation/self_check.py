"""A production self-check of the whole federation, runnable from a CLI or a route.

The federation shipped with a very large test suite but no production caller,
which is exactly the state an audit calls "implemented, not reachable". This
module is the smallest honest consumer: it exercises the registry preflight, the
DAG compiler, the three-tier verifier and ``NAGAR-GOLDEN-MEDIA-PIPELINE-V1`` on
a throwaway workspace and returns a JSON-projectable report.

It writes only inside the workspace it is given (a temporary directory by
default) and never touches repository state, so ``--check``/``--docs`` remain
byte-identical.
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType

from nexus_ai_agent.connect.key_provider import KeyProvider, StaticKeyRing
from nexus_ai_agent.creative.federation.contracts import (
    VerificationEpistemicState,
    jsonable_value,
)
from nexus_ai_agent.creative.federation.golden_pipelines import (
    GOLDEN_MEDIA_PIPELINE_V1,
    GoldenPipelineError,
    default_registry,
    mint_approval_token,
    run_golden_media_pipeline_v1,
)
from nexus_ai_agent.creative.federation.registry_and_portfolio import (
    NagarEngineFederationRegistry,
)

#: Domain-separated, non-secret key material: a self-check must be reproducible
#: on every machine, so it cannot depend on deployment secrets.
SELF_CHECK_KEY_ID = "nagar-self-check"
_SELF_CHECK_MATERIAL = hashlib.sha256(b"NEF\x00self-check\x00v1").digest()


def self_check_keyring() -> StaticKeyRing:
    """The deterministic keyring a self-check signs with (never a real secret)."""
    return StaticKeyRing({SELF_CHECK_KEY_ID: _SELF_CHECK_MATERIAL}, active_key_id=SELF_CHECK_KEY_ID)


@dataclass(frozen=True)
class FederationSelfCheckReport:
    """What a self-check observed, with one line of evidence per stage."""

    ok: bool
    verdict: str
    dag_digest: str
    passport_digest: str
    #: Number of engine MANIFESTS in the registry -- not the number of engines
    #: this self-check executed (it executes exactly one golden pipeline and
    #: reports which stages the registry declared).  See
    #: :func:`run_federation_self_check`.
    engine_count: int
    operation_count: int
    checks: tuple[str, ...] = ()
    details: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "details", MappingProxyType(dict(self.details)))

    def to_jcs_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "verdict": self.verdict,
            "dag_digest": self.dag_digest,
            "passport_digest": self.passport_digest,
            "engine_count": self.engine_count,
            "operation_count": self.operation_count,
            "checks": list(self.checks),
            "details": jsonable_value(self.details),
        }


def _inventory(registry: NagarEngineFederationRegistry) -> tuple[int, int]:
    manifests = registry.manifests()
    operations = {
        operation for manifest in manifests for operation in manifest.supported_operations
    }
    return len(manifests), len(operations)


def run_federation_self_check(
    *, workspace_root: str | Path | None = None, keep_workspace: bool = False
) -> FederationSelfCheckReport:
    """Run the four federation stages and report the sealed verdict.

    ``workspace_root`` is created if missing; when it is ``None`` a temporary
    directory is used and removed afterwards unless ``keep_workspace`` is set.

    ``engine_count`` in the returned report counts the engine **manifests** the
    registry declares (``registry.manifests()``); it is NOT the number of
    engines this self-check executed.  The self-check executes one golden
    pipeline (``NAGAR-GOLDEN-MEDIA-PIPELINE-V1``) and records which stages that
    pipeline reports in ``checks``; no field in this report is a per-engine
    execution count.
    """
    if workspace_root is None:
        owned = True
        root = Path(tempfile.mkdtemp(prefix="nef-self-check-"))
    else:
        owned = False
        root = Path(workspace_root)
    registry = default_registry()
    checks: list[str] = []
    details: dict[str, object] = {}
    try:
        engine_count, operation_count = _inventory(registry)
        checks.append(f"registry:engines={engine_count}:operations={operation_count}")
        if engine_count == 0 or operation_count == 0:
            return FederationSelfCheckReport(
                ok=False,
                verdict=VerificationEpistemicState.BLOCKED.value,
                dag_digest="",
                passport_digest="",
                engine_count=engine_count,
                operation_count=operation_count,
                checks=tuple(checks),
                details={"reason": "empty_registry"},
            )

        keyring: KeyProvider = self_check_keyring()
        result = run_golden_media_pipeline_v1(
            workspace_root=root,
            keyring=keyring,
            approver=lambda dag: mint_approval_token(
                keyring,
                project_id="project-return-protocol",
                base_revision_id="rev-0001",
                dag_digest=dag.dag_digest,
            ),
        )
        checks.append(f"pipeline:{result.pipeline}")
        checks.append(f"dag:{result.dag_digest}")
        checks.append(f"verdict:{result.report.verdict.value}")
        checks.append(f"passport:{result.bundle.passport.passport_digest}")
        details = {
            "job_id": result.job_id,
            "nodes": len(result.node_digests),
            "merkle_root": result.report.merkle_root,
            "artifact_digest": result.bundle.artifact_digest,
            "telemetry": dict(result.telemetry),
        }
        ok = (
            result.pipeline == GOLDEN_MEDIA_PIPELINE_V1
            and result.report.verdict is VerificationEpistemicState.PASS
            and result.bundle.passport.passport_digest.startswith("sha256:")
        )
        return FederationSelfCheckReport(
            ok=ok,
            verdict=result.report.verdict.value,
            dag_digest=result.dag_digest,
            passport_digest=result.bundle.passport.passport_digest,
            engine_count=engine_count,
            operation_count=operation_count,
            checks=tuple(checks),
            details=details,
        )
    except (GoldenPipelineError, ValueError, OSError) as error:
        checks.append(f"error:{type(error).__name__}:{error}")
        return FederationSelfCheckReport(
            ok=False,
            verdict=VerificationEpistemicState.BLOCKED.value,
            dag_digest="",
            passport_digest="",
            engine_count=0,
            operation_count=0,
            checks=tuple(checks),
            details={"error": f"{type(error).__name__}: {error}"},
        )
    finally:
        if owned and not keep_workspace:
            shutil.rmtree(root, ignore_errors=True)


__all__ = [
    "SELF_CHECK_KEY_ID",
    "FederationSelfCheckReport",
    "run_federation_self_check",
    "self_check_keyring",
]
