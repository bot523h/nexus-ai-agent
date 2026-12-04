# Runtime Flows

**Status:** Living document
**Scope:** the end-to-end paths that matter — message handling, creative jobs, the render lane, checkpoint lifecycle, schema bootstrap, webhook/cold-start
**Verified against:** `main` @ `d6876ab378b88b2ccca1187b1f3c51be5bf52657` (2026-11-19).
The previous revision was written on `arena/94286869-nexus-ai-agent` (base `main`
@ `d7bbd147`). That branch is an ancestor of `main` (the GitHub compare API reports `0`
commits ahead / `729` behind on 2026-11-19), so anchoring the flows to
`main` loses nothing and stops the page from pointing at a stale head. A flow
that depends on a specific commit names that commit inline.

Each flow below is written from the code, and each has a **failure contract** — what the user/operator sees when it breaks. "It works" without a failure path is not a flow, it is a hope.

---

## 1. Telegram message → answer

```mermaid
sequenceDiagram
    autonumber
    participant U as User
    participant TG as Telegram Bot API
    participant PTB as PTB Application (bot/app.py)
    participant G as Access guard + rate limiter (group -1)
    participant H as Handler (bot/handlers.py or bot/*_handlers.py)
    participant R as Intent router (orchestration/router.py)
    participant GR as LangGraph state machine (orchestration/graph.py)
    participant LLM as LLM chain (llm/)
    participant M as Long-term memory (features/ai_memory.py)
    participant CK as Checkpointer (storage/langgraph_checkpoint.py)

    U->>TG: command / text
    TG->>PTB: Update
    PTB->>G: first handler group
    alt sender not allowed (deny-by-default)
        G-->>U: localized refusal (error.access_denied / error.owner_only)
    else allowed
        G->>H: pass-through
        H->>R: classify_intent(text) → chat | task | memory
        R->>GR: route (persona selection: phi | qwen | gemma)
        GR->>CK: load thread state (resumable workflow)
        GR->>M: memory reader (opt-in; may be disabled)
        GR->>LLM: complete(prompt, idempotency_key)
        LLM-->>GR: text (provider chain, cooldown-aware)
        GR->>GR: moderation node (phi.moderate)
        GR->>CK: persist checkpoint (lifecycle hook records metadata)
        GR->>M: memory writer (fail-safe: errors never abort the answer)
        GR-->>H: response
        H-->>U: localized reply
    end
```

**Failure contract**
- Denied sender → localised refusal, no engine touched (`bot/access_guard.py`).
- Throttled sender → rate limiter response, no LLM call (`bot/rate_limiter.py`, default 10 messages/60 s).
- Provider failure → the chain moves down (Ollama → Groq → Gemini → OpenRouter); a drained free tier is cooled down, never retried in place ([`LLM_PROVIDERS.md`](LLM_PROVIDERS.md)).
- Checkpoint write failure → the answer still returns; the lifecycle hook logs a redacted structured event and mirrors a metric ([`OBSERVABILITY.md`](OBSERVABILITY.md) §2).
- Memory write failure → swallowed by design (`orchestration/graph.py::_memory_writer`); a memory outage must not become a chat outage.
- Offline fake embeddings → `run_bot` passes the provider selected by `build_llm_provider` to SQLite-backed `LongTermMemory`; when no routed provider, llama.cpp server, or GGUF model is available, the factory selects `FakeLLMProvider`. The file path is `settings.vector_path` (default `data/vector.sqlite`); restart survival depends on that filesystem persisting.

### H5: synthetic embedding stability is not semantic or storage compatibility

