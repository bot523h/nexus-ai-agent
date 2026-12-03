# AGENTS.md — NEXUS AI Agent

## What this is
A Python Telegram bot (NEXUS AI Agent) with a FastAPI dashboard. The dashboard
is the web entry point (served on port 3000 in the Base44 setup). The bot itself
is a background Telegram polling service.

## Architecture
- **Dashboard**: `uvicorn nexus_ai_agent.api.app:app` — FastAPI app at
  `src/nexus_ai_agent/api/app.py`, serves an HTML dashboard + JSON API
  (`/api/dashboard/stats`, `/api/dashboard/recent_users`).
- **Bot**: `python -m nexus_ai_agent.cli run-bot --mode polling` — needs
  `TELEGRAM_BOT_TOKEN` and heavy ML deps (torch, llama-cpp-python, chromadb,
  sentence-transformers). NOT included in the Base44 compose by default.
- **DB**: SQLite by default (`data/app.sqlite`), Alembic migrations at
  `migrations/`. Set `NEXUS_DATABASE_URL` for PostgreSQL.
- **Redis**: used by Celery workers/beat (bot background tasks).

## Base44 setup
- `docker-compose.base44.yml` runs: `redis`, `migrate` (one-shot Alembic),
  `dashboard` (uvicorn with `--reload` on port 3000).
- Only lightweight deps are installed for the dashboard (fastapi, sqlmodel,
  sqlalchemy, aiosqlite, alembic, structlog, httpx, typer). Heavy ML deps are
  NOT installed — the dashboard import chain doesn't need them.
- Source is bind-mounted at `/app`; `PYTHONPATH=/app/src`.
- Secrets: `TELEGRAM_BOT_TOKEN` (BotFather), `GEMINI_API_KEY` (Google AI Studio).
  Both optional for the dashboard; required for the bot/AI features.

## Verify it works
```bash
curl http://localhost:3000/                         # HTML dashboard
curl http://localhost:3000/api/dashboard/stats      # JSON stats
```

## Non-obvious quirks
- `storage/__init__.py` re-exports `AIStorageManager` — importing anything from
  `nexus_ai_agent.storage` triggers the providers chain (httpx only, lightweight).
- `llm/__init__.py` imports `GeminiProvider` → `features/ai_chat.py` (httpx only).
- The CLI module-level import `from nexus_ai_agent.llm.provider import LLMProvider`
  triggers `llm/__init__.py` but stays lightweight (no torch/llama-cpp).
- `_REPO_ROOT` in `migrations.py` is computed from `__file__` (parents[3]),
  so it resolves correctly with the bind-mount at `/app`.
- `pip install .` (full deps) is very heavy — avoid unless running the bot.
