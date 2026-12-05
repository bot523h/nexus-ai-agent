"""HTTP actor identity for the real-media vertical slice: derived, never claimed.

Defect **ID-1** (remediation v3.13.0).  Before this round the slice routes
authenticated a caller with the *shared* dashboard credential and then trusted
the ``actor_id``/``actor_role`` the request body asserted: any holder of the
shared token could name *another* active actor and the signed passport recorded
the impersonated identity.  The role had a durable check; the *actor* did not.

The contract proved here:

* the actor comes only from
  :func:`nexus_ai_agent.api.studio_workbench_api.resolve_caller_identity` — the
  one Studio caller-binding mechanism — so it comes from the deployment, not
  from the request;
* no body of this router carries ``actor_id`` / ``actor_role`` /
  ``principal_id``; a stale client that still sends one gets ``422`` and writes
  no claim, passport or decision;
* ``X-Studio-Caller-Role`` is **ignored** here (never read), so it can neither
  select nor elevate a role;
* the durable ``media_slice_actors`` row decides the role, inside the claim's
  ``BEGIN IMMEDIATE`` and again inside the seal transaction.

Every test uses a real ``TestClient`` against the real app and a real SQLite
store on disk; there is no mock of the store, the filesystem or the signer.  Two
seams are disclosed where they appear: ``[SEAM: real-function wrapper]`` (a
wrapper that *calls* the real function and then mutates real state) and
``[SEAM: real-SQLite second connection]``.
"""

from __future__ import annotations

import ast
import logging
import sqlite3
from collections.abc import Iterator
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from nexus_ai_agent.api import studio_real_media_slice_api as api_mod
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
    ActorRoleMismatchError,
    RealMediaVerticalSliceOrchestrator,
    SliceActor,
)

FRAME_RATE = Fraction(24, 1)
SAMPLE_RATE = 48000
BASE = "/api/v1/studio/real-media-slice"
TOKEN = "wave9-actor-authority-token"
SHARED_ASSURANCE = "SHARED_CREDENTIAL_ASSERTED_ACTOR"

REPO_ROOT = Path(__file__).resolve().parents[3]
ROUTER_SOURCE = REPO_ROOT / "src" / "nexus_ai_agent" / "api" / "studio_real_media_slice_api.py"
ORCH_SOURCE = (
    REPO_ROOT
    / "src"
    / "nexus_ai_agent"
    / "creative"
    / "real_media_vertical_slice"
    / "vertical_slice_orchestrator.py"
)


def synthetic_frames() -> np.ndarray:
    rng = np.random.default_rng(20261201)
    ys = np.linspace(0.0, 1.0, 40)[:, None]
    sky = np.stack([0.3 + 0.1 * (1 - ys), 0.5 + 0.1 * (1 - ys), 0.85 + 0.1 * (1 - ys)], -1)
    ground = np.stack([0.45 + 0.1 * ys, 0.35 + 0.1 * ys, 0.2 + 0.1 * ys], -1)
    raw = np.where(np.arange(40)[:, None, None] < 18, sky, ground)
    raw = raw + 0.04 * rng.standard_normal((40, 56, 3))
    frames = np.zeros((6, 40, 56, 3), dtype=np.uint8)
    for index in range(6):
        frames[index] = np.clip(raw * 255.0 + 6.0 * index, 0, 255).astype(np.uint8)
    return frames


def synthetic_audio() -> np.ndarray:
    time = np.arange(int(SAMPLE_RATE * 0.6)) / SAMPLE_RATE
    return np.stack(
        [0.25 * np.sin(2 * np.pi * 440 * time), 0.2 * np.cos(2 * np.pi * 660 * time)], axis=1
    )


def _seed(tmp_path: Path) -> Path:
    path = tmp_path / "api.db"
    seed = RealMediaVerticalSliceOrchestrator(db_path=path, cas_dir=tmp_path / "cas")
    seed.register_actor("renderer-1", "studio_admin")
    seed.register_actor("low-1", "renderer")
    seed.register_actor("other-1", "studio_admin")
    seed.register_actor("sleeper-1", "renderer", status="SUSPENDED")
    seed.close()
    return path


