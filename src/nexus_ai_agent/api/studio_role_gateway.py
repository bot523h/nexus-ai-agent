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

The trust model, in five sentences
----------------------------------
1. **Default is operator-only.**  With no ``NEXUS_STUDIO_GATEWAY_ROLE_KEY``
   configured, :func:`authorize_role_elevation` returns ``None``: every
   ``X-Studio-Role-Signature`` is ignored, and the only roles that exist are the
   ones the deployment binds server-side.  Elevation is *impossible*, not
   merely hard.
2. **One dedicated key, held by one trusted gateway.**  The key is read from the
   environment, must be at least :data:`MIN_KEY_BYTES` bytes with at least
   :data:`MIN_DISTINCT_KEY_BYTES` distinct byte values, and is compared with
   :func:`hmac.compare_digest` against *every* other secret this deployment
   configures — the curated list in :data:`_SECRET_ENV_NAMES`, every environment
   variable whose name ends in ``_TOKEN``/``_SECRET``/``_KEY``/``_PASSWORD``, and
   every secret-shaped field of :class:`~nexus_ai_agent.config.settings.Settings`.
   A key that equals any of them is a *configuration error*: the surface answers
   ``503`` with a stable code and never serves an elevated request.
3. **An assertion is a single-use, short-lived capability.**  It is an
   HMAC-SHA256 over the RFC 8785 (JCS) canonical bytes of
   ``{"actor_id", "aud", "exp", "iat", "nonce", "role"}``; the audience is
   pinned, the window may not exceed :data:`MAX_ASSERTION_LIFETIME_SECONDS`,
   the acceptance predicate is the integer-nanosecond one in
   :func:`enforce_validity_window`, the actor is the one the *assertion* names
   (never a request body field), and the nonce may be spent exactly once.
4. **The grant is decided inside the write lock.**  :func:`commit_role_assertion`
   opens ``BEGIN IMMEDIATE``, then — and only then — reads the clock, refuses a
   clock that has rolled back behind the persisted high-water mark, re-checks
   the validity window against that post-lock time, and re-reads the actor's
   directory row (Invariant 17).  Only after all of that is the nonce looked up
   and spent, so a refused request never burns its nonce.
5. **The store is durable or there is no elevation.**  The nonce ledger and the
   actor directory live in one operator-configured SQLite file
   (``NEXUS_STUDIO_ROLE_GATEWAY_DB``).  There is no temporary-directory default
   and ``:memory:`` is refused: a replay cache that a restart or a second worker
   can forget is not a replay cache.

Time is integer nanoseconds
---------------------------
Every instant in this module is an ``int`` of nanoseconds taken from
:func:`time.time_ns`; no boundary is ever decided in binary64.  Acceptance and
pruning share one skew constant (:data:`CLOCK_SKEW_NS`) so a nonce row always
outlives the last instant at which its assertion is acceptable:

* accept iff ``iat_ns <= now_ns + CLOCK_SKEW_NS and now_ns < exp_ns + CLOCK_SKEW_NS``
* purge  iff ``expires_at_ns + CLOCK_SKEW_NS <= now_ns``

Retention follows from those two lines: an assertion validated at ``T`` may be
issued up to :data:`MAX_CLOCK_SKEW_SECONDS` ahead and live
:data:`MAX_ASSERTION_LIFETIME_SECONDS`, and its row is pruned one skew after
``exp`` — so a row persists at most 360 seconds after the validation that
created it.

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
import time
from collections.abc import Callable
from dataclasses import dataclass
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
#: Environment variable naming the gateway's SQLite store.  There is no default.
GATEWAY_STORE_ENV: Final = "NEXUS_STUDIO_ROLE_GATEWAY_DB"
#: The only audience this deployment accepts.
ASSERTION_AUDIENCE: Final = "nexus-studio"
#: Wire format version of ``X-Studio-Role-Signature`` (``v2.<payload>.<mac>``).
ASSERTION_VERSION: Final = "v2"
#: Longest assertion validity window, in seconds.
MAX_ASSERTION_LIFETIME_SECONDS: Final = 300
#: Largest accepted lead of ``iat`` over the server clock, in seconds.
MAX_CLOCK_SKEW_SECONDS: Final = 30
#: Longest header value accepted before parsing (bounds integer-digit attacks).
MAX_ASSERTION_CHARS: Final = 4096
#: Key floor: bytes, and distinct byte values (the signing-key rule of PR #378).
MIN_KEY_BYTES: Final = 32
MIN_DISTINCT_KEY_BYTES: Final = 16
#: Actor statuses the directory understands; only ACTIVE may hold an elevation.
ACTOR_STATUSES: Final[frozenset[str]] = frozenset({"ACTIVE", "SUSPENDED", "REVOKED"})
ACTIVE_STATUS: Final = "ACTIVE"

