#!/usr/bin/env python3
# ruff: noqa: E501  (the anchors/mutants are verbatim source lines, kept intact)
"""W0–W3 L4 closure mutation campaign — M01…M60.

Sixty mutants, one per *behaviour someone could regress*, spread over the five
modules this mission adds:

======================  =====================================================
M01…M18  (18)           ``execution/queue_reliability.py``   — W1 queue
M19…M34  (16)           ``nagar/l4_proof_engine.py``         — W0 proof plane
M35…M48  (14)           ``provenance/stage2b_closure.py``    — W2 provenance
M49…M60  (12)           ``creative/packs/color_now_wave.py``  — W5 color ops
======================  =====================================================

Method (the same discipline the repository already uses):

* the *baseline* must be GREEN before a mutant is meaningful, and a mutant that
  lands on a non-green baseline is reported as invalid, never as a kill;
* the mutant must turn the focused test GREEN → RED, and the verdict is
  ``VALID_KILL`` only when pytest exits 1 with a real ``FAILED`` line — a
  collection error, a syntax error or a timeout is ``INVALID``;
* the source bytes are restored inside ``finally`` and re-verified by SHA-256,
  so the campaign is idempotent and leaves the tree byte-identical;
* ``PYTHONPATH=src`` plus ``PYTHONDONTWRITEBYTECODE=1`` and a ``.pyc`` purge
  before *and* after every run (Invariant 5): a stale bytecode cache would let a
  mutant "survive" by simply not being imported.

Usage::

    .venv/bin/python scripts/run_w0_w3_l4_closure_mutations.py            # all 60
    .venv/bin/python scripts/run_w0_w3_l4_closure_mutations.py --only M07 # one
    .venv/bin/python scripts/run_w0_w3_l4_closure_mutations.py --list
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

sys.dont_write_bytecode = True

REPO = Path(__file__).resolve().parents[1]

QUEUE = REPO / "src/nexus_ai_agent/execution/queue_reliability.py"
PROOF = REPO / "src/nexus_ai_agent/nagar/l4_proof_engine.py"
STAGE2B = REPO / "src/nexus_ai_agent/provenance/stage2b_closure.py"
COLOR = REPO / "src/nexus_ai_agent/creative/packs/color_now_wave.py"

QUEUE_T = "tests/unit/execution/test_queue_reliability.py::"
PROOF_T = "tests/unit/nagar/test_l4_proof_engine.py::"
STAGE2B_T = "tests/unit/provenance/test_stage2b_closure.py::"
COLOR_T = "tests/unit/creative/packs/test_color_now_wave.py::"
GOLDEN_T = "tests/unit/nagar/test_l4_golden_certification.py::"

PYTEST = [
    sys.executable,
    "-m",
    "pytest",
    "-q",
    "-p",
    "no:warnings",
    "-p",
    "no:cacheprovider",
    "--tb=no",
]

#: A killed mutant must show a real test failure, not an infrastructure crash.
_FAILED_LINE = re.compile(r"^FAILED ", re.MULTILINE)
_INFRA_TOKENS = ("ERROR collecting", "SyntaxError", "collected 0 items", "no tests ran")

TEST_TIMEOUT_S = 300


@dataclass(frozen=True)
class Mutant:
    """One surgical source replacement and the tests that must notice it."""

    mutant_id: str
    module: Path
    anchor: str
    replacement: str
    tests: tuple[str, ...]
    property_broken: str


Q = QUEUE_T
P = PROOF_T
S = STAGE2B_T
C = COLOR_T

MUTANTS: tuple[Mutant, ...] = (
    # ------------------------------------------------------------------ #
    # W1 — queue reliability (M01…M18)
    # ------------------------------------------------------------------ #
    Mutant(
        "M01",
        QUEUE,
        "            AND length(attempt_id) > 0\n            AND attempt_epoch >= 1\n",
        "            AND length(attempt_id) > 0\n            AND attempt_epoch >= 0  -- MUTANT: epoch 0\n",
        (f"{Q}test_schema_rejects_an_illegal_in_flight_row",),
        "the schema no longer proves an in-flight job has a real attempt epoch",
    ),
    Mutant(
        "M02",
        QUEUE,
        "            AND worker_id IS NOT NULL\n            AND length(worker_id) > 0\n",
        "            AND worker_id IS NOT NULL\n            AND length(worker_id) >= 0  -- MUTANT: empty owner\n",
        (f"{Q}test_schema_rejects_an_illegal_in_flight_row",),
        "an in-flight row can exist without a worker identity",
    ),
    Mutant(
        "M03",
        QUEUE,
        "        raise InFlightSchemaViolationError(str(exc)) from exc",
        "        return None  # MUTANT: a schema violation is silently swallowed",
        (
            f"{Q}test_schema_error_is_also_a_queue_reliability_error",
            f"{Q}test_a_heartbeat_cannot_record_an_unknown_state",
        ),
        "a schema violation is no longer translated into its typed error",
    ),
    Mutant(
        "M04",
        QUEUE,
        "    if pid <= 0:\n        return False",
        "    if pid <= 0:\n        return True  # MUTANT: an impossible pid looks alive",
        (
            f"{Q}test_live_lease_from_another_process_conflicts_even_without_the_lock",
            f"{Q}test_boot_id_and_pid_helpers_are_total",
        ),
        "a non-positive pid is treated as a live owner (fail-open)",
    ),
    Mutant(
        "M05",
        QUEUE,
        "                    if active and not same_owner and self._pid_alive(int(row[0])):",
        "                    if active and not same_owner and False:  # MUTANT: ignore the live owner",
        (f"{Q}test_live_lease_from_another_process_conflicts_even_without_the_lock",),
        "single-owner startup ignores a live owner recorded in the lease",
    ),
    Mutant(
        "M06",
        QUEUE,
        "            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES):\n                raise SingleOwnerStartupConflictError(",
        "            if exc.errno in ():  # MUTANT: lock contention is no longer a typed conflict\n                raise SingleOwnerStartupConflictError(",
        (
            f"{Q}test_second_instance_conflicts_through_the_os_lock",
            f"{Q}test_unexpected_lock_error_propagates",
        ),
        "flock contention escapes as an untyped OSError instead of a startup conflict",
    ),
    Mutant(
        "M07",
        QUEUE,
        '        if stat.S_ISLNK(mode):\n            raise AttemptPublishError(f"symlinks are not allowed in publish paths: {current}")',
        '        if False:  # MUTANT: a symlinked ancestor is followed\n            raise AttemptPublishError(f"symlinks are not allowed in publish paths: {current}")',
        (
            f"{Q}test_staging_refuses_a_symlinked_ancestor",
            f"{Q}test_publication_refuses_a_symlinked_final_path",
        ),
        "path traversal through a symlinked ancestor is no longer refused",
    ),
    Mutant(
        "M08",
        QUEUE,
        '    if not stat.S_ISREG(info.st_mode):\n        raise AttemptPublishError(f"not a regular file: {path}")',
        '    if not stat.S_ISREG(info.st_mode):\n        return hashlib.sha256(b"").hexdigest(), 0  # MUTANT: a device node is hashed',
        (
            f"{Q}test_digest_helper_refuses_a_non_regular_file",
            f"{Q}test_missing_staged_file_is_refused",
        ),
        "hashing a non-regular file silently succeeds with an empty digest",
    ),
    Mutant(
        "M09",
        QUEUE,
        '        if heartbeat_state == "UNKNOWN_UPGRADE":\n            return HeartbeatLiveness(job_id, status, "UNKNOWN", age, False)',
        '        if heartbeat_state == "UNKNOWN_UPGRADE":\n            return HeartbeatLiveness(job_id, status, "STALE", age, True)  # MUTANT: rule B fail-open',
        (f"{Q}test_rule_b_unknown_upgrade_heartbeat_is_fail_closed",),
        "an UNKNOWN_UPGRADE heartbeat allows automatic takeover (Invariant: fail closed)",
    ),
    Mutant(
        "M10",
        QUEUE,
        '        if last is None:\n            return HeartbeatLiveness(job_id, status, "UNKNOWN", None, False)',
        '        if last is None:\n            return HeartbeatLiveness(job_id, status, "STALE", None, True)  # MUTANT: NULL heartbeat is stale',
        (f"{Q}test_rule_b_missing_heartbeat_is_fail_closed",),
        "a job with no heartbeat at all is declared stale and taken over",
    ),
    Mutant(
        "M11",
        QUEUE,
        '        if heartbeat_state == "EXPIRED":\n            return HeartbeatLiveness(job_id, status, "EXPIRED", age, False)',
        '        if heartbeat_state == "EXPIRED":\n            return HeartbeatLiveness(job_id, status, "STALE", age, True)  # MUTANT: expired == stale',
        (f"{Q}test_rule_b_explicitly_expired_heartbeat_is_fail_closed",),
        "an explicitly EXPIRED heartbeat is silently promoted to a provable takeover",
    ),
    Mutant(
        "M12",
        QUEUE,
        '        if age > self._timeout_ns:\n            return HeartbeatLiveness(job_id, status, "STALE", age, True)',
        '        if False:  # MUTANT: a provably stale worker is never taken over\n            return HeartbeatLiveness(job_id, status, "STALE", age, True)',
        (f"{Q}test_rule_c_stale_heartbeat_permits_takeover_with_an_epoch_bump",),
        "a provably stale worker can never be fenced (liveness becomes a deadlock)",
    ),
    Mutant(
        "M13",
        QUEUE,
        "            if refusal is None:\n                refusal = self._authorize_publication(",
        "            if False:  # MUTANT: the pre-publish authorization is skipped\n                refusal = self._authorize_publication(",
        (
            f"{Q}test_stale_attempt_cannot_publish",
            f"{Q}test_not_in_flight_and_unknown_job_are_refused",
        ),
        "publication no longer proves the publishing attempt still owns the job",
    ),
    Mutant(
        "M14",
        QUEUE,
        '        if row["attempt_id"] != attempt_id or int(row["attempt_epoch"]) != attempt_epoch:\n            return "STALE_ATTEMPT"',
        '        if False:  # MUTANT: a stale attempt/epoch is authorized\n            return "STALE_ATTEMPT"',
        (
            f"{Q}test_stale_attempt_cannot_publish",
            f"{Q}test_the_one_millisecond_later_publish_is_blocked",
        ),
        "a stale attempt or epoch is allowed to publish into the final root",
    ),
    Mutant(
        "M15",
        QUEUE,
        '        if int(row["cancel_requested"]) == 1:\n            connection.execute(\n                "UPDATE queue_state SET status = \'CANCELLED_FENCED\' WHERE job_id = ?",',
        '        if int(row["cancel_requested"]) == 0:  # MUTANT: the cancel flag is inverted\n            connection.execute(\n                "UPDATE queue_state SET status = \'CANCELLED_FENCED\' WHERE job_id = ?",',
        (
            f"{Q}test_cancelled_job_blocks_publication_and_is_fenced",
            f"{Q}test_publication_is_atomic_and_recorded",
        ),
        "a cancelled job can still publish its artifact",
    ),
    Mutant(
        "M16",
        QUEUE,
        "            if entry.forensic_hold or now_ns - entry.quarantined_at_ns < min_retention_ns",
        "            if now_ns - entry.quarantined_at_ns < min_retention_ns  # MUTANT: forensic_hold evictable",
        (f"{Q}test_retention_never_evicts_a_forensic_hold",),
        "a forensic hold can be evicted by retention (evidence destruction)",
    ),
    Mutant(
        "M17",
        QUEUE,
        "            if entry.quarantine_id in protected:\n                continue",
        "            if False:  # MUTANT: protected entries are evicted anyway\n                continue",
        (
            f"{Q}test_retention_respects_the_minimum_age",
            f"{Q}test_retention_never_evicts_a_forensic_hold",
        ),
        "minimum-retention protection is bypassed during eviction",
    ),
    Mutant(
        "M18",
        QUEUE,
        '            if status == "QUEUED":\n                connection.execute(\n                    "UPDATE queue_state SET status = \'CANCELLED_PRE_DISPATCH\'"',
        '            if status == "IN_FLIGHT":  # MUTANT: pre-dispatch cancel writes the wrong stage\n                connection.execute(\n                    "UPDATE queue_state SET status = \'CANCELLED_PRE_DISPATCH\'"',
        (
            f"{Q}test_pre_dispatch_cancellation_is_terminal",
            f"{Q}test_in_flight_cancellation_fences_the_attempt",
        ),
        "cancellation no longer distinguishes pre-dispatch from in-flight",
    ),
    # ------------------------------------------------------------------ #
    # W0 — L4 proof engine (M19…M34)
    # ------------------------------------------------------------------ #
    Mutant(
        "M19",
        PROOF,
        "        if abs(total) >= abs(value):",
        "        if abs(total) < abs(value):  # MUTANT: compensation applied to the wrong term",
        (
            f"{P}test_neumaier_sum_is_exact_where_naive_summation_is_not",
            f"{P}test_neumaier_sum_handles_both_compensation_branches",
        ),
        "compensated summation loses the small term (Invariant 16)",
    ),
    Mutant(
        "M20",
        PROOF,
        "            if (\n                abs(norm_matrix[row_index][column_index] - norm_matrix[column_index][row_index])\n                > sym_tol\n            ):\n                return False",
        "            if False:  # MUTANT: an asymmetric covariance is accepted\n                return False",
        (f"{P}test_verify_covariance_psd_rejects_impossible_matrices",),
        "a non-symmetric matrix is reported as a valid covariance",
    ),
    Mutant(
        "M21",
        PROOF,
        "        if residual[index][index] < -eps_tol:\n            return False",
        "        if residual[index][index] < -eps_tol:\n            return True  # MUTANT: a negative variance is PSD",
        (f"{P}test_verify_covariance_psd_rejects_impossible_matrices",),
        "a negative variance is accepted as positive-semidefinite",
    ),
    Mutant(
        "M22",
        PROOF,
        '        if self.epistemic_state != "PASS" and self.passed:',
        "        if False:  # MUTANT: a non-PASS gate may still claim passed",
        (f"{P}test_gate_evaluation_rejects_an_unknown_state_and_an_honest_impossibility",),
        "a VIOLATED/UNOBSERVED gate is allowed to carry passed=True",
    ),
    Mutant(
        "M23",
        PROOF,
        '        if self.threshold_direction == "MIN":\n            return self.lower_bound < self.quality_threshold <= self.upper_bound',
        '        if self.threshold_direction == "MIN":\n            return False  # MUTANT: no straddle',
        (f"{P}test_a_min_threshold_that_straddles_the_interval_abstains",),
        "a straddling GUM interval is silently converted into a verdict (Invariant 8)",
    ),
    Mutant(
        "M24",
        PROOF,
        "        return self.lower_bound <= self.quality_threshold < self.upper_bound",
        "        return self.upper_bound <= self.quality_threshold  # MUTANT: MAX straddle ignored",
        (f"{P}test_a_max_threshold_that_straddles_the_interval_abstains",),
        "a MAX-direction straddling interval is not detected",
    ),
    Mutant(
        "M25",
        PROOF,
        '        if self.independent_verifier_verdict != "PASS":\n            return self.independent_verifier_verdict',
        "        if False:  # MUTANT: a verifier's abstention is ignored\n            return self.independent_verifier_verdict",
        (f"{P}test_an_abstaining_verifier_overrides_a_passing_measurement",),
        "a non-PASS independent verifier verdict no longer decides the state",
    ),
    Mutant(
        "M26",
        PROOF,
        '        if not (0.0 <= self.failure_rate <= 1.0):\n            raise L4EvidenceError("failure_rate must be in [0.0, 1.0]")',
        '        if not (0.0 <= self.failure_rate <= 2.0):  # MUTANT: failure_rate > 1 accepted\n            raise L4EvidenceError("failure_rate must be in [0.0, 1.0]")',
        (f"{P}test_telemetry_rejects_impossible_measurements",),
        "a failure rate outside [0, 1] is accepted as a measurement",
    ),
    Mutant(
        "M27",
        PROOF,
        '        if self.retry_count < 0:\n            raise L4EvidenceError("retry_count must be >= 0")',
        '        if self.retry_count < -1:  # MUTANT: a negative retry count is accepted\n            raise L4EvidenceError("retry_count must be >= 0")',
        (f"{P}test_telemetry_rejects_impossible_measurements",),
        "a negative retry count passes validation",
    ),
    Mutant(
        "M28",
        PROOF,
        '        if not self.quality_metric_name:\n            raise L4EvidenceError("quality_metric_name must be non-empty")',
        '        if False:  # MUTANT: an unnamed metric is accepted\n            raise L4EvidenceError("quality_metric_name must be non-empty")',
        (f"{P}test_telemetry_rejects_impossible_measurements",),
        "a production record may name no quality metric at all",
    ),
    Mutant(
        "M29",
        PROOF,
        '    if not isinstance(key_ring, StaticKeyRing):\n        raise L4ProofSignatureError("a StaticKeyRing is required to seal a proof")',
        '    if False:  # MUTANT: sealing accepts an arbitrary verifier\n        raise L4ProofSignatureError("a StaticKeyRing is required to seal a proof")',
        (f"{P}test_seal_refuses_anything_that_is_not_a_key_ring",),
        "proof sealing accepts something that is not a key ring",
    ),
    Mutant(
        "M30",
        PROOF,
        '    staged = replace(proof, key_id=key.key_id, hmac_signature="")',
        '    staged = replace(proof, hmac_signature="")  # MUTANT: key_id not bound before signing',
        (
            f"{P}test_seal_sets_the_key_id_before_it_signs",
            f"{P}test_verify_accepts_a_sealed_passing_proof",
        ),
        "the signature covers a payload that then changes (self-inflicted mismatch)",
    ),
    Mutant(
        "M31",
        PROOF,
        '            if not hmac.compare_digest(expected, proof.hmac_signature):\n                failures.append("SIGNATURE_MISMATCH")',
        '            if False:  # MUTANT: the HMAC comparison is skipped\n                failures.append("SIGNATURE_MISMATCH")',
        (f"{P}test_verify_rejects_a_payload_edited_after_signing",),
        "a tampered proof payload still verifies (Invariant 13)",
    ),
    Mutant(
        "M32",
        PROOF,
        '    if not proof.hmac_signature:\n        failures.append("UNSIGNED")',
        '    if False:  # MUTANT: an unsigned proof is accepted\n        failures.append("UNSIGNED")',
        (
            f"{P}test_verify_rejects_an_unsigned_proof",
            f"{P}test_recorder_refuses_to_store_a_claim_it_cannot_verify",
        ),
        "an unsigned proof is recorded as verified evidence",
    ),
    Mutant(
        "M33",
        PROOF,
        '    if proof.telemetry.interval_straddles_threshold:\n        failures.append("ABSTAIN_INSUFFICIENT_EVIDENCE")',
        '    if False:  # MUTANT: a straddling interval is promoted\n        failures.append("ABSTAIN_INSUFFICIENT_EVIDENCE")',
        (f"{P}test_verify_abstains_on_a_straddling_interval",),
        "a claim whose uncertainty straddles its threshold is promoted to L4",
    ),
    Mutant(
        "M34",
        PROOF,
        "        proof.telemetry.file_size_bytes != 0",
        "        proof.telemetry.file_size_bytes == 0  # MUTANT: a snapshot may claim bytes",
        (f"{P}test_a_state_snapshot_may_not_carry_file_bytes",),
        "a revision-state snapshot is allowed to assert file bytes it has no file for",
    ),
    # ------------------------------------------------------------------ #
    # W2 — provenance outbox / unification / passport (M35…M48)
    # ------------------------------------------------------------------ #
    Mutant(
        "M35",
        STAGE2B,
        "        if attempt_epoch < 0:",
        "        if attempt_epoch < -100:  # MUTANT: a negative epoch is appended",
        (f"{S}test_append_refuses_an_impossible_mutation",),
        "a negative attempt epoch is accepted and reaches the SQL layer",
    ),
    Mutant(
        "M36",
        STAGE2B,
        '            if not isinstance(value, str) or not value:\n                raise OutboxError(f"{name} must be a non-empty string")',
        '            if False:  # MUTANT: an empty identity component is accepted\n                raise OutboxError(f"{name} must be a non-empty string")',
        (f"{S}test_append_refuses_an_impossible_mutation",),
        "an event can be appended with an empty project/job/transaction id",
    ),
    Mutant(
        "M37",
        STAGE2B,
        '        if batch_size <= 0:\n            raise OutboxError("batch_size must be > 0")',
        '        if batch_size < 0:  # MUTANT: a zero-sized batch is accepted\n            raise OutboxError("batch_size must be > 0")',
        (f"{S}test_pending_refuses_a_non_positive_batch",),
        "a zero-sized reconciliation batch is silently accepted",
    ),
    Mutant(
        "M38",
        STAGE2B,
        '        if self._closed:\n            raise OutboxError("the provenance outbox is closed")\n        connection = self._connect()',
        '        if False:  # MUTANT: a closed store still opens a transaction\n            raise OutboxError("the provenance outbox is closed")\n        connection = self._connect()',
        (f"{S}test_store_closes_fail_closed",),
        "a closed outbox still hands out transactions",
    ),
    Mutant(
        "M39",
        STAGE2B,
        '        if existing is not None and existing.payload.get("outbox_key") == event.idempotency_key:',
        "        if False:  # MUTANT: an already-materialised event is replayed\n            return existing.node_id, (), False",
        (
            f"{S}test_reconciler_skips_an_event_that_is_already_materialised",
            f"{S}test_one_event_may_carry_two_assets_and_replays_exactly_once",
        ),
        "a crash-replayed event is written twice (idempotency broken)",
    ),
    Mutant(
        "M40",
        STAGE2B,
        "            return existing.node_id, (), True",
        "            pass  # MUTANT: invalidation re-asserts the node below",
        (
            f"{S}test_causal_invalidation_marks_the_reachable_downstream_set",
            f"{S}test_reconciler_skips_an_event_that_is_already_materialised",
        ),
        "an invalidation event re-asserts its target node instead of only flagging it",
    ),
    Mutant(
        "M41",
        STAGE2B,
        "            if current != node_id:",
        "            if True:  # MUTANT: the origin is invalidated along with its descendants",
        (f"{S}test_causal_invalidation_marks_the_reachable_downstream_set",),
        "the invalidated artifact is also stamped invalidated (status downgraded)",
    ),
    Mutant(
        "M42",
        STAGE2B,
        '        if batch_size <= 0:\n            raise OutboxError("batch_size must be > 0")',
        '        if False:  # MUTANT: a zero-sized reconciliation batch is served\n            raise OutboxError("batch_size must be > 0")',
        (f"{S}test_pending_refuses_a_non_positive_batch",),
        "reconciliation can be asked for zero events and silently converge",
    ),
    Mutant(
        "M43",
        STAGE2B,
        '                if edge.dst not in selected or edge.status != "active":',
        '                if edge.status != "active":  # MUTANT: the projection escapes its selection',
        (
            f"{S}test_projection_only_carries_active_edges_inside_the_selection",
            f"{S}test_projection_is_sorted_and_digest_bound",
        ),
        "the spine projection carries edges that leave the selected node set",
    ),
    Mutant(
        "M44",
        STAGE2B,
        "        return hmac.compare_digest(first.canonical_digest(), second.canonical_digest())",
        "        return True  # MUTANT: the round trip is asserted without comparing",
        (
            f"{S}test_lossless_roundtrip_holds_for_a_real_graph",
            f"{S}test_roundtrip_refuses_a_graph_that_cannot_be_projected_back",
        ),
        "a lossy projection is reported as a lossless round trip",
    ),
    Mutant(
        "M45",
        STAGE2B,
        "        canonical = tuple(sorted(set(self.input_asset_version_ids)))",
        "        canonical = tuple(self.input_asset_version_ids)  # MUTANT: order/dupes unproven",
        (f"{S}test_passport_envelope_refuses_an_unbound_envelope",),
        "the passport's asset list is no longer canonical (unstable digest)",
    ),
    Mutant(
        "M46",
        STAGE2B,
        '        if not hmac.compare_digest(expected, envelope.hmac_signature):\n            raise PassportRevisionLinkError("passport HMAC signature does not verify")',
        '        if False:  # MUTANT: a tampered passport verifies\n            raise PassportRevisionLinkError("passport HMAC signature does not verify")',
        (f"{S}test_verification_refuses_tampering_after_sealing",),
        "a passport edited after sealing still verifies",
    ),
    Mutant(
        "M47",
        STAGE2B,
        "            if actual != expected_value:\n                raise PassportRevisionLinkError(",
        "            if False:  # MUTANT: facts need not agree with the passport\n                raise PassportRevisionLinkError(",
        (f"{S}test_verification_refuses_a_node_that_records_other_facts",),
        "the passport need not agree with the durable graph's recorded facts",
    ),
    Mutant(
        "M48",
        STAGE2B,
        "        for asset_version_id in envelope.input_asset_version_ids:",
        "        for asset_version_id in envelope.input_asset_version_ids[:0]:  # MUTANT: ancestry unproven",
        (f"{S}test_verification_refuses_an_asset_that_is_not_an_ancestor",),
        "an input asset that is not an ancestor is accepted as lineage",
    ),
    Mutant(
        "M49",
        PROOF,
        '    if len(bare) != _SHA256_HEX_LENGTH or any(char not in "0123456789abcdef" for char in bare):',
        "    if len(bare) != _SHA256_HEX_LENGTH:  # MUTANT: any characters pass as a digest",
        (f"{P}test_a_malformed_digest_is_refused",),
        "a digest of the right length but of non-hex characters is accepted",
    ),
    Mutant(
        "M50",
        STAGE2B,
        '    if len(text) != _SHA256_HEX or any(char not in "0123456789abcdef" for char in text):',
        "    if len(text) != _SHA256_HEX:  # MUTANT: an uppercase or non-hex digest is accepted",
        (f"{S}test_a_digest_must_be_lowercase_hex",),
        "a non-canonical (uppercase or non-hex) digest is accepted as provenance material",
    ),
    Mutant(
        "M51",
        COLOR,
        '        if len(self.pixels) != self.width * self.height * 3:\n            raise ColorOperationError("pixel buffer length does not match the geometry")',
        '        if False:  # MUTANT: a mismatched raster geometry is accepted\n            raise ColorOperationError("pixel buffer length does not match the geometry")',
        (f"{C}test_raster_geometry_is_validated",),
        "a raster whose buffer does not match its geometry is accepted",
    ),
    Mutant(
        "M52",
        COLOR,
        "            if depth != 8 or colour not in (2, 6) or interlace != 0:",
        "            if depth != 8 or colour not in (2, 6):  # MUTANT: interlace unproven",
        (
            f"{C}test_decoder_refuses_an_interlaced_png",
            f"{C}test_decoder_accepts_rgba_and_rejects_what_it_cannot_represent",
        ),
        "an interlaced PNG is decoded as if its scanlines were sequential",
    ),
    Mutant(
        "M53",
        COLOR,
        '    if destination.is_symlink():\n        raise ColorOperationError(f"refusing to write through a symlink: {destination}")',
        '    if False:  # MUTANT: the writer follows a symlinked destination\n        raise ColorOperationError(f"refusing to write through a symlink: {destination}")',
        (f"{C}test_writer_is_atomic_and_follows_no_symlink",),
        "the artifact writer replaces through a symlink (Invariant 14)",
    ),
    Mutant(
        "M54",
        COLOR,
        "    if min(source_lms) <= 0.0 or min(target_lms) <= 0.0:",
        "    if False:  # MUTANT: a degenerate white point is adapted anyway",
        (f"{C}test_bradford_matrix_rejects_a_degenerate_white_point",),
        "an out-of-domain chromaticity produces a silently twisted matrix",
    ),
    Mutant(
        "M55",
        COLOR,
        "        if max(red, green, blue) - min(red, green, blue) > _NEUTRAL_SPREAD:\n            continue",
        "        if False:  # MUTANT: every pixel is treated as near-neutral\n            continue",
        (f"{C}test_neutral_residual_measures_only_near_neutral_pixels",),
        "the white-balance metric measures the scene's colour, not the cast",
    ),
    Mutant(
        "M56",
        COLOR,
        "    matrix = bradford_adaptation_matrix(source_cct, target_cct, tint_offset=tint)",
        "    matrix = bradford_adaptation_matrix(source_cct, target_cct)  # MUTANT: tint dropped",
        (f"{C}test_white_balance_tint_changes_the_bytes",),
        "the declared green-axis tint is silently ignored (a parameter with no effect)",
    ),
    Mutant(
        "M57",
        COLOR,
        "    return total / count if count else 0.0",
        "    return total / count if count else 1.0  # MUTANT: unmeasurable frame invented",
        (f"{C}test_neutral_residual_of_an_empty_raster_is_zero",),
        "an empty raster reports a fabricated non-zero chroma instead of 0",
    ),
    Mutant(
        "M58",
        STAGE2B,
        "        nodes = tuple(\n            MappingProxyType({key: node[key] for key in sorted(node)}) for node in dto.nodes\n        )",
        "        nodes = tuple(dto.nodes)  # MUTANT: re-derivation trusts the caller's dicts",
        (f"{S}test_rederivation_refuses_a_dto_that_is_not_canonical",),
        "a non-canonical DTO re-derives to a different digest (identity breaks)",
    ),
    Mutant(
        "M59",
        COLOR,
        "            >= _CRUSHED_LUMINANCE",
        "            >= 2.0  # MUTANT: no pixel can ever be reported as crushed",
        (f"{C}test_hdr_tonemap_reports_crushed_highlights_when_there_is_no_headroom",),
        "highlight crushing is never reported (the metric becomes a constant zero)",
    ),
    Mutant(
        "M60",
        COLOR,
        "    if mse == 0:\n        return 99.0",
        "    if mse == 0:\n        return 0.0  # MUTANT: a lossless round trip reports 0 dB",
        (
            f"{C}test_deband_on_a_uniform_frame_reports_a_perfect_psnr",
            f"{C}test_deband_denoise_smooths_contours_and_reports_psnr",
        ),
        "PSNR of an identical frame is reported as the worst possible value",
    ),
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _purge_bytecode(module: Path) -> None:
    """Delete every cached ``.pyc`` that could shadow the mutated source (Inv 5)."""
    for cache in REPO.rglob("__pycache__"):
        if cache.parent == module.parent or (
            cache.is_dir()
            and module.name.split(".")[0] in {p.name.split(".")[0] for p in cache.glob("*.pyc")}
        ):
            for artifact in cache.glob("*.pyc"):
                artifact.unlink(missing_ok=True)


def _test_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    source_root = str(REPO / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = source_root if not existing else source_root + os.pathsep + existing
    return env


def _run(tests: Sequence[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            [*PYTEST, *tests],
            cwd=REPO,
            capture_output=True,
            text=True,
            env=_test_env(),
            timeout=TEST_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None


def _verdict(completed: subprocess.CompletedProcess[str] | None) -> str:
    """``VALID_KILL`` only for exit 1 with a real failed test; else a precise reason."""
    if completed is None:
        return "TIMEOUT"
    output = (completed.stdout or "") + (completed.stderr or "")
    if completed.returncode == 0:
        return "SURVIVED"
    if completed.returncode != 1:
        return f"INVALID_EXIT_{completed.returncode}"
    if any(token in output for token in _INFRA_TOKENS):
        return "INVALID_INFRA"
    if not _FAILED_LINE.search(output):
        return "INVALID_NO_FAILED_LINE"
    return "VALID_KILL"


def run(mutants: Sequence[Mutant], *, verbose: bool = True) -> tuple[int, list[str]]:
    failures: list[str] = []
    killed = 0
    for mutant in mutants:
        original = mutant.module.read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        text = original.decode("utf-8")
        if text.count(mutant.anchor) != 1:
            failures.append(
                f"{mutant.mutant_id}: anchor appears {text.count(mutant.anchor)}x in "
                f"{mutant.module.name} (must be exactly 1)"
            )
            continue
        if verbose:
            print(f"\n=== {mutant.mutant_id}  {mutant.property_broken}")

        baseline = _verdict(_run(mutant.tests))
        if baseline != "SURVIVED":  # SURVIVED here means "exit 0" on unmutated code
            failures.append(f"{mutant.mutant_id}: baseline not GREEN ({baseline})")
            if verbose:
                print(f"  baseline: NOT GREEN ({baseline}) — mutant is not meaningful")
            continue
        if verbose:
            print("  baseline: GREEN")

        _purge_bytecode(mutant.module)
        mutant.module.write_text(text.replace(mutant.anchor, mutant.replacement), encoding="utf-8")
        try:
            verdict = _verdict(_run(mutant.tests))
        finally:
            mutant.module.write_bytes(original)
            _purge_bytecode(mutant.module)
        if _sha256(mutant.module) != digest:  # pragma: no cover - restoration guard
            failures.append(f"{mutant.mutant_id}: source NOT restored byte-identically")
            continue
        if verdict != "VALID_KILL":
            failures.append(f"{mutant.mutant_id}: {verdict}")
            if verbose:
                print(f"  mutant: {verdict} — property NOT caught")
            continue

        restored = _verdict(_run(mutant.tests))
        if restored != "SURVIVED":
            failures.append(f"{mutant.mutant_id}: restored tree not GREEN ({restored})")
            if verbose:
                print(f"  restored: NOT GREEN ({restored})")
            continue
        killed += 1
        if verbose:
            print(f"  mutant: VALID_KILL; restored: GREEN; sha {digest[:12]}")
    return killed, failures


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", action="append", default=[], help="run only these ids (M07)")
    parser.add_argument("--list", action="store_true", help="list the mutants and exit")
    options = parser.parse_args(argv)

    if len(MUTANTS) != 60:
        raise SystemExit(f"the campaign must declare exactly 60 mutants, found {len(MUTANTS)}")
    ids = [mutant.mutant_id for mutant in MUTANTS]
    if len(set(ids)) != len(ids):
        raise SystemExit("mutant ids must be unique")

    if options.list:
        for mutant in MUTANTS:
            print(f"{mutant.mutant_id}  {mutant.module.name:28s}  {mutant.property_broken}")
        return 0

    selected = MUTANTS
    if options.only:
        wanted = {value.strip().upper() for value in options.only}
        selected = tuple(mutant for mutant in MUTANTS if mutant.mutant_id in wanted)
        if not selected:
            raise SystemExit(f"no mutant matched {sorted(wanted)}")

    killed, failures = run(selected)
    print(f"\n=== summary: {killed}/{len(selected)} VALID_KILL")
    if failures:
        for failure in failures:
            print(f"  FAIL: {failure}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
