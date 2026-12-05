"""HTTP surface: 401 -> 503 -> 422 -> 403 ordering and the real execution endpoints.

The actor is a server binding (``NEXUS_STUDIO_CALLER_ACTOR_ID``), so no request
below carries an identity field; ``actor_id`` in a body is a 422 (G1 / ID-1).
"""

from __future__ import annotations

from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from nexus_ai_agent.api.app import app
from nexus_ai_agent.api.studio_real_media_slice_api import reset_cached_orchestrators
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.creative.real_media_vertical_slice.media_container_io import (
    encode_media_container,
)
from nexus_ai_agent.creative.real_media_vertical_slice.portrait_scene_omega_executor import (
    COLOR_OPERATIONS,
)

FRAME_RATE = Fraction(24, 1)
SAMPLE_RATE = 48000


def synthetic_frames() -> np.ndarray:
    rng = np.random.default_rng(20261201)
    ys = np.linspace(0.0, 1.0, 40)[:, None]
    sky = np.stack([0.3 + 0.1 * (1 - ys), 0.5 + 0.1 * (1 - ys), 0.85 + 0.1 * (1 - ys)], -1)
    ground = np.stack([0.45 + 0.1 * ys, 0.35 + 0.1 * ys, 0.2 + 0.1 * ys], -1)
    base = np.where(np.arange(40)[:, None, None] < 18, sky, ground)
    base = base + 0.04 * rng.standard_normal((40, 56, 3))
    frames = np.zeros((6, 40, 56, 3), dtype=np.uint8)
    for index in range(6):
        frames[index] = np.clip(base * 255.0 + 6.0 * index, 0, 255).astype(np.uint8)
    return frames


def synthetic_audio() -> np.ndarray:
    time = np.arange(int(SAMPLE_RATE * 0.6)) / SAMPLE_RATE
    return np.stack(
        [0.25 * np.sin(2 * np.pi * 440 * time), 0.2 * np.cos(2 * np.pi * 660 * time)], axis=1
    )


BASE = "/api/v1/studio/real-media-slice"
TOKEN = "wave9-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def _api_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_CAS_DIR", str(tmp_path / "cas"))
    # G1 / ID-1: the actor and role are a SERVER binding, never a body field.
    # G2 / FS-1: exactly one authorised input root; the media fixture lives in it.
    media_root = tmp_path / "media-root"
    media_root.mkdir(exist_ok=True)
    monkeypatch.setenv("NEXUS_MEDIA_INPUT_ROOT", str(media_root))
    monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "renderer-1")
    monkeypatch.setenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", '{"renderer-1": "studio_admin"}')
    monkeypatch.delenv("NEXUS_STUDIO_GATEWAY_ROLE_KEY", raising=False)
    get_settings.cache_clear()
    reset_cached_orchestrators()
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        RealMediaVerticalSliceOrchestrator,
    )

    seed = RealMediaVerticalSliceOrchestrator(db_path=tmp_path / "api.db", cas_dir=tmp_path / "cas")
    seed.register_actor("renderer-1", "studio_admin")
    seed.register_actor("sleeper-1", "renderer", status="SUSPENDED")
    seed.close()
    yield
    reset_cached_orchestrators()
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def media(tmp_path: Path) -> Path:
    root = tmp_path / "media-root"
    root.mkdir(parents=True, exist_ok=True)
    path = root / "clip.avi"
    encode_media_container(
        path,
        synthetic_frames(),
        frame_rate=FRAME_RATE,
        audio_pcm=synthetic_audio(),
        audio_sample_rate=48000,
    )
    return path


def _body(media: Path, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "project_id": "proj-a",
        "idempotency_key": "api-k1",
        "source_path": "clip.avi",
        "source_in": "0/1",
        "source_out": "6/24",
        "frame_rate": "24/1",
        "operations": ["portrait.retouch_skin", COLOR_OPERATIONS[1]],
    }
    payload.update(overrides)
    return payload


def test_auth_is_checked_before_validation(client: TestClient) -> None:
    response = client.post(f"{BASE}/execute", json={"nonsense": True})
    assert response.status_code == 401
    assert client.get(f"{BASE}/operations").status_code == 401


def test_invalid_body_is_422_with_auth(client: TestClient) -> None:
    assert client.post(f"{BASE}/execute", json={"nonsense": True}, headers=AUTH).status_code == 422
    assert (
        client.post(
            f"{BASE}/execute",
            content=b"not-json",
            headers={**AUTH, "Content-Type": "application/json"},
        ).status_code
        == 422
    )
    assert client.post(f"{BASE}/execute", json=["a"], headers=AUTH).status_code == 422


def test_validation_precedes_authorization(client: TestClient) -> None:
    """A malformed body is 422 before the project/actor gate can answer 403."""
    headers = {**AUTH, "X-Studio-Caller-Role": "viewer"}
    response = client.post(f"{BASE}/execute", json={"broken": 1}, headers=headers)
    assert response.status_code == 422


def test_project_allowlist_is_403(client: TestClient, media: Path) -> None:
    response = client.post(f"{BASE}/execute", json=_body(media, project_id="other"), headers=AUTH)
    assert response.status_code == 403


