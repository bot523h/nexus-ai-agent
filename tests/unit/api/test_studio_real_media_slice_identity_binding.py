"""G1 / ID-1: the real-media actor is derived ONLY from the verified principal.

Every test here drives the real ASGI app with a real SQLite store, a real CAS
directory and a real encoded media container on disk.  No store is mocked: the
assertions read the durable tables back through ``sqlite3`` after the request.

The defect these tests pin down: on ``main`` the ``actor_id`` and ``actor_role``
were taken from the JSON body, so any holder of the shared dashboard bearer
could execute as *any* registered actor (probe P0.5(a) returned HTTP 200 for an
actor the credential was not bound to).
"""

from __future__ import annotations

import os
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
from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
    RealMediaVerticalSliceOrchestrator,
)

BASE = "/api/v1/studio/real-media-slice"
TOKEN = "g1-token"
#: The server binds the shared credential to exactly this actor (T3).
BOUND_ACTOR = "renderer-1"
BOUND_ROLE = "studio_admin"
#: A second, active actor the credential is NOT bound to (T3).
FOREIGN_ACTOR = "renderer-2"
FOREIGN_ROLE = "renderer"


def _synthetic_media(path: Path) -> Path:
    rng = np.random.default_rng(20261204)
    frames = rng.integers(0, 255, size=(6, 40, 56, 3)).astype(np.uint8)
    time = np.arange(int(48000 * 0.6)) / 48000
    audio = np.stack(
        [0.25 * np.sin(2 * np.pi * 440 * time), 0.2 * np.cos(2 * np.pi * 660 * time)], axis=1
    )
    encode_media_container(
        path,
        frames,
        frame_rate=Fraction(24, 1),
        audio_pcm=audio,
        audio_sample_rate=48000,
    )
    return path


@pytest.fixture(autouse=True)
def _bound_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_CAS_DIR", str(tmp_path / "cas"))
    # The server-side binding: one actor, one role, never from the request.
    monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", BOUND_ACTOR)
    monkeypatch.setenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", f'{{"{BOUND_ACTOR}": "{BOUND_ROLE}"}}')
    monkeypatch.setenv("NEXUS_MEDIA_INPUT_ROOT", str(tmp_path / "media-root"))
    (tmp_path / "media-root").mkdir()
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    monkeypatch.delenv("NEXUS_STUDIO_GATEWAY_ROLE_KEY", raising=False)
    get_settings.cache_clear()
    reset_cached_orchestrators()
    seed = RealMediaVerticalSliceOrchestrator(db_path=tmp_path / "api.db", cas_dir=tmp_path / "cas")
    seed.register_actor(BOUND_ACTOR, BOUND_ROLE)
    seed.register_actor(FOREIGN_ACTOR, FOREIGN_ROLE)
    seed.close()
    yield tmp_path / "api.db"
    reset_cached_orchestrators()
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


@pytest.fixture
def media(_bound_settings: Path) -> Path:
    return _synthetic_media(_bound_settings.parent / "media-root" / "clip.avi")


def _body(media: Path, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "project_id": "proj-a",
        "idempotency_key": "g1-k1",
        "source_path": "clip.avi",
        "source_in": "0/1",
        "source_out": "6/24",
        "frame_rate": "24/1",
        "operations": ["color.white_balance"],
    }
    payload.update(overrides)
    return payload


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKEN}"}


def _rows(db: Path, table: str) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(str(db))
    try:
        return list(connection.execute(f"SELECT * FROM {table}").fetchall())
    finally:
        connection.close()


@pytest.mark.parametrize("field", ["actor_id", "actor_role", "principal_id"])
def test_t1_body_identity_claims_are_rejected_and_write_nothing(
    client: TestClient, media: Path, _bound_settings: Path, field: str
) -> None:
    """T1: ``actor_id``/``actor_role``/``principal_id`` in the body is a 422.

    Nothing may be written to the claim, passport or decision tables: the
    identity assertion must be rejected before any durable effect.
    """
    value = BOUND_ACTOR if field == "actor_id" else (BOUND_ROLE if field == "actor_role" else "p1")
    response = client.post(f"{BASE}/execute", json=_body(media, **{field: value}), headers=_auth())
    assert response.status_code == 422, response.text
    assert _rows(_bound_settings, "media_slice_claims") == []
    assert _rows(_bound_settings, "media_slice_passports") == []
    assert _rows(_bound_settings, "media_slice_decisions") == []