_NS_PER_SECOND: Final = 1_000_000_000
#: The ONE skew constant: it widens acceptance and delays pruning by the same
#: amount, which is what keeps a spent nonce on disk for as long as the
#: assertion that carried it can still be accepted.
CLOCK_SKEW_NS: Final = MAX_CLOCK_SKEW_SECONDS * _NS_PER_SECOND
MAX_ASSERTION_LIFETIME_NS: Final = MAX_ASSERTION_LIFETIME_SECONDS * _NS_PER_SECOND
#: How far the wall clock may fall behind the persisted high-water mark before
#: the gateway treats it as a rollback and fails closed (1 second).
CLOCK_ROLLBACK_TOLERANCE_NS: Final = 1_000_000_000

#: Stable machine-readable codes.  Every refusal detail is ``"<code>: <prose>"``
#: so an operator can alert on the code while the prose stays free to improve.
CODE_KEY_TOO_SHORT: Final = "studio_role_gateway_key_too_short"
CODE_KEY_LOW_ENTROPY: Final = "studio_role_gateway_key_low_entropy"
CODE_KEY_REUSES_SECRET: Final = "studio_role_gateway_key_reuses_a_configured_secret"
CODE_SECRET_AUDIT_UNAVAILABLE: Final = "studio_role_gateway_secret_audit_unavailable"
CODE_CANONICALIZATION_UNAVAILABLE: Final = "studio_role_gateway_canonicalization_unavailable"
CODE_STORE_UNCONFIGURED: Final = "studio_role_gateway_nonce_store_unconfigured"
CODE_STORE_NOT_DURABLE: Final = "studio_role_gateway_nonce_store_not_durable"
CODE_CLOCK_ROLLBACK: Final = "studio_role_gateway_clock_rollback_detected"
CODE_ASSERTION_MALFORMED: Final = "studio_role_assertion_malformed"
CODE_ASSERTION_NOT_CANONICAL: Final = "studio_role_assertion_not_canonical"
CODE_ASSERTION_UNREPRESENTABLE: Final = "studio_role_assertion_unrepresentable"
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
_B64URL_PATTERN: Final = re.compile(r"\A[A-Za-z0-9_-]*\Z")
_HEX_MAC_PATTERN: Final = re.compile(r"\A[0-9a-fA-F]{64}\Z")
_ASSERTION_FIELDS: Final[frozenset[str]] = frozenset(
    {"actor_id", "aud", "exp", "iat", "nonce", "role"}
)
#: Every secret this repository names in an environment variable (grep of
#: ``src/nexus_ai_agent`` for ``*_TOKEN|*_SECRET|*_KEY|*_PASSWORD``).  The
#: gateway key must differ from every one of them: sharing a key re-creates
#: exactly the flaw this module exists to close.
_SECRET_ENV_NAMES: Final[tuple[str, ...]] = (
    "AWS_SECRET_ACCESS_KEY",
    "B2_APPLICATION_KEY",
    "DROPBOX_TOKEN",
    "ENV_SIGNING_KEY",
    "GDRIVE_BEARER_TOKEN",
    "GEMINI_API_KEY",
    "GITHUB_TOKEN",
    "GROQ_API_KEY",
    "HUGGINGFACE_TOKEN",
    "INTERNXT_TOKEN",
    "LANGSMITH_API_KEY",
    "NEWS_API_KEY",
    "NEXUS_API_HMAC_KEY",
    "NEXUS_B2_APPLICATION_KEY",
    "NEXUS_BACKUP_ENCRYPTION_KEY",
    "NEXUS_CREATIVE_GEMINI_API_KEY",
    "NEXUS_DASHBOARD_TOKEN",
    "NEXUS_DROPBOX_TOKEN",
    "NEXUS_GDRIVE_BEARER_TOKEN",
    "NEXUS_GEMINI_API_KEY",
    "NEXUS_GITHUB_TOKEN",
    "NEXUS_GROQ_API_KEY",
    "NEXUS_HUGGINGFACE_TOKEN",
    "NEXUS_INTERNXT_TOKEN",
    "NEXUS_LEDGER_ANCHOR_HMAC_KEY",
    "NEXUS_NEON_STORAGE_SECRET_ACCESS_KEY",
    "NEXUS_NEWS_API_KEY",
    "NEXUS_OPENROUTER_API_KEY",
    "NEXUS_PCLOUD_TOKEN",
    "NEXUS_PHOTOREAL_HMAC_KEY",
    "NEXUS_R2_SECRET_ACCESS_KEY",
    "NEXUS_RESOURCE_PACK_PUBLIC_KEY",
    "NEXUS_SIGNING_KEY",
    "NEXUS_STUDIO_ROLE_SIGNING_KEY",
    "NEXUS_STUDIO_SIGNING_KEY",
    "NEXUS_STUDIO_VAULT_SECRET",
    "NEXUS_TELEGRAM_BOT_TOKEN",
    "NEXUS_TRACING_API_KEY",
    "NEXUS_WEBHOOK_SECRET",
    "NEXUS_WORKBENCH_PASSPORT_KEY",
    "NEXUS_WORKBENCH_SIGNING_KEY",
    "NEXUS_YOUTUBE_API_KEY",
    "OPENROUTER_API_KEY",
    "PCLOUD_TOKEN",
    "R2_SECRET_ACCESS_KEY",
    "TELEGRAM_BOT_TOKEN",
    "WEBHOOK_SECRET",
    "YOUTUBE_API_KEY",
)
#: A curated list goes stale the day someone adds a credential, so the audit
#: also sweeps the live environment for secret-shaped names.
_SECRET_ENV_PATTERN: Final = re.compile(r"(?:^|_)(?:TOKEN|SECRET|KEY|PASSWORD|CREDENTIALS?)\Z")
#: ...and the settings object for secret-shaped fields.
_SECRET_FIELD_PATTERN: Final = re.compile(r"(?:token|secret|key|password|credentials?)\Z")