- **Reachability and what is proven:** `cli.run_bot` → `build_llm_provider` → `LongTermMemory(settings.vector_path, llm)` → graph memory writer/search. The no-provider factory selects `FakeLLMProvider`. Its SHA-512-derived seed makes the same exact UTF-8 string yield the same 384 finite floats in fresh processes with different `PYTHONHASHSEED` values on the same Python/runtime platform. A focused parity test also observes byte-identical Fake/Gemini synthetic vectors for empty, ASCII, and Unicode inputs; Gemini's `embed()` is itself a deterministic pseudo-vector, not a real embedding endpoint. The focused contract test exercises the actual factory, a SQLite/`sqlite-vec` write and second-process read, exact-text retrieval, A→A/B→B/A↛B thread scoping, concurrent fake-provider calls, and simultaneous factory-process writers sharing one SQLite file.
- **Semantic and portability limits:** the values are synthetic pseudo-vectors. Repeatability is not semantic similarity, paraphrase recall, a collision-free identity, or evidence about real-provider quality. Text is not Unicode-normalized. Cross-Python-minor and cross-architecture serialized-byte reproducibility are explicitly excluded: the test compares processes on one runtime/platform, and `LongTermMemory` serializes floats with native `struct` format.
- **Legacy compatibility is not fixed:** the current `memories` schema stores `(id, thread_id, content, embedding)` without a provider/algorithm version. Changing the Fake seed does not re-embed old rows; a file can contain vectors from the old process-salted Fake or a different provider. The text column is not rewritten by this change, but without versioning/rebuild the dense search can misrank or omit it after an upgrade or provider switch. The 384-dimension parity documented for current synthetic providers is not proof for historical or mixed-provider rows.
- **Provider/data validation remains incomplete:** `LLMProvider.embed` exposes only `list[float]`; the current `LongTermMemory.store` path does not reject wrong-width or non-finite vectors. A vector-query exception can be silently converted to recency results, while provider failures at graph boundaries are swallowed rather than reported as a typed recall outcome. FakeLLM's own output shape/range is tested; that does not establish the generic provider contract.
- **Isolation is thread-scoped, not user-authorized:** memory SQL filters by `thread_id`, and the H5 test proves separation for two distinct thread IDs. The Telegram graph uses `tg:{chat_id}` as its thread ID, so members of one group chat share a thread. The H5 test does not prove per-user authorization, group-member isolation, or cache isolation.
- **Production durability is unverified:** `vector_path` is a separate local SQLite file. `maintenance.create_backup` backs up `settings.db_path`, not `vector_path`, and the Koyeb runbook says local `data/` is ephemeral on web instances. A local process-restart test is not evidence of scale-to-zero persistence, backup/restore, or a live deployment guarantee.

## 2. Slideshow: uploads → durable job → one FFmpeg encode → delivery

```mermaid
sequenceDiagram
    autonumber
    participant U as User
    participant SH as bot/slideshow_handlers.py
    participant Q as InProcessJobQueue (SQLite sidecar)
    participant W as worker.default_job_handlers
    participant A as creative/slideshow/worker_adapter.py
    participant S as creative/slideshow/service.py
    participant B as CommandBus + slideshow pack (pure)
    participant L as Render lane (creative/slideshow/ffmpeg.py)
    participant N as bot/slideshow_notify.py

    U->>SH: /slideshow + up to 5 images
    SH->>SH: write workspace under creative_temp_dir (prefix slideshow_)
    SH->>Q: enqueue("slideshow_render", payload) — never inline
    Q-->>SH: job_id (durable, resumable)
    SH-->>U: "queued" + job_id
    Note over Q: crash here → `nexus jobs resume` re-schedules pending jobs
    Q->>W: dispatch by job type
    W->>A: slideshow_render_job(payload)
    A->>S: render_from_files(PlanningRequest) in a worker thread
    S->>B: typed commands (scan_assets → score_images → suggest_tone → compose → render)
    B-->>S: planning outcome (durations, transitions, evidence)
    S->>L: plan → RenderIR → filtergraph → argv → ONE process
    L-->>S: probed master (duration, streams) + sha256
    S-->>A: measured evidence
    A-->>Q: result dict (path + evidence)
    Q->>N: JobCompletion (success or typed error_code)
    N-->>U: master file + summary, or a localized failure
```

