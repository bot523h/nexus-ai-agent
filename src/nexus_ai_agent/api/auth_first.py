"""Authenticate before the request body is read, on every body-bearing POST route.

Defect **AF-1** (remediation v3.13.0).  FastAPI reads and JSON-parses a request
body *inside the route handler*, before it solves ``Depends(...)`` dependencies.
A credential check that lives only in a dependency therefore answers an
unauthenticated caller's syntactically invalid JSON with ``422 json_invalid``
instead of the ``401`` that must come first.  A probe over the live OpenAPI
schema on unmodified main found 22 body-bearing POST routes doing exactly that
(Studio IBPC, the production-DR surface, the federation pipeline, the
marketplace and the ``/studio/app`` principal surface).

PR #383 fixed the Workbench with a private ``_AuthFirstRoute``.  This module is
that design generalised into one mechanism so the next router cannot drift:

* an :class:`~fastapi.routing.APIRoute` subclass whose ``get_route_handler``
  runs the router's *own* credential function first and only then delegates to
  the shipped handler;
* the wrapper is side-effect free — it does not read ``request.body()``, resolve
  an actor identity or open a store, so a rejected request burns no nonce and
  touches no SQLite;
* the dependency-based check stays in place as defence in depth, and the
  OpenAPI schema is untouched because only the *handler* is wrapped;
* routes are matched by **endpoint name**, not by path, so a name survives
  prefix composition (``include_router`` rewrites paths but not names).

GET/HEAD routes and the credential-exchange endpoints (a login route *is* the
credential check) are exempt; :data:`EXEMPT_ENDPOINTS` is the reviewed list and
a test fails if any other POST route is outside the mechanism.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Coroutine
from typing import Any, Final

from fastapi import Request, Response
from fastapi.routing import APIRoute

__all__ = [
    "EXEMPT_ENDPOINTS",
    "AuthFirstRoute",
    "authenticate_studio_caller",
    "auth_first_route_class",
    "is_exempt",
]

#: Endpoints that are *allowed* to answer before authenticating.
#:
#: Both are credential *exchange* routes: the token is in the request body, so
#: there is no credential to check first and a ``422`` for malformed JSON is the
#: correct answer.  Nothing else may join this set without a reviewable reason.
EXEMPT_ENDPOINTS: Final[frozenset[str]] = frozenset(
    {
        # POST /studio/session — the dashboard-token -> HttpOnly-cookie exchange.
        "login",
        # POST /studio/app/api/login — the per-principal session exchange.
        "studio_surface_login",
    }
)

_RouteHandler = Callable[[Request], Coroutine[Any, Any, Response]]

#: A credential check.  Its return value is **discarded**: a check may return
#: the session it resolved (the principal surface does) or ``None`` (the shared
#: bearer check does), and it may be a coroutine function, which is awaited.
Authenticator = Callable[[Request], object]


def authenticate_studio_caller(request: Request) -> None:
    """Check the shared Studio credential (bearer header or session cookie).

    Runs the very function the route dependencies use — one implementation of
    the rule, the same constant-time comparison, the same ``401``/``503`` body.
    """
    from nexus_ai_agent.api.studio_session import require_studio_caller

    require_studio_caller(request, request.headers.get("authorization"))


def is_exempt(name: str) -> bool:
    """Whether a route endpoint is allowed to run before authenticating."""
    return name in EXEMPT_ENDPOINTS


class AuthFirstRoute(APIRoute):
    """``APIRoute`` that authenticates before the handler can touch the body.

    Subclasses set :attr:`authenticate`; :func:`auth_first_route_class` builds
    one.  A route is wrapped when it accepts ``POST`` and its endpoint name is
    not in :data:`EXEMPT_ENDPOINTS`; everything else is returned unwrapped, so
    this class can be installed on a whole router without auditing each path.
    """

    authenticate: Authenticator | None = None

    def get_route_handler(self) -> _RouteHandler:
        # Declaring the *coroutine* return type (narrower than ``APIRoute``'s
        # ``Awaitable``) is what makes this a valid override; every handler
        # ``APIRoute`` can wrap is an ``async def``, so no cast is needed.
        original = super().get_route_handler()
        authenticate = type(self).authenticate
        if authenticate is None or is_exempt(self.name):
            return original
        if "POST" not in (self.methods or set()):
            return original

        async def _auth_first(request: Request) -> Response:
            outcome = authenticate(request)
            if inspect.isawaitable(outcome):
                await outcome
            return await original(request)

        return _auth_first


def auth_first_route_class(
    authenticate: Authenticator,
    *,
    name: str = "_AuthFirstRoute",
) -> type[APIRoute]:
    """Build a :class:`AuthFirstRoute` subclass bound to ``authenticate``."""
    return type(
        name,
        (AuthFirstRoute,),
        {"authenticate": staticmethod(authenticate)},
    )
