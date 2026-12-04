# Security Architecture

**Status:** Living document — the threat table is the checklist for every PR touching a boundary
**Scope:** trust boundaries, deny-by-default model, threat → control → evidence mapping, P0 audit follow-through
**Verified against:** `main` @ `7573249`; audit source: [`../audits/AUDIT_REPORT_2026-09-21.md`](../audits/AUDIT_REPORT_2026-09-21.md)

The security posture is **deny-by-default, local-first, and consent-gated**. Every claim below names the code and the test that keeps it true.

---

## 1. Trust boundaries

```mermaid
flowchart LR
    tg["Telegram (untrusted input)"] -->|B1| guard["Access guard + rate limiter"]
    guard --> handlers["Handlers / surface"]
    handlers -->|B2| engines["Engines (LLM, images, media)"]
    handlers -->|B3| paths["Filesystem (uploads, temp, workspace)"]
    handlers -->|B4| db["Database (SQLite / Postgres)"]
    engines -->|B5| net["Internet (LLM, image providers)"]
    api["Dashboard / webhook (HTTP)"] -->|B6| handlers
    cb["CB: FFmpeg child process"] -->|B7| local["Local binaries"]
```

| Boundary | Untrusted side | Controls |
|---|---|---|
| B1 | any Telegram user | `bot/access_guard.py` (group −1, blocks before all handlers), `bot/middleware.py` rate limiter, denial reply capped at 3/60 s |
| B2 | user text/media | typed command envelopes, closed failure vocabularies, JobQueue payload re-validation inside the adapter |
| B3 | filenames, uploads, remote keys | `bot/safe_paths.py` (`resolve()` + `is_relative_to`), allow-listed temp dirs, `.part` staging |
| B4 | any query built from input | SQLModel/SQLAlchemy parameterisation; no string-built SQL outside audit-grade DDL |
| B5 | third-party APIs | SSRF guard, allow-listed providers, consent gates, strict-privacy flag |
| B6 | internet | constant-time secret/token compares, 403 on mismatch, 503 on not-ready (so the sender retries instead of losing data) |
| B7 | local shell/executables | one process site in the render lane; shell tool gated by `enable_shell` with an allow-list and path validation |

## 2. STRIDE-style threat table

