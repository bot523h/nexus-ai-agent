"""Studio HTTP Surface for Wave 8 L4 Canary Certification & Allen Editorial Calculus.

Exposes ``/api/v1/studio/l4-certification`` behind the canonical Studio bearer/session
gate (:func:`~nexus_ai_agent.api.studio_session.require_studio_caller`) plus:
- Zero default actor seeding (implicit default certifier fallback eliminated);
- ``configured_projects()`` (``NEXUS_STUDIO_PROJECT_IDS``) allowlist enforcement (HTTP 403);
- Zero-trust server-bound actor authorization via authenticated caller principal or
  server-HMAC ``x-nexus-actor-signature`` / ``X-Studio-Actor-Signature`` over
  ``f"{caller_id}:{actor_id}:{role}"`` using dedicated ``NEXUS_L4_ACTOR_BINDING_SECRET``
  (>= 32 bytes, >= 16 distinct bytes, strictly independent of and never derived from
  ``NEXUS_DASHBOARD_TOKEN`` / ``api_dashboard_token``; reconciles with PR #383
  Constitutional Invariant 19 per-session/server-secret actor binding);
- External ``0o600`` secret keyring (``NEXUS_L4_KEYRING_PATH``) outside SQLite ledger
  (``NEXUS_L4_CERT_LEDGER_DB_PATH``) with ``GET /readiness`` health verification;
- HMAC-SHA256 ``telemetry_signature`` verification on canary certification payloads;
- Persistent cached ``L4CertificationLedgerStore`` with L4 state reconstruction across
  restarts and ``asyncio.to_thread(...)`` non-blocking execution.

Constitutional Invariant 13 (Minimal-Closure CI Lazy-Import Safety):
Heavy verification, proof-engine, and creative interval-algebra modules are imported
lazily inside helper factories / endpoint handlers so importing this module or
``api.studio_web`` in minimal-dependency CI suites incurs zero import-time overhead.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import sqlite3
import threading
from collections.abc import Callable, Coroutine, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn

from fastapi import APIRouter, Body, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.responses import Response

from nexus_ai_agent.api.safe_errors import log_api_failure, safe_detail
from nexus_ai_agent.api.studio_editorial_trim_api import (
    _float_sequence,
    _non_empty_str,
    _strict_float,
    _strict_int,
    editorial_allen_closure,
    editorial_trim,
    enforce_project_allowlist,
)
from nexus_ai_agent.api.studio_session import SESSION_COOKIE, require_studio_caller


class L4AuthenticatedAPIRoute(APIRoute):
    """Authenticate ``POST`` bodies *before* FastAPI decodes them (W5).

    FastAPI parses the request body during dependency solving, and a body that
    fails to decode raises ``RequestValidationError`` immediately — before any
    ``dependencies=[Depends(require_studio_caller)]`` runs.  The result was that

        POST /certify-operation   body: ``{not json``     -> 422 json_invalid
        POST /certify-operation   body: ``{not json``, no Authorization -> 422

    so an unauthenticated caller could distinguish "my JSON is malformed" from
    "I am not allowed", and every 401 on these routes was only reachable with a
    *well-formed* body.  Authentication is settled first or it is not settled:
    the token is cheap to check and needs nothing from the body.

    ``scope`` carries the raw ASGI ``headers``, which is exactly what
    ``authenticate_studio_caller`` already accepts, so the check here is the
    same code path the dependency uses — not a second, weaker copy.
    """

    def get_route_handler(
        self,
    ) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def _authenticated_first(request: Request) -> Response:
            if request.method in ("POST", "PUT", "PATCH"):
                from nexus_ai_agent.api.studio_session import authenticate_studio_caller

                authenticate_studio_caller(request, request.headers.get("authorization"))
            return await original(request)

        return _authenticated_first


router = APIRouter(
    prefix="/api/v1/studio/l4-certification",
    tags=["studio-l4-certification"],
    route_class=L4AuthenticatedAPIRoute,
)

_LOGGER = logging.getLogger(__name__)

ENV_L4_CERT_LEDGER_DB = "NEXUS_L4_CERT_LEDGER_DB_PATH"
ENV_ACTOR_BINDING_SECRET = "NEXUS_L4_ACTOR_BINDING_SECRET"
ENV_TELEMETRY_HMAC_SECRET = "NEXUS_L4_TELEMETRY_HMAC_SECRET"

_LEDGER_CACHE_LOCK = threading.Lock()
_LEDGER_CACHE: dict[str, Any] = {}
_JSON_BODY: Any = Body(default_factory=dict)


def reset_ledger_cache() -> None:
    """Close and clear cached persistent ``L4CertificationLedgerStore`` instances."""
    with _LEDGER_CACHE_LOCK:
        stores = list(_LEDGER_CACHE.values())
        _LEDGER_CACHE.clear()
    for st in stores:
        st.close()


def derive_studio_caller_id(credential_material: str) -> str:
    """Derive deterministic server-authenticated caller principal ID from credential."""
    digest = hashlib.sha256(b"nexus.studio.caller.v1:" + credential_material.encode()).hexdigest()[
        :16
    ]
    return f"studio-caller-{digest}"


def _extract_verified_caller_id(request: Request) -> str:
    from nexus_ai_agent.config.settings import get_settings

    bound_principal = getattr(request.state, "studio_principal_id", None)
    if isinstance(bound_principal, str) and bound_principal.strip():
        return bound_principal.strip()
    auth_header = request.headers.get("authorization", "")
    scheme, _, token = auth_header.partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return derive_studio_caller_id(token.strip())
    cookie_val = request.cookies.get(SESSION_COOKIE, "")
    configured = (get_settings().api_dashboard_token or "").strip()
    return derive_studio_caller_id(configured or cookie_val)


class _L4LedgerUnconfiguredError(Exception):
    """Raised when ``NEXUS_L4_CERT_LEDGER_DB_PATH`` is unset (D2 fail-closed 503)."""


class _L4LedgerUnavailableError(Exception):
    """Raised when the configured ledger path is present but unusable (W4, 503).

    Distinct from ``_L4LedgerUnconfiguredError``: nothing was configured at all
    versus something unusable was configured.  Both answer 503, but only the
    second is an operator error worth a log line.
    """


L4_LEDGER_UNAVAILABLE_ERROR = "L4_LEDGER_UNAVAILABLE"


def _unconfigured_ledger_503_response() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content={
            "detail": "l4_certification_ledger_unconfigured",
            "error": "L4_LEDGER_NOT_CONFIGURED",
        },
    )


def _ledger_unavailable_503_response() -> JSONResponse:
    """Fixed 503 body for an unusable ledger path (W4).

    Deliberately a *constant* body.  The reason a ledger cannot be opened is
    operator diagnostics, not client information: an absolute path, an errno
    string or a SQLite message leaks the server's filesystem layout to any
    caller that can reach the route.  The reason is logged instead, with the
    directory reduced to its basename and a SHA-256 prefix so two deployments
    can be told apart without either being named.
    """
    return JSONResponse(
        status_code=503,
        content={
            "detail": L4_LEDGER_UNAVAILABLE_ERROR,
            "error": L4_LEDGER_UNAVAILABLE_ERROR,
        },
    )


def _ledger_path_rejection_reason(raw: object) -> str | None:
    """Return why ``raw`` is not an acceptable ledger path, or ``None`` if fine.

    A ledger path arrives from configuration (``NEXUS_L4_CERT_LEDGER_DB_PATH``)
    or, in tests, from ``app.state``.  Empty, NUL-bearing and URL-shaped values
    are rejected *before* touching the filesystem: a NUL byte raises
    ``ValueError`` deep inside ``sqlite3``/``open`` rather than a typed error,
    and a URL such as ``postgresql://...`` silently becomes a *relative*
    directory named ``postgresql:`` on POSIX — a ledger nobody will ever look
    at.  Both must be a hard 503, not a surprise empty ledger.
    """
    if raw is None:
        return "empty"
    if not isinstance(raw, str):
        return "not_a_string"
    if not raw.strip():
        return "empty"
    if "\x00" in raw:
        return "nul_byte"
    if "://" in raw:
        return "url_scheme"
    return None


def _log_ledger_path_failure(reason: str, raw_path: object, exc: object | None = None) -> None:
    """Log a path/opening failure without disclosing the absolute path."""
    text = raw_path if isinstance(raw_path, str) else repr(raw_path)
    basename = os.path.basename(text.rstrip("/")) or "<none>"
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    _LOGGER.error(
        "L4 ledger unavailable (reason=%s, basename=%s, sha256_prefix=%s, exc_type=%s)",
        reason,
        basename,
        digest,
        type(exc).__name__ if exc is not None else "None",
    )


def resolve_actor_binding_secret(store: Any = None) -> bytes:
    """Resolve server-private HMAC secret used to sign ``x-nexus-actor-signature`` (F7)."""
    from nexus_ai_agent.config.settings import get_settings

    env_raw = os.environ.get(ENV_ACTOR_BINDING_SECRET, "").strip()
    if env_raw:
        raw_bytes = env_raw.encode("utf-8")
        if len(raw_bytes) < 32:
            raise ValueError(
                f"{ENV_ACTOR_BINDING_SECRET} must be at least 32 bytes (got {len(raw_bytes)})"
            )
        bearer_candidates = {
            os.environ.get("NEXUS_DASHBOARD_TOKEN", "").strip(),
            (get_settings().api_dashboard_token or "").strip(),
        }
        for tok in bearer_candidates:
            if not tok:
                continue
            tok_bytes = tok.encode("utf-8")
            tok_sha_hex = hashlib.sha256(tok_bytes).hexdigest()
            tok_sha_raw = hashlib.sha256(tok_bytes).digest()
            tok_pref_hex = hashlib.sha256(
                b"nexus.studio.actor_binding.key.v1:" + tok_bytes
            ).hexdigest()
            tok_pref_raw = hashlib.sha256(
                b"nexus.studio.actor_binding.key.v1:" + tok_bytes
            ).digest()
            if env_raw in (tok, tok_sha_hex, tok_pref_hex) or raw_bytes in (
                tok_bytes,
                tok_sha_raw,
                tok_pref_raw,
            ):
                raise ValueError(
                    f"{ENV_ACTOR_BINDING_SECRET} must be independent of Studio bearer token"
                )
        if len(set(raw_bytes)) < 16:
            raise ValueError(
                f"{ENV_ACTOR_BINDING_SECRET} must contain at least 16 distinct byte values"
            )
        return hashlib.sha256(b"nexus.l4.actor_env.v1:" + raw_bytes).digest()

    if store is not None:
        if hasattr(store, "actor_binding_secret_bytes"):
            return bytes(store.actor_binding_secret_bytes())
        return hmac.new(
            store.active_hmac_secret_bytes(),
            b"nexus.l4.actor_binding.v1",
            hashlib.sha256,
        ).digest()

    raise ValueError(
        f"{ENV_ACTOR_BINDING_SECRET} is not configured and no L4CertificationLedgerStore "
        "was supplied"
    )


class _L4TelemetryUnconfiguredError(Exception):
    """No producer signing secret is available, so no signature can be verified."""


def resolve_telemetry_secret(store: Any) -> bytes:
    """Resolve server-side producer HMAC secret for ``telemetry_signature``.

    ``store`` may be ``None`` (the canary route does not resolve a ledger).  With
    no ledger and no ``NEXUS_L4_TELEMETRY_HMAC_SECRET`` there is nothing to derive
    a key from, so this fails closed with :class:`_L4TelemetryUnconfiguredError`
    instead of the ``AttributeError: 'NoneType' object has no attribute ...``
    that used to surface as a bare 500.
    """
    env_raw = os.environ.get(ENV_TELEMETRY_HMAC_SECRET, "").strip()
    if env_raw:
        return hashlib.sha256(b"nexus.l4.telemetry_env.v1:" + env_raw.encode()).digest()
    if store is None:
        raise _L4TelemetryUnconfiguredError(
            f"neither {ENV_TELEMETRY_HMAC_SECRET} nor an L4 certification ledger is configured"
        )
    if hasattr(store, "telemetry_producer_secret_bytes"):
        return bytes(store.telemetry_producer_secret_bytes())
    return hmac.new(
        store.active_hmac_secret_bytes(),
        b"nexus.l4.telemetry_collector.v1",
        hashlib.sha256,
    ).digest()


def issue_actor_binding_signature(
    caller_id: str,
    actor_id: str,
    actor_role: str,
    *,
    secret: bytes,
) -> str:
    """Issue server-side HMAC-SHA256 binding ``caller_id`` to ``(actor_id, actor_role)``."""
    msg = f"{caller_id}:{actor_id}:{actor_role}".encode()
    digest = hmac.new(secret, msg, hashlib.sha256).hexdigest()
    return f"hmac-sha256:{digest}"


def verify_actor_binding_signature(
    caller_id: str,
    actor_id: str,
    actor_role: str,
    signature: str,
    *,
    secret: bytes,
) -> bool:
    """Constant-time verification of ``x-nexus-actor-signature``."""
    if not isinstance(signature, str) or not signature.strip():
        return False
    expected = issue_actor_binding_signature(caller_id, actor_id, actor_role, secret=secret)
    normalized = signature if signature.startswith("hmac-sha256:") else f"hmac-sha256:{signature}"
    return hmac.compare_digest(expected.encode("ascii"), normalized.encode("ascii"))


_TELEMETRY_ATTESTATION_KEYS = (
    "operation_id",
    "canary_observations",
    "canary_failures",
    "baseline_latencies_ms",
    "canary_latencies_ms",
    "short_window_failures",
    "short_window_total",
    "short_window_observations",
    "long_window_failures",
    "long_window_total",
    "long_window_observations",
    "short_window_start_utc",
    "short_window_end_utc",
    "long_window_start_utc",
    "long_window_end_utc",
)


def build_telemetry_attestation(
    *,
    operation_id: str,
    canary_observations: int,
    canary_failures: int,
    baseline_latencies_ms: Sequence[float],
    canary_latencies_ms: Sequence[float],
    short_window_failures: int | None,
    short_window_observations: int | None,
    long_window_failures: int | None,
    long_window_observations: int | None,
    short_window_start_utc: object = None,
    short_window_end_utc: object = None,
    long_window_start_utc: object = None,
    long_window_end_utc: object = None,
) -> dict[str, Any]:
    """Build the canonical attestation body from *typed* values (W6).

    ``WaldSPRTCanaryGate.evaluate`` rebuilds this exact dict internally before it
    verifies a producer signature.  The HTTP layer used to have a *second*,
    independently written builder that read the raw JSON payload — and the two
    disagreed in three ways:

    * the gate sends ``short_window_observations`` (after falling back to
      ``short_window_total``); the HTTP side forwarded whichever key the client
      happened to send, so a body using ``short_window_total`` produced a
      signature over a different mapping than the one verified;
    * the gate omits timestamp keys that are ``None``; the HTTP side forwarded
      ``None`` unless it came from a non-``None`` body value;
    * the gate coerces timestamps to ``isoformat()`` when they are
      ``datetime`` objects; the HTTP side only ever saw ``str``.

    Any one of those turns a correctly signed request into a 403, which is the
    failure mode that makes operators "fix" it by removing the signature check
    entirely.  Both sides now call this function, so they cannot drift again.
    """
    attestation: dict[str, Any] = {
        "operation_id": operation_id,
        "canary_observations": canary_observations,
        "canary_failures": canary_failures,
        "baseline_latencies_ms": list(baseline_latencies_ms),
        "canary_latencies_ms": list(canary_latencies_ms),
        "short_window_failures": short_window_failures,
        "short_window_observations": short_window_observations,
        "long_window_failures": long_window_failures,
        "long_window_observations": long_window_observations,
    }
    for key, value in (
        ("short_window_start_utc", short_window_start_utc),
        ("short_window_end_utc", short_window_end_utc),
        ("long_window_start_utc", long_window_start_utc),
        ("long_window_end_utc", long_window_end_utc),
    ):
        if value is None:
            continue
        attestation[key] = value.isoformat() if isinstance(value, datetime) else value
    return attestation


def _current_ledger_or_none(request: Request | None = None) -> Any:
    """Return a ledger if one is reachable, else ``None``.

    ``/canary-evaluate`` deliberately does not *resolve* (and therefore does not
    *require*) a ledger — it is a pure computation over the submitted windows.
    Telemetry signing still needs a key, and :func:`resolve_telemetry_secret`
    prefers the deployment's own ledger when there is one, so this returns:

    1. the ledger already opened by another route on this process (module cache),
    2. the ledger the application mounted on ``app.state``, or
    3. ``None`` — and then the secret must come from
       ``NEXUS_L4_TELEMETRY_HMAC_SECRET`` or the route answers a fixed 503.
    """
    with _LEDGER_CACHE_LOCK:
        for store in _LEDGER_CACHE.values():
            return store
    if request is not None:
        mounted = getattr(request.app.state, "l4_certification_ledger", None)
        if mounted is not None:
            return mounted
    return None


def _extract_telemetry_attestation_fields(payload: Mapping[str, object]) -> dict[str, Any]:
    """Normalize a raw JSON payload into the canonical attestation body.

    Applies the *same* rules the route applies before verification, so a client
    can sign the JSON it is about to send and get a signature that verifies:

    * ``short_window_total`` / ``long_window_total`` are folded onto the
      ``*_observations`` keys the gate signs;
    * absent-or-``None`` window keys are omitted rather than sent as ``null``;
    * latency lists are materialized so tuples and lists canonicalize alike.
    """
    if not isinstance(payload, Mapping):
        raise TypeError("telemetry payload must be a mapping")
    from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
        fold_window_counts,
    )

    eff_sw_fail, eff_sw_obs, eff_lw_fail, eff_lw_obs = fold_window_counts(
        canary_observations=payload.get("canary_observations"),  # type: ignore[arg-type]
        canary_failures=payload.get("canary_failures"),  # type: ignore[arg-type]
        short_window_failures=payload.get("short_window_failures"),  # type: ignore[arg-type]
        short_window_observations=payload.get("short_window_observations"),  # type: ignore[arg-type]
        short_window_total=payload.get("short_window_total"),  # type: ignore[arg-type]
        long_window_failures=payload.get("long_window_failures"),  # type: ignore[arg-type]
        long_window_observations=payload.get("long_window_observations"),  # type: ignore[arg-type]
        long_window_total=payload.get("long_window_total"),  # type: ignore[arg-type]
        strict=False,
    )
    return build_telemetry_attestation(
        operation_id=str(payload.get("operation_id", "")),
        canary_observations=payload.get("canary_observations"),  # type: ignore[arg-type]
        canary_failures=payload.get("canary_failures"),  # type: ignore[arg-type]
        baseline_latencies_ms=payload.get("baseline_latencies_ms") or (),  # type: ignore[arg-type]
        canary_latencies_ms=payload.get("canary_latencies_ms") or (),  # type: ignore[arg-type]
        short_window_failures=eff_sw_fail,
        short_window_observations=eff_sw_obs,
        long_window_failures=eff_lw_fail,
        long_window_observations=eff_lw_obs,
        short_window_start_utc=payload.get("short_window_start_utc"),
        short_window_end_utc=payload.get("short_window_end_utc"),
        long_window_start_utc=payload.get("long_window_start_utc"),
        long_window_end_utc=payload.get("long_window_end_utc"),
    )


def sign_certification_telemetry_payload(
    payload: Mapping[str, object],
    *,
    secret: bytes,
) -> str:
    """Compute canonical HMAC-SHA256 ``telemetry_signature`` for certification canary data."""
    from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
        sign_canary_telemetry,
    )

    return sign_canary_telemetry(_extract_telemetry_attestation_fields(payload), secret=secret)


def _resolve_ledger(request: Request) -> Any:
    """Return configured persistent ``L4CertificationLedgerStore`` or fail closed (503)."""
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ENV_KEYRING_PATH,
        KeyringColocationError,
        L4CertificationError,
        L4CertificationLedgerStore,
    )

    injected = getattr(request.app.state, "l4_certification_ledger", None)
    if injected is not None:
        return injected

    override_path = getattr(request.app.state, "l4_certification_db_path", None)
    env_path = os.environ.get(ENV_L4_CERT_LEDGER_DB, "").strip()
    if override_path is not None and str(override_path).strip():
        raw_db = str(override_path)
    elif env_path:
        raw_db = env_path
    else:
        raise _L4LedgerUnconfiguredError("l4_certification_ledger_unconfigured")

    # W4: validate the configured path BEFORE resolving or touching disk.  A
    # URL-shaped or NUL-bearing value must never become a relative directory.
    rejection = _ledger_path_rejection_reason(raw_db)
    if rejection is not None:
        _log_ledger_path_failure(rejection, raw_db)
        raise _L4LedgerUnavailableError(rejection)
    try:
        db_path = Path(raw_db).resolve()
    except (OSError, ValueError) as exc:
        _log_ledger_path_failure("unresolvable", raw_db, exc)
        raise _L4LedgerUnavailableError("unresolvable") from exc

    override_kr = getattr(request.app.state, "l4_certification_keyring_path", None)
    env_kr = os.environ.get(ENV_KEYRING_PATH, "").strip()
    resolved_kr: Path | None = None
    if override_kr is not None and str(override_kr).strip():
        resolved_kr = Path(str(override_kr))
    elif env_kr:
        resolved_kr = Path(env_kr)

    cache_key = f"{db_path}::{resolved_kr}"
    with _LEDGER_CACHE_LOCK:
        cached = _LEDGER_CACHE.get(cache_key)
        if cached is not None and not getattr(cached, "closed", False):
            return cached
        try:
            store = L4CertificationLedgerStore(db_path, keyring_path=resolved_kr)
        except KeyringColocationError as exc:
            # L4-1: the exception names both absolute paths; the body states the
            # condition and the paths stay in the log.
            log_api_failure("l4_keyring_colocation", exc)
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "L4_KEYRING_COLOCATED_WITH_LEDGER",
                    "keyring_colocated": True,
                },
            ) from exc
        except (L4CertificationError, RuntimeError, ValueError, OSError, sqlite3.Error) as exc:
            # W4: `OSError` covers a full disk, a permission denial and a
            # read-only mount; `sqlite3.Error` covers the case where the path is
            # a directory (`unable to open database file`) — it is *not* an
            # OSError subclass, which is why the previous tuple let it through
            # as a 500.  Either way the body is now the fixed 503.
            _log_ledger_path_failure("open_failed", str(db_path), exc)
            raise _L4LedgerUnavailableError("open_failed") from exc
        _LEDGER_CACHE[cache_key] = store
        return store


def _verify_bound_actor(
    request: Request,
    store: Any,
    payload: Mapping[str, object],
    *,
    actor_field: str = "actor_id",
) -> tuple[str, str]:
    """Authenticate and verify server-bound actor identity (zero client spoofing)."""
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ActorStatus,
    )

    caller_id = _extract_verified_caller_id(request)
    raw_actor = payload.get(actor_field) or request.headers.get("x-nexus-actor-id")
    if raw_actor is None or (isinstance(raw_actor, str) and not raw_actor.strip()):
        caller_rec = store.get_actor(caller_id)
        if caller_rec is None:
            raise HTTPException(status_code=401, detail="missing_actor_identity")
        if caller_rec.status != ActorStatus.ACTIVE:
            raise HTTPException(status_code=401, detail="actor_not_active")
        return (caller_id, caller_rec.role.value)

    if not isinstance(raw_actor, str):
        raise HTTPException(status_code=403, detail=f"invalid_{actor_field}")
    actor_id = raw_actor.strip()

    actor_rec = store.get_actor(actor_id)
    if actor_rec is None:
        raise HTTPException(status_code=403, detail="unprovisioned_certification_actor")

    if actor_id != caller_id:
        sig = str(
            request.headers.get("x-nexus-actor-signature")
            or request.headers.get("x-studio-actor-signature")
            or payload.get("actor_signature")
            or ""
        )
        try:
            secret = resolve_actor_binding_secret(store)
        except ValueError as exc:
            log_api_failure("INVALID_ACTOR_BINDING_CONFIGURATION", exc)
            raise HTTPException(
                status_code=503,
                detail=safe_detail("INVALID_ACTOR_BINDING_CONFIGURATION"),
            ) from exc
        if not verify_actor_binding_signature(
            caller_id,
            actor_id,
            actor_rec.role.value,
            sig,
            secret=secret,
        ):
            raise HTTPException(
                status_code=403,
                detail="untrusted_or_forged_actor_binding_signature",
            )

    if actor_rec.status != ActorStatus.ACTIVE:
        raise HTTPException(status_code=401, detail="actor_not_active")

    return (actor_id, actor_rec.role.value)


_SURFACE_REGISTRY_LOCK = threading.Lock()
_SURFACE_REGISTRY_SINGLETON: Any = None


def _get_surface_contract_registry() -> Any:
    """Lazy-cached ``UniversalSurfaceContractRegistry`` for 422 unknown-op validation (F3)."""
    global _SURFACE_REGISTRY_SINGLETON
    if _SURFACE_REGISTRY_SINGLETON is not None:
        return _SURFACE_REGISTRY_SINGLETON
    from nexus_ai_agent.verification.l4_canary_and_replay import (
        universal_operation_surface_contract as _usc,
    )

    with _SURFACE_REGISTRY_LOCK:
        if _SURFACE_REGISTRY_SINGLETON is None:
            _SURFACE_REGISTRY_SINGLETON = (
                _usc.UniversalSurfaceContractRegistry.from_runtime_registry()
            )
        return _SURFACE_REGISTRY_SINGLETON


UNKNOWN_OPERATION_CODE = "UNKNOWN_OPERATION"
UNKNOWN_OPERATION_STATUS = 422


def _unknown_operation_response(operation_id: str) -> JSONResponse:
    """Single 422 ``UNKNOWN_OPERATION`` body shared by every L4 route.

    ``UNKNOWN_OPERATION`` is a *contract* answer, not a generic validation
    failure: the caller named an operation the runtime registry does not carry,
    so the request can never succeed no matter how it is retried.  That is why
    it is 422 rather than 400, and why the body carries the offending
    ``operation_id`` — an operator pasting a typo'd id needs to see it echoed
    back rather than infer it from a log line.

    Every route funnels through this one helper so the three surfaces cannot
    drift apart (``certify-operation`` previously answered a bare 400
    ``unknown_operation_id`` while ``replay-verify``/``canary-evaluate``
    answered 422).  ``detail`` is the FastAPI convention, ``error`` is the
    stable machine code clients branch on; both are present.
    """
    return JSONResponse(
        status_code=UNKNOWN_OPERATION_STATUS,
        content={
            "detail": UNKNOWN_OPERATION_CODE,
            "error": UNKNOWN_OPERATION_CODE,
            "operation_id": operation_id,
        },
    )


def _is_known_operation(operation_id: str, store: Any) -> bool:
    """Return True iff ``operation_id`` is registered on any runtime surface."""
    from nexus_ai_agent.nagar.l4_golden_certification import CERTIFIED_OPERATIONS

    if operation_id in CERTIFIED_OPERATIONS:
        return True
    contracts = getattr(store, "contract_registry", None)
    if contracts is not None:
        return operation_id in contracts.contracts
    registry = _get_surface_contract_registry()
    return operation_id in registry.contracts


@router.post("/replay-verify", dependencies=[Depends(require_studio_caller)], response_model=None)
async def replay_verify(
    request: Request,
    payload: dict[str, object] = _JSON_BODY,
) -> dict[str, object] | JSONResponse:
    """Run ``DeterministicReplayOracle`` across ``K`` isolated trials."""
    from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
        DeterministicReplayOracle,
    )

    # Status order (F3): 401 -> 400/422 (malformed / unknown op) -> 403 (unauthorized project)
    operation_id = _non_empty_str(payload.get("operation_id"), "operation_id")
    trial_count = _strict_int(payload.get("trial_count", 3), "trial_count")
    if trial_count < 1 or trial_count > 50:
        raise HTTPException(status_code=400, detail="trial_count_out_of_range")
    op_payload = payload.get("operation_payload", payload.get("payload", {}))
    if not isinstance(op_payload, Mapping):
        raise HTTPException(status_code=400, detail="invalid_operation_payload")

    surface_registry = await asyncio.to_thread(_get_surface_contract_registry)
    if operation_id not in surface_registry.contracts:
        return _unknown_operation_response(operation_id)

    enforce_project_allowlist(request, payload)

    def _run_replay() -> dict[str, object]:
        oracle = DeterministicReplayOracle()
        report = oracle.verify_canonical_operation(
            operation_id=operation_id,
            payload=op_payload,
            trial_count=trial_count,
        )
        return report.to_dict()

    try:
        return await asyncio.to_thread(_run_replay)
    except (TypeError, ValueError) as exc:
        log_api_failure("REPLAY_ERROR", exc)
        raise HTTPException(status_code=400, detail=safe_detail("REPLAY_ERROR")) from exc


@router.post("/canary-evaluate", dependencies=[Depends(require_studio_caller)], response_model=None)
async def canary_evaluate(
    request: Request,
    payload: dict[str, object] = _JSON_BODY,
) -> dict[str, object] | JSONResponse:
    """Run ``WaldSPRTCanaryGate`` + ``W_1/KS`` latency shift + ``l4_proof_engine`` check."""
    from nexus_ai_agent.nagar.l4_proof_engine import GATE_ORDER
    from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
        WaldSPRTCanaryGate,
        WaldSPRTConfig,
        fold_window_counts,
        verify_canary_telemetry_signature,
    )

    # Status order (F3): 401 -> 400/422 (malformed / unknown op) -> 403 (unauthorized project)
    operation_id = _non_empty_str(payload.get("operation_id"), "operation_id")
    observations = _strict_int(payload.get("canary_observations"), "canary_observations")
    failures = _strict_int(payload.get("canary_failures"), "canary_failures")
    if observations < 0 or failures < 0 or failures > observations:
        raise HTTPException(status_code=400, detail="invalid_observation_counts")

    baseline_lat = _float_sequence(payload.get("baseline_latencies_ms"), "baseline_latencies_ms")
    canary_lat = _float_sequence(payload.get("canary_latencies_ms"), "canary_latencies_ms")

    p0 = _strict_float(payload.get("p0", 0.001), "p0")
    p1 = _strict_float(payload.get("p1", 0.01), "p1")
    alpha = _strict_float(payload.get("alpha", 0.01), "alpha")
    beta = _strict_float(payload.get("beta", 0.01), "beta")
    min_obs = _strict_int(payload.get("min_observations", 20), "min_observations")
    max_w1_shift = _strict_float(
        payload.get("max_relative_w1_shift", 0.25), "max_relative_w1_shift"
    )
    sw_fail = (
        None
        if payload.get("short_window_failures") is None
        else _strict_int(payload["short_window_failures"], "short_window_failures")
    )
    sw_obs_raw = (
        payload.get("short_window_observations")
        if payload.get("short_window_observations") is not None
        else payload.get("short_window_total")
    )
    sw_obs = None if sw_obs_raw is None else _strict_int(sw_obs_raw, "short_window_observations")
    lw_fail = (
        None
        if payload.get("long_window_failures") is None
        else _strict_int(payload["long_window_failures"], "long_window_failures")
    )
    lw_obs_raw = (
        payload.get("long_window_observations")
        if payload.get("long_window_observations") is not None
        else payload.get("long_window_total")
    )
    lw_obs = None if lw_obs_raw is None else _strict_int(lw_obs_raw, "long_window_observations")
    max_stale = (
        None
        if payload.get("max_staleness_seconds") is None
        else _strict_float(payload["max_staleness_seconds"], "max_staleness_seconds")
    )
    short_start = payload.get("short_window_start_utc")
    short_end = payload.get("short_window_end_utc")
    long_start = payload.get("long_window_start_utc")
    long_end = payload.get("long_window_end_utc")

    surface_registry = await asyncio.to_thread(_get_surface_contract_registry)
    if operation_id not in surface_registry.contracts:
        return _unknown_operation_response(operation_id)

    enforce_project_allowlist(request, payload)

    # W6 / D9: producer-signed telemetry is mandatory on the read-shaped canary
    # decision too.  ``/certify-operation`` already refused an unsigned or forged
    # ``telemetry_signature`` with 403, but this route ran the *same* gate with
    # signing switched off, so ``POST /canary-evaluate`` with no signature at all
    # — or a literal ``hmac-sha256:000...0`` — answered 200 ``PROMOTE_CANARY``.
    # A decision endpoint that can be driven by numbers no producer signed is not
    # a decision endpoint.
    telemetry_sig = str(
        request.headers.get("x-nexus-telemetry-signature")
        or payload.get("telemetry_signature")
        or ""
    )
    try:
        telemetry_secret = await asyncio.to_thread(
            resolve_telemetry_secret, _current_ledger_or_none(request)
        )
    except _L4TelemetryUnconfiguredError:
        # Fixed body: the deployment is misconfigured, and that is an operator
        # problem (503), not a caller problem (403) and not a crash (500).
        return JSONResponse(
            status_code=503,
            content={
                "detail": "L4_TELEMETRY_SIGNING_UNCONFIGURED",
                "error": "L4_TELEMETRY_SIGNING_UNCONFIGURED",
            },
        )

    def _gate_kwargs() -> dict[str, Any]:
        """Gate arguments, evaluated lazily.

        ``WaldSPRTConfig`` validates ``0 < p0 < p1 < 1`` in its constructor, so
        building it eagerly *outside* the ``try`` turns a bad ``p0``/``p1`` into
        an uncaught ``ValueError`` -> 500.  Keeping the construction inside the
        function the error handler wraps preserves the 400 contract.
        """
        return {
            "operation_id": operation_id,
            "canary_observations": observations,
            "canary_failures": failures,
            "baseline_latencies_ms": baseline_lat,
            "canary_latencies_ms": canary_lat,
            "short_window_failures": sw_fail,
            "short_window_observations": sw_obs,
            "long_window_failures": lw_fail,
            "long_window_observations": lw_obs,
            "short_window_start_utc": short_start,
            "short_window_end_utc": short_end,
            "long_window_start_utc": long_start,
            "long_window_end_utc": long_end,
            "reference_now_utc": (
                str(payload["reference_now_utc"])
                if payload.get("reference_now_utc") is not None
                else None
            ),
            "max_staleness_seconds": max_stale,
        }

    def _build_gate() -> WaldSPRTCanaryGate:
        sprt_cfg = WaldSPRTConfig(p0=p0, p1=p1, alpha=alpha, beta=beta, min_observations=min_obs)
        return WaldSPRTCanaryGate(
            sprt_config=sprt_cfg,
            max_relative_w1_shift=max_w1_shift,
        )

    def _evaluate(gate: WaldSPRTCanaryGate) -> dict[str, object]:
        report = gate.evaluate(
            **_gate_kwargs(),
            telemetry_signature=telemetry_sig,
            telemetry_producer_secret=telemetry_secret,
        )
        response = report.to_dict()
        response["l4_gate_order"] = list(GATE_ORDER)
        return response

    def _validate_then_sign() -> dict[str, object]:
        """Validate first, then require a producer signature (W6).

        Signature-before-validation would answer 403 for a body whose window
        counts are simply inconsistent, which inverts the precedence the rest of
        this router documents (401 -> 400/422 -> 403) and tells an unauthenticated
        producer nothing useful about *why* it was rejected.  The gate's own
        argument checks are therefore run to completion once, without a
        signature, and only then is the signature demanded — memoised, so the
        real evaluation does not pay for it twice.
        """
        try:
            gate = _build_gate()
            gate.evaluate(**_gate_kwargs(), telemetry_signature=None)
        except (TypeError, ValueError) as exc:
            log_api_failure("CANARY_CONFIGURATION_ERROR", exc)
            raise HTTPException(
                status_code=400, detail=safe_detail("CANARY_CONFIGURATION_ERROR")
            ) from exc

        eff_sw_fail, eff_sw_obs, eff_lw_fail, eff_lw_obs = fold_window_counts(
            canary_observations=observations,
            canary_failures=failures,
            short_window_failures=sw_fail,
            short_window_observations=sw_obs,
            short_window_total=None,
            long_window_failures=lw_fail,
            long_window_observations=lw_obs,
            long_window_total=None,
        )
        if not verify_canary_telemetry_signature(
            build_telemetry_attestation(
                operation_id=operation_id,
                canary_observations=observations,
                canary_failures=failures,
                baseline_latencies_ms=baseline_lat,
                canary_latencies_ms=canary_lat,
                short_window_failures=eff_sw_fail,
                short_window_observations=eff_sw_obs,
                long_window_failures=eff_lw_fail,
                long_window_observations=eff_lw_obs,
                short_window_start_utc=short_start,
                short_window_end_utc=short_end,
                long_window_start_utc=long_start,
                long_window_end_utc=long_end,
            ),
            telemetry_sig,
            secret=telemetry_secret,
        ):
            raise HTTPException(
                status_code=403,
                detail="missing_or_forged_telemetry_signature",
            )
        try:
            return _evaluate(gate)
        except (TypeError, ValueError) as exc:  # pragma: no cover - replay of a passed check
            log_api_failure("CANARY_CONFIGURATION_ERROR", exc)
            raise HTTPException(
                status_code=400, detail=safe_detail("CANARY_CONFIGURATION_ERROR")
            ) from exc

    return await asyncio.to_thread(_validate_then_sign)


def _raise_http_for_cert_error(exc: Exception) -> NoReturn:
    """Translate domain certification errors into fail-closed HTTP status codes."""
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        StaleCertificationAttemptError,
        UnauthenticatedCertificationActorError,
        UnauthorizedCertificationRoleError,
    )

    # L4-1 / LK-1: the refusal is a fixed code.  The domain message — an actor
    # id, an attempt token — is logged, never echoed to the caller.
    log_api_failure("l4_certification", exc)
    if isinstance(exc, UnauthenticatedCertificationActorError):
        raise HTTPException(status_code=401, detail=safe_detail("INVALID_REQUEST")) from exc
    if isinstance(exc, UnauthorizedCertificationRoleError):
        raise HTTPException(status_code=403, detail=safe_detail("INVALID_REQUEST")) from exc
    if isinstance(exc, StaleCertificationAttemptError):
        raise HTTPException(status_code=409, detail=safe_detail("INVALID_REQUEST")) from exc
    raise HTTPException(status_code=400, detail=safe_detail("INVALID_REQUEST")) from exc


@router.post(
    "/approve-operation",
    dependencies=[Depends(require_studio_caller)],
    response_model=None,
)
async def approve_operation(
    request: Request,
    payload: dict[str, object] = _JSON_BODY,
) -> dict[str, object] | JSONResponse:
    """Record dual-control approval from a server-bound APPROVER/CERTIFIER/OWNER."""
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ALLOWED_APPROVER_ROLES,
        L4CertificationError,
    )

    enforce_project_allowlist(request, payload)
    try:
        store = await asyncio.to_thread(_resolve_ledger, request)
    except _L4LedgerUnconfiguredError:
        return _unconfigured_ledger_503_response()
    except _L4LedgerUnavailableError:
        return _ledger_unavailable_503_response()
    approver_id, approver_role = await asyncio.to_thread(
        lambda: _verify_bound_actor(request, store, payload, actor_field="approver_id")
    )
    operation_id = _non_empty_str(payload.get("operation_id"), "operation_id")
    if approver_role not in ALLOWED_APPROVER_ROLES:
        raise HTTPException(status_code=403, detail="unauthorized_approver_role")

    # W8: an approval is a statement about a *specific* payload.  Forwarding the
    # mapping (not just its digest) lets the store echo the reviewed payload back,
    # so an approver can see what they authorised instead of being asked to
    # countersign 64 hex characters.
    payload_or_sha: Any = (
        payload["payload_sha256"]
        if "payload_sha256" in payload
        else payload.get("operation_payload", payload.get("payload", {}))
    )
    certifier_raw = payload.get("certifier_actor_id")
    certifier_id = None if certifier_raw is None else str(certifier_raw)

    try:
        rec = await asyncio.to_thread(
            lambda: store.record_approval(
                operation_id,
                payload_or_sha,
                approver_id,
                certifier_actor_id=certifier_id,
            )
        )
    except L4CertificationError as exc:
        _raise_http_for_cert_error(exc)
    return dict(rec.to_dict())


@router.post(
    "/certify-operation",
    dependencies=[Depends(require_studio_caller)],
    response_model=None,
)
async def certify_operation(
    request: Request,
    payload: dict[str, object] = _JSON_BODY,
) -> dict[str, object] | JSONResponse:
    """Execute 3-phase L4 certification with server-bound RBAC and signed telemetry."""
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        ALLOWED_CERTIFIER_ROLES,
        L4CertificationError,
    )
    from nexus_ai_agent.verification.l4_canary_and_replay.wald_sprt_canary_gate import (
        verify_canary_telemetry_signature,
    )

    enforce_project_allowlist(request, payload)
    try:
        store = await asyncio.to_thread(_resolve_ledger, request)
    except _L4LedgerUnconfiguredError:
        return _unconfigured_ledger_503_response()
    except _L4LedgerUnavailableError:
        return _ledger_unavailable_503_response()
    actor_id, actor_role = await asyncio.to_thread(
        lambda: _verify_bound_actor(request, store, payload, actor_field="actor_id")
    )

    operation_id = _non_empty_str(payload.get("operation_id"), "operation_id")
    trial_count = _strict_int(payload.get("trial_count", 3), "trial_count")
    if trial_count < 1 or trial_count > 50:
        raise HTTPException(status_code=400, detail="trial_count_out_of_range")
    observations = _strict_int(payload.get("canary_observations"), "canary_observations")
    failures = _strict_int(payload.get("canary_failures"), "canary_failures")
    if observations < 0 or failures < 0 or failures > observations:
        raise HTTPException(status_code=400, detail="invalid_observation_counts")

    baseline_lat = _float_sequence(payload.get("baseline_latencies_ms"), "baseline_latencies_ms")
    canary_lat = _float_sequence(payload.get("canary_latencies_ms"), "canary_latencies_ms")
    op_payload = payload.get("operation_payload", payload.get("payload", {}))
    if not isinstance(op_payload, Mapping):
        raise HTTPException(status_code=400, detail="invalid_operation_payload")
    run_golden = payload.get("run_golden_workflow", False)
    if not isinstance(run_golden, bool):
        raise HTTPException(status_code=400, detail="invalid_run_golden_workflow")
    idem_raw = payload.get("idempotency_key")
    if idem_raw is not None and (not isinstance(idem_raw, str) or not idem_raw.strip()):
        raise HTTPException(status_code=400, detail="invalid_idempotency_key")

    # 422 (not 400) and the same body as /replay-verify & /canary-evaluate:
    # an unknown operation is a contract answer, not a malformed request.
    # Placed after the 401 (bound actor) and 400 (shape) checks and before the
    # 403 RBAC check, preserving the 401 -> 400/422 -> 403 precedence order.
    if not _is_known_operation(operation_id, store):
        return _unknown_operation_response(operation_id)

    if actor_role not in ALLOWED_CERTIFIER_ROLES:
        raise HTTPException(status_code=403, detail="unauthorized_certifier_role")

    telemetry_sig = str(
        request.headers.get("x-nexus-telemetry-signature")
        or payload.get("telemetry_signature")
        or ""
    )
    telemetry_secret = await asyncio.to_thread(resolve_telemetry_secret, store)
    if not verify_canary_telemetry_signature(
        _extract_telemetry_attestation_fields(payload),
        telemetry_sig,
        secret=telemetry_secret,
    ):
        raise HTTPException(
            status_code=403,
            detail="missing_or_forged_telemetry_signature",
        )

    sw_fail = (
        None
        if payload.get("short_window_failures") is None
        else _strict_int(payload["short_window_failures"], "short_window_failures")
    )
    sw_obs_raw = (
        payload.get("short_window_observations")
        if payload.get("short_window_observations") is not None
        else payload.get("short_window_total")
    )
    sw_obs = None if sw_obs_raw is None else _strict_int(sw_obs_raw, "short_window_observations")
    lw_fail = (
        None
        if payload.get("long_window_failures") is None
        else _strict_int(payload["long_window_failures"], "long_window_failures")
    )
    lw_obs_raw = (
        payload.get("long_window_observations")
        if payload.get("long_window_observations") is not None
        else payload.get("long_window_total")
    )
    lw_obs = None if lw_obs_raw is None else _strict_int(lw_obs_raw, "long_window_observations")
    max_stale = (
        None
        if payload.get("max_staleness_seconds") is None
        else _strict_float(payload["max_staleness_seconds"], "max_staleness_seconds")
    )
    expected_ft_raw: object = payload.get("expected_fencing_token")
    if expected_ft_raw is None and "x-nexus-expected-fencing-token" in request.headers:
        hdr_ft = request.headers["x-nexus-expected-fencing-token"].strip()
        try:
            expected_ft_raw = int(hdr_ft)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid_expected_fencing_token") from exc
    expected_ft = (
        None if expected_ft_raw is None else _strict_int(expected_ft_raw, "expected_fencing_token")
    )

    def _certify_sync() -> dict[str, object]:
        bundle = store.certify_operation(
            actor_id=actor_id,
            operation_id=operation_id,
            payload=op_payload,
            canary_observations=observations,
            canary_failures=failures,
            baseline_latencies_ms=baseline_lat,
            canary_latencies_ms=canary_lat,
            short_window_failures=sw_fail,
            short_window_observations=sw_obs,
            long_window_failures=lw_fail,
            long_window_observations=lw_obs,
            short_window_start_utc=(
                str(payload["short_window_start_utc"])
                if payload.get("short_window_start_utc") is not None
                else None
            ),
            short_window_end_utc=(
                str(payload["short_window_end_utc"])
                if payload.get("short_window_end_utc") is not None
                else None
            ),
            long_window_start_utc=(
                str(payload["long_window_start_utc"])
                if payload.get("long_window_start_utc") is not None
                else None
            ),
            long_window_end_utc=(
                str(payload["long_window_end_utc"])
                if payload.get("long_window_end_utc") is not None
                else None
            ),
            reference_now_utc=(
                str(payload["reference_now_utc"])
                if payload.get("reference_now_utc") is not None
                else None
            ),
            max_staleness_seconds=max_stale,
            trial_count=trial_count,
            run_golden_workflow=run_golden,
            idempotency_key=idem_raw,
            expected_fencing_token=expected_ft,
        )
        return {
            "bundle": bundle.to_dict(),
            "proof_registry_records": [dict(rec) for rec in bundle.export_proof_registry_records()],
        }

    try:
        return await asyncio.to_thread(_certify_sync)
    except L4CertificationError as exc:
        _raise_http_for_cert_error(exc)


@router.get("/readiness", dependencies=[Depends(require_studio_caller)], response_model=None)
async def l4_certification_readiness(request: Request) -> dict[str, object] | JSONResponse:
    """Return L4 certification ledger & keyring readiness status (F1c)."""
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        L4CertificationError,
    )

    enforce_project_allowlist(request)
    try:
        store = await asyncio.to_thread(_resolve_ledger, request)
    except _L4LedgerUnconfiguredError:
        return _unconfigured_ledger_503_response()
    except _L4LedgerUnavailableError:
        return _ledger_unavailable_503_response()

    def _probe() -> dict[str, object]:
        chain_ok, chain_errors = store.verify_hash_chain()
        if not chain_ok:
            raise L4CertificationError("; ".join(chain_errors))
        return {
            "active_key_id": store.key_id,
            "hash_chain_verified": chain_ok,
            "keyring_colocated": bool(getattr(store, "keyring_colocated", False)),
            "ready": True,
        }

    try:
        return await asyncio.to_thread(_probe)
    except L4CertificationError as exc:
        # The message can name a keyring path or a ledger invariant; the body
        # carries the fixed code and the log carries the exception.
        log_api_failure("LEDGER_INTEGRITY_ERROR", exc)
        raise HTTPException(status_code=503, detail=safe_detail("LEDGER_INTEGRITY_ERROR")) from exc
    except (OSError, sqlite3.Error) as exc:
        # W4: a keyring or ledger on a vanished/unreadable volume raises
        # OSError (or sqlite3.Error) from the read path.  That is "not ready",
        # not "server broke":
        # a readiness probe answering 500 cannot be told apart from a crash,
        # and an orchestrator would restartloop on it instead of holding.
        _log_ledger_path_failure("readiness_probe_oserror", str(store.keyring_path), exc)
        return JSONResponse(
            status_code=503,
            content={
                "detail": L4_LEDGER_UNAVAILABLE_ERROR,
                "error": L4_LEDGER_UNAVAILABLE_ERROR,
                "ready": False,
            },
        )


@router.get(
    "/surface-contracts",
    dependencies=[Depends(require_studio_caller)],
    response_model=None,
)
async def list_surface_contracts(request: Request) -> dict[str, object] | JSONResponse:
    """List ``UniversalSurfaceContractRegistry`` bindings reconstructed from ledger."""
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        L4CertificationError,
    )

    enforce_project_allowlist(request)
    try:
        store = await asyncio.to_thread(_resolve_ledger, request)
    except _L4LedgerUnconfiguredError:
        return _unconfigured_ledger_503_response()
    except _L4LedgerUnavailableError:
        return _ledger_unavailable_503_response()

    def _load_contracts() -> dict[str, object]:
        certified_ops = store.list_certified_operations()
        base = store.contract_registry
        registry = base.with_certified_operations(certified_ops) if certified_ops else base
        summary = dict(registry.summarize_maturity_tiers())
        return {
            "total_runtime_operations": len(registry.contracts),
            "catalog_only_count": len(registry.catalog_only_ids),
            "maturity_tier_summary": summary,
            "certified_l4_operations": list(certified_ops),
            "keyring_colocated": bool(getattr(store, "keyring_colocated", False)),
            "contracts": [c.to_dict() for c in registry.contracts.values()],
        }

    try:
        return await asyncio.to_thread(_load_contracts)
    except L4CertificationError as exc:
        # L4-1: a ledger verdict names rows and keyring paths; the body carries
        # the fixed code and the diagnostic goes to the server log.
        log_api_failure("surface_contracts_integrity", exc)
        raise HTTPException(status_code=500, detail=safe_detail("LEDGER_INTEGRITY_ERROR")) from exc


@router.get(
    "/bundles/{certification_id}",
    dependencies=[Depends(require_studio_caller)],
    response_model=None,
)
async def get_certification_bundle(
    certification_id: str,
    request: Request,
) -> dict[str, object] | JSONResponse:
    """Retrieve a persisted certification bundle and verify its keyring & hash chain."""
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        L4CertificationError,
    )

    enforce_project_allowlist(request)
    try:
        store = await asyncio.to_thread(_resolve_ledger, request)
    except _L4LedgerUnconfiguredError:
        return _unconfigured_ledger_503_response()
    except _L4LedgerUnavailableError:
        return _ledger_unavailable_503_response()

    def _fetch() -> dict[str, object] | None:
        bundle = store.get_bundle(certification_id)
        if bundle is None:
            return None
        sig_ok = store.verify_bundle_signature(bundle)
        chain_ok, chain_errors = store.verify_hash_chain()
        return {
            "bundle": bundle.to_dict(),
            "signature_verified": sig_ok,
            "hash_chain_verified": chain_ok,
            "hash_chain_errors": list(chain_errors),
        }

    try:
        found = await asyncio.to_thread(_fetch)
    except L4CertificationError as exc:
        log_api_failure("certification_bundle_integrity", exc)
        raise HTTPException(status_code=409, detail=safe_detail("LEDGER_INTEGRITY_ERROR")) from exc
    if found is None:
        raise HTTPException(status_code=404, detail="bundle_not_found")
    return found


router.add_api_route(
    "/editorial/allen-closure",
    editorial_allen_closure,
    methods=["POST"],
    dependencies=[Depends(require_studio_caller)],
)
router.add_api_route(
    "/editorial/trim",
    editorial_trim,
    methods=["POST"],
    dependencies=[Depends(require_studio_caller)],
)


def install_l4_certification_routes(app: FastAPI) -> None:
    """Mount the L4 canary certification & Allen editorial router on ``app``."""
    app.include_router(router)


__all__ = [
    "ENV_ACTOR_BINDING_SECRET",
    "ENV_L4_CERT_LEDGER_DB",
    "ENV_TELEMETRY_HMAC_SECRET",
    "approve_operation",
    "canary_evaluate",
    "certify_operation",
    "derive_studio_caller_id",
    "editorial_allen_closure",
    "editorial_trim",
    "get_certification_bundle",
    "install_l4_certification_routes",
    "issue_actor_binding_signature",
    "list_surface_contracts",
    "replay_verify",
    "reset_ledger_cache",
    "resolve_actor_binding_secret",
    "resolve_telemetry_secret",
    "router",
    "sign_certification_telemetry_payload",
    "verify_actor_binding_signature",
]
