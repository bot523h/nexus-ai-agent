#!/usr/bin/env python3
"""Stage 5 — adversarial mutation harness for the Workbench and Memory layers.

An invariant that has never been attacked is not evidence.  This campaign takes
the *shipped* Wave 1-5 modules — ``creative/studio_workbench/`` and the Stage 5
``memory/`` suite — and rewrites one guard, one sign and one conservation law
at a time, then demands that the real unit suites notice.

101 mutants with 101 unique ids: 40 across ``creative/studio_workbench/**``
(``W01``-``W40``), 35 across ``memory/**`` (``M01``-``M38``) and 26 across the
Studio role-elevation gateway (``A01``-``A26``: ``api/studio_role_gateway.py``
and the resolver in ``api/studio_workbench_api.py``).  The ``A`` family exists
because the PR #378 elevation secret defaulted to the shared Studio token —
every probe there removes one decision that stands between a token holder and
``studio_admin``.  The A24-A26 probes extend the family to the auth-first
ordering: each removes a decision that stands between an unauthenticated
caller and the 401 that must precede the body parse.  Eight of the workbench
probes guard the PR #378 audit fixes — the canonical clip
fingerprint (``W40``), the passport HMAC (``W02``), the render quality gate
(``W03``), CAS content addressing (``W19``), RFC 6962 domain separation
(``W28``), the request digest's render options (``W37``) and the revision
parent chain (``W36``).  For each mutant the campaign:

* refuses to start unless the anchor occurs **exactly once** in the source and
  the mutated file still parses (``ast.parse``);
* writes the mutant, purges the bytecode cache for that file, and runs the exact
  test node IDs that must fail;
* credits ``VALID_KILL`` **only** when pytest exits 1, the output carries no
  infrastructure marker (``SyntaxError``, ``ImportError``,
  ``ModuleNotFoundError``, ``INTERNALERROR``, ``no tests ran``), at least one
  expected node ID appears on a ``FAILED`` line, and a real failure effect is
  present;
* restores the original bytes in a ``finally`` block and byte-compares (plus
  SHA-256) against the pre-mutation digest — a mismatch aborts with exit 4;
* requires the whole campaign to start green and finish green again.

Bytecode determinism: ``.pyc`` validation uses the source's size and its mtime
in *whole seconds*, and a mutate/restore cycle finishes inside one second, so a
cached ``.pyc`` can shadow the bytes actually on disk.  Every target's cache is
purged before the pre-flight run, after writing the mutant and after restoring,
and every pytest subprocess runs with ``PYTHONDONTWRITEBYTECODE=1``.

The import-shadowing lesson (GOV-1) is baked in: CI runs this campaign in a
detached worktree while the package is installed editable, so ``PYTHONPATH`` is
pinned to *this* tree.  Without that pin every mutant would be scored against
the installed copy, i.e. 0/101 killed while the source rewriting was perfect.

The campaign mutates the working tree in place, so exactly one campaign may run
against a checkout at a time.

Usage::

    python scripts/run_stage5_workbench_memory_mutations.py             # 101/101
    python scripts/run_stage5_workbench_memory_mutations.py --list
    python scripts/run_stage5_workbench_memory_mutations.py --verify    # anchors only
    python scripts/run_stage5_workbench_memory_mutations.py --anchors   # file:line of each

Ids are stable labels, not ordinals: the workbench and role-gateway sequences
are complete (``W01``-``W40``, ``A01``-``A26``) while the memory sequence has
three retired gaps (``M10``, ``M12``, ``M13`` were dropped as equivalent mutants
before this campaign shipped).  The printed ordinal column is the authoritative
1..101 enumeration, and :func:`audit_mutant_ids` refuses to run unless the
campaign is 101 probes with 101 unique, well-formed, in-family ids and 101
distinct anchors.

Exit code 0 means "101/101 mutants killed".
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
from dataclasses import dataclass
from pathlib import Path

#: This process writes no bytecode of its own, so a campaign can never seed the
#: cache it is about to reason about.
sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
WORKBENCH = ROOT / "src" / "nexus_ai_agent" / "creative" / "studio_workbench"
MEMORY = ROOT / "src" / "nexus_ai_agent" / "memory"
API = ROOT / "src" / "nexus_ai_agent" / "api"

TIMELINE = WORKBENCH / "timeline_calculus.py"
VIEWER = WORKBENCH / "media_viewer_geometry.py"
COMPARATOR = WORKBENCH / "revision_comparator.py"
ORCHESTRATOR = WORKBENCH / "workbench_orchestrator.py"
STORYBOARD = WORKBENCH / "storyboard_delivery_bridge.py"

GRAPH = MEMORY / "causal_graph.py"
STORE = MEMORY / "causal_store.py"
COUNTERFACTUAL = MEMORY / "counterfactual_engine.py"
LINEAGE = MEMORY / "lineage_reconciler.py"
STRATEGY = MEMORY / "strategy_memory.py"
SEQUENTIAL = MEMORY / "sequential_inference.py"
EVALUATION = MEMORY / "evaluation_harness.py"

ROLE_GATEWAY = API / "studio_role_gateway.py"
#: AF-1: the auth-before-body wrapper lives in one shared module since the
#: v3.13.0 remediation; the Workbench route class is a thin subclass of it.
AUTH_FIRST = API / "auth_first.py"
WORKBENCH_API = API / "studio_workbench_api.py"

WB_TESTS = "tests/unit/creative/studio_workbench"
MEM_TESTS = "tests/unit/memory"
GATEWAY_TESTS = "tests/unit/test_studio_role_gateway.py"
WB_API_TESTS = "tests/unit/test_studio_workbench_api.py"


@dataclass(frozen=True)
class Mutation:
    name: str
    path: Path
    old: str
    new: str
    why: str
    expected_node_ids: tuple[str, ...]


def _wb(suite: str, *classes: str) -> tuple[str, ...]:
    return tuple(f"{WB_TESTS}/{suite}::{cls}" for cls in classes)


def _mem(suite: str, *classes: str) -> tuple[str, ...]:
    return tuple(f"{MEM_TESTS}/{suite}::{cls}" for cls in classes)


def _api(*nodes: str) -> tuple[str, ...]:
    return tuple(f"{GATEWAY_TESTS}::{node}" for node in nodes)


#: 101 mutants.  Each attacks a different invariant: exact rational arithmetic,
#: conservation, colourimetry, diff correctness, idempotency, d-separation,
#: counterfactual identification, PSD guarantees, anytime-validity.
MUTATIONS: tuple[Mutation, ...] = (
    # ---------------------------------------------------------------- #
    # W01, W04-W16 — exact rational timeline calculus (timeline_calculus.py)
    # ---------------------------------------------------------------- #
    Mutation(
        "W01_seconds_multiplies_instead_of_divides",
        TIMELINE,
        "        return self.value / self.rate\n",
        "        return self.value * self.rate\n",
        "a tick position is value/rate seconds; multiplying turns every exact "
        "instant into a rate-squared artefact",
        _wb("test_timeline_calculus.py", "TestRationalTime"),
    ),
    Mutation(
        "W04_half_threshold_is_inclusive",
        TIMELINE,
        "        if remainder < Fraction(1, 2):\n",
        "        if remainder <= Fraction(1, 2):\n",
        "the half boundary is the tie case; folding it into the floor branch "
        "silently changes which frame an edit lands on",
        _wb("test_timeline_calculus.py", "TestRationalTime"),
    ),
    Mutation(
        "W05_overlap_includes_adjacency",
        TIMELINE,
        "        return self.start < other.end and other.start < self.end\n",
        "        return self.start < other.end and other.start <= self.end\n",
        "half-open spans that merely touch do not overlap; adjacency is not collision",
        _wb("test_timeline_calculus.py", "TestRationalTimeSpan"),
    ),
    Mutation(
        "W06_zero_duration_span_allowed",
        TIMELINE,
        "        if self.duration <= RationalTime(Fraction(0), Fraction(1)):\n",
        "        if self.duration < RationalTime(Fraction(0), Fraction(1)):\n",
        "a zero-duration span is an empty clip that still occupies the conservation ledger",
        _wb("test_timeline_calculus.py", "TestRationalTimeSpan"),
    ),
    Mutation(
        "W07_adjacent_spans_intersect",
        TIMELINE,
        "        if start < end:\n",
        "        if start <= end:\n",
        "adjacent spans intersect in nothing; returning an empty span breaks "
        "the half-open contract downstream",
        _wb("test_timeline_calculus.py", "TestRationalTimeSpan"),
    ),
    Mutation(
        "W08_linear_crossfade_inverted",
        TIMELINE,
        "        return (1.0 - position, position)\n",
        "        return (position, 1.0 - position)\n",
        "an inverted linear crossfade swaps the outgoing and incoming gains, so "
        "the cut dips instead of dissolving",
        _wb("test_timeline_calculus.py", "TestCrossfade"),
    ),
    Mutation(
        "W09_equal_power_uses_cos_for_both_gains",
        TIMELINE,
        "    return (math.cos(half_pi * position), math.sin(half_pi * position))\n",
        "    return (math.cos(half_pi * position), math.cos(half_pi * position))\n",
        "equal-power is cos/sin: two cosines do not preserve BS.1770 energy",
        _wb("test_timeline_calculus.py", "TestCrossfade"),
    ),
    Mutation(
        "W10_clip_digest_not_validated",
        TIMELINE,
        "        if not _is_hex_digest(self.sha256_digest):\n",
        "        if False:\n",
        "an unvalidated digest lets a clip enter the timeline with a payload "
        "hash that can never be verified",
        _wb("test_timeline_calculus.py", "TestTimelineClip"),
    ),
    Mutation(
        "W11_timeline_sort_ignores_time",
        TIMELINE,
        "    return (clip.track_kind.value, clip.timeline_start.seconds, clip.clip_id)\n",
        "    return (clip.track_kind.value, clip.clip_id, clip.timeline_start.seconds)\n",
        "canonical ordering must be time-first; id-first ordering makes "
        "adjacency (and therefore roll/slide) non-deterministic",
        _wb("test_timeline_calculus.py", "TestRationalTimeline"),
    ),
    Mutation(
        "W12_ripple_insert_skips_same_start",
        TIMELINE,
        "            if (\n                existing.track_kind is clip.track_kind\n"
        "                and existing.timeline_start >= clip.timeline_start\n            ):\n",
        "            if (\n                existing.track_kind is clip.track_kind\n"
        "                and existing.timeline_start > clip.timeline_start\n            ):\n",
        "a clip inserted at an occupied start must still push the incumbent "
        "right; skipping it produces an illegal overlap",
        _wb("test_timeline_calculus.py", "TestRationalTimeline"),
    ),
    Mutation(
        "W13_ripple_delete_keeps_boundary_clip",
        TIMELINE,
        "                    self._replace_with(existing, timeline_start=existing.timeline_start - shift)\n",
        "                    self._replace_with(existing, timeline_start=existing.timeline_start + shift)\n",
        "closing the gap must shift only strictly later clips; an incumbent at "
        "the same instant would move twice",
        _wb("test_timeline_calculus.py", "TestRationalTimeline"),
    ),
    Mutation(
        "W14_roll_edit_breaks_duration_conservation",
        TIMELINE,
        "        new_right_duration = right.source_span.duration - delta\n",
        "        new_right_duration = right.source_span.duration + delta\n",
        "a roll that consumes a whole clip produces a zero-length clip and "
        "breaks duration conservation",
        _wb("test_timeline_calculus.py", "TestRationalTimeline"),
    ),
    Mutation(
        "W15_slip_edit_ignores_media_bound",
        TIMELINE,
        "        if new_start < zero or new_end > media_max_duration:\n",
        "        if new_start < zero:\n",
        "a slip that exits the media's available window must fail closed, not "
        "silently read past the end of the asset",
        _wb("test_timeline_calculus.py", "TestRationalTimeline"),
    ),
    Mutation(
        "W16_jl_violation_not_recorded",
        TIMELINE,
        "                violations.append(clip.clip_id)\n",
        "                _ = clip.clip_id\n",
        "a J/L-cut offset longer than the clip is an invariant violation; "
        "recording nothing reports an invalid timeline as valid",
        _wb("test_timeline_calculus.py", "TestRationalTimeline"),
    ),
    # ---------------------------------------------------------------- #
    # W17-W18, W20-W26 — projective viewer geometry and colorimetric scopes
    # ---------------------------------------------------------------- #
    Mutation(
        "W17_bt709_red_coefficient_swapped",
        VIEWER,
        "_LUMA_709 = (0.2126, 0.7152, 0.0722)\n",
        "_LUMA_709 = (0.0722, 0.7152, 0.2126)\n",
        "Y709 is 0.2126R + 0.7152G + 0.0722B; swapping red and blue "
        "misreports every skin tone in the waveform",
        _wb("test_media_viewer_geometry.py", "TestScopes"),
    ),
    Mutation(
        "W18_bt2020_green_coefficient_wrong",
        VIEWER,
        "_LUMA_2020 = (0.2627, 0.6780, 0.0593)\n",
        "_LUMA_2020 = (0.2627, 0.7152, 0.0593)\n",
        "Y2020 green is 0.6780; substituting the 709 weight silently changes "
        "HDR exposure judgement",
        _wb("test_media_viewer_geometry.py", "TestScopes"),
    ),
    Mutation(
        "W20_condition_number_guard_inverted",
        VIEWER,
        "        if not math.isfinite(condition) or condition > _MAX_CONDITION:\n",
        "        if not math.isfinite(condition) or condition < _MAX_CONDITION:\n",
        "the kappa guard exists to *reject* ill-conditioned homographies; "
        "inverting it accepts only the singular ones",
        _wb("test_media_viewer_geometry.py", "TestViewerViewportTransform"),
    ),
    Mutation(
        "W21_horizon_guard_disabled",
        VIEWER,
        '        if abs(w) < 1e-12:\n            raise ValueError("point maps to infinity")\n',
        '        if False:\n            raise ValueError("point maps to infinity")\n',
        "a point on the vanishing line maps to infinity; dividing by a "
        "near-zero w yields an unusable coordinate",
        _wb("test_workbench_edge_cases.py", "TestScopesAndGamutDefensive"),
    ),
    Mutation(
        "W22_letterbox_uses_max_scale",
        VIEWER,
        "        scale = min(float(canvas_w) / float(frame_w), float(canvas_h) / float(frame_h))\n",
        "        scale = max(float(canvas_w) / float(frame_w), float(canvas_h) / float(frame_h))\n",
        "letterboxing must fit inside the canvas; max-scale crops the frame "
        "instead of preserving aspect ratio",
        _wb("test_media_viewer_geometry.py", "TestViewerViewportTransform"),
    ),
    Mutation(
        "W23_negative_vectorscope_angle_not_wrapped",
        VIEWER,
        "    if angle < 0.0:\n",
        "    if angle > 0.0:\n",
        "chrominance angles are reported in [0, 360); leaving negatives "
        "reports a skin-tone vector in the wrong quadrant",
        _wb("test_workbench_edge_cases.py", "TestScopesAndGamutDefensive"),
    ),
    Mutation(
        "W24_saturation_excursion_threshold_relaxed",
        VIEWER,
        "    radius_sq = (cb - 0.5) ** 2 + (cr - 0.5) ** 2\n",
        "    radius_sq = 0.25 * ((cb - 0.5) ** 2 + (cr - 0.5) ** 2)\n",
        "the excursion radius is the broadcast 0.5 vector magnitude; scaling it "
        "hides illegal saturation",
        _wb("test_media_viewer_geometry.py", "TestScopes"),
    ),
    Mutation(
        "W25_black_pixels_count_as_chromatic",
        VIEWER,
        "            if denom == 0.0:\n                continue  # pure black: achromatic, in-gamut\n",
        "            if False:\n                continue  # pure black: achromatic, in-gamut\n",
        "a negative chromaticity denominator is out of gamut by construction; "
        "accepting it inverts the verdict",
        _wb("test_workbench_edge_cases.py", "TestScopesAndGamutDefensive"),
    ),
    Mutation(
        "W26_gamut_inclusion_inverted",
        VIEWER,
        "            if not _barycentric_inside(u_prime, v_prime, triangle):\n",
        "            if _barycentric_inside(u_prime, v_prime, triangle):\n",
        "inverting barycentric inclusion counts in-gamut pixels as violations and vice versa",
        _wb("test_media_viewer_geometry.py", "TestScopes"),
    ),
    # ---------------------------------------------------------------- #
    # W27, W29-W33 — revision comparator (Myers, PSNR/SSIM, loudness)
    # ---------------------------------------------------------------- #
    Mutation(
        "W27_psnr_uses_20_log10",
        COMPARATOR,
        '    psnr = float("inf") if mse == 0.0 else 10.0 * math.log10(1.0 / mse)\n',
        '    psnr = float("inf") if mse == 0.0 else 20.0 * math.log10(1.0 / mse)\n',
        "PSNR is 10*log10(peak^2/MSE); doubling it reports a 3 dB-better revision than shipped",
        _wb("test_revision_comparator.py", "TestVisualDelta"),
    ),
    Mutation(
        "W29_myers_greedy_choice_flipped",
        COMPARATOR,
        "            if k == -d or (k != d and v.get(k - 1, -1) < v.get(k + 1, -1)):\n",
        "            if k == -d or (k != d and v.get(k - 1, -1) > v.get(k + 1, -1)):\n",
        "Myers' greedy step must extend the furthest-reaching path; the flipped "
        "comparison loses matches and mislabels edits",
        _wb("test_revision_comparator.py", "TestMyersDiff"),
    ),
    Mutation(
        "W30_myers_backtrack_step_flipped",
        COMPARATOR,
        "        if prev_k == k + 1:\n",
        "        if prev_k != k + 1:\n",
        "the backtrack must undo the edit that was taken; flipping it "
        "reconstructs a path that never happened",
        _wb("test_revision_comparator.py", "TestMyersDiff"),
    ),
    Mutation(
        "W31_timing_change_reported_as_unchanged",
        COMPARATOR,
        "                        DiffOp.MODIFIED_TIMING, op.clip_id, op.reference_index, op.candidate_index\n",
        "                        DiffOp.UNCHANGED, op.clip_id, op.reference_index, op.candidate_index\n",
        "a clip whose start moved is MODIFIED_TIMING; reporting it UNCHANGED "
        "claims the revision is identical",
        _wb("test_revision_comparator.py", "TestMyersDiff"),
    ),
    Mutation(
        "W32_lufs_silence_guard_removed",
        COMPARATOR,
        "    if mean_square <= 0.0:\n",
        "    if mean_square < 0.0:\n",
        "silence has no loudness; taking log10(0) raises instead of returning the -inf sentinel",
        _wb("test_revision_comparator.py", "TestAudioDelta"),
    ),
    Mutation(
        "W33_spectral_centroid_ignores_bin_frequencies",
        COMPARATOR,
        "    return float(np.sum(freqs * spectrum) / total)\n",
        "    return float(total / freqs.size)\n",
        "the centroid is the magnitude-weighted mean frequency, not the mean bin magnitude",
        _wb("test_revision_comparator.py", "TestAudioDelta"),
    ),
    # ---------------------------------------------------------------- #
    # W02-W03, W19, W28, W34-W37 — the vertical-slice orchestrator: the\n    # passport HMAC and render gate, CAS content addresses, RFC 6962 domain\n    # separation and the durable ledger.
    # ---------------------------------------------------------------- #
    Mutation(
        "W02_passport_signature_not_verified",
        ORCHESTRATOR,
        "        return hmac.compare_digest(self._sign(passport), passport.hmac_sha256_signature)\n",
        "        return True\n",
        "a sealed passport is evidence only while its HMAC verifies; accepting "
        "every passport turns the seal into a signature-shaped decoration",
        _wb("test_workbench_semantic_hardening.py", "TestChainedPassport"),
    ),
    Mutation(
        "W03_quality_gate_always_passes",
        ORCHESTRATOR,
        "        quality_ok = (\n"
        "            psnr_db >= MIN_PSNR_DB\n"
        "            and ssim >= MIN_SSIM\n"
        "            and mean_delta_e00 <= MAX_MEAN_DELTA_E00\n"
        '            and gamut.status.value != "out_of_gamut"\n'
        "        )\n",
        "        quality_ok = True\n",
        "the render gate must reject a degraded artifact; a constant gate makes "
        "every render acceptable and the measurement theatre",
        _wb("test_workbench_semantic_hardening.py", "TestRealRenderPipeline"),
    ),
    Mutation(
        "W19_cas_entry_not_reverified",
        ORCHESTRATOR,
        "            if hashlib.sha256(destination.read_bytes()).hexdigest() != digest:\n",
        "            if False:\n",
        "a content address is only content-addressed while the stored bytes are "
        "re-hashed; trusting the file name lets a planted artifact enter the ledger",
        _wb("test_workbench_semantic_hardening.py", "TestRealRenderPipeline"),
    ),
    Mutation(
        "W28_merkle_node_prefix_collapsed",
        ORCHESTRATOR,
        '    return hashlib.sha256(b"\\x01" + left + right).digest()\n',
        "    return hashlib.sha256(left + right).digest()\n",
        "RFC 6962 domain separation (0x00 leaves / 0x01 nodes) is what makes the "
        "audit path unambiguous; dropping the node prefix reintroduces "
        "second-preimage ambiguity between leaves and interior nodes",
        _wb("test_workbench_semantic_hardening.py", "TestChainedPassport"),
    ),
    Mutation(
        "W34_idempotency_hash_comparison_inverted",
        ORCHESTRATOR,
        "                if str(row[0]) != request_sha256:\n",
        "                if str(row[0]) == request_sha256:\n",
        "a replay with a different request digest must conflict; inverting the "
        "comparison makes every replay conflict and every conflict replay",
        _wb("test_workbench_semantic_hardening.py", "TestContentAddressedIdempotency"),
    ),
    Mutation(
        "W35_decision_always_accepts",
        ORCHESTRATOR,
        '            decision = "accept" if is_valid else "reject"\n',
        '            decision = "accept"\n',
        "an invalid timeline must be rejected; an always-accept decision turns "
        "the final gate into a formality",
        _wb("test_workbench_orchestrator.py", "TestWorkbenchOrchestrator"),
    ),
    Mutation(
        "W36_revision_pin_forgets_its_parent",
        ORCHESTRATOR,
        "            \"WHERE project_id = ? AND status = 'COMPLETED' ORDER BY rowid DESC LIMIT 1\",\n"
        "            (project_id,),\n"
        "        ).fetchone()\n"
        "        return GENESIS_PASSPORT_SHA256 if row is None else str(row[0])\n",
        "            \"WHERE project_id = ? AND status = 'COMPLETED' ORDER BY rowid DESC LIMIT 1\",\n"
        "            (project_id,),\n"
        "        ).fetchone()\n"
        "        return GENESIS_PASSPORT_SHA256\n",
        "every pinned revision must name its predecessor; a constant parent severs "
        "the revision hash chain, so a re-pin claims to be the first revision",
        _wb("test_workbench_semantic_hardening.py", "TestContentAddressedIdempotency"),
    ),
    Mutation(
        "W37_actor_authority_gate_disabled",
        ORCHESTRATOR,
        "        if not actor.may_seal:\n",
        "        if False:\n",
        "Law R31: a gated claim is published only when the gate answers True. "
        "Sealing for an inactive or read-only actor publishes an acceptance "
        "that no authority ever granted",
        _wb("test_workbench_semantic_hardening.py", "TestActorGate"),
    ),
    # ---------------------------------------------------------------- #
    # W38-W40 — storyboard delivery bridge and the rewritten clip fingerprint
    # ---------------------------------------------------------------- #
    Mutation(
        "W38_storyboard_cursor_does_not_advance",
        STORYBOARD,
        "        cursor = cursor + duration_time\n",
        "        cursor = cursor + RationalTime(Fraction(0), Fraction(24))\n",
        "every frame must start where the previous ended; a frozen cursor "
        "stacks the whole storyboard on frame zero",
        _wb("test_workbench_orchestrator.py", "TestStoryboardDeliveryBridge"),
    ),
    Mutation(
        "W39_storyboard_accepts_boolean_duration",
        STORYBOARD,
        "        if isinstance(raw_duration, bool) or not isinstance(raw_duration, (int, Fraction)):\n",
        "        if not isinstance(raw_duration, (int, Fraction)):\n",
        "bool is an int subclass: accepting it makes True a one-second clip and "
        "silently corrupts exact timing",
        _wb("test_workbench_orchestrator.py", "TestStoryboardDeliveryBridge"),
    ),
    Mutation(
        "W40_clip_fingerprint_forgets_timeline_position",
        ORCHESTRATOR,
        "        if found:\n"
        '            fingerprint[name] = _exact_rational_text(value, f"{clip_id}.{name}")\n',
        '        if found and name == "fade_in":\n'
        '            fingerprint[name] = _exact_rational_text(value, f"{clip_id}.{name}")\n',
        "the fingerprint must bind every timing field: hashing only the clip id "
        "(or one field) lets a moved or trimmed clip-01 replay as an identical "
        "request instead of raising a conflict",
        _wb("test_workbench_semantic_hardening.py", "TestContentAddressedIdempotency"),
    ),
    # ---------------------------------------------------------------- #
    # M01-M08 — d-separation and back-door identification (causal_graph.py)
    # ---------------------------------------------------------------- #
    Mutation(
        "M01_collider_moralisation_disabled",
        GRAPH,
        "                    if left != right:\n",
        "                    if False:\n",
        "without moralising a collider's parents the path through M1 is never "
        "represented, so conditioning looks harmless",
        _mem("test_causal_graph.py", "TestCausalDAG"),
    ),
    Mutation(
        "M02_closure_excludes_observed_ancestors",
        GRAPH,
        "        relevant = self.ancestors((first, second, *observed))\n",
        "        relevant = self.ancestors((first, second))\n",
        "the Bayes-ball closure MUST include ancestors of the observed nodes: "
        "conditioning on a descendant of a collider opens the path",
        _mem("test_causal_graph.py", "TestCausalDAG"),
    ),
    Mutation(
        "M03_observed_nodes_not_removed",
        GRAPH,
        "        for node in observed:\n            adjacency.pop(node, None)\n",
        "        for node in ():\n            adjacency.pop(node, None)\n",
        "a conditioned variable is removed from the moral graph; leaving it in "
        "keeps paths that conditioning actually blocks",
        _mem("test_causal_graph.py", "TestCausalDAG"),
    ),
    Mutation(
        "M04_backdoor_ignores_descendants",
        GRAPH,
        "        if any(node in descendants for node in adjustment):\n",
        "        if False:\n",
        "adjusting for a descendant of the treatment blocks part of the effect being estimated",
        _mem("test_causal_graph.py", "TestCausalDAG"),
    ),
    Mutation(
        "M05_backdoor_allows_treatment_in_adjustment",
        GRAPH,
        "        if treatment in adjustment or outcome in adjustment:\n",
        "        if outcome in adjustment:\n",
        "putting the treatment in the adjustment set conditions away the very "
        "effect that is being identified",
        _mem("test_causal_graph.py", "TestCausalDAG"),
    ),
    Mutation(
        "M06_surgery_keeps_incoming_edges",
        GRAPH,
        "        return CausalDAG(self.nodes, tuple(edge for edge in self.edges if edge[0] != node))\n",
        "        return CausalDAG(self.nodes, self.edges)\n",
        "do(X) cuts outgoing edges; returning the graph unchanged means the "
        "back-door test runs on the observational graph",
        _mem("test_causal_graph.py", "TestCausalDAG"),
    ),
    Mutation(
        "M07_topological_order_not_heap_ordered",
        GRAPH,
        "                    heapq.heappush(ready, child)\n",
        "                    ready.append(child)\n",
        "the ready set is a heap so the order is deterministic; a list makes "
        "the same graph produce different orders per run",
        _mem("test_causal_graph.py", "TestCausalDAG"),
    ),
    Mutation(
        "M08_indegree_overshoots",
        GRAPH,
        "            indegree[child] += 1\n",
        "            indegree[child] += 2\n",
        "Kahn's algorithm needs the true in-degree; an inflated count drops "
        "reachable nodes from the order",
        _mem("test_causal_graph.py", "TestCausalDAG"),
    ),
    # ---------------------------------------------------------------- #
    # M09-M13 — durable causal store (causal_store.py)
    # ---------------------------------------------------------------- #
    Mutation(
        "M09_cycle_guard_removed",
        STORE,
        "        if len(graph.topological_order()) != len(graph.nodes):\n",
        "        if len(graph.topological_order()) > len(graph.nodes):\n",
        "a cyclic graph has no causal semantics; persisting one poisons every later inference",
        _mem("test_memory_edge_cases.py", "TestStoreLifecycle"),
    ),
    Mutation(
        "M11_foreign_keys_disabled",
        STORE,
        '        conn.execute("PRAGMA foreign_keys=ON")\n',
        '        conn.execute("PRAGMA foreign_keys=OFF")\n',
        "episodes and interventions must reference a stored graph; without the "
        "pragma the ledger accepts orphans",
        _mem("test_memory_edge_cases.py", "TestStoreLifecycle"),
    ),
    # ---------------------------------------------------------------- #
    # M14-M19 — Pearl 3-step counterfactual engine
    # ---------------------------------------------------------------- #
    Mutation(
        "M14_abduction_skipped",
        COUNTERFACTUAL,
        "        posterior_mean: np.ndarray = gain @ residual\n",
        "        posterior_mean: np.ndarray = np.zeros_like(residual)\n",
        "without abduction the counterfactual keeps the prior noise and "
        "ignores the evidence it is conditioned on",
        _mem("test_counterfactual_engine.py", "TestCounterfactualEngine"),
    ),
    Mutation(
        "M15_joseph_residual_sign_flipped",
        COUNTERFACTUAL,
        "        residual = identity - gain @ observation\n",
        "        residual = identity + gain @ observation\n",
        "the Joseph form is (I-KH)P(I-KH)^T + KRK^T; a sign flip makes the posterior non-PSD",
        _mem("test_counterfactual_engine.py", "TestCounterfactualEngine"),
    ),
    Mutation(
        "M16_min_samples_guard_inverted",
        COUNTERFACTUAL,
        "        if n_samples < self._min_samples:\n",
        "        if n_samples > self._min_samples:\n",
        "abstention must trigger on *too little* evidence; inverting it "
        "answers loudly exactly when it should stay silent",
        _mem("test_counterfactual_engine.py", "TestCounterfactualEngine"),
    ),
    Mutation(
        "M17_unidentifiable_path_accepted",
        COUNTERFACTUAL,
        "            if not mutilated.is_d_separated(treatment, outcome, set()):\n",
        "            if False:\n",
        "an open back-door path without an adjustment set makes the effect "
        "unidentifiable; answering anyway is the cardinal causal sin",
        _mem("test_counterfactual_engine.py", "TestCounterfactualEngine"),
    ),
    Mutation(
        "M18_adjustment_set_not_verified",
        COUNTERFACTUAL,
        "        if not self._dag.is_valid_backdoor_set(treatment, outcome, set(adjustment_set)):\n",
        "        if False:\n",
        "a caller-supplied adjustment set must satisfy the back-door criterion "
        "before it is trusted",
        _mem("test_counterfactual_engine.py", "TestCounterfactualEngine"),
    ),
    Mutation(
        "M19_surgery_ignored_in_prediction",
        COUNTERFACTUAL,
        "            if node in intervention:\n",
        "            if False:\n",
        "the do() surgery must pin the intervened node; ignoring it returns the "
        "observational prediction",
        _mem("test_counterfactual_engine.py", "TestCounterfactualEngine"),
    ),
    # ---------------------------------------------------------------- #
    # M20-M23 — lineage reconciler
    # ---------------------------------------------------------------- #
    Mutation(
        "M20_orphan_detection_disabled",
        LINEAGE,
        "                parent = by_id.get(parent_id)\n"
        "                if parent is None:\n"
        "                    orphans.append(node.node_id)\n",
        "                parent = by_id.get(parent_id)\n"
        "                if False:\n"
        "                    orphans.append(node.node_id)\n",
        "a parent that is absent from the reconciled set is an orphan; silence "
        "here reports a broken DAG as consistent",
        _mem("test_lineage_reconciler.py", "TestLineageReconciler"),
    ),
    Mutation(
        "M21_clock_skew_inverted",
        LINEAGE,
        "                if float(node.timestamp) < float(parent.timestamp):\n",
        "                if float(node.timestamp) > float(parent.timestamp):\n",
        "a child recorded before its parent is a clock-skew inversion; "
        "inverting the comparison flags healthy chains instead",
        _mem("test_lineage_reconciler.py", "TestLineageReconciler"),
    ),
    Mutation(
        "M22_digest_mismatch_disabled",
        LINEAGE,
        "            if expected != node.digest:\n",
        "            if False:\n",
        "a node whose payload does not hash to its digest has been tampered "
        "with; skipping the check removes the only integrity evidence",
        _mem("test_lineage_reconciler.py", "TestLineageReconciler"),
    ),
    Mutation(
        "M23_consistency_ignores_orphans",
        LINEAGE,
        "        is_consistent = not orphans_t and not inversions_t and not mismatches_t and not cycles_t\n",
        "        is_consistent = not inversions_t and not mismatches_t and not cycles_t\n",
        "a report can be consistent only when orphans, inversions and digest "
        "mismatches are all empty",
        _mem("test_lineage_reconciler.py", "TestLineageReconciler"),
    ),
    # ---------------------------------------------------------------- #
    # M24-M28 — contextual strategy memory
    # ---------------------------------------------------------------- #
    Mutation(
        "M24_ucb_exploration_term_subtracted",
        STRATEGY,
        "            scores.append(mean + bonus)\n",
        "            scores.append(mean - bonus)\n",
        "LinUCB is mean + alpha*sqrt(x^T A^-1 x); subtracting the bonus turns "
        "exploration into pessimism",
        _mem("test_strategy_memory.py", "TestStrategyMemory"),
    ),
    Mutation(
        "M25_abstention_never_fires",
        STRATEGY,
        "        abstain = lower < float(safety_threshold) < upper\n",
        "        abstain = False\n",
        "the whole point of the safety threshold is to abstain when the "
        "confidence interval straddles it",
        _mem("test_strategy_memory.py", "TestStrategyMemory"),
    ),
    Mutation(
        "M26_psd_verification_disabled",
        STRATEGY,
        "        if float(eigenvalues.min()) < -1e-9:\n",
        "        if False:\n",
        "a non-PSD covariance makes UCB scores imaginary; the guard is the only "
        "thing standing between Joseph rounding and NaN selection",
        _mem("test_memory_edge_cases.py", "TestStrategyMemoryGuards"),
    ),
    Mutation(
        "M27_joseph_update_denominator_sign_flipped",
        STRATEGY,
        "        gain = (precision_inv @ context) / (float(context @ precision_inv @ context) + lam)\n",
        "        gain = (precision_inv @ context) / (float(context @ precision_inv @ context) - lam)\n",
        "the Kalman gain denominator is the innovation variance plus noise; a "
        "minus sign can zero it or drive the covariance indefinite",
        _mem("test_strategy_memory.py", "TestStrategyMemory"),
    ),
    Mutation(
        "M28_thompson_samples_the_mean",
        STRATEGY,
        "            sample = self._theta[arm] + chol @ self._rng.standard_normal(self._dim)\n",
        "            sample = self._theta[arm]\n",
        "Thompson sampling must draw from the posterior; sampling the mean "
        "collapses it into a greedy argmax",
        _mem("test_strategy_memory.py", "TestStrategyMemory"),
    ),
    # ---------------------------------------------------------------- #
    # M29-M32 — anytime-valid sequential inference
    # ---------------------------------------------------------------- #
    Mutation(
        "M29_e_process_factor_uses_plus_mu0",
        SEQUENTIAL,
        "        factor = 1.0 + fraction * (value - self._mu0)\n",
        "        factor = 1.0 + fraction * (value + self._mu0)\n",
        "the e-factor is 1 + lam(X - mu0); a plus makes every null observation evidence against H0",
        _mem("test_sequential_inference.py", "TestEProcess"),
    ),
    Mutation(
        "M30_e_process_does_not_accumulate",
        SEQUENTIAL,
        "        self._e_value *= factor\n",
        "        self._e_value = factor\n",
        "Ville's inequality needs the product of factors; a running replacement "
        "destroys the optional-stopping guarantee",
        _mem("test_sequential_inference.py", "TestEProcess"),
    ),
    Mutation(
        "M31_e_process_threshold_inverted",
        SEQUENTIAL,
        "        return 1.0 / self._alpha\n",
        "        return self._alpha\n",
        "the rejection threshold is 1/alpha; using alpha itself rejects almost "
        "immediately at any conventional level",
        _mem("test_sequential_inference.py", "TestEProcess"),
    ),
    Mutation(
        "M32_eb_observation_count_doubles",
        SEQUENTIAL,
        "        self._n += 1\n",
        "        self._n += 2\n",
        "the empirical-Bernstein width is indexed by the true sample count; "
        "doubling it reports a narrower sequence than the evidence supports",
        _mem("test_sequential_inference.py", "TestEmpiricalBernsteinCS"),
    ),
    Mutation(
        "M33_eb_lower_bound_not_clamped",
        SEQUENTIAL,
        "        return (max(0.0, self._mean - radius), min(self._bound, self._mean + radius))\n",
        "        return (self._mean - radius, min(self._bound, self._mean + radius))\n",
        "observations live in [0, 1]; a bound outside the support is not a "
        "statement about any admissible data",
        _mem("test_sequential_inference.py", "TestEmpiricalBernsteinCS"),
    ),
    # ---------------------------------------------------------------- #
    # M34-M38 — evaluation harness
    # ---------------------------------------------------------------- #
    Mutation(
        "M34_brier_uses_absolute_error",
        EVALUATION,
        "    return _kahan_sum((p - o) ** 2 for p, o in zip(preds, outs, strict=True)) / len(preds)\n",
        "    return _kahan_sum(abs(p - o) for p, o in zip(preds, outs, strict=True)) / len(preds)\n",
        "the Brier score is a squared error; absolute error is a different "
        "(and unbounded-in-comparison) proper-scoring rule",
        _mem("test_evaluation_harness.py", "TestEvaluationHarness"),
    ),
    Mutation(
        "M35_ece_ignores_bin_weight",
        EVALUATION,
        "        ece += (len(members) / total) * abs(mean_pred - mean_out)\n",
        "        ece += abs(mean_pred - mean_out)\n",
        "ECE weights each bin by its population; an unweighted mean lets a "
        "single-sample bin dominate",
        _mem("test_evaluation_harness.py", "TestEvaluationHarness"),
    ),
    Mutation(
        "M36_coverage_ignores_upper_bound",
        EVALUATION,
        "        if float(low) <= float(truth) <= float(high):\n",
        "        if float(low) <= float(truth):\n",
        "an interval that excludes truth above its upper bound does not cover "
        "it; ignoring the bound inflates coverage to certainty",
        _mem("test_evaluation_harness.py", "TestEvaluationHarness"),
    ),
    Mutation(
        "M37_regret_sign_flipped",
        EVALUATION,
        "    return _kahan_sum(float(o) - float(c) for c, o in zip(chosen, optimal, strict=True))\n",
        "    return _kahan_sum(float(c) - float(o) for c, o in zip(chosen, optimal, strict=True))\n",
        "regret is optimal minus chosen; the flipped sign reports a profitable policy as a loss",
        _mem("test_evaluation_harness.py", "TestEvaluationHarness"),
    ),
    Mutation(
        "M38_coverage_denominator_inflated",
        EVALUATION,
        "    return covered / len(truths)\n",
        "    return covered / (len(truths) + 1)\n",
        "a regret series can only be formed pairwise; mismatched lengths must "
        "raise, not truncate silently",
        _mem("test_evaluation_harness.py", "TestEvaluationHarness"),
    ),
    # ---------------------------------------------------------------- #
    # A01-A26 — the Studio role-elevation gateway (api/studio_role_gateway.py
    # and the resolver in api/studio_workbench_api.py).  Each probe removes one
    # decision that stands between a Studio token holder and `studio_admin`.
    # ---------------------------------------------------------------- #
    Mutation(
        "A01_assertion_audience_check_removed",
        ROLE_GATEWAY,
        "    if assertion.audience != ASSERTION_AUDIENCE:\n",
        "    if False and assertion.audience != ASSERTION_AUDIENCE:\n",
        "an assertion minted for another service must not be spendable here; "
        "without the audience check one gateway's token elevates on every surface",
        _api("TestAssertionClaims::test_an_audience_mismatch_is_422"),
    ),
    Mutation(
        "A02_assertion_expiry_check_removed",
        ROLE_GATEWAY,
        "    if now_ns >= exp_ns + CLOCK_SKEW_NS:\n",
        "    if False and now_ns >= exp_ns + CLOCK_SKEW_NS:\n",
        "a captured assertion must stop working; without the expiry check it is "
        "a permanent admin credential",
        _api("TestAssertionClaims::test_an_expired_assertion_is_422"),
    ),
    Mutation(
        "A03_clock_skew_widened",
        ROLE_GATEWAY,
        "    if iat_ns > now_ns + CLOCK_SKEW_NS:\n",
        "    if iat_ns > now_ns + CLOCK_SKEW_NS * 1000:\n",
        "a 30 s tolerance absorbs clock drift; widened to hours it lets a gateway "
        "pre-mint assertions that outlive any rotation",
        _api("TestAssertionClaims::test_an_assertion_issued_in_the_future_is_422"),
    ),
    Mutation(
        "A04_validity_window_cap_removed",
        ROLE_GATEWAY,
        "    if window_ns > MAX_ASSERTION_LIFETIME_NS:\n",
        "    if False and window_ns > MAX_ASSERTION_LIFETIME_NS:\n",
        "the five-minute cap is what makes the nonce ledger bounded and the "
        "credential short-lived; without it exp can be a decade away",
        _api("TestAssertionClaims::test_a_window_longer_than_the_maximum_is_422"),
    ),
    Mutation(
        "A05_nonce_replay_refusal_removed",
        ROLE_GATEWAY,
        "            except sqlite3.IntegrityError as exc:\n"
        "                raise _forbidden(\n"
        "                    CODE_REPLAYED,\n"
        '                    "this role assertion has already been spent",\n'
        "                ) from exc\n",
        "            except sqlite3.IntegrityError:\n                pass\n",
        "single use is the whole point of the nonce: swallowing the uniqueness "
        "violation turns one observed header into unlimited elevations",
        _api("TestReplayLedger::test_a_replayed_nonce_is_refused"),
    ),
    Mutation(
        "A06_key_equals_other_secret_audit_removed",
        ROLE_GATEWAY,
        "        if hmac.compare_digest(material, other):\n",
        "        if False and hmac.compare_digest(material, other):\n",
        "this is the PR #378 flaw itself: a gateway key equal to the Studio "
        "token lets every token holder sign any role",
        _api("TestGatewayKeyPolicy::test_a_key_equal_to_a_configured_secret_fails_closed_503"),
    ),
    Mutation(
        "A07_mac_comparison_is_not_constant_time",
        ROLE_GATEWAY,
        "    if not hmac.compare_digest(key.sign(canonical), mac):\n",
        "    if not (key.sign(canonical) == mac):\n",
        "equality on a MAC leaks its prefix through timing; the comparison must "
        "stay constant-time even though both spellings accept the same inputs",
        _api("TestCryptoHygiene::test_the_mac_and_key_comparisons_are_constant_time"),
    ),
    Mutation(
        "A08_in_transaction_active_actor_recheck_removed",
        ROLE_GATEWAY,
        "    if str(row[1]) != ACTIVE_STATUS:\n",
        "    if False and str(row[1]) != ACTIVE_STATUS:\n",
        "Invariant 17: an actor revoked between parsing and the write lock must "
        "lose; without the in-transaction re-read the revocation is advisory",
        _api(
            "TestInTransactionReverification::"
            "test_an_actor_deactivated_between_parsing_and_the_transaction_is_403"
        ),
    ),
    Mutation(
        "A09_absent_key_grants_instead_of_ignoring",
        ROLE_GATEWAY,
        "    key = load_gateway_role_key()\n    if key is None:\n        return None\n",
        '    key = load_gateway_role_key()\n    if key is None:\n        return "studio_admin"\n',
        "the default posture is operator-only: with no gateway key an assertion "
        "must be inert, never a grant",
        _api(
            "TestOperatorOnlyDefault::"
            "test_no_key_means_a_valid_looking_assertion_is_ignored_and_elevation_is_403"
        ),
    ),
    Mutation(
        "A10_assertion_actor_binding_removed",
        ROLE_GATEWAY,
        "    if actor_id is not None and assertion.actor_id != actor_id:\n",
        "    if False and assertion.actor_id != actor_id:\n",
        "an assertion issued for one actor must not travel on another actor's "
        "request; the binding is what makes it a capability, not a bearer token",
        _api("TestAssertionClaims::test_an_actor_mismatch_is_403"),
    ),
    Mutation(
        "A11_canonical_payload_check_removed",
        ROLE_GATEWAY,
        "    if canonical != payload_bytes:\n",
        "    if False and canonical != payload_bytes:\n",
        "the MAC covers RFC 8785 bytes; accepting a re-spelled payload lets a "
        "caller smuggle a second encoding past the signature",
        _api("TestMalformedAssertions::test_a_non_canonical_payload_is_refused"),
    ),
    Mutation(
        "A12_key_entropy_floor_removed",
        ROLE_GATEWAY,
        "    if len(set(material)) < MIN_DISTINCT_KEY_BYTES:\n",
        "    if False and len(set(material)) < MIN_DISTINCT_KEY_BYTES:\n",
        "a long but degenerate key ('abab...') clears the length rule and is "
        "still guessable; the entropy floor is the real check",
        _api("TestGatewayKeyPolicy::test_a_low_entropy_key_fails_closed_503"),
    ),
    Mutation(
        "A13_bound_role_restatement_relaxed",
        WORKBENCH_API,
        "    if claim != identity.role:\n",
        "    if False and claim != identity.role:\n",
        "the body claim must restate the authoritative role exactly; relaxing it "
        "lets an elevated header carry a different sealing identity",
        _api("TestResolverContract::test_the_body_claim_must_agree_with_the_elevated_header"),
    ),
    Mutation(
        "A14_header_claim_dropped_from_the_elevation_decision",
        WORKBENCH_API,
        "        requested = bound if header_claim is None else header_claim\n",
        "        requested = bound\n",
        "the header is the role being *asked for*; ignoring it lets an unsigned "
        "header slip past the comparison that refuses it",
        _api("TestServerBoundRoleAuthority::test_an_unsigned_header_cannot_raise_the_role"),
    ),
    # ---------------------------------------------------------------- #
    # A15-A23 — the Sourcery review round on PR #383.  Every probe here
    # removes one decision that review found missing: the replay boundary,
    # store durability, the post-lock clock, the rollback refusal, strict
    # base64url, the revoked-actor upsert, the silent status write, the late
    # authority recheck and the off-loop identity resolution.
    # ---------------------------------------------------------------- #
    Mutation(
        "A15_nonce_prune_ignores_the_skew_allowance",
        ROLE_GATEWAY,
        '                "DELETE FROM studio_gateway_nonces WHERE expires_at_ns + ? <= ?",\n'
        "                (CLOCK_SKEW_NS, effective_ns),\n",
        '                "DELETE FROM studio_gateway_nonces WHERE expires_at_ns <= ?",\n'
        "                (effective_ns,),\n",
        "acceptance runs to exp+skew, so pruning at exp deletes the nonce of an "
        "assertion that is still spendable and hands back a replay window",
        _api(
            "TestReplayBoundary::test_a_row_survives_one_nanosecond_before_the_prune_boundary",
            "TestReplayBoundary::"
            "test_a_spent_assertion_is_refused_at_every_instant_it_is_still_acceptable",
        ),
    ),
    Mutation(
        "A16_in_memory_store_accepted",
        ROLE_GATEWAY,
        '        lowered == ":memory:"\n',
        '        False and lowered == ":memory:"\n',
        "a per-process in-memory ledger cannot refuse a replay served by another "
        "worker, or by this one after a restart",
        _api("TestGatewayStoreAndDirectory::test_a_non_durable_store_is_refused"),
    ),
    Mutation(
        "A17_clock_sampled_before_the_write_lock",
        ROLE_GATEWAY,
        '        conn.execute("BEGIN IMMEDIATE")\n        try:\n            locked_ns = clock()\n',
        '        locked_ns = clock()\n        conn.execute("BEGIN IMMEDIATE")\n        try:\n',
        "the wait for the lock is unbounded; a clock read before it lets an "
        "assertion that expired during the wait still be spent",
        _api("TestInTransactionReverification::test_the_clock_is_read_after_the_lock_is_held"),
    ),
    Mutation(
        "A18_clock_rollback_tolerated",
        ROLE_GATEWAY,
        "    if now_ns < last_ns - CLOCK_ROLLBACK_TOLERANCE_NS:\n",
        "    if False and now_ns < last_ns - CLOCK_ROLLBACK_TOLERANCE_NS:\n",
        "winding the clock back past the high-water mark re-opens every window "
        "whose nonces have already been pruned",
        _api("TestInTransactionReverification::test_a_clock_rollback_fails_closed_503"),
    ),
    Mutation(
        "A19_permissive_base64_decoder_on_the_assertion_path",
        ROLE_GATEWAY,
        "        payload_bytes = b64url_decode_strict(encoded)\n",
        '        payload_bytes = base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))\n',
        "the permissive decoder accepts several spellings of one payload, so the "
        "signed bytes stop being a function of the wire text",
        _api("TestStrictBase64Url::test_a_smuggled_spelling_is_a_400_not_a_403"),
    ),
    Mutation(
        "A20_role_update_reactivates_a_revoked_actor",
        ROLE_GATEWAY,
        '                        "UPDATE studio_gateway_actors SET role = ?, updated_at_ns = ? "\n'
        '                        "WHERE actor_id = ? AND status = ?",\n'
        "                        (canonical, time.time_ns(), actor_id, ACTIVE_STATUS),\n",
        '                        "UPDATE studio_gateway_actors SET role = ?, status = ?, "\n'
        '                        "updated_at_ns = ? WHERE actor_id = ?",\n'
        "                        (canonical, ACTIVE_STATUS, time.time_ns(), actor_id),\n",
        "re-provisioning a role must not silently un-revoke the actor: revocation "
        "is undone only by an explicit reinstatement",
        _api(
            "TestGatewayStoreAndDirectory::test_a_role_update_never_reactivates_a_revoked_actor",
            "TestGatewayStoreAndDirectory::test_a_suspended_actor_needs_an_explicit_reactivation",
        ),
    ),
    Mutation(
        "A21_status_write_that_matched_no_row_reports_success",
        ROLE_GATEWAY,
        "            if cursor.rowcount == 0:\n",
        "            if False and cursor.rowcount == 0:\n",
        "a revocation typed against the wrong actor id must not return as though "
        "the operator's intent had been carried out",
        _api("TestGatewayStoreAndDirectory::test_revoking_an_unknown_actor_is_not_a_success"),
    ),
    Mutation(
        "A22_late_authority_recheck_removed",
        WORKBENCH_API,
        "        if identity.elevated:\n",
        "        if False and identity.elevated:\n",
        "the grant is proven when the nonce is spent, not when the passport is "
        "sealed; without the late recheck a revocation in between loses",
        _api(
            "TestInTransactionReverification::test_an_actor_revoked_mid_flight_cannot_seal_over_http"
        ),
    ),
    Mutation(
        "A23_identity_resolution_blocks_the_event_loop",
        WORKBENCH_API,
        "    identity = await asyncio.to_thread(\n        resolve_caller_identity,\n",
        "    identity = (lambda **kw: resolve_caller_identity(**kw))(\n",
        "resolution opens SQLite and can wait on another worker's write lock; on "
        "the event loop that stalls every other request this process is serving",
        _api("TestEventLoopResponsiveness::test_the_route_resolves_identity_off_the_event_loop"),
    ),
    # ---------------------------------------------------------------- #
    # A24-A26 — the 383-C auth-first round on PR #383.  FastAPI parses the
    # request body before it solves dependencies, so the shared-credential
    # check has to run ahead of it: every probe here removes one decision
    # that stands between an unauthenticated caller and the 401 that must
    # come first.
    # ---------------------------------------------------------------- #
    Mutation(
        "A24_auth_pre_check_removed_from_the_wrapper",
        AUTH_FIRST,
        "    from nexus_ai_agent.api.studio_session import require_studio_caller\n"
        "\n"
        '    require_studio_caller(request, request.headers.get("authorization"))\n',
        "    return None\n",
        "the wrapper's pre-check is the only decision that runs the credential "
        "test before FastAPI reads or parses the body; without it an "
        "unauthenticated caller's invalid JSON is answered 422 json_invalid "
        "and the 401 never happens",
        (
            f"{WB_API_TESTS}::TestAuthFirstOrdering::test_invalid_json_without_credentials_is_401",
            f"{WB_API_TESTS}::TestAuthFirstOrdering::test_invalid_json_with_wrong_bearer_is_401",
            f"{WB_API_TESTS}::TestAuthFirstOrdering::"
            "test_forbidden_extra_field_without_credentials_is_401",
        ),
    ),
    Mutation(
        "A25_pre_check_resolves_the_caller_identity",
        AUTH_FIRST,
        '    require_studio_caller(request, request.headers.get("authorization"))\n',
        "    from nexus_ai_agent.api.studio_workbench_api import (\n"
        "        resolve_caller_identity as _resolve_caller_identity,\n"
        "    )\n"
        "\n"
        "    _resolve_caller_identity(\n"
        '        header_role=request.headers.get("X-Studio-Caller-Role"),\n'
        '        role_signature=request.headers.get("X-Studio-Role-Signature"),\n'
        "    )\n",
        "the pre-check authenticates the shared credential only; resolving the "
        "caller identity spends the gateway nonce before the body has even "
        "been validated, so a request that dies at 401 or 422 burns a "
        "single-use assertion",
        (f"{WB_API_TESTS}::TestAuthFirstOrdering::test_no_side_effect_before_body_validation",),
    ),
    Mutation(
        "A26_one_body_route_left_outside_the_auth_first_set",
        WORKBENCH_API,
        '        "/api/studio/v2/workbench/execute-vertical-slice",\n',
        "",
        "the auth-first wiring is path-driven: a body-bearing POST route missing "
        "from _AUTH_FIRST_PATHS silently reverts to auth-after-body-parsing",
        (
            f"{WB_API_TESTS}::TestAuthFirstOrdering::"
            "test_every_body_bearing_post_route_is_wired_auth_first",
            f"{WB_API_TESTS}::TestAuthFirstOrdering::test_invalid_json_without_credentials_is_401",
        ),
    ),
)

WORKBENCH_MUTANTS = tuple(m for m in MUTATIONS if m.path.parent == WORKBENCH)
MEMORY_MUTANTS = tuple(m for m in MUTATIONS if m.path.parent == MEMORY)
API_MUTANTS = tuple(m for m in MUTATIONS if m.path.parent == API)

#: The campaign contract: 40 workbench probes (W01-W40), 35 memory probes
#: (M01-M38) and 26 Studio role-gateway probes (A01-A26): one hundred and one
#: distinct, uniquely identified mutation sites.
WORKBENCH_ID_COUNT = 40
MEMORY_ID_COUNT = 35
API_ID_COUNT = 26
_ID_PATTERN = re.compile(r"([WMA])(\d{2})_([a-z0-9_]+)")


def mutant_id(mutation: Mutation) -> str:
    """The stable short id of one probe (``W01``, ``M01`` ... ``A26``)."""
    return mutation.name.split("_", 1)[0]


def _family(mutation: Mutation) -> str:
    if mutation.path.parent == WORKBENCH:
        return "W"
    if mutation.path.parent == API:
        return "A"
    if mutation.path.parent == MEMORY:
        return "M"
    return "?"


def audit_mutant_ids() -> list[str]:
    """Fail closed unless every probe has one unique, well-formed, in-family id.

    A mutation campaign is only evidence when each probe attacks a *different*
    site: a duplicated id hides one probe behind another, a duplicated anchor
    mutates the same line twice, and a workbench probe wearing a memory id
    mislabels which layer lost its guard.
    """
    problems: list[str] = []
    identifiers = [mutant_id(mutation) for mutation in MUTATIONS]
    expected_total = WORKBENCH_ID_COUNT + MEMORY_ID_COUNT + API_ID_COUNT
    if len(MUTATIONS) != expected_total:
        problems.append(f"campaign ships {len(MUTATIONS)} probes, expected {expected_total}")
    if len(WORKBENCH_MUTANTS) != WORKBENCH_ID_COUNT:
        problems.append(f"workbench probes: {len(WORKBENCH_MUTANTS)} (expected 40)")
    if len(MEMORY_MUTANTS) != MEMORY_ID_COUNT:
        problems.append(f"memory probes: {len(MEMORY_MUTANTS)} (expected 35)")
    if len(API_MUTANTS) != API_ID_COUNT:
        problems.append(f"role-gateway probes: {len(API_MUTANTS)} (expected 26)")
    duplicated_ids = sorted({name for name in identifiers if identifiers.count(name) > 1})
    if duplicated_ids:
        problems.append(f"duplicated mutant ids: {duplicated_ids}")
    for mutation in MUTATIONS:
        match = _ID_PATTERN.fullmatch(mutation.name)
        if match is None:
            problems.append(f"{mutation.name}: name is not '<ID>_<snake_case_probe>'")
            continue
        if match.group(1) != _family(mutation):
            problems.append(f"{mutation.name}: {match.group(1)} id on a {_family(mutation)} module")
    anchors = [(str(mutation.path), mutation.old) for mutation in MUTATIONS]
    if len(set(anchors)) != len(anchors):
        problems.append("two probes target the same anchor in the same file")
    return problems


def anchor_line(mutation: Mutation) -> int:
    """1-based line the anchor starts on in the *current* tree.

    The evidence record cites every probe by ``file:line`` as well as by text:
    a reviewer can jump straight to the guard being attacked, and a drift in
    line numbers after a refactor is visible instead of silent.
    """
    text = mutation.path.read_text(encoding="utf-8")
    offset = text.find(mutation.old)
    if offset < 0:
        raise SystemExit(f"{mutation.name}: anchor no longer occurs in {mutation.path.name}")
    return text.count("\n", 0, offset) + 1


def print_anchor_table() -> None:
    """Print every probe with the line number of its anchor."""
    print(f"{'#':>3}  {'id':<4} {'anchor':<44} {'probe':<52} expected node")
    for index, mutation in enumerate(MUTATIONS, 1):
        location = f"{mutation.path.name}:{anchor_line(mutation)}"
        print(
            f"{index:3d}  {mutant_id(mutation):<4} {location:<44} "
            f"{mutation.name:<52} {mutation.expected_node_ids[0]}"
        )
    print(
        f"{len(MUTATIONS)} anchors across {len({anchor_line(m) for m in MUTATIONS})} distinct lines"
    )


def print_mutant_table() -> None:
    """Print every probe: ordinal, id, mutated module, probe name, expected node."""
    print(f"{'#':>3}  {'id':<4} {'module':<26} {'probe':<52} expected node")
    for index, mutation in enumerate(MUTATIONS, 1):
        print(
            f"{index:3d}  {mutant_id(mutation):<4} {mutation.path.name:<26} "
            f"{mutation.name:<52} {mutation.expected_node_ids[0]}"
        )
    print(
        f"{len(MUTATIONS)} unique mutant ids: "
        f"{', '.join(mutant_id(mutation) for mutation in MUTATIONS)}"
    )


#: Every suite the campaign must leave green.
SUITES: tuple[str, ...] = (
    f"{WB_TESTS}/test_timeline_calculus.py",
    f"{WB_TESTS}/test_media_viewer_geometry.py",
    f"{WB_TESTS}/test_revision_comparator.py",
    f"{WB_TESTS}/test_workbench_orchestrator.py",
    f"{WB_TESTS}/test_workbench_edge_cases.py",
    f"{WB_TESTS}/test_workbench_semantic_hardening.py",
    f"{WB_TESTS}/test_scientific_engine_bridge_failures.py",
    f"{MEM_TESTS}/test_causal_graph.py",
    f"{MEM_TESTS}/test_causal_store.py",
    f"{MEM_TESTS}/test_counterfactual_engine.py",
    f"{MEM_TESTS}/test_lineage_reconciler.py",
    f"{MEM_TESTS}/test_strategy_memory.py",
    f"{MEM_TESTS}/test_sequential_inference.py",
    f"{MEM_TESTS}/test_evaluation_harness.py",
    f"{MEM_TESTS}/test_memory_edge_cases.py",
    GATEWAY_TESTS,
    WB_API_TESTS,
)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _purge_bytecode_cache(source_path: Path) -> None:
    """Drop every cached bytecode artefact for ``source_path``.

    A ``.pyc`` is validated against the source's size and its mtime truncated to
    whole seconds, so an equal-byte-length mutation written in the same second
    as the last compile can be shadowed by the cached bytecode.
    """
    try:
        cache_path: Path | None = Path(importlib.util.cache_from_source(str(source_path)))
    except (NotImplementedError, ValueError):  # pragma: no cover - exotic loaders
        cache_path = None
    if cache_path is not None:
        cache_path.unlink(missing_ok=True)
    pycache = source_path.parent / "__pycache__"
    if pycache.is_dir():
        for stale in pycache.glob(f"{source_path.stem}.*.pyc"):
            stale.unlink(missing_ok=True)
    importlib.invalidate_caches()


def _run_pytest(args: list[str]) -> subprocess.CompletedProcess[str]:
    """Run pytest against the tree under mutation -- not against site-packages.

    The project is installed editable, so an isolated worktree (which is how CI
    runs every mutation job) would import the *other* checkout's bytes.  Pinning
    ``PYTHONPATH`` to this tree is what makes the campaign measure the mutation.
    """
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(
        [sys.executable, "-B", "-m", "pytest", "-q", "--no-header", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


_FAILED_RE = re.compile(r"FAILED\s+(\S+)")


def _is_valid_kill(
    result: subprocess.CompletedProcess[str], expected_node_ids: tuple[str, ...]
) -> tuple[bool, str]:
    """The five-condition VALID_KILL rule (anchor count/parse handled by caller)."""
    output = (result.stdout or "") + (result.stderr or "")
    if result.returncode != 1:
        return False, f"pytest exit code {result.returncode} (not 1)"
    lowered = output.lower()
    for marker in (
        "internalerror",
        "importerror",
        "modulenotfounderror",
        "syntaxerror",
        "indentationerror",
        "collected 0 items",
        "no tests ran",
    ):
        if marker in lowered:
            return False, f"infrastructure failure in output ({marker})"
    failed_nodes = {
        match.group(1)
        for match in (_FAILED_RE.search(line) for line in output.splitlines())
        if match
    }
    # A node id may name a whole class (``suite.py::TestThing``), which pytest
    # reports as its individual methods, or a parametrized test, which pytest
    # reports as ``...::test_x[case]``.  Both prefix forms keep class-level and
    # parametrized declarations honest without accepting a *different* test.
    if not any(
        failed == node or failed.startswith(f"{node}::") or failed.startswith(f"{node}[")
        for node in expected_node_ids
        for failed in failed_nodes
    ):
        return False, f"none of the expected node IDs failed (failed: {sorted(failed_nodes)})"
    has_assertion = "AssertionError" in output or "assert " in output
    has_raised = bool(re.search(r"^E\s+[\w.]*(?:Error|Exception|Failure)\b", output, re.M))
    if not (has_assertion or has_raised or "Failed:" in output):
        return False, "no valid failure effect in output (no assertion, no raised exception)"
    return True, ""


def _verify_anchors() -> int:
    """Static pre-flight: unique ids, then every anchor occurs exactly once."""
    problems: list[str] = audit_mutant_ids()
    for mutation in MUTATIONS:
        text = mutation.path.read_text(encoding="utf-8")
        count = text.count(mutation.old)
        if count != 1:
            problems.append(f"{mutation.name}: anchor occurs {count} times")
            continue
        try:
            ast.parse(text.replace(mutation.old, mutation.new, 1))
        except SyntaxError as exc:
            problems.append(f"{mutation.name}: mutant does not parse ({exc})")
        if mutation.old == mutation.new:
            problems.append(f"{mutation.name}: mutant is identical to its anchor")
    for problem in problems:
        print(f"  DRIFT {problem}")
    print(
        f"workbench mutants: {len(WORKBENCH_MUTANTS)}; "
        f"memory mutants: {len(MEMORY_MUTANTS)}; "
        f"role-gateway mutants: {len(API_MUTANTS)}; total: {len(MUTATIONS)}"
    )
    if problems:
        print(f"{len(problems)} anchor problem(s)", file=sys.stderr)
        return 1
    print("all anchors occur exactly once and every mutant parses")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument(
        "--anchors",
        action="store_true",
        help="print every probe with the file:line of its anchor, then exit",
    )
    args = parser.parse_args()
    id_problems = audit_mutant_ids()
    if id_problems:
        for problem in id_problems:
            print(f"  ID DRIFT {problem}", file=sys.stderr)
        return 5
    if args.anchors:
        print_anchor_table()
        return 0
    if args.verify:
        return _verify_anchors()
    if args.list:
        print_mutant_table()
        print()
        for mutation in MUTATIONS:
            print(f"{mutation.name}  - {mutation.why}")
        return 0

    # Pre-flight: purge every target's cache, then require the suites green.
    for target in sorted({mutation.path for mutation in MUTATIONS}):
        _purge_bytecode_cache(target)
    for suite in SUITES:
        if _run_pytest([suite]).returncode != 0:
            print(f"FATAL: suite {suite} is not green before mutation testing", file=sys.stderr)
            return 2

    killed = 0
    survivors: list[str] = []
    for mutation in MUTATIONS:
        path = mutation.path
        original_bytes = path.read_bytes()
        original_digest = _sha256_bytes(original_bytes)
        original_text = original_bytes.decode("utf-8")
        anchor_count = original_text.count(mutation.old)
        if anchor_count != 1:
            print(f"  SKIP {mutation.name}: anchor occurs {anchor_count} times")
            survivors.append(f"{mutation.name} (anchor mismatch)")
            continue
        mutated = original_text.replace(mutation.old, mutation.new, 1)
        try:
            ast.parse(mutated)
        except SyntaxError as exc:
            print(f"  SKIP {mutation.name}: mutation does not parse ({exc})")
            survivors.append(f"{mutation.name} (parse failure)")
            continue
        restore_failed: str | None = None
        try:
            path.write_bytes(mutated.encode("utf-8"))
            _purge_bytecode_cache(path)
            result = _run_pytest(list(mutation.expected_node_ids))
            ok, reason = _is_valid_kill(result, mutation.expected_node_ids)
            if ok:
                killed += 1
                print(f"  VALID_KILL {mutation.name}")
            else:
                survivors.append(f"{mutation.name} ({reason})")
                print(f"  SURVIVED {mutation.name}: {reason}")
        finally:
            path.write_bytes(original_bytes)
            _purge_bytecode_cache(path)
            if _sha256_bytes(path.read_bytes()) != original_digest:
                restore_failed = mutation.name
        if restore_failed is not None:
            print(f"  FATAL: file not restored for {restore_failed}", file=sys.stderr)
            return 4

    for suite in SUITES:
        if _run_pytest([suite]).returncode != 0:
            print("FATAL: suite still red after restore", file=sys.stderr)
            return 3

    total = len(MUTATIONS)
    print()
    print_mutant_table()
    print(f"\n{killed}/{total} mutants killed (VALID_KILL)")
    if survivors:
        print(f"survivors: {', '.join(survivors)}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
