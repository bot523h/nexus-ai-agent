# Studio L4 Certification API — Wire Contracts

Status: **living contract**. Every rule below is enforced by a test named here;
a change to the table without a change to the test (or the reverse) is a bug in
one of the two. Vocabulary follows `NAGAR_ONE_TRUTH_MATRIX.md`:
`VERIFIED` · `PARTIAL`.

This page exists because the certification plane's failure contracts were only
knowable by reading `studio_l4_certification_api.py`. Operators paged at 03:00
need the status code and the body, not a module path.

## Routes

| Method | Path | Needs a ledger | Needs producer signature |
|---|---|---|---|
| `POST` | `/api/v1/studio/l4-certification/certify-operation` | yes | yes |
| `POST` | `/api/v1/studio/l4-certification/approve-operation` | yes | no |
| `POST` | `/api/v1/studio/l4-certification/replay-verify` | no | no |
| `POST` | `/api/v1/studio/l4-certification/canary-evaluate` | no | **yes** |
| `POST` | `/api/v1/studio/l4-certification/editorial/trim` | no | no |
| `POST` | `/api/v1/studio/l4-certification/editorial/allen-closure` | no | no |
| `GET` | `/api/v1/studio/l4-certification/bundles/{certification_id}` | yes | no |
| `GET` | `/api/v1/studio/l4-certification/readiness` | yes | no |
| `GET` | `/api/v1/studio/l4-certification/surface-contracts` | yes | no |

"The route does not need a ledger" is a deliberate, tested property, not an
omission: `replay-verify` and `canary-evaluate` are pure computations over the
request body. A test asserts they still answer with an unusable ledger path
configured, so a future refactor that starts persisting replay evidence has to
change that test on purpose.

## Status precedence

For every write route:

```
401  authentication (bearer or Studio session cookie, and bound actor identity)
400  malformed body / inconsistent parameters
422  unknown operation id
403  authenticated but not authorised (role, project allowlist, telemetry signature)
409  stale certification attempt (fencing token superseded)
503  deployment cannot serve the request (missing/unusable ledger or signing key)
```

Two orderings are easy to get wrong and are pinned by tests:

- **`401` before body parsing.** Authentication is decided from the raw headers
  before FastAPI decodes the body, so a malformed body is *not* a way to probe
  the body contract without authenticating. Enforced by
  `L4AuthenticatedAPIRoute`; `tests/verification/l4_canary_and_replay/test_w5_auth_before_body_parsing.py`
  runs four routes × nine malformed bodies.
- **`400` before `403` on `canary-evaluate`.** A body with inconsistent window
  counts is a caller error, not an authentication failure. Signature
  verification therefore runs *after* argument validation, so a caller is told
  its numbers are wrong instead of being sent to debug HMACs.
  `test_w6_signed_canary_telemetry.py::test_inconsistent_windows_answer_400_before_the_403`.

## Fixed bodies

Error bodies are constant per condition. They never echo the request, the
caller's token, or any filesystem path.

| Condition | Status | Body |
|---|---|---|
| Unknown operation id | `422` | `{"detail":"UNKNOWN_OPERATION","error":"UNKNOWN_OPERATION","operation_id":"<id>"}` |
| Ledger path unusable | `503` | `{"detail":"L4_LEDGER_UNAVAILABLE","error":"L4_LEDGER_UNAVAILABLE"}` |
| No ledger configured | `503` | `{"detail":"l4_certification_ledger_unconfigured","error":"L4_LEDGER_UNAVAILABLE"}` |
| No telemetry signing key | `503` | `{"detail":"L4_TELEMETRY_SIGNING_UNCONFIGURED","error":"L4_TELEMETRY_SIGNING_UNCONFIGURED"}` |
| Telemetry unsigned or forged | `403` | `{"detail":"missing_or_forged_telemetry_signature"}` |
| Project not in allowlist | `403` | `{"detail":"project_not_allowed"}` |
| NUL byte in an identifier | `400` | `{"detail":"nul_byte_in_<field>"}` |

`L4_LEDGER_UNAVAILABLE` deliberately carries no reason. The reason is logged
instead, with the directory reduced to its basename and a 12-hex SHA-256 prefix:

```
L4 ledger unavailable (reason=url_scheme, basename=l4, sha256_prefix=<12 hex>, exc_type=None)
```

That is enough to tell two deployments apart and not enough to name either. An
absolute path or an `errno` string in an HTTP response hands the filesystem
layout to any caller that reaches the route.

## Telemetry signatures

`certify-operation` and `canary-evaluate` require a producer HMAC over the
canary numbers. Supply it as `x-nexus-telemetry-signature` or
`telemetry_signature` in the body. The key is
`NEXUS_L4_TELEMETRY_HMAC_SECRET`, falling back to the ledger-derived collector
secret.

Sign with the exported helper — do not reimplement it:

```python
from nexus_ai_agent.api.studio_l4_certification_api import sign_certification_telemetry_payload

body["telemetry_signature"] = sign_certification_telemetry_payload(body, secret=secret)
```

The canonical body is defined **once**, by `build_telemetry_attestation` +
`fold_window_counts`, and used by the gate, the route and the signer. Three
separate disagreements between a hand-written signing side and a hand-written
verifying side (window-count folding, `None` timestamp keys, `total` vs
`observations` aliases) each produced a `403` for a correctly signed request;
`fold_window_counts` is what stops that recurring.

The attested fields are the numbers the verdict is computed from. Changing any of
`canary_observations`, `canary_failures`, either window's failures or
observations, or either latency list after signing invalidates the signature —
`test_w6_signed_canary_telemetry.py::test_signature_is_bound_to_the_numbers`.

A deployment with no signing key and no ledger answers `503` rather than issuing
an unsigned verdict. This is intentional: the numbers are the evidence, and a
verdict driven by numbers nobody signed is not a verdict.

## Dual control

An approval is bound to `(operation_id, payload_sha256)`. Certification for a
different payload, or a different operation, does not see it.

- `payload_sha256` is JCS RFC 8785. Compute it with `payload_digest_hex`, not by
  hand.
- The response echoes `reviewed_payload` (and `payload_bytes`) when the caller
  supplied the payload rather than only a digest, so the second person can see
  what it is approving. When only a digest was supplied the keys are omitted:
  an empty payload would read as "the payload is empty".
- Actor ids are case-insensitively unique. `app-Drake` and `APP-DRAKE` are one
  identity; registering the second is rejected, the database enforces it with a
  unique index on `lower(actor_id)`, and the dual-control comparison uses
  `casefold()` for ledgers created before that rule.
- `approver_id` must differ from `certifier_actor_id`, case-insensitively.

## Not covered here

The 94-operation surface, its maturity tiers and `required_fields` live in
`/surface-contracts` and are described in
[NAGAR_ONE_TRUTH_MATRIX.md](NAGAR_ONE_TRUTH_MATRIX.md). This page covers failure
contracts only.
