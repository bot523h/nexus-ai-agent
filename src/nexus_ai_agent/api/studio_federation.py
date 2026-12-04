"""Studio API projection for the NAGAR Engine Federation.

``api/studio_web.py`` may not import ``nexus_ai_agent.creative`` (see
``tests/architecture/test_studio_web_boundary.py``), so the federation lives
behind this one module the same way pack integrity lives behind
``api/studio_packs.py``. It is the production caller the audit asked for: the
Studio UI can run the federation self-check and execute
``NAGAR-GOLDEN-MEDIA-PIPELINE-V1`` through HTTP, and both paths are the same
code the CLI runs.

Every response is JSON-projectable and cache-hostile (the router is mounted
under ``/api/studio`` so the existing ``no-store`` middleware applies).

The federation itself is imported inside the handlers, never at module scope:
``studio_web`` is imported by every API test, and the Studio surface's dependency
set must not grow into the federation's (the CI Studio-auth job installs a pinned
minimal closure). Importing here would make an unrelated Studio test fail on a
missing federation dependency.
"""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Request

from nexus_ai_agent.api.safe_errors import log_api_failure, safe_detail
from nexus_ai_agent.api.auth_first_route import AuthFirstRoute
from nexus_ai_agent.api.studio_session import require_studio_caller

#: The exact operation set the endpoint exposes; anything else is a 400.
SUPPORTED_PIPELINES: tuple[str, ...] = ("NAGAR-GOLDEN-MEDIA-PIPELINE-V1",)

router = APIRouter(
    prefix="/api/studio/v2/federation",
    tags=["studio-federation"],
    route_class=AuthFirstRoute,
)


@dataclass(frozen=True)
class GoldenPipelineRequestBody:
    """Validated body of ``POST /api/studio/v2/federation/execute-golden-pipeline``."""

    pipeline: str
    project_id: str
    tenant_id: str
    base_revision_id: str
    target_loudness_lufs: float
    frame_count: int


def _identifier(value: object, name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 128:
        raise HTTPException(status_code=400, detail=f"invalid_{name}")
    return value


def _parse_body(payload: Mapping[str, object]) -> GoldenPipelineRequestBody:
    pipeline = payload.get("pipeline", SUPPORTED_PIPELINES[0])
    if not isinstance(pipeline, str) or pipeline not in SUPPORTED_PIPELINES:
        raise HTTPException(status_code=400, detail="unsupported_pipeline")
    raw_project = payload.get("project_id", "project-return-protocol")
    raw_tenant = payload.get("tenant_id", "tenant-nexus")
    raw_revision = payload.get("base_revision_id", "rev-0001")
    project_id = _identifier(raw_project, "project_id")
    tenant_id = _identifier(raw_tenant, "tenant_id")
    base_revision_id = _identifier(raw_revision, "base_revision_id")
    loudness = payload.get("target_loudness_lufs", -16.0)
    if isinstance(loudness, bool) or not isinstance(loudness, (int, float)):
        raise HTTPException(status_code=400, detail="invalid_target_loudness_lufs")
    if not -40.0 <= float(loudness) <= -5.0:
        raise HTTPException(status_code=400, detail="target_loudness_out_of_range")
    frame_count = payload.get("frame_count", 6)
    if isinstance(frame_count, bool) or not isinstance(frame_count, int):
        raise HTTPException(status_code=400, detail="invalid_frame_count")
    # The golden slice authors its second caption cue from 1/8 s to the clip
    # duration, so it needs at least a quarter second of media (six frames at
    # 24 fps); anything shorter produces a zero-length cue and the pipeline
    # refuses it. Rejecting it here keeps the failure a 400, not a 409.
    if not 6 <= frame_count <= 600:
        raise HTTPException(status_code=400, detail="frame_count_out_of_range")
    return GoldenPipelineRequestBody(
        pipeline=pipeline,
        project_id=project_id,
        tenant_id=tenant_id,
        base_revision_id=base_revision_id,
        target_loudness_lufs=float(loudness),
        frame_count=frame_count,
    )


def _require_tenant_scope(request: Request, tenant_id: str) -> None:
    """Reject a cross-tenant request *after* authentication and validation."""
    claimed = request.headers.get("x-nexus-tenant")
    if claimed is not None and claimed != tenant_id:
        raise HTTPException(status_code=403, detail="tenant_mismatch")


@router.get("/status", dependencies=[Depends(require_studio_caller)])
async def federation_status() -> dict[str, object]:
    """Run the federation self-check and report the sealed verdict."""
    from nexus_ai_agent.creative.federation.self_check import run_federation_self_check

    report = run_federation_self_check()
    return {"pipeline": SUPPORTED_PIPELINES[0], **report.to_jcs_dict()}


@router.post("/execute-golden-pipeline", dependencies=[Depends(require_studio_caller)])
async def execute_golden_pipeline(
    request: Request, payload: Mapping[str, object] = Body(default_factory=dict)
) -> dict[str, object]:
    """Execute ``NAGAR-GOLDEN-MEDIA-PIPELINE-V1`` on a throwaway workspace."""
    from nexus_ai_agent.connect.key_provider import KeyProvider
    from nexus_ai_agent.creative.federation.contracts import jsonable_value
    from nexus_ai_agent.creative.federation.golden_pipelines import (
        GoldenPipelineError,
        mint_approval_token,
        run_golden_media_pipeline_v1,
    )
    from nexus_ai_agent.creative.federation.self_check import (
        SELF_CHECK_KEY_ID,
        self_check_keyring,
    )

    body = _parse_body(payload)
    _require_tenant_scope(request, body.tenant_id)
    workspace = Path(tempfile.mkdtemp(prefix="nef-studio-golden-"))
    keyring: KeyProvider = self_check_keyring()
    try:
        result = run_golden_media_pipeline_v1(
            workspace_root=workspace,
            keyring=keyring,
            project_id=body.project_id,
            tenant_id=body.tenant_id,
            base_revision_id=body.base_revision_id,
            target_loudness_lufs=body.target_loudness_lufs,
            frame_count=body.frame_count,
            approver=lambda dag: mint_approval_token(
                keyring,
                project_id=body.project_id,
                base_revision_id=body.base_revision_id,
                dag_digest=dag.dag_digest,
            ),
        )
    except GoldenPipelineError as error:
        log_api_failure("GOLDEN_PIPELINE_FAILED", error)
        raise HTTPException(
            status_code=409, detail=safe_detail("GOLDEN_PIPELINE_FAILED")
        ) from error
    except (ValueError, OSError) as error:
        # OSError here names a workspace path; the body must not.
        log_api_failure("INVALID_REQUEST", error)
        raise HTTPException(
            status_code=400, detail=safe_detail("INVALID_REQUEST")
        ) from error
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
    return {
        "pipeline": result.pipeline,
        "job_id": result.job_id,
        "dag_digest": result.dag_digest,
        "verdict": result.report.verdict.value,
        "passport_digest": result.bundle.passport.passport_digest,
        "artifact_digest": result.bundle.artifact_digest,
        "merkle_root": result.report.merkle_root,
        "node_digests": jsonable_value(result.node_digests),
        "telemetry": jsonable_value(result.telemetry),
        "signing_key_id": SELF_CHECK_KEY_ID,
    }


def install_federation_routes(app: FastAPI) -> None:
    """Mount the federation routes on an application."""
    app.include_router(router)


__all__ = [
    "SUPPORTED_PIPELINES",
    "GoldenPipelineRequestBody",
    "execute_golden_pipeline",
    "federation_status",
    "install_federation_routes",
    "router",
]
