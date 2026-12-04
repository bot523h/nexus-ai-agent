# Known limitations

A register of what this repository does **not** do, gathered after the v3.13.0
remediation round. Anything here is a limit, not a bug report: each entry says
what is true today and what would have to change for it to stop being true.

Status vocabulary throughout this project: `FIXED`,
`ALREADY-FIXED-ON-MAIN`, `DEFERRED`, `BLOCKED-DESIGN`, `BLOCKED-ENV`.
Nothing here is claimed as FIXED.

## 1. The wave-9 slice store is local and non-authoritative

Invariant 19 is **PARTIAL** for the real-media vertical slice, and the recorded
decision is **option A**: the slice keeps its own local SQLite evidence store and
does not claim to be the canonical execution authority. A second passport chain
(from #381, item F-03) is documented as option A and is *not* being unified in
this round. The word "Production" in the slice orchestrator's module docstring
was corrected to "Local" because the store is exactly that.

*What would change it:* a single ledger absorbing the slice's passports, which is
a design change, not a patch.

## 2. `IN_PROGRESS` claim leases have a deadline, not a reaper

A crashed worker used to leave a claim in `IN_PROGRESS` forever: the retry got a
permanent `409`. Since LK-1 (D-0047) the row carries `claim_epoch` and
`lease_expires_ns`, `NEXUS_MEDIA_SLICE_CLAIM_TTL_S` ([60, 86400], default 900)
sets the length, an expired lease is reclaimed with `claim_epoch + 1`, and every
later write is fenced on the epoch, so the worker that lost the lease cannot seal
or delete. What is still true — and this is the limitation — is that the reclaim
happens *on the next attempt*, not on a timer: nothing sweeps expired claims, no
metric reports them, and a key nobody retries stays claimed with an expired lease
until someone does. An operator looking at a stuck slice still has to intervene.

*What would change it:* a sweeper (or a lease index and a dashboard query) that
reclaims or reports expired claims without a retry, plus a test that a reclaim by
the sweeper and a reclaim by a retry cannot both win — that is the epoch fence's
job, and it would need its own negative control.

## 3. Mutation-harness limits

The mutation campaigns are sequential, mutate a copy of the tree, and score a
mutant `VALID_KILL` only when the suite fails for the expected reason. The
harness has a per-mutant timeout. It is not a substitute for an adversarial
review: a mutant that survives is a statement about the *tests*, not about the
code, and the campaigns cover the modules they name — not the whole package.

The remediation campaign (`scripts/run_remediation_guard_mutations.py`) adds two
honest caveats of its own. First, one of its twelve mutants is **equivalent** and
is labelled as such rather than tuned until it dies: dropping the open-time size
budget in the staging helper changes *when* an oversize source is refused, not
*whether*, because the in-copy budget raises the identical `SOURCE_TOO_LARGE`
code for the same input. A campaign that reported "12/12 killed" here would be
reporting a number it had engineered. Second, the campaign proves the eleven
guards it removes are load-bearing *for the assertions in this repository*; it
does not prove the assertions are the complete set. Two of them were not, and
were found this way: the before/after `fstat` comparison and the in-copy budget
each had a test that a *different* check could satisfy.

## 4. N=3 statistics

Every benchmark in `docs/audits/benchmarks/` runs three trials. With N=3, `p95`
is by construction the maximum observation. **It is not a production
tail-latency estimate** and no artifact in this repository claims it is. The
numbers that carry information at this N are `min`, `median` and `stddev`.

A "Golden Certification" figure is the pooled time of `iterations_per_trial`
iterations of a fifteen-operation certification. A single-iteration number is
**DERIVED** (value / `iterations_per_trial`) and is labelled as such wherever it
appears. `peak_wavefront_ram_mb` is an **ANALYTIC_MODEL** — the largest sum of
declared node budgets in one wavefront batch — not a measured RSS; the sibling
field `peak_wavefront_ram_mb_basis` says which.

## 5. PostgreSQL test coverage (PG-1)

Real-PostgreSQL integration tests run in the `migrate-postgres` job of
`.github/workflows/ci.yml` against a `postgres` service container. They are a
subset: they exercise migration and the lanes that are PostgreSQL-specific, not
the whole suite twice. SQLite is the default store for every other test.

**SQLite WAL is not shared across containers.** A deployment that puts more than
one container in front of a SQLite file is wrong; use shared PostgreSQL, or reach
the bot API for the Compose dashboard, and never mount the database read-only
from a second container.

## 6. The second passport chain (#381, F-03)

Documented as option A and deliberately left in place. `docs/DECISION_LOG.md`
records it; this register only says it is still two chains.

## 7. Unmapped operation ids (17 of 22)

The canonical operation-ID reconciliation is out of scope for this round: 17 of
22 operation ids have no canonical mapping. Whatever a surface does with an
unknown id today, it does not do it because the mapping exists.

## 8. Queue ownership (R6) is unreproduced

The single-queue-owner defect R6 was **not reproduced** in this round and is
therefore `UNVERIFIED`, not fixed and not refuted. Treat the queue's single-owner
guarantee as unproven.

## 9. Backup status (BK-1)

**No production PostgreSQL backup has been executed.** The `backup-db` job now
says so in every run summary and can be made to fail loudly
(`NEXUS_REQUIRE_PROD_BACKUP=true`), but until the owner configures
`NEXUS_DATABASE_URL` and performs one restore drill, there is no backup. See
`docs/ops/PRODUCTION_BACKUP_RUNBOOK.md`. The `reconcile-artifacts` job in the
same workflow has the same empty-URL fallthrough and was out of scope.

## 10. Ephemeral disks and key material

The Koyeb deployment's disk is ephemeral. The media-slice signing key lives only
in the keyring file beside the ledger (never in the database), so **a lost
keyring file means the ledger cannot be verified** — there is no recovery path,
by design. Back the keyring up out of band or accept that the chain is lost.

## 11. L4 is 0

`OPERATION_TRUTH.json` records L4 as **0**. No surface in this repository is
claimed to be L4-certified, multi-region, or production-ready. Status remains
**NOT READY** until an independent Prober and an independent Conductor pass.
