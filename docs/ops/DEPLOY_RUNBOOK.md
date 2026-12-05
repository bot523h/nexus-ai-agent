# Deploy Runbook — NEXUS AI on Koyeb (webhook, scale-to-zero)

**Scope:** production deploys of the `bot` web service described by
`koyeb.yaml`. Companion docs: `docs/ops/deployment-koyeb.md` (first-time setup),
`docs/ops/NEON_LIFECYCLE_RUNBOOK.md` (database lifecycle).

**Golden rule:** every deploy ends with the smoke script green. If smoke is
red, roll back first and debug second.

```bash
python scripts/deploy_smoke.py --strict                       # offline: manifest + repo contract
python scripts/deploy_smoke.py --strict --url https://<app>.koyeb.app   # + live probes
python scripts/deploy_smoke.py --strict --url "$BASE"
```

Exit status: `0` = ship it, `1` = a check failed, `2` = bad CLI usage.
Unit coverage lives in `tests/unit/test_deploy_smoke.py` and
`tests/unit/test_deploy_smoke_readyz.py`.

### Probes: liveness vs readiness (not the same thing)

| Endpoint | Means | Semantics |
|---|---|---|
| `GET /healthz` | the PROCESS is up, accepting requests | static `{"status": "ok"}` — DB-free liveness only; it does not establish readiness |
| `GET /readyz` | DB usability and completed application/bot startup | `200` plain text `ok`; otherwise `503` with one fixed body: `DATABASE_UNAVAILABLE` (DB probe failed), `STARTUP_NOT_COMPLETE` (DB works but startup is incomplete), or `NOT_READY` (both are unready). It never returns deploy identity, exception details, credentials, or filesystem paths. This is the Koyeb health-check path in `koyeb.yaml` |

Readiness semantics (pinned by `tests/unit/test_readyz_identity.py`):

- the probe uses a fresh short-lived connection, **never** the app pool —
  a probe must not be able to create/mutate anything;
- sqlite leg checks the file's 16-byte header *and* the schema page: a
  garbage file fails readiness even when an intact WAL would let queries
  through (that case is corruption, not health);
- `503` after a deploy = do not promote traffic; use the fixed response body
  to distinguish `DATABASE_UNAVAILABLE`, `STARTUP_NOT_COMPLETE`, and
  `NOT_READY`; inspect sanitized service logs for diagnostic context;
- Koyeb's configured `/readyz` check returns `503` when the database or bot
  startup state is not ready. Koyeb will not mark that instance ready for
  traffic and may restart/replace it according to the service health policy;
  a persistent database outage is not repaired by restarting the app. Use
  `/healthz` only to distinguish a live process from a dead one.

### Koyeb durability and scheduled maintenance

`NEXUS_DATABASE_URL` makes application records and LangGraph checkpoints use
PostgreSQL, but it does **not** move the in-process job queue to PostgreSQL.
The queue is a SQLite sidecar at `<db>.jobs.sqlite3` (`worker.py::job_queue_db_path`);
queue-managed artifacts are published under that sidecar’s `.artifacts`
directory. Both are outside PostgreSQL durability and on Koyeb’s ephemeral
instance disk, so they can disappear across scale-to-zero/restarts. The legacy
`/creative/video-edit` URL-download path stages input in
`settings.creative_temp_dir` (default `data/creative`), not the queue
`.artifacts` directory; its input staging and generated output are local and
not durable across instance restarts.

In `.github/workflows/maintenance.yml`, when a scheduled run has no
`NEXUS_DATABASE_URL`, the workflow emits `::warning` and selects CI/local mode.
The `ci_selftest --only all` step exercises local SQLite backup, restore,
reconciliation, and housekeeping checks; the restore-drill job also builds a
local application-schema artifact and restores it. These checks do **not** run
a production PostgreSQL backup or exercise the remote backup provider. The
workflow behavior is unchanged.

---

## 1. Preflight (before every deploy)

1. Branch is green on `main` (CI: ruff, format, mypy, pytest).
2. Offline smoke passes from the exact commit you will deploy:
   `python scripts/deploy_smoke.py --strict`.
3. Production secrets exist in the Koyeb console (never in git):
   `TELEGRAM_BOT_TOKEN`, `NEXUS_WEBHOOK_URL`, `NEXUS_WEBHOOK_SECRET`, and a
   valid `NEXUS_DATABASE_URL`. Set `NEXUS_REQUIRE_POSTGRES=true` for every
   production deployment, including manual console/CLI/Docker deployments;
   this is what prevents an unset or invalid URL from silently selecting
   SQLite. The manifest sets it, but manual paths must set it explicitly.
4. If the deploy includes a database migration, apply it **before**
   switching traffic (see the Neon runbook), and keep the migration
   backward-compatible with the currently running revision.

## 2. Deploy

Deploy-from-repo (push to the tracked branch) or console **Redeploy**.
Koyeb builds from `Dockerfile`, starts the `web` service, and gates traffic
on `GET /readyz` (see `koyeb.yaml`). The DB-free `GET /healthz` remains a
liveness probe only; it does not override a failed readiness check.

Watch the first boot for the startup banner and the LLM-chain line:

```bash
koyeb logs <app-name> --type build   # build phase
koyeb logs <app-name>                # runtime: banner + provider line
```

## 3. Smoke (after every deploy)

```bash
BASE=https://<app-name>-<org-name>.koyeb.app
python scripts/deploy_smoke.py --strict --url "$BASE"
```

Expected: all checks green — manifest shape and persistence policy, repo
contract, `healthz` liveness, `readyz` readiness, and the `webhook-gate` probe (a bogus secret must get `403`,
proving the secret gate is live; rejections happen before any processing,
so the probe is side-effect free).

