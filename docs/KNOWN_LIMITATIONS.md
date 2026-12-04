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

---

## Engineering & operation-reality facts

The following entries were recorded in the engineering register and are folded into this single register. Authoritative operation counts live in `OPERATION_TRUTH.json`, generated by `python -m nexus_ai_agent.nagar --docs` and checked by `python -m nexus_ai_agent.nagar --check`.

## Static artifact discrepancies

### `OPERATION_MATRIX.json` header vs. `operations` array length

- **Date:** 2026-12-04
- **Status:** Recorded fact (`not a defect fix`; file left unedited per AD-10.2(d))
- **Fact:** [`OPERATION_MATRIX.json`](../OPERATION_MATRIX.json) reports
  `summary.universe_total = 114` (`catalog_total = 70`, `runtime_registry_total = 94`),
  while its `operations` array has length `80`.
- **Generated-file status (AD-10.1):** `OPERATION_MATRIX.json` is **not** in the file
  list generated by `python -m nexus_ai_agent.nagar --docs` (which writes only
  `OPERATION_TRUTH.json`, `OPERATION_CONTRACT_MATRIX.md`, `L0_L4_MATURITY.md`,
  `RECONCILIATION.md`, and `OPERATION_WAVE_PLAN.md`).
- **Command:**

  ```bash
  python -c "import json; d = json.load(open('OPERATION_MATRIX.json')); print('summary.universe_total =', d['summary']['universe_total'], '| len(operations) =', len(d['operations']))"
  ```

---

## Engine reality (census, 2026-12-04)

Each entry below records a verified runtime fact on `main` (`f463a9f66c3af53ec4063ef81a3145838c97b6b0`)
as of `2026-12-04`. None of S1–S6 is a defect fix (`not a defect fix`).

### S1. `SCENE` and `PORTRAIT` federation packs are `BLOCKED` with and without `injected_kernels`

- **Date:** 2026-12-04
- **Disposition:** Recorded fact — `not a defect fix`
- **Fact:** Executing `OperationalPackFederationAdapter("SCENE")` (`nagar.pack.scene.v1`)
  and `OperationalPackFederationAdapter("PORTRAIT")` (`nagar.pack.portrait.v1`) returns
  `ExecutionStatus.BLOCKED` both without and with `injected_kernels`:
  - `nagar.pack.scene.v1` without injection: `status=BLOCKED`, `diagnostics=('missing_required_kernel:scene_neural_kernel',)`
  - `nagar.pack.scene.v1` with `injected_kernels=['scene_neural_kernel']`: `status=BLOCKED`, `diagnostics=('pack_kernel_not_enabled:SCENE',)`
  - `nagar.pack.portrait.v1` without injection: `status=BLOCKED`, `diagnostics=('missing_required_kernel:portrait_neural_kernel',)`
  - `nagar.pack.portrait.v1` with `injected_kernels=['portrait_neural_kernel']`: `status=BLOCKED`, `diagnostics=('pack_kernel_not_enabled:PORTRAIT',)`
- **Command** (using the call pattern in `tests/unit/creative/federation/test_dag_compiler_and_adapters.py:1856-1878`):

  ```bash
  python - <<'PY'
  import shutil, sys, tempfile
  from pathlib import Path
  sys.path.insert(0, str(Path("tests/unit/creative/federation").resolve()))
  import nef_support, test_dag_compiler_and_adapters as td
  from nexus_ai_agent.creative.federation.adapters import OperationalPackFederationAdapter

  root = Path(tempfile.mkdtemp(prefix="nx-census-"))
  try:
      sb = nef_support.Sandbox.create(root)
      for pack, kernel in (("SCENE", "scene_neural_kernel"), ("PORTRAIT", "portrait_neural_kernel")):
          adapter = OperationalPackFederationAdapter(pack)
          op = adapter.manifest.supported_operations[0]
          r1 = adapter.execute(td._sandbox_request(sb, op, {}))
          r2 = adapter.execute(td._sandbox_request(sb, op, {"injected_kernels": [kernel]}, execution_id=f"injected-{pack}"))
          print(f"{adapter.manifest.engine_id} | without_injection: status={r1.status.name} diagnostics={r1.diagnostics}")
          print(f"{adapter.manifest.engine_id} | with_injection:    status={r2.status.name} diagnostics={r2.diagnostics}")
  finally:
      shutil.rmtree(root)
  PY
  ```

### S2. Federation HTTP allowlist exposes only V1; 8-engine V2 pipeline has no HTTP route

- **Date:** 2026-12-04
- **Disposition:** Recorded fact — `not a defect fix`
- **Fact:** `SUPPORTED_PIPELINES` in `src/nexus_ai_agent/api/studio_federation.py` is
  `('NAGAR-GOLDEN-MEDIA-PIPELINE-V1',)`. The 8-engine pipeline
  `NAGAR-CINEMATIC-PRODUCTION-V2` (`run_cinematic_production_pipeline_v2`) exists in
  `src/nexus_ai_agent/creative/federation/golden_pipelines.py`, with `0` references under
  `src/nexus_ai_agent/api/` (no HTTP route).
- **Command:**

  ```bash
  python -c "from nexus_ai_agent.api.studio_federation import SUPPORTED_PIPELINES; from nexus_ai_agent.creative.federation.golden_pipelines import CINEMATIC_PRODUCTION_PIPELINE_V2, run_cinematic_production_pipeline_v2; print('SUPPORTED_PIPELINES =', SUPPORTED_PIPELINES); print('CINEMATIC_PRODUCTION_PIPELINE_V2 =', CINEMATIC_PRODUCTION_PIPELINE_V2)"
  grep -rn "CINEMATIC_PRODUCTION_PIPELINE_V2\|NAGAR-CINEMATIC-PRODUCTION-V2\|run_cinematic_production_pipeline_v2" src/nexus_ai_agent/api/ || echo "api_matches=0"
  ```

