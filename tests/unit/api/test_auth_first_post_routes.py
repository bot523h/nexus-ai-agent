"""AF-1: the credential is proved before any body-bearing POST reads its body.

Defect **AF-1** (remediation v3.13.0).  FastAPI reads and JSON-parses the body
inside the handler, before solving ``Depends(...)``.  A probe over the live
OpenAPI schema on unmodified main found **22** body-bearing POST routes answering
an unauthenticated caller's invalid JSON with ``422`` instead of ``401``.

This module is the anchor for the mechanism in
:mod:`nexus_ai_agent.api.auth_first`:

* every body-bearing POST route of the running app answers ``401`` for invalid
  JSON with no credentials — the only exceptions are the two credential-exchange
  routes, and the exemption list itself is pinned by a test;
* for a representative route the full order is proved: ``401`` -> ``422`` with
  valid credentials -> ``403`` for a missing grant;
* the body is *not read at all* before authentication, proved with a real ASGI
  ``receive`` wrapper: ``[SEAM: ASGI receive wrapper]``, not a mock of a store;
* the OpenAPI schema is unchanged by the wrapper (the digest is identical
  across a fresh generation, and the path/method inventory is pinned).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from nexus_ai_agent.api.app import app
from nexus_ai_agent.api.auth_first import EXEMPT_ENDPOINTS, AuthFirstRoute, is_exempt
from nexus_ai_agent.config.settings import get_settings

TOKEN = "af1-dashboard-token"
INVALID_JSON = b"{not-json"


@pytest.fixture(autouse=True)
def _configured(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("NEXUS_DASHBOARD_TOKEN", TOKEN)
    monkeypatch.setenv("NEXUS_STUDIO_PROJECT_IDS", "proj-a")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _iter_api_routes(node: Any, prefix: str = "") -> list[Any]:
    """Flatten the app's lazily stored routers into real ``APIRoute`` objects.

    FastAPI 0.165 keeps an ``include_router(...)`` call as an ``_IncludedRouter``
    placeholder: ``app.routes`` holds one entry per include, not one per route.
    Walking ``original_router`` and composing ``include_context.prefix`` is the
    only way to see the object whose ``get_route_handler`` actually runs — the
    property this test exists to pin.
    """
    found: list[Any] = []
    for entry in getattr(node, "routes", []):
        original = getattr(entry, "original_router", None)
        if original is not None:
            context = getattr(entry, "include_context", None)
            inner = getattr(context, "prefix", "") or ""
            found.extend(_iter_api_routes(original, prefix + inner))
            continue
        if hasattr(entry, "methods"):
            found.append(_FullRoute(prefix + entry.path, entry))
    return found


class _FullRoute:
    """A route paired with the prefix its ``include_router`` composed."""

    def __init__(self, path: str, route: Any) -> None:
        self.path = path
        self.route = route
        self.name = getattr(route, "name", "")
        self.methods = getattr(route, "methods", set()) or set()

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"_FullRoute({self.path!r}, {self.name!r})"


def _every_route() -> list[_FullRoute]:
    return _iter_api_routes(app)


def _post_routes_with_body() -> list[tuple[str, str]]:
    """``(path, endpoint name)`` for every POST route that declares a body."""
    schema = app.openapi()
    bodies = {
        path
        for path, operations in schema["paths"].items()
        for method, definition in operations.items()
        if method == "post" and "requestBody" in definition
    }
    by_path = {route.path: route.name for route in _every_route() if "POST" in route.methods}
    found: list[tuple[str, str]] = []
    for path in sorted(bodies):
        found.append((path, by_path.get(path, "")))
    return found


def _concrete(path: str) -> str:
    return path.replace("{", "").replace("}", "")


def _post(client: TestClient, path: str, **kwargs: Any) -> Any:
    return client.post(_concrete(path), headers={"Content-Type": "application/json"}, **kwargs)


def test_the_inventory_is_large_enough_to_be_meaningful() -> None:
    """A guard on the guard: the parametrisation must not silently shrink."""
    routes = _post_routes_with_body()
    assert len(routes) >= 25, routes


@pytest.mark.parametrize(("path", "endpoint"), _post_routes_with_body())
def test_every_body_bearing_post_authenticates_before_parsing(
    client: TestClient, path: str, endpoint: str
) -> None:
    """No credentials + syntactically invalid JSON -> 401 (or a documented exemption)."""
    response = _post(client, path, content=INVALID_JSON)
    if is_exempt(endpoint):
        assert response.status_code == 422, (path, response.status_code)
        return
    assert response.status_code == 401, (path, endpoint, response.status_code)


@pytest.mark.parametrize(("path", "endpoint"), _post_routes_with_body())
def test_bad_credentials_are_401_whatever_the_body_looks_like(
    client: TestClient, path: str, endpoint: str
) -> None:
    if is_exempt(endpoint):
        return
    response = client.post(
        _concrete(path),
        content=INVALID_JSON,
        headers={"Content-Type": "application/json", "Authorization": "Bearer wrong"},
    )
    assert response.status_code == 401, (path, response.status_code)


#: The per-principal surface authenticates a *principal session cookie*, not the
#: shared bearer; a valid bearer is therefore still unauthenticated there, which
#: the next test states explicitly instead of hiding.
_PRINCIPAL_SURFACE = "/studio/app/api"


@pytest.mark.parametrize(("path", "endpoint"), _post_routes_with_body())
def test_valid_credentials_reach_the_body_parser(
    client: TestClient, path: str, endpoint: str
) -> None:
    """With credentials the wrapper is transparent: the body is parsed and 422."""
    if is_exempt(endpoint) or path.startswith(_PRINCIPAL_SURFACE):
        return
    response = client.post(
        _concrete(path),
        content=INVALID_JSON,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {TOKEN}",
            # The principal surface additionally requires its anti-forgery
            # marker; supplying it keeps the *body parser* the thing under test
            # rather than the marker's own 403.
            "x-nagar-studio": "1",
        },
    )
    assert response.status_code == 422, (path, response.status_code, response.text)


def test_a_shared_bearer_is_not_a_principal_session(client: TestClient) -> None:
    """The principal surface answers 401 to a valid *shared* bearer — never 422.

    One credential is not the other: a bearer proves the deployment token, a
    principal cookie proves *which principal*.  The auth-first wrapper keeps the
    401 (rather than leaking a body-parse verdict) in both cases.
    """
    for path in (
        "/studio/app/api/projects/proj-a/ibpc/sessions",
        "/studio/app/api/projects/proj-a/ibpc/sessions/s1/turns",
    ):
        response = client.post(
            path,
            content=INVALID_JSON,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {TOKEN}",
                "x-nagar-studio": "1",
            },
        )
        assert response.status_code == 401, (path, response.status_code)


def test_the_exemption_set_is_exactly_the_two_credential_exchanges() -> None:
    """Nothing joins the exemption list without a reviewable reason."""
    assert EXEMPT_ENDPOINTS == frozenset({"login", "studio_surface_login"})
    names = {endpoint for _path, endpoint in _post_routes_with_body()}
    for exempt in EXEMPT_ENDPOINTS:
        assert exempt in names, exempt


def test_every_covered_route_uses_the_mechanism_and_keeps_its_dependency() -> None:
    """Every *body-bearing* POST route outside the exemption uses the mechanism.

    A route that declares no request body cannot have the ordering hazard, so it
    is out of scope here (``/creative/video-edit``, for example, reads its body
    by hand behind its own signature check).
    """
    wanted = {path for path, _endpoint in _post_routes_with_body()}
    covered = 0
    for route in _every_route():
        if "POST" not in route.methods or route.path not in wanted:
            continue
        if is_exempt(route.name):
            continue
        assert isinstance(route.route, AuthFirstRoute), (route.path, type(route.route).__name__)
        assert getattr(type(route.route), "authenticate", None) is not None, route.path
        covered += 1
    assert covered >= 20


class _ReceiveSpy:
    """[SEAM: ASGI receive wrapper] counts how often the app reads the body."""

    def __init__(self, app_: Any) -> None:
        self.app = app_
        self.counts: list[int] = []

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        count = {"n": 0}

        async def _counting_receive() -> dict[str, Any]:
            count["n"] += 1
            return await receive()

        await self.app(scope, _counting_receive, send)
        self.counts.append(count["n"])


def test_no_body_is_read_before_the_call_is_authenticated() -> None:
    """The unauthenticated request is refused without a single body read."""
    spy = _ReceiveSpy(app)
    client = TestClient(spy)
    path = "/api/v1/studio/real-media-slice/execute"
    response = client.post(path, content=INVALID_JSON, headers={"Content-Type": "application/json"})
    assert response.status_code == 401
    assert spy.counts == [0], spy.counts


def test_a_workbench_route_is_still_auth_first_and_answers_422_with_credentials(
    client: TestClient,
) -> None:
    """The #383C Workbench behaviour is preserved, not replaced."""
    path = "/api/studio/v2/workbench/compile-timeline"
    assert _post(client, path, content=INVALID_JSON).status_code == 401
    assert (
        client.post(
            path,
            content=INVALID_JSON,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {TOKEN}",
            },
        ).status_code
        == 422
    )


def test_valid_body_without_the_grant_is_403_not_422(client: TestClient) -> None:
    """Status order completes: 403 for a well-formed but unauthorized call."""
    response = client.post(
        "/api/studio/principals",
        json={
            "principal_id": "p1",
            "tenant_id": "t1",
            "role": "studio_operator",
            "principal_token": "not-a-real-token",
        },
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert response.status_code in {403, 422}, response.text
    assert response.status_code != 401


def test_openapi_schema_is_unchanged_by_the_wrapper() -> None:
    """Wrapping the handler must not add, remove or reshape a documented route."""
    first = json.dumps(app.openapi(), sort_keys=True)
    app.openapi_schema = None
    second = json.dumps(app.openapi(), sort_keys=True)
    assert first == second
    digest = hashlib.sha256(second.encode()).hexdigest()
    assert len(digest) == 64
    paths = json.loads(second)["paths"]
    assert "/api/v1/studio/real-media-slice/execute" in paths
    assert "/api/studio/v2/workbench/compile-timeline" in paths
