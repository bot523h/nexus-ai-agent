# Deploy Runbook — NEXUS AI on Koyeb (webhook, scale-to-zero)

**Scope:** production deploys of the `bot` web service described by
`koyeb.yaml`. Companion docs: `docs/ops/deployment-koyeb.md` (first-time setup),
`docs/ops/NEON_LIFECYCLE_RUNBOOK.md` (database lifecycle).

**Golden rule:** every deploy ends with the smoke script green. If smoke is
red, roll back first and debug second.

```bash
python scripts/deploy_smoke.py --strict                       # offline: manifest + repo contract
python scripts/deploy_smoke.py --strict --url https://<app>.koyeb.app   # + live probes
python scripts/deploy_smoke.py --strict --url "$BASE" --expect-version "$(cat VERSION)"
```

Exit status: `0` = ship it, `1` = a check failed, `2` = bad CLI usage.
Unit coverage lives in `tests/unit/test_deploy_smoke.py` and
`tests/unit/test_deploy_smoke_readyz.py`.

### Probes: liveness vs readiness (not the same thing)

| Endpoint | Means | Semantics |
|---|---|---|
| `GET /healthz` | the PROCESS is up, accepting requests | static `{"status": "ok"}` — DB-free liveness only; it does not establish readiness |
| `GET /readyz` | the app can actually USE its database + identity report | `200 {"status": "ready", version, deploy_git_sha, db:{ok, backend}}` when usable; `503 {"status": "not_ready", db:{ok:false, detail}}` otherwise — always with the failure reason; this is the Koyeb health-check path in `koyeb.yaml` |

Readiness semantics (pinned by `tests/unit/test_readyz_identity.py`):

- the probe uses a fresh short-lived connection, **never** the app pool —
  a probe must not be able to create/mutate anything;
- sqlite leg checks the file's 16-byte header *and* the schema page: a
  garbage file fails readiness even when an intact WAL would let queries
  through (that case is corruption, not health);
- `503` after a deploy = do not promote traffic; roll back and inspect logs;
- `deploy_git_sha` is reported **only** when the platform bakes
  `NEXUS_DEPLOY_GIT_SHA` into env (set it from the build revision); it is
  reported as `null` otherwise, never invented.
- Koyeb's configured `/readyz` check returns `503` when the database or bot
  startup state is not ready. Koyeb will not mark that instance ready for
  traffic and may restart/replace it according to the service health policy;
  a persistent database outage is not repaired by restarting the app. Use
  `/healthz` only to distinguish a live process from a dead one.

### Koyeb durability and scheduled maintenance

`NEXUS_DATABASE_URL` makes application records and LangGraph checkpoints use
PostgreSQL, but it does **not** move the in-process job queue to PostgreSQL.
The queue is a SQLite sidecar at `<db>.jobs.sqlite3` (`worker.py::job_queue_db_path`)
and creative artifacts are written under its local `.artifacts` directory.
Those files are not covered by PostgreSQL durability and are ephemeral on
Koyeb's scale-to-zero web filesystem. Do not treat accepted queue work or local
artifacts as restart-durable there.

In `.github/workflows/maintenance.yml:57-59`, when a scheduled run has no
`NEXUS_DATABASE_URL`, the workflow emits `::warning` and runs only the local
SQLite WAL self-test; **no production PostgreSQL backup runs**. Owner decision
pending: should scheduled runs fail without the URL?

---

## 1. Preflight (before every deploy)

1. Branch is green on `main` (CI: ruff, format, mypy, pytest).
2. Offline smoke passes from the exact commit you will deploy:
   `python scripts/deploy_smoke.py --strict`.
3. Secrets exist in the Koyeb console (never in git): `TELEGRAM_BOT_TOKEN`,
   `NEXUS_WEBHOOK_URL`, `NEXUS_WEBHOOK_SECRET`, plus `GEMINI_API_KEY` and
   `NEXUS_DATABASE_URL` when those features are wanted.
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

Expected: 10 checks green — manifest shape, repo contract, `healthz`
liveness, and the `webhook-gate` probe (a bogus secret must get `403`,
proving the secret gate is live; rejections happen before any processing,
so the probe is side-effect free).

Then send the bot one real message. On a cold start the first reply lags a
few seconds (accepted trade-off — Telegram retries; see
`docs/ops/deployment-koyeb.md`).

## 4. Rollback

Koyeb keeps previous revisions. Roll back from the console (**Service →
Revisions → Rollback**) or the CLI, then re-run live smoke **with the
identity check**, which is also the rollback-verification step:

```bash
koyeb redeploy <app-name> --revision <previous>   # or console rollback
python scripts/deploy_smoke.py --strict --url "$BASE" --expect-version "<previous-version>"
```

Rollback ⟺ the runtime reports the previous version at `/readyz` again.
The rollback decision matrix:

| Signal | Meaning | Action |
|---|---|---|
| `readyz` 503 after deploy | cannot serve data (env/migration/db) | roll back, read logs |
| `readyz` 200 but version ≠ expected | stale or wrong build got promoted | roll back or redeploy; identity gate caught drift |
| `webhook-gate` ≠ 403 for a bogus secret | secret gate dead or misconfigured | roll back; check `NEXUS_WEBHOOK_SECRET` rollout |

Rollback semantics recorded (mission contract): the console/CLI rollback
itself is platform-owned and cannot be live-rehearsed from this
repository — status: IMPLEMENTED + documented, LIVE LEG NOT OWNER-PROVEN
here. Everything repo-side (`--expect-version` gate, 503 handling) is
regression-pinned in `tests/unit/test_deploy_smoke_readyz.py`.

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