### S3. `HYPERION` has a CommandBus gateway but is not in `build_engine_fleet()`

- **Date:** 2026-12-04
- **Disposition:** Recorded fact — `not a defect fix`
- **Fact:** `HYPERION` is registered in `src/nexus_ai_agent/creative/studio/engine_capabilities.py`
  (`OPERATION_HYPERION_VERIFY_MEDIA = 'cinema.hyperion_verify_media'`;
  `ENGINE_CAPABILITIES` engines: `['omega', 'veritas', 'chronos', 'atlas', 'morpheus', 'hyperion']`),
  but is absent from `build_engine_fleet()` (`hyperion_in_fleet = False`).
  `build_engine_fleet()` returns 15 manifest ids:
  1. `nagar.aethel.director.v1`
  2. `nagar.titan.compiler.v1`
  3. `nagar.atlas.environment.v1`
  4. `nagar.morpheus.identity.v1`
  5. `nagar.chronos.continuity.v1`
  6. `nagar.omega.acoustics.v1`
  7. `nagar.veritas.court.v1`
  8. `nagar.prometheus.governance.v1`
  9. `nagar.pack.edit.v1`
  10. `nagar.pack.caption.v1`
  11. `nagar.pack.delivery.v1`
  12. `nagar.pack.motion.v1`
  13. `nagar.pack.scene.v1`
  14. `nagar.pack.portrait.v1`
  15. `nagar.pack.slideshow.v1`
- **Command:**

  ```bash
  python -c "from nexus_ai_agent.creative.federation.adapters import build_engine_fleet; from nexus_ai_agent.creative.studio.engine_capabilities import ENGINE_CAPABILITIES, OPERATION_HYPERION_VERIFY_MEDIA; ids = [a.manifest.engine_id for a in build_engine_fleet()]; print(OPERATION_HYPERION_VERIFY_MEDIA, [e.engine for e in ENGINE_CAPABILITIES], len(ids), ids, any('hyperion' in i.lower() for i in ids))"
  ```

### S4. `build_llm_provider(Settings())` returns `FakeLLMProvider` when provider env vars are unset

- **Date:** 2026-12-04
- **Disposition:** Recorded fact — `not a defect fix`
- **Fact:** With all provider environment variables cleared (`env -i` with `PATH` and
  `PYTHONPATH` only), `build_llm_provider(Settings())` returns `FakeLLMProvider` with
  label `FakeLLM (no providers configured, no GGUF model found)`.
- **Command:**

  ```bash
  env -i PATH="<venv>/bin:/usr/bin:/bin" PYTHONPATH="/home/user/nexus-ai-agent/src" PYTHONDONTWRITEBYTECODE=1 \
    python -c "from nexus_ai_agent.config.settings import Settings; from nexus_ai_agent.llm.litellm_provider import build_llm_provider; p, label = build_llm_provider(Settings()); print(type(p).__name__, '|', label)"
  ```

### S5. Default image provider is Pollinations when `NEXUS_IMAGE_GEN_PROVIDER` is unset

- **Date:** 2026-12-04
- **Disposition:** Recorded fact — `not a defect fix`
- **Fact:** With `NEXUS_IMAGE_GEN_PROVIDER` unset (`env -i`), `Settings().image_gen_provider`
  is `'pollinations'` and `get_image_gen_provider()` returns `PollinationsAdapter`
  (`provider='pollinations'`, `model='flux'`).
- **Command:**

  ```bash
  env -i PATH="<venv>/bin:/usr/bin:/bin" PYTHONPATH="/home/user/nexus-ai-agent/src" PYTHONDONTWRITEBYTECODE=1 \
    python -c "from nexus_ai_agent.config.settings import Settings; from nexus_ai_agent.application.image_generation import get_image_gen_provider; s = Settings(); p = get_image_gen_provider(); print('setting=', s.image_gen_provider, '| class=', type(p).__name__, '| provider=', p.provider, '| model=', p.model)"
  ```

### S6. `nagar --federation` passport digest differs between runs (`verification_ms` is signed)

- **Date:** 2026-12-04
- **Disposition:** Recorded fact — `not a defect fix`
- **Fact:** While the compiled DAG digest is constant across runs
  (`sha256:c0137e284ce3f21711d59b150849bcaf22a12a5a19dc7647acbb85cc2d06a4a7`), the
  sealed passport digest returned by `python -m nexus_ai_agent.nagar --federation`
  differs across consecutive runs because `verification_ms` (`time.monotonic()` timing
  in `src/nexus_ai_agent/creative/federation/golden_pipelines.py:1134,1153,1607,1619`)
  is signed into the passport. Consecutive runs on 2026-12-04 produced distinct
  passport digests:
  - Run 1: `sha256:4a6a190ce7064c460f6de7ba13b1809dcc86390bf56cead2edd2156169ab2240`
  - Run 2: `sha256:d8b2191e9ab1c592595f5692d088b443b84fb322cac3c87b0b89fc07447a601a`
  Therefore the federation passport digest is not byte-reproducible across runs.
- **Command:**

  ```bash
  python -m nexus_ai_agent.nagar --federation | grep -E "FEDERATION: (dag|passport|verdict):"
  python -m nexus_ai_agent.nagar --federation | grep -E "FEDERATION: (dag|passport|verdict):"
  ```
