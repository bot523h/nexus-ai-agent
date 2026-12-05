from __future__ import annotations

import asyncio
import hmac as hmac_mod
import os
import secrets
import sqlite3
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from starlette.datastructures import UploadFile as StarletteUploadFile

from nexus_ai_agent.api.dashboard import router as dashboard_router
from nexus_ai_agent.api.error_codes import install_detail_sanitizer
from nexus_ai_agent.api.studio import router as studio_router
from nexus_ai_agent.api.studio_ibpc import router as studio_ibpc_router
from nexus_ai_agent.api.studio_production_dr_api import install_production_dr_routes
from nexus_ai_agent.api.studio_real_media_slice_api import (
    router as studio_real_media_slice_router,
)
from nexus_ai_agent.api.studio_surface import install_studio_surface
from nexus_ai_agent.api.studio_web import install_studio_web
from nexus_ai_agent.config.settings import get_settings
from nexus_ai_agent.core.ssrf_guard import SafeAsyncTransport, SSRFBlockError, validate_url
from nexus_ai_agent.creative import image_post
from nexus_ai_agent.creative.ffmpeg_executor import execute_ffmpeg_commands
from nexus_ai_agent.creative.playground_marketplace.federation_bridge import (
    router as marketplace_nef_bridge_router,
)
from nexus_ai_agent.creative.playground_marketplace.studio_api_and_l4_verifier import (
    router as playground_marketplace_router,
)
from nexus_ai_agent.creative.video_director import analyze_video_with_gemini
from nexus_ai_agent.observability.logging import get_logger
from nexus_ai_agent.product.queue_job_read import QueueJobReadAdapter
from nexus_ai_agent.worker import default_job_handlers, job_queue_db_path

CREATIVE_IMAGE_POST_AVAILABLE = hasattr(image_post, "generate_image_post")
_creative_registry: QueueJobReadAdapter | None = None


async def _video_edit_job_handler(payload: dict[str, object]) -> dict[str, object]:
    """Canonical queue handler for the legacy video_edit lane.

    Runs what the old in-process background task ran (Gemini plan ->
    FFmpeg execution), but under the durable queue's fencing: the row is
    the job record, the attempt fencing token is monotonic, and the
    result — not a status write — is what completes the job.
    """
    import os as _os

    data = dict(payload)
    settings = get_settings()
    _cleanup = data.get("cleanup_path")
    cleanup_path = _cleanup if isinstance(_cleanup, str) else None
    local_input_path = cleanup_path
    _source = data.get("source")
    source = _source if isinstance(_source, str) else None
    try:
        if source and source.startswith(("http://", "https://")):
            local_input_path = await _download_video_to_temp(source)
        if local_input_path is None or not _os.path.exists(local_input_path):
            raise RuntimeError("No local video source available for processing")
        plan = await analyze_video_with_gemini(
            local_input_path,
            settings.creative_gemini_api_key or "",
        )
        from uuid import uuid4 as _uuid4

        output_path = str(Path(settings.creative_temp_dir) / f"video-edit-{_uuid4().hex}.mp4")
        result = await execute_ffmpeg_commands(plan, local_input_path, output_path)
        if not result.success:
            raise RuntimeError(result.error_message or "FFmpeg execution failed")
        return result.model_dump()
    finally:
        if local_input_path:
            Path(local_input_path).unlink(missing_ok=True)


def get_creative_registry() -> QueueJobReadAdapter:
    """The single job authority for the HTTP API.

    Returns a thin read adapter over the *same* durable ``InProcessJobQueue``
    sidecar (``{NEXUS_DB_PATH}.jobs.sqlite3``) that the bot and CLI drain —
    no second job database exists in this process.  The canonical creative
    handlers are registered so enqueued jobs are picked up on this process's
    event loop, and the legacy ``video_edit`` lane is registered here too
    (it previously ran as an ownerless background task).
    """
    global _creative_registry
    from nexus_ai_agent.adapters.in_process_job_queue import InProcessJobQueue
    from nexus_ai_agent.creative.render_jobs import build_creative_render_publication

    settings = get_settings()
    db_path = job_queue_db_path(settings.db_path)
    if _creative_registry is None or _creative_registry.queue.db_path != db_path:
        queue = InProcessJobQueue(db_path)
        handlers = default_job_handlers()
        handlers["video_edit"] = _video_edit_job_handler
        for job_type, handler in handlers.items():
            queue.register_handler(job_type, handler)
        queue.register_artifact_publication(
            "creative_render",
            build_creative_render_publication(Path(f"{db_path}.artifacts")),
        )
        _creative_registry = QueueJobReadAdapter(queue)
    return _creative_registry