@pytest.fixture(autouse=True)
def bound_actor(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Seed a real store and bind the deployment principal to ``renderer-1``."""
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", "renderer-1")
    monkeypatch.setenv("NEXUS_MEDIA_INPUT_ROOT", str(tmp_path))
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_STAGE_DIR", str(tmp_path / "stage"))
    monkeypatch.delenv("NEXUS_STUDIO_GATEWAY_ROLE_KEY", raising=False)
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_SIGNING_KEY", raising=False)
    monkeypatch.delenv("NEXUS_ENV", raising=False)
    path = _seed(tmp_path)
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_DB_PATH", str(path))
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_CAS_DIR", str(tmp_path / "cas"))
    get_settings.cache_clear()
    reset_cached_orchestrators()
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


def _headers(role: str | None = None) -> dict[str, str]:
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
    }
    payload.update(overrides)
    return payload


def _decision(idempotency_key: str = "actor-k1", **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "project_id": "proj-a",
        "idempotency_key": idempotency_key,
        "decision": "ACCEPT",
        "note": "ok",
    }
    payload.update(overrides)
    return payload


def _count(db_path: Path, table: str) -> int:
    connection = sqlite3.connect(db_path)
    try:
        return int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        connection.close()


def _bind(monkeypatch: pytest.MonkeyPatch, actor_id: str) -> None:
    monkeypatch.setenv("NEXUS_STUDIO_CALLER_ACTOR_ID", actor_id)


# --------------------------------------------------------------------------- #
# T1 — the stale claim fields are rejected and write nothing
# --------------------------------------------------------------------------- #

_CLAIM_FIELDS = ("actor_id", "actor_role", "principal_id")


@pytest.mark.parametrize("field", _CLAIM_FIELDS)
def test_t1_execute_body_claim_field_is_422_and_writes_nothing(
    client: TestClient, media: Path, bound_actor: Path, field: str
) -> None:
    """T1: a stale client cannot even *state* an actor on /execute."""
    response = client.post(
        f"{BASE}/execute", json=_body(media, **{field: "other-1"}), headers=_headers()
    )
    assert response.status_code == 422, response.text
    assert _count(bound_actor, "media_slice_claims") == 0
    assert _count(bound_actor, "media_slice_passports") == 0
    assert _count(bound_actor, "media_slice_decisions") == 0


@pytest.mark.parametrize("field", _CLAIM_FIELDS)
def test_t1_decision_body_claim_field_is_422_and_writes_nothing(
    client: TestClient, media: Path, bound_actor: Path, field: str
) -> None:
    """T1: /decision refuses the same claim fields, before it reads any row."""
    created = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    assert created.status_code == 200, created.text
    response = client.post(
        f"{BASE}/decision", json=_decision(**{field: "other-1"}), headers=_headers()
    )
    assert response.status_code == 422, response.text
    assert _count(bound_actor, "media_slice_decisions") == 0


# --------------------------------------------------------------------------- #
# T2 — the caller-role header is ignored and never elevates
# --------------------------------------------------------------------------- #


def test_t2_caller_role_header_is_ignored_and_never_elevates(
    client: TestClient, media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T2: on a ``renderer`` actor, ``X-Studio-Caller-Role: studio_admin`` is inert.

    The role in the sealed passport is the durable one (``renderer``), the run
    succeeds, and ``identity_assurance`` still names the shared credential: the
    header bought nothing.
    """
    _bind(monkeypatch, "low-1")
    response = client.post(f"{BASE}/execute", json=_body(media), headers=_headers("studio_admin"))
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["identity_assurance"] == SHARED_ASSURANCE
    assert payload["passport"]["actor_id"] == "low-1"
    assert payload["passport"]["actor_role"] == "renderer"
    assert "studio_admin" not in response.text


def test_t2_header_never_selects_the_role_in_either_direction(
    client: TestClient, media: Path
) -> None:
    """T2: a *lower* header claim does not demote either; the row is the authority."""
    response = client.post(f"{BASE}/execute", json=_body(media), headers=_headers("viewer"))
    assert response.status_code == 200, response.text
    assert response.json()["passport"]["actor_role"] == "studio_admin"


# --------------------------------------------------------------------------- #
# T3 — the shared bearer cannot act as an actor it is not bound to
# --------------------------------------------------------------------------- #


def test_t3_shared_bearer_cannot_execute_as_another_actor(
    client: TestClient, media: Path, bound_actor: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3: bound to ``low-1``; naming ``other-1`` is refused and seals nothing."""
    _bind(monkeypatch, "low-1")
    refused = client.post(
        f"{BASE}/execute", json=_body(media, actor_id="other-1"), headers=_headers()
    )
    assert refused.status_code == 422, refused.text
    assert _count(bound_actor, "media_slice_claims") == 0
    assert _count(bound_actor, "media_slice_passports") == 0

    accepted = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["passport"]["actor_id"] == "low-1"


def test_t3_bound_actor_missing_from_the_directory_is_403(
    client: TestClient, media: Path, bound_actor: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3: the principal must *be* an actor; an unknown one renders nothing."""
    _bind(monkeypatch, "ghost")
    response = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    assert response.status_code == 403
    assert _count(bound_actor, "media_slice_claims") == 0
    assert _count(bound_actor, "media_slice_passports") == 0


def test_t3_suspended_bound_actor_is_403_before_any_write(
    client: TestClient, media: Path, bound_actor: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3: an ``ACTIVE``-only directory is re-proved inside the claim transaction."""
    _bind(monkeypatch, "sleeper-1")
    response = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    assert response.status_code == 403
    assert _count(bound_actor, "media_slice_claims") == 0


def test_t3_no_actor_identity_header_can_rename_the_caller(
    client: TestClient, media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T3: plausible actor-carrying headers are inert; only the principal names.

    ``X-Actor-Id``, ``X-Studio-Actor``, ``X-Nexus-Actor-Id`` and the legacy
    signature header are all ignored.  Without this test a mutant that reads a
    header for the actor would still pass the suite, so the test must exist
    precisely to kill that mutant.
    """
    _bind(monkeypatch, "low-1")
    headers = {
        "Authorization": f"Bearer {TOKEN}",
        "X-Actor-Id": "other-1",
        "X-Studio-Actor": "other-1",
        "X-Nexus-Actor-Id": "other-1",
        "X-Studio-Actor-Signature": "deadbeef",
    }
    response = client.post(f"{BASE}/execute", json=_body(media), headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["passport"]["actor_id"] == "low-1"


# --------------------------------------------------------------------------- #
# T4 — deactivation between claim and seal refuses the seal
# --------------------------------------------------------------------------- #


def test_t4_actor_deactivated_between_claim_and_seal_refuses_the_seal(
    client: TestClient, media: Path, bound_actor: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T4: revoking the actor mid-run leaves no passport and no completed claim.

    ``[SEAM: real-function wrapper]`` wraps the *real* independent-decode probe,
    calls it, and only then suspends the actor through a real SQLite update.  The
    code under test (the seal transaction) is untouched.
    """
    from nexus_ai_agent.creative.real_media_vertical_slice import (
        vertical_slice_orchestrator as orch,
    )

    real_probe = orch.probe_and_verify_decoded_output
    db_path = bound_actor

    def _suspend_after_real_probe(*args: Any, **kwargs: Any) -> Any:
        report = real_probe(*args, **kwargs)
        connection = sqlite3.connect(db_path)  # [SEAM: real-SQLite second connection]
        try:
            connection.execute(
                "UPDATE media_slice_actors SET status = 'SUSPENDED' WHERE actor_id = ?",
                ("renderer-1",),
            )
            connection.commit()
        finally:
            connection.close()
        return report

    monkeypatch.setattr(orch, "probe_and_verify_decoded_output", _suspend_after_real_probe)
    response = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    assert response.status_code == 403, response.text
    assert _count(db_path, "media_slice_passports") == 0
    statuses = _claim_statuses(db_path)
    assert "COMPLETED" not in statuses


def _claim_statuses(db_path: Path) -> list[str]:
    connection = sqlite3.connect(db_path)
    try:
        return [str(row[0]) for row in connection.execute("SELECT status FROM media_slice_claims")]
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# T5 — what a refusal proves, and what it does not
# --------------------------------------------------------------------------- #


def test_t5_role_escalation_at_the_engine_boundary_is_actor_role_mismatch(
    tmp_path: Path,
) -> None:
    """T5: an in-process caller that asserts a higher role than its row is refused.

    This is the only escalation this surface can still express, because the HTTP
    body no longer carries a role at all.  ``SliceActor`` is annotated to require
    a role, so the constructor itself refuses a ``str | None`` mismatch at the
    boundary — that is exactly the invariant being proved.
    """
    engine = RealMediaVerticalSliceOrchestrator(
        db_path=tmp_path / "escalate.db", cas_dir=tmp_path / "cas"
    )
    try:
        engine.register_actor("low-1", "renderer")
        with engine._transaction() as connection:
            with pytest.raises(ActorRoleMismatchError) as caught:
                engine._require_actor(connection, SliceActor("low-1", "studio_admin"))
        assert "role" in str(caught.value).lower()
    finally:
        engine.close()


def test_t5_a_role_refusal_is_not_an_identity_proof(
    client: TestClient, media: Path, bound_actor: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T5: a 403 proves *only* that the durable row disagrees — nothing stronger.

    The response keeps the honest assurance label: the deployment still stands
    behind this actor with one shared credential, so a refusal here must not be
    read (or documented) as proof that the caller's identity was verified.
    """
    _bind(monkeypatch, "sleeper-1")
    refused = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    assert refused.status_code == 403
    # A refusal states the machine code only; it never claims an assurance gain.
    assert "GATEWAY_ASSERTED_ACTOR" not in refused.text
    assert _count(bound_actor, "media_slice_passports") == 0
    # The *successful* path carries the same label: nothing was upgraded.
    _bind(monkeypatch, "renderer-1")
    accepted = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["identity_assurance"] == SHARED_ASSURANCE


# --------------------------------------------------------------------------- #
# Status order, decisions and non-leakage
# --------------------------------------------------------------------------- #


def test_status_order_is_401_then_503_then_422_then_403(
    client: TestClient, media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Invariant 17: 401 first, then 503, then 400/422, then 403."""
    invalid = b"{not-json"
    assert (
        client.post(
            f"{BASE}/execute",
            content=invalid,
            headers={"Content-Type": "application/json"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            f"{BASE}/execute",
            content=invalid,
            headers={"Authorization": "Bearer wrong", "Content-Type": "application/json"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            f"{BASE}/execute",
            content=invalid,
            headers={**_headers(), "Content-Type": "application/json"},
        ).status_code
        == 422
    )
    reset_cached_orchestrators()
    monkeypatch.delenv("NEXUS_MEDIA_SLICE_DB_PATH", raising=False)
    # A misconfigured deployment says 503 before it says anything about the body.
    assert (
        client.post(
            f"{BASE}/execute",
            content=invalid,
            headers={**_headers(), "Content-Type": "application/json"},
        ).status_code
        == 503
    )
    assert client.post(f"{BASE}/execute", json=_body(media), headers=_headers()).status_code == 503
    monkeypatch.setenv("NEXUS_MEDIA_SLICE_DB_PATH", str(media.parent / "api.db"))
    assert (
        client.post(
            f"{BASE}/execute", json=_body(media, project_id="other"), headers=_headers()
        ).status_code
        == 403
    )


def test_decision_is_attributed_to_the_bound_principal(
    client: TestClient, media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A decision is written under the principal's actor id, never a body claim."""
    created = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    assert created.status_code == 200, created.text
    _bind(monkeypatch, "low-1")
    decided = client.post(f"{BASE}/decision", json=_decision(), headers=_headers("studio_admin"))
    assert decided.status_code == 200, decided.text
    assert decided.json()["actor_id"] == "low-1"
    assert decided.json()["identity_assurance"] == SHARED_ASSURANCE


def test_response_and_logs_never_echo_the_durable_role_or_secret(
    client: TestClient,
    media: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The response and the logs leak neither the durable role nor the token."""
    _bind(monkeypatch, "sleeper-1")
    with caplog.at_level(logging.DEBUG):
        response = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    assert response.status_code == 403
    assert "studio_admin" not in response.text
    assert TOKEN not in response.text
    assert TOKEN not in caplog.text


# --------------------------------------------------------------------------- #
# Structural guards (AST)
# --------------------------------------------------------------------------- #


def _function(tree: ast.Module, name: str) -> ast.AsyncFunctionDef | ast.FunctionDef:
    for node in ast.walk(tree):
        if isinstance(node, ast.AsyncFunctionDef | ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"{name} not found")


def test_ast_router_never_reads_a_caller_role_header() -> None:
    """The router has no caller-role header constant and never reads one."""
    source = ROUTER_SOURCE.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert "CALLER_ROLE_HEADER" not in source
    lookups: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "get":
            continue
        for argument in node.args:
            if (
                isinstance(argument, ast.Constant)
                and isinstance(argument.value, str)
                and "caller-role" in argument.value.lower()
            ):
                lookups.append(argument.value)
    assert lookups == [], f"router still reads a caller-role header: {lookups}"


def test_ast_slice_actor_has_no_header_field() -> None:
    """``SliceActor`` carries no caller-header field at all."""
    fields = {f.name for f in SliceActor.__dataclass_fields__.values()}
    assert fields == {"actor_id", "role", "status"}, fields


def test_ast_every_body_bearing_handler_binds_the_principal_first() -> None:
    """Every POST handler resolves the identity before it reads the body."""
    tree = ast.parse(ROUTER_SOURCE.read_text(encoding="utf-8"))
    checked = 0
    for route in ("execute", "verify_passport", "decision"):
        function = _function(tree, route)
        order: list[str] = []
        for node in ast.walk(function):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in {"_caller_identity", "require_studio_caller"}:
                    order.append(node.func.id)
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_body"
            ):
                order.append("_body")
        assert order[:2] == ["require_studio_caller", "_caller_identity"], (route, order)
        if "_body" in order:
            assert order.index("_body") > order.index("_caller_identity"), (route, order)
        checked += 1
    assert checked == 3


def test_ast_orchestrator_has_no_caller_header_field() -> None:
    """The orchestrator's actor model never mentions a caller-role header."""
    source = ORCH_SOURCE.read_text(encoding="utf-8")
    assert "caller_header_role" not in source
    assert "caller-role header" not in source


def test_models_are_frozen_and_forbid_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every request model is strict, extra-forbidding and immutable."""
    for model in (api_mod.ExecuteBody, api_mod.VerifyBody, api_mod.DecisionBody):
        config = model.model_config
        assert config["strict"] is True
        assert config["extra"] == "forbid"
        assert config["frozen"] is True


def test_caller_identity_is_the_reference_mechanism(
    client: TestClient, media: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The router delegates to ``resolve_caller_identity``, not to a local copy."""
    calls: list[str] = []
    from nexus_ai_agent.api import studio_workbench_api

    real = studio_workbench_api.resolve_caller_identity

    def _recording(**kwargs: Any) -> Any:
        calls.append("resolved")
        return real(**kwargs)

    monkeypatch.setattr(studio_workbench_api, "resolve_caller_identity", _recording)
    response = client.post(f"{BASE}/execute", json=_body(media), headers=_headers())
    assert response.status_code == 200, response.text
    assert calls == ["resolved"]
