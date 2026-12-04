# Deploying NEXUS to Koyeb (webhook mode, v3.8.0 — Phase 3)

This guide deploys the bot as a **Koyeb `web` service** that **scales to
zero**: when nobody is talking to the bot, the instance is stopped and costs
nothing. Telegram updates arrive as HTTPS POSTs (`webhook mode`) instead of
the bot pulling them forever (`polling mode`).

> **Context:** the previous deployment shape was a `worker`-type service
> running the always-on polling loop (`NEXUS_RUN_MODE=polling`). That shape
> keeps running — and keeps billing — 24/7. Phase 3 adds the webhook path so
> a web-type service can sleep.

## How it works (30-second tour)

| Piece | File | Role |
|-------|------|------|
| Run-mode resolution | `src/nexus_ai_agent/bot/webhook.py` | CLI `--mode` > `NEXUS_RUN_MODE` > `polling` |
| Webhook server | same + `src/nexus_ai_agent/api/app.py` | uvicorn serves `POST /webhook/telegram`, DB-free liveness `GET /healthz`, and readiness `GET /readyz` |
| Payload adapter | `src/nexus_ai_agent/bot/app.py` | raw Telegram JSON → PTB `Update` → `application.update_queue` |
| Bind port | `bot/webhook.py` | `PORT` > `DASHBOARD_PORT` > `8000` (Koyeb injects `PORT`) |
| Liveness | `GET /healthz` | no database touch; 200 = process alive |
| Shared secret | `NEXUS_WEBHOOK_SECRET` | Telegram echoes it in `X-Telegram-Bot-Api-Secret-Token`; verified constant-time, mismatches get `403` |

## Prerequisites

