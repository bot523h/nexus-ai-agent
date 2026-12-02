# Stage 5 closure evidence — final surgical pass (2026-11-30)

This page is the evidence record for the ten audit items that remained open
after the Stage 5 build (v3.13.0, PR #378).  Each item is a *refusal* the
shipping code did not previously make; the table names the guard, the test that
holds it, and the failure mode it removes.

## The ten items

| Item | Guard now shipped | Named test | Failure mode removed |
| --- | --- | --- | --- |
| P0-1 role authority | `_resolve_authoritative_role` binds the caller to server-side policy; an unsigned header may only restate it | `TestServerBoundRoleAuthority` | a `studio_viewer` token can seal as `studio_admin` by sending a header |
| P0-2 project allowlist | `_enforce_project_scope` fails closed (503) when no allowlist is configured and 403 for an unlisted project, before any file is written | `TestFailClosedProjectAllowlist` | an unconfigured deployment exposes every project id |
| P1-3 media digest | the decoded bytes are re-hashed and compared with the digest the clip declares; the verified digest reaches `RenderVerification` and the receipt | `TestMediaSourceFence`, `test_the_verified_media_digest_reaches_the_receipt` | a passport attests to bytes nobody read |
| P1-4 asset roots | `source_path` is resolved and contained in `NEXUS_WORKBENCH_ASSET_ROOTS` (default: the ledger's directory) | `TestMediaSourceFence`, `TestReservationLeaseAndFencing` | `source_path` is an arbitrary local-file read primitive |
| P1-5 lease + fencing | reservations carry `lease_expires_at_ns` and a monotonic `attempt_fencing_token`; a live lease is 409, an expired one is taken over by compare-and-swap, and a superseded worker cannot publish | `test_an_expired_lease_is_taken_over_with_a_new_fencing_token`, `test_a_superseded_worker_cannot_publish` | a crashed worker holds its idempotency key forever; a stalled one overwrites the retry |
| P1-6 key entropy | signing keys need 32+ bytes with 16+ distinct byte values; 64-char hex keys are decoded, not hashed | `TestSigningKeyResolution` | a passphrase or a repeated byte seals a passport |
| P1-7 non-finite parameters | SCM variances, coefficients, evidence, intervention and adjustment values must be finite | `TestNonFiniteModelParameters` | NaN variance makes every PNS bound NaN while the verdict says "estimated" |
| P1-8 SCM/DAG drift | construction requires the SCM parent sets to equal the DAG edges | `TestScmDagConsistency` | identification passes on a graph the arithmetic ignores |
| P1-9 adjustment values | values may only condition on nodes in the certified adjustment set, never on the treatment or outcome | `TestAdjustmentValues` | a caller moves the posterior (and the PNS bounds) to whatever it asks for |
| P1-10 predictable lambda | `EProcess.update` takes no betting fraction: lambda is derived from the past, before the sample is folded in | `TestEProcess`, `test_a_derived_fraction_is_the_only_way_in` | a fraction that saw X_t voids Ville's Type-I guarantee |

## Gates

| Gate | Command | Result |
| --- | --- | --- |
| Focused suites | `pytest tests/unit/memory tests/unit/creative/studio_workbench tests/unit/test_studio_workbench_api.py tests/integration/test_studio_workbench_vertical_slice_e2e.py` | 453 passed |
| Coverage floor (16 modules, line+branch) | the `Stage 5 workbench + memory coverage floor` CI step | 100.00% total, every module 100% |
| Mutation campaign | `python scripts/run_stage5_workbench_memory_mutations.py` | 75/75 `VALID_KILL` |
| Benchmark | `python scripts/benchmark_stage5_workbench_memory.py` | N=3, bound to `ca0d717` on a clean worktree |

The coverage floor measures sixteen modules: the seven under
`creative/studio_workbench/`, the eight Stage 5 `memory/` modules (including
`memory/__init__.py`, which only a package-level measurement reaches), and
`api/studio_workbench_api.py`.  `constraints/coverage-stage5.rc` omits the three
pre-Stage-5 `memory/` modules by path — the floor is 99%, not a number lowered
until it measures nothing.

## The 75 mutation anchors, by line

Every probe is cited by `file:line` so a reviewer can jump to the guard being
attacked.  `scripts/run_stage5_workbench_memory_mutations.py --anchors` prints
this table from the current tree, and
`tests/unit/test_stage5_mutation_harness_anchors.py::test_every_anchor_reports_the_line_it_starts_on`
fails if any anchor text no longer sits on the line it claims.

| # | id | anchor | probe |
| ---: | --- | --- | --- |
| 1 | `W01` | `timeline_calculus.py:97` | `W01_seconds_multiplies_instead_of_divides` |
| 2 | `W04` | `timeline_calculus.py:112` | `W04_half_threshold_is_inclusive` |
| 3 | `W05` | `timeline_calculus.py:188` | `W05_overlap_includes_adjacency` |
| 4 | `W06` | `timeline_calculus.py:177` | `W06_zero_duration_span_allowed` |
| 5 | `W07` | `timeline_calculus.py:196` | `W07_adjacent_spans_intersect` |
| 6 | `W08` | `timeline_calculus.py:232` | `W08_linear_crossfade_inverted` |
| 7 | `W09` | `timeline_calculus.py:234` | `W09_equal_power_uses_cos_for_both_gains` |
| 8 | `W10` | `timeline_calculus.py:299` | `W10_clip_digest_not_validated` |
| 9 | `W11` | `timeline_calculus.py:340` | `W11_timeline_sort_ignores_time` |
| 10 | `W12` | `timeline_calculus.py:385` | `W12_ripple_insert_skips_same_start` |
| 11 | `W13` | `timeline_calculus.py:426` | `W13_ripple_delete_keeps_boundary_clip` |
| 12 | `W14` | `timeline_calculus.py:445` | `W14_roll_edit_breaks_duration_conservation` |
| 13 | `W15` | `timeline_calculus.py:480` | `W15_slip_edit_ignores_media_bound` |
| 14 | `W16` | `timeline_calculus.py:600` | `W16_jl_violation_not_recorded` |
| 15 | `W17` | `media_viewer_geometry.py:43` | `W17_bt709_red_coefficient_swapped` |
| 16 | `W18` | `media_viewer_geometry.py:44` | `W18_bt2020_green_coefficient_wrong` |
| 17 | `W20` | `media_viewer_geometry.py:367` | `W20_condition_number_guard_inverted` |
| 18 | `W21` | `media_viewer_geometry.py:464` | `W21_horizon_guard_disabled` |
| 19 | `W22` | `media_viewer_geometry.py:433` | `W22_letterbox_uses_max_scale` |
| 20 | `W23` | `media_viewer_geometry.py:237` | `W23_negative_vectorscope_angle_not_wrapped` |
| 21 | `W24` | `media_viewer_geometry.py:241` | `W24_saturation_excursion_threshold_relaxed` |
| 22 | `W25` | `media_viewer_geometry.py:315` | `W25_black_pixels_count_as_chromatic` |
| 23 | `W26` | `media_viewer_geometry.py:323` | `W26_gamut_inclusion_inverted` |
| 24 | `W27` | `revision_comparator.py:303` | `W27_psnr_uses_20_log10` |
| 25 | `W29` | `revision_comparator.py:92` | `W29_myers_greedy_choice_flipped` |
| 26 | `W30` | `revision_comparator.py:125` | `W30_myers_backtrack_step_flipped` |
| 27 | `W31` | `revision_comparator.py:182` | `W31_timing_change_reported_as_unchanged` |
| 28 | `W32` | `revision_comparator.py:337` | `W32_lufs_silence_guard_removed` |
| 29 | `W33` | `revision_comparator.py:356` | `W33_spectral_centroid_ignores_bin_frequencies` |
| 30 | `W02` | `workbench_orchestrator.py:2200` | `W02_passport_signature_not_verified` |
| 31 | `W03` | `workbench_orchestrator.py:2056` | `W03_quality_gate_always_passes` |
| 32 | `W19` | `workbench_orchestrator.py:1916` | `W19_cas_entry_not_reverified` |
| 33 | `W28` | `workbench_orchestrator.py:530` | `W28_merkle_node_prefix_collapsed` |
| 34 | `W34` | `workbench_orchestrator.py:2472` | `W34_idempotency_hash_comparison_inverted` |
| 35 | `W35` | `workbench_orchestrator.py:2542` | `W35_decision_always_accepts` |
| 36 | `W36` | `workbench_orchestrator.py:2668` | `W36_revision_pin_forgets_its_parent` |
| 37 | `W37` | `workbench_orchestrator.py:2660` | `W37_actor_authority_gate_disabled` |
| 38 | `W38` | `storyboard_delivery_bridge.py:126` | `W38_storyboard_cursor_does_not_advance` |
| 39 | `W39` | `storyboard_delivery_bridge.py:108` | `W39_storyboard_accepts_boolean_duration` |
| 40 | `W40` | `workbench_orchestrator.py:371` | `W40_clip_fingerprint_forgets_timeline_position` |
| 41 | `M01` | `causal_graph.py:138` | `M01_collider_moralisation_disabled` |
| 42 | `M02` | `causal_graph.py:128` | `M02_closure_excludes_observed_ancestors` |
| 43 | `M03` | `causal_graph.py:140` | `M03_observed_nodes_not_removed` |
| 44 | `M04` | `causal_graph.py:167` | `M04_backdoor_ignores_descendants` |
| 45 | `M05` | `causal_graph.py:164` | `M05_backdoor_allows_treatment_in_adjustment` |
| 46 | `M06` | `causal_graph.py:114` | `M06_surgery_keeps_incoming_edges` |
| 47 | `M07` | `causal_graph.py:108` | `M07_topological_order_not_heap_ordered` |
| 48 | `M08` | `causal_graph.py:97` | `M08_indegree_overshoots` |
| 49 | `M09` | `causal_store.py:99` | `M09_cycle_guard_removed` |
| 50 | `M11` | `causal_store.py:57` | `M11_foreign_keys_disabled` |
| 51 | `M14` | `counterfactual_engine.py:265` | `M14_abduction_skipped` |
| 52 | `M15` | `counterfactual_engine.py:224` | `M15_joseph_residual_sign_flipped` |
| 53 | `M16` | `counterfactual_engine.py:383` | `M16_min_samples_guard_inverted` |
| 54 | `M17` | `counterfactual_engine.py:300` | `M17_unidentifiable_path_accepted` |
| 55 | `M18` | `counterfactual_engine.py:303` | `M18_adjustment_set_not_verified` |
| 56 | `M19` | `counterfactual_engine.py:281` | `M19_surgery_ignored_in_prediction` |
| 57 | `M20` | `lineage_reconciler.py:152` | `M20_orphan_detection_disabled` |
| 58 | `M21` | `lineage_reconciler.py:156` | `M21_clock_skew_inverted` |
| 59 | `M22` | `lineage_reconciler.py:149` | `M22_digest_mismatch_disabled` |
| 60 | `M23` | `lineage_reconciler.py:162` | `M23_consistency_ignores_orphans` |
| 61 | `M24` | `strategy_memory.py:114` | `M24_ucb_exploration_term_subtracted` |
| 62 | `M25` | `strategy_memory.py:151` | `M25_abstention_never_fires` |
| 63 | `M26` | `strategy_memory.py:72` | `M26_psd_verification_disabled` |
| 64 | `M27` | `strategy_memory.py:79` | `M27_joseph_update_denominator_sign_flipped` |
| 65 | `M28` | `strategy_memory.py:133` | `M28_thompson_samples_the_mean` |
| 66 | `M29` | `sequential_inference.py:174` | `M29_e_process_factor_uses_plus_mu0` |
| 67 | `M30` | `sequential_inference.py:179` | `M30_e_process_does_not_accumulate` |
| 68 | `M31` | `sequential_inference.py:114` | `M31_e_process_threshold_inverted` |
| 69 | `M32` | `sequential_inference.py:73` | `M32_eb_observation_count_doubles` |
| 70 | `M33` | `sequential_inference.py:82` | `M33_eb_lower_bound_not_clamped` |
| 71 | `M34` | `evaluation_harness.py:71` | `M34_brier_uses_absolute_error` |
| 72 | `M35` | `evaluation_harness.py:94` | `M35_ece_ignores_bin_weight` |
| 73 | `M36` | `evaluation_harness.py:111` | `M36_coverage_ignores_upper_bound` |
| 74 | `M37` | `evaluation_harness.py:122` | `M37_regret_sign_flipped` |
| 75 | `M38` | `evaluation_harness.py:113` | `M38_coverage_denominator_inflated` |

75 probes, 70 distinct source lines (two probes may attack different anchors written on one line).