**Invariants**
- The bot never renders inline; the queue is the only path (`worker.py::default_job_handlers`, `creative/slideshow/worker_adapter.py`).
- Envelope: ≤ 5 images, ≤ 30 s target; payloads are a **trust boundary** and are re-validated inside the adapter (`tests/integration/test_bot_slideshow_flow.py`).
- Exactly one encode per job; the file is written as `.<name>.part.<ext>` and published by atomic rename, never overwritten by default.
- Failures are a closed vocabulary of `error_code`s mapped to localised text; a partial generation failure cleans inputs and generated files.
- Orphan workspaces older than 24 h are pruned on the next job.

## 3. The apply lane: pure IR in, measured artifact out

```mermaid
flowchart LR
    ops["typed ops<br/>LaneOp (trim, speed, reverse,<br/>freeze, xfade, title, loudnorm, duck)"]
    ir["LaneIR<br/>asset binding + integer-µs duration algebra"]
    fg["filtergraph<br/>deterministic string"]
    argv["argv<br/>no shell, one timeout"]
    run["one FFmpeg process<br/>staged .part output"]
    pub["atomic publish"]
    ev["probe_video + sha256<br/>measured evidence"]

    ops --> ir --> fg --> argv --> run --> pub --> ev
```

- Duration algebra is integer microseconds — no float drift ([`../NAGAR_70_OPERATIONS_TDD.md`](../NAGAR_70_OPERATIONS_TDD.md), `creative/rendering/ir.py` docstring).
- `compile_lane` and `compile_measure` are **pure**; `encode_lane` / `measure_loudness` are the only process sites (`tests/architecture/test_rendering_lane_boundary.py`).
- Binary resolution order: explicit override → `NEXUS_FFMPEG_BIN` → `PATH` → the `imageio-ffmpeg` wheel; the same binary does encoding *and* probing.

**Failure contract** — a lane run that cannot probe its own output raises `LaneExecutionError` and leaves the previous master untouched (no half-written file can be mistaken for a master).

## 4. Checkpoint lifecycle: write → inspect → reconcile → retention

```mermaid
sequenceDiagram
    autonumber
    participant GR as LangGraph runtime
    participant LH as adapters/langgraph/lifecycle_recording.py
    participant LS as Lifecycle store (SQLite table / PG store)
    participant CLI as nexus checkpoints inspect|reconcile
    participant REC as storage/checkpoint_reconciler.py
    participant POL as domain/policies + RECONCILER thresholds

    GR->>LH: checkpoint saved for thread
    LH->>LS: record_checkpoint / touch_thread (metadata only)
    CLI->>LS: inspect (READ-ONLY, never touches access timestamps)
    CLI->>REC: reconcile (dry-run by default)
    REC->>POL: anomaly rate, orphan grace, purge_allowed
    alt anomalies within threshold and record eligible
        REC->>LS: backfill / protect / (with --apply) purge whole thread
    else circuit breaker tripped (≥1% anomalies or ≥500)
        REC-->>CLI: stop mutation, structured warning, redacted reason
    end
```

**Hard rules** (see [`DATA_LIFECYCLE.md`](DATA_LIFECYCLE.md), [`RETENTION_DECISION.md`](RETENTION_DECISION.md)):
- Deletion unit is the **whole thread**; per-checkpoint delta surgery is `POST_V1` and blocked by a marker test.
- Unknown lineage / schema / metadata / lock state ⇒ **no delete** (fail closed).
- Messages are the source of truth for history and are never deleted by checkpoint cleanup; after the 30-day resumability window a continuation forks a new thread.

## 5. Schema bootstrap and migration

