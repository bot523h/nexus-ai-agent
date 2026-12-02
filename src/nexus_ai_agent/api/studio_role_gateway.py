"""Studio role-elevation gateway: a dedicated key, a bounded assertion, a nonce ledger.

Why this module exists
----------------------
PR #378 bound the Studio caller's role to the *server*
(``NEXUS_STUDIO_CALLER_ROLE`` / ``NEXUS_STUDIO_ACTOR_ROLES_JSON``) and allowed an
HMAC header to raise it.  The secret for that HMAC fell back to
``NEXUS_DASHBOARD_TOKEN`` — the one credential every Studio client already
holds.  A privilege boundary whose signing key is handed to the parties it is
supposed to constrain is not a boundary: any token holder could mint
``studio_admin``.  This module replaces that scheme.

The trust model, in four sentences
----------------------------------
1. **Default is operator-only.**  With no ``NEXUS_STUDIO_GATEWAY_ROLE_KEY``
   configured, :func:`authorize_role_elevation` returns ``None``: every
   ``X-Studio-Role-Signature`` is ignored, and the only roles that exist are the
   ones the deployment binds server-side.  Elevation is *impossible*, not
   merely hard.
2. **One dedicated key, held by one trusted gateway.**  The key is read from the
   environment, must be at least :data:`MIN_KEY_BYTES` bytes with at least
   :data:`MIN_DISTINCT_KEY_BYTES` distinct byte values, and is compared with
   :func:`hmac.compare_digest` against every other secret this deployment
   configures.  A key that equals the Studio token (or any other configured
   secret) is a *configuration error*: the surface answers ``503`` with a stable
   code and never serves an elevated request.
3. **An assertion is a single-use, short-lived capability.**  It is an
   HMAC-SHA256 over the RFC 8785 (JCS) canonical bytes of
   ``{"actor_id", "aud", "exp", "iat", "nonce", "role"}``; the audience is
   pinned, the window may not exceed :data:`MAX_ASSERTION_LIFETIME_SECONDS`,
   the issue time may not lead the server clock by more than
   :data:`MAX_CLOCK_SKEW_SECONDS`, the actor must be the actor of the request,
   and the nonce may be spent exactly once.
4. **The grant is re-verified inside the write lock.**  Before the nonce is even
   looked up, :func:`commit_role_assertion` opens ``BEGIN IMMEDIATE`` and
   re-reads the actor's row: an actor deactivated between request parsing and
   the transaction is refused (Invariant 17).  The elevation applies to that one
   request and is never cached.

Replay cache: durable, not in-memory
------------------------------------
The nonce ledger is a table in the Studio SQLite store, not a process-local
set.  Three reasons, in order of weight: a process restart must not re-open a
window for a captured assertion; a deployment that runs more than one worker
must not let the same assertion be spent once per worker; and SQLite's
``BEGIN IMMEDIATE`` gives the check-and-spend the atomicity a dictionary cannot.
It is bounded by construction — every row carries ``expires_at_ns`` and each
transaction first deletes the rows that have passed it, so the table holds at
most the assertions issued in the last :data:`MAX_ASSERTION_LIFETIME_SECONDS`
seconds.  Forgetting a nonce is safe precisely because the assertion that
carried it is, at that point, already refused by the expiry check.

Secret hygiene
--------------
:class:`GatewayRoleKey` redacts its material in ``repr``/``str`` and exposes only
a truncated, domain-separated fingerprint for rotation bookkeeping.  No error
detail, log line or response body in this module ever contains the key, the
signature or the raw assertion.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
import sqlite3
import tempfile
import time
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Final

from fastapi import HTTPException

#: Canonical Studio roles, lowest privilege first.  The scale is fixed in the
#: server; a request can never introduce a role.
STUDIO_ROLES: Final[tuple[str, ...]] = ("studio_viewer", "studio_operator", "studio_admin")
#: Accepted spellings -> canonical role.
ROLE_ALIASES: Final[dict[str, str]] = {
    "viewer": "studio_viewer",
    "studio_viewer": "studio_viewer",
    "operator": "studio_operator",
    "studio_operator": "studio_operator",
    "admin": "studio_admin",
    "studio_admin": "studio_admin",
}

#: Environment variable holding the dedicated gateway key (operator-only when unset).
GATEWAY_KEY_ENV: Final = "NEXUS_STUDIO_GATEWAY_ROLE_KEY"
#: Environment variable overriding the gateway's SQLite store.
GATEWAY_STORE_ENV: Final = "NEXUS_STUDIO_ROLE_GATEWAY_DB"
#: The only audience this deployment accepts.
ASSERTION_AUDIENCE: Final = "nexus-studio"
#: Wire format version of ``X-Studio-Role-Signature`` (``v2.<payload>.<mac>``).
ASSERTION_VERSION: Final = "v2"
#: Longest assertion validity window, in seconds.
MAX_ASSERTION_LIFETIME_SECONDS: Final = 300
#: Largest accepted lead of ``iat`` over the server clock, in seconds.
MAX_CLOCK_SKEW_SECONDS: Final = 30
#: Key floor: bytes, and distinct byte values (the signing-key rule of PR #378).
MIN_KEY_BYTES: Final = 32
MIN_DISTINCT_KEY_BYTES: Final = 16
#: Actor statuses the directory understands; only ACTIVE may hold an elevation.
ACTOR_STATUSES: Final[frozenset[str]] = frozenset({"ACTIVE", "SUSPENDED", "REVOKED"})
ACTIVE_STATUS: Final = "ACTIVE"

#: Stable machine-readable codes.  Every refusal detail is ``"<code>: <prose>"``
#: so an operator can alert on the code while the prose stays free to improve.
CODE_KEY_TOO_SHORT: Final = "studio_role_gateway_key_too_short"
CODE_KEY_LOW_ENTROPY: Final = "studio_role_gateway_key_low_entropy"
CODE_KEY_REUSES_SECRET: Final = "studio_role_gateway_key_reuses_a_configured_secret"
CODE_SECRET_AUDIT_UNAVAILABLE: Final = "studio_role_gateway_secret_audit_unavailable"
CODE_CANONICALIZATION_UNAVAILABLE: Final = "studio_role_gateway_canonicalization_unavailable"
CODE_ASSERTION_MALFORMED: Final = "studio_role_assertion_malformed"
CODE_ASSERTION_NOT_CANONICAL: Final = "studio_role_assertion_not_canonical"
CODE_SIGNATURE_INVALID: Final = "studio_role_assertion_signature_invalid"
CODE_AUDIENCE_MISMATCH: Final = "studio_role_assertion_audience_mismatch"
CODE_WINDOW_INVALID: Final = "studio_role_assertion_window_invalid"
CODE_WINDOW_TOO_LONG: Final = "studio_role_assertion_window_too_long"
CODE_EXPIRED: Final = "studio_role_assertion_expired"
CODE_ISSUED_IN_FUTURE: Final = "studio_role_assertion_issued_in_the_future"
CODE_ACTOR_MISMATCH: Final = "studio_role_assertion_actor_mismatch"
CODE_UNKNOWN_ROLE: Final = "studio_role_assertion_unknown_role"
CODE_REPLAYED: Final = "studio_role_assertion_replayed"
CODE_ACTOR_NOT_PROVISIONED: Final = "studio_role_gateway_actor_not_provisioned"
CODE_ACTOR_NOT_ACTIVE: Final = "studio_role_gateway_actor_not_active"
CODE_ACTOR_ROLE_MISMATCH: Final = "studio_role_gateway_actor_role_mismatch"

_FINGERPRINT_LABEL: Final = b"nexus.studio.gateway.key.fingerprint.v1"
_NONCE_PATTERN: Final = re.compile(r"\A[A-Za-z0-9_-]{16,128}\Z")
_ASSERTION_FIELDS: Final[frozenset[str]] = frozenset(
    {"actor_id", "aud", "exp", "iat", "nonce", "role"}
)
#: Other secrets a deployment configures through the environment.  The gateway
#: key must differ from every one of them: sharing a key re-creates exactly the
#: flaw this module exists to close.
_SECRET_ENV_NAMES: Final[tuple[str, ...]] = (
    "NEXUS_DASHBOARD_TOKEN",
    "NEXUS_WEBHOOK_SECRET",
    "WEBHOOK_SECRET",
    "NEXUS_STUDIO_ROLE_SIGNING_KEY",
    "NEXUS_WORKBENCH_PASSPORT_KEY",
    "TELEGRAM_BOT_TOKEN",
    "NEXUS_TELEGRAM_BOT_TOKEN",
)
_NS_PER_SECOND: Final = 1_000_000_000


def _config_error(code: str, prose: str) -> HTTPException:
    """A deployment-configuration refusal: fail closed with ``503``."""
    return HTTPException(status_code=503, detail=f"{code}: {prose}")


def _malformed(code: str, prose: str) -> HTTPException:
    """A syntactically broken assertion: ``400`` before any authorization work."""
    return HTTPException(status_code=400, detail=f"{code}: {prose}")


def _unprocessable(code: str, prose: str) -> HTTPException:
    """A well-formed assertion this server cannot process (window/audience)."""
    return HTTPException(status_code=422, detail=f"{code}: {prose}")


def _forbidden(code: str, prose: str) -> HTTPException:
    """An authenticated caller whose assertion does not grant what it claims."""
    return HTTPException(status_code=403, detail=f"{code}: {prose}")


@dataclass(frozen=True, repr=False)
class GatewayRoleKey:
    """Validated gateway key material that never renders itself.

    ``repr``/``str`` print a truncated, domain-separated fingerprint instead of
    the key: a fingerprint is enough to tell two keys apart during a rotation
    and reveals nothing usable, while a logged key is a breach.
    """

    material: bytes

    @property
    def fingerprint(self) -> str:
        """Domain-separated, truncated SHA-256 of the key (rotation bookkeeping)."""
        return hashlib.sha256(_FINGERPRINT_LABEL + self.material).hexdigest()[:16]

    def sign(self, payload: bytes) -> str:
        """HMAC-SHA256 of ``payload`` as lowercase hex."""
        return hmac.new(self.material, payload, hashlib.sha256).hexdigest()

    def __repr__(self) -> str:
        return (
            f"GatewayRoleKey(fingerprint={self.fingerprint!r}, "
            f"bytes={len(self.material)}, material='[redacted]')"
        )

    def __str__(self) -> str:
        return self.__repr__()


@dataclass(frozen=True)
class RoleAssertion:
    """One single-use elevation grant issued by the trusted gateway."""

    actor_id: str
    role: str
    issued_at: int
    expires_at: int
    nonce: str
    audience: str = ASSERTION_AUDIENCE

    def payload(self) -> dict[str, Any]:
        """The exact claim set that gets canonicalized and signed."""
        return {
            "actor_id": self.actor_id,
            "aud": self.audience,
            "exp": self.expires_at,
            "iat": self.issued_at,
            "nonce": self.nonce,
            "role": self.role,
        }

    def canonical_bytes(self) -> bytes:
        """RFC 8785 (JCS) canonical UTF-8 bytes of :meth:`payload`."""
        return canonical_assertion_bytes(self.payload())


def canonical_assertion_bytes(payload: dict[str, Any]) -> bytes:
    """RFC 8785 canonical bytes, or ``503`` when the canonicalizer is absent.

    The versioned surface (``provenance.canonicalization``) is the repository's
    one blessed entry point for JCS bytes — ``tests/architecture/
    test_jcs_legacy_isolation.py`` keeps the raw ``provenance.jcs`` module
    private to it.  The underlying ``rfc8785`` import is lazy so
    dependency-light lanes can still import this module; a deployment that
    wants elevation must be able to canonicalize, so an absent canonicalizer is
    a configuration error rather than a silently different byte string.
    """
    from nexus_ai_agent.provenance import canonicalization

    try:
        return canonicalization.canonical_bytes(
            payload, canonicalization.CanonicalizationScheme.JCS_RFC8785_V2
        )
    except (TypeError, ValueError) as exc:
        raise _config_error(
            CODE_CANONICALIZATION_UNAVAILABLE,
            "RFC 8785 canonicalization is unavailable; role elevation is refused",
        ) from exc


def _configured_secrets() -> tuple[tuple[str, bytes], ...]:
    """Every other secret this deployment configures, named for the error detail.

    Unreadable settings are a refusal, not a pass: without them the gateway
    cannot prove its key differs from the Studio token, and an unproven
    separation is exactly the flaw being fixed.
    """
    secrets: list[tuple[str, bytes]] = []
    for name in _SECRET_ENV_NAMES:
        value = os.environ.get(name, "").strip()
        if value:
            secrets.append((name, value.encode("utf-8")))
    try:
        from nexus_ai_agent.config.settings import get_settings

        settings = get_settings()
        named = (
            ("NEXUS_DASHBOARD_TOKEN", settings.api_dashboard_token),
            ("NEXUS_WEBHOOK_SECRET", settings.webhook_secret),
            ("TELEGRAM_BOT_TOKEN", settings.telegram_bot_token),
        )
    except HTTPException:  # pragma: no cover - defensive: settings raise no HTTP
        raise
    except Exception as exc:  # noqa: BLE001 - any settings failure is fail-closed
        raise _config_error(
            CODE_SECRET_AUDIT_UNAVAILABLE,
            "the deployment's other secrets cannot be read, so the gateway key "
            "cannot be proven distinct from them",
        ) from exc
    for setting_name, setting_value in named:
        if isinstance(setting_value, str) and setting_value.strip():
            secrets.append((setting_name, setting_value.strip().encode("utf-8")))
    return tuple(secrets)


def load_gateway_role_key() -> GatewayRoleKey | None:
    """The validated gateway key, or ``None`` when the deployment configures none.

    ``None`` is the *default* posture: assertions are ignored and no request can
    be elevated.  A configured-but-unsafe key never degrades to that posture —
    it raises ``503`` so a misconfiguration can never look like "no elevation
    today" to an operator reading the logs.
    """
    raw = os.environ.get(GATEWAY_KEY_ENV, "").strip()
    if not raw:
        return None
    material = raw.encode("utf-8")
    if len(material) < MIN_KEY_BYTES:
        raise _config_error(
            CODE_KEY_TOO_SHORT,
            f"{GATEWAY_KEY_ENV} must be at least {MIN_KEY_BYTES} bytes",
        )
    if len(set(material)) < MIN_DISTINCT_KEY_BYTES:
        raise _config_error(
            CODE_KEY_LOW_ENTROPY,
            f"{GATEWAY_KEY_ENV} must contain at least {MIN_DISTINCT_KEY_BYTES} "
            "distinct byte values",
        )
    for name, other in _configured_secrets():
        if hmac.compare_digest(material, other):
            raise _config_error(
                CODE_KEY_REUSES_SECRET,
                f"{GATEWAY_KEY_ENV} must not equal {name}; a shared secret lets "
                "every holder of that secret mint any role",
            )
    return GatewayRoleKey(material)


def _b64encode(payload: bytes) -> str:
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _b64decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def encode_role_assertion(key: GatewayRoleKey, assertion: RoleAssertion) -> str:
    """Build the ``X-Studio-Role-Signature`` value for ``assertion``.

    This is the *gateway* side of the protocol.  It lives here so the production
    verifier and the issuer canonicalize and sign exactly the same bytes.
    """
    payload = assertion.canonical_bytes()
    return f"{ASSERTION_VERSION}.{_b64encode(payload)}.{key.sign(payload)}"


def _require_str(payload: dict[str, Any], field: str) -> str:
    value = payload[field]
    if not isinstance(value, str) or not value.strip():
        raise _malformed(CODE_ASSERTION_MALFORMED, f"{field!r} must be a non-empty string")
    return value


def _require_int(payload: dict[str, Any], field: str) -> int:
    value = payload[field]
    if isinstance(value, bool) or not isinstance(value, int):
        raise _malformed(CODE_ASSERTION_MALFORMED, f"{field!r} must be an integer")
    return value


def decode_role_assertion(raw: str) -> tuple[RoleAssertion, bytes, str]:
    """Structural decode of the header value: ``400`` on anything malformed.

    Returns the assertion, the canonical bytes the MAC must cover, and the MAC
    the caller presented.  Nothing here is trusted: the signature is checked by
    :func:`verify_role_assertion` *after* the structure is known to be sound, so
    a malformed request is a ``400`` rather than an opaque ``403``.  The raw
    value is never echoed into an error.
    """
    parts = raw.strip().split(".")
    if len(parts) != 3:
        raise _malformed(
            CODE_ASSERTION_MALFORMED,
            f"expected '{ASSERTION_VERSION}.<payload>.<mac>', got {len(parts)} segment(s)",
        )
    version, encoded, mac = parts
    if version != ASSERTION_VERSION:
        raise _malformed(
            CODE_ASSERTION_MALFORMED,
            f"unsupported assertion version; this deployment speaks {ASSERTION_VERSION!r}",
        )
    try:
        payload_bytes = _b64decode(encoded)
    except (binascii.Error, ValueError) as exc:
        raise _malformed(CODE_ASSERTION_MALFORMED, "the payload segment is not base64url") from exc
    try:
        decoded = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _malformed(CODE_ASSERTION_MALFORMED, "the payload segment is not JSON") from exc
    if not isinstance(decoded, dict):
        raise _malformed(CODE_ASSERTION_MALFORMED, "the payload must be a JSON object")
    if set(decoded) != _ASSERTION_FIELDS:
        raise _malformed(
            CODE_ASSERTION_MALFORMED,
            f"the payload must carry exactly {sorted(_ASSERTION_FIELDS)}",
        )
    assertion = RoleAssertion(
        actor_id=_require_str(decoded, "actor_id"),
        role=_require_str(decoded, "role"),
        issued_at=_require_int(decoded, "iat"),
        expires_at=_require_int(decoded, "exp"),
        nonce=_require_str(decoded, "nonce"),
        audience=_require_str(decoded, "aud"),
    )
    if _NONCE_PATTERN.match(assertion.nonce) is None:
        raise _malformed(
            CODE_ASSERTION_MALFORMED,
            "'nonce' must be 16-128 characters of [A-Za-z0-9_-]",
        )
    if not isinstance(mac, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", mac):
        raise _malformed(CODE_ASSERTION_MALFORMED, "the MAC segment is not 64 hex characters")
    canonical = assertion.canonical_bytes()
    if canonical != payload_bytes:
        raise _malformed(
            CODE_ASSERTION_NOT_CANONICAL,
            "the payload is not its RFC 8785 canonical form",
        )
    return assertion, canonical, mac.lower()


def clock_now() -> Fraction:
    """The wall clock as an exact rational number of seconds.

    ``time.time()`` is a binary64 approximation; a boundary such as
    ``exp - iat > 300`` deserves exact arithmetic, so the nanosecond clock is
    carried as a :class:`fractions.Fraction` and compared against integer claims
    without ever rounding.
    """
    return Fraction(time.time_ns(), _NS_PER_SECOND)


def verify_role_assertion(
    raw: str,
    *,
    actor_id: str,
    key: GatewayRoleKey,
    now: Fraction,
) -> RoleAssertion:
    """Authenticate and bound-check one assertion (no I/O, no replay state).

    Order is the API's status order: structure (``400``) before authenticity
    (``403``), then the claims this server cannot process (``422``), then the
    authorization facts (``403``).
    """
    assertion, canonical, mac = decode_role_assertion(raw)
    if not hmac.compare_digest(key.sign(canonical), mac):
        raise _forbidden(
            CODE_SIGNATURE_INVALID,
            "the role assertion is not signed by this deployment's gateway key",
        )
    if assertion.audience != ASSERTION_AUDIENCE:
        raise _unprocessable(
            CODE_AUDIENCE_MISMATCH,
            f"the assertion is addressed to another audience; expected {ASSERTION_AUDIENCE!r}",
        )
    window = assertion.expires_at - assertion.issued_at
    if window <= 0:
        raise _unprocessable(CODE_WINDOW_INVALID, "'exp' must be strictly after 'iat'")
    if window > MAX_ASSERTION_LIFETIME_SECONDS:
        raise _unprocessable(
            CODE_WINDOW_TOO_LONG,
            f"the validity window must not exceed {MAX_ASSERTION_LIFETIME_SECONDS} seconds",
        )
    if now > Fraction(assertion.expires_at):
        raise _unprocessable(CODE_EXPIRED, "the role assertion has expired")
    if Fraction(assertion.issued_at) > now + MAX_CLOCK_SKEW_SECONDS:
        raise _unprocessable(
            CODE_ISSUED_IN_FUTURE,
            f"'iat' leads this server by more than {MAX_CLOCK_SKEW_SECONDS} seconds",
        )
    if assertion.actor_id != actor_id:
        raise _forbidden(
            CODE_ACTOR_MISMATCH,
            "the assertion was issued for another actor",
        )
    if assertion.role not in STUDIO_ROLES:
        raise _forbidden(CODE_UNKNOWN_ROLE, f"unknown Studio role {assertion.role!r}")
    return assertion


def gateway_store_path(store_path: str | None = None) -> str:
    """Where the actor directory and the nonce ledger live.

    ``NEXUS_STUDIO_ROLE_GATEWAY_DB`` wins; otherwise the store sits beside the
    workbench ledger so one deployment keeps one state directory.
    """
    if store_path:
        return store_path
    configured = os.environ.get(GATEWAY_STORE_ENV, "").strip()
    if configured:
        return configured
    ledger = os.environ.get("NEXUS_WORKBENCH_LEDGER", "").strip()
    if ledger and ledger != ":memory:":
        return str(Path(ledger).parent / "studio_role_gateway.db")
    return str(Path(tempfile.gettempdir()) / "nexus-workbench" / "studio_role_gateway.db")


def _connect(store_path: str) -> sqlite3.Connection:
    """Open the gateway store with explicit transactions and the schema in place."""
    if store_path != ":memory:":
        Path(store_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(store_path, isolation_level=None, timeout=30.0)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS studio_gateway_actors ("
        "actor_id TEXT PRIMARY KEY, role TEXT NOT NULL, status TEXT NOT NULL, "
        "updated_at_ns INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS studio_gateway_nonces ("
        "nonce TEXT PRIMARY KEY, actor_id TEXT NOT NULL, expires_at_ns INTEGER NOT NULL)"
    )
    return conn


def register_gateway_actor(
    actor_id: str,
    *,
    role: str,
    status: str = ACTIVE_STATUS,
    store_path: str | None = None,
) -> None:
    """Provision (or update) one elevation-eligible actor.

    The directory is deployment state, not request state: only an operator or
    the trusted gateway's own provisioning path writes it.  An assertion can
    never create a row, so a leaked key alone cannot invent a principal.
    """
    canonical = ROLE_ALIASES.get(role.strip().lower()) if role.strip() else None
    if canonical is None:
        raise ValueError(f"unknown Studio role: {role!r}")
    if status not in ACTOR_STATUSES:
        raise ValueError(f"unknown actor status: {status!r}")
    if not actor_id.strip():
        raise ValueError("actor_id must be a non-empty string")
    conn = _connect(gateway_store_path(store_path))
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "INSERT INTO studio_gateway_actors (actor_id, role, status, updated_at_ns) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(actor_id) DO UPDATE SET "
                "role = excluded.role, status = excluded.status, "
                "updated_at_ns = excluded.updated_at_ns",
                (actor_id, canonical, status, time.time_ns()),
            )
            conn.execute("COMMIT")
        except BaseException:  # pragma: no cover - defensive rollback
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def set_gateway_actor_status(
    actor_id: str,
    status: str,
    *,
    store_path: str | None = None,
) -> None:
    """Deactivate (or reinstate) one actor; the next transaction sees it."""
    if status not in ACTOR_STATUSES:
        raise ValueError(f"unknown actor status: {status!r}")
    conn = _connect(gateway_store_path(store_path))
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(
                "UPDATE studio_gateway_actors SET status = ?, updated_at_ns = ? WHERE actor_id = ?",
                (status, time.time_ns(), actor_id),
            )
            conn.execute("COMMIT")
        except BaseException:  # pragma: no cover - defensive rollback
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def commit_role_assertion(
    assertion: RoleAssertion,
    *,
    now: Fraction,
    store_path: str | None = None,
) -> str:
    """Spend the assertion inside ``BEGIN IMMEDIATE`` and return the granted role.

    Invariant 17: the actor's row is re-read *inside* the write lock and must be
    ACTIVE with exactly the asserted role — an actor deactivated after the
    request was parsed is refused here, where the decision is serialized against
    every other writer.  The replay lookup happens only after that re-check, so a
    refused actor never consumes its nonce and a stolen assertion gains nothing
    from racing a deactivation.
    """
    now_ns = int(now * _NS_PER_SECOND)
    conn = _connect(gateway_store_path(store_path))
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT role, status FROM studio_gateway_actors WHERE actor_id = ?",
                (assertion.actor_id,),
            ).fetchone()
            if row is None:
                raise _forbidden(
                    CODE_ACTOR_NOT_PROVISIONED,
                    "the actor has no entry in the Studio gateway directory",
                )
            if str(row[1]) != ACTIVE_STATUS:
                raise _forbidden(
                    CODE_ACTOR_NOT_ACTIVE,
                    "the actor is not ACTIVE in the Studio gateway directory",
                )
            if str(row[0]) != assertion.role:
                raise _forbidden(
                    CODE_ACTOR_ROLE_MISMATCH,
                    "the directory does not grant the asserted role to this actor",
                )
            conn.execute(
                "DELETE FROM studio_gateway_nonces WHERE expires_at_ns <= ?",
                (now_ns,),
            )
            try:
                conn.execute(
                    "INSERT INTO studio_gateway_nonces (nonce, actor_id, expires_at_ns) "
                    "VALUES (?, ?, ?)",
                    (assertion.nonce, assertion.actor_id, assertion.expires_at * _NS_PER_SECOND),
                )
            except sqlite3.IntegrityError as exc:
                raise _forbidden(
                    CODE_REPLAYED,
                    "this role assertion has already been spent",
                ) from exc
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
    return assertion.role


def authorize_role_elevation(
    raw_assertion: str | None,
    *,
    actor_id: str,
    now: Fraction | None = None,
    store_path: str | None = None,
) -> str | None:
    """The role this request may be elevated to, or ``None`` for no elevation.

    ``None`` means "the deployment runs operator-only": either no gateway key is
    configured (so an assertion is ignored outright) or the caller sent none.
    Every other outcome is an exception with the status the API contract
    prescribes.
    """
    key = load_gateway_role_key()
    if key is None:
        return None
    if raw_assertion is None or not raw_assertion.strip():
        return None
    moment = clock_now() if now is None else now
    assertion = verify_role_assertion(raw_assertion, actor_id=actor_id, key=key, now=moment)
    return commit_role_assertion(assertion, now=moment, store_path=store_path)
