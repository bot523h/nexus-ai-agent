"""Authenticate before the request body is read (G3 / AF-1).

FastAPI resolves a request body *inside* the route handler and solves
``Depends(...)`` afterwards, so a credential check that lives only in a
dependency answers an unauthenticated caller's syntactically invalid JSON with
``422 json_invalid`` instead of the ``401`` that must come first (Invariant 17).

``_AuthFirstRoute`` proved the fix on the three Workbench routes (PR #383).  This
module is the same mechanism, lifted out of that router so every credential-
protected body-bearing POST router can share one implementation rather than
copying it.  It is a *reuse*, not a second mechanism:

* it calls :func:`nexus_ai_agent.api.studio_session.require_studio_caller`, the
  exact function the route dependencies call, so there is one rule, one
  constant-time comparison and one 401 body;
* it wraps only non-``GET`` routes, so GET routes and the OpenAPI schema are
  untouched;
* it is side-effect free: no body read, no identity resolution, no nonce store
  touch, no SQLite;
* the dependency stays in place, so with valid credentials behaviour is
  identical — this only reorders the *failure* path.

Routes that are deliberately unauthenticated are **not** wrapped and must not
be: ``POST /studio/session`` is the login itself, ``POST /webhook/telegram``
authenticates by an HMAC *over the body* (so it has to read the body first, and
it answers ``401`` from its own header check), and ``/creative/video-edit``
answers ``503`` until it is configured.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any

from fastapi import Request, Response
from fastapi.routing import APIRoute

from nexus_ai_agent.api.studio_session import require_studio_caller

__all__ = ["AuthFirstRoute", "BODY_METHODS"]

#: Methods whose handler reads a body, and therefore the only ones wrapped.
BODY_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH"})


class AuthFirstRoute(APIRoute):
    """``APIRoute`` that authenticates before the body is touched.

    A router opts in with ``route_class=AuthFirstRoute``.  The class survives
    ``include_router`` because FastAPI builds ``APIRoute`` objects from the
    router's ``route_class`` at registration time.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()
        if not (self.methods or frozenset()) & BODY_METHODS:
            return original

        async def _auth_first(request: Request) -> Response:
            require_studio_caller(request, request.headers.get("authorization"))
            return await original(request)

        return _auth_first
