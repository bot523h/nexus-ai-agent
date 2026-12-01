# L4 evidence recording — 2026-11-30

Status: **recorded evidence, honest ladder**. Registry populated; L4 still 0 by
law, not by omission.

## What changed

`docs/audits/OPERATION_PROOF_REGISTRY.json` went from `"proofs": []` to **30
cryptographically verifiable entries**: the fifteen operations of
`nagar.l4_golden_certification.CERTIFIED_OPERATIONS`, each filed under the two
evidence kinds a sandbox run can honestly observe
(`runtime_execution`, `artifact_evidence`).

The entries were produced by `scripts/certify_l4_operations.py`, which runs the
full W0+W1+W2+W3 golden certification over real on-disk media, refuses to write
if any certificate is not `PASS` or any sealed proof fails `verify_l4_claim`,
and only then appends. Re-verification is available without re-running the
certification:

```bash
python scripts/certify_l4_operations.py --check   # rebuilds each proof, re-checks the HMAC
python -m nexus_ai_agent.nagar --check            # truth gate (projection matches sources)
```

The key ring is deterministic and non-secret
(`nagar-l4-certification`, material `sha256(b"NAGAR\0l4-certification\0v1")`), so
anyone can verify a committed entry on any machine. Each entry carries the full
sealed record (`gates_g1_g10`, `telemetry`, `passport_digest`,
`provenance_node_id`, `hmac_signature`, `proof_digest`), the `method` that
produced it, and the `source_revision` it was observed at.

## Reproducible delta (`OPERATION_TRUTH.json`)

| Measure | Before | After |
|---|---|---|
| `proof.recorded_registry.count` | 0 | 30 |
| `pipeline.artifact == PROVEN` | 0 | 15 |
| `pipeline.proof == PROVEN` | 85 | 88 |
| Maturity L0 / L1 / L2 / L3 / L4 | 23 / 79 / 0 / 12 / 0 | 23 / 79 / 0 / 12 / 0 |

The three operations whose `proof` cell moved `PARTIAL → PROVEN`
(`color.white_balance`, `color.hdr_tonemap`, `color.deband_denoise`) are
catalogue-declared and certified, but **absent from the runtime registry and the
surface**, so the ladder keeps them at L0 — the honest reading of "implemented,
not reachable".

## Why L4 stays 0

L4 is defined as `L3 + artifact proof + production-like measurement`
(`docs/L0_L4_MATURITY.md` §3). Three independent guards refuse a CI run's claim
to it, and this record does not override any of them:

1. `truth.invariants` appends `"L4 emitted although no production-like source
   exists"` for **every** node at level 4 (`src/nexus_ai_agent/nagar/truth.py`),
   so `--check` would go red.
2. `tests/architecture/test_operation_truth_gate.py::test_l4_is_unavailable_and_says_why`
   asserts `l4 == []`.
3. `truth.L4_UNAVAILABLE_REASON` states the policy: *"recording L4 would be an
   unsourced claim"*.

Filing `production_like` from a sandbox certification would be exactly that
unsourced claim: `environment_fingerprint="golden-certification-v1"` is a CI
profile, not a deployment measurement. Promoting the three NOW color operations
to L3, and any operation to L4, is an **owner decision** that needs (a) a real
production-like measurement source and (b) an amendment to the ladder law above.

## Evidence

* `tests/unit/nagar/test_l4_registry_proofs.py` — 7 tests: policy parity, kind
  completeness, "never claims production_like", per-entry HMAC re-verification,
  tamper refusal, round-trip, unknown-kind refusal.
* `tests/integration/test_w0_w3_l4_closure_e2e.py` — the certification itself
  (15/15 certificates, cold re-read from disk).
* `python -m nexus_ai_agent.nagar --check` → `TRUTH GATE: GREEN`.