class GatewayConfigurationError(ValueError):
    """The deployment's gateway store is missing or cannot hold durable state."""


class GatewayDirectoryError(Exception):
    """Base class for actor-directory refusals raised outside the HTTP path."""


class GatewayActorNotFoundError(GatewayDirectoryError):
    """No directory row matched the actor id (``404`` at the route)."""


class GatewayActorNotActiveError(GatewayDirectoryError):
    """The directory row exists but is not ACTIVE (``403`` at the route)."""


class GatewayActorRoleMismatchError(GatewayDirectoryError):
    """The directory no longer grants the role being exercised (``403``)."""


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


@dataclass(frozen=True)
class RoleGrant:
    """Who the gateway says is acting, and with which role.

    Both fields come from the *verified assertion*.  The request body never
    names an actor, so there is exactly one place an elevated identity can come
    from and exactly one signature that establishes it.
    """

    actor_id: str
    role: str


def canonical_assertion_bytes(payload: dict[str, Any]) -> bytes:
    """RFC 8785 canonical bytes; ``503`` if absent, ``400`` if the claims refuse.

    The versioned surface (``provenance.canonicalization``) is the repository's
    one blessed entry point for JCS bytes — ``tests/architecture/
    test_jcs_legacy_isolation.py`` keeps the raw ``provenance.jcs`` module
    private to it.  Two different failures hide behind one exception type there,
    and they are not the same incident: a missing canonicalizer is a deployment
    outage (``503``), while a claim RFC 8785 cannot represent — an ``iat`` past
    the safe-integer domain, say — is a malformed request (``400``).  They are
    told apart by the cause, never by string matching.
    """
    try:
        from nexus_ai_agent.provenance import canonicalization
    except ImportError as exc:  # the canonicalization surface itself is absent
        raise _config_error(
            CODE_CANONICALIZATION_UNAVAILABLE,
            "RFC 8785 canonicalization is unavailable; role elevation is refused",
        ) from exc
    try:
        return canonicalization.canonical_bytes(
            payload, canonicalization.CanonicalizationScheme.JCS_RFC8785_V2
        )
    except (TypeError, ValueError) as exc:
        if isinstance(exc, ImportError) or isinstance(exc.__cause__, ImportError):
            raise _config_error(
                CODE_CANONICALIZATION_UNAVAILABLE,
                "RFC 8785 canonicalization is unavailable; role elevation is refused",
            ) from exc
        raise _malformed(
            CODE_ASSERTION_UNREPRESENTABLE,
            "a claim cannot be represented in RFC 8785 canonical form",
        ) from exc


