"""FS-1 at the HTTP surface: one authorized root, one refusal body, no oracle.

Before this round the slice accepted any ``source_path``.  These tests run the
real app against real files: the rejection body must be byte-identical for every
kind of refusal, the deployment's input root must be required (fail closed), and
the passport must record the caller's path *relative to the root* — never the
absolute server path of the staged copy that was actually decoded.
"""

from __future__ import annotations

import json
import os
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

BASE = "/api/v1/studio/real-media-slice"
TOKEN = "wave9-source-root-token"
FRAME_RATE = Fraction(24, 1)
SAMPLE_RATE = 48000


def _frames() -> np.ndarray:
    rng = np.random.default_rng(20261205)
    ys = np.linspace(0.0, 1.0, 32)[:, None]
    base = np.stack([0.3 + 0.1 * (1 - ys), 0.5 + 0.1 * (1 - ys), 0.85 + 0.1 * (1 - ys)], -1)
    base = np.repeat(base, 48, axis=1) + 0.03 * rng.standard_normal((32, 48, 3))
    frames = np.zeros((6, 32, 48, 3), dtype=np.uint8)
    for index in range(6):
        frames[index] = np.clip(base * 255.0 + 5.0 * index, 0, 255).astype(np.uint8)
    return frames


def _audio() -> np.ndarray:
    time = np.arange(int(SAMPLE_RATE * 0.5)) / SAMPLE_RATE
    return np.stack([0.2 * np.sin(2 * np.pi * 440 * time), 0.2 * np.cos(2 * np.pi * 660 * time)], 1)


@pytest.fixture(autouse=True)
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    media_root = tmp_path / "media-root"
    (media_root / "clips").mkdir(parents=True)
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "renderer-1")
    monkeypatch.setenv("NEXUS_MEDIA_INPUT_ROOT", str(media_root))
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_STAGE_DIR", str(tmp_path / "stage"))
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_CAS_DIR", str(tmp_path / "cas"))
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    get_settings.cache_clear()
    reset_cached_orchestrators()
    seed = RealMediaVerticalSliceOrchestrator(db_path=tmp_path / "api.db", cas_dir=tmp_path / "cas")
    seed.register_actor("renderer-1", "studio_admin")
    seed.close()
    yield media_root
    reset_cached_orchestrators()
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def media(root: Path) -> Path:
    path = root / "clips" / "clip.avi"
    encode_media_container(
        path,
        _frames(),
        frame_rate=FRAME_RATE,
        audio_pcm=_audio(),
        audio_sample_rate=48000,
    )
    return path


def _headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def _body(source_path: str, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "project_id": "proj-a",
        "idempotency_key": "src-k1",
        "source_path": source_path,
        "source_in": "0/1",
        "source_out": "6/24",
        "frame_rate": "24/1",
        "operations": ["portrait.retouch_skin", COLOR_OPERATIONS[1]],
    }
    payload.update(overrides)
    return payload


def _submit(client: TestClient, source_path: str, **overrides: object) -> object:
    return client.post(f"{BASE}/execute", json=_body(source_path, **overrides), headers=_headers())


def test_unset_input_root_is_503_and_checked_before_the_body(
    client: TestClient, media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_cached_orchestrators()
    monkeypatch.delenv("NEXUS_MEDIA_INPUT_ROOT", raising=False)
    response = client.post(
        f"{BASE}/execute",
        content=b"{not-json",
        headers={**_headers(), "Content-Type": "application/json"},
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "MEDIA_INPUT_ROOT_NOT_CONFIGURED"


def test_input_root_that_is_not_a_directory_is_503(
    client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_cached_orchestrators()
    missing = tmp_path / "no-such-dir"
    monkeypatch.setenv("NEXUS_MEDIA_INPUT_ROOT", str(missing))
    response = client.post(f"{BASE}/execute", json=_body("clip.avi"), headers=_headers())
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "MEDIA_INPUT_ROOT_NOT_CONFIGURED"


def test_every_refusal_returns_the_same_body_and_no_oracle(
    client: TestClient, root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"secret")
    (root / "escape.bin").symlink_to(outside)
    (root / "a-directory").mkdir()
    (root / "empty.bin").write_bytes(b"")
    cases = [
        str(outside),
        "../outside.bin",
        "escape.bin",
        "a-directory",
        "empty.bin",
        "missing.bin",
        "/etc/hostname",
    ]
    bodies: set[str] = set()
    for index, source in enumerate(cases):
        response = _submit(client, source, idempotency_key=f"src-refuse-{index}")
        assert response.status_code == 422, (source, response.text)
        bodies.add(json.dumps(response.json(), sort_keys=True))
        for leak in (source, str(root), str(tmp_path), "Errno", "Traceback", "/etc/"):
            assert leak not in response.text, (source, leak)
    assert len(bodies) == 1, bodies
    unified = json.loads(next(iter(bodies)))
    assert unified["detail"]["code"] == "SOURCE_REJECTED"


def test_a_non_media_file_inside_the_root_never_echoes_its_path(
    client: TestClient, root: Path
) -> None:
    """A refusal downstream of staging still must not echo a filesystem path.

    ``TOO_LARGE`` is proved at the unit level in
    ``tests/unit/creative/real_media_vertical_slice/test_media_source_staging.py``
    because exercising the shipped 256 MiB budget over HTTP would mean writing a
    quarter-gigabyte fixture; the *public* body for a rejected source is proved
    here for every other rejection class.
    """
    junk = root / "junk.bin"
    junk.write_bytes(b"z" * 2048)
    response = _submit(client, "junk.bin")
    assert response.status_code in {400, 422}
    assert str(root) not in response.text
    assert "junk.bin" not in response.text


def test_passport_records_the_relative_path_never_the_staged_absolute_one(
    client: TestClient, media: Path
) -> None:
    response = _submit(client, "clips/clip.avi")
    assert response.status_code == 200, response.text
    payload = response.json()
    passport = payload["passport"]
    assert passport["source_ref"] == os.path.join("clips", "clip.avi")
    assert payload["source_ref"] == passport["source_ref"]
    assert str(media.parent) not in response.text
    assert "nx-media-stage-" not in response.text


def test_staging_directory_is_removed_after_the_request(
    client: TestClient, media: Path, tmp_path: Path
) -> None:
    assert _submit(client, "clips/clip.avi").status_code == 200
    leftovers = list((tmp_path / "stage").glob("nx-media-stage-*"))
    assert leftovers == []


def test_absolute_path_inside_the_root_is_accepted_and_recorded_relatively(
    client: TestClient, media: Path
) -> None:
    """Containment, not spelling, is the rule: an absolute in-root path is fine."""
    response = _submit(client, str(media))
    assert response.status_code == 200, response.text
    assert not os.path.isabs(response.json()["passport"]["source_ref"])
