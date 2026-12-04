"""G3 / AF-1: the credential is checked before the body is read or parsed.

FastAPI reads and JSON-parses a request body inside the route handler and solves
``Depends(...)`` afterwards, so a credential check that lives only in a
dependency answers an unauthenticated caller's *syntactically invalid* JSON with
``422 json_invalid`` instead of the ``401`` that must come first (Invariant 17).

This module enumerates every body-bearing POST route from the *live* app and
pins the ordering route by route.  The anchor test fails when a new body-bearing
POST route is added without the auth-first wrapper, so a fourth router cannot
silently reintroduce the defect.

Every request goes through the real ASGI stack.  The "no body read" proof wraps
the ASGI ``receive`` channel — that is a seam on the transport, not a mock of a
store, and it is labelled as such.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, MutableMapping
from typing import Any

import pytest
from fastapi.testclient import TestClient

from nexus_ai_agent.api.app import app

TOKEN = "g3-auth-first-token"

#: Routes that are deliberately *not* credential-protected, with the documented
#: status an unauthenticated caller with invalid JSON must receive.
#: Adding a route here is a security decision, so the reason is written down.
PUBLIC_POST_ROUTES: dict[str, tuple[int, str]] = {
    "/studio/session": (422, "the login route itself; it exchanges the token for a session"),
    "/studio/app/api/login": (422, "the session-shell login route"),
    "/webhook/telegram": (
        403,
        "authenticates by an HMAC *over the body*, so it must read the body first; "
        "its own header check answers 401 and its CSRF-style marker answers 403",
    ),
    "/creative/video-edit": (503, "answers 503 until the creative executor is configured"),
    # The PWA lane (studio_surface / studio_web ``/studio/app/api/*``) has its
    # own *ordered* gate: an unsigned-CSRF 403 is checked before the session, and
    # the session before the body.  Wrapping it with the bearer-first route class
    # would move the 401 ahead of the 403 and destroy that ordering, so the lane
    # keeps its own order and is pinned here instead.
    "/studio/app/api/projects/{project_id}/ibpc/sessions": (
        403,
        "the PWA lane answers 403 for the missing CSRF marker before any session or body check",
    ),
    "/studio/app/api/projects/{project_id}/ibpc/sessions/{session_id}/close": (
        403,
        "CSRF marker first",
    ),
    "/studio/app/api/projects/{project_id}/ibpc/sessions/{session_id}/turns": (
        403,
        "CSRF marker first",
    ),
    "/studio/app/api/projects/{project_id}/ibpc/sessions/{session_id}/turns/{turn_id}/approve": (
        403,
        "CSRF marker first",
    ),
    "/studio/app/api/projects/{project_id}/ibpc/sessions/{session_id}/turns/{turn_id}/execute": (
        403,
        "CSRF marker first",
    ),
    "/studio/app/api/logout": (403, "CSRF marker first"),
}


def _post_route_paths() -> list[str]:
    """Every POST path the mounted app actually serves, materialised."""
    paths: set[str] = set()
    for route in app.routes:
        if type(route).__name__ == "_IncludedRouter":
            # FastAPI 0.165 stores included routers lazily; the original router
            # is the only place the sub-routes exist before materialisation.
            original = getattr(route, "original_router", None)
            for sub in getattr(original, "routes", ()):
                if "POST" in (getattr(sub, "methods", None) or set()):
                    paths.add(sub.path)
            continue
        if "POST" in (getattr(route, "methods", None) or set()):
            paths.add(getattr(route, "path", ""))
    return sorted(path for path in paths if path)


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "dummy", path)


@pytest.fixture(autouse=True)
def _dashboard_token(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    from nexus_ai_agent.config.settings import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, raise_server_exceptions=False)


def test_the_route_inventory_is_not_empty() -> None:
    """A silent inventory regression must not make every parametrisation vacuous."""
    paths = _post_route_paths()
    assert len(paths) >= 40, paths


def test_every_credential_protected_post_route_answers_401_before_parsing(
    client: TestClient,
) -> None:
    """The anchor: no credentials + invalid JSON is 401 on every protected route."""
    offenders: list[str] = []
    for path in _post_route_paths():
        if path in PUBLIC_POST_ROUTES:
            continue
        response = client.post(
            _concrete(path),
            content=b"{this is not json",
            headers={"Content-Type": "application/json"},
        )
        if response.status_code != 401:
            offenders.append(f"{path} -> {response.status_code}")
    assert offenders == [], offenders


def test_each_public_post_route_keeps_its_documented_status(client: TestClient) -> None:
    """The deliberate exceptions are pinned, so one cannot drift into another."""
    mismatches: list[str] = []
    for path, (expected, _reason) in PUBLIC_POST_ROUTES.items():
        response = client.post(
            _concrete(path),
            content=b"{this is not json",
            headers={"Content-Type": "application/json"},
        )
        if response.status_code != expected:
            mismatches.append(f"{path} -> {response.status_code} (expected {expected})")
    assert mismatches == [], mismatches


def test_a_wrong_credential_also_precedes_parsing(client: TestClient) -> None:
    """Bad credentials are 401 too, not 422: the check is the first thing that runs."""
    offenders: list[str] = []
    for path in _post_route_paths():
        if path in PUBLIC_POST_ROUTES:
            continue
        response = client.post(
            _concrete(path),
            content=b"{this is not json",
            headers={"Content-Type": "application/json", "Authorization": "Bearer wrong"},
        )
        if response.status_code != 401:
            offenders.append(f"{path} -> {response.status_code}")
    assert offenders == [], offenders


#: One representative route per auth-first router, i.e. per ``route_class``
#: opt-in.  The credential is the *only* precondition these share, so a valid
#: bearer must reach body validation (422) on each.
REPRESENTATIVE_PROTECTED_POST_ROUTES: tuple[str, ...] = (
    "/api/studio/v2/workbench/execute-vertical-slice",
    "/api/studio/v2/workbench/compile-timeline",
    "/api/studio/projects/{project_id}/ibpc/sessions",
    "/api/studio/v2/federation/execute-golden-pipeline",
    "/api/studio/v2/production-dr/execute-catalog-op",
    "/api/playground-marketplace/evaluate",
)


def test_valid_credentials_reach_the_validator(client: TestClient) -> None:
    """With a valid credential the malformed body is a 422, never a 401.

    Scoped to one representative route per router that opted into the wrapper:
    the assertion being made is that the wrapper *only* reorders the failure
    path and does not become a second gate.  Routes with a further precondition
    (an existing session, a configured store) are not evidence either way, so
    they are deliberately not in this list.
    """
    mismatches: list[str] = []
    for path in REPRESENTATIVE_PROTECTED_POST_ROUTES:
        response = client.post(
            _concrete(path),
            content=b"{this is not json",
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {TOKEN}"},
        )
        if response.status_code != 422:
            mismatches.append(f"{path} -> {response.status_code}")
    assert mismatches == [], mismatches


class _RecordingReceive:
    """Wrap the ASGI ``receive`` channel and count body reads.

    [SEAM: ASGI receive wrapper]  This is the transport, not a store: the
    assertion is that the framework never asks the transport for a body byte
    before the credential check has answered.  Nothing about the application is
    replaced.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.calls = 0
        self.body_messages = 0

    async def __call__(self) -> Any:
        self.calls += 1
        message = await self._inner()
        if message.get("type") == "http.request" and message.get("body"):
            self.body_messages += 1
        return message