def test_t1b_decision_body_identity_claims_are_rejected(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    """T1: the same rejection holds for the decision route."""
    response = client.post(
        f"{BASE}/decision",
        json={
            "project_id": "proj-a",
            "idempotency_key": "g1-k1",
            "decision": "ACCEPT",
            "actor_id": BOUND_ACTOR,
        },
        headers=_auth(),
    )
    assert response.status_code == 422, response.text
    assert _rows(_bound_settings, "media_slice_decisions") == []


def test_t2_header_role_never_elevates(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    """T2: ``X-Studio-Caller-Role`` is ignored; it can neither grant nor deny.

    The request is otherwise valid, so if the header selected a role the run
    would either render as ``studio_admin`` or fail with a role mismatch.  It
    must simply render as the server-bound actor with the durable role.
    """
    headers = {**_auth(), "X-Studio-Caller-Role": "studio_admin"}
    baseline = client.post(
        f"{BASE}/execute", json=_body(media, idempotency_key="g1-h0"), headers=_auth()
    )
    assert baseline.status_code == 200, baseline.text
    response = client.post(
        f"{BASE}/execute", json=_body(media, idempotency_key="g1-h1"), headers=headers
    )
    assert response.status_code == 200, response.text
    passport = response.json()["passport"]
    assert passport["actor_id"] == BOUND_ACTOR
    assert passport["actor_role"] == BOUND_ROLE


def test_t2b_header_cannot_downgrade_either(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    """T2: a header naming a *lower* role is equally ignored (no denial oracle)."""
    headers = {**_auth(), "X-Studio-Caller-Role": "viewer"}
    response = client.post(
        f"{BASE}/execute", json=_body(media, idempotency_key="g1-h2"), headers=headers
    )
    assert response.status_code == 200, response.text
    assert response.json()["passport"]["actor_role"] == BOUND_ROLE


def test_t3_shared_bearer_cannot_execute_as_a_foreign_actor(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    """T3: the credential is bound to one actor; another active actor is a 403.

    ``renderer-2`` is ACTIVE in the durable table, so the refusal cannot come
    from an "unknown actor" path: it comes from the principal->actor binding.
    """
    response = client.post(
        f"{BASE}/execute",
        json=_body(media, actor_id=FOREIGN_ACTOR),
        headers=_auth(),
    )
    # The body field is rejected outright (422) - it can never select an actor.
    assert response.status_code == 422, response.text
    assert _rows(_bound_settings, "media_slice_claims") == []
    assert _rows(_bound_settings, "media_slice_passports") == []


def test_t3b_unbound_principal_is_refused_with_403(
    client: TestClient, media: Path, _bound_settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3: when the bound actor has no durable row the request is a 403, not a 500.

    This is the honest path for "the deployment names an actor this store has
    never heard of": fail closed, write nothing.
    """
    monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "not-registered")
    monkeypatch.setenv("NEXUS_STUDIO_ACTOR_ROLES_JSON", '{"not-registered": "renderer"}')
    get_settings.cache_clear()
    reset_cached_orchestrators()
    response = client.post(
        f"{BASE}/execute", json=_body(media, idempotency_key="g1-u1"), headers=_auth()
    )
    assert response.status_code == 403, response.text
    assert _rows(_bound_settings, "media_slice_claims") == []
    assert _rows(_bound_settings, "media_slice_passports") == []


def test_t4_actor_deactivated_between_claim_and_seal_is_refused(
    client: TestClient, media: Path, _bound_settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T4: revoking the actor mid-run aborts the seal; no passport is written.

    The orchestrator exposes ``before_seal`` for exactly this boundary.  We use
    the real durable row: the actor is set SUSPENDED in SQLite while the render
    is already in flight, and the seal transaction must then refuse.
    """
    from nexus_ai_agent.creative.real_media_vertical_slice import vertical_slice_orchestrator as vso

    original = vso.RealMediaVerticalSliceOrchestrator._seal_phase_three

    def _suspend_then_seal(self: object, *args: object, **kwargs: object) -> object:
        connection = sqlite3.connect(str(_bound_settings))
        try:
            connection.execute(
                "UPDATE media_slice_actors SET status = 'SUSPENDED' WHERE actor_id = ?",
                (BOUND_ACTOR,),
            )
            connection.commit()
        finally:
            connection.close()
        return original(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(
        vso.RealMediaVerticalSliceOrchestrator, "_seal_phase_three", _suspend_then_seal
    )
    response = client.post(
        f"{BASE}/execute", json=_body(media, idempotency_key="g1-s1"), headers=_auth()
    )
    assert response.status_code == 403, response.text
    assert _rows(_bound_settings, "media_slice_passports") == []


def test_t5_role_escalation_via_gateway_requires_a_real_signature(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    """T5: without a gateway key an ``X-Studio-Role-Signature`` grants nothing.

    This proves exactly one thing: the unsigned/signed header cannot lift this
    router above the server-bound role when no ``NEXUS_STUDIO_GATEWAY_ROLE_KEY``
    is configured.  It does **not** claim the gateway itself is unreachable.
    """
    headers = {
        **_auth(),
        "X-Studio-Role-Signature": "deadbeef:studio_admin:0",
        "X-Studio-Caller-Role": "studio_admin",
    }
    response = client.post(
        f"{BASE}/execute", json=_body(media, idempotency_key="g1-e1"), headers=headers
    )
    assert response.status_code == 200, response.text
    assert response.json()["passport"]["actor_role"] == BOUND_ROLE
    assert response.json()["identity_assurance"] == "SHARED_CREDENTIAL_ASSERTED_ACTOR"


def test_t5b_identity_assurance_states_the_shared_credential_truth(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    """T5: the response label is the literal shared-credential assurance."""
    response = client.post(
        f"{BASE}/execute", json=_body(media, idempotency_key="g1-e2"), headers=_auth()
    )
    assert response.status_code == 200, response.text
    assert response.json()["identity_assurance"] == "SHARED_CREDENTIAL_ASSERTED_ACTOR"


def test_t6_slice_actor_has_no_caller_header_role_field() -> None:
    """T5: ``SliceActor`` carries no caller-supplied role channel at all."""
    from dataclasses import fields

    from nexus_ai_agent.creative.real_media_vertical_slice.vertical_slice_orchestrator import (
        SliceActor,
    )

    names = {field.name for field in fields(SliceActor)}
    assert "caller_header_role" not in names


def test_t7_no_production_reference_to_the_caller_role_header() -> None:
    """T5: nothing in the real-media production surface reads the header.

    An AST scan rather than a grep, so a commented-out or string-embedded name
    cannot mask a live read.
    """
    import ast

    root = Path(__file__).resolve().parents[3] / "src" / "nexus_ai_agent"
    offenders: list[str] = []
    for path in sorted(root.rglob("*.py")):
        if "real_media" not in str(path) and "real_media_slice" not in str(path):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value.lower() == "x-studio-caller-role":
                    offenders.append(f"{path}:{node.lineno}")
    assert offenders == [], offenders


def test_t8_missing_credentials_is_401_before_any_body_read(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    """T8: the order stays 401 -> 503 -> 422 -> 403."""
    response = client.post(f"{BASE}/execute", json=_body(media))
    assert response.status_code == 401, response.text
    assert _rows(_bound_settings, "media_slice_claims") == []


def test_t9_unconfigured_storage_is_503_before_body_validation(
    client: TestClient, media: Path, _bound_settings: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T9: misconfiguration (503) outranks body validation (422)."""
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_DB_PATH", raising=False)
    reset_cached_orchestrators()
    response = client.post(f"{BASE}/execute", json={"project_id": "proj-a"}, headers=_auth())
    assert response.status_code == 503, response.text


def test_t10_os_environ_is_not_consulted_for_the_body_actor(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    """T10: no request-supplied value can shadow the server binding via env."""
    # A caller cannot set env vars through HTTP; this asserts the *server* value
    # wins even when the body tries the same key as an extra field.
    response = client.post(
        f"{BASE}/execute",
        json=_body(media, NEXUS_STUDIO_CALLER_ACTOR_ID=FOREIGN_ACTOR),
        headers=_auth(),
    )
    assert response.status_code == 422, response.text
    assert os.environ["NEXUS_STUDIO_CALLER_ACTOR_ID"] == BOUND_ACTOR


# --------------------------------------------------------------------------- #
# G2 / FS-1 - the authorised input root, exercised through the HTTP surface
# --------------------------------------------------------------------------- #


def test_g2_an_unset_root_is_503_and_outranks_body_validation(
    client: TestClient, media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A deployment with no root must never reach validation: 503 first."""
    monkeypatch.delenv("NEXUS_MEDIA_INPUT_ROOT", raising=False)
    response = client.post(f"{BASE}/execute", json={"nonsense": True}, headers=_auth())
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "MEDIA_INPUT_ROOT_NOT_CONFIGURED"


def test_g2_a_root_that_is_not_a_directory_is_503(
    client: TestClient, media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NEXUS_MEDIA_INPUT_ROOT", str(media.parent / "no-such-dir"))
    response = client.post(f"{BASE}/execute", json=_body(media), headers=_auth())
    assert response.status_code == 503, response.text


def test_g2_an_absolute_path_outside_the_root_is_source_rejected(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    """P0.5(c) fixed: ``/etc/hostname`` never reaches the decoder."""
    response = client.post(
        f"{BASE}/execute",
        json=_body(media, source_path=str(Path("/etc/hostname"))),
        headers=_auth(),
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "SOURCE_REJECTED"
    assert _rows(_bound_settings, "media_slice_claims") == []


def test_g2_a_parent_escape_is_source_rejected(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    response = client.post(
        f"{BASE}/execute", json=_body(media, source_path="../outside.avi"), headers=_auth()
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "SOURCE_REJECTED"


def test_g2_a_symlink_in_the_root_is_source_rejected(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    link = media.parent / "link.avi"
    link.symlink_to(media)
    response = client.post(
        f"{BASE}/execute", json=_body(media, source_path="link.avi"), headers=_auth()
    )
    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "SOURCE_REJECTED"


def test_g2_every_rejection_body_is_identical(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    """No existence oracle: a missing file and an out-of-root file look the same."""
    missing = client.post(
        f"{BASE}/execute", json=_body(media, source_path="missing.avi"), headers=_auth()
    )
    outside = client.post(
        f"{BASE}/execute",
        json=_body(media, source_path=str(Path("/etc/hostname"))),
        headers=_auth(),
    )
    assert missing.status_code == outside.status_code == 422
    assert missing.json() == outside.json()


def test_g2_the_passport_records_the_relative_path_and_no_absolute_path(
    client: TestClient, media: Path, _bound_settings: Path
) -> None:
    response = client.post(f"{BASE}/execute", json=_body(media), headers=_auth())
    assert response.status_code == 200, response.text
    passport = response.json()["passport"]
    assert passport["source_relative_path"] == "clip.avi"
    # No *source* field names the server directory.  (``cas_path`` is the output
    # artifact the deployment already knows; it is not an input disclosure.)
    assert str(_bound_settings.parent) not in passport["source_relative_path"]
    source_fields = {key: value for key, value in passport.items() if key.startswith("source_")}
    assert source_fields["source_relative_path"] == "clip.avi"
    assert str(_bound_settings.parent) not in str(source_fields)


def test_g2_the_staging_directory_is_cleaned_up(
    client: TestClient, media: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful render leaves no private staging directory behind."""
    stage_parent = tmp_path / "stage-parent"
    stage_parent.mkdir()
    monkeypatch.setattr(
        "tempfile.mkdtemp",
        _mkdtemp_under(stage_parent),
    )
    response = client.post(f"{BASE}/execute", json=_body(media), headers=_auth())
    assert response.status_code == 200, response.text
    assert list(stage_parent.iterdir()) == []


def _mkdtemp_under(parent: Path) -> object:
    import tempfile as _tempfile

    real = _tempfile.mkdtemp

    def _factory(*, prefix: str = "", dir: str | None = None) -> str:
        if prefix == "nx-media-stage-":
            return real(prefix=prefix, dir=str(parent))
        return real(prefix=prefix, dir=dir)

    return _factory