- A Telegram bot token (from [@BotFather](https://t.me/BotFather)).
- A public HTTPS URL for the service (Koyeb provides one, e.g.
  `https://<app-name>-<org-name>.koyeb.app`).
- The [Koyeb CLI](https://www.koyeb.com/docs/cli) (optional — you can do all
  of this in the web console) and/or a Koyeb API token if you use
  `koyeb.yaml` / Pulumi-style deploy-from-repo.

## Step-by-step

### 1. Generate a webhook secret

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

Keep it; you will paste it into two places (Koyeb env and it is also what
`set_webhook(secret_token=...)` sends to Telegram).

### 2. Push the code

The repository ships a `koyeb.yaml` describing the service. Phase 3 changed
it from `type: worker` to `type: web`, sets `NEXUS_RUN_MODE=webhook`, and
configures the health check at `/readyz`. The separate `/healthz` endpoint
is DB-free liveness; `/readyz` is readiness and returns 503 when the database
or application startup is not ready. Make sure your deploy branch contains
v3.8.0 or newer.

```bash
git checkout main && git pull
git push origin main   # if you deploy-from-repo on push
```

### 3. Create the web service (console path)

1. Koyeb console → **Create Service** → *GitHub* (or *Docker* — the repo has
   a `Dockerfile`).
2. **Service type: `web`** — this is what enables scale-to-zero.
3. Exposed port: Koyeb injects `PORT`; the app honors it automatically
   (`build_webhook_bind()`). Default fallback is `8000`.
4. Health check path: **`/readyz`** (already set in `koyeb.yaml`).
5. Add the environment variables:

   | Variable | Value |
   |----------|-------|
   | `TELEGRAM_BOT_TOKEN` | your BotFather token |
   | `NEXUS_RUN_MODE` | `webhook` |
   | `NEXUS_WEBHOOK_URL` | `https://<app-name>-<org-name>.koyeb.app/webhook/telegram` |
   | `NEXUS_WEBHOOK_SECRET` | the hex string from step 1 |
   | `GEMINI_API_KEY` | *(optional)* for the Gemini engine |
   | `NEXUS_DATABASE_URL` | Required Neon/PostgreSQL URL; set it for manual deployments too |
   | `NEXUS_REQUIRE_POSTGRES` | `true` (required for every production deployment; without it, a missing database URL may select local SQLite) |

6. Deploy, then note the public URL Koyeb assigns.

> **Tip (CLI path):** `koyeb deploy . <app-name> --dockerfile Dockerfile
> --type web --port 8000` then configure `NEXUS_RUN_MODE=webhook`,
> `NEXUS_DATABASE_URL=<Neon URL>`, and `NEXUS_REQUIRE_POSTGRES=true` (plus the
> webhook secrets) with `koyeb env set`. The manifest already sets
> `NEXUS_REQUIRE_POSTGRES=true`; manual console, CLI, and Docker deployments
> must set it explicitly. This is the fail-closed switch: when true, an unset
> or invalid PostgreSQL URL cannot fall back to SQLite. Do not deploy a
> production service without both variables.

### 4. Verify

```bash
curl -i https://<app-name>-<org-name>.koyeb.app/readyz
# → 200 text "ok"; 503 text is DATABASE_UNAVAILABLE, STARTUP_NOT_COMPLETE, or NOT_READY
curl -i https://<app-name>-<org-name>.koyeb.app/healthz
# → 200 {"status":"ok"} when the process is alive (DB-free liveness)
```

Then open a chat with your bot and send a message. The first reply may take
a few seconds — see the trade-off section below. Check the Koyeb logs
(`koyeb logs <app-name>`) for the startup banner; the LLM chain line tells
you which provider answered.

## The scale-to-zero cold-start trade-off (explicitly accepted)

When the service is asleep, the first incoming Telegram update wakes it.
**Waking up takes a few seconds** (image pull/attach, Python boot, LLM chain
init, database connect). During that window Telegram's delivery attempts
fail or time out.

**This is a deliberate, acceptable trade-off — not a bug.** Telegram does
not drop the update: it retries webhook deliveries with a backoff (for
hours), so the user's message is answered a few seconds late instead of
never. In exchange, idle hours cost exactly zero. If a specific bot usage
ever becomes latency-critical, pin the service to at least one always-on
instance (`koyeb scale <app-name> web min=1`) or go back to
`NEXUS_RUN_MODE=polling` on a `worker`-type service — both remain
first-class, backward-compatible modes.

Two lifecycle signals are intentionally separate:

- `/healthz` answers without touching the database, so operators can distinguish
  a live process from a dead one even during a database outage.
- Koyeb gates traffic on `/readyz`, which waits for database usability and bot
  startup state. A `503` means the instance is not ready for traffic; Koyeb may
  restart or replace it according to the service health policy, but restarting
  cannot repair a persistent database outage.
- Verified-but-not-yet-processable webhook requests get `503` (not `200`),
  which makes Telegram retry rather than drop, closing the tiny startup race.

## Operational notes

- **Secret check:** deliveries whose `X-Telegram-Bot-Api-Secret-Token`
  header does not match `NEXUS_WEBHOOK_SECRET` are rejected with `403`.
  If you rotate the secret, update it in Koyeb env and the service will
  re-register it with Telegram on next start (`set_webhook`).
- **Shutdown:** on scale-in Koyeb sends `SIGTERM`; uvicorn stops accepting
  requests, drains in-flight ones, then the bot application is stopped and
  shut down cleanly (`run_webhook()`). Updates that were accepted (HTTP 200)
  but not yet processed when the process exits are lost — Telegram will not
  re-deliver those. This is bounded (in-flight seconds) and acceptable for a
  chat bot.
- **State:** `NEXUS_DATABASE_URL` (Neon/PostgreSQL) is required for durable
  application records and LangGraph checkpoints. It does **not** persist the
  execution queue: the queue remains a SQLite sidecar at `<db>.jobs.sqlite3`
  (`worker.py::job_queue_db_path`), and queue-managed creative job artifacts
  are published under that sidecar’s `.artifacts` directory. Neither is
  covered by PostgreSQL durability; both are on Koyeb’s ephemeral instance
  disk and can disappear across scale-to-zero/restarts. The legacy
  `/creative/video-edit` path instead stages downloaded input and writes
  its output under `settings.creative_temp_dir` (default `data/creative`); do
  not look for those files in the queue `.artifacts` directory or treat them
  as durable across instance restarts.
- **Maintenance:** `.github/workflows/maintenance.yml:57-59` emits a warning
  on a scheduled run without `NEXUS_DATABASE_URL` and switches to CI/local
  mode. That mode runs `ci_selftest --only all` (local SQLite backup, restore,
  reconciliation, and housekeeping checks); the restore-drill job also builds
  a local application-schema artifact and restores it. These are local
  self-tests, not production PostgreSQL backups; no production database or
  remote backup provider is exercised without the URL. The workflow behavior
  is unchanged.
- **Backward compatibility:** existing `worker`-type deployments keep
  running `NEXUS_RUN_MODE=polling` (the Dockerfile default). Nothing about
  the polling path changed in Phase 3.

### Docker Compose dashboard and single-queue ownership

`docker-compose.yml` starts `nexus_ai_agent.api.app:app` in a separate
`dashboard` container. It has no `./data` volume, unlike `bot` (Compose lines
7–8). Its dashboard endpoints call `get_session()`; when both containers have
the same `NEXUS_DATABASE_URL`, those application-record queries reach the same
PostgreSQL database. Without that URL, each container uses its own configured
SQLite file; the dashboard's container-local file is not the bot's mounted
`./data` file (`storage/db.py::get_session`).

The queue is separate from that database selection: `api/app.py::get_creative_registry`
constructs an `InProcessJobQueue` at `job_queue_db_path(settings.db_path)`;
`worker.py::job_queue_db_path` appends `.jobs.sqlite3`, and the API registers
artifacts under `<queue-sidecar>.artifacts`. Because the dashboard has no shared
volume, it creates its own queue sidecar and artifacts directory in **both**
PostgreSQL and SQLite modes. This is not harmless: the dashboard API has
submission routes (`api/app.py::create_video_edit_job` and
`api/studio.py::submit_studio_render`), while its lifespan acquires queue
ownership and resumes jobs (`api/app.py::_api_lifespan`). It is therefore a
second independent queue/executor, contrary to the one-queue ownership rule
(documented in `docs/architecture/JOB_LIFECYCLE.md` §3a); the Compose dashboard
is not read-only and does not share the bot’s queue sidecar or artifact
directory. Do not expose its submission routes as if they were the bot's queue.

Do not solve this by mounting the bot's SQLite directory read-only: SQLite WAL
readers may need to create/use the `-shm` file, and sharing one SQLite database
between containers is fragile even with a shared writable mount. The repository's
default Compose bot uses the Dockerfile's polling command and does not serve an
HTTP API, so routing dashboard operations through that bot is **not currently
available** in the default Compose topology. A future or separately configured
single-queue-owner topology could route dashboard requests through a bot API,
but it must first provide and verify that API and avoid a second executor. A
shared PostgreSQL URL only centralizes application records; it does not
centralize the SQLite queue.