def _settings_secrets() -> tuple[tuple[str, bytes], ...]:
    """Secret-shaped settings fields, by name, for the key-reuse audit.

    Introspection rather than a hand-maintained list: the day someone adds
    ``settings.new_api_key`` the gateway must already refuse a key equal to it.
    """
    try:
        from nexus_ai_agent.config.settings import get_settings

        settings = get_settings()
        field_names = sorted(getattr(type(settings), "model_fields", {}))
    except HTTPException:  # pragma: no cover - defensive: settings raise no HTTP
        raise
    except Exception as exc:  # noqa: BLE001 - any settings failure is fail-closed
        raise _config_error(
            CODE_SECRET_AUDIT_UNAVAILABLE,
            "the deployment's other secrets cannot be read, so the gateway key "
            "cannot be proven distinct from them",
        ) from exc
    found: list[tuple[str, bytes]] = []
    for field_name in field_names:
        if _SECRET_FIELD_PATTERN.search(field_name) is None:
            continue
        value = getattr(settings, field_name, None)
        if isinstance(value, str) and value.strip():
            found.append((f"settings.{field_name}", value.strip().encode("utf-8")))
    return tuple(found)


def _configured_secrets() -> tuple[tuple[str, bytes], ...]:
    """Every other secret this deployment configures, named for the error detail.

    Three sources, union: the curated environment list, every live environment
    variable whose name is secret-shaped, and the settings object.  Unreadable
    settings are a refusal, not a pass: without them the gateway cannot prove
    its key differs from the Studio token, and an unproven separation is exactly
    the flaw being fixed.
    """
    names = set(_SECRET_ENV_NAMES)
    for env_name in os.environ:
        if env_name == GATEWAY_KEY_ENV:
            continue
        if _SECRET_ENV_PATTERN.search(env_name) is not None:
            names.add(env_name)
    secrets: list[tuple[str, bytes]] = []
    for name in sorted(names):
        value = os.environ.get(name, "").strip()
        if value:
            secrets.append((name, value.encode("utf-8")))
    secrets.extend(_settings_secrets())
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


def b64url_encode_strict(payload: bytes) -> str:
    """Unpadded base64url — the one spelling this protocol accepts."""
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def b64url_decode_strict(text: str) -> bytes:
    """Decode unpadded base64url, refusing every non-canonical spelling.

    ``base64.urlsafe_b64decode`` is permissive: it silently discards characters
    outside the alphabet and accepts trailing bits that no encoder would emit,
    so two different headers can decode to the same signed payload.  A signature
    protocol cannot afford more than one spelling per message, hence: ASCII
    only, alphabet enforced, no padding accepted, no length that base64 cannot
    produce, and a re-encode that must reproduce the input byte for byte.

    Raises:
        ValueError: on any input that is not canonical unpadded base64url.
    """
    try:
        text.encode("ascii")
    except UnicodeEncodeError as exc:
        raise ValueError("base64url input must be ASCII") from exc
    if _B64URL_PATTERN.match(text) is None:
        raise ValueError("base64url input contains a character outside [A-Za-z0-9_-]")
    if len(text) % 4 == 1:
        raise ValueError("base64url input has a length no encoder can produce")
    try:
        raw = base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except (binascii.Error, ValueError) as exc:  # pragma: no cover - belt and braces
        # Unreachable while the alphabet and length rules above hold; kept so a
        # future relaxation of either cannot turn into an unhandled exception.
        raise ValueError("base64url input is not decodable") from exc
    if b64url_encode_strict(raw) != text:
        raise ValueError("base64url input is not the canonical encoding of its bytes")
    return raw


