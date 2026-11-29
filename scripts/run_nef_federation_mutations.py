#!/usr/bin/env python3
"""Replay the NEF federation mutation campaign (60 mutants) as a fail-closed gate.

Every mutant is a single exact-text, behaviour-changing weakening of one law in
``src/nexus_ai_agent/creative/federation/`` and names the one test that must go
red because of it.  The shared runner (``scripts/security_mutation_support.py``)
applies the edit, invalidates the cached bytecode, runs only the oracle test,
restores every file byte-for-byte, and re-verifies the baseline green — so a
survivor, an inapplicable edit or a dirty restore all fail the campaign.

Ten mutants per module:

=====================  ====================================================
``contracts.py``       exact rational time, Gramian conditioning, JCS domain
                       separation, PSD proofs, the VERIFIED_ARTIFACT lock,
                       deterministic execution keys
``registry_and_portfolio``  hard-feasibility pruning (egress/GPU/RAM/VRAM/
                       latency/kernel), GUM lower-confidence objective,
                       deterministic tie-break, ABI/duplicate registration
``dag_compiler.py``    Kahn determinism, cycle detection, timebase edge law,
                       wavefront budgets, level/fencing derivation
``adapters.py``        the 180°/30° laws, Beer–Lambert, CoC, Procrustes,
                       bone-length drift, BS.1770 gating, true-peak ceiling,
                       phase guard, PSNR dimensions
``master_verifier.py`` size/digest integrity, container proof, rational
                       duration + sample lock, loudness tolerance, verdict
                       precedence, sealing gate
``golden_pipelines.py``  approval HMAC binding, fencing epoch monotonicity,
                       cancellation, WAL durability, telemetry accounting
=====================  ====================================================

Run locally::

    python scripts/run_nef_federation_mutations.py [--report REPORT.json]
"""

# ruff: noqa: E501 - the MUTATIONS table holds verbatim source snippets; they must
# stay byte-identical to the shipped source or the campaign cannot apply them.
from __future__ import annotations

import argparse

from security_mutation_support import Mutation, SourceEdit, run_mutation_suite

ADAPTERS = "src/nexus_ai_agent/creative/federation/adapters.py"
CONTRACTS = "src/nexus_ai_agent/creative/federation/contracts.py"
DAG = "src/nexus_ai_agent/creative/federation/dag_compiler.py"
GOLDEN = "src/nexus_ai_agent/creative/federation/golden_pipelines.py"
REGISTRY = "src/nexus_ai_agent/creative/federation/registry_and_portfolio.py"
VERIFIER = "src/nexus_ai_agent/creative/federation/master_verifier.py"

UNIT = "tests/unit/creative/federation"
E2E = "tests/integration/test_nef_golden_pipelines_e2e.py"

CONTRACTS_TESTS = f"{UNIT}/test_contracts_and_portfolio.py"
ADAPTER_TESTS = f"{UNIT}/test_dag_compiler_and_adapters.py"
VERIFIER_TESTS = f"{UNIT}/test_master_verifier_and_ledger.py"

BASELINE_TESTS = (UNIT, E2E)

EXPECTED_IDS = tuple(f"M{index:02d}" for index in range(1, 61))


def _probe(
    mutation_id: str,
    name: str,
    path: str,
    old: str,
    new: str,
    test: str,
    rationale: str,
) -> Mutation:
    node = test.split("::")[-1]
    return Mutation(
        name=name,
        edits=(SourceEdit(path, old, new),),
        tests=(test,),
        expected_failures=(node,),
        rationale=rationale,
        mutation_id=mutation_id,
    )


