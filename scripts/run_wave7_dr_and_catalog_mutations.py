#!/usr/bin/env python3
# ruff: noqa: E501  (the anchors/mutants are verbatim source lines, kept intact)
"""Wave 7 DR + catalog-runtime mutation campaign — M01…M70.

Seventy AST mutants, one per *behaviour someone could regress*, spread over
the eight modules this mission adds:

======================  ======================================================
  M01…M10  (10)           ``fenced_lease_consensus.py``       — lease fencing
  M11…M20  (10)           ``chandy_lamport_snapshot.py``      — consistent cuts
  M21…M30  (10)           ``remote_cas_dr_verifier.py``       — AEAD CAS DR
  M31…M40  (10)           ``portrait_pipeline_executor.py``   — portrait ops
  M41…M50  (10)           ``scene_pipeline_executor.py``      — scene physics
  M51…M58  ( 8)           ``omega_atlas_unified_dispatcher.py`` — kernels
  M59…M66  ( 8)           ``pwa_offline_range_conformance.py`` — PWA 206/offline
  M67…M70  ( 4)           ``_real_bytes.py``                  — pixel/PNG maths
======================  =====================================================

Method (the same discipline the repository already uses):

* every mutant is an **AST-level** edit: the anchor must appear exactly once,
  the mutated module must still parse (``ast.parse``) and the campaign records
  the AST node classes that changed, so a mutant that only breaks the syntax is
  ``INVALID_SYNTAX`` and never a kill;
* the *baseline* must be GREEN before a mutant is meaningful, and a mutant that
  lands on a non-green baseline is reported as invalid, never as a kill;
* the mutant must turn the focused test GREEN → RED, and the verdict is
  ``VALID_KILL`` only when pytest exits 1 with a real ``FAILED`` line — a
  collection error, a syntax error or a timeout is ``INVALID``;
* the source bytes are restored inside ``finally`` and re-verified by SHA-256,
  so the campaign is idempotent and leaves the tree byte-identical;
* bytecode can never shadow a mutant — three independent layers: the runner
  itself runs with ``sys.dont_write_bytecode``; every pytest subprocess runs
  with ``-B`` and ``PYTHONDONTWRITEBYTECODE=1``; and the ``.pyc`` caches of the
  mutated module (``importlib.util.cache_from_source`` plus every
  ``__pycache__`` holding a namesake) are deleted before *and* after each run.

Usage::

    python scripts/run_wave7_dr_and_catalog_mutations.py            # all 70
    python scripts/run_wave7_dr_and_catalog_mutations.py --only M07 # one
    python scripts/run_wave7_dr_and_catalog_mutations.py --list
    python scripts/run_wave7_dr_and_catalog_mutations.py --check    # anchors only
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

sys.dont_write_bytecode = True  # purge layer 1: this process never writes .pyc

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src/nexus_ai_agent"

FENCING = SRC / "execution/multihost_fencing_and_dr/fenced_lease_consensus.py"
SNAPSHOT = SRC / "execution/multihost_fencing_and_dr/chandy_lamport_snapshot.py"
DR = SRC / "execution/multihost_fencing_and_dr/remote_cas_dr_verifier.py"
PORTRAIT = SRC / "creative/catalog_runtime_closure/portrait_pipeline_executor.py"
SCENE = SRC / "creative/catalog_runtime_closure/scene_pipeline_executor.py"
DISPATCH = SRC / "creative/catalog_runtime_closure/omega_atlas_unified_dispatcher.py"
PWA = SRC / "creative/catalog_runtime_closure/pwa_offline_range_conformance.py"
BYTES = SRC / "creative/catalog_runtime_closure/_real_bytes.py"

DR_T = "tests/unit/execution/multihost_fencing_and_dr/"
CAT_T = "tests/unit/creative/catalog_runtime_closure/"
F = DR_T + "test_fenced_lease_consensus.py::"
S = DR_T + "test_chandy_lamport_snapshot.py::"
D = DR_T + "test_remote_cas_dr_verifier.py::"
P = CAT_T + "test_portrait_pipeline_executor.py::"
C = CAT_T + "test_scene_pipeline_executor.py::"
K = CAT_T + "test_omega_atlas_unified_dispatcher.py::"
W = CAT_T + "test_pwa_offline_range_conformance.py::"
B = CAT_T + "test_real_bytes.py::"

PYTEST = [
    sys.executable,
    "-B",  # purge layer 2a: the interpreter flag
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

#: The only verdicts classified as infrastructure failures, and therefore the
#: only ones a single retry may follow: our own wall clock expired (``TIMEOUT``),
#: pytest reported a collection/infrastructure crash (``INVALID_INFRA``), the run
#: was interrupted (exit 2) or pytest died of an internal error (exit 3).  Every
#: other reading -- ``SURVIVED``, a red baseline, a usage error (exit 4), no
#: tests collected (exit 5), a non-zero exit without a ``FAILED`` line -- is a
#: semantic measurement of the mutant and is final: it is reported as measured
#: and a retry can never turn it into a kill.
_INFRA_VERDICTS = frozenset({"TIMEOUT", "INVALID_INFRA", "INVALID_EXIT_2", "INVALID_EXIT_3"})


@dataclass(frozen=True)
class Mutant:
    """One surgical source replacement and the tests that must notice it."""

    mutant_id: str
    module: Path
    anchor: str
    replacement: str
    tests: tuple[str, ...]
    property_broken: str


MUTANTS: tuple[Mutant, ...] = (
    # ------------------------------------------------------------------ #
    # Lease fencing (M01…M10)
    # ------------------------------------------------------------------ #
    Mutant(
        "M01",
        FENCING,
        "        return hmac.compare_digest(self.seal(grant.seal_fields()), grant.hmac_seal)\n",
        "        return True  # MUTANT: a forged grant seal verifies\n",
        (
            f"{F}test_release_expires_the_lease_and_leaves_the_fence_untouched",
            f"{F}test_storage_fence_rejects_unknown_or_cross_resource_tokens",
        ),
        "a tampered lease grant is accepted by the storage fence",
    ),
    Mutant(
        "M02",
        FENCING,
        "        return hmac.compare_digest(self.seal(receipt.seal_fields()), receipt.hmac_seal)\n",
        "        return True  # MUTANT: a forged receipt seal verifies\n",
        (f"{F}test_tampered_persisted_receipt_is_refused_by_commit_history",),
        "a tampered persisted fence-commit receipt is trusted",
    ),
    Mutant(
        "M03",
        FENCING,
        "        lamport = observed + 1  # L(e) = max(L_local, L_msg) + 1\n",
        "        lamport = observed  # MUTANT: the clock does not advance\n",
        (f"{F}test_lamport_clock_is_max_plus_one_and_never_goes_backwards",),
        "L(e) = max(L_local, L_msg): equal events no longer get distinct stamps",
    ),
    Mutant(
        "M04",
        FENCING,
        '        return min(grant.expires_at_ns, int(row["expires_at_ns"]))\n',
        "        return grant.expires_at_ns  # MUTANT: a voluntary release no longer shortens the lease\n",
        (f"{F}test_release_expires_the_lease_and_leaves_the_fence_untouched",),
        "a released lease keeps its full original expiry",
    ),
    Mutant(
        "M05",
        FENCING,
        "        if abs(skew_ns) > self._max_skew_ns or abs(drift_ns) > self._max_skew_ns:\n",
        "        if False:  # MUTANT: wall-clock skew is never flagged\n",
        (f"{F}test_wall_clock_skew_beyond_tau_is_flagged_not_trusted",),
        "a host clock beyond tau_max_skew is trusted silently",
    ),
    Mutant(
        "M06",
        FENCING,
        "            if token <= high_watermark:\n",
        "            if token < high_watermark:  # MUTANT: replaying the high-watermark is fine\n",
        (f"{F}test_storage_fence_rejects_zombie_token_after_takeover",),
        "the ABA case (token == high-watermark) is no longer prevented",
    ),
    Mutant(
        "M07",
        FENCING,
        "            if token < live_token:\n",
        "            if token > live_token:  # MUTANT: superseded tokens pass\n",
        (f"{F}test_same_owner_renews_and_other_host_is_refused",),
        "a superseded fencing token is not refused as SUPERSEDED_FENCING_TOKEN",
    ),
    Mutant(
        "M08",
        FENCING,
        "                    disposition = LeaseDisposition.TAKEN_OVER\n"
        "                    epoch_id = (holder.epoch_id if holder is not None else 0) + 1\n",
        "                    disposition = LeaseDisposition.TAKEN_OVER\n"
        "                    epoch_id = 0  # MUTANT: takeover does not open a new epoch\n",
        (
            f"{F}test_expired_holder_is_taken_over_by_acquire_and_orphaned_rows_fail_closed",
            f"{F}test_expired_lease_is_taken_over_into_a_new_epoch",
        ),
        "an expired lease is taken over without bumping the epoch",
    ),
    Mutant(
        "M09",
        FENCING,
        "            if now >= self._effective_expiry(conn, grant):\n",
        "            if False:  # MUTANT: a released or expired grant still commits\n",
        (f"{F}test_release_expires_the_lease_and_leaves_the_fence_untouched",),
        "a released lease's token is still accepted by the fence commit",
    ),
    Mutant(
        "M10",
        FENCING,
        '    if value <= 0:\n        raise ValueError(f"{name} must be positive")\n',
        "    if value < 0:  # MUTANT: zero is accepted where a positive int is required\n"
        '        raise ValueError(f"{name} must be positive")\n',
        (
            f"{F}test_acquire_lease_validates_its_arguments",
            f"{F}test_constructor_and_argument_validation",
        ),
        "zero-valued durations/tokens pass argument validation",
    ),
    # ------------------------------------------------------------------ #
    # Consistent cuts (M11…M20)
    # ------------------------------------------------------------------ #
    Mutant(
        "M11",
        SNAPSHOT,
        '            raise ValueError("size_bytes must be non-negative")\n',
        "            pass  # MUTANT: a negative blob size is accepted\n",
        (f"{S}test_record_blob_and_outbox_validate_their_arguments",),
        "the CAS inventory accepts a blob with a negative size",
    ),
    Mutant(
        "M12",
        SNAPSHOT,
        '                "SELECT * FROM execution_outbox WHERE lamport_clock <= ? ORDER BY message_id",\n',
        '                "SELECT * FROM execution_outbox WHERE lamport_clock < ? ORDER BY message_id",\n',
        (f"{S}test_capture_pins_a_consistent_cut_and_writes_a_verifiable_backup",),
        "outbox messages stamped at the cut are dropped from the cut",
    ),
    Mutant(
        "M13",
        SNAPSHOT,
        '    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)\n',
        '    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)  # MUTANT: a symlinked backup is followed\n',
        (f"{S}test_verify_snapshot_detects_a_tampered_backup_and_a_missing_predecessor",),
        "the backup is opened through a symlink (path safety dropped)",
    ),
    Mutant(
        "M14",
        SNAPSHOT,
        '                raise SnapshotError(f"event_id {eid!r} was already recorded")\n',
        "                pass  # MUTANT: a duplicate event id is accepted\n",
        (f"{S}test_record_event_validates_and_rejects_unknown_parents",),
        "the causal log accepts the same event id twice",
    ),
    Mutant(
        "M15",
        SNAPSHOT,
        '                    raise SnapshotError(f"depends_on {depends_on!r} is not a recorded event")\n',
        "                    pass  # MUTANT: a dangling causal edge is accepted\n",
        (f"{S}test_record_event_validates_and_rejects_unknown_parents",),
        "an event may depend on a parent that does not exist",
    ),
    Mutant(
        "M16",
        SNAPSHOT,
        "        backup_ok = hmac.compare_digest(backup_sha256, snapshot.sqlite_backup_sha256) and (\n",
        "        backup_ok = (  # MUTANT: the backup digest is never compared\n",
        (f"{S}test_verify_snapshot_detects_a_tampered_backup_and_a_missing_predecessor",),
        "a tampered SQLite backup still verifies",
    ),
    Mutant(
        "M17",
        SNAPSHOT,
        '    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(\n',
        '    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(\n',
        (f"{S}test_canonical_snapshot_bytes_are_sorted_compact_and_ascii",),
        "canonical snapshot bytes are no longer pure ASCII",
    ),
    Mutant(
        "M18",
        SNAPSHOT,
        "                if strict and (orphans or future or missing):\n",
        "                if False:  # MUTANT: an inconsistent cut is captured anyway\n",
        (f"{S}test_orphan_outbox_reference_breaks_the_cut_and_leaves_no_backup",),
        "capture_snapshot no longer refuses an inconsistent cut",
    ),
    Mutant(
        "M19",
        SNAPSHOT,
        "            if event.depends_on is not None and event.depends_on not in event_ids\n",
        "            if False  # MUTANT: missing predecessors are never reported\n",
        (f"{S}test_verify_snapshot_detects_a_tampered_backup_and_a_missing_predecessor",),
        "the independent verifier no longer sees dangling causal edges",
    ),
    Mutant(
        "M20",
        SNAPSHOT,
        '            raise SnapshotError(f"snapshot backup {path} is not a regular file")\n',
        "            pass  # MUTANT: a directory or device passes as a backup\n",
        (f"{S}test_verify_snapshot_detects_a_tampered_backup_and_a_missing_predecessor",),
        "the regular-file (O_NOFOLLOW) check on the backup is skipped",
    ),
    # ------------------------------------------------------------------ #
    # AEAD CAS disaster recovery (M21…M30)
    # ------------------------------------------------------------------ #
    Mutant(
        "M21",
        DR,
        '    return hashlib.sha256(b"\\x00" + leaf).digest()\n',
        '    return hashlib.sha256(b"\\x01" + leaf).digest()  # MUTANT: leaf == node domain\n',
        (f"{D}test_merkle_tree_inclusion_proofs_follow_rfc6962",),
        "RFC 6962 leaf/second-preimage domain separation is gone",
    ),
    Mutant(
        "M22",
        DR,
        "        return sn == 0 and hmac.compare_digest(computed, bytes(root))\n",
        "        return True  # MUTANT: every inclusion proof verifies\n",
        (f"{D}test_merkle_tree_inclusion_proofs_follow_rfc6962",),
        "a forged Merkle audit path verifies",
    ),
    Mutant(
        "M23",
        DR,
        '    digest = hashlib.md5(b"".join(hashlib.md5(p).digest() for p in parts))  # noqa: S324\n',
        '    digest = hashlib.md5(b"".join(hashlib.md5(p).hexdigest().encode() for p in parts))  # noqa: S324\n',
        (f"{D}test_s3_multipart_etag_matches_the_s3_formula",),
        "the multipart ETag no longer follows the S3 formula",
    ),
    Mutant(
        "M24",
        DR,
        "            return payload[:-1] if payload else payload\n",
        "            return payload  # MUTANT: TRUNCATE is a no-op\n",
        (f"{D}test_local_object_store_emulator_stores_digests_and_fires_faults_once",),
        "the clean-room transport cannot simulate a truncated object",
    ),
    Mutant(
        "M25",
        DR,
        "            flipped[-1] ^= 0x01\n",
        "            flipped[-1] ^= 0x00  # MUTANT: BIT_FLIP flips nothing\n",
        (f"{D}test_local_object_store_emulator_stores_digests_and_fires_faults_once",),
        "the clean-room transport cannot simulate a bit flip",
    ),
    Mutant(
        "M26",
        DR,
        "        return hmac.compare_digest(self.sign(payload), signature_hex)\n",
        "        return True  # MUTANT: any HMAC signature verifies\n",
        (f"{D}test_hmac_signer_redacts_and_verifies_constant_time",),
        "manifest HMAC signatures are no longer verified",
    ),
    Mutant(
        "M27",
        DR,
        '        return f"KeyMaterial(key_id={self.key_id!r}, material=<redacted>)"\n',
        '        return f"KeyMaterial(key_id={self.key_id!r}, material={self.material!r})"  # MUTANT\n',
        (f"{D}test_key_material_validation_and_redaction",),
        "the AEAD key material leaks through repr/str",
    ),
    Mutant(
        "M28",
        DR,
        "    if target.exists() and (not target.is_dir() or any(target.iterdir())):\n",
        "    if False:  # MUTANT: any target directory is accepted\n",
        (f"{D}test_restore_drill_refuses_a_non_fresh_target_and_a_bad_signature",),
        "the clean-room restore no longer demands a fresh empty target",
    ),
    Mutant(
        "M29",
        DR,
        "    if not hmac.compare_digest(tree.root_hex(), m.merkle_root_hex):\n",
        "    if False:  # MUTANT: the Merkle root is recomputed but never compared\n",
        (f"{D}test_restore_drill_detects_tampering_at_every_other_layer",),
        "a manifest whose chunk records disagree with its Merkle root restores",
    ),
    Mutant(
        "M30",
        DR,
        "    if [c.index for c in chunk_records] != list(range(len(chunk_records))):\n",
        "    if False:  # MUTANT: chunk indices need not be contiguous\n",
        (f"{D}test_restore_drill_detects_tampering_at_every_other_layer",),
        "a manifest with a hole in its chunk indices restores",
    ),
    # ------------------------------------------------------------------ #
    # Portrait runtime (M31…M40)
    # ------------------------------------------------------------------ #
    Mutant(
        "M31",
        PORTRAIT,
        "    if identity < floor:\n",
        "    if identity < 0.0:  # MUTANT: identity loss is never flagged\n",
        (f"{P}test_verifier_flags_identity_loss",),
        "the identity-correlation floor is abandoned",
    ),
    Mutant(
        "M32",
        PORTRAIT,
        "        if delta > _ABSORBANCE_TOLERANCE:\n",
        "        if False:  # MUTANT: skin chromophores may drift in skin operations\n",
        (f"{P}test_verifier_guards_skin_chromophores_and_pores",),
        "skin absorbance is no longer guarded for skin-touching operations",
    ),
    Mutant(
        "M33",
        PORTRAIT,
        "    elif delta > 1e-5:\n",
        "    elif False:  # MUTANT: a non-skin operation may repaint the skin\n",
        (f"{P}test_verifier_guards_skin_chromophores_and_pores",),
        "skin chromophore drift in a non-skin operation goes unnoticed",
    ),
    Mutant(
        "M34",
        PORTRAIT,
        "    if operation_id in _PORE_GUARDED and not (\n",
        "    if False and not (  # MUTANT: pore energy is unguarded\n",
        (f"{P}test_verifier_guards_skin_chromophores_and_pores",),
        "retouch operations may erase skin micro-texture",
    ),
    Mutant(
        "M35",
        PORTRAIT,
        "    if require_pass and not passed:\n",
        "    if False:  # MUTANT: require_pass is a no-op\n",
        (f"{P}test_require_pass_fails_closed_on_an_operation_that_breaks_identity",),
        "require_pass no longer fails closed on a failing operation",
    ),
    Mutant(
        "M36",
        PORTRAIT,
        "    if not np.all(np.isfinite(output)) or output.min() < 0.0 or output.max() > 1.0:\n",
        "    if False:  # MUTANT: non-finite output is executed\n",
        (f"{P}test_execute_rejects_non_finite_output_from_an_operation",),
        "a non-finite operation output reaches the verifier",
    ),
    Mutant(
        "M37",
        PORTRAIT,
        "    if operation_id not in _OPERATION_TABLE:\n"
        '        raise PortraitPipelineError(f"unknown portrait operation {operation_id!r}")\n',
        "    if operation_id not in _OPERATION_TABLE:  # MUTANT: an unknown operation falls through\n"
        "        pass\n",
        (f"{P}test_unknown_operation_is_refused_before_touching_pixels",),
        "an unknown operation id is not refused up front",
    ),
    Mutant(
        "M38",
        PORTRAIT,
        "    input_sha = frame.png_sha256()\n",
        "    input_sha = output_sha  # MUTANT: the passport binds the output to itself\n",
        (f"{P}test_every_operation_passes_is_deterministic_and_passported",),
        "the passport's source digest no longer identifies the input frame",
    ),
    Mutant(
        "M39",
        PORTRAIT,
        "    if float(pore_mask.sum()) < 16:\n",
        "    if False:  # MUTANT: an empty pore mask is used as-is\n",
        (f"{P}test_verifier_falls_back_to_the_full_skin_mask_when_the_pore_mask_is_empty",),
        "the pore metric no longer falls back to the full skin mask",
    ),
    Mutant(
        "M40",
        PORTRAIT,
        "    if not isinstance(signing_key, (bytes, bytearray)) or len(signing_key) < 32:\n",
        "    if False:  # MUTANT: any signing key is accepted\n",
        (f"{P}test_unknown_operation_is_refused_before_touching_pixels",),
        "a weak passport signing key is accepted",
    ),
    # ------------------------------------------------------------------ #
    # Scene physics (M41…M50)
    # ------------------------------------------------------------------ #
    Mutant(
        "M41",
        SCENE,
        '            v.append("sky region does not equal the replacement sky")\n',
        "            pass  # MUTANT\n",
        (f"{C}test_sky_replace_rules",),
        "sky replacement no longer demands the physical sky in the sky region",
    ),
    Mutant(
        "M42",
        SCENE,
        '            v.append("foreground re-lighting is not the sky-temperature gain")\n',
        "            pass  # MUTANT\n",
        (f"{C}test_sky_replace_rules",),
        "sky replacement no longer checks the colour-temperature relight",
    ),
    Mutant(
        "M43",
        SCENE,
        '            v.append("output does not follow Koschmieder transmittance")\n',
        "            pass  # MUTANT\n",
        (f"{C}test_volumetric_fog_rules",),
        "fog no longer has to follow Koschmieder extinction",
    ),
    Mutant(
        "M44",
        SCENE,
        '            v.append("far layers lost less contrast than near layers (fog not depth-driven)")\n',
        "            pass  # MUTANT\n",
        (f"{C}test_volumetric_fog_rules",),
        "fog contrast loss no longer has to be depth-driven",
    ),
    Mutant(
        "M45",
        SCENE,
        '            v.append("ground does not follow the Fresnel mix law")\n',
        "            pass  # MUTANT\n",
        (f"{C}test_wet_surface_rules",),
        "wet surfaces no longer follow the Fresnel mix law",
    ),
    Mutant(
        "M46",
        SCENE,
        '            v.append("no shadow was cast")\n',
        "            pass  # MUTANT\n",
        (f"{C}test_shadow_rules",),
        "a shadow operation that casts no shadow passes",
    ),
    Mutant(
        "M47",
        SCENE,
        '            v.append("no flare energy was added")\n',
        "            pass  # MUTANT\n",
        (f"{C}test_flare_rules",),
        "a flare operation that adds no energy passes",
    ),
    Mutant(
        "M48",
        SCENE,
        '            v.append("scene did not darken to a night exposure")\n',
        "            pass  # MUTANT\n",
        (f"{C}test_day_to_night_rules",),
        "day-to-night no longer has to darken the exposure",
    ),
    Mutant(
        "M49",
        SCENE,
        '            v.append("too few agents were rendered to form depth layers")\n',
        "            pass  # MUTANT\n",
        (f"{C}test_crowd_rules",),
        "a crowd of too few agents passes",
    ),
    Mutant(
        "M50",
        SCENE,
        "    if not np.all(np.isfinite(raw)) or raw.min() < 0.0 or raw.max() > 1.0:\n",
        "    if False:  # MUTANT: non-finite output is executed\n",
        (f"{C}test_execute_refuses_a_non_finite_or_out_of_range_operation_output",),
        "a non-finite scene output reaches the verifier",
    ),
    # ------------------------------------------------------------------ #
    # Scientific dispatcher (M51…M58)
    # ------------------------------------------------------------------ #
    Mutant(
        "M51",
        DISPATCH,
        "            if spec.kernel_id != kernel_id:\n",
        "            if False:  # MUTANT: registry keys need not match spec ids\n",
        (f"{K}test_registry_refuses_an_empty_or_mismatched_registry",),
        "a registry entry whose key differs from its spec id is accepted",
    ),
    Mutant(
        "M52",
        DISPATCH,
        "        if not specs:\n",
        "        if False:  # MUTANT: an empty registry is accepted\n",
        (f"{K}test_registry_refuses_an_empty_or_mismatched_registry",),
        "an empty scientific registry is accepted",
    ),
    Mutant(
        "M53",
        DISPATCH,
        "            passed = bool(measured.passed) and _finite(metrics)\n",
        "            passed = True  # MUTANT: a failing or non-finite kernel passes\n",
        (f"{K}test_dispatcher_fails_closed_on_a_crashing_or_dishonest_verifier",),
        "a dishonest verifier can no longer fail a kernel",
    ),
    Mutant(
        "M54",
        DISPATCH,
        '            metrics = {"exception": 1.0}\n',
        "            metrics = {}  # MUTANT: a crash leaves no metric trace\n",
        (f"{K}test_dispatcher_fails_closed_on_a_crashing_or_dishonest_verifier",),
        "a crashing kernel is recorded without its exception metric",
    ),
    Mutant(
        "M55",
        DISPATCH,
        "    lines.extend(f\"metric.{k}={format(float(v), '.17g')}\" for k, v in sorted(metrics.items()))\n",
        "    lines.extend(f\"metric.{k}={format(float(v), '.17g')}\" for k, v in metrics.items())\n",
        (f"{K}test_canonical_bytes_are_sorted_and_precision_stable",),
        "canonical verification bytes are no longer key-sorted",
    ),
    Mutant(
        "M56",
        DISPATCH,
        '            raise ScientificDispatcherError(f"unknown scientific kernel {kernel_id!r}") from exc\n',
        "            raise KeyError(kernel_id) from exc  # MUTANT: untyped refusal\n",
        (f"{K}test_registry_lists_exactly_21_kernels_over_three_families",),
        "an unknown kernel id is no longer refused with the typed error",
    ),
    Mutant(
        "M57",
        DISPATCH,
        "        results = tuple(self.verify(kernel_id, clock_ns=clock) for kernel_id in self._registry)\n",
        "        results = tuple(self.verify(kernel_id, clock_ns=clock) for kernel_id in list(self._registry)[:1])\n",
        (f"{K}test_every_kernel_verifies_and_the_portfolio_is_reproducible",),
        "verify_all only verifies the first kernel",
    ),
    Mutant(
        "M58",
        DISPATCH,
        "        return importlib.import_module(self.spec(kernel_id).module_path)\n",
        "        return importlib  # MUTANT: the stdlib module is returned instead\n",
        (f"{K}test_import_kernel_returns_the_real_module",),
        "import_kernel no longer returns the kernel's real module",
    ),
    # ------------------------------------------------------------------ #
    # PWA offline / 206 range conformance (M59…M66)
    # ------------------------------------------------------------------ #
    Mutant(
        "M59",
        PWA,
        "_DROP_FRACTIONS: Final[tuple[float, float]] = (0.37, 0.81)\n",
        "_DROP_FRACTIONS: Final[tuple[float, float]] = (0.37, 0.37)  # MUTANT\n",
        (f"{W}test_all_five_scenarios_pass_against_the_shipped_shell",),
        "the connection-drop scenario no longer drops at 81 %",
    ),
    Mutant(
        "M60",
        PWA,
        "            if record.start_byte != cursor:\n",
        "            if False:  # MUTANT: gaps and re-downloads are ignored\n",
        (f"{W}test_range_coverage_audit_flags_every_kind_of_discontinuity",),
        "the range audit no longer detects a gap / re-download",
    ),
    Mutant(
        "M61",
        PWA,
        "            if record.status_code != 206:\n",
        "            if False:  # MUTANT: a non-206 response is accepted\n",
        (f"{W}test_range_coverage_audit_flags_every_kind_of_discontinuity",),
        "the range audit no longer demands HTTP 206",
    ),
    Mutant(
        "M62",
        PWA,
        "        if cursor != total:\n",
        "        if False:  # MUTANT: a short download is complete\n",
        (f"{W}test_range_coverage_audit_flags_every_kind_of_discontinuity",),
        "the range audit no longer detects a truncated download",
    ),
    Mutant(
        "M63",
        PWA,
        "        (blob for blob in unique.values() if blob.content_hash not in pinned),\n",
        "        (blob for blob in unique.values()),  # MUTANT: pinned blobs are evictable\n",
        (f"{W}test_pinned_lru_eviction_planner_respects_pins_and_recency",),
        "the eviction planner may evict pinned blobs",
    ),
    Mutant(
        "M64",
        PWA,
        "    if pinned_used > quota_limit_bytes:\n",
        "    if False:  # MUTANT: an impossible quota does not fail closed\n",
        (f"{W}test_pinned_lru_eviction_planner_respects_pins_and_recency",),
        "a quota smaller than the pinned bytes is not refused",
    ),
    Mutant(
        "M65",
        PWA,
        '    name = url[len(_STUDIO_PREFIX) :] or "index.html"\n',
        '    name = url or "index.html"  # MUTANT: the /studio/ prefix is not stripped\n',
        (f"{W}test_served_asset_resolves_the_studio_url_space",),
        "served-asset resolution no longer maps /studio/ URLs to files",
    ),
    Mutant(
        "M66",
        PWA,
        '        if missing:\n            raise PwaConformanceError(f"service worker install would reject: missing {missing}")\n',
        "        if False:  # MUTANT: install rejects nothing\n            pass\n",
        (f"{W}test_emulator_install_rejects_a_shell_url_that_is_not_served",),
        "the service-worker install no longer rejects an unserved shell URL",
    ),
    # ------------------------------------------------------------------ #
    # Real pixel bytes (M67…M70)
    # ------------------------------------------------------------------ #
    Mutant(
        "M67",
        BYTES,
        "        + np.float32(0.7152) * arr[..., 1]\n",
        "        + np.float32(0.07152) * arr[..., 1]  # MUTANT: Rec. 709 weights broken\n",
        (f"{B}test_luminance_follows_rec709",),
        "luminance no longer follows the Rec. 709 primaries",
    ),
    Mutant(
        "M68",
        BYTES,
        "    if denom <= 1e-12:\n        return 1.0\n",
        "    if denom <= 1e-12:\n        return 0.0  # MUTANT: a degenerate correlation reads as 'unrelated'\n",
        (f"{B}test_pearson_and_identity_proxies",),
        "a constant image is reported as uncorrelated with itself",
    ),
    Mutant(
        "M69",
        BYTES,
        "    p = a + b - c\n",
        "    p = a + b + c  # MUTANT: the Paeth predictor is wrong\n",
        (f"{B}test_paeth_predictor_selects_the_right_neighbour",),
        "the Paeth predictor no longer follows the PNG specification",
    ),
    Mutant(
        "M70",
        BYTES,
        '        raise PngError("image contains NaN/Inf")\n',
        "        pass  # MUTANT: NaN/Inf pixels are quantised silently\n",
        (f"{B}test_to_float01_and_to_uint8_are_inverse_and_fail_closed",),
        "non-finite pixels no longer fail closed in to_uint8",
    ),
)


# --------------------------------------------------------------------------- #
# AST-level validation
# --------------------------------------------------------------------------- #


def _sha256(path: Path) -> bytes:
    return hashlib.sha256(path.read_bytes()).digest()


def _ast_delta(original: str, mutated: str) -> tuple[str, str]:
    """Node classes of the first top-level statement whose AST changed."""
    before = ast.parse(original).body
    after = ast.parse(mutated).body
    if len(before) != len(after):
        return "Module", f"statements {len(before)}->{len(after)}"
    for left, right in zip(before, after, strict=True):
        if ast.dump(left) != ast.dump(right):
            return type(left).__name__, _first_changed_node(left, right)
    return "Module", "Module"


def _first_changed_node(left: ast.AST, right: ast.AST) -> str:
    if type(left) is not type(right):
        return f"{type(left).__name__}->{type(right).__name__}"
    for a, b in zip(ast.iter_child_nodes(left), ast.iter_child_nodes(right), strict=False):
        if ast.dump(a) != ast.dump(b):
            return _first_changed_node(a, b)
    return type(left).__name__


def validate(mutant: Mutant) -> str | None:
    """Return a precise problem, or ``None`` when the mutant is well-formed."""
    text = mutant.module.read_text(encoding="utf-8")
    count = text.count(mutant.anchor)
    if count != 1:
        return f"anchor appears {count}x in {mutant.module.name} (must be exactly 1)"
    mutated = text.replace(mutant.anchor, mutant.replacement)
    try:
        ast.parse(mutated)
    except SyntaxError as exc:
        return f"INVALID_SYNTAX: mutated module does not parse ({exc.msg})"
    if mutant.anchor.strip() == mutant.replacement.strip():
        return "replacement is identical to the anchor"
    return None


# --------------------------------------------------------------------------- #
# Bytecode purge (layer 3) + test runner
# --------------------------------------------------------------------------- #


def _purge_bytecode(module: Path) -> None:
    """Delete every cached ``.pyc`` that could shadow the mutated source."""
    try:
        Path(importlib.util.cache_from_source(str(module))).unlink(missing_ok=True)
    except (NotImplementedError, OSError, ValueError):
        pass
    stem = module.name.split(".")[0]
    for cache in REPO.rglob("__pycache__"):
        if not cache.is_dir():
            continue
        for artifact in cache.glob(f"{stem}.*.pyc"):
            artifact.unlink(missing_ok=True)


def _test_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # purge layer 2b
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


def _tail(completed: subprocess.CompletedProcess[str] | None, limit: int = 1500) -> str:
    if completed is None:
        return "(pytest timed out)"
    output = ((completed.stdout or "") + (completed.stderr or "")).strip()
    return output[-limit:] if output else "(pytest produced no output)"


def _annotate(level: str, title: str, message: str) -> None:
    """GitHub Actions annotation, so a failure is readable from the check-run
    annotations even where the raw job log is not reachable."""
    if "GITHUB_ACTIONS" not in os.environ:
        return
    text = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")[:3500]
    print(f"::{level} title={title}::{text}", flush=True)


@dataclass(frozen=True)
class Judgement:
    """One evaluation of ``tests``: the final verdict and its full provenance."""

    verdict: str
    first_verdict: str
    retried: bool
    tail: str

    @property
    def provenance(self) -> str:
        if not self.retried:
            return "first attempt"
        return f"retry after infra verdict {self.first_verdict}"


def _judge(tests: Sequence[str], *, accept: str) -> Judgement:
    """Run ``tests`` once; retry exactly once, and only after an infra verdict.

    ``accept`` is the verdict that ends the evaluation at once (``SURVIVED``
    for an unmutated tree, ``VALID_KILL`` for a mutant).  A semantic reading is
    final and is never retried into a different verdict; only
    :data:`_INFRA_VERDICTS` earn one retry, after which the second reading is
    the result whatever it is.  Both readings are kept in the Judgement so the
    report can state the first attempt, the retry reason and the final result
    separately.
    """
    completed = _run(tests)
    first = _verdict(completed)
    if first == accept or first not in _INFRA_VERDICTS:
        return Judgement(first, first, False, _tail(completed))
    retry = _run(tests)
    return Judgement(_verdict(retry), first, True, _tail(retry))


def _import_root_problem() -> str | None:
    """Prove a pytest subprocess in :func:`_test_env` imports THIS tree.

    Returns ``None`` when ``nexus_ai_agent`` resolves under ``REPO/src`` (the
    isolated worktree when the campaign runs from one), otherwise a one-line
    description of where it resolved instead.  A campaign that mutated one tree
    while importing another would score every mutant SURVIVED; this fails
    closed before the first mutant is written.
    """
    probe = "import nexus_ai_agent, sys; sys.stdout.write(nexus_ai_agent.__file__ or '')"
    expected = str(REPO / "src")
    try:
        completed = subprocess.run(
            [sys.executable, "-B", "-c", probe],
            cwd=REPO,
            capture_output=True,
            text=True,
            env=_test_env(),
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "the import probe timed out"
    if completed.returncode != 0:
        return f"the import probe exited {completed.returncode}: {_tail(completed, 300)}"
    resolved = (completed.stdout or "").strip()
    if not resolved.startswith(expected + os.sep):
        return f"nexus_ai_agent resolved to {resolved or '<none>'}, not under {expected}"
    return None


def run(
    mutants: Sequence[Mutant], *, verbose: bool = True
) -> tuple[int, list[str], dict[str, int]]:
    """Mutate, judge and restore every mutant.

    Returns ``(killed, failures, stats)``.  ``stats`` keeps the retry
    classification apart from the verdicts: ``first_attempt_kills`` versus
    ``infra_retry_kills`` and the total number of infra retries spent.
    """
    failures: list[str] = []
    stats = {"first_attempt_kills": 0, "infra_retry_kills": 0, "infra_retries": 0}

    def note_retries(*judgements: Judgement) -> None:
        stats["infra_retries"] += sum(1 for j in judgements if j.retried)

    def fail(mutant_id: str, message: str, detail: str = "") -> None:
        failures.append(f"{mutant_id}: {message}")
        if verbose:
            print(f"  {message}")
        _annotate("error", f"wave7 {mutant_id}", f"{message}\n{detail}".strip())

    killed = 0
    for mutant in mutants:
        problem = validate(mutant)
        if problem is not None:
            if verbose:
                print(f"\n=== {mutant.mutant_id}  INVALID: {problem}")
            fail(mutant.mutant_id, problem)
            continue
        original = mutant.module.read_bytes()
        digest = hashlib.sha256(original).hexdigest()
        text = original.decode("utf-8")
        mutated_text = text.replace(mutant.anchor, mutant.replacement)
        statement, node = _ast_delta(text, mutated_text)
        if verbose:
            print(f"\n=== {mutant.mutant_id}  {mutant.property_broken}")
            print(f"  ast: {mutant.module.name} {statement} / {node}")

        baseline = _judge(mutant.tests, accept="SURVIVED")  # exit 0 on unmutated code
        note_retries(baseline)
        if baseline.verdict != "SURVIVED":
            fail(
                mutant.mutant_id,
                f"baseline not GREEN ({baseline.verdict}; {baseline.provenance}) — "
                "mutant is not meaningful",
                baseline.tail,
            )
            continue
        if verbose:
            print(f"  baseline: GREEN [{baseline.provenance}]")

        _purge_bytecode(mutant.module)
        mutant.module.write_text(mutated_text, encoding="utf-8")
        applied = mutant.module.read_text(encoding="utf-8") == mutated_text  # applied as intended
        try:
            judgement = _judge(mutant.tests, accept="VALID_KILL")
        finally:
            mutant.module.write_bytes(original)
            _purge_bytecode(mutant.module)
        note_retries(judgement)
        restored_sha = _sha256(mutant.module)
        if restored_sha != hashlib.sha256(original).digest():  # restoration guard
            fail(mutant.mutant_id, "source NOT restored byte-identically")
            continue
        if not applied:
            fail(mutant.mutant_id, "mutation NOT applied to the intended source file")
            continue
        if judgement.verdict != "VALID_KILL":
            fail(
                mutant.mutant_id,
                f"{judgement.verdict} — property NOT caught "
                f"(first attempt: {judgement.first_verdict}; {judgement.provenance})",
                judgement.tail,
            )
            continue

        restored = _judge(mutant.tests, accept="SURVIVED")
        note_retries(restored)
        if restored.verdict != "SURVIVED":
            fail(
                mutant.mutant_id,
                f"restored tree not GREEN ({restored.verdict}; {restored.provenance})",
                restored.tail,
            )
            continue
        killed += 1
        if judgement.retried:
            stats["infra_retry_kills"] += 1
        else:
            stats["first_attempt_kills"] += 1
        if verbose:
            print(
                f"  mutant: VALID_KILL [{judgement.provenance}]; "
                f"restored: GREEN [{restored.provenance}]; sha {digest[:12]}"
            )
    return killed, failures, stats


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", action="append", default=[], help="run only these ids (M07)")
    parser.add_argument("--list", action="store_true", help="list the mutants and exit")
    parser.add_argument("--check", action="store_true", help="validate anchors/AST only")
    options = parser.parse_args(argv)

    if len(MUTANTS) != 70:
        raise SystemExit(f"the campaign must declare exactly 70 mutants, found {len(MUTANTS)}")
    ids = [mutant.mutant_id for mutant in MUTANTS]
    if len(set(ids)) != len(ids):
        raise SystemExit("mutant ids must be unique")
    if [int(m[1:]) for m in ids] != list(range(1, 71)):
        raise SystemExit("mutant ids must be M01…M70 without gaps")

    if options.list:
        for mutant in MUTANTS:
            print(f"{mutant.mutant_id}  {mutant.module.name:36s}  {mutant.property_broken}")
        return 0

    if options.check:
        problems = [f"{m.mutant_id}: {p}" for m in MUTANTS if (p := validate(m)) is not None]
        for problem in problems:
            print(f"  FAIL: {problem}")
        print(f"\n=== anchors: {len(MUTANTS) - len(problems)}/{len(MUTANTS)} valid")
        return 1 if problems else 0

    selected = MUTANTS
    if options.only:
        wanted = {value.strip().upper() for value in options.only}
        selected = tuple(mutant for mutant in MUTANTS if mutant.mutant_id in wanted)
        if not selected:
            raise SystemExit(f"no mutant matched {sorted(wanted)}")

    root_problem = _import_root_problem()
    if root_problem is not None:
        raise SystemExit(f"FAIL CLOSED — {root_problem}")
    print(f"import root: {REPO / 'src'} (verified by a subprocess probe)", flush=True)

    killed, failures, stats = run(selected)
    print(
        f"\n=== summary: {killed}/{len(selected)} VALID_KILL "
        f"(first attempt {stats['first_attempt_kills']}, "
        f"after infra retry {stats['infra_retry_kills']}; "
        f"infra retries spent {stats['infra_retries']})",
        flush=True,
    )
    _annotate(
        "notice" if not failures else "error",
        "wave7 campaign summary",
        f"{killed}/{len(selected)} VALID_KILL (first attempt "
        f"{stats['first_attempt_kills']}, after infra retry {stats['infra_retry_kills']}; "
        f"infra retries spent {stats['infra_retries']}); failures: {len(failures)}",
    )
    if failures:
        for failure in failures:
            print(f"  FAIL: {failure}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
