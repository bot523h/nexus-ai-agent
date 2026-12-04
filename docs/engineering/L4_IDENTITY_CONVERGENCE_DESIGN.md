# ID-2 — identity convergence for the L4 API (design only, not implemented)

**Status:** `BLOCKED-DESIGN` / `DEFERRED`. Nothing in this document has been implemented.
**Why deferred:** the change touches **eleven** files (ten modules plus one README); the round's own rule
is "more than eight files ⇒ do not implement, write the design". A convergence that stops at eight files
would leave a third mechanism in place and make the next audit harder, not easier.

**The claim under test.** There should be exactly **one** actor/role mechanism:

1. the caller is identified only by `resolve_caller_identity()` (the server-bound principal), and
2. the ledger's `OWNER` / `CERTIFIER` / `APPROVER` roles stay a **domain registry** — a separate
   table of what a principal may do, tied to an `AppPrincipal` row — never a second way to *be* a caller.

Today both halves exist, but the boundary between them is enforced per-module instead of once.

## Inventory: every mechanism that decides "who is calling, and what may they do"

| # | Mechanism | Definition | What it decides | Where it is consulted |
|---|---|---|---|---|
| 1 | `resolve_caller_identity` | `src/nexus_ai_agent/api/studio_workbench_api.py:316` | the principal bound to the credential (`actor_id`, `elevated`) | Workbench routes, the real-media slice (`api/studio_real_media_slice_api.py:249`), the PWA lane |
| 2 | `require_studio_caller` | `src/nexus_ai_agent/api/studio_session.py:145` | whether the shared dashboard bearer is present and valid (401 first) | every credential-protected body-bearing router via `api/auth_first_route.py` |
| 3 | `L4AuthenticatedAPIRoute` | `src/nexus_ai_agent/api/studio_l4_certification_api.py:57` | a *second* route class that authenticates the L4 surface (peer of `AuthFirstRoute`, not a user of it) | the whole L4 router |
| 4 | principal registration / revocation | `src/nexus_ai_agent/adapters/studio_principal_auth.py:331`, `:455` | which principals exist at all | L4 API, principal auth adapter |
| 5 | principal context authentication | `src/nexus_ai_agent/adapters/studio_principal_auth.py:552` | turns a raw token into `(principal, role)` for the L4 lane | L4 router dependencies |
| 6 | `AppPrincipal` (durable) | `src/nexus_ai_agent/storage/models.py:496` | the record the domain roles hang off | adapters, L4 orchestrator |
| 7 | project authorization | `src/nexus_ai_agent/adapters/sql_application_directory.py:229` | whether an `ActorIdentity` may touch a `project_id` | L4 API, Workbench |
| 8 | `ALLOWED_CERTIFIER_ROLES` / `ALLOWED_APPROVER_ROLES` | `src/nexus_ai_agent/verification/l4_canary_and_replay/l4_certification_orchestrator.py:211`, `:214` | which domain roles may certify and which may approve (a second use at `:2346`) | L4 orchestrator (dual control) |
| 9 | Studio role gateway | `src/nexus_ai_agent/api/studio_role_gateway.py:269` (`GatewayRoleKey`) | the Studio role scale, and the key that must not reuse the dashboard secret | Studio surface |
| 10 | media-slice actor registry | `src/nexus_ai_agent/creative/real_media_vertical_slice/vertical_slice_orchestrator.py:565` (`media_slice_actors`), enforced at `:871` (`_require_actor`) | the *render* role scale, read inside `BEGIN IMMEDIATE` | real-media slice only |
| 11 | `_caller_actor` | `src/nexus_ai_agent/api/studio_real_media_slice_api.py:249` | the adapter that maps (1) onto (10) — the one place that already refuses to translate between the two scales | real-media slice HTTP surface |

Plus `src/nexus_ai_agent/api/studio_web.py`, which mounts the L4 router and therefore decides **which**
route class guards it.

## What convergence would look like

1. **One authentication seam.** `L4AuthenticatedAPIRoute` becomes an alias of `AuthFirstRoute`
   (mechanisms 2+3), so "credential checked before the body is parsed" has one implementation and one
   test. The L4-specific *authorization* stays where it is.
2. **One caller-resolution call.** The L4 lane resolves the caller through `resolve_caller_identity()`
   (mechanism 1) and then asks the domain registry (mechanisms 6+8) *what that principal may do*. The
   order matters and is the point: **identification is generic, authority is domain**. Neither may consult
   the other's data (no L4 role may grant a principal, no principal record may imply an L4 role).
3. **One role vocabulary per scale, with an explicit adapter.** The Studio scale (9) and the render scale
   (10) stay distinct — G1/ID-1 already proved that translating them silently widens one of them — but each
   is reachable only through a named adapter function, so a new surface cannot invent a third one.
4. **One refusal shape.** `ActorNotAuthorizedError` → 403 and `SliceStateError` → 409 already share
   `api/safe_errors.py`'s fixed codes; the L4 lane's `actor_role` refusals should return the same shape.

## Why this is not a patch

* **It is a permission-model change**, and a wrong one silently widens or narrows who may certify an L4
  gate. The blast radius is the certification surface, not a rendering path.
* **It needs a ledger migration** if the domain roles are to hang off `AppPrincipal` consistently: existing
  `media_slice_actors` rows and existing L4 certifier/approver rows have no common principal key today.
* **It needs a negative-control suite first.** Each of the eleven mechanisms above is load-bearing for
  something; the convergence is only safe once a test says, per mechanism, what must still be refused after
  the merge. G10's mutation campaign is the template: prove the guard by removing it, then merge.

## What this document does *not* claim

No code was changed for ID-2 in this round. The table above is where a future change starts, and the row
"eleven files" is the reason it did not start here.