def test_caller_role_header_is_ignored_not_an_oracle(client: TestClient, media: Path) -> None:
    """G1: the ``X-Studio-Caller-Role`` header neither elevates nor denies.

    The old test asserted a 403 for a disagreeing header, which still made the
    header an authority.  Now every variant - higher, lower, unknown - renders
    with the server-bound role.
    """
    for claimed in ("studio_admin", "renderer", "viewer", "root"):
        response = client.post(
            f"{BASE}/execute",
            json=_body(media, idempotency_key=f"hdr-{claimed}"),
            headers={**AUTH, "X-Studio-Caller-Role": claimed},
        )
        assert response.status_code == 200, (claimed, response.text)
        assert response.json()["passport"]["actor_role"] == "studio_admin"


def test_body_identity_claim_is_422_not_403(client: TestClient, media: Path) -> None:
    """G1: a body ``actor_id`` is a structural error (422), not a role refusal."""
    assert (
        client.post(
            f"{BASE}/execute", json=_body(media, actor_id="ghost"), headers=AUTH
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"{BASE}/execute", json=_body(media, actor_role="renderer"), headers=AUTH
        ).status_code
        == 422
    )


def test_unregistered_bound_principal_is_403(
    client: TestClient, media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """G1: a server-bound actor with no durable row is refused with 403."""
    monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "ghost")
    monkeypatch.setenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", '{"ghost": "studio_admin"}')
    response = client.post(f"{BASE}/execute", json=_body(media), headers=AUTH)
    assert response.status_code == 403


def test_bad_fraction_is_422(client: TestClient, media: Path) -> None:
    response = client.post(f"{BASE}/execute", json=_body(media, frame_rate="24.5"), headers=AUTH)
    assert response.status_code == 422


def test_operations_endpoint_lists_the_catalogue(client: TestClient) -> None:
    response = client.get(f"{BASE}/operations", headers=AUTH)
    assert response.status_code == 200
    payload = response.json()
    assert payload["counts"] == {"portrait": 10, "scene": 10, "audio": 3, "color": 3}
    assert len(payload["operations"]) == 26


def test_execute_seals_and_replays(client: TestClient, media: Path) -> None:
    first = client.post(f"{BASE}/execute", json=_body(media), headers=AUTH)
    assert first.status_code == 200, first.text
    payload = first.json()
    assert payload["replayed"] is False
    assert payload["frame_count"] == 6
    assert len(payload["cas_sha256"]) == 64
    assert payload["passport"]["schema"] == "nexus.media_slice.passport.v1"
    assert payload["passport"]["sequence"] == 1
    quality = payload["quality"]
    assert quality["bit_exact"] is True
    assert quality["psnr_db"] is None
    second = client.post(f"{BASE}/execute", json=_body(media), headers=AUTH)
    assert second.status_code == 200
    assert second.json()["replayed"] is True
    conflict = client.post(
        f"{BASE}/execute", json=_body(media, operations=[COLOR_OPERATIONS[0]]), headers=AUTH
    )
    assert conflict.status_code == 409


def test_verify_endpoint_detects_tamper(client: TestClient, media: Path) -> None:
    created = client.post(f"{BASE}/execute", json=_body(media), headers=AUTH).json()
    verified = client.post(
        f"{BASE}/verify-passport",
        json={"project_id": "proj-a", "idempotency_key": "api-k1"},
        headers=AUTH,
    )
    assert verified.status_code == 200
    assert verified.json()["valid"] is True
    cas_path = Path(created["passport"]["cas_path"])
    payload = bytearray(cas_path.read_bytes())
    payload[0] ^= 0xFF
    cas_path.write_bytes(bytes(payload))
    tampered = client.post(
        f"{BASE}/verify-passport",
        json={"project_id": "proj-a", "idempotency_key": "api-k1"},
        headers=AUTH,
    )
    assert tampered.status_code == 200
    assert tampered.json()["valid"] is False
    assert tampered.json()["reason"] == "CAS_ARTIFACT_CORRUPTED"
    missing = client.post(
        f"{BASE}/verify-passport",
        json={"project_id": "proj-a", "idempotency_key": "missing"},
        headers=AUTH,
    )
    assert missing.json()["reason"] == "PASSPORT_NOT_FOUND"


def test_decision_endpoint_accepts_and_rejects(client: TestClient, media: Path) -> None:
    client.post(f"{BASE}/execute", json=_body(media), headers=AUTH)
    decided = client.post(
        f"{BASE}/decision",
        json={
            "project_id": "proj-a",
            "idempotency_key": "api-k1",
            "decision": "ACCEPT",
            "note": "ok",
        },
        headers=AUTH,
    )
    assert decided.status_code == 200
    assert decided.json()["decision"] == "ACCEPT"
    invalid = client.post(
        f"{BASE}/decision",
        json={
            "project_id": "proj-a",
            "idempotency_key": "api-k1",
            "decision": "MAYBE",
        },
        headers=AUTH,
    )
    assert invalid.status_code == 409
    no_passport = client.post(
        f"{BASE}/decision",
        json={
            "project_id": "proj-a",
            "idempotency_key": "nope",
            "decision": "REJECT",
        },
        headers=AUTH,
    )
    assert no_passport.status_code == 409


