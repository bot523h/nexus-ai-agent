# NAGAR One — Product Contract

Status: **living view** (updated in place; last re-anchored 2026-11-28 to `main` @
`b20d3972789ea1996c7b373ececc027ba0c6e27d`, v3.13.0, after PR #370 wired the
Studio Waves 4-6 runtime and this PR closed the documentation debt it opened).
Authority: the repository owner's mission brief `NAGAR-ONE` (Stage 0). This
document is the single product frame the engineering stages build against; when
code and this page disagree, the code wins and this page is corrected in the
same PR.

## 1. What the product is

| Thing | What it is | What it is not |
|---|---|---|
| **NAGAR Studio** | The primary product: the creative workspace where a person states intent, previews, approves and inspects results. | Not a Telegram feature. |
| **NEXUS** | The engine underneath Studio: intelligence, policy, execution, verification and infrastructure. | Not a UI. |
| **Telegram** | One **channel adapter** to NEXUS (alongside the CLI and HTTP surfaces). | Not the product identity. |
| **PWA** | The Studio shell (`GET /studio/`, static, dependency-free) — a *client* of the verified read API, not a delivery channel of its own. | Not a second authority, not an offline write path, and not the delivery contract in Stages 0–3 (see §1.1). |

Canonical identity is a channel-independent `Principal`
(`AppPrincipal` + `AppChannelBinding`); Telegram/CLI/HTTP are bindings to it.
Evidence: `storage/models.py` (`AppPrincipal`, `AppChannelBinding`,
`AppProject`, `AppProjectMembership`), `docs/architecture/PRODUCT_FRAME.md`.

### 1.1 Delivery path vs. interface: which one is authoritative

Earlier revisions of this page said both "the PWA is the first user-interface
path" (§1) and "a PWA is explicitly out of scope" (§6). Both statements were
about different things, and leaving them side by side made the contract read as
self-contradictory — so the split is now explicit:

* **Authoritative delivery in Stages 0–3 = verified HTTP read API + CLI.** A
  result is delivered when the durable records exist and a reader can fetch and
  inspect them through the gated read surface (`StudioReadService` behind
  `/api/studio/projects/{p}/jobs/{j}/state`, plus the CLI entry points). That is
  what "done" means for this mission; the records, the passport, the evidence
  tree and the explicit gaps are the product output.
* **The PWA is the next interface layer on top of that same API.** The shell at
  `GET /studio/` is real and tested (session cookie, CSP, no secrets in the
  client) but it is read-only, and it is a *consumer*: it adds no authority, no
  durability and no delivery guarantee of its own.
* **A second, authenticated surface already exists:** `GET /studio/app`
  (`src/nexus_ai_agent/api/studio_surface.py`) signs a principal in, opens an
  IBPC session, submits a turn, approves it and executes it — the four
  capabilities Stage 3 names. Its identity is a *principal token* exchanged for
  an opaque server-side handle, not a deployment-wide operator credential, and
  it holds at most 512 sessions (8 per principal) **in one process**: the
  registry is in memory, so sessions do not survive a restart or cross a worker
  boundary.
* **The backend download route is implemented and verified.** `GET
  /api/studio/projects/{project_id}/jobs/{job_id}/artifact`
  (`src/nexus_ai_agent/api/studio.py::download_studio_artifact` →
  `creative/artifact_download.py::authorize_artifact_download`) streams the
  artifact only when the job is `COMPLETED`, an independent verifier returned
  `PASS`, the passport and its cryptographic seal validate, and the on-disk
  `SHA-256` matches the passport; the file is opened once and that same
  descriptor is the stream. Cross-project jobs answer 404, traversal 403,
  malformed paths 422, passport or byte mismatch 409, and an unconfigured
  Studio 503. Evidence:
  `tests/integration/test_studio_artifact_download.py` (17 cases) and
  `tests/unit/test_artifact_download_gates.py`; the capability matrix row
  `artifact_download` in `src/nexus_ai_agent/api/studio_web.py` is `VERIFIED`.
* **Named gap, stated rather than hidden:** what does *not* exist is the
  end-user download **UX**. The legacy PWA shell (`src/nexus_ai_agent/web/`) has
  no download button and no artifact panel, so a person using `/studio/` cannot
  fetch the bytes through the interface yet — they can through the route. The
  distinction matters: "the backend route is verified" is not "the product has a
  download flow", and neither one is "the PWA is the delivery contract".

Consequence for reviewers: a change that adds PWA screens is welcome, but it
cannot be cited as evidence that a Stage 0–3 capability shipped. The evidence for
that is a record plus a passing test, exactly as §5 requires.

## 2. The entities a user must be able to name

Project · Asset · Version · Intent · Preview · Approval · Job · Artifact ·
Evidence. Each maps to a concrete, inspectable record (see the truth matrix).

## 3. The two non-negotiable laws

1. **Intent ≠ Authority.** AI proposes (a typed plan); policy/authority permits;
   the CommandBus executes; an independent verifier judges. No agent, model or
   service may grant itself execution authority by producing a plan.
   Evidence: `creative/studio/bus.py` (the single write path),
   `nagar/ibpc/authority.py`, `nagar/ibpc/approval.py`.
2. **One authority per responsibility.** One queue, one execution authority, one
   artifact-passport chain, one provenance ledger, one project-revision store.
   A new store/queue/authority requires documented, evidence-backed necessity —
   the simpler existing mechanism wins.