def encode_role_assertion(key: GatewayRoleKey, assertion: RoleAssertion) -> str:
    """Build the ``X-Studio-Role-Signature`` value for ``assertion``.

    This is the *gateway* side of the protocol.  It lives here so the production
    verifier and the issuer canonicalize and sign exactly the same bytes.
    """
    payload = assertion.canonical_bytes()
    return f"{ASSERTION_VERSION}.{b64url_encode_strict(payload)}.{key.sign(payload)}"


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
    text = raw.strip()
    if len(text) > MAX_ASSERTION_CHARS:
        raise _malformed(
            CODE_ASSERTION_MALFORMED,
            f"the assertion must not exceed {MAX_ASSERTION_CHARS} characters",
        )
    parts = text.split(".")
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
        payload_bytes = b64url_decode_strict(encoded)
    except ValueError as exc:
        raise _malformed(
            CODE_ASSERTION_MALFORMED,
            "the payload segment is not canonical base64url",
        ) from exc
    try:
        # ValueError covers JSONDecodeError *and* CPython's integer-digit limit,
        # which a 5000-digit `iat` would otherwise raise as an unhandled 500.
        decoded = json.loads(payload_bytes.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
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
    if _HEX_MAC_PATTERN.match(mac) is None:
        raise _malformed(CODE_ASSERTION_MALFORMED, "the MAC segment is not 64 hex characters")
    canonical = assertion.canonical_bytes()
    if canonical != payload_bytes:
        raise _malformed(
            CODE_ASSERTION_NOT_CANONICAL,
            "the payload is not its RFC 8785 canonical form",
        )
    return assertion, canonical, mac.lower()


def clock_now_ns() -> int:
    """The wall clock as integer nanoseconds.

    ``time.time()`` is a binary64 approximation and a boundary decided in
    binary64 is a boundary nobody can reason about, so every instant in this
    module is the integer :func:`time.time_ns` gives us.
    """
    return time.time_ns()


def enforce_validity_window(assertion: RoleAssertion, now_ns: int) -> None:
    """The single acceptance predicate, in integer nanoseconds.

    accept iff ``iat_ns <= now_ns + CLOCK_SKEW_NS`` and
    ``now_ns < exp_ns + CLOCK_SKEW_NS``.

    It is one function because it is evaluated twice — once at parse time and
    once inside the write lock against the post-lock clock — and two copies of a
    boundary are two chances to disagree.  :func:`commit_role_assertion` prunes
    with the mirror of this predicate, so a nonce row always outlives the last
    instant at which its assertion is acceptable.
    """
    iat_ns = assertion.issued_at * _NS_PER_SECOND
    exp_ns = assertion.expires_at * _NS_PER_SECOND
    if now_ns >= exp_ns + CLOCK_SKEW_NS:
        raise _unprocessable(CODE_EXPIRED, "the role assertion has expired")
    if iat_ns > now_ns + CLOCK_SKEW_NS:
        raise _unprocessable(
            CODE_ISSUED_IN_FUTURE,
            f"'iat' leads this server by more than {MAX_CLOCK_SKEW_SECONDS} seconds",
        )


def verify_role_assertion(
    raw: str,
    *,
    actor_id: str | None,
    key: GatewayRoleKey,
    now_ns: int,
) -> RoleAssertion:
    """Authenticate and bound-check one assertion (no I/O, no replay state).

    Order is the API's status order: structure (``400``) before authenticity
    (``403``), then the claims this server cannot process (``422``), then the
    authorization facts (``403``).

    ``actor_id`` is the actor the *caller* must be, and is ``None`` on the HTTP
    path: there the assertion is the only identity document in the request, so
    the actor it names is the actor that acts.  A caller that has already
    established an identity by some other means passes it here and the two must
    agree.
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
    window_ns = (assertion.expires_at - assertion.issued_at) * _NS_PER_SECOND
    if window_ns <= 0:
        raise _unprocessable(CODE_WINDOW_INVALID, "'exp' must be strictly after 'iat'")
    if window_ns > MAX_ASSERTION_LIFETIME_NS:
        raise _unprocessable(
            CODE_WINDOW_TOO_LONG,
            f"the validity window must not exceed {MAX_ASSERTION_LIFETIME_SECONDS} seconds",
        )
    enforce_validity_window(assertion, now_ns)
    if actor_id is not None and assertion.actor_id != actor_id:
        raise _forbidden(
            CODE_ACTOR_MISMATCH,
            "the assertion was issued for another actor",
        )
    if assertion.role not in STUDIO_ROLES:
        raise _forbidden(CODE_UNKNOWN_ROLE, f"unknown Studio role {assertion.role!r}")
    return assertion


def _validated_store_path(candidate: str) -> str:
    """The store must be a durable file this deployment named on purpose.

    No temporary-directory default and no in-memory database: a replay ledger a
    restart can forget, or that each worker and each connection sees differently,
    silently re-opens the window for every captured assertion.  Both failures are
    configuration errors, raised where the store is resolved rather than
    discovered as a missing row three layers down.
    """
    text = candidate.strip()
    if not text:
        raise GatewayConfigurationError(
            f"{CODE_STORE_UNCONFIGURED}: {GATEWAY_STORE_ENV} must name a durable "
            "SQLite file shared by every worker; role elevation is refused"
        )
    lowered = text.lower()
    if (
        lowered == ":memory:"
        or lowered.startswith("file::memory:")
        or "mode=memory" in lowered
        or lowered.startswith(":memory:?")
    ):
        raise GatewayConfigurationError(
            f"{CODE_STORE_NOT_DURABLE}: {GATEWAY_STORE_ENV} must not be an "
            "in-memory database; the nonce ledger has to survive a restart"
        )
    return text


def gateway_store_path(store_path: str | None = None) -> str:
    """Where the actor directory and the nonce ledger live.

    Exactly one source: the explicit argument, else ``NEXUS_STUDIO_ROLE_GATEWAY_DB``.
    There is deliberately no fallback — a gateway whose replay history lands in
    ``/tmp`` loses it on the next restart and splits it across replicas.
    """
    if store_path is not None:
        return _validated_store_path(store_path)
    return _validated_store_path(os.environ.get(GATEWAY_STORE_ENV, ""))


def _connect(store_path: str) -> sqlite3.Connection:
    """Open the gateway store with durable pragmas and the schema in place."""
    path = _validated_store_path(store_path)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, timeout=5.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = FULL")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS studio_gateway_actors ("
        "actor_id TEXT PRIMARY KEY, role TEXT NOT NULL, status TEXT NOT NULL, "
        "updated_at_ns INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS studio_gateway_nonces ("
        "nonce TEXT PRIMARY KEY, actor_id TEXT NOT NULL, expires_at_ns INTEGER NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS clock_highwater ("
        "id INTEGER PRIMARY KEY CHECK(id = 1), last_ns INTEGER NOT NULL)"
    )
    return conn


def _canonical_actor_role(role: str) -> str:
    canonical = ROLE_ALIASES.get(role.strip().lower()) if role.strip() else None
    if canonical is None:
        raise ValueError(f"unknown Studio role: {role!r}")
    return canonical


def register_gateway_actor(
    actor_id: str,
    *,
    role: str,
    status: str | None = None,
    store_path: str | None = None,
) -> None:
    """Provision one elevation-eligible actor, or update the role of an ACTIVE one.

    The directory is deployment state, not request state: only an operator or
    the trusted gateway's own provisioning path writes it.  An assertion can
    never create a row, so a leaked key alone cannot invent a principal.

    ``status`` is the reactivation switch and it is deliberately explicit.  With
    ``status=None`` (the provisioning default) this call will create an ACTIVE
    row, or update the role of a row that is *already* ACTIVE, and raises
    :class:`GatewayActorNotActiveError` for a suspended or revoked actor — a
    role-sync job must not be able to undo a revocation by accident.
    """
    canonical = _canonical_actor_role(role)
    if status is not None and status not in ACTOR_STATUSES:
        raise ValueError(f"unknown actor status: {status!r}")
    if not actor_id.strip():
        raise ValueError("actor_id must be a non-empty string")
    conn = _connect(gateway_store_path(store_path))
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if status is not None:
                conn.execute(
                    "INSERT INTO studio_gateway_actors (actor_id, role, status, updated_at_ns) "
                    "VALUES (?, ?, ?, ?) ON CONFLICT(actor_id) DO UPDATE SET "
                    "role = excluded.role, status = excluded.status, "
                    "updated_at_ns = excluded.updated_at_ns",
                    (actor_id, canonical, status, time.time_ns()),
                )
            else:
                row = conn.execute(
                    "SELECT status FROM studio_gateway_actors WHERE actor_id = ?",
                    (actor_id,),
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO studio_gateway_actors "
                        "(actor_id, role, status, updated_at_ns) VALUES (?, ?, ?, ?)",
                        (actor_id, canonical, ACTIVE_STATUS, time.time_ns()),
                    )
                else:
                    # Role-only update: the WHERE clause, not the caller's good
                    # intentions, is what keeps a revoked actor revoked.
                    cursor = conn.execute(
                        "UPDATE studio_gateway_actors SET role = ?, updated_at_ns = ? "
                        "WHERE actor_id = ? AND status = ?",
                        (canonical, time.time_ns(), actor_id, ACTIVE_STATUS),
                    )
                    if cursor.rowcount != 1:
                        raise GatewayActorNotActiveError(
                            f"{CODE_ACTOR_NOT_ACTIVE}: actor {actor_id!r} is not ACTIVE; "
                            "reactivate it explicitly before changing its role"
                        )
            conn.execute("COMMIT")
        except BaseException:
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
    """Deactivate (or reinstate) one actor; the next transaction sees it.

    A revocation that matched no row is not a revocation.  The row count is
    checked and an unknown actor id raises :class:`GatewayActorNotFoundError`
    (``404`` at the route) rather than returning as though the operator's
    intent had been carried out.
    """
    if status not in ACTOR_STATUSES:
        raise ValueError(f"unknown actor status: {status!r}")
    conn = _connect(gateway_store_path(store_path))
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cursor = conn.execute(
                "UPDATE studio_gateway_actors SET status = ?, updated_at_ns = ? WHERE actor_id = ?",
                (status, time.time_ns(), actor_id),
            )
            if cursor.rowcount == 0:
                raise GatewayActorNotFoundError(
                    f"{CODE_ACTOR_NOT_PROVISIONED}: no Studio gateway actor {actor_id!r}"
                )
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _directory_verdict(
    conn: sqlite3.Connection,
    *,
    actor_id: str,
    role: str,
) -> str | None:
    """Invariant 17, decided once: the refusal code, or ``None`` to allow.

    Both callers — the gateway transaction and the late pre-seal recheck — ask
    this function, so there is exactly one place where "the directory grants
    this role" is defined.  They differ only in how a refusal is *reported*
    (``HTTPException`` before authorization, typed errors after it), which is
    the caller's business, not this predicate's.
    """
    row = conn.execute(
        "SELECT role, status FROM studio_gateway_actors WHERE actor_id = ?",
        (actor_id,),
    ).fetchone()
    if row is None:
        return CODE_ACTOR_NOT_PROVISIONED
    if str(row[1]) != ACTIVE_STATUS:
        return CODE_ACTOR_NOT_ACTIVE
    if str(row[0]) != role:
        return CODE_ACTOR_ROLE_MISMATCH
    return None


#: What each refusal means to a caller that has not been authorized yet.
_DIRECTORY_REFUSALS: Final = {
    CODE_ACTOR_NOT_PROVISIONED: "the actor has no entry in the Studio gateway directory",
    CODE_ACTOR_NOT_ACTIVE: "the actor is not ACTIVE in the Studio gateway directory",
    CODE_ACTOR_ROLE_MISMATCH: "the directory does not grant the asserted role to this actor",
}

#: ...and to one that was, and is now being re-checked before it acts.
_DIRECTORY_ERRORS: Final = {
    CODE_ACTOR_NOT_PROVISIONED: (
        GatewayActorNotFoundError,
        "the actor is no longer provisioned in the Studio gateway directory",
    ),
    CODE_ACTOR_NOT_ACTIVE: (
        GatewayActorNotActiveError,
        "the actor is no longer ACTIVE in the Studio gateway directory",
    ),
    CODE_ACTOR_ROLE_MISMATCH: (
        GatewayActorRoleMismatchError,
        "the directory no longer grants this role to the actor",
    ),
}


def _assert_directory_grants(
    conn: sqlite3.Connection,
    *,
    actor_id: str,
    role: str,
) -> None:
    """Refuse unless the directory currently grants ``role`` to an ACTIVE actor."""
    code = _directory_verdict(conn, actor_id=actor_id, role=role)
    if code is not None:
        raise _forbidden(code, _DIRECTORY_REFUSALS[code])


def verify_actor_authority(
    actor_id: str,
    role: str,
    *,
    store_path: str | None = None,
) -> None:
    """Re-read the directory and refuse unless it still grants ``role``.

    The gateway transaction proves the grant at the instant the nonce is spent,
    which is not the instant the work is done.  A caller about to perform the
    privileged act (sealing a passport) asks again, as late as it can, so a
    revocation that lands in between is honoured instead of being overtaken by a
    stale in-memory snapshot.

    Raises typed directory errors rather than ``HTTPException``: by this point
    authorization has already succeeded, so a vanished row is a ``404`` and a
    withdrawn grant is a ``403``, and that mapping belongs to the route.
    """
    conn = _connect(gateway_store_path(store_path))
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            code = _directory_verdict(conn, actor_id=actor_id, role=role)
            if code is not None:
                error, message = _DIRECTORY_ERRORS[code]
                raise error(f"{code}: {message}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _effective_now_ns(conn: sqlite3.Connection, now_ns: int) -> int:
    """The transaction's clock, monotonic with respect to persisted state.

    A nonce row is pruned once its assertion can no longer be accepted, so the
    acceptance clock must never walk back into a window it has already left: an
    operator (or NTP) moving the clock backwards would otherwise make every
    already-spent assertion in that window usable a second time.  The high-water
    mark is persisted in the same transaction that spends the nonce, a small
    step back is absorbed by taking the maximum, and a step back beyond
    :data:`CLOCK_ROLLBACK_TOLERANCE_NS` fails closed.
    """
    row = conn.execute("SELECT last_ns FROM clock_highwater WHERE id = 1").fetchone()
    last_ns = int(row[0]) if row is not None else 0
    if now_ns < last_ns - CLOCK_ROLLBACK_TOLERANCE_NS:
        raise _config_error(
            CODE_CLOCK_ROLLBACK,
            "the server clock moved backwards past the gateway's high-water mark; "
            "role elevation is refused until the clock is corrected",
        )
    effective_ns = max(now_ns, last_ns)
    conn.execute(
        "INSERT INTO clock_highwater (id, last_ns) VALUES (1, ?) "
        "ON CONFLICT(id) DO UPDATE SET last_ns = excluded.last_ns "
        "WHERE excluded.last_ns > clock_highwater.last_ns",
        (effective_ns,),
    )
    return effective_ns


def commit_role_assertion(
    assertion: RoleAssertion,
    *,
    store_path: str | None = None,
    clock: Callable[[], int] = clock_now_ns,
) -> str:
    """Spend the assertion inside ``BEGIN IMMEDIATE`` and return the granted role.

    Everything that decides the outcome is read *after* the write lock is held,
    because a request can wait on that lock for as long as another writer wants:

    1. the clock (a value sampled before the wait can be seconds stale, and an
       assertion that expired during the wait must not be spent);
    2. the clock high-water mark, which refuses a rolled-back clock;
    3. the validity window, re-checked against that post-lock instant;
    4. the actor's directory row, which must be ACTIVE and hold exactly the
       asserted role (Invariant 17);
    5. only then the nonce — so a refused request never burns it, and a stolen
       assertion gains nothing from racing a revocation.
    """
    conn = _connect(gateway_store_path(store_path))
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            locked_ns = clock()
            effective_ns = _effective_now_ns(conn, locked_ns)
            enforce_validity_window(assertion, effective_ns)
            _assert_directory_grants(conn, actor_id=assertion.actor_id, role=assertion.role)
            conn.execute(
                "DELETE FROM studio_gateway_nonces WHERE expires_at_ns + ? <= ?",
                (CLOCK_SKEW_NS, effective_ns),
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


def _fixed_clock(value: int) -> Callable[[], int]:
    """A clock pinned to one instant (deterministic tests, never production)."""

    def _clock() -> int:
        return value

    return _clock


def authorize_role_elevation(
    raw_assertion: str | None,
    *,
    actor_id: str | None = None,
    now_ns: int | None = None,
    store_path: str | None = None,
    clock: Callable[[], int] = clock_now_ns,
) -> RoleGrant | None:
    """The grant this request may act under, or ``None`` for no elevation.

    ``None`` means "the deployment runs operator-only": either no gateway key is
    configured (so an assertion is ignored outright) or the caller sent none.
    Every other outcome is an exception with the status the API contract
    prescribes, and the store is resolved before the assertion is parsed so a
    misconfigured deployment answers ``503`` rather than ``400``.

    ``now_ns`` pins the *parse-time* instant; ``clock`` supplies the instant the
    transaction reads once it holds the write lock.  Passing both is how a test
    makes the two differ, which is the whole point of reading the clock twice.
    """
    key = load_gateway_role_key()
    if key is None:
        return None
    if raw_assertion is None or not raw_assertion.strip():
        return None
    path = gateway_store_path(store_path)
    moment_ns = clock() if now_ns is None else now_ns
    locked_clock = clock
    if now_ns is not None and clock is clock_now_ns:
        locked_clock = _fixed_clock(now_ns)
    assertion = verify_role_assertion(raw_assertion, actor_id=actor_id, key=key, now_ns=moment_ns)
    role = commit_role_assertion(assertion, store_path=path, clock=locked_clock)
    return RoleGrant(actor_id=assertion.actor_id, role=role)