Then send the bot one real message. On a cold start the first reply lags a
few seconds (accepted trade-off — Telegram retries; see
`docs/ops/deployment-koyeb.md`).

## 4. Rollback

Koyeb keeps previous revisions. Roll back from the console (**Service →
Revisions → Rollback**) or the CLI, then re-run live smoke. `/readyz`
intentionally exposes readiness only; verify the selected revision in Koyeb
console/logs rather than expecting deployment identity from the endpoint:

```bash
koyeb redeploy <app-name> --revision <previous>   # or console rollback
python scripts/deploy_smoke.py --strict --url "$BASE"
```

The rollback decision matrix:

| Signal | Meaning | Action |
|---|---|---|
| `readyz` 503 after deploy | DB and/or application startup is unready; body is a fixed reason enum | do not promote; inspect sanitized logs and roll back if needed |
| `readyz` 200 | DB probe and application startup are ready | confirm revision separately in Koyeb; readiness does not reveal build identity |
| `webhook-gate` ≠ 403 for a bogus secret | secret gate dead or misconfigured | roll back; check `NEXUS_WEBHOOK_SECRET` rollout |

Rollback semantics recorded (mission contract): the console/CLI rollback
itself is platform-owned and cannot be live-rehearsed from this
repository. Repo-side fixed-reason readiness handling is pinned in
`tests/unit/test_deploy_smoke_readyz.py`; exact deployed revision identity is
checked through Koyeb controls, not `/readyz`.

If the bad revision ran a migration, check the Neon runbook before rolling
back: code rollback is safe only while the migration stays
backward-compatible.

## 5. Wiring smoke into CI (post-#33)

> `.github/workflows/` is owned by the in-flight PR #33. Do **not** edit
> workflows until it merges; then add this job verbatim:

```yaml
deploy-smoke:
  runs-on: ubuntu-latest
  steps:
    - uses: actions/checkout@v4
    - uses: actions/setup-python@v5
      with:
        python-version: "3.12"
    - run: pip install pyyaml
    - run: python scripts/deploy_smoke.py --strict
```

Live probes (`--url`) stay a manual post-deploy step: CI has no production
URL and must never touch production.

## 6. Incident quick-reference

| Symptom | First check | Likely cause |
|---|---|---|
| `/healthz` non-200 | `koyeb logs`, `koyeb describe` | crashed boot / bad env (smoke `manifest` catches shape drift) |
| Bot silent, health green | bot chat + Koyeb logs | cold start (wait, Telegram retries) or wrong `NEXUS_WEBHOOK_URL` |
| All webhooks `403` | secret rotation history | `NEXUS_WEBHOOK_SECRET` mismatch between console and Telegram |
| State lost after idle | `NEXUS_DATABASE_URL` set? | scale-to-zero wiped local disk — use Neon (see Neon runbook) |
| Smoke `manifest` red | `git diff koyeb.yaml` | deploy shape drifted from the documented contract |

Secret rotation: generate (`python -c "import secrets;
print(secrets.token_hex(32))"`), update Koyeb env, redeploy — the service
re-registers the secret with Telegram on next start — then re-run live
smoke.

---

## Security notes for the v3.13.0 remediation round

These are operator-facing facts about the deployment, not a description of
aspirations. Read them before exposing a Studio surface.

### Credentials are not identities

**The shared dashboard token is a service-level credential, not a human
identity.** It authenticates *a* client, not *a person*. The real-media slice
therefore binds it to exactly one server-side principal
(`NEXUS_STUDIO_CALLER_ACTOR_ID`) and records `identity_assurance =
SHARED_CREDENTIAL_ASSERTED_ACTOR` on every response. If you need per-human
attribution, provision the gateway role key (`NEXUS_STUDIO_GATEWAY_ROLE_KEY`) and
issue signed, single-use assertions — that path reports
`GATEWAY_ASSERTED_ACTOR` instead.

### Do not set the media-slice secrets before this round is merged

`NEXUS_MEDIA_SLICE_DB_PATH`, `NEXUS_MEDIA_SLICE_CAS_DIR`,
`NEXUS_MEDIA_INPUT_ROOT` and `NEXUS_MEDIA_SLICE_SIGNING_KEY` change meaning in
this round: the input root becomes mandatory and fail-closed (503
`MEDIA_INPUT_ROOT_NOT_CONFIGURED`), and the database stops carrying the key. A
deployment still running the previous code will behave differently from one
running this code with the same variables. Merge first, then configure.

`NEXUS_MEDIA_INPUT_ROOT` must be one directory containing only media you are
willing to have decoded. Symlinks anywhere under it are refused, and a path
outside it is indistinguishable from a missing file.

### SQLite WAL is not shared

A SQLite database in WAL mode cannot be safely reached from two containers.
Use shared PostgreSQL, or reach the bot API for the Compose dashboard, and never
mount the database read-only from a second container — reads through a second
mount do not see the writer's WAL and will silently serve stale rows.

### The Koyeb disk is ephemeral

The media-slice signing key lives only in the keyring file beside the ledger
(`<db>.keyring`, mode `0600`, parent directory `0700`). **A lost keyring file
means the ledger cannot be verified** — the orchestrator fails closed rather than
re-keying, because re-keying would silently invalidate every passport already
sealed. Copy the keyring off the ephemeral volume, or accept that the chain dies
with the disk.

### `/healthz` and `/readyz` are different questions

`/healthz` is liveness only: the process is up. `/readyz` answers readiness and
returns `503` with a fixed plain-text reason when a dependency is unavailable. Do
not point a liveness probe at `/readyz`: a dependency outage would restart-loop
the container instead of holding it. Do not merge the two.