## 4. The target architecture chain

```
Intent → Strategy → Typed Creative IR → Compiler → Policy/Authority
      → Command DAG → CommandBus → Sandboxed Execution → Independent Verifier
      → Evidence/Receipt → Artifact Passport → Lineage → Project Graph
```

`SWARM = THINK · GRAPH = DECIDE · BUS = EXECUTE · VERIFIER = JUDGE`.
Each stage's current implementation and gaps are recorded in
[`../engineering/NAGAR_ONE_TRUTH_MATRIX.md`](../engineering/NAGAR_ONE_TRUTH_MATRIX.md).

## 5. Traceability requirement

Every unit of work must be traceable: **Requirement → Evidence → Design → Code
→ Test → CI → Documentation**. A capability is only "done" when that chain is
unbroken; "implemented" without a test and evidence is not done.

## 6. Scope of the NAGAR-ONE mission (Stages 0–3)

- **Stage 0** — this contract + the truth matrix + architecture freeze.
- **Stage 1** — durable Project ↔ Revision ↔ AssetVersion relationship.
- **Stage 2** — Creative Graph & Passport closure (lineage from valid records).
- **Stage 3** — production-grade Live Editing (durable session/approval/privacy).

Explicitly out of scope for Stages 0–3: a full `/v1` API, a new Principal
system, a **complete** PWA (write-path UI, per-user membership bindings, an
approval screen, a download affordance — §1.1), native mobile, and any new
provider. These are later roadmap items; the existing read-only Studio shell
(§1) is not one of them and is not a delivery path either. Note the precise
boundary: the Stage 3 **backend** capabilities (durable session/approval/privacy,
revision pinning, execution outbox, preview readback, DR manager, authenticated
`/studio/app` surface, authorized artifact-download route) exist and are
verified; the **client** work on top of them does not.

## 7. Honesty rule

Nothing in this repository may be presented to a user as a real execution when it
is simulated, mock, description-only or in-memory-only. Capabilities that are not
production-ready must be labelled as such (see the truth matrix vocabulary:
`VERIFIED` / `PARTIAL` / `MISSING` / `BLOCKED` / `DEFERRED`).

## 8. V1 animatic vertical slice (local-first)

Scope: a screenplay becomes a verified 16:9 animatic MP4 on the person's own machine, with no network calls.

Pipeline, fail-closed at every step (`creative/storyboard_render.py`):

1. Validate the request (`nagar/creative/handoff.py`: identifiers, finite profile values, digest format).
2. Compile the screenplay and verify manifest integrity (`creative/storyboard_compiler`).
3. Consume a single-use IBPC approval (`nagar/ibpc/approval.py`). Replay is refused.
4. Materialize media deterministically (`creative/materializer.py`): atomic writes, symlink refusal, Merkle-sealed, TOCTOU re-check before FFmpeg.
5. Render with FFmpeg, then verify the MP4 independently (`creative/artifact_verifier.py`: PASS, VIOLATED or UNOBSERVED).
6. Seal a Creative Artifact Passport (`creative/artifact_passport.py`, HMAC-SHA256). Only a PASS verdict can be sealed.

Truth levels:

| Claim | Level | Evidence |
|---|---|---|
| A screenplay renders to a PASS MP4 with real FFmpeg | REAL-COMPUTE | `tests/e2e/test_nagar_one_vertical_slice.py`; N=3 benchmark gives identical 50,462-byte output in three fresh processes |
| Materializer writes atomically, refuses symlinks, rejects traversal | REAL-DISK | `tests/unit/test_creative_materializer.py` (43 tests) |
| Verifier and passport: PASS/VIOLATED/UNOBSERVED, seal and artifact tamper detection | REAL-COMPUTE | `tests/unit/test_artifact_verifier_passport.py` (22 tests) and mutation checks |
| Approval replay, TOCTOU swap and symlink swap are refused | REAL-COMPUTE | e2e and unit tests; mutation checks confirmed the tests fail when each guard is disabled |
| Download authorization and streaming gate | REAL-COMPUTE | Library authorization plus the authorized HTTP artifact route; evidence in `tests/unit/test_artifact_download_gates.py` and `tests/integration/test_studio_artifact_download.py` |
| Authorized artifact download over HTTP | VERIFIED | `api/studio.py` route `GET /api/studio/projects/{project_id}/jobs/{job_id}/artifact`; matrix row `artifact_download` in `api/studio_web.py`; evidence `tests/integration/test_studio_artifact_download.py` |
| `storyboard.render` registered in the production worker | VERIFIED | `worker.py:default_job_handlers()` registers `"storyboard_render": storyboard_render_job`; queue integration tests exercise the handler registration and render handoff. |
| `nexus studio init / doctor / serve` at runtime | UNVERIFIED here | Wiring exists in `cli.py` and `creative/studio_typer.py`; runtime verification requires the optional CLI/runtime dependencies. |
| Merkle root construction | REAL-COMPUTE | `creative/materializer.py:_merkle_hash` implements RFC 6962 MTH: leaves use `0x00`, internal nodes use `0x01`, and `n > 1` splits at `k = 1 << ((n - 1).bit_length() - 1)`, the largest power of two strictly below `n`. |

Ledger scope: `DurableApprovalLedger` persists approvals in SQLite across process restarts; the base `ApprovalLedger` is in-memory. Neither statement implies shared state across independent SQLite files. The Studio web app exposes verified artifact bytes through its authorized download route.