```mermaid
flowchart TD
    start["process start (bot / api / CLI)"] --> decide{"database_url set?"}
    decide -->|no| sqlite["SQLite path<br/>decide_sqlite_bootstrap(): fresh | alembic-stamped | legacy"]
    decide -->|yes| pg["PostgreSQL/Neon<br/>normalize_database_url → asyncpg"]
    sqlite -->|fresh| up["alembic upgrade head (under migration lock)"]
    sqlite -->|legacy tables, unstamped| adopt["adopt legacy sqlite: stamp, never replay DDL"]
    pg -->|pre-Alembic database| adoptpg["nexus adopt-pg: inspect → decide → stamp (D10)"]
    pg -->|already stamped| head["verify head == 20261107bindfence"]
    up --> ready["ensure_startup_schema() → session factory"]
    adopt --> ready
    adoptpg --> ready
    head --> ready
```

- Chain (10 revisions): `47903d282ede` (initial) → `f4a9c2e71b08` (checkpoint lifecycle table) → `7c2f9d41e8a3` (ai-memory consent) → `e575469d90b9` (nagar asset library v1) → `b5d8e2f4a917` (Telegram ids BIGINT on PostgreSQL, audit A-17) → `c3b7a91e2f46` (application principal/project membership, task-275) → `d4e1c0a79b21` (knowledge source registry, task-273) → `20261104dpstate` (durable project state, task-282) → `20261106artbind` (artifact→revision binding, task-282 slice-2) → `20261107bindfence` (artifact-binding ownership fence, task-282 slice-2 F1) = **head**.
- Migrations are idempotent: re-running `nexus migrate` at head is a no-op; CI proves it on a real `pgvector/pgvector:pg16` service container.
- Schema drift fails fast rather than silently repairing: `storage/checkpoint_fingerprint.py` compares a DB fingerprint against a golden manifest, and `nexus checkpoints golden update` is human-only.

## 6. Webhook mode, cold start, and scale-to-zero

```mermaid
sequenceDiagram
    participant TG as Telegram
    participant API as FastAPI (api/app.py)
    participant AD as WebhookApplicationAdapter (bot/app.py)
    participant APP as PTB Application loop

    TG->>API: POST /webhook/telegram (X-Telegram-Bot-Api-Secret-Token)
    alt secret missing/mismatched
        API-->>TG: 403 (constant-time compare, no processing)
    else app not yet published (cold-start race)
        API-->>TG: 503 → Telegram retries instead of dropping the update
    else ok
        API->>AD: parse_update(payload)
        AD->>APP: enqueue(update) — handled on the app's own loop
        API-->>TG: 200 {"ok": true}
    end
```

- `GET /healthz` is deliberately **DB-free** liveness: 200 means "process is up and accepting requests". Koyeb's configured health check is `GET /readyz`, which gates traffic on database usability and bot startup readiness.
- Dashboard traffic is bearer-token gated (`api/dashboard.py::require_dashboard_token`, constant-time compare); responses are PII-free.

## 7. Image generation (with consent)

| Step | Where | Note |
|---|---|---|
| Request | `features/image_gen.py`, `/imagine` | rate-limited like any command |
| Provider choice | `application/image_generation.py::get_image_gen_provider` | `pollinations` (default) or `gemini` (paid, fail-closed) |
| Resilience | `creative/image_gen/resilience.py` | bounded retry, validation of returned bytes, on-disk cache |
| Consent | slideshow autofill requires an explicit flag | no egress without consent; tests assert the provider is never called when consent is absent (`tests/integration/test_bot_slideshow_flow.py`) |
| Cost visibility | `image_gen_estimated_cost_usd` + cost events | published in the reply path, not hidden in logs |

## 8. Operator entry points (same contracts, no side doors)

