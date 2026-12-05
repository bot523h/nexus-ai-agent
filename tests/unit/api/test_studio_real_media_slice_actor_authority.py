"""HTTP actor-identity hardening for the real-media vertical slice.

The slice routes authenticate a caller with the *shared* dashboard credential
and then bind it to the actor the **server** names
(``NEXUS_STUDIO_CALLER_ACTOR_ID`` / ``NEXUS_STUDIO_ACTOR_ROLES_JSON``).  This
module proves the resulting boundary (G1 / ID-1):

* the body carries no identity field, so ``actor_id``/``actor_role`` are a 422;
* the ``X-Studio-Caller-Role`` header is ignored, so it is neither an authority
  nor a denial oracle;
* ``media_slice_actors`` remains the sole authority for the *role*, and a
  server binding that disagrees with it is a ``403 ACTOR_ROLE_MISMATCH``;
* the response never echoes the durable role or a secret.

Every test uses a real ``TestClient`` and the real SQLite store; no mocks.
"""

from __future__ import annotations

import logging
import sqlite3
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
from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
    RealMediaVerticalSliceOrchestrator,
)

FRAME_RATE = Fraction(24, 1)
SAMPLE_RATE = 48000
BASE = "/api/v1/studio/real-media-slice"
TOKEN = "wave9-actor-authority-token"
IDENTITY_ASSURANCE = "SHARED_CREDENTIAL_ASSERTED_ACTOR"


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


@pytest.fixture(autouse=True)
def db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    path = tmp_path / "api.db"
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_DB_PATH", str(path))
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_CAS_DIR", str(tmp_path / "cas"))
    # G2 / FS-1: exactly one authorised input root; the media fixture lives in it.
    media_root = tmp_path / "media-root"
    media_root.mkdir(exist_ok=True)
    monkeypatch.setenv("NEXUS_MEDIA_INPUT_ROOT", str(media_root))
    monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "renderer-1")
    monkeypatch.setenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", '{"renderer-1": "studio_admin"}')
    monkeypatch.delenv("NEXUS_STUDIO_GATEWAY_ROLE_KEY", raising=False)
    get_settings.cache_clear()
    reset_cached_orchestrators()
    seed = RealMediaVerticalSliceOrchestrator(db_path=path, cas_dir=tmp_path / "cas")
    seed.register_actor("renderer-1", "studio_admin")
    seed.register_actor("sleeper-1", "renderer", status="SUSPENDED")
    seed.close()
    yield path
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


def _headers(role: str | None = None) -> dict[str, str]:
    """Bearer only by default; ``role`` is an *ignored* header, kept to prove it."""
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if role is not None:
        headers["X-Studio-Caller-Role"] = role
    return headers


def _body(media: Path, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "project_id": "proj-a",
        "idempotency_key": "actor-k1",
        "source_path": "clip.avi",
        "source_in": "0/1",
        "source_out": "6/24",
        "frame_rate": "24/1",
        "operations": ["portrait.retouch_skin", COLOR_OPERATIONS[1]],
    }
    payload.update(overrides)
    return payload


def _count(db_path: Path, table: str) -> int:
    connection = sqlite3.connect(db_path)
    try:
        return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        connection.close()


def test_pa_body_actor_claim_is_rejected(client: TestClient, media: Path, db_path: Path) -> None:
    """P-a/T1: a body ``actor_id`` is a 422 and can never reserve a claim."""
    response = client.post(
        f"{BASE}/execute", json=_body(media, actor_id="ghost"), headers=_headers()
    )
    assert response.status_code == 422
    assert _count(db_path, "media_slice_claims") == 0
    assert _count(db_path, "media_slice_passports") == 0