| # | Threat | Scenario | Control (code) | Evidence (test) | Status |
|---|---|---|---|---|---|
| T1 | **Spoofing** | stranger finds the bot and commands it | deny-by-default access gate at handler group −1: sync `check_update` (PTB calls it unawaited) + `ApplicationHandlerStop` on every denial path, proven through the real `Application.process_update` group loop | `tests/unit/test_access_guard.py`, `tests/unit/test_auth_middleware.py` | closed (PR#34, P0-2; dispatcher semantics re-proven sec-boundary salvage) |
| T2 | **Spoofing** | forged webhook deliveries | `X-Telegram-Bot-Api-Secret-Token` compared with `secrets.compare_digest` | `tests/unit/test_webhook_mode.py` | closed |
| T3 | **Spoofing** | dashboard scraping | bearer token required, constant-time compare, PII-free payloads | `tests/unit/test_dashboard_api.py`, `tests/unit/test_dashboard_privacy.py` | closed (P0-5) |
| T4 | **Elevation** | bypassing force-join gates | real `get_chat_member` check with cache; confirmation button cannot self-approve | `tests/unit/test_force_join_gate.py` | closed (P0-3) |
| T5 | **Tampering** | path traversal on `/cloud`, `/download`, uploads, and the local cache | `safe_paths.safe_join` + `sanitize_file_name` at ingress; the external name is sanitised **before** it becomes a provider object key; `LocalCacheProvider` validates every remote key (absolute/`..`/NUL/Windows separators/percent-encoded traversal refused), rejects any symlink component, pins its root to the canonical directory, and re-checks containment after creating parents and before opening | `tests/unit/test_safe_paths.py`, `tests/unit/test_security_hardening.py`, `tests/unit/test_local_cache_provider.py`, `tests/architecture/test_storage_key_boundary.py`, `scripts/security_mutations_remote_key.py` | closed (P0-6 + REMOTE-KEY; `main@8de0edd` did `cache_dir / remote_key`, so `../x` uploaded/read outside the cache and `list_files(prefix="..")` listed outside files) |
| T6 | **Tampering** | prompt-injected tool execution / shell escape | shell tool off by default, allow-listed commands, and a **declared per-command argument grammar** after ADR 0011: an unlisted flag is refused, every `path`-kind flag value is validated by `WorkspaceFilesystem`, symlink-following options (`ls -L`, `grep -R`, `find -L`) are absent from the tables by design, and no shell metacharacter reaches a `shell=False` argv | `tests/unit/test_shell_sandbox.py` (attack half + legitimate-surface half), `tests/unit/test_filesystem_boundary.py`, `tests/unit/test_tools_sandbox.py`, `scripts/shell_sandbox_mutations.py` | closed (ADR 0011; T6 was **false** before it — `date -f`, `grep -fFILE` and `grep -R` were measured escape/disclosure paths on `main@8de0edd`) |
| T7 | **Information disclosure** | private prompts or transcripts sent to a third party | per-user consent gate (tri-state) + minimum-egress interval + strict-privacy provider removal | `tests/unit/test_ai_memory_consent.py` | closed (P0-7) |
| T7 | **Information disclosure** | private prompts or transcripts sent to a third party | per-user consent gate (tri-state) + minimum-egress interval + strict-privacy provider removal | `tests/unit/test_ai_memory_consent.py` | closed (P0-7) |
| T8 | **Information disclosure** | secrets in logs | redaction at the observability boundary in *both* pipelines (stdlib filter + structlog processor + wrapped rendered-line formatter, and the lifecycle `redact_fields` gate): bearer **and Basic-scheme** values, `token=`/`api_key=`/`password=` incl. single-quoted dict-repr keys, bare `?key=`/`?token=` query params, `x-goog-api-key` headers, bare and API-URL bot tokens, URL userinfo, secret-ish keys in nested structures, mapping-style (`%(password)s`) and non-string args, and `exc_info`/`stack_info` traceback text — asserted on captured rendered log output | `tests/unit/test_observability.py`, `tests/unit/test_structured_events.py` | closed (S3 closure, D-0016) |
| T9 | **Information disclosure** | SSRF via summariser/WebTrainer/image URLs and the legacy `video_url` download | DNS/address validation + validating transport (private, metadata, loopback **and CGNAT 100.64.0.0/10** ranges refused): fail-fast `validate_url` at job creation **and** `SafeAsyncTransport` at fetch time — every connection incl. redirect hops is re-resolved, re-checked and IP-pinned (DNS-rebinding TOCTOU closed), and the **https-only scheme is re-enforced on every request** so an https→http redirect downgrade is refused, never followed | `tests/unit/test_http_client_ssrf.py`, `tests/unit/test_summarizer_ssrf.py`, `tests/unit/test_api_ssrf_download.py` | closed (S5 closure, D-0016) |
| T10 | **Denial of service** | message flooding, LLM quota drain | rate limiter; per-provider cooldowns; one bounded retry policy for images; one timeout per media process | `tests/unit/test_rate_limiter.py`, `tests/unit/test_image_gen_adapters.py` | closed |
| T11 | **Tampering (supply chain)** | a pack ships executable code or an unknown operation | data-only manifests (no executable key at any depth), external packs cannot register unknown operations, activation refuses pending capabilities | `tests/architecture/test_pack_manifest_is_data_only.py`, `tests/unit/test_pack_manifest_verify.py` | closed |
| T12 | **Elevation** | media command escapes the studio permission ladder | `PermissionLevel` A–D enforced in the bus before any handler runs | `tests/unit/test_creative_studio.py`, `tests/unit/test_nagar_wave1_green_cockpit.py` | closed |
| T13 | **Information disclosure** | destructive cleanup deletes history | messages never deleted by checkpoint cleanup; unknown state ⇒ no delete; human-only golden updates | `tests/unit/test_checkpoint_lifecycle.py`, `tests/unit/test_lifecycle_adversarial.py`, `tests/unit/test_reconciler.py` | closed |
| T14 | **Elevation** | any user mutates another chat's data by guessing an id (the ad engine's `pause/resume/delete_campaign` take a bare `campaign_id`) | `bot/surface/ads.py::_load_owned` re-reads the row and compares `chat_id`; the owner bypasses; channel moderation commands are owner-gated and no longer answer anyone with a fake success | `tests/unit/test_surface_ads.py::test_pausing_another_chats_campaign_is_refused_and_changes_nothing`, `tests/unit/test_surface_channel_management.py::test_ban_is_owner_only_and_sends_nothing` | closed (D-0009) |
| T15 | **Elevation** | a new HTTP operation (or a router mounted without a gate) reaches production without ever meeting a security boundary | the route inventory is derived from the application's own OpenAPI document and cross-checked against the routes FastAPI really registered — including the operations of a mounted sub-application, which the parent's document does not describe; every operation is either on the explicit public allowlist (`GET /`, `GET /healthz`, plus FastAPI's own documentation endpoints) or owned by one named surface — dashboard bearer token, Studio project scope, Telegram webhook shared secret, legacy creative HMAC signature; an unclassified operation, an operation hidden from the OpenAPI document (`include_in_schema=False`), a container the inventory cannot look into (unless it is explicitly exempted, with a reason), a gate that stops running, and a credential that opens a second surface are all failures | `tests/integration/test_api_gate_inventory.py` (inventory cross-check, classification, three hostile states with the exact status per surface, per-surface positive cases, the cross-surface independence case, the no-side-effect case, and the mutation probes) | closed (task-271, P2 / A-06) |

## 3. P0 audit follow-through (honest status)

The 2026-09-21 audit produced ten P0 findings. Current state on `main`:

| Finding | Subject | Status |
|---|---|---|
| P0-2 | auth on ~80 commands | ✅ closed — global access guard (T1) |
| P0-3 | force-join always accepted | ✅ closed — real membership check (T4) |
| P0-4 | referral loop dead | ✅ closed — `ReferralEngine.process_referral` is invoked from `bot/feature_handlers.py` |
| P0-5 | dashboard PII leak | ✅ closed — token gate + redaction (T3) |
| P0-6 | path traversal | ✅ closed (T5) |
| P0-7 | unconsented egress to Gemini | ✅ closed — consent + egress gate (T7) |
| P0-1 | “simulated features” honesty | ✅ closed — README status-honesty matrix; commands that are stubs say so |
| P0-10 | unusable anonymous chat / force-join without bot | ✅ closed — engines are injectable and wired (`bot/feature_handlers.py`) |
| P0-8 | double wiring of engines (documented engine bypassed) | ⚠️ **open** — board **task-124**: enforce exactly one wiring path per engine with a ONE-OWNER guard test |
| P0-9 | long-term graph memory is read-only/empty | ⚠️ **open** — board **task-124**: write path + round-trip test |

Anything in this table marked open is a security-relevant gap, is tracked on the board with acceptance criteria, and must not be silently dropped.

## 4. The FFmpeg boundary

The single process boundary in the creative tree is treated as hostile-input handling:

- binary resolved from an allow-list order (explicit override → `NEXUS_FFMPEG_BIN` → `PATH` → `imageio-ffmpeg` wheel), never from user input;
- **no shell**: `shell=True` is banned repo-wide for the lane by an architecture test (`test_rendering_lane_boundary.py::test_exactly_one_subprocess_site_and_no_shell_true`);
- argv is built from typed ops, never from string interpolation of user text (title text is escaped by the compiler);
- one timeout per call, output written to `.part` and atomically renamed, `overwrite=False` by default;
- the produced file is probed by the same binary — evidence, not assumption.

## 4b. The capability-pack supply-chain boundary

A downloaded pack manifest is hostile input, and its own fields are never its
credentials ([ADR 0006](adr/0006-capability-pack-trust-root.md)):

- authority lives in `creative/packs/trust_root.json` — public keys only, and
  currently **empty**, so every external pack is refused activation;
- the trust root is not swappable through an environment variable; a caller
  that owns a different root passes it explicitly;
- `security.trusted_publisher` and `security.signature` are *claims*: the
  signature is checked with RFC 8032 Ed25519 over `canonical_signing_bytes()`
  (the whole manifest minus the signature field) against an **active** key
  listed for that publisher in the trust root;
- nine distinct outcomes (`placeholder`, `unsupported_algorithm`,
  `malformed_signature`, `no_trust_root`, `unknown_publisher`,
  `no_trusted_keys`, `revoked_key`, `signature_invalid`, `verified`); exactly
  one of them — `verified` — allows `PackRegistry.activate()` to grant an
  external pack execution authority;
- the delivery pack's `signing.py` seam is **not** an activation authority (its PyNaCl-less fallback is symmetric HMAC under the verification secret); the boundary map is [`TRUST_CONTROL_PLANE.md`](TRUST_CONTROL_PLANE.md);
- no signing primitive and no private key material ship in the runtime;
  `tests/architecture/test_pack_trust_boundary.py` fails if one appears,
  and `scripts/pack_trust_mutations.py` proves the guards kill 12 attacks.

## 4c. Real-media slice actor identity (before/after)

The Wave 9 real-media slice is authenticated by the **shared** Studio dashboard
credential, so the `actor_id` is a client *claim*; the response states
`identity_assurance = SHARED_CREDENTIAL_ASSERTED_ACTOR` (response body only, never
inside the signed passport).

- **Before:** the HTTP surface treated `X-Studio-Caller-Role` as the authority (it had
  to be in an allow-list and equal the body `actor_role`), while the orchestrator read
  `media_slice_actors` only to require `status = ACTIVE` and a DB role in
  `ALLOWED_ROLES`. The passport recorded the *body* role, so a caller holding only the
  shared token could seal a passport naming any allowed role, and a forged header+body
  pair was accepted.
- **After:** the durable `media_slice_actors` row is the single authority. The body role
  and the header are claims compared with the DB role inside the claim's
  `BEGIN IMMEDIATE`; a disagreement is `403` with the fixed code
  `ACTOR_ROLE_MISMATCH` (the DB role is never echoed). The passport and the revision
  decision use the DB role. The seal re-reads the row inside its own short transaction
  (status `ACTIVE`, role equal to the role captured at the start of the run) and rolls
  the claim back on failure. A replay is re-authorized, and a different actor reusing
  the key is a `409` conflict.

Enforcing tests: `tests/unit/creative/real_media_vertical_slice/test_actor_role_authority.py`,
`tests/unit/api/test_studio_real_media_slice_actor_authority.py`, and mutants `M71`–`M77`
in `scripts/run_wave9_real_media_slice_mutations.py`.

## 5. Secrets and configuration

- No secret has a default value. Missing credentials disable the feature (for example: no `GEMINI_API_KEY` ⇒ the paid image path stays closed) rather than degrading silently.
- `.env.example` documents all 78 settings; the deployment runbook documents rotation ([`../ops/DEPLOY_RUNBOOK.md`](../ops/DEPLOY_RUNBOOK.md)).
- Consent flags that widen the boundary (`NEXUS_LLM_STRICT_PRIVACY`, `slideshow_allow_image_upload`, `ai_memory_enabled`) are opt-in and fail closed.
- The bot is private by construction: an empty allow-list means *nobody*, not *everybody*.

## 5a. Studio role elevation — the gateway key trust model

Boundary law: **R32** in [`MODULE_MAP.md` §3](MODULE_MAP.md#3-boundary-laws--enforcement),
which names every enforcing test for the rules below.

**Default: operator-only.** A Studio caller's role comes from the deployment, not
from the request: `NEXUS_STUDIO_ACTOR_ROLES_JSON` (per-actor) or
`NEXUS_STUDIO_CALLER_ROLE` (default `studio_operator`), for the actor named by
`NEXUS_STUDIO_CALLER_ACTOR_ID` (default `studio-session`). The request body
carries **no** identity at all — `actor_id` and `actor_role` are not fields of
the vertical-slice request, and a stale client that sends them gets `422`. An
unsigned `X-Studio-Caller-Role` may only *restate* the bound role. With no
gateway key configured, an `X-Studio-Role-Signature` is ignored outright and
elevation is impossible — `src/nexus_ai_agent/api/studio_role_gateway.py`,
`tests/unit/test_studio_role_gateway.py::TestOperatorOnlyDefault`.

**Why the previous scheme was removed.** `NEXUS_STUDIO_ROLE_SIGNING_KEY` fell back
to `NEXUS_DASHBOARD_TOKEN`, the one credential every Studio client already holds,
and the signed payload was `f"{actor_id}:{role}"` — no audience, no expiry, no
nonce. Every token holder could mint `studio_admin` and replay it forever, so the
privilege boundary was fictional. That path is gone;
`TestServerBoundRoleAuthority::test_the_legacy_role_signing_key_no_longer_elevates`
is the regression.

**Opt-in elevation.** `NEXUS_STUDIO_GATEWAY_ROLE_KEY` is a *separate* secret held by
one trusted gateway (a reverse proxy or an identity broker), never by a browser or
an API client. It must be ≥ 32 bytes with ≥ 16 distinct byte values and is compared
constant-time (`hmac.compare_digest`) against every other configured secret; a key
that is short, uniform or shared answers `503` with a stable code
(`studio_role_gateway_key_*`) and serves nothing. The gateway signs an assertion —
HMAC-SHA256 over the RFC 8785 (JCS) bytes of
`{"actor_id", "aud": "nexus-studio", "exp", "iat", "nonce", "role"}` — valid for at
most 300 s, with at most 30 s of clock lead, bound to the request's actor, and
spendable exactly once. Its two segments are decoded with a strict base64url
decoder (one spelling per byte string), so the signed bytes are a function of the
wire text.

The nonce ledger is a SQLite table in an operator-configured file
(`NEXUS_STUDIO_ROLE_GATEWAY_DB`): there is no temporary-directory default and
`:memory:` is refused, because a replay cache a restart or a second worker can
forget is not a replay cache. Acceptance and pruning share one skew constant, so
a row always outlives the last instant its assertion is acceptable: a row is kept
at most `30 s` (clock lead) `+ 300 s` (lifetime) `+ 30 s` (prune skew) `= 360 s`
after the validation that created it —
`TestReplayBoundary::test_the_documented_retention_bound_is_the_arithmetic_of_the_constants`.

**Inside the write lock.** A valid assertion elevates one request. Waiting for that
lock is unbounded, so *everything that decides the outcome is read after it is
held*: the clock, the persisted clock high-water mark (a clock wound backwards past
it answers `503` instead of re-opening a window whose nonces were already pruned),
the validity window re-checked against that post-lock instant, and only then the
actor's directory row, which must be `ACTIVE` and already hold the asserted role
(Invariant 17). The nonce is looked up last, so a refused request never burns it. An
actor revoked between request parsing and the transaction is refused and keeps its
nonce unspent.

**And once more before the seal.** The transaction proves the grant at the instant
the nonce is spent, which is not the instant the passport is sealed. An elevated
request asks the directory again, as late as it can
(`verify_actor_authority()`), so a revocation that lands in between still wins:
`403` for a withdrawn grant, `404` for a row that is gone. The whole resolution —
it opens SQLite and can wait on another worker's lock — runs in a worker thread,
never on the event loop.

**If the key leaks.** Assume elevation to the roles the directory grants, for at most
300 s per assertion, for actors that are `ACTIVE` — nothing the directory does not
already allow, and nothing replayable. Response: set the affected actors to `REVOKED`
(instant, enforced in-transaction), then rotate: generate a new key
(`python -c "import secrets; print(secrets.token_urlsafe(32))"`), update the gateway
and the deployment together, and restart. Removing the variable entirely is always a
safe state — the surface falls back to operator-only. Key material is never logged:
`GatewayRoleKey` renders a truncated fingerprint and `'[redacted]'`.

**Auth first, then the body.** FastAPI parses the request body *before* it solves
dependencies, so a router that relies on `Depends(require_studio_caller)` alone
answers an unauthenticated caller's syntactically invalid JSON with
`422 json_invalid` — schema information leaked ahead of any credential check.
The Studio workbench router therefore pins the required response order with a
route class (`_AuthFirstRoute` in `src/nexus_ai_agent/api/studio_workbench_api.py`):
on every body-bearing POST route the shared Studio credential is verified *before*
the body is read or parsed, so the answers come in the order `401` first, then
`400`/`422`, then `403` — a misconfiguration `503` also lands after the `401`.
The pre-check is side-effect free (it never resolves the caller identity, never
opens the gateway nonce store) and the dependency check stays in place as defence
in depth; the OpenAPI schema is byte-identical. The ordering is pinned by
`tests/unit/test_studio_workbench_api.py::TestAuthFirstOrdering` and attacked by
mutants `A24`-`A26`.

Mutation evidence: `A01`-`A26` in `scripts/run_stage5_workbench_memory_mutations.py`
(CI runs the whole campaign and requires 101/101 `VALID_KILL`).

## 6. Review checklist for a boundary-touching PR

1. Which boundary (§1) does this change touch, and which control in §2 covers it?
2. Does a test fail if the control is removed? (If not, the control is aspirational.)
3. Does it add egress, a file path, a process, or a permission? If yes, does it preserve deny-by-default?
4. Are new secrets absent-by-default and documented in `.env.example`?
5. Are new log fields redaction-safe (`redact_fields` at the boundary)?