def test_out_of_range_media_is_400(client: TestClient, media: Path) -> None:
    response = client.post(f"{BASE}/execute", json=_body(media, source_out="10/1"), headers=AUTH)
    assert response.status_code == 400


def test_unconfigured_storage_is_503(
    client: TestClient, media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_cached_orchestrators()
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_DB_PATH", raising=False)
    response = client.post(f"{BASE}/execute", json=_body(media), headers=AUTH)
    assert response.status_code == 503


def test_error_mapping_covers_every_typed_failure() -> None:
    from nexus_ai_agent.api import studio_real_media_slice_api as api_mod
    from nexus_ai_agent.creative.real_media_vertical_slice import media_container_io as io
    from nexus_ai_agent.creative.real_media_vertical_slice import (
        vertical_slice_orchestrator as orch,
    )

    cases = [
        (orch.ProjectNotAllowedError("p"), 403),
        (orch.ActorNotAuthorizedError("a"), 403),
        (orch.IdempotencyConflictError("k"), 409),
        (orch.SliceStateError("s"), 409),
        (orch.SliceRevisionDecisionError("d"), 409),
        (orch.SliceRequestValidationError("v"), 422),
        (io.MediaResourceLimitExceededError("l"), 400),
        (io.MediaSliceConfigurationError("c"), 503),
        (io.MediaSliceError("m"), 400),
        (RuntimeError("boom"), 500),
    ]
    for exc, status in cases:
        assert api_mod._http_exception(exc).status_code == status


def test_decision_internal_failure_is_500(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        RealMediaVerticalSliceOrchestrator,
    )

    def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("engine exploded")

    monkeypatch.setattr(RealMediaVerticalSliceOrchestrator, "accept_or_reject_revision", _boom)
    response = client.post(
        f"{BASE}/decision",
        json={
            "project_id": "proj-a",
            "idempotency_key": "missing",
            "decision": "ACCEPT",
        },
        headers=AUTH,
    )
    assert response.status_code == 500


def test_decision_reraises_http_exceptions_untouched(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException

    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        RealMediaVerticalSliceOrchestrator,
    )

    def _teapot(*args: object, **kwargs: object) -> None:
        raise HTTPException(status_code=418, detail="teapot")

    monkeypatch.setattr(RealMediaVerticalSliceOrchestrator, "accept_or_reject_revision", _teapot)
    response = client.post(
        f"{BASE}/decision",
        json={
            "project_id": "proj-a",
            "idempotency_key": "missing",
            "decision": "ACCEPT",
        },
        headers=AUTH,
    )
    assert response.status_code == 418


# --------------------------------------------------------------------------- #
# Coverage: every typed staging refusal maps to its own fixed code, and the
# ActorRoleMismatchError branch of _http_exception is exercised (these branches
# were uncovered because the happy path never raises them).
# --------------------------------------------------------------------------- #
def test_staging_refusal_codes_map_to_their_fixed_http_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    from nexus_ai_agent.api import studio_real_media_slice_api as api_mod
    from nexus_ai_agent.creative.real_media_vertical_slice.media_source_staging import (
        MediaSourceRejectCode,
        MediaSourceRejectedError,
    )

    cases = [
        (MediaSourceRejectCode.TOO_LARGE, 400, "SOURCE_TOO_LARGE"),
        (MediaSourceRejectCode.CHANGED_DURING_READ, 409, "SOURCE_CHANGED_DURING_READ"),
        (MediaSourceRejectCode.ROOT_UNSET, 503, "MEDIA_INPUT_ROOT_NOT_CONFIGURED"),
        (MediaSourceRejectCode.REJECTED, 422, "SOURCE_REJECTED"),
    ]

    def _make_raise(reject_code: MediaSourceRejectCode) -> object:
        def _raise(_root: str, _path: str, **_kw: object) -> object:
            raise MediaSourceRejectedError(reject_code, "refused")

        return _raise

    for code, status, fixed in cases:
        monkeypatch.setattr(
            "nexus_ai_agent.creative.real_media_vertical_slice.media_source_staging.stage_media_source",
            _make_raise(code),
        )
        try:
            api_mod._stage_source("/some/root", "clip.mp4")
        except HTTPException as http_exc:
            assert http_exc.status_code == status, (code, http_exc.status_code)
            assert http_exc.detail["code"] == fixed, (code, http_exc.detail)
        else:  # pragma: no cover - the helper must raise for a refusal
            raise AssertionError(f"{code} did not raise HTTPException")


def test_actor_role_mismatch_maps_to_a_fixed_403() -> None:
    from nexus_ai_agent.api import studio_real_media_slice_api as api_mod
    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        ActorRoleMismatchError,
    )

    exc = api_mod._http_exception(ActorRoleMismatchError("role changed"))
    assert exc.status_code == 403
    assert exc.detail == {
        "code": "ACTOR_ROLE_MISMATCH",
        "message": "actor role does not match the durable record",
    }