logger = get_logger(__name__)


@asynccontextmanager
async def _api_lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Own the durable job queue for the lifetime of this API process.

    Same contract as the bot's ``post_init``/``post_shutdown`` (task-283). The
    queue is the very instance ``get_creative_registry`` hands to the routes,
    so the HTTP surface and recovery share one sidecar and one owner — no
    second queue or registry is built here.

    Startup: exclusive ownership first, and a conflict is fatal. A process that
    cannot prove it is the sole owner must not requeue rows that a live process
    may be executing. Only then ``resume_pending`` runs, so work left unfinished
    by a crashed run is picked up again.

    Shutdown: ``InProcessJobQueue.shutdown`` stops local workers, reopens this
    queue's own attempts and releases the lock last. It is idempotent, and a
    failure there is logged rather than masking the exit path.
    """
    _app.state.lifespan_startup_complete = False
    from nexus_ai_agent.adapters.in_process_job_queue import QueueOwnershipError

    queue = get_creative_registry().queue
    try:
        await queue.acquire_ownership()
    except QueueOwnershipError as exc:
        logger.exception("api_queue_ownership_acquisition_failed")
        raise RuntimeError(
            "queue ownership could not be acquired; refusing to start the API"
        ) from exc
    try:
        settings = get_settings()
        asset_service = getattr(_app.state, "asset_library_service", None)
        asset_root = getattr(_app.state, "asset_library_root", None)
        asset_db = getattr(_app.state, "asset_library_db_path", None)
        if asset_root is None:
            asset_root = getattr(settings, "asset_library_root", None)
        if asset_db is None:
            asset_db = getattr(settings, "asset_library_db_path", None)
        if asset_service is not None or asset_root is not None or asset_db is not None:
            from nexus_ai_agent.creative.assets.service import reconcile_configured_asset_library

            _app.state.asset_library_startup_report = await reconcile_configured_asset_library(
                service=asset_service, root=asset_root, db_path=asset_db
            )
        try:
            await queue.resume_pending()
        except Exception as exc:  # noqa: BLE001 — mandatory queue recovery
            logger.exception("api_queue_recovery_failed")
            raise RuntimeError("mandatory queue recovery failed") from exc
        _app.state.lifespan_startup_complete = True
        yield
    finally:
        _app.state.lifespan_startup_complete = False
        try:
            await queue.shutdown()
        except Exception:  # noqa: BLE001 — shutdown must not mask the exit path
            logger.exception("api_queue_shutdown_failed")


app = FastAPI(title="NEXUS AI Dashboard", lifespan=_api_lifespan)


def parse_cors_origins(raw: str) -> list[str]:
    """Parse the comma-separated ``NEXUS_API_CORS_ORIGINS`` allowlist."""
    return [origin.strip() for origin in (raw or "").split(",") if origin.strip()]


# CORS is an explicit allowlist (NEXUS_API_CORS_ORIGINS, comma-separated).
# Default is empty → no cross-origin browser access at all; the served
# dashboard is same-origin and needs none. The previous default
# (allow_origins=["*"] + allow_credentials=True) reflected *any* origin —
# effectively disabling the browser same-origin policy for this API.
_cors_origins = parse_cors_origins(get_settings().api_cors_origins)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=bool(_cors_origins),
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-NEXUS-Signature", "X-NEXUS-Timestamp"],
)

#: Signature freshness window for HMAC-authenticated mutating endpoints.
_HMAC_MAX_AGE_SECONDS = 300.0
_HMAC_TIMESTAMP_HEADER = "X-NEXUS-Timestamp"
_HMAC_SIGNATURE_HEADER = "X-NEXUS-Signature"

#: Resource cap for legacy upload bodies (task-165, ADR 0006). Enforced
#: while streaming the multipart body to temp storage; an oversized upload
#: is rejected with 413 before any job row exists and the partial file is
#: unlinked. Legacy route only — the canonical surface caps media by
#: duration (bot/creative_surface.py, 30 s) at validation time.
_MAX_UPLOAD_BYTES = 500 * 1024 * 1024  # 500 MiB


async def require_hmac_signature(request: Request) -> None:
    """HMAC-SHA256 request signing for state-changing dashboard endpoints.

    **Fail-closed**: without a configured ``NEXUS_API_HMAC_KEY`` the
    endpoint is disabled outright and answers ``503 Security configuration
    incomplete``. With a key, the request must carry ``X-NEXUS-Timestamp``
    (unix seconds) and
    ``X-NEXUS-Signature: hex(HMAC-SHA256(key, "{timestamp}:{raw_body}"))``;
    the timestamp must be within ±300 s and the comparison is constant-time.
    """
    key = get_settings().api_hmac_key
    if not key:
        raise HTTPException(status_code=503, detail="Security configuration incomplete")

    timestamp = request.headers.get(_HMAC_TIMESTAMP_HEADER)
    signature = request.headers.get(_HMAC_SIGNATURE_HEADER)
    if not timestamp or not signature:
        raise HTTPException(status_code=401, detail="missing signature headers")
    try:
        age = abs(time.time() - float(timestamp))
    except ValueError:
        raise HTTPException(status_code=401, detail="invalid signature timestamp") from None
    if age > _HMAC_MAX_AGE_SECONDS:
        raise HTTPException(status_code=401, detail="stale signature timestamp")

    body = await request.body()
    message = f"{timestamp}:".encode() + body
    expected = hmac_mod.new(key.encode(), message, "sha256").hexdigest()
    if not hmac_mod.compare_digest(signature.strip().lower(), expected):
        raise HTTPException(status_code=401, detail="invalid signature")


app.include_router(dashboard_router)
app.include_router(studio_router)
app.include_router(studio_ibpc_router)
app.include_router(studio_real_media_slice_router)
# Wave 6: the PUBG-style appearance marketplace is a live authenticated Studio
# surface. It is mounted behind the same bearer/session gate as the rest of
# the Studio API (require_studio_caller: 503 unconfigured / 401 unauthenticated
# before any validation); the NEF bridge exposes the federated readiness check
# for the marketplace's two dependency lanes.
app.include_router(playground_marketplace_router)
app.include_router(marketplace_nef_bridge_router)
# Wave 4 (PR #328): the Studio PWA shell + session routes are installed as
# an additive surface over the existing verified read API. The shell is an
# allow-list of literal paths; no route can reach the filesystem.
install_studio_web(app)
install_studio_surface(app)
# Wave 7: the production-DR surface (fenced lease / AEAD CAS restore drills,
# the 20-op portrait/scene catalog runtime, the scientific kernel portfolio
# and the PWA offline/206 conformance scenarios). The router itself imports
# only the Studio gate at module scope; every heavy package is imported
# inside its route function (AST-guarded by the architecture test suite).
install_production_dr_routes(app)
# LK-1: one place where every HTTPException is rendered, so no site can leak an
# exception message, a filesystem path or a SQLite diagnostic to a client.  The
# explicit fixed codes in the handlers are the primary defence; this is the net.
install_detail_sanitizer(app)


@app.get("/", response_class=HTMLResponse)
async def root() -> str:
    return """
    <!DOCTYPE html>
    <html lang="fa" dir="rtl">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>NEXUS AI Dashboard</title>
        <script src="https://cdn.tailwindcss.com"></script>
        <style>
            @import url('https://fonts.googleapis.com/css2?family=Vazirmatn:wght@100;400;700&display=swap');
            body {
                font-family: 'Vazirmatn', sans-serif;
                background-color: #0f172a;
                color: #f8fafc;
            }
        </style>
    </head>
    <body class="p-8">
        <div class="max-w-4xl mx-auto">
            <header class="mb-12 text-center">
                <h1 class="text-4xl font-bold text-blue-400 mb-2">NEXUS AI Dashboard</h1>
                <p class="text-slate-400">پنل مدیریت هوشمند نسخه v3.2.0</p>
            </header>
            
            <div class="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6 mb-12">
                <div class="bg-slate-800 p-6 rounded-xl border border-slate-700">
                    <p class="text-slate-400 text-sm mb-1">کل کاربران</p>
                    <h2 id="total_users" class="text-3xl font-bold">-</h2>
                </div>
                <div class="bg-slate-800 p-6 rounded-xl border border-slate-700">
                    <p class="text-slate-400 text-sm mb-1">کل چت‌ها</p>
                    <h2 id="total_chats" class="text-3xl font-bold">-</h2>
                </div>
                <div class="bg-slate-800 p-6 rounded-xl border border-slate-700">
                    <p class="text-slate-400 text-sm mb-1">فایل‌های ابری</p>
                    <h2 id="total_files" class="text-3xl font-bold">-</h2>
                </div>
                <div class="bg-slate-800 p-6 rounded-xl border border-slate-700">
                    <p class="text-slate-400 text-sm mb-1">Agentهای فعال</p>
                    <h2 id="active_agents" class="text-3xl font-bold">-</h2>
                </div>
            </div>

            <div class="bg-slate-800 rounded-xl border border-slate-700 overflow-hidden">
                <div class="p-6 border-b border-slate-700">
                    <h3 class="text-xl font-bold">آخرین کاربران پیوسته</h3>
                </div>
                <div id="recent_users" class="p-6">
                    <p class="text-slate-400">در حال بارگذاری...</p>
                </div>
            </div>
        </div>

        <script>
            // The dashboard API is bearer-token gated (NEXUS_DASHBOARD_TOKEN);
            // the token is asked for once per tab and kept in sessionStorage.
            const TOKEN_KEY = 'nexus_dashboard_token';
            function dashboardToken(force) {
                let token = sessionStorage.getItem(TOKEN_KEY);
                if (!token || force) {
                    const ask = 'توکن داشبورد (NEXUS_DASHBOARD_TOKEN) را وارد کنید:';
                    token = window.prompt(ask) || '';
                    sessionStorage.setItem(TOKEN_KEY, token);
                }
                return token;
            }
            async function apiFetch(path) {
                const authed = (force) => fetch(path, {
                    headers: { 'Authorization': 'Bearer ' + dashboardToken(force) }
                });
                let res = await authed(false);
                if (res.status === 401) { res = await authed(true); }
                if (res.status === 503) {
                    const note = 'داشبورد غیرفعال است: NEXUS_DASHBOARD_TOKEN تنظیم نشده.';
                    document.getElementById('recent_users').innerHTML =
                        '<p class="text-amber-400">' + note + '</p>';
                }
                if (!res.ok) { throw new Error('dashboard API ' + res.status); }
                return res.json();
            }
            async function loadStats() {
                try {
                    const data = await apiFetch('/api/dashboard/stats');
                    document.getElementById('total_users').innerText = data.total_users;
                    document.getElementById('total_chats').innerText = data.total_chats;
                    document.getElementById('total_files').innerText = data.total_files;
                    const activeAgents = data.active_specialized_agents;
                    document.getElementById('active_agents').innerText = activeAgents;
                } catch (e) { console.error(e); }
            }

            async function loadRecentUsers() {
                try {
                    const data = await apiFetch('/api/dashboard/recent_users');
                    const container = document.getElementById('recent_users');
                    if (data.length === 0) {
                        container.innerHTML = '<p class="text-slate-400">هیچ کاربری یافت نشد.</p>';
                        return;
                    }
                    let html = '<ul class="divide-y divide-slate-700">';
                    // PII-free payload (P0-5): surrogate id + join time only.
                    // `joined_at` is published with an explicit UTC offset by
                    // `api/dashboard.py`; `new Date()` reads an ISO string
                    // *without* an offset as local time, which shifted every
                    // join time by the viewer's UTC offset. Normalise here so
                    // an older/foreign payload stays correct too.
                    const utcStamp = v =>
                        /(?:Z|[+-]\\d{2}:?\\d{2})$/.test(v) ? v : v + 'Z';
                    data.forEach(u => {
                        const joined = u.joined_at
                            ? new Date(utcStamp(u.joined_at)).toLocaleString('fa-IR') : '—';
                        html += `
                            <li class="py-3 flex justify-between items-center">
                                <div>
                                    <span class="font-bold text-blue-300">کاربر #${u.id}</span>
                                    <span class="text-slate-500 text-sm ml-2">
                                        عضویت: ${joined}
                                    </span>
                                </div>
                                <span class="bg-slate-700 px-2 py-1 rounded text-xs text-slate-300">
                                    User #${u.id}
                                </span>
                            </li>
                        `;
                    });
                    html += '</ul>';
                    container.innerHTML = html;
                } catch (e) { console.error(e); }
            }

            loadStats();
            loadRecentUsers();
            setInterval(loadStats, 30000);
        </script>
    </body>
    </html>
    """


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    """Liveness probe for webhook/scale-to-zero platforms (v3.8.0).

    Deliberately touches no database and no engine: a 200 here means only
    "the process is up and accepting requests", which is exactly what the
    platform health gate should ask before routing traffic.
    """
    return {"status": "ok"}


def _log_sanitized_readiness_exception(event: str, exc: BaseException) -> None:
    """Log useful readiness diagnostics without retaining a DSN password."""
    from nexus_ai_agent.maintenance.redact import redact_text

    logger.error(
        event,
        exception_type=type(exc).__name__,
        detail=redact_text(str(exc))[:200],
    )


async def _database_readiness(timeout: float = 2.5) -> tuple[bool, str]:
    """Probe DB connectivity WITHOUT schema creation (a probe never mutates).

    Uses a short-lived disposable connection, not the app's engine/pool
    lifecycle (opening the engine would schema-create on first touch).
    """
    from sqlalchemy import text

    from nexus_ai_agent.maintenance.redact import redact_text
    from nexus_ai_agent.storage.db import (
        BackendPolicyError,
        enforce_postgres_policy,
        postgres_required,
        to_asyncpg_url,
    )

    try:
        db_url = enforce_postgres_policy()
    except BackendPolicyError as exc:
        _log_sanitized_readiness_exception("readiness_database_policy_failed", exc)
        # PostgreSQL is required but unconfigured: report the *intended*
        # backend so a broken production deployment is never presented as a
        # healthy SQLite one.
        return False, f"postgresql (required): {exc}"[:200]
    except ValueError as exc:
        _log_sanitized_readiness_exception("readiness_database_configuration_failed", exc)
        # F-008: a malformed URL (unsupported scheme, missing host, empty value
        # the policy did not catch) raised a bare ``ValueError`` out of the
        # endpoint, which FastAPI turned into an HTTP 500 — a crash page for a
        # readiness probe. It is a *not ready* condition, not a server fault, so
        # it must be a structured 503. The message is sanitised because a URL
        # parser error can quote the credential-bearing URL back.
        return False, f"postgresql (invalid configuration): {redact_text(str(exc))}"[:200]

    async def _probe() -> tuple[bool, str]:
        if db_url is not None:
            from sqlalchemy.ext.asyncio import create_async_engine

            from nexus_ai_agent.storage.db import resolve_asyncpg_connect_args

            # F-001/F-008: the same resolver the application engine uses — a
            # Neon URL (``?sslmode=require``) must not fail here with
            # "unexpected keyword argument 'sslmode'", and a parameter asyncpg
            # cannot honour must surface as a structured 503, not a 500.
            async_url, connect_args = resolve_asyncpg_connect_args(to_asyncpg_url(db_url))
            engine = create_async_engine(async_url, connect_args=connect_args)
            try:
                async with engine.connect() as conn:
                    await conn.execute(text("SELECT 1"))
            finally:
                await engine.dispose()
            return True, "postgresql"
        if postgres_required():
            # Unreachable after enforce_postgres_policy, kept as a belt-and-
            # braces guard so a future refactor cannot report SQLite here.
            return False, "postgresql (required) but NEXUS_DATABASE_URL is empty"
        db_path = Path(get_settings().db_path).expanduser()
        if not db_path.is_file():
            return False, f"sqlite database file missing: {db_path}"

        def _sqlite_probe() -> None:
            # Two-stage, both cheap and bounded:
            # 1) the main file MUST carry the SQLite header. With an intact
            #    WAL, SQLite can answer queries even when the main file is
            #    garbage (page 1 replays from the wal) — so "SELECT works"
            #    alone can mask a catastrophically corrupt main file, exactly
            #    the disaster readiness must surface.
            # 2) then prove structural usability (schema page is readable;
            #    a plain SELECT 1 never touches on-disk bytes).
            header = db_path.open("rb").read(16)
            if header != b"SQLite format 3\x00":
                raise RuntimeError(
                    "sqlite database file header is not a SQLite image "
                    "(corruption?) — run the restore drill; the WAL, if any, "
                    "may still be intact for manual salvage"
                )
            with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
                conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()

        await asyncio.to_thread(_sqlite_probe)
        return True, "sqlite"

    try:
        return await asyncio.wait_for(_probe(), timeout=timeout)
    except Exception as exc:
        _log_sanitized_readiness_exception("readiness_database_probe_failed", exc)
        # F-001 #10: connection failures must produce *sanitised* diagnostics.
        # The ValueError branch above redacts because a URL parser error can
        # quote the credential-bearing URL back; a driver error can do the same
        # (asyncpg reports an invalid DSN verbatim). Redact here too so no
        # failure path can echo a password into /readyz.
        return False, f"{type(exc).__name__}: {redact_text(str(exc))}"[:200]


@app.get("/readyz", response_class=PlainTextResponse)
async def readyz() -> PlainTextResponse:
    """Return only a fixed readiness reason; never echo diagnostic details."""
    try:
        db_ok, _db_detail = await _database_readiness()
    except Exception as exc:
        _log_sanitized_readiness_exception("readiness_database_probe_failed", exc)
        db_ok = False

    application = getattr(app.state, "webhook_application", None) or getattr(
        app.state, "runtime_application", None
    )
    bot_data = getattr(application, "bot_data", {})
    startup = bot_data.get("startup_status", {}) if isinstance(bot_data, dict) else {}
    startup_state = startup.get("state") if isinstance(startup, dict) else None
    startup_ok = bool(getattr(app.state, "lifespan_startup_complete", False))
    if application is not None:
        startup_ok = startup_ok and startup_state == "ready"
    startup_detail = startup.get("detail") if isinstance(startup, dict) else None
    if not startup_ok and startup_detail:
        _log_sanitized_readiness_exception(
            "readiness_application_startup_failed", RuntimeError(str(startup_detail))
        )

    if db_ok and startup_ok:
        return PlainTextResponse("ok", status_code=200)
    if not db_ok and not startup_ok:
        reason = "NOT_READY"
    elif not db_ok:
        reason = "DATABASE_UNAVAILABLE"
    else:
        reason = "STARTUP_NOT_COMPLETE"
    return PlainTextResponse(reason, status_code=503)


async def _save_upload_to_temp(upload: StarletteUploadFile) -> str:
    settings = get_settings()
    temp_dir = Path(settings.creative_temp_dir)
    temp_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(upload.filename or "upload.bin").suffix or ".bin"
    fd, temp_path = tempfile.mkstemp(prefix="creative-upload-", suffix=suffix, dir=temp_dir)
    os.close(fd)
    written = 0
    try:
        with Path(temp_path).open("wb") as handle:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                written += len(chunk)
                if written > _MAX_UPLOAD_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=f"upload exceeds the {_MAX_UPLOAD_BYTES}-byte limit",
                    )
                handle.write(chunk)
    except Exception:
        # A rejected (or failed) upload never leaves a partial file behind.
        Path(temp_path).unlink(missing_ok=True)
        raise
    await upload.close()
    return temp_path


async def _download_video_to_temp(video_url: str) -> str:
    """Download a user-supplied video URL to a temp file (SSRF-hardened).

    Defence in depth (the URL is attacker-controlled input on a
    deprecated-but-live route):

    1. ``validate_url`` fail-fast *before* any temp file is created —
       https-only and every resolved address must be public (blocks
       loopback, RFC1918, cloud metadata, IPv6 loopback, IPv4-mapped
       forms and ``user@host`` tricks).
    2. The fetch itself runs through :class:`SafeAsyncTransport`, whose
       httpcore backend re-resolves and re-checks the address at every
       TCP connection — including every redirect hop — and pins the
       connection to the validated IP (closes the DNS-rebinding TOCTOU
       that a preflight-only check would leave open).
    3. Downloads are capped at 512 MiB using both Content-Length preflight
       and a running byte count, so missing or false lengths remain bounded.
    """
    # Sync DNS resolution: keep it off the event loop.
    await asyncio.to_thread(validate_url, video_url)

    settings = get_settings()
    temp_dir = Path(settings.creative_temp_dir)
    temp_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(urlparse(video_url).path).suffix or ".mp4"
    fd, temp_path = tempfile.mkstemp(prefix="creative-url-", suffix=suffix, dir=temp_dir)
    os.close(fd)

    async def _stream_download() -> None:
        max_download_bytes = 512 * 1024 * 1024
        async with httpx.AsyncClient(
            timeout=60.0, transport=SafeAsyncTransport(), follow_redirects=True
        ) as client:
            async with client.stream("GET", video_url) as response:
                response.raise_for_status()
                content_length = response.headers.get("content-length")
                if content_length is not None:
                    try:
                        declared_length = int(content_length)
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=502, detail="Invalid video Content-Length"
                        ) from exc
                    if declared_length < 0:
                        raise HTTPException(status_code=502, detail="Invalid video Content-Length")
                    if declared_length > max_download_bytes:
                        raise HTTPException(
                            status_code=413, detail="Video download exceeds the 512 MiB limit"
                        )
                downloaded_bytes = 0
                with Path(temp_path).open("wb") as handle:
                    async for chunk in response.aiter_bytes():
                        downloaded_bytes += len(chunk)
                        if downloaded_bytes > max_download_bytes:
                            raise HTTPException(
                                status_code=413, detail="Video download exceeds the 512 MiB limit"
                            )
                        handle.write(chunk)

    try:
        await asyncio.wait_for(_stream_download(), timeout=300.0)
    except BaseException:
        # Failures, timeouts, and task cancellation must not leave partial files.
        Path(temp_path).unlink(missing_ok=True)
        raise
    return temp_path


# Legacy lane (ADR 0006): the canonical media path is the Telegram creative
# surface → durable job queue → packs registry → render lane. These two
# routes are frozen (tests/architecture/test_legacy_creative_boundary.py) and
# fail-closed; removal is sequenced after PR#58's hardening lands.
@app.post("/creative/video-edit", deprecated=True)
async def create_video_edit_job(
    request: Request,
) -> dict[str, str]:
    # Fail-closed HMAC gate runs BEFORE any form parsing so the raw body is
    # read exactly once here (starlette caches it in request._body, and the
    # multipart parser below reuses that cache).
    await require_hmac_signature(request)

    form = await request.form()
    upload = form.get("file")
    # request.form() yields starlette UploadFile instances (fastapi's class
    # only subclasses it), so the isinstance target is the starlette one.
    file = upload if isinstance(upload, StarletteUploadFile) else None
    raw_video_url = form.get("video_url")
    video_url = str(raw_video_url) if isinstance(raw_video_url, str) and raw_video_url else None

    if file is None and not video_url:
        raise HTTPException(status_code=400, detail="Provide either file or video_url")
    if file is not None and video_url:
        raise HTTPException(status_code=400, detail="Provide only one video source")

    source: str
    cleanup_path: str | None = None
    input_data: dict[str, str | None]

    if file is not None:
        cleanup_path = await _save_upload_to_temp(file)
        source = cleanup_path
        input_data = {
            "source_type": "upload",
            "path": cleanup_path,
            "filename": file.filename,
            "content_type": file.content_type,
        }
    else:
        normalized_url = (video_url or "").strip()
        if not normalized_url:
            raise HTTPException(status_code=400, detail="video_url must not be empty")
        # SSRF fail-fast at request time: reject unsafe targets with a 400
        # *before* a job row is created. The background download re-validates
        # at connect time via SafeAsyncTransport (defence in depth).
        try:
            await asyncio.to_thread(validate_url, normalized_url)
        except SSRFBlockError as exc:
            # LK-1: the block *reason* can echo the resolved address; the code
            # is the fixed public fact, the detail goes to the log.
            from nexus_ai_agent.api.error_codes import public_error_detail

            raise HTTPException(
                status_code=400,
                detail=public_error_detail(exc, code="VIDEO_URL_REJECTED"),
            ) from exc
        source = normalized_url
        input_data = {
            "source_type": "url",
            "video_url": normalized_url,
            "filename": None,
            "content_type": None,
        }

    input_data = {**input_data, "source": source, "cleanup_path": cleanup_path}
    job_id = await get_creative_registry().create_job("video_edit", input_data)
    return {"job_id": job_id, "status": "pending"}


@app.get("/creative/jobs/{job_id}", deprecated=True)
async def get_job_status(job_id: str, request: Request) -> dict[str, object]:
    # Legacy read gate (task-165, ADR 0006): job rows carry local paths and
    # source URLs — the same fail-closed HMAC gate as the POST. A GET signs
    # "{timestamp}:" + empty body, so any caller that can create jobs (it
    # must hold the key) can also read them; unsigned callers cannot.
    await require_hmac_signature(request)
    job = await get_creative_registry().get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.post("/webhook/telegram")
async def telegram_webhook(request: Request) -> JSONResponse:
    """Receive Telegram webhook deliveries (webhook run-mode, v3.8.0).

    The shared secret (``NEXUS_WEBHOOK_SECRET``) is compared constant-time
    against the header Telegram echoes from ``set_webhook(secret_token=...)``.
    Verified payloads are converted into a PTB ``Update`` (via the
    ``WebhookApplicationAdapter`` in ``bot/app.py`` — the sanctioned telegram
    import boundary) and pushed to the application's update queue; actual
    processing happens on the application's own loop.
    """
    from nexus_ai_agent.bot.app import WebhookApplicationAdapter
    from nexus_ai_agent.bot.webhook import TELEGRAM_SECRET_TOKEN_HEADER

    secret = getattr(request.app.state, "webhook_secret", None)
    if secret is None:
        secret = get_settings().webhook_secret or ""
    provided = request.headers.get(TELEGRAM_SECRET_TOKEN_HEADER)
    if not secret or provided is None or not secrets.compare_digest(provided, secret):
        return JSONResponse({"ok": False, "error": "invalid secret"}, status_code=403)

    application = getattr(request.app.state, "webhook_application", None)
    if application is None:
        # run_webhook() always publishes the application before serving;
        # reaching this means a cold-start race or a misconfiguration.
        # 503 makes Telegram retry the delivery instead of dropping it.
        return JSONResponse(
            {"ok": False, "error": "webhook application not ready"}, status_code=503
        )

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse({"ok": False, "error": "invalid JSON"}, status_code=400)
    if not isinstance(payload, dict):
        return JSONResponse({"ok": False, "error": "invalid payload"}, status_code=400)

    adapter = WebhookApplicationAdapter(application)
    try:
        update = adapter.parse_update(payload)
    except Exception:
        return JSONResponse({"ok": False, "error": "unparsable update"}, status_code=400)
    if update is None:
        # Telegram always includes update_id; anything else is malformed.
        return JSONResponse({"ok": False, "error": "missing update_id"}, status_code=400)

    adapter.enqueue(update)
    return JSONResponse({"ok": True}, status_code=200)