MUTATIONS = (
    # ------------------------------------------------------------------ #
    # M01..M10 — contracts.py
    # ------------------------------------------------------------------ #
    _probe(
        "M01",
        "ntsc_frame_rate_ratio_inverted",
        CONTRACTS,
        "        return Fraction(self.frame_rate_num, self.frame_rate_den)",
        "        return Fraction(self.frame_rate_den, self.frame_rate_num)",
        f"{CONTRACTS_TESTS}::test_ntsc_frame_rate_is_exact_rational",
        "24000/1001 must stay 24000/1001, not its reciprocal.",
    ),
    _probe(
        "M02",
        "sample_rate_allowlist_widened",
        CONTRACTS,
        "        if self.audio_sample_rate_hz not in SUPPORTED_AUDIO_SAMPLE_RATES:",
        "        if False:  # mutation: accept any sample rate",
        f"{CONTRACTS_TESTS}::test_timebase_rejects_unsupported_sample_rates",
        "Only 16k/22.05k/44.1k/48k/96k are exact-lock sample rates.",
    ),
    _probe(
        "M03",
        "vfr_monotonicity_check_removed",
        CONTRACTS,
        "            if previous is not None and exact <= previous:",
        "            if False:  # mutation: accept a non-increasing VFR table",
        f"{CONTRACTS_TESTS}::test_vfr_table_is_validated_and_used",
        "A VFR table must be strictly increasing.",
    ),
    _probe(
        "M04",
        "fractional_sample_drift_accepted",
        CONTRACTS,
        "        if count.denominator != 1:",
        "        if False:  # mutation: truncate fractional samples",
        f"{CONTRACTS_TESTS}::test_audio_sample_lock_refuses_fractional_drift",
        "N = f_s * T must be a whole number of samples.",
    ),
    _probe(
        "M05",
        "gramian_singular_floor_removed",
        CONTRACTS,
        "        if smallest <= SINGULAR_EIGENVALUE_FLOOR:",
        "        if False:  # mutation: accept a singular Gramian",
        f"{CONTRACTS_TESTS}::test_transform_witness_rejects_singular_and_ill_conditioned",
        "A singular transform has an undefined condition number.",
    ),
    _probe(
        "M06",
        "tone_map_crossing_allowed",
        CONTRACTS,
        "        if (\n            self.primaries is other.primaries",
        "        if False and (\n            self.primaries is other.primaries",
        f"{CONTRACTS_TESTS}::test_colorimetric_compatibility_matrix",
        "Identical profiles must stay compatible without a tone map.",
    ),
    _probe(
        "M07",
        "psd_cauchy_schwarz_check_removed",
        CONTRACTS,
        '                raise ValueError(f"covariance violates Cauchy-Schwarz at ({i},{j})")',
        "                pass  # mutation: skip the Cauchy-Schwarz proof",
        f"{CONTRACTS_TESTS}::test_psd_validation_covers_the_three_by_three_path",
        "|C_ij|^2 <= C_ii C_jj is the first PSD filter.",
    ),
    _probe(
        "M08",
        "execution_key_domain_prefix_dropped",
        CONTRACTS,
        "    return _SHA256_PREFIX + sha256_hex(NEF_DOMAIN_PREFIX + jcs_bytes(payload))",
        "    return _SHA256_PREFIX + sha256_hex(jcs_bytes(payload))",
        f"{CONTRACTS_TESTS}::test_execution_key_is_deterministic_and_domain_separated",
        "The NEF\\x00 domain prefix keeps keys out of other digest spaces.",
    ),
    _probe(
        "M09",
        "verified_artifact_construction_lock_removed",
        CONTRACTS,
        "        if self.output_class is EngineOutputClass.VERIFIED_ARTIFACT:",
        "        if False:  # mutation: let an engine claim VERIFIED_ARTIFACT",
        f"{CONTRACTS_TESTS}::test_execution_result_forbids_verified_artifacts",
        "Only the master verifier may construct VERIFIED_ARTIFACT.",
    ),
    _probe(
        "M10",
        "constant_time_digest_comparison_replaced",
        CONTRACTS,
        '    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))',
        "    return True  # mutation: accept every digest pair",
        f"{CONTRACTS_TESTS}::test_digest_helpers",
        "Digest comparisons must be constant time.",
    ),
    # ------------------------------------------------------------------ #
    # M11..M20 — registry_and_portfolio.py
    # ------------------------------------------------------------------ #
    _probe(
        "M11",
        "egress_pruning_removed",
        REGISTRY,
        "    if profile.requires_network_egress and not hardware.allow_network_egress:",
        "    if False:  # mutation: ignore the egress policy",
        f"{CONTRACTS_TESTS}::test_portfolio_prunes_every_hard_infeasibility_with_its_reason",
        "An engine that needs egress cannot run on a sealed host.",
    ),
    _probe(
        "M12",
        "gpu_pruning_removed",
        REGISTRY,
        "    if profile.requires_gpu and not hardware.gpu_available:",
        "    if False:  # mutation: ignore the GPU requirement",
        f"{CONTRACTS_TESTS}::test_portfolio_prunes_every_hard_infeasibility_with_its_reason",
        "A GPU-only engine cannot be routed to a CPU-only host.",
    ),
    _probe(
        "M13",
        "ram_envelope_pruning_removed",
        REGISTRY,
        "    if profile.ram_mb > hardware.max_ram_mb:",
        "    if False:  # mutation: ignore the RAM envelope",
        f"{CONTRACTS_TESTS}::test_portfolio_prunes_every_hard_infeasibility_with_its_reason",
        "A 8 GB engine cannot be routed to a 4 GB envelope.",
    ),
    _probe(
        "M14",
        "vram_envelope_pruning_removed",
        REGISTRY,
        "    if profile.vram_mb > hardware.max_vram_mb:",
        "    if False:  # mutation: ignore the VRAM envelope",
        f"{CONTRACTS_TESTS}::test_portfolio_prunes_every_hard_infeasibility_with_its_reason",
        "VRAM is a hard bound, not a preference.",
    ),
    _probe(
        "M15",
        "deadline_pruning_removed",
        REGISTRY,
        "    if profile.estimated_latency_ms > hardware.deadline_ms:",
        "    if False:  # mutation: ignore the deadline",
        f"{CONTRACTS_TESTS}::test_portfolio_prunes_every_hard_infeasibility_with_its_reason",
        "An engine slower than the deadline is infeasible.",
    ),
    _probe(
        "M16",
        "kernel_requirement_pruning_removed",
        REGISTRY,
        """    missing = tuple(kernel for kernel in manifest.required_kernels if kernel not in kernels)
    if missing:
        return "missing_required_kernel:" + ",".join(missing)""",
        """    missing = ()  # mutation: skip the injected-kernel proof
    if missing:
        return "missing_required_kernel:" + ",".join(missing)""",
        f"{CONTRACTS_TESTS}::test_portfolio_prunes_every_hard_infeasibility_with_its_reason",
        "A pack without its neural kernel must not be routed.",
    ),
    _probe(
        "M17",
        "gum_lower_confidence_bound_ignored",
        REGISTRY,
        """        lower_confidence_quality = max(
            0.0, profile.quality_mean - confidence_z * profile.quality_std
        )""",
        """        lower_confidence_quality = profile.quality_mean  # mutation: ignore u_c(Q)""",
        f"{CONTRACTS_TESTS}::test_portfolio_prefers_the_lower_confidence_quality_winner",
        "Routing must use the GUM lower confidence bound, not the point estimate.",
    ),
    _probe(
        "M18",
        "deterministic_tie_break_removed",
        REGISTRY,
        "    ranked.sort(key=lambda item: (item[0], item[1]))",
        "    ranked.sort(key=lambda item: item[0])  # mutation: unstable tie-break",
        f"{CONTRACTS_TESTS}::test_portfolio_breaks_ties_lexicographically_and_accepts_explicit_references",
        "Equal objectives must resolve by lexicographic engine_id.",
    ),
    _probe(
        "M19",
        "abi_change_guard_removed",
        REGISTRY,
        "            if previous.abi_version != manifest.abi_version:",
        "            if False:  # mutation: allow an in-place ABI change",
        f"{CONTRACTS_TESTS}::test_registry_registration_rules_and_upgrade_path",
        "An engine cannot change its ABI in place.",
    ),
    _probe(
        "M20",
        "preflight_abi_check_removed",
        REGISTRY,
        "        if manifest.abi_version != abi_version:",
        "        if False:  # mutation: ignore ABI compatibility",
        f"{CONTRACTS_TESTS}::test_preflight_reports_every_blocking_reason",
        "Preflight must refuse a foreign ABI.",
    ),
    # ------------------------------------------------------------------ #
    # M21..M30 — dag_compiler.py
    # ------------------------------------------------------------------ #
    _probe(
        "M21",
        "kahn_min_queue_replaced_by_stack",
        DAG,
        "        current = heapq.heappop(ready)",
        "        current = ready.pop()  # mutation: LIFO instead of the min-queue",
        f"{ADAPTER_TESTS}::test_kahn_orders_lexicographically_and_deterministically",
        "The ready queue must be a lexicographic min-queue.",
    ),
    _probe(
        "M22",
        "cycle_detection_removed",
        DAG,
        "    if len(order) != len(nodes):",
        "    if False:  # mutation: return a partial order for a cyclic plan",
        f"{ADAPTER_TESTS}::test_kahn_rejects_unknown_dependency_and_cycles",
        "A cyclic plan must raise, never compile partially.",
    ),
    _probe(
        "M23",
        "unknown_dependency_check_removed",
        DAG,
        "            if dependency not in by_id:",
        "            if False:  # mutation: accept dangling dependencies",
        f"{ADAPTER_TESTS}::test_kahn_rejects_unknown_dependency_and_cycles",
        "A dangling dependency is a plan error.",
    ),
    _probe(
        "M24",
        "frame_rate_edge_law_removed",
        DAG,
        "        if upstream.timebase.frame_rate != downstream.timebase.frame_rate:",
        "        if False:  # mutation: allow silent frame-rate drift",
        f"{ADAPTER_TESTS}::test_compile_rejects_incompatible_timebases_and_colours",
        "Bridging frame rates needs an explicit converter node.",
    ),
    _probe(
        "M25",
        "audio_sample_rate_edge_law_removed",
        DAG,
        "        if upstream.timebase.audio_sample_rate_hz != downstream.timebase.audio_sample_rate_hz:",
        "        if False:  # mutation: allow silent sample-rate drift",
        f"{ADAPTER_TESTS}::test_compile_rejects_incompatible_timebases_and_colours",
        "Bridging sample rates needs an explicit converter node.",
    ),
    _probe(
        "M26",
        "wavefront_ram_budget_check_removed",
        DAG,
        "        if ram_mb > ram_budget:",
        "        if False:  # mutation: ignore the wavefront RAM budget",
        f"{ADAPTER_TESTS}::test_wavefront_memory_is_partitioned_or_refused",
        "One node must fit the wavefront budget on its own.",
    ),
    _probe(
        "M27",
        "wavefront_partition_overflow_allowed",
        DAG,
        "            neumaier_sum((float(batch_ram), float(ram_mb))) > ram_budget",
        "            False  # mutation: never split a wavefront on RAM",
        f"{ADAPTER_TESTS}::test_wavefront_memory_is_partitioned_or_refused",
        "A wavefront that exceeds RAM must be split into sub-batches.",
    ),
    _probe(
        "M28",
        "level_derivation_flattened",
        DAG,
        "        peak_ram = max(peak_ram, level_ram)",
        "        peak_ram = max(peak_ram, 0)  # mutation: forget the wavefront peak",
        f"{ADAPTER_TESTS}::test_compile_produces_a_deterministic_fenced_dag",
        "Levels drive both wavefronts and fencing epochs.",
    ),
    _probe(
        "M29",
        "fencing_epoch_level_binding_removed",
        DAG,
        "        fencing_epoch = base_fencing_epoch + levels[node_id]",
        "        fencing_epoch = base_fencing_epoch  # mutation: drop the level from the fence",
        f"{ADAPTER_TESTS}::test_compile_produces_a_deterministic_fenced_dag",
        "A node's fencing epoch must rise with its dependency depth.",
    ),
    _probe(
        "M30",
        "blocked_route_fails_open",
        DAG,
        "        if decision.selected_engine_id is None:",
        "        if False:  # mutation: continue with no engine selected",
        f"{ADAPTER_TESTS}::test_compile_fails_closed_when_no_engine_is_feasible",
        "An unroutable node must abort the compile (fail-closed).",
    ),
    # ------------------------------------------------------------------ #
    # M31..M40 — adapters.py
    # ------------------------------------------------------------------ #
    _probe(
        "M31",
        "line_of_action_crossing_allowed",
        ADAPTERS,
        "            if sides[index] != sides[index - 1]:",
        "            if False:  # mutation: allow crossing the 180-degree line",
        f"{ADAPTER_TESTS}::test_aethel_law_violations",
        "Consecutive shots must stay on one side of the action axis.",
    ),
    _probe(
        "M32",
        "camera_separation_law_removed",
        ADAPTERS,
        "            if angle < math.pi / 6.0 - _ANGLE_EPSILON:",
        "            if False:  # mutation: allow jump cuts under 30 degrees",
        f"{ADAPTER_TESTS}::test_aethel_law_violations",
        "Consecutive shots on one subject need >= 30 degrees of separation.",
    ),
    _probe(
        "M33",
        "beer_lambert_exponent_sign_flipped",
        ADAPTERS,
        "    return math.exp(-optical_depth)",
        "    return math.exp(optical_depth)  # mutation: amplify instead of attenuate",
        f"{ADAPTER_TESTS}::test_optics_formulas_are_mathematically_exact",
        "Volumetric transmittance must decay with optical depth.",
    ),
    _probe(
        "M34",
        "henyey_greenstein_exponent_wrong",
        ADAPTERS,
        "        4.0 * math.pi * math.pow(1.0 + anisotropy_g**2 - 2.0 * anisotropy_g * cos_theta, 1.5)",
        "        4.0 * math.pi * math.pow(1.0 + anisotropy_g**2 - 2.0 * anisotropy_g * cos_theta, 1.0)",
        f"{ADAPTER_TESTS}::test_optics_formulas_are_mathematically_exact",
        "The HG phase function carries a 3/2 exponent.",
    ),
    _probe(
        "M35",
        "circle_of_confusion_denominator_dropped",
        ADAPTERS,
        "    blur_fraction = abs(subject_distance_m - focus_distance_m) / subject_distance_m",
        "    blur_fraction = 1.0  # mutation: drop the defocus distance term",
        f"{ADAPTER_TESTS}::test_optics_formulas_are_mathematically_exact",
        "CoC scales with the defocus distance ratio.",
    ),
    _probe(
        "M36",
        "bone_length_drift_tolerance_ignored",
        ADAPTERS,
        "            if deviation > tau_bone:",
        "            if False:  # mutation: accept skeletal drift",
        f"{ADAPTER_TESTS}::test_morpheus_enforces_identity_laws",
        "Bone lengths are invariant under pose.",
    ),
    _probe(
        "M37",
        "procrustes_residual_tolerance_ignored",
        ADAPTERS,
        "        if residual > tau_procrustes:",
        "        if False:  # mutation: accept a failed Procrustes fit",
        f"{ADAPTER_TESTS}::test_morpheus_enforces_identity_laws",
        "A rigid identity lock needs a bounded Procrustes residual.",
    ),
    _probe(
        "M38",
        "ciede2000_tolerance_ignored",
        ADAPTERS,
        "            if delta > tau_continuity:",
        "            if False:  # mutation: accept any inter-shot colour shift",
        f"{ADAPTER_TESTS}::test_chronos_rejects_broken_continuity",
        "Inter-shot colour drift is bounded by tau_continuity.",
    ),
    _probe(
        "M39",
        "bs1770_absolute_gate_threshold_moved",
        ADAPTERS,
        "    return -0.691 + 10.0 * math.log10(mean_square), mean_square",
        "    return -0.691 + 20.0 * math.log10(mean_square), mean_square  # mutation",
        f"{ADAPTER_TESTS}::test_loudness_measurement_primitives",
        "BS.1770-4 gates at -70 LUFS absolute.",
    ),
    _probe(
        "M40",
        "true_peak_ceiling_ignored",
        ADAPTERS,
        "    if true_peak_dbtp > ceiling_dbtp:",
        "    if False:  # mutation: allow inter-sample overs",
        f"{ADAPTER_TESTS}::test_mastering_postconditions_are_expressed_once",
        "The mastered true peak must stay under the ceiling.",
    ),
    # ------------------------------------------------------------------ #
    # M41..M50 — master_verifier.py
    # ------------------------------------------------------------------ #
    _probe(
        "M41",
        "size_mismatch_not_reported",
        VERIFIER,
        "        if len(payload) != result.candidate_size_bytes:",
        "        if False:  # mutation: ignore the declared size",
        f"{VERIFIER_TESTS}::test_tier_one_detects_tampering",
        "Tier 1 must compare the real size to the declared one.",
    ),
    _probe(
        "M42",
        "digest_mismatch_not_reported",
        VERIFIER,
        '            diagnostics.append("sha256_mismatch")',
        '            diagnostics.append("sha256_ok")  # mutation: never flag a digest mismatch',
        f"{VERIFIER_TESTS}::test_tier_one_detects_tampering",
        "Tier 1 must report a SHA-256 mismatch.",
    ),
    _probe(
        "M43",
        "container_proof_skipped",
        VERIFIER,
        "                _validate_container(kind, payload)",
        "                None  # mutation: trust the container without re-parsing",
        f"{VERIFIER_TESTS}::test_tier_one_rejects_unreadable_and_unknown_containers",
        "Tier 1 must re-parse the container independently.",
    ),
    _probe(
        "M44",
        "rational_duration_conservation_skipped",
        VERIFIER,
        "            elif duration != context.expected_duration:",
        "            elif False:  # mutation: accept a drifting duration",
        f"{VERIFIER_TESTS}::test_tier_two_proves_semantic_postconditions",
        "Exact rational duration must be conserved.",
    ),
    _probe(
        "M45",
        "audio_sample_lock_skipped",
        VERIFIER,
        "            elif frame_count != context.expected_audio_samples:",
        "            elif False:  # mutation: accept an off-by-one sample count",
        f"{VERIFIER_TESTS}::test_tier_two_proves_semantic_postconditions",
        "N = f_s * T must hold exactly on the artifact.",
    ),
    _probe(
        "M46",
        "loudness_tolerance_widened",
        VERIFIER,
        "                if abs(measured - context.expected_loudness_lufs) > (",
        "                if False:  # mutation: accept any mastered loudness",
        f"{VERIFIER_TESTS}::test_tier_two_proves_semantic_postconditions",
        "The mastered loudness must sit inside the tolerance band.",
    ),
    _probe(
        "M47",
        "caption_cue_count_ignored",
        VERIFIER,
        "                if cue_count != expected:",
        "                if False:  # mutation: accept any cue count",
        f"{VERIFIER_TESTS}::test_tier_two_checks_caption_cues",
        "The caption track must carry the approved cue count.",
    ),
    _probe(
        "M48",
        "verdict_precedence_blocked_demoted",
        VERIFIER,
        "    if any(state is VerificationEpistemicState.BLOCKED for state in by_name.values()):",
        "    if False:  # mutation: let VIOLATED outrank BLOCKED",
        f"{VERIFIER_TESTS}::test_synthesized_verdict_precedence",
        "BLOCKED dominates every other state.",
    ),
    _probe(
        "M49",
        "sealing_gate_opens_for_non_pass",
        VERIFIER,
        '            raise ValueError("an artifact can only be sealed on a PASS verdict")',
        "            pass  # mutation: seal a non-PASS verdict",
        f"{VERIFIER_TESTS}::test_verified_bundle_rejects_unsealed_states",
        "Only a PASS verdict may be sealed into VERIFIED_ARTIFACT.",
    ),
    _probe(
        "M50",
        "passport_signature_release_key_mismatch",
        VERIFIER,
        """        signature = hmac_sha256_hex(
            key.material,
            canonical_bytes_of(blank_passport.signed_payload()),
        )""",
        """        signature = hmac_sha256_hex(
            key.material,
            canonical_bytes_of(blank_passport.signed_payload()) + b"\\x00",
        )  # mutation: sign a different payload""",
        f"{VERIFIER_TESTS}::test_passport_signature_is_tamper_evident",
        "The release signature must cover the exact canonical payload.",
    ),
    # ------------------------------------------------------------------ #
    # M51..M60 — golden_pipelines.py
    # ------------------------------------------------------------------ #
    _probe(
        "M51",
        "wal_journal_mode_downgraded",
        GOLDEN,
        '    "PRAGMA journal_mode=WAL",',
        '    "PRAGMA journal_mode=DELETE",',
        f"{VERIFIER_TESTS}::test_ledger_durability_and_fencing",
        "The ledger must run in WAL mode.",
    ),
    _probe(
        "M52",
        "wal_synchronous_relaxed",
        GOLDEN,
        '    "PRAGMA synchronous=FULL",',
        '    "PRAGMA synchronous=NORMAL",',
        f"{VERIFIER_TESTS}::test_ledger_durability_and_fencing",
        "Durable commits need synchronous=FULL (2).",
    ),
    _probe(
        "M53",
        "stale_fencing_epoch_accepted",
        GOLDEN,
        "            if fencing_epoch < current:",
        "            if False:  # mutation: accept a stale epoch",
        f"{VERIFIER_TESTS}::test_ledger_durability_and_fencing",
        "A stale fencing epoch must be refused.",
    ),
    _probe(
        "M54",
        "cancelled_job_commit_allowed",
        GOLDEN,
        '                raise FencingViolation(f"job {job_id} is cancelled; attempt refused")',
        "                pass  # mutation: let a cancelled job commit",
        f"{VERIFIER_TESTS}::test_ledger_refuses_late_publish_after_cancel",
        "A cancelled job can never commit again.",
    ),
    _probe(
        "M55",
        "late_publish_epoch_check_removed",
        GOLDEN,
        '            if int(row["fencing_epoch"]) < int(row["current_epoch"]):',
        "            if False:  # mutation: publish an attempt behind the epoch",
        f"{VERIFIER_TESTS}::test_ledger_refuses_late_publish_after_cancel",
        "An attempt older than the live epoch cannot publish.",
    ),
    _probe(
        "M56",
        "cancelled_attempt_commit_allowed",
        GOLDEN,
        '                raise FencingViolation(f"attempt {attempt_id} arrived after cancellation")',
        "                pass  # mutation: commit a cancelled attempt",
        f"{VERIFIER_TESTS}::test_ledger_cancelled_attempt_cannot_commit",
        "A cancelled attempt must not commit.",
    ),
    _probe(
        "M57",
        "approval_signature_binding_weakened",
        GOLDEN,
        "    if not verify_approval_token(",
        "    if False and not verify_approval_token(",
        f"{E2E}::test_approval_is_bound_to_the_exact_dag",
        "The master run must verify the approval token against this DAG.",
    ),
    _probe(
        "M58",
        "approval_domain_separation_dropped",
        GOLDEN,
        "    signature = hmac_sha256_hex(key.material, _APPROVAL_DOMAIN + jcs_bytes(payload))",
        "    signature = hmac_sha256_hex(key.material, jcs_bytes(payload))  # mutation",
        f"{E2E}::test_approval_token_verification_is_pure",
        "Approval tokens are domain-separated from every other MAC.",
    ),
    _probe(
        "M59",
        "telemetry_failure_code_dropped",
        GOLDEN,
        "        failure_code=result.diagnostics[0] if result.diagnostics else result.status.value,",
        '        failure_code="",  # mutation: lose the failure code',
        f"{UNIT}/test_edge_cases.py::test_node_failure_is_durable_and_fail_closed",
        "A failed node must record why it failed.",
    ),
    _probe(
        "M60",
        "job_status_never_completes",
        GOLDEN,
        "    def complete_job(self, job_id: str) -> None:",
        "    def complete_job(self, job_id: str) -> None:\n        return  # mutation: never mark COMPLETED",
        f"{E2E}::test_golden_media_pipeline_v1_is_durable_and_verifiable",
        "A sealed pipeline must finish its job durably.",
    ),
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", default=None, help="write a JSON summary here")
    args = parser.parse_args()
    ids = tuple(mutation.mutation_id for mutation in MUTATIONS)
    if ids != EXPECTED_IDS:
        print(f"mutation ids drift from the pinned campaign: {ids}")
        return 5
    exit_code = run_mutation_suite("nef-federation", BASELINE_TESTS, MUTATIONS)
    if args.report:
        import json
        import subprocess

        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False
        ).stdout.strip()
        report = {
            "campaign": "nef-federation",
            "git_commit": sha,
            "expected_ids": list(EXPECTED_IDS),
            "mutants": [
                {
                    "id": mutation.mutation_id,
                    "name": mutation.name,
                    "module": mutation.edits[0].path,
                }
                for mutation in MUTATIONS
            ],
            "exit_code": exit_code,
        }
        pathlib_path = __import__("pathlib").Path(args.report)
        pathlib_path.parent.mkdir(parents=True, exist_ok=True)
        pathlib_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
