"""Webhook run-mode plumbing for scale-to-zero deployments (v3.8.0, Phase 3).

This module owns the *orchestration* of webhook mode — running the bot as an
HTTP service that Telegram POSTs updates to, instead of the always-on
long-polling loop.  This is what makes zero-idle-cost deployments possible on
platforms that scale a web service to zero (e.g. a Koyeb ``web`` service).

Responsibilities:

* :func:`resolve_run_mode` — CLI argument > ``NEXUS_RUN_MODE`` > ``"polling"``;
* :func:`build_webhook_bind` — bind address with port priority
  ``PORT`` > ``DASHBOARD_PORT`` > ``8000`` (PaaS platforms such as Koyeb
  inject ``PORT``);
* :func:`run_webhook` — initialize the PTB application, register the webhook
  with a shared secret header, serve the FastAPI app with uvicorn, and shut
  down gracefully on SIGTERM (scale-to-zero platforms SIGTERM the process on
  scale-in; they do not wait politely forever).

Import boundary: this file must NOT import the ``telegram`` package — the
frozen import-boundary test (``tests/architecture/test_import_boundaries.py``)
only tolerates ``telegram`` in grandfathered files.  Raw webhook payloads are
converted into PTB ``Update`` objects by ``WebhookApplicationAdapter`` in
``bot/app.py``, which is one of those grandfathered files.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from nexus_ai_agent.config.settings import Settings, get_settings

DEFAULT_RUN_MODE = "polling"
VALID_RUN_MODES = ("polling", "webhook")
DEFAULT_WEBHOOK_PORT = 8000

#: Header Telegram uses to echo back the ``secret_token`` given to
#: ``set_webhook``.  ``api/app.py`` compares it (constant-time) against
#: ``NEXUS_WEBHOOK_SECRET`` on every delivery.
TELEGRAM_SECRET_TOKEN_HEADER = "X-Telegram-Bot-Api-Secret-Token"

_UVICORN_LOG_LEVELS = {"critical", "error", "warning", "info", "debug", "trace"}
_SHUTDOWN_TIMEOUT_SECONDS = 10.0
log = logging.getLogger(__name__)


class WebhookConfigError(RuntimeError):
    """Webhook mode was selected but is not configured correctly."""


def resolve_run_mode(cli_value: str | None = None) -> str:
    """Resolve the run mode: CLI argument > ``NEXUS_RUN_MODE`` > ``"polling"``.

    An empty/whitespace CLI value counts as "not provided" (the CLI flag
    defaults to ``None`` so the environment can win when the flag is
    omitted).  Unknown values raise ``ValueError``.
    """
    value = (cli_value or "").strip().lower()
    if not value:
        value = os.environ.get("NEXUS_RUN_MODE", "").strip().lower()
    if not value:
        value = DEFAULT_RUN_MODE
    if value not in VALID_RUN_MODES:
        raise ValueError(
            f"unknown run mode: {value!r} (expected one of: {', '.join(VALID_RUN_MODES)})"
        )
    return value


def resolve_webhook_port() -> int:
    """HTTP port for webhook mode: ``PORT`` > ``DASHBOARD_PORT`` > ``8000``.

    The first variable that is set wins; an unset variable falls through to
    the next candidate.  A set-but-non-integer value is a configuration
    error and raises ``ValueError`` (fail fast rather than silently binding
    somewhere unexpected).
    """
    for var in ("PORT", "DASHBOARD_PORT"):
        raw = os.environ.get(var, "").strip()
        if not raw:
            continue
        return int(raw)
    return DEFAULT_WEBHOOK_PORT


def build_webhook_bind() -> tuple[str, int]:
    """Return the ``(host, port)`` uvicorn should bind for webhook mode.

    The host defaults to ``0.0.0.0`` because webhook mode exists precisely
    to be reached from outside a container; ``DASHBOARD_HOST`` may override
    it.  Port priority: ``PORT`` > ``DASHBOARD_PORT`` > ``8000``.
    """
    host = os.environ.get("DASHBOARD_HOST", "").strip() or "0.0.0.0"  # nosec B104 - intentional: container-facing webhook
    return host, resolve_webhook_port()


def run_webhook(application: Any, *, settings: Settings | None = None) -> None:
    """Run the bot in webhook mode (blocking until graceful shutdown).

    Steps: validate configuration → publish the application (and secret) on
    the FastAPI app state → initialize/start the PTB application → register
    the webhook with Telegram (echoing a shared secret) → serve with
    uvicorn.  SIGTERM/SIGINT make uvicorn stop accepting new requests and
    drain in-flight ones; afterwards the PTB application is stopped and shut
    down cleanly, which is what scale-to-zero needs when the platform
    terminates the process.
    """
    settings = settings if settings is not None else get_settings()
    webhook_url = (settings.webhook_url or "").strip()
    webhook_secret = (settings.webhook_secret or "").strip()
    if not webhook_url:
        raise WebhookConfigError(
            "webhook mode requires NEXUS_WEBHOOK_URL "
            "(public HTTPS URL Telegram should POST updates to)"
        )
    if not webhook_secret:
        raise WebhookConfigError(
            "webhook mode requires NEXUS_WEBHOOK_SECRET "
            "(shared secret echoed by Telegram in " + TELEGRAM_SECRET_TOKEN_HEADER + ")"
        )

    from nexus_ai_agent.api.app import app as api_app

    api_app.state.webhook_application = application
    api_app.state.webhook_secret = webhook_secret

    host, port = build_webhook_bind()
    asyncio.run(
        _serve_webhook(
            application=application,
            api_app=api_app,
            webhook_url=webhook_url,
            webhook_secret=webhook_secret,
            host=host,
            port=port,
            log_level=settings.log_level,
        )
    )


async def _serve_webhook(
    *,
    application: Any,
    api_app: Any,
    webhook_url: str,
    webhook_secret: str,
    host: str,
    port: int,
    log_level: str,
) -> None:
    """Serve webhook mode on a running event loop (see :func:`run_webhook`)."""
    import uvicorn

    initialized = False
    started = False
    bot_data = getattr(application, "bot_data", None)
    if isinstance(bot_data, dict):
        bot_data["startup_status"] = {"state": "starting", "degraded": False}
    try:
        # 1) Bring the application up.  No Updater is started, so nothing polls:
        #    Telegram POSTs updates to /webhook/telegram instead.
        # PTB may acquire bot/session resources before initialize() returns.
        # A failed attempt therefore still owns the legal shutdown boundary.
        await application.initialize()
        initialized = True
        post_init = getattr(application, "post_init", None)
        if not callable(post_init):
            raise RuntimeError("webhook application has no post_init startup hook")
        # Match PTB's polling lifecycle explicitly: initialize, then run the
        # registered startup hook before the bot starts accepting work. This
        # performs asset reconciliation, exclusive queue ownership/recovery,
        # feature-engine binding, reminder restore, journal backfill, and
        # optional self-vitals setup in one shared implementation.
        await post_init(application)
        bot_data = getattr(application, "bot_data", {})
        if not isinstance(bot_data, dict):
            raise RuntimeError("webhook application bot_data is unavailable")
        job_queue = bot_data.get("job_queue")
        if job_queue is not None:
            # task-283: webhook mode must obey the same ownership contract as
            # polling mode. When the shared startup hook ran (the production
            # path), ``post_init`` already acquired the exclusive lock and
            # completed recovery *before returning*; ``queue_ownership`` is
            # the marker it leaves behind. Re-running recovery then would not
            # be an idempotent no-op: a fast-failing freshly scheduled task
            # could be re-listed and re-dispatched. So the re-assert only
            # fires for applications whose ``post_init`` did not establish
            # ownership (compositions built elsewhere) — it then acquires and
            # recovers here, failing closed, before ``start`` admits work.
            ownership = bot_data.get("queue_ownership")
            established = isinstance(ownership, dict) and ownership.get("acquired") is True
            if not established:
                await job_queue.acquire_ownership()
                await job_queue.resume_pending()
        await application.start()
        started = True
        # 2) Register the webhook.  Telegram will echo `webhook_secret` back
        #    in TELEGRAM_SECRET_TOKEN_HEADER on every delivery.
        await application.bot.set_webhook(url=webhook_url, secret_token=webhook_secret)

        # 3) Serve.  uvicorn installs SIGINT/SIGTERM handlers that set
        #    `should_exit`; the server then stops accepting connections and
        #    drains in-flight requests before serve() returns.
        level = log_level.strip().lower()
        config = uvicorn.Config(
            api_app,
            host=host,
            port=port,
            log_level=level if level in _UVICORN_LOG_LEVELS else None,
        )
        server = uvicorn.Server(config)
        await server.serve()
    except BaseException as primary:
        if isinstance(bot_data, dict):
            bot_data["startup_status"] = {
                "state": "failed",
                "phase": "webhook_startup",
                "degraded": False,
            }
        # Cleanup after a partial initialize is legal and required by PTB's
        # lifecycle contract.  It is bounded and attempted once; reaching this
        # handler already proves the attempt began (every statement in the try
        # above runs after entry), so cleanup is unconditional. A cleanup
        # failure is attached to (and never replaces) the primary failure.
        try:
            await _cleanup_webhook_application(application, started=started, initialized=True)
        except BaseException as cleanup_error:
            note = f"webhook cleanup also failed: {type(cleanup_error).__name__}: {cleanup_error}"
            log.exception("webhook_cleanup_failed_after_primary_error")
            # ``BaseException.add_note`` only exists on Python >= 3.11 while
            # the package supports >= 3.10; the note would itself raise and
            # mask the primary failure there. The log line above already
            # carries the same diagnostic content on every supported version.
            if hasattr(primary, "add_note"):  # pragma: no branch - add_note exists only on >= 3.11
                primary.add_note(note)
        raise
    else:
        # Normal serving and webhook-registration failures use the same
        # idempotent boundary as failed startup.
        await _cleanup_webhook_application(application, started=started, initialized=initialized)


def _webhook_job_queue(application: Any) -> Any | None:
    """Return the queue this application owns, if it exposes one.

    ``bot_data`` is PTB's per-application dict; it is read defensively because
    cleanup also runs for partially-initialized applications.
    """
    try:
        bot_data = getattr(application, "bot_data", None)
        if not isinstance(bot_data, dict):
            return None
        return bot_data.get("job_queue")
    except Exception:  # noqa: BLE001 - cleanup must never fail on a probe
        return None


async def _shutdown_webhook_job_queue(application: Any) -> BaseException | None:
    """Stop the queue and release its process lock from the webhook root.

    task-283 finding 2: this root calls ``acquire_ownership()`` itself, so it
    must release it itself instead of relying on ``post_shutdown`` firing.
    That hook is skipped when the application object is built elsewhere, and
    it is bypassed when PTB's ``shutdown()`` raises before reaching it — in
    both cases the flock would outlive the process's useful life and every
    successor would fail to start.

    Ordering: call it *after* ``application.stop()`` (no new work is admitted)
    and *before* ``application.shutdown()`` (PTB resources still exist while
    workers finish).  ``InProcessJobQueue.shutdown`` is idempotent, so the
    later ``post_shutdown`` call is a harmless second hit.

    Returns the failure instead of raising so the caller can finish the rest of
    the cleanup boundary and attach every error to the primary one.
    """
    job_queue = _webhook_job_queue(application)
    shutdown = getattr(job_queue, "shutdown", None)
    if not callable(shutdown):
        return None
    try:
        await asyncio.wait_for(shutdown(), timeout=_SHUTDOWN_TIMEOUT_SECONDS)
    except BaseException as exc:  # cancellation still ends the cleanup
        return exc
    return None


async def _cleanup_webhook_application(
    application: Any, *, started: bool, initialized: bool
) -> None:
    """Release only acquired resources, with bounded, observable cleanup.

    Every step runs even when an earlier one failed (each failure is captured
    and re-raised at the end, in acquisition order), so a broken ``stop()``
    can no longer leave queue workers, heartbeat children or the exclusive
    process lock behind.
    """
    errors: list[BaseException] = []
    if started:
        try:
            await asyncio.wait_for(application.stop(), timeout=_SHUTDOWN_TIMEOUT_SECONDS)
        except BaseException as exc:
            errors.append(exc)
    queue_error = await _shutdown_webhook_job_queue(application)
    if queue_error is not None:
        errors.append(queue_error)
    if initialized:
        try:
            await asyncio.wait_for(application.shutdown(), timeout=_SHUTDOWN_TIMEOUT_SECONDS)
        except BaseException as exc:
            errors.append(exc)
    if errors:
        raise errors[0]