| Command | Contract exercised |
|---|---|
| `nexus migrate` / `nexus adopt-pg` | §5 |
| `nexus checkpoints inspect` / `reconcile` | §4 (inspect is read-only; reconcile is dry-run unless `--apply`) |
| `nexus jobs resume` | §2 (pending-only re-scheduling; never re-runs completed work) |
| `nexus metrics snapshot` | [`OBSERVABILITY.md`](OBSERVABILITY.md) |
| `nexus packs list|verify|activate` | [`CREATIVE_STUDIO.md`](CREATIVE_STUDIO.md) §4 (activation refuses unknown capabilities) |
| `nexus slideshow plan|render` | §2–§3 without Telegram |
| `nexus smoke` | §1 without Telegram |
| `nexus maintenance backup|housekeeping` | R2 backups + temp prune |
| `nexus intent` | §9 (canonical schema-2 trim; model optional and proposal-only) |

## 9. Canonical free-text trim (schema 2)

```mermaid
sequenceDiagram
    autonumber
    participant OP as Operator / nexus intent
    participant D as SQLApplicationDirectory
    participant C as CognitionGateway (proposal only)
    participant Q as InProcessJobQueue (SQLite sidecar)
    participant W as creative_render_job
    participant B as CommandBus + runtime registry
    participant L as Existing FFmpeg lane
    participant V as Independent artifact verifier + passport

    OP->>D: migrate; resolve CLI binding; ensure first-use project
    D-->>OP: canonical principal + membership + binding reference
    OP->>C: bounded text + validated trim proposal request
    C-->>OP: TypedProposal (operation and points; no execution)
    OP->>Q: enqueue schema-2 payload + content-addressed intent
    Q->>W: reserve attempt with fencing token
    W->>D: re-read principal, project membership and binding
    D-->>W: persistent ProjectAccess or denial
    W->>B: schema-2 command + state hash/revision preconditions
    B->>D: authorize actor/project again
    B-->>W: applied command + transaction/revision/state hash
    W->>L: validated LaneIR projection (no shell)
    L-->>W: measured output bytes and digest
    W-->>Q: result + canonical execution evidence
    Q->>V: verify stored bytes; archive attempt-scoped evidence
    V-->>OP: verified schema-2 passport on read/reverification
```

**Boundaries and evidence**

- `--actor` names an external CLI binding, not a canonical principal. `SQLApplicationDirectory` durably resolves that binding and the fixed CLI project membership; payload IDs are references to check, never grants.
- Raw text and model rationale are not queued. The payload contains a bounded `CanonicalCreativeIntent`, its content-addressed ID, proposal/source-text digests, validated points, and canonical identity references.
- The worker checks persistent membership, binding ownership, and the operation's **effective** permissions before FFprobe/rendering. The existing CommandBus independently reauthorizes and checks the actual asset-bearing project's state hash/revision before applying the trim.
- The schema-2 passport carries the actual CommandBus transaction ID, revision, previous/new state hashes, authorization decision, measured artifacts, independent verification, and lineage. Re-read recomputes the projection and rejects divergent result/evidence/passport data; it remains usable after the ephemeral workspace is removed because the attempt artifacts are archived.
- Duplicate delivery with the same idempotency key and payload returns the existing job. The same key with contradictory content is refused. This is idempotent durable enqueue, **not** a claim of exactly-once external effects.

**Failure contract**

- No available model, malformed/hostile proposal, mismatched gateway facts, or contradictory durable intent ⇒ no enqueue.
- Unknown principal, missing/wrong membership, read-only membership, wrong binding, or intent/argument divergence ⇒ typed failure before media probing.
- Render, verification, evidence-archiving, or passport-reverification divergence ⇒ no verified completion/passport; archived bytes and evidence are not replaced with a new success claim.

**Verified local operator flow** (requires an available configured cognition provider and FFmpeg; supply the real source duration in microseconds):

```bash
nexus migrate
nexus intent "trim the first second" \
  --source /absolute/path/source.mp4 \
  --duration-us 2000000 \
  --actor local-operator \
  --timeout 120
```

**Limit:** canonical identity/membership and queue evidence are durable, but CommandBus project state is still attempt-scoped and the LaneIR is materialized from the same validated input. This slice does not claim a shared durable project-state store, a persisted CreativeWork graph, or the legacy schema-1 worker's missing canonical transaction facts.