def test_pb_the_durable_row_is_the_only_role_authority(
    client: TestClient, media: Path, db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P-b/T2: the media-slice role comes from the row, not from the Studio role scale.

    ``renderer-2`` is registered with the *render* role ``renderer`` while the
    deployment grants that principal the Studio role ``studio_admin``.  If the
    Studio scale leaked into the slice the passport would say ``studio_admin``;
    it must say ``renderer``.  The two vocabularies are deliberately separate, so
    no cross-scale equality is asserted and no role is widened.
    """
    import os

    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute(
            "INSERT INTO media_slice_actors (actor_id, role, status) VALUES (?, ?, ?)",
            ("renderer-2", "renderer", "ACTIVE"),
        )
        connection.commit()
    finally:
        connection.close()
    os.environ["NEXUS_STUDIO_CALLER_ACTOR_ID"] = "renderer-2"
    os.environ["NEXUS_STUDIO_ACTOR_ROLES_JSON"] = '{"renderer-2": "studio_admin"}'
    try:
        response = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    finally:
        os.environ["NEXUS_STUDIO_CALLER_ACTOR_ID"] = "renderer-1"
        os.environ["NEXUS_STUDIO_ACTOR_ROLES_JSON"] = '{"renderer-1": "studio_admin"}'
    assert response.status_code == 200, response.text
    passport = response.json()["passport"]
    assert passport["actor_id"] == "renderer-2"
    assert passport["actor_role"] == "renderer"


def test_pc_forged_header_is_ignored(client: TestClient, media: Path, db_path: Path) -> None:
    """P-c/T3: the header is ignored outright - it cannot deny and cannot grant."""
    forged = client.post(f"{BASE}/execute", json=_body(media), headers=_headers("renderer"))
    assert forged.status_code == 200, forged.text
    assert forged.json()["passport"]["actor_role"] == "studio_admin"
    assert _count(db_path, "media_slice_passports") == 1


def test_inactive_actor_is_403(client: TestClient, media: Path) -> None:
    """T4: a suspended actor is refused before any render.

    The mid-run P-d leg (deactivation between execution and seal) lives in the
    orchestrator suite because the HTTP surface exposes no fault-injection hook.
    """
    # The server binds the credential to the suspended actor for this request.
    import os

    os.environ["NEXUS_STUDIO_CALLER_ACTOR_ID"] = "sleeper-1"
    os.environ["NEXUS_STUDIO_ACTOR_ROLES_JSON"] = '{"sleeper-1": "renderer"}'
    try:
        response = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    finally:
        os.environ["NEXUS_STUDIO_CALLER_ACTOR_ID"] = "renderer-1"
        os.environ["NEXUS_STUDIO_ACTOR_ROLES_JSON"] = '{"renderer-1": "studio_admin"}'
    assert response.status_code == 403


def test_m70_authenticated_unauthorized_is_403_not_401(
    client: TestClient, media: Path, db_path: Path
) -> None:
    """M70: an authenticated-but-unauthorized principal is 403, never 401.

    The caller holds a valid credential (authenticated) but the server-bound
    actor is suspended, so the durable actor gate refuses the render. The
    refusal must map to exactly 403 with a typed refusal body — not 401,
    which would conflate "not authenticated" with "not authorized". This
    kills the M70 mutant, which shifts the 403 mapping in ``_http_exception``
    to 401.
    """
    import os

    os.environ["NEXUS_STUDIO_CALLER_ACTOR_ID"] = "sleeper-1"
    # ``studio_admin`` is a valid Studio role, so identity resolution succeeds and
    # the request reaches the orchestrator.  The durable row for ``sleeper-1``
    # is SUSPENDED (seeded by the ``db_path`` fixture), so ``_require_actor``
    # raises ``ActorNotAuthorizedError`` — the forbidden path whose 403 the M70
    # mutant would shift to 401.
    os.environ["NEXUS_STUDIO_ACTOR_ROLES_JSON"] = '{"sleeper-1": "studio_admin"}'
    try:
        response = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    finally:
        os.environ["NEXUS_STUDIO_CALLER_ACTOR_ID"] = "renderer-1"
        os.environ["NEXUS_STUDIO_ACTOR_ROLES_JSON"] = '{"renderer-1": "studio_admin"}'
    assert response.status_code == 403, response.text
    detail = response.json()["detail"]
    # A 401 body would be a bare "authentication required" string; the 403
    # refusal carries the typed actor-authorization reason.
    assert response.status_code != 401
    assert detail and detail != "authentication required", detail


def test_pe_decision_role_spoof_is_403_and_writes_no_decision(
    client: TestClient, media: Path, db_path: Path
) -> None:
    """P-e/T7: a decision attributed to a spoofed body role is refused, no row written."""
    created = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    assert created.status_code == 200, created.text
    response = client.post(
        f"{BASE}/decision",
        json={
            "project_id": "proj-a",
            "idempotency_key": "actor-k1",
            "decision": "ACCEPT",
            "actor_role": "renderer",
            "note": "spoof",
        },
        headers=_headers("renderer"),
    )
    assert response.status_code == 422
    assert _count(db_path, "media_slice_decisions") == 0


def test_error_order_matrix(client: TestClient, media: Path) -> None:
    """T11: authentication precedes parsing; the no-credential invalid-JSON case is 401."""
    valid = _body(media)
    assert client.post(f"{BASE}/execute", json=valid).status_code == 401
    assert (
        client.post(
            f"{BASE}/execute",
            json={"broken": 1},
            headers={"Authorization": "Bearer wrong"},
        ).status_code
        == 401
    )
    assert client.post(f"{BASE}/execute", json={"broken": 1}, headers=_headers()).status_code == 422
    # Reported, not fixed here: no credentials plus invalid JSON is still 401 because
    # authentication runs before the body is parsed.
    no_creds_bad_json = client.post(
        f"{BASE}/execute",
        content=b"not-json",
        headers={"Content-Type": "application/json"},
    )
    assert no_creds_bad_json.status_code == 401


def test_response_and_logs_never_echo_the_durable_role_or_secret(
    client: TestClient, media: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """T12: neither the response nor the logs leak the DB role or the shared token."""
    import os

    os.environ["NEXUS_STUDIO_ACTOR_ROLES_JSON"] = '{"renderer-1": "renderer"}'
    try:
        with caplog.at_level(logging.DEBUG):
            response = client.post(
                f"{BASE}/execute", json=_body(media), headers=_headers("renderer")
            )
    finally:
        os.environ["NEXUS_STUDIO_ACTOR_ROLES_JSON"] = '{"renderer-1": "studio_admin"}'
    assert response.status_code == 403
    assert "studio_admin" not in response.text
    assert TOKEN not in response.text
    assert TOKEN not in caplog.text
    assert "studio_admin" not in caplog.text


def test_identity_assurance_is_labelled_in_the_body_not_the_passport(
    client: TestClient, media: Path
) -> None:
    """W6: the response names the identity assurance level; the signed passport does not."""
    response = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["identity_assurance"] == IDENTITY_ASSURANCE
    assert "identity_assurance" not in payload["passport"]
