"""Coverage: the validation branches of ``studio_federation`` ``_parse_body``.

The happy path posts a well-formed golden-pipeline body; every arm below is a
refusal that only fires on malformed input.  These tests drive the helpers
directly so the whole-file coverage reaches the floor.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import FastAPI, HTTPException

from nexus_ai_agent.api.studio_federation import (
    _identifier,
    _parse_body,
    _require_tenant_scope,
    execute_golden_pipeline,
    install_federation_routes,
)


# --------------------------------------------------------------------------- #
# _identifier
# --------------------------------------------------------------------------- #
def test_identifier_rejects_non_string() -> None:
    with pytest.raises(HTTPException) as exc:
        _identifier(12345, "project_id")
    assert exc.value.detail == "invalid_project_id"


def test_identifier_rejects_empty() -> None:
    with pytest.raises(HTTPException) as exc:
        _identifier("", "project_id")
    assert exc.value.detail == "invalid_project_id"


def test_identifier_rejects_too_long() -> None:
    with pytest.raises(HTTPException) as exc:
        _identifier("x" * 129, "project_id")
    assert exc.value.detail == "invalid_project_id"


def test_identifier_accepts_a_valid_value() -> None:
    assert _identifier("proj-a", "project_id") == "proj-a"


# --------------------------------------------------------------------------- #
# _parse_body
# --------------------------------------------------------------------------- #
def test_parse_body_rejects_unsupported_pipeline() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_body({"pipeline": "not-a-pipeline"})
    assert exc.value.detail == "unsupported_pipeline"


def test_parse_body_rejects_non_string_pipeline() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_body({"pipeline": 123})
    assert exc.value.detail == "unsupported_pipeline"


def test_parse_body_rejects_invalid_project_id() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_body({"project_id": ""})
    assert exc.value.detail == "invalid_project_id"


def test_parse_body_rejects_invalid_tenant_id() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_body({"tenant_id": ""})
    assert exc.value.detail == "invalid_tenant_id"


def test_parse_body_rejects_invalid_revision_id() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_body({"base_revision_id": ""})
    assert exc.value.detail == "invalid_base_revision_id"


def test_parse_body_rejects_invalid_loudness_type() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_body({"target_loudness_lufs": "loud"})
    assert exc.value.detail == "invalid_target_loudness_lufs"


def test_parse_body_rejects_loudness_bool() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_body({"target_loudness_lufs": True})
    assert exc.value.detail == "invalid_target_loudness_lufs"


def test_parse_body_rejects_loudness_out_of_range() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_body({"target_loudness_lufs": -1.0})
    assert exc.value.detail == "target_loudness_out_of_range"
    with pytest.raises(HTTPException) as exc:
        _parse_body({"target_loudness_lufs": -50.0})
    assert exc.value.detail == "target_loudness_out_of_range"


def test_parse_body_rejects_invalid_frame_count() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_body({"frame_count": "six"})
    assert exc.value.detail == "invalid_frame_count"


def test_parse_body_rejects_frame_count_bool() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_body({"frame_count": True})
    assert exc.value.detail == "invalid_frame_count"


def test_parse_body_rejects_frame_count_out_of_range() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_body({"frame_count": 5})
    assert exc.value.detail == "frame_count_out_of_range"
    with pytest.raises(HTTPException) as exc:
        _parse_body({"frame_count": 601})
    assert exc.value.detail == "frame_count_out_of_range"


def test_parse_body_accepts_defaults() -> None:
    body = _parse_body({})
    assert body.pipeline == "NAGAR-GOLDEN-MEDIA-PIPELINE-V1"
    assert body.project_id == "project-return-protocol"
    assert body.frame_count == 6


# --------------------------------------------------------------------------- #
# _require_tenant_scope
# --------------------------------------------------------------------------- #
def test_require_tenant_scope_rejects_mismatch() -> None:
    class _Request:
        headers = {"x-nexus-tenant": "other-tenant"}

    with pytest.raises(HTTPException) as exc:
        _require_tenant_scope(_Request(), "expected-tenant")  # type: ignore[arg-type]
    assert exc.value.status_code == 403
    assert exc.value.detail == "tenant_mismatch"


def test_require_tenant_scope_accepts_match_or_absent() -> None:
    class _ReqMatch:
        headers = {"x-nexus-tenant": "t1"}

    class _ReqAbsent:
        headers = {}

    _require_tenant_scope(_ReqMatch(), "t1")  # type: ignore[arg-type]
    _require_tenant_scope(_ReqAbsent(), "t1")  # type: ignore[arg-type]


# --------------------------------------------------------------------------- #
# execute_golden_pipeline error mapping + install_federation_routes
# --------------------------------------------------------------------------- #
class _FakeRequest:
    def __init__(self, tenant: str | None) -> None:
        self._headers = {"x-nexus-tenant": tenant} if tenant is not None else {}

    def headers_get(self, key: str) -> str | None:
        return self._headers.get(key)

    @property
    def headers(self):  # type: ignore[override]
        return self._headers


def _run(coro):
    return asyncio.run(coro)


def test_install_federation_routes_mounts_the_router() -> None:
    app = FastAPI()
    before = len(app.routes)
    install_federation_routes(app)
    # include_router mounts the federation router (wrapped in an included-router
    # object on this FastAPI/Starlette version), so the app gains its routes.
    assert len(app.routes) > before


def test_execute_golden_pipeline_maps_valueerror_to_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_valueerror(*args, **kwargs):
        raise ValueError("bad workspace path")

    monkeypatch.setattr(
        "nexus_ai_agent.creative.federation.golden_pipelines.run_golden_media_pipeline_v1",
        _raise_valueerror,
    )
    request = _FakeRequest("tenant-nexus")
    with pytest.raises(HTTPException) as exc:
        _run(
            execute_golden_pipeline(
                request,
                {
                    "pipeline": "NAGAR-GOLDEN-MEDIA-PIPELINE-V1",
                    "project_id": "proj-a",
                    "tenant_id": "tenant-nexus",
                },
            )
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == {"code": "INVALID_REQUEST"}


def test_execute_golden_pipeline_maps_oserror_to_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_oserror(*args, **kwargs):
        raise OSError("workspace unwritable")

    monkeypatch.setattr(
        "nexus_ai_agent.creative.federation.golden_pipelines.run_golden_media_pipeline_v1",
        _raise_oserror,
    )
    request = _FakeRequest("tenant-nexus")
    with pytest.raises(HTTPException) as exc:
        _run(
            execute_golden_pipeline(
                request,
                {
                    "pipeline": "NAGAR-GOLDEN-MEDIA-PIPELINE-V1",
                    "project_id": "proj-a",
                    "tenant_id": "tenant-nexus",
                },
            )
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == {"code": "INVALID_REQUEST"}


def test_execute_golden_pipeline_maps_goldenpipelineerror_to_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from nexus_ai_agent.creative.federation.golden_pipelines import GoldenPipelineError

    def _raise_golden(*args, **kwargs):
        raise GoldenPipelineError("pipeline did not reach a verdict")

    monkeypatch.setattr(
        "nexus_ai_agent.creative.federation.golden_pipelines.run_golden_media_pipeline_v1",
        _raise_golden,
    )
    request = _FakeRequest("tenant-nexus")
    with pytest.raises(HTTPException) as exc:
        _run(
            execute_golden_pipeline(
                request,
                {
                    "pipeline": "NAGAR-GOLDEN-MEDIA-PIPELINE-V1",
                    "project_id": "proj-a",
                    "tenant_id": "tenant-nexus",
                },
            )
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == {"code": "GOLDEN_PIPELINE_FAILED"}
