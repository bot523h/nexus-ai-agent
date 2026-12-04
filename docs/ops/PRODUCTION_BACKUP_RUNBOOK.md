# Production backup runbook (BK-1)

**Status:** open. No production PostgreSQL backup has been executed.

The `backup-db` job in `.github/workflows/maintenance.yml` runs every night at
03:17 UTC and on manual dispatch. On `main` before the v3.13.0 remediation round
it reported **success** while performing no backup at all: with
`NEXUS_DATABASE_URL` unset it silently fell through to a local SQLite WAL
self-test and emitted only an `::notice::`. Issue #85 has been open since
25 September on exactly this.

## What the job does now

If `NEXUS_DATABASE_URL` is empty:

1. it still runs the local SQLite WAL self-test (that part is real and stays);
2. it appends this line to the run summary:

   ```
   BACKUP NOT EXECUTED: NEXUS_DATABASE_URL is not configured; only a local SQLite self-test ran.
   ```

3. it emits an `::warning::` annotation (schedule) or `::notice::` (dispatch);
4. and if the repository variable `NEXUS_REQUIRE_PROD_BACKUP` equals the string
   `true`, it **exits non-zero** instead of reporting success.

The default is `false`, so a green run is still possible today — but it can no
longer be green *and silent*. Once you complete the drill below, set the
variable and the ambiguity disappears for good.

## What you must do

1. **Set the secret.** Repository → Settings → Secrets and variables → Actions →
   `NEXUS_DATABASE_URL` = the production PostgreSQL URL (not SQLite; the
   preflight refuses SQLite on purpose).
2. **Set the blob tier.** The production path needs either the complete B2 tier
   (`NEXUS_B2_KEY_ID`, `NEXUS_B2_APPLICATION_KEY`, `NEXUS_B2_BUCKET`,
   `NEXUS_B2_ENDPOINT`, `NEXUS_B2_REGION`) or the complete R2 tier
   (`R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`).
   A partial tier is an `::error::` and a non-zero exit, by design.
3. **Run it manually.** Actions → `maintenance` → *Run workflow*. Confirm the
   summary says the dump was produced rather than the `BACKUP NOT EXECUTED` line,
   and that the object exists in the bucket.
4. **Perform one restore drill.** Follow `docs/ops/DISASTER_RECOVERY_RUNBOOK.md`
   against a scratch database. A backup that has never been restored is a
   hypothesis, not a backup.
5. **Flip the switch.** Settings → Secrets and variables → Actions → Variables →
   `NEXUS_REQUIRE_PROD_BACKUP` = `true`.

## What this runbook does not claim

- It does not claim a backup exists. None does.
- It does not claim the restore drill has been performed. It has not.
- It does not claim the job is now safe to leave unconfigured — only that it can
  no longer be green *and* silent, and that it fails loudly once you ask it to.

The `reconcile-artifacts` job in the same workflow has the same empty-URL
fallthrough. It is out of scope for this remediation round and remains as it was;
treat its green result with the same suspicion until it is fixed.
