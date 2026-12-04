"""HTTP actor-identity hardening for the real-media vertical slice.

The slice routes authenticate a caller with the *shared* dashboard credential,
then trust the ``actor_id``/``actor_role`` the caller asserts.  This module proves
that the asserted role is only a *claim*: ``media_slice_actors`` is the sole
authority, the ``X-Studio-Caller-Role`` header is never an authority, and the
response never echoes the durable role or a secret.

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
    path = tmp_path / "clip.avi"
    encode_media_container(
        path,
        synthetic_frames(),
        frame_rate=FRAME_RATE,
        audio_pcm=synthetic_audio(),
        audio_sample_rate=48000,
    )
    return path


def _headers(role: str | None = "studio_admin") -> dict[str, str]:
    headers = {"Authorization": f"Bearer {TOKEN}"}
    if role is not None:
        headers["X-Studio-Caller-Role"] = role
    return headers


def _body(media: Path, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "project_id": "proj-a",
        "idempotency_key": "actor-k1",
        "source_path": str(media),
        "source_in": "0/1",
        "source_out": "6/24",
        "frame_rate": "24/1",
        "operations": ["portrait.retouch_skin", COLOR_OPERATIONS[1]],
        "actor_id": "renderer-1",
        "actor_role": "studio_admin",
    }
    payload.update(overrides)
    return payload


def _count(db_path: Path, table: str) -> int:
    connection = sqlite3.connect(db_path)
    try:
        return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        connection.close()


def test_pa_unknown_actor_is_403(client: TestClient, media: Path, db_path: Path) -> None:
    """P-a/T1: an unknown actor_id can never reserve a claim or seal a passport."""
    response = client.post(
        f"{BASE}/execute", json=_body(media, actor_id="ghost"), headers=_headers()
    )
    assert response.status_code == 403
    assert _count(db_path, "media_slice_claims") == 0
    assert _count(db_path, "media_slice_passports") == 0


def test_pb_body_role_escalation_is_403_actor_role_mismatch(
    client: TestClient, media: Path, db_path: Path
) -> None:
    """P-b/T2: DB role X, body and header role Y -> 403 ACTOR_ROLE_MISMATCH, no rows."""
    response = client.post(
        f"{BASE}/execute",
        json=_body(media, actor_role="renderer"),
        headers=_headers("renderer"),
    )
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "ACTOR_ROLE_MISMATCH"
    assert _count(db_path, "media_slice_claims") == 0
    assert _count(db_path, "media_slice_passports") == 0


def test_pc_forged_header_is_403_but_absent_header_is_accepted(
    client: TestClient, media: Path, db_path: Path
) -> None:
    """P-c/T3: the header is a consistency check, never an authority."""
    forged = client.post(f"{BASE}/execute", json=_body(media), headers=_headers("renderer"))
    assert forged.status_code == 403
    assert _count(db_path, "media_slice_passports") == 0
    # A header that matches the DB role must not rescue a body that does not: the
    # header can never be the source of the effective role.
    body_below_header = client.post(
        f"{BASE}/execute",
        json=_body(media, idempotency_key="actor-k2", actor_role="renderer"),
        headers=_headers("studio_admin"),
    )
    assert body_below_header.status_code == 403
    accepted = client.post(f"{BASE}/execute", json=_body(media), headers=_headers(None))
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["replayed"] is False


def test_inactive_actor_is_403(client: TestClient, media: Path) -> None:
    """T4: a suspended actor is refused before any render.

    The mid-run P-d leg (deactivation between execution and seal) lives in the
    orchestrator suite because the HTTP surface exposes no fault-injection hook.
    """
    response = client.post(
        f"{BASE}/execute",
        json=_body(media, actor_id="sleeper-1", actor_role="renderer"),
        headers=_headers("renderer"),
    )
    assert response.status_code == 403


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
            "actor_id": "renderer-1",
            "actor_role": "renderer",
            "note": "spoof",
        },
        headers=_headers("renderer"),
    )
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "ACTOR_ROLE_MISMATCH"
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
    with caplog.at_level(logging.DEBUG):
        response = client.post(
            f"{BASE}/execute",
            json=_body(media, actor_role="renderer"),
            headers=_headers("renderer"),
        )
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
