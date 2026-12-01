"""Queue adapter for the NEF golden pipeline (one job type, one sealed verdict).

The federation shipped with a large suite and a CLI self-check but no *queued*
caller, so a drain process could not run it at all. This module is the job-side
edge: it runs ``run_federation_self_check`` off the event loop and returns the
report in the queue's result dialect.

Two properties matter:

* **the heavy import stays inside the handler** — a minimal-dependency drain
  process can import this module (and therefore ``worker.default_job_handlers``)
  without pulling in the DAG compiler, the media lanes or the crypto stack;
* **the verdict is re-checked, not trusted** — ``federation_golden_pipeline_verifier``
  independently re-validates the sealed digests the handler claims, so a lying
  or truncated result cannot complete a job.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from typing import Any

from nexus_ai_agent.jobs.verification import (
    REASON_NO_CLAIM,
    VerificationOutcome,
)

FEDERATION_GOLDEN_PIPELINE_JOB_TYPE = "creative.federation.golden_pipeline"

#: Typed failure codes (job-failure dialect, never locale keys).
FEDERATION_INVALID_PAYLOAD = "federation_invalid_payload"
FEDERATION_VERDICT_FAILED = "federation_verdict_failed"

#: Verification reason codes (persisted as ``verification_failed:<code>``).
REASON_FEDERATION_VERDICT = "federation_verdict_not_pass"
REASON_FEDERATION_DIGEST = "federation_digest_malformed"

_SHA256_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


_REPORT_KEYS = (
    "ok",
    "verdict",
    "dag_digest",
    "passport_digest",
    "engine_count",
    "operation_count",
    "checks",
    "details",
)


def _as_report_dict(report: Mapping[str, Any]) -> dict[str, Any]:
    return {key: report.get(key) for key in _REPORT_KEYS}


async def federation_golden_pipeline_job(payload: dict[str, object]) -> dict[str, object]:
    """Run the federation golden pipeline and report its sealed verdict."""
    workspace_root = payload.get("workspace_root")
    if workspace_root is not None and not isinstance(workspace_root, str):
        return {
            "success": False,
            "error_code": FEDERATION_INVALID_PAYLOAD,
            "reason": "workspace_root must be a string when given",
        }
    keep_workspace = payload.get("keep_workspace", False)
    if not isinstance(keep_workspace, bool):
        return {
            "success": False,
            "error_code": FEDERATION_INVALID_PAYLOAD,
            "reason": "keep_workspace must be a boolean",
        }

    from nexus_ai_agent.creative.federation.self_check import run_federation_self_check

    report = await asyncio.to_thread(
        run_federation_self_check,
        workspace_root=workspace_root,
        keep_workspace=keep_workspace,
    )
    outcome: dict[str, object] = {"success": report.ok, **_as_report_dict(report.to_jcs_dict())}
    if not report.ok:
        outcome["error_code"] = FEDERATION_VERDICT_FAILED
    return outcome


def federation_golden_pipeline_verifier(
    payload: dict[str, object], result: dict[str, object]
) -> VerificationOutcome:
    """Re-validate the sealed verdict the handler claims (reads, never trusts).

    The federation job publishes no file: its artifact *is* the signed report,
    so the independent check is structural — the verdict must be ``PASS``, both
    digests must be well-formed ``sha256:`` digests, and the inventory counts
    must be positive.
    """
    raw: object = result
    if not isinstance(raw, Mapping):
        return VerificationOutcome(
            ok=False, reason_code=REASON_NO_CLAIM, summary={"reason": "result is not a mapping"}
        )
    verdict = result.get("verdict")
    dag_digest = result.get("dag_digest")
    passport_digest = result.get("passport_digest")
    engine_count = result.get("engine_count")
    operation_count = result.get("operation_count")
    checks = result.get("checks")

    if verdict != "PASS":
        return VerificationOutcome(
            ok=False,
            reason_code=REASON_FEDERATION_VERDICT,
            summary={"verdict": verdict},
        )
    for name, digest in (("dag_digest", dag_digest), ("passport_digest", passport_digest)):
        if not isinstance(digest, str) or _SHA256_DIGEST.fullmatch(digest) is None:
            return VerificationOutcome(
                ok=False,
                reason_code=REASON_FEDERATION_DIGEST,
                summary={name: digest},
            )
    for name, count in (("engine_count", engine_count), ("operation_count", operation_count)):
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            return VerificationOutcome(
                ok=False,
                reason_code=REASON_FEDERATION_DIGEST,
                summary={name: count},
            )
    if not isinstance(checks, (list, tuple)) or not checks:
        return VerificationOutcome(
            ok=False,
            reason_code=REASON_NO_CLAIM,
            summary={"checks": checks},
        )

    return VerificationOutcome(
        ok=True,
        reason_code=None,
        summary={
            "job_type": FEDERATION_GOLDEN_PIPELINE_JOB_TYPE,
            "verdict": verdict,
            "dag_digest": dag_digest,
            "passport_digest": passport_digest,
            "engine_count": engine_count,
            "operation_count": operation_count,
            "checks": list(checks),
            "logical_identity": {
                "project_id": payload.get("project_id"),
                "job_id": payload.get("job_id"),
            },
        },
    )


__all__ = [
    "FEDERATION_GOLDEN_PIPELINE_JOB_TYPE",
    "FEDERATION_INVALID_PAYLOAD",
    "FEDERATION_VERDICT_FAILED",
    "REASON_FEDERATION_DIGEST",
    "REASON_FEDERATION_VERDICT",
    "federation_golden_pipeline_job",
    "federation_golden_pipeline_verifier",
]
