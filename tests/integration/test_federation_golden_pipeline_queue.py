"""The NEF golden pipeline completes through the real queue with a verified verdict.

This is the "implemented, not reachable" proof for the federation job: a job is
enqueued by type, drained by ``InProcessJobQueue`` with the default handler and
verifier registries, and only the queue's own independent verification may let
it become ``COMPLETED``.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from nexus_ai_agent.adapters.in_process_job_queue import (
    InProcessJobQueue,
    default_artifact_verifiers,
)
from nexus_ai_agent.application.ports.job_queue import JobStatus
from nexus_ai_agent.creative.federation.worker_adapter import (
    FEDERATION_GOLDEN_PIPELINE_JOB_TYPE,
)
from nexus_ai_agent.worker import default_job_handlers

_TIMEOUT_S = 180


async def _drive(tmp_path: Path) -> tuple[JobStatus, dict[str, object] | None]:
    queue = InProcessJobQueue(
        tmp_path / "queue.sqlite3",
        handlers=default_job_handlers(),
        artifact_verifiers=default_artifact_verifiers(),
    )
    await queue.acquire_ownership()
    try:
        job_id = await queue.enqueue(
            job_type=FEDERATION_GOLDEN_PIPELINE_JOB_TYPE,
            idempotency_key="federation-golden-1",
            payload={"workspace_root": str(tmp_path / "ws")},
        )
        deadline = time.monotonic() + _TIMEOUT_S
        while True:
            status = await queue.get_status(job_id)
            if status in (JobStatus.COMPLETED, JobStatus.FAILED_TERMINAL):
                return status, await queue.get_result(job_id)
            if time.monotonic() > deadline:
                raise AssertionError(f"federation job still {status} after {_TIMEOUT_S}s")
            await asyncio.sleep(0.1)
    finally:
        await queue.shutdown()


def test_federation_pipeline_job_completes_with_a_verified_verdict(tmp_path: Path) -> None:
    status, result = asyncio.run(_drive(tmp_path))

    assert status is JobStatus.COMPLETED
    assert result is not None
    assert result["verdict"] == "PASS"
    assert str(result["dag_digest"]).startswith("sha256:")
    assert str(result["passport_digest"]).startswith("sha256:")
    assert result["engine_count"] == 15
    assert result["operation_count"] == 15
    # The queue's own verification step (not the handler) produced this block.
    block = result["artifact_verification"]
    assert block["job_type"] == FEDERATION_GOLDEN_PIPELINE_JOB_TYPE
    assert block["verdict"] == "PASS"
    assert block["dag_digest"] == result["dag_digest"]
    assert block["passport_digest"] == result["passport_digest"]
