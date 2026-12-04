"""NEXUS AI Telegram Bot — Application builder.

v2.1: All engines (Gemini, Image, Speech, Referral, Cloud, Queue)
are initialized here and passed to handlers via bot_data.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from telegram.ext import Application, ApplicationBuilder

from nexus_ai_agent.application.ports.job_queue import JobStatus
from nexus_ai_agent.config.settings import Settings
from nexus_ai_agent.observability.logging import get_logger
from nexus_ai_agent.presence import PresenceStore
from nexus_ai_agent.storage.ai_storage import AIStorageManager, ProviderConfig
from nexus_ai_agent.storage.db import sync_db_path_for

from .handlers import (
    build_handlers,
)

logger = get_logger(__name__)


def _build_default_storage(settings: Settings) -> AIStorageManager:
    from pathlib import Path

    return AIStorageManager(
        cache_dir=Path(settings.cache_dir),
        config=ProviderConfig(
            github_token=settings.github_token,
            github_repo=settings.github_repo,
            mega_email=settings.mega_email,
            mega_password=settings.mega_password,
            huggingface_token=settings.huggingface_token,
            rclone_remote=settings.rclone_remote,
            gdrive_bearer_token=settings.gdrive_bearer_token,
            r2_account_id=settings.r2_account_id,
            r2_access_key_id=settings.r2_access_key_id,
            r2_secret_access_key=settings.r2_secret_access_key,
            r2_bucket=settings.r2_bucket,
        ),
    )


def _bot_token(settings: Settings) -> str:
    """Resolve the bot token exactly like ``build_application`` does."""
    return os.environ.get("TELEGRAM_BOT_TOKEN", settings.telegram_bot_token)


def _failure_class_line(status: Any, lang: str) -> str:
    """First line of a failure notification: retryable ≠ terminal (task-181).

    Both are *failure* notifications — never success — and they are visibly
    distinct so a user can tell "transient, may be retried" from "definitive
    failure".  Inline copy (this grandfathered file's convention) so the
    i18n catalog's key parity is untouched.
    """
    if status is JobStatus.FAILED_RETRYABLE:
        head = (
            "⚠️ شکست موقت (قابل تکرار)"
            if lang.startswith("fa")
            else "⚠️ Temporary failure (may be retried)"
        )
    else:
        head = "❌ شکست قطعی" if lang.startswith("fa") else "❌ Terminal failure"
    return head + "\n"


async def _notify_creative_completion(completion: Any, token: str) -> None:
    """task-166 (P0-B): deliver one-shot /edit·/caption·/grade results.

    Translated, typed failures for expected problems; the measured artifact
    (video or document) for successes; the workspace is owned and cleaned
    here, exactly like the slideshow notifier. Telegram I/O lives in this
    grandfathered file (frozen import-boundary test).
    """
    from telegram import Bot  # noqa: PLC0415

    from nexus_ai_agent.creative.render_jobs import ERROR_CODES, cleanup_workspace
    from nexus_ai_agent.i18n import i18n
    from nexus_ai_agent.jobs.failure_semantics import parse_typed_failure_error

    payload = completion.payload or {}
    result = completion.result or {}
    lang = i18n.detect_language(str(payload.get("lang") or "en"))
    chat_id = int(payload.get("chat_id") or 0)
    if not chat_id:
        return
    bot = Bot(token=token)
    try:
        # Source of truth = durable lifecycle state (task-181): success is
        # announced only for COMPLETED.  ``result.success is False`` stays as
        # a second, independent refusal — a lying result can never turn a
        # failure status into a success notification.
        failed = completion.status is not JobStatus.COMPLETED or result.get("success") is False
        command = str(payload.get("command", "edit"))
        operation = str(payload.get("operation", ""))
        if failed:
            code = str(
                result.get("error_code")
                or parse_typed_failure_error(completion.error)
                or "internal"
            )
            key = f"creative.failed.{code}" if code in ERROR_CODES else "creative.failed.internal"
            class_line = _failure_class_line(completion.status, lang)
            text = class_line + i18n.t(
                key,
                lang=lang,
                detail=str(result.get("error_detail") or "—"),
            )
            await bot.send_message(chat_id=chat_id, text=text)
            return
        caption = i18n.t("creative.completed", lang=lang, command=command, operation=operation)
        artifact = result.get("artifact_path")
        if artifact and Path(str(artifact)).exists():
            path = Path(str(artifact))
            if result.get("artifact_kind") == "video":
                duration_us = result.get("duration_us")
                with path.open("rb") as handle:
                    await bot.send_video(
                        chat_id=chat_id,
                        video=handle,
                        caption=caption,
                        duration=int(duration_us / 1_000_000) if duration_us else None,
                    )
            else:
                with path.open("rb") as handle:
                    await bot.send_document(chat_id=chat_id, document=handle, caption=caption)
        else:
            await bot.send_message(chat_id=chat_id, text=caption)
    finally:
        cleanup_workspace({**payload, **result})


def _build_job_completion_notifier(token: str) -> Any:
    """D4: notify the origin chat when a background job finishes.

    Returns the hook injected into ``InProcessJobQueue``. The queue
    guarantees fail-safety (hook exceptions are logged and swallowed), so
    this only formats and sends. Payloads without an origin ``chat_id``
    (e.g. CLI-drained jobs) stay silent.
    """
    from nexus_ai_agent.adapters.in_process_job_queue import JobCompletion
    from nexus_ai_agent.application.ports.job_queue import JobStatus

    async def _notify(completion: JobCompletion) -> None:
        raw_chat_id = completion.payload.get("chat_id")
        if raw_chat_id is None:
            return
        from telegram import Bot

        # Source of truth = durable lifecycle state (task-181, §14): only
        # COMPLETED may announce success.  FAILED_RETRYABLE and
        # FAILED_TERMINAL produce visibly distinct *failure* notifications;
        # any non-terminal state (VERIFYING at delivery time) stays silent —
        # a success message is impossible outside COMPLETED.
        if completion.status is JobStatus.FAILED_RETRYABLE:
            text = (
                f"⚠️ پردازش «{completion.job_type}» ناموفق بود (قابل تکرار).\n"
                f"شناسه: {completion.job_id}\n"
                f"خطا: {completion.error or 'نامشخص'}"
            )
        elif completion.status is JobStatus.FAILED_TERMINAL:
            text = (
                f"❌ پردازش «{completion.job_type}» با شکست قطعی پایان یافت.\n"
                f"شناسه: {completion.job_id}\n"
                f"خطا: {completion.error or 'نامشخص'}"
            )
        elif completion.status is JobStatus.COMPLETED:
            text = f"✅ پردازش «{completion.job_type}» کامل شد.\nشناسه: {completion.job_id}"
        else:
            logger.info(
                "job %s notified in non-terminal state %s — staying silent",
                completion.job_id,
                completion.status,
            )
            return
        if completion.job_type == "slideshow_render":
            # Wave 2.5 (D4 extension, r7 item 4): deliver the rendered master
            # and own its cleanup; failures arrive as short mapped messages.
            from nexus_ai_agent.bot.slideshow_notify import notify_slideshow_completion

            await notify_slideshow_completion(completion, token)
            return
        if completion.job_type == "creative_render":
            # task-166 (P0-B): translated, typed failures; measured artifact
            # delivery; workspace owned and cleaned by the notifier.
            await _notify_creative_completion(completion, token)
            return
        bot = Bot(token=token)
        await bot.send_message(chat_id=int(str(raw_chat_id)), text=text)

    return _notify


def _init_v2_engines(settings: Settings) -> dict[str, Any]:
    """Initialize all v2.0.0+ feature engines.

    Returns a dict suitable for storing in application.bot_data.
    """
    from nexus_ai_agent.adapters.in_process_job_queue import InProcessJobQueue
    from nexus_ai_agent.features.ai_chat import GeminiEngine
    from nexus_ai_agent.features.conversation_store import ConversationStore
    from nexus_ai_agent.features.image_gen import ImageGenEngine
    from nexus_ai_agent.features.referral import ReferralEngine
    from nexus_ai_agent.features.request_queue import GeminiRequestQueue
    from nexus_ai_agent.features.speech import SpeechEngine
    from nexus_ai_agent.features.summarizer import SummarizerEngine
    from nexus_ai_agent.storage.unified_cloud import UnifiedCloudStorage

    engines: dict[str, Any] = {}

    # Application-owned background jobs. The queue is a SQLite sidecar owned
    # by this adapter; execution remains on the bot process event loop.
    # D4: finished jobs notify the origin Telegram chat (fail-safe hook).
    # task-231: the causal journal (Project Graph ledger) records every
    # durable transition into its own sidecar — evidence, never authority.
    # Its unavailability DEGRADES EVIDENCE, never the bot: a corrupt, locked
    # or unwritable sidecar logs ``causal_journal_unavailable``, the queue
    # runs without an observer, and the passport plane reports the gap.
    from nexus_ai_agent.provenance import QueueLedgerObserver
    from nexus_ai_agent.provenance.paths import (
        causal_journal_db_path,
        try_open_causal_journal,
    )
    from nexus_ai_agent.worker import default_job_handlers, job_queue_db_path

    _queue_db = job_queue_db_path(settings.db_path)
    causal_journal = try_open_causal_journal(causal_journal_db_path(_queue_db))
    causal_observer = QueueLedgerObserver(causal_journal) if causal_journal is not None else None
    job_queue = InProcessJobQueue(
        _queue_db,
        on_job_finished=_build_job_completion_notifier(_bot_token(settings)),
        causal_observer=causal_observer,
    )
    for job_type, handler in default_job_handlers().items():
        job_queue.register_handler(job_type, handler)

    # Wire AttemptStaging-based publication for creative_render (task-255).
    from pathlib import Path as _Path

    from nexus_ai_agent.creative.render_jobs import build_creative_render_publication

    _artifact_root = _Path(f"{_queue_db}.artifacts")
    job_queue.register_artifact_publication(
        "creative_render", build_creative_render_publication(_artifact_root)
    )
    engines["job_queue"] = job_queue
    engines["causal_journal"] = causal_journal

    # Persistent conversation store
    conv_store = ConversationStore(db_path=sync_db_path_for(settings))
    engines["conversation_store"] = conv_store

    # Request queue for fair Gemini API access
    request_queue = GeminiRequestQueue(
        max_rpm=settings.gemini_max_rpm,
        max_daily=settings.gemini_max_daily,
    )
    engines["request_queue"] = request_queue

    # Gemini AI Engine
    gemini_engine: GeminiEngine | None = None
    if settings.gemini_api_key:
        gemini_engine = GeminiEngine(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            max_rpm=settings.gemini_max_rpm,
            max_daily=settings.gemini_max_daily,
            conversation_store=conv_store,
            request_queue=request_queue,
        )
    engines["gemini_engine"] = gemini_engine

    # Image Generation
    engines["image_engine"] = ImageGenEngine()

    # Speech (TTS/STT)
    engines["speech_engine"] = SpeechEngine(output_dir="data/audio")

    # Summarizer
    summarizer_engine: SummarizerEngine | None = None
    if settings.gemini_api_key:
        summarizer_engine = SummarizerEngine(
            gemini_api_key=settings.gemini_api_key,
            model=settings.gemini_model,
        )
    engines["summarizer_engine"] = summarizer_engine

    # Referral
    engines["referral_engine"] = ReferralEngine(db_path=sync_db_path_for(settings))

    # Unified Cloud Storage
    engines["unified_cloud"] = UnifiedCloudStorage(
        dropbox_token=settings.dropbox_token,
        pcloud_token=settings.pcloud_token,
        internxt_token=settings.internxt_token,
    )

    # Shared feature-engine container (feature-wiring batch). Reuses the
    # referral instance above so exactly ONE ReferralEngine exists per
    # process (P0-8: single source of truth for documented engines).
    from nexus_ai_agent.bot.feature_handlers import build_feature_engines

    engines["feature_engines"] = build_feature_engines(
        settings, referral=engines["referral_engine"]
    )

    return engines


def build_application(
    settings: Settings,
    graph: Any,
    storage: AIStorageManager | None = None,
    *,
    presence: PresenceStore | None = None,
    session_factory: Callable[[], Any] | None = None,
) -> Application[Any, Any, Any, Any, Any, Any]:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", settings.telegram_bot_token)
    if not token or token == "CHANGE_ME":
        raise ValueError("TELEGRAM_BOT_TOKEN must be provided via environment/settings")

    presence_store = presence or PresenceStore()
    storage_manager = storage or _build_default_storage(settings)

    # Initialize all v2.0.0+ engines
    engines = _init_v2_engines(settings)
    job_queue = engines["job_queue"]
    feature_engines = engines["feature_engines"]

    async def _post_init(application: Any) -> None:
        # Publish the queue reference for the webhook cleanup boundary: when
        # webhook mode serves PTB manually (initialize/start + uvicorn),
        # PTB's ``post_shutdown`` never fires, so ``_shutdown_webhook_job_queue``
        # is the only place that stops workers and releases the process lock.
        application.bot_data["job_queue"] = job_queue
        application.bot_data["startup_status"] = {"state": "starting", "degraded": False}
        asset_service = application.bot_data.get("asset_library_service")
        asset_root = application.bot_data.get("asset_library_root")
        asset_db = application.bot_data.get("asset_library_db_path")
        if asset_root is None:
            asset_root = getattr(settings, "asset_library_root", None)
        if asset_db is None:
            asset_db = getattr(settings, "asset_library_db_path", None)
        if asset_service is not None or asset_root is not None or asset_db is not None:
            from nexus_ai_agent.creative.assets.service import reconcile_configured_asset_library

            application.bot_data[
                "asset_library_startup_report"
            ] = await reconcile_configured_asset_library(
                service=asset_service, root=asset_root, db_path=asset_db
            )
        # ── Startup step 0 (task-283, P0): exclusive process ownership ───────
        # Every startup action below — journal backfill, ``resume_pending``,
        # and eventually job execution — mutates the *same* SQLite sidecar.
        # If a second live process shares that sidecar, two processes would
        # recover and execute the same rows; row-level CAS fencing alone cannot
        # undo an external side effect that a duplicate handler already caused.
        # So ownership is acquired FIRST and its failure is fatal: a process
        # that cannot prove it is the sole owner must not touch recovery at all.
        from nexus_ai_agent.adapters.in_process_job_queue import QueueOwnershipError

        try:
            await job_queue.acquire_ownership()
        except QueueOwnershipError as exc:
            application.bot_data["startup_status"] = {
                "state": "failed",
                "phase": "queue_ownership",
                "degraded": False,
                "detail": f"{type(exc).__name__}: {exc}"[:240],
            }
            logger.exception("queue_ownership_acquisition_failed")
            raise RuntimeError(
                "queue ownership could not be acquired; refusing to start a second executor"
            ) from exc
        application.bot_data["queue_ownership"] = {"acquired": True}
        # Bind the runtime bot to the bindable engines (reminders,
        # force-join, anonymous chat) and restore pending reminders so
        # a restart does not silently drop them.
        try:
            feature_engines.reminders.bind(application.bot)
            feature_engines.force_join.bind(application.bot)
            feature_engines.anon.bind(application.bot)
            await feature_engines.reminders.restore_pending()
        except Exception as exc:  # noqa: BLE001 — mandatory recovery blocks startup
            application.bot_data["startup_status"] = {
                "state": "failed",
                "phase": "feature_engines_and_reminders",
                "degraded": False,
                "detail": f"{type(exc).__name__}: {exc}"[:240],
            }
            logger.exception("feature_engines_startup_failed")
            raise RuntimeError("mandatory feature-engine/reminder recovery failed") from exc
        # task-231: close any crash-window holes in the causal journal with
        # explicitly labeled reconstructions (idempotent, fail-safe). A
        # degraded (None) journal simply has nothing to backfill into.
        journal = engines.get("causal_journal")
        if journal is not None:
            try:
                from nexus_ai_agent.provenance.backfill import backfill_journal

                backfill_journal(
                    journal,
                    job_queue,
                    await asyncio.to_thread(job_queue.job_ids),
                )
            except Exception:  # noqa: BLE001 — ledger is optional evidence
                application.bot_data["startup_status"] = {
                    "state": "degraded",
                    "phase": "causal_journal_backfill",
                    "degraded": True,
                    "detail": (
                        "causal journal backfill unavailable; pending work remains authoritative"
                    ),
                }
                logger.exception("causal_journal_backfill_failed")
        try:
            await job_queue.resume_pending()
        except Exception as exc:  # noqa: BLE001 — mandatory queue recovery
            application.bot_data["startup_status"] = {
                "state": "failed",
                "phase": "queue_recovery",
                "degraded": False,
                "detail": f"{type(exc).__name__}: {exc}"[:240],
            }
            logger.exception("queue_recovery_failed")
            raise RuntimeError("mandatory queue recovery failed") from exc
        # Living Core phase 2b: opt-in vital signs (off unless
        # SELF_VITALS_ENABLED=true). Observation only — it never acts.
        try:
            from nexus_ai_agent.agent.self_vitals import start_vitals

            application.bot_data["self_vitals"] = await start_vitals(
                enabled=settings.self_vitals_enabled,
                db_path=str(settings.db_path),
                period_s=settings.self_vitals_period_s,
                max_ram_mb=settings.max_ram_mb,
            )
        except Exception:  # noqa: BLE001 — observation must never kill the bot
            logger.exception("self_vitals_startup_failed")
        else:
            if application.bot_data["startup_status"].get("state") != "degraded":
                application.bot_data["startup_status"] = {"state": "ready", "degraded": False}

    async def _post_shutdown(application: Any) -> None:
        vitals_handle = application.bot_data.get("self_vitals")
        if vitals_handle is not None:
            await vitals_handle.stop()
        # task-283: ownership is released LAST, and only after the queue has
        # stopped its workers and their heartbeat children.  Ordering matters:
        # releasing while an attempt is still in flight lets a second process
        # acquire ownership and start recovery over a row this process is
        # actively executing.  ``shutdown`` itself releases the lock (it is
        # idempotent), so a failure here cannot leave ambiguous ownership.
        try:
            await job_queue.shutdown()
        except Exception:  # noqa: BLE001 - shutdown must not raise past the hook
            logger.exception("queue_shutdown_failed")
        try:
            feature_engines.reminders.close()
        except Exception:  # noqa: BLE001
            pass

    application = (
        ApplicationBuilder()
        .token(token)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    application.bot_data["startup_status"] = {"state": "not_started", "degraded": False}
    if getattr(settings, "asset_library_root", None) is not None:
        application.bot_data["asset_library_root"] = settings.asset_library_root
    if getattr(settings, "asset_library_db_path", None) is not None:
        application.bot_data["asset_library_db_path"] = settings.asset_library_db_path
    # Readiness must observe the same lifecycle for polling and webhook mode;
    # the latter also publishes this object under webhook_application.
    try:
        from nexus_ai_agent.api.app import app as api_app

        api_app.state.runtime_application = application
        # Wave 7: the polling bot process serves the same FastAPI app; make
        # sure the production-DR surface is mounted even if the app module
        # was imported by an older entry point (idempotent, no duplicates).
        from nexus_ai_agent.api.studio_production_dr_api import install_production_dr_routes

        install_production_dr_routes(api_app)
    except Exception:  # noqa: BLE001 - API is optional for CLI-only callers
        logger.debug("api_runtime_state_unavailable", exc_info=True)
    application.bot_data["graph"] = graph
    application.bot_data["presence"] = presence_store
    application.bot_data["storage"] = storage_manager
    application.bot_data.setdefault("heartbeat_user_ids", set())

    # Store engines in bot_data for handler access
    for key, value in engines.items():
        application.bot_data[key] = value

    # P0-2: global deny-by-default access guard, group -1 = before every
    # other handler (commands, callbacks, and free text alike).
    from nexus_ai_agent.bot.access_guard import build_access_guard

    application.add_handler(build_access_guard(settings), group=-1)
    # Smart moderation ingress (audit A-03, 2026-10-15): same group, right
    # after the guard, so a violating group message is removed before the
    # group-0 handlers (and the AI) ever see it.
    from nexus_ai_agent.bot.handlers import build_moderation_gate

    application.add_handler(build_moderation_gate(), group=-1)

    for handler in build_handlers(
        graph,
        db_session_factory=session_factory or _get_session_factory(),
        settings=settings,
        presence=presence_store,
        storage=storage_manager,
        feature_engines=feature_engines,
    ):
        application.add_handler(handler)

    # task-166 (P0-B): register the creative studio surface (/edit /caption
    # /grade) against the same job queue the worker drains, so the canonical
    # Telegram → queue → registry → bus → lane → artifact chain is live.
    from telegram.ext import CommandHandler as _CommandHandler

    from nexus_ai_agent.bot.creative_surface import build_creative_handlers

    for _name, _fn in build_creative_handlers(job_queue).items():
        application.add_handler(_CommandHandler(_name, _fn))
    # Custom command handlers removed as they should be part of build_handlers or imported correctly
    # install_presence_heartbeat(application) # Removed as it was an unawaited mock
    return application


def _get_session_factory() -> Callable[[], Any]:
    from nexus_ai_agent.storage.db import get_session

    return get_session


class WebhookApplicationAdapter:
    """Bridge raw Telegram webhook payloads into the PTB Application (v3.8.0).

    Lives here, in ``bot/app.py``, on purpose: the frozen import-boundary
    test (``tests/architecture/test_import_boundaries.py``) only tolerates
    the ``telegram`` package in grandfathered files and this file is one of
    them.  ``api/app.py`` and ``bot/webhook.py`` must stay telegram-free;
    they call this adapter instead.
    """

    def __init__(self, application: Any) -> None:
        self._application = application

    def parse_update(self, payload: dict[str, Any]) -> Any | None:
        """Convert a raw webhook JSON payload into a PTB ``Update``.

        Returns ``None`` when the payload carries no ``update_id``
        (Telegram always sends one; anything else is malformed).  Raises
        for payloads ``Update.de_json`` cannot make sense of.
        """
        from telegram import Update

        if payload.get("update_id") is None:
            # Telegram always includes update_id; PTB's de_json raises
            # (Update.__init__ requires it) for payloads without one —
            # surface that as "no update" so the API answers 400.
            return None
        bot = getattr(self._application, "bot", None)
        # Annotated as Any on purpose: PTB types de_json() as non-optional,
        # but at runtime it returns None for falsy payloads (and may raise
        # for garbage) — exactly the cases this method must surface.
        update: Any = Update.de_json(payload, bot)
        if update is None or update.update_id is None:
            return None
        return update

    def enqueue(self, update: Any) -> None:
        """Hand a parsed ``Update`` to the application's update queue."""
        queue = getattr(self._application, "update_queue", None)
        if queue is None:
            raise RuntimeError("application has no update_queue (not initialized?)")
        queue.put_nowait(update)