def test_no_body_byte_is_read_before_the_credential_check() -> None:
    """Serve one request directly through the ASGI stack and count body reads."""
    import asyncio

    recorded: list[_RecordingReceive] = []

    async def _drive() -> tuple[int, _RecordingReceive]:
        receiver: _RecordingReceive

        async def _receive() -> Any:
            nonlocal receiver
            message = await real_receive()
            return message

        scope_sent: list[dict[str, Any]] = []

        async def _send(message: MutableMapping[str, Any]) -> None:
            scope_sent.append(dict(message))

        holder: dict[str, Any] = {}

        async def _real_receive() -> Any:
            return await holder["inner"]()

        real_receive = _real_receive
        body_sent = False

        async def _inner_receive() -> Any:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": b"{not json", "more_body": False}
            return {"type": "http.disconnect"}

        holder["inner"] = _inner_receive
        receiver = _RecordingReceive(_inner_receive)
        recorded.append(receiver)

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/api/studio/v2/workbench/execute-vertical-slice",
            "raw_path": b"/api/studio/v2/workbench/execute-vertical-slice",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(b"{not json")).encode()),
            ],
            "client": ("127.0.0.1", 12345),
            "server": ("testserver", 80),
        }

        async def _wrapped_receive() -> Any:
            return await receiver()

        await app(scope, _wrapped_receive, _send)
        status = 0
        for message in scope_sent:
            if message["type"] == "http.response.start":
                status = int(message["status"])
        return status, receiver

    status, receiver = asyncio.run(_drive())
    assert status == 401, status
    assert receiver.body_messages == 0, "the body was read before the credential check answered"


def test_the_auth_first_route_class_is_opting_in_only_for_body_methods() -> None:
    """GET routes keep the shipped handler: the mechanism is body-scoped."""
    from nexus_ai_agent.api.auth_first_route import BODY_METHODS, AuthFirstRoute

    assert BODY_METHODS == frozenset({"POST", "PUT", "PATCH"})
    for route in app.routes:
        if isinstance(route, AuthFirstRoute):
            assert (route.methods or frozenset()) & BODY_METHODS, route.path
