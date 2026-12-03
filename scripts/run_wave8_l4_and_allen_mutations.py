#!/usr/bin/env python3
# ruff: noqa: E501
"""Wave 8 — L4 Canary/Replay, Allen Algebra & D0..D12 Certification Mutation Campaign (M01..M110).

One hundred ten surgical, AST-validated source mutations across all nine Wave 8 & Studio
certification/editorial modules, staged exclusively in an external ``tempfile.TemporaryDirectory``
outside the repository worktree (R5):

======================  ====================================================================
M01..M12  (12)          ``verification/l4_canary_and_replay/deterministic_replay_oracle.py``
M13..M24  (12)          ``verification/l4_canary_and_replay/wald_sprt_canary_gate.py``
M25..M36  (12)          ``verification/l4_canary_and_replay/universal_operation_surface_contract.py``
M37..M48  (12)          ``verification/l4_canary_and_replay/l4_certification_orchestrator.py``
M49..M60  (12)          ``creative/editorial_interval_algebra/allen_interval_algebra.py``
M61..M72  (12)          ``creative/editorial_interval_algebra/nonlinear_trim_calculus.py``
M73..M85  (13)          D0..D12 forensic hardening across the 6 core modules + Studio APIs
M86..M93  (8)           F1..F4, F7, F8 (external keyring, keyed HMAC chain, 422, D6/D7/D12)
M94..M95  (2)           TRUTH030 fail-closed keyring ``created_at_num``/``created_at_den`` parsing
M96..M97  (2)           ``_strict_float`` overflow/bool discipline + D6 AST isolation
M98       (1)           unified ``422 UNKNOWN_OPERATION`` across all three L4 write routes
M99       (1)           ``/readiness`` & ledger-path hardening (fixed 503, no path leak)
M100..M101 (2)         ``401`` before body parsing + NUL-free identifiers
M102..M105 (4)         producer-signed canary telemetry + one folding rule
M106..M108 (3)         case-insensitive actor identity / dual-control integrity
M109..M110 (2)         reviewable dual-control approvals (payload echo, not a digest)
======================  ====================================================================

Bytecode & C-Extension Discipline (Constitutional Invariant 5):
1. ``sys.dont_write_bytecode = True`` at process startup;
2. ``os.environ["PYTHONDONTWRITEBYTECODE"] = "1"`` propagated to every test invocation;
3. Recursive ``.pyc`` purge across ``__pycache__`` plus ``importlib.invalidate_caches()``
   before *and* after every mutation;
4. C-extension modules (``numpy``, ``scipy``, ``cryptography``, ``pydantic_core``) are
   never evicted from ``sys.modules`` during in-process runs, while Wave 8 pure-Python
   modules and test modules are evicted cleanly so every mutant is imported from source;
5. Every mutant is verified with ``ast.parse`` prior to execution so syntax errors can
   never be miscounted as kills, and ``VALID_KILL`` requires ``pytest`` exit code ``1``
   (``TESTS_FAILED``);
6. Original bytes are restored inside ``finally`` and re-verified by SHA-256 and
   ``git diff`` parity against the pre-campaign snapshot.

Usage::

    python scripts/run_wave8_l4_and_allen_mutations.py
    python scripts/run_wave8_l4_and_allen_mutations.py --only M01 --only M49
    python scripts/run_wave8_l4_and_allen_mutations.py --subprocess
    python scripts/run_wave8_l4_and_allen_mutations.py --list
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import importlib
import io
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

sys.dont_write_bytecode = True
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"

REPO = Path(__file__).resolve().parents[1]
_REPO_SRC = str(REPO / "src")
_REPO_STR = str(REPO)
# Strip any competing editable-install checkout src paths so detached CI worktrees
# always import the staged mutated bytes rather than the main checkout.
sys.path[:] = [
    entry
    for entry in sys.path
    if not (
        entry not in (_REPO_SRC, _REPO_STR)
        and (Path(entry) / "nexus_ai_agent" / "__init__.py").is_file()
    )
]
if _REPO_SRC in sys.path:
    sys.path.remove(_REPO_SRC)
if _REPO_STR in sys.path:
    sys.path.remove(_REPO_STR)
sys.path.insert(0, _REPO_STR)
sys.path.insert(0, _REPO_SRC)
os.environ["PYTHONPATH"] = _REPO_SRC + os.pathsep + _REPO_STR

ORACLE = (
    REPO / "src/nexus_ai_agent/verification/l4_canary_and_replay/deterministic_replay_oracle.py"
)
CANARY = REPO / "src/nexus_ai_agent/verification/l4_canary_and_replay/wald_sprt_canary_gate.py"
CONTRACT = (
    REPO
    / "src/nexus_ai_agent/verification/l4_canary_and_replay/universal_operation_surface_contract.py"
)
ORCH = (
    REPO / "src/nexus_ai_agent/verification/l4_canary_and_replay/l4_certification_orchestrator.py"
)
VERIFIER = REPO / "src/nexus_ai_agent/verification/l4_canary_and_replay/independent_l4_verifier.py"
ALLEN = REPO / "src/nexus_ai_agent/creative/editorial_interval_algebra/allen_interval_algebra.py"
TRIM = REPO / "src/nexus_ai_agent/creative/editorial_interval_algebra/nonlinear_trim_calculus.py"
L4_API = REPO / "src/nexus_ai_agent/api/studio_l4_certification_api.py"
TRIM_API = REPO / "src/nexus_ai_agent/api/studio_editorial_trim_api.py"

ALL_TARGET_MODULES: tuple[Path, ...] = (
    ORACLE,
    CANARY,
    CONTRACT,
    ORCH,
    VERIFIER,
    ALLEN,
    TRIM,
    L4_API,
    TRIM_API,
)

ORACLE_T = "tests/verification/l4_canary_and_replay/test_deterministic_replay_oracle.py::"
CANARY_T = "tests/verification/l4_canary_and_replay/test_wald_sprt_canary_gate.py::"
CONTRACT_T = (
    "tests/verification/l4_canary_and_replay/test_universal_operation_surface_contract.py::"
)
ORCH_T = "tests/verification/l4_canary_and_replay/test_l4_certification_orchestrator.py::"
HARDENING_T = (
    "tests/verification/l4_canary_and_replay/test_certification_plane_d0_d12_hardening.py::"
)
F1_F2_T = "tests/verification/l4_canary_and_replay/test_f1_f2_keyring_and_keyed_chain.py::"
F3_T = "tests/verification/l4_canary_and_replay/test_f3_unknown_operation_and_precedence.py::"
F7_F8_T = "tests/verification/l4_canary_and_replay/test_f7_f8_d1_d12_complete_proof.py::"
W1_T = "tests/verification/l4_canary_and_replay/test_w1_truth030_fail_closed.py::"
W2_T = "tests/verification/l4_canary_and_replay/test_w2_strict_float_and_verifier_isolation.py::"
W3_T = "tests/verification/l4_canary_and_replay/test_w3_unknown_operation_all_routes.py::"
W4_T = "tests/verification/l4_canary_and_replay/test_w4_readiness_and_ledger_path.py::"
W5_T = "tests/verification/l4_canary_and_replay/test_w5_auth_before_body_parsing.py::"
W6_T = "tests/verification/l4_canary_and_replay/test_w6_signed_canary_telemetry.py::"
W7_T = "tests/verification/l4_canary_and_replay/test_w7_actor_identity_casefold.py::"
W8_T = "tests/verification/l4_canary_and_replay/test_w8_approval_review_visibility.py::"
ALLEN_T = "tests/creative/editorial_interval_algebra/test_allen_interval_algebra.py::"
TRIM_T = "tests/creative/editorial_interval_algebra/test_nonlinear_trim_calculus_and_api.py::"

_EVICT_PREFIXES: tuple[str, ...] = (
    "nexus_ai_agent.verification.l4_canary_and_replay",
    "nexus_ai_agent.creative.editorial_interval_algebra",
    "nexus_ai_agent.api.studio_l4_certification_api",
    "nexus_ai_agent.api.studio_editorial_trim_api",
    "nexus_ai_agent.api.studio_web",
    "tests.verification.l4_canary_and_replay",
    "tests.creative.editorial_interval_algebra",
    "test_deterministic_replay_oracle",
    "test_wald_sprt_canary_gate",
    "test_universal_operation_surface_contract",
    "test_l4_certification_orchestrator",
    "test_certification_plane_d0_d12_hardening",
    "test_f1_f2_keyring_and_keyed_chain",
    "test_f3_unknown_operation_and_precedence",
    "test_f7_f8_d1_d12_complete_proof",
    "test_w1_truth030_fail_closed",
    "test_w2_strict_float_and_verifier_isolation",
    "test_w3_unknown_operation_all_routes",
    "test_w4_readiness_and_ledger_path",
    "test_w5_auth_before_body_parsing",
    "test_w6_signed_canary_telemetry",
    "test_w7_actor_identity_casefold",
    "test_w8_approval_review_visibility",
    "test_wave8_branch_closure",
    "test_allen_interval_algebra",
    "test_nonlinear_trim_calculus_and_api",
)

PYTEST_ARGS: tuple[str, ...] = (
    "-q",
    "-p",
    "no:warnings",
    "-p",
    "no:cacheprovider",
    "-p",
    "no:cov",
    "--tb=no",
)

_FAILED_LINE = re.compile(r"^FAILED ", re.MULTILINE)
_INFRA_TOKENS: tuple[str, ...] = (
    "ERROR collecting",
    "SyntaxError",
    "ImportError: cannot load module more than once",
    "INTERNALERROR",
    "collected 0 items",
    "no tests ran",
)
TEST_TIMEOUT_S = 180


@dataclass(frozen=True)
class Mutant:
    """One surgical AST-validated source mutation and the tests that must kill it."""

    mutant_id: str
    module: Path
    anchor: str
    replacement: str
    tests: tuple[str, ...]
    property_broken: str


MUTANTS: tuple[Mutant, ...] = (
    # ================================================================== #
    # M01..M12 — deterministic_replay_oracle.py (12 mutants)
    # ================================================================== #
    Mutant(
        "M01",
        ORACLE,
        "    if isinstance(value, bool) or not isinstance(value, (int, float)):\n",
        "    if not isinstance(value, (int, float)):\n",
        (f"{ORACLE_T}test_kahan_neumaier_sum_prevents_catastrophic_cancellation",),
        "bool values silently accepted as finite floats in numerical summation",
    ),
    Mutant(
        "M02",
        ORACLE,
        '    if not math.isfinite(result):\n        raise ValueError(f"{name} must be finite, got {value!r}")\n',
        '    if math.isnan(result) and False:\n        raise ValueError(f"{name} must be finite, got {value!r}")\n',
        (f"{ORACLE_T}test_kahan_neumaier_sum_prevents_catastrophic_cancellation",),
        "NaN/Inf floats bypass _validate_finite_float fail-closed check",
    ),
    Mutant(
        "M03",
        ORACLE,
        "    return total + compensation\n",
        "    return total - compensation\n",
        (f"{ORACLE_T}test_kahan_neumaier_sum_prevents_catastrophic_cancellation",),
        "Kahan-Neumaier compensation sign inverted, causing cancellation error",
    ),
    Mutant(
        "M04",
        ORACLE,
        "    variance = max(0.0, m2 / float(count - ddof_int))\n",
        "    variance = max(0.0, m2 / float(count + 1))\n",
        (f"{ORACLE_T}test_welford_variance_and_std_numerical_properties",),
        "Welford Bessel denominator corrupted so unbiased sample variance is wrong",
    ),
    Mutant(
        "M05",
        ORACLE,
        "    virtual_index = prob * float(n - 1)\n",
        "    virtual_index = prob * float(n)\n",
        (f"{ORACLE_T}test_order_statistic_harrell_davis_and_incomplete_beta",),
        "Hyndman-Fan Type 7 order-statistic virtual index off by one",
    ),
    Mutant(
        "M06",
        ORACLE,
        "    if n < 5:\n        return order_statistic_quantile(checked, prob)\n",
        "    if n < 100:\n        return checked[0]\n",
        (f"{ORACLE_T}test_order_statistic_harrell_davis_and_incomplete_beta",),
        "Harrell-Davis beta-weighted quantile bypassed for n >= 5",
    ),
    Mutant(
        "M07",
        ORACLE,
        "        use_hd = len(latencies_ms) >= 5\n",
        "        use_hd = len(latencies_ms) >= 999\n",
        (f"{ORACLE_T}test_replay_oracle_proves_determinism_for_k3_and_k5_with_harrell_davis",),
        "Replay oracle fails to switch to harrell_davis estimator when K >= 5",
    ),
    Mutant(
        "M08",
        ORACLE,
        "        elif trials_n < self._min_required_trials:\n            verdict = DeterministicReplayVerdict.INSUFFICIENT_TRIALS\n",
        "        elif trials_n < 1:\n            verdict = DeterministicReplayVerdict.INSUFFICIENT_TRIALS\n",
        (f"{ORACLE_T}test_replay_oracle_insufficient_trials_drift_and_execution_failure",),
        "K < 3 replay runs falsely promoted to PROVEN_DETERMINISTIC",
    ),
    Mutant(
        "M09",
        ORACLE,
        "        elif len(unique_out) > 1:\n            verdict = DeterministicReplayVerdict.NONDETERMINISTIC_ARTIFACT_DRIFT\n",
        "        elif len(unique_out) > 999:\n            verdict = DeterministicReplayVerdict.NONDETERMINISTIC_ARTIFACT_DRIFT\n",
        (f"{ORACLE_T}test_replay_oracle_insufficient_trials_drift_and_execution_failure",),
        "divergent output artifact SHA-256 digests across trials go undetected",
    ),
    Mutant(
        "M10",
        ORACLE,
        "        elif len(unique_rec) > 1:\n            verdict = DeterministicReplayVerdict.NONDETERMINISTIC_RECEIPT_DRIFT\n",
        "        elif len(unique_rec) > 999:\n            verdict = DeterministicReplayVerdict.NONDETERMINISTIC_RECEIPT_DRIFT\n",
        (f"{ORACLE_T}test_replay_oracle_insufficient_trials_drift_and_execution_failure",),
        "divergent JCS receipt SHA-256 digests across trials go undetected",
    ),
    Mutant(
        "M11",
        ORACLE,
        "        if any_failed:\n            verdict = DeterministicReplayVerdict.EXECUTION_FAILURE\n",
        "        if any_failed and False:\n            verdict = DeterministicReplayVerdict.EXECUTION_FAILURE\n",
        (f"{ORACLE_T}test_replay_oracle_insufficient_trials_drift_and_execution_failure",),
        "trial exceptions swallowed instead of returning EXECUTION_FAILURE",
    ),
    Mutant(
        "M12",
        ORACLE,
        "    if isinstance(value, bool) or not isinstance(value, int):\n",
        "    if not isinstance(value, int):\n",
        (f"{ORACLE_T}test_replay_report_and_measurement_defensive_validators",),
        "boolean trial_index/ddof accepted as integer in replay validators",
    ),
    # ================================================================== #
    # M13..M24 — wald_sprt_canary_gate.py (12 mutants)
    # ================================================================== #
    Mutant(
        "M13",
        CANARY,
        '        if not (0.0 < p0_v < p1_v < 1.0):\n            raise ValueError("Wald SPRT requires 0 < p0 < p1 < 1")\n',
        '        if not (0.0 < p0_v <= 1.0 and 0.0 < p1_v <= 1.0):\n            raise ValueError("Wald SPRT requires 0 < p0 < p1 < 1")\n',
        (f"{CANARY_T}test_wald_sprt_config_and_input_validation_errors",),
        "WaldSPRTConfig accepts inverted p0 >= p1 hypotheses",
    ),
    Mutant(
        "M14",
        CANARY,
        "        return math.log((1.0 - self.beta) / self.alpha)\n",
        "        return math.log((1.0 - self.beta) * self.alpha)\n",
        (f"{CANARY_T}test_wald_sprt_thresholds_and_exact_log_likelihood_decisions",),
        "Wald upper stopping boundary A = ln((1 - beta)/alpha) corrupted",
    ),
    Mutant(
        "M15",
        CANARY,
        "        return math.log(self.beta / (1.0 - self.alpha))\n",
        "        return math.log((1.0 - self.alpha) / self.beta)\n",
        (f"{CANARY_T}test_wald_sprt_thresholds_and_exact_log_likelihood_decisions",),
        "Wald lower stopping boundary B = ln(beta/(1 - alpha)) sign-inverted",
    ),
    Mutant(
        "M16",
        CANARY,
        "    elif llr <= boundary_b and n >= cfg.min_observations:\n        decision = CanaryDecision.PROMOTE_CANARY\n",
        "    elif llr <= boundary_b:\n        decision = CanaryDecision.PROMOTE_CANARY\n",
        (f"{CANARY_T}test_wald_sprt_thresholds_and_exact_log_likelihood_decisions",),
        "Wald SPRT promotes canary before min_observations floor is reached",
    ),
    Mutant(
        "M17",
        CANARY,
        "        if step.decision != CanaryDecision.CONTINUE_SAMPLING_INSUFFICIENT_EVIDENCE:\n            return step\n",
        "        if step.decision == CanaryDecision.PROMOTE_CANARY and False:\n            return step\n",
        (f"{CANARY_T}test_wald_sprt_sequential_stream_early_stopping",),
        "sequential SPRT stream fails to stop early upon crossing boundary A or B",
    ),
    Mutant(
        "M18",
        CANARY,
        "            cdf_diff = abs(float(i) / float(n) - float(j) / float(m))\n            area_terms.append(cdf_diff * dt)\n",
        "            cdf_diff = abs(float(i) / float(n) - float(j) / float(m))\n            area_terms.append(cdf_diff)\n",
        (f"{CANARY_T}test_wasserstein_1_metric_axioms_and_translation_invariance",),
        "Wasserstein-1 integral omits knot width dt, violating translation shift c",
    ),
    Mutant(
        "M19",
        CANARY,
        "    c_alpha = math.sqrt(-0.5 * math.log(alpha_v / 2.0))\n",
        "    c_alpha = math.sqrt(-0.05 * math.log(alpha_v / 2.0))\n",
        (f"{CANARY_T}test_kolmogorov_smirnov_two_sample_statistic_and_critical_values",),
        "Smirnov two-sample critical coefficient c(alpha) scaled down erroneously",
    ),
    Mutant(
        "M20",
        CANARY,
        "    insufficient = len(xs) < min_n or len(ys) < min_n\n",
        "    insufficient = False\n",
        (f"{CANARY_T}test_latency_shift_burn_rate_and_integrated_canary_gate",),
        "under-sampled latency arrays bypass min_latency_samples hold guard",
    ),
    Mutant(
        "M21",
        CANARY,
        "    regression = canary_slower and (rel_shift > max_rel or ks.rejected_null)\n",
        "    regression = False\n",
        (f"{CANARY_T}test_latency_shift_burn_rate_and_integrated_canary_gate",),
        "severe latency distribution shift fails to flag regression_detected",
    ),
    Mutant(
        "M22",
        CANARY,
        "        if slo_state in (\n            SLOState.CRITICAL_PAGE_BURN.value,\n            SLOState.BUDGET_EXHAUSTED_FREEZE.value,\n        ):\n            abort = True\n",
        "        if slo_state in (\n            SLOState.CRITICAL_PAGE_BURN.value,\n            SLOState.BUDGET_EXHAUSTED_FREEZE.value,\n        ):\n            abort = False\n",
        (f"{CANARY_T}test_latency_shift_burn_rate_and_integrated_canary_gate",),
        "critical multi-window SLO burn no longer aborts canary deployment",
    ),
    Mutant(
        "M23",
        CANARY,
        '        elif slo_state == SLOState.WARNING_BURN.value:\n            hold = True\n            reasons.append("SLO_BURN_WARNING")\n',
        "        elif slo_state == SLOState.WARNING_BURN.value:\n            hold = False\n",
        (f"{CANARY_T}test_canary_gate_defensive_validators_and_edge_branches",),
        "SLO warning burn fails to hold canary promotion and omits SLO_BURN_WARNING",
    ),
    Mutant(
        "M24",
        CANARY,
        '        if gum_state == "VIOLATED":\n            abort = True\n            reasons.append("PROOF_ENGINE_GUM_VIOLATED")\n',
        '        if gum_state == "VIOLATED":\n            abort = False\n',
        (f"{CANARY_T}test_canary_gate_defensive_validators_and_edge_branches",),
        "l4_proof_engine GUM latency violation fails to abort canary",
    ),
    # ================================================================== #
    # M25..M36 — universal_operation_surface_contract.py (12 mutants)
    # ================================================================== #
    Mutant(
        "M25",
        CONTRACT,
        "            if op_id in certified_set:\n                tier = OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED\n",
        "            if True:\n                tier = OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED\n",
        (f"{CONTRACT_T}test_live_runtime_registry_binding_covers_91_operations",),
        "uncertified operations falsely assigned L4_CANARY_REPLAY_CERTIFIED by default",
    ),
    Mutant(
        "M26",
        CONTRACT,
        '            forbids_extra = bool(model_cfg.get("extra") == "forbid")\n',
        "            forbids_extra = False\n",
        (f"{CONTRACT_T}test_validate_payload_fail_closed_error_codes_and_l4_promotion",),
        "Pydantic extra='forbid' discipline disabled across all surface contracts",
    ),
    Mutant(
        "M27",
        CONTRACT,
        "            if op_id in promoted:\n                updated[op_id] = replace(\n                    contract,\n                    maturity_tier=OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED,\n                )\n",
        "            if op_id in promoted and False:\n                updated[op_id] = replace(\n                    contract,\n                    maturity_tier=OperationMaturityTier.L4_CANARY_REPLAY_CERTIFIED,\n                )\n",
        (f"{CONTRACT_T}test_validate_payload_fail_closed_error_codes_and_l4_promotion",),
        "with_certified_operations fails to promote certified operations to L4",
    ),
    Mutant(
        "M28",
        CONTRACT,
        '        envelope = {\n            "actor_id": actor_id,\n            "idempotency_scope": scope,\n            "operation_id": operation_id,\n            "payload": dict(payload),\n        }\n',
        '        envelope = {\n            "idempotency_scope": scope,\n            "operation_id": operation_id,\n            "payload": dict(payload),\n        }\n',
        (f"{CONTRACT_T}test_idempotency_key_jcs_invariance_and_validation",),
        "idempotency key omits actor_id, causing cross-actor idempotency collisions",
    ),
    Mutant(
        "M29",
        CONTRACT,
        '        envelope = {\n            "actor_id": actor_id,\n            "idempotency_scope": scope,\n            "operation_id": operation_id,\n',
        '        envelope = {\n            "actor_id": actor_id,\n            "idempotency_scope": "constant",\n            "operation_id": "constant",\n',
        (f"{CONTRACT_T}test_idempotency_key_jcs_invariance_and_validation",),
        "idempotency key omits operation_id domain separation",
    ),
    Mutant(
        "M30",
        CONTRACT,
        "        if not isinstance(actor_id, str) or not actor_id.strip():\n            return ContractValidationReceipt(\n",
        "        if not isinstance(actor_id, str):\n            return ContractValidationReceipt(\n",
        (f"{CONTRACT_T}test_validate_payload_fail_closed_error_codes_and_l4_promotion",),
        "whitespace-only actor_id bypasses INVALID_ACTOR_ID fail-closed check",
    ),
    Mutant(
        "M31",
        CONTRACT,
        "        if operation_id not in self._contracts:\n            return ContractValidationReceipt(\n",
        "        if False:\n            return ContractValidationReceipt(\n",
        (f"{CONTRACT_T}test_validate_payload_fail_closed_error_codes_and_l4_promotion",),
        "unregistered operation_id bypasses UNKNOWN_OPERATION rejection",
    ),
    Mutant(
        "M32",
        CONTRACT,
        "        if not isinstance(payload, Mapping):\n            return ContractValidationReceipt(\n",
        "        if False:\n            return ContractValidationReceipt(\n",
        (f"{CONTRACT_T}test_validate_payload_fail_closed_error_codes_and_l4_promotion",),
        "non-mapping payload bypasses NON_MAPPING_PAYLOAD contract error",
    ),
    Mutant(
        "M33",
        CONTRACT,
        "        if non_finite is not None:\n            return ContractValidationReceipt(\n",
        "        if non_finite is not None and False:\n            return ContractValidationReceipt(\n",
        (f"{CONTRACT_T}test_validate_payload_fail_closed_error_codes_and_l4_promotion",),
        "NaN/Inf payload values bypass NON_FINITE_NUMERIC_VALUE contract error",
    ),
    Mutant(
        "M34",
        CONTRACT,
        "        missing = sorted(set(contract.required_fields) - present_keys)\n        if missing:\n",
        "        missing = sorted(set(contract.required_fields) - present_keys)\n        if missing and False:\n",
        (f"{CONTRACT_T}test_validate_payload_fail_closed_error_codes_and_l4_promotion",),
        "missing required fields accepted instead of returning MISSING_REQUIRED_FIELDS",
    ),
    Mutant(
        "M35",
        CONTRACT,
        "        if contract.forbids_extra and contract.allowed_fields:\n            extras = sorted(present_keys - set(contract.allowed_fields))\n            if extras:\n",
        "        if contract.forbids_extra and contract.allowed_fields:\n            extras = sorted(present_keys - set(contract.allowed_fields))\n            if extras and False:\n",
        (f"{CONTRACT_T}test_validate_payload_fail_closed_error_codes_and_l4_promotion",),
        "unexpected extra payload fields bypass UNEXPECTED_EXTRA_FIELDS rejection",
    ),
    Mutant(
        "M36",
        CONTRACT,
        "        if strict_pydantic and operation_id in self._input_models:\n",
        "        if False and strict_pydantic and operation_id in self._input_models:\n",
        (f"{CONTRACT_T}test_validate_payload_fail_closed_error_codes_and_l4_promotion",),
        "strict Pydantic model validation bypassed when strict_pydantic=True",
    ),
    # ================================================================== #
    # M37..M48 — l4_certification_orchestrator.py (12 mutants)
    # ================================================================== #
    Mutant(
        "M37",
        ORCH,
        '        if (\n            self.execution_tier == "DETERMINISTIC_CANARY_REPLAY"\n            and self.live_multi_region_cluster_verified\n        ):\n            raise ValueError(\n',
        "        if False:\n            raise ValueError(\n",
        (f"{ORCH_T}test_honest_non_promotion_when_trials_or_canary_evidence_insufficient",),
        "DETERMINISTIC_CANARY_REPLAY allowed to spoof live_multi_region_cluster_verified=True",
    ),
    Mutant(
        "M38",
        ORCH,
        "    if not hmac.compare_digest(digest_hex, bundle.bundle_jcs_sha256):\n        return False\n",
        "    if not hmac.compare_digest(digest_hex, bundle.bundle_jcs_sha256) and False:\n        return False\n",
        (
            f"{ORCH_T}test_full_l4_certification_cryptographic_bundle_golden_workflow_and_idempotency",
        ),
        "tampered bundle_jcs_sha256 passes verify_certification_bundle_signatures",
    ),
    Mutant(
        "M39",
        ORCH,
        "    try:\n        pub_bytes = bytes.fromhex(bundle.ed25519_public_key_hex)\n        sig_bytes = bytes.fromhex(bundle.ed25519_signature_hex)\n        verify_ed25519(pub_bytes, message, sig_bytes)\n    except Exception:  # noqa: BLE001 - fail-closed signature verification\n        return False\n",
        "    try:\n        pub_bytes = bytes.fromhex(bundle.ed25519_public_key_hex)\n        sig_bytes = bytes.fromhex(bundle.ed25519_signature_hex)\n        verify_ed25519(pub_bytes, message, sig_bytes)\n    except Exception:\n        pass\n",
        (
            f"{ORCH_T}test_full_l4_certification_cryptographic_bundle_golden_workflow_and_idempotency",
        ),
        "forged Ed25519 signature accepted by verify_certification_bundle_signatures",
    ),
    Mutant(
        "M40",
        ORCH,
        "    if not hmac.compare_digest(expected_hmac, bundle.hmac_signature):\n        return False\n",
        "    if not hmac.compare_digest(expected_hmac, bundle.hmac_signature) and False:\n        return False\n",
        (
            f"{ORCH_T}test_full_l4_certification_cryptographic_bundle_golden_workflow_and_idempotency",
        ),
        "forged HMAC-SHA256 signature accepted by verify_certification_bundle_signatures",
    ),
    Mutant(
        "M41",
        ORCH,
        "        if status != ActorStatus.ACTIVE.value:\n            raise UnauthenticatedCertificationActorError(\n",
        '        if status == "NEVER_MATCH":\n            raise UnauthenticatedCertificationActorError(\n',
        (f"{ORCH_T}test_law_r31_rbac_enforcement_inside_begin_immediate_and_revocation_race",),
        "REVOKED actor permitted to authenticate and certify L4 operations (Law R31 breach)",
    ),
    Mutant(
        "M42",
        ORCH,
        "        if role not in ALLOWED_CERTIFIER_ROLES:\n            raise UnauthorizedCertificationRoleError(\n",
        "        if False:\n            raise UnauthorizedCertificationRoleError(\n",
        (f"{ORCH_T}test_law_r31_rbac_enforcement_inside_begin_immediate_and_revocation_race",),
        "VIEWER/OPERATOR roles allowed to issue L4 certifications (403 RBAC breach)",
    ),
    Mutant(
        "M43",
        ORCH,
        '                    if str(existing["request_jcs_sha256"]) != request_sha256:\n                        raise InvalidCertificationRequestError(\n',
        "                    if False:\n                        raise InvalidCertificationRequestError(\n",
        (
            f"{ORCH_T}test_full_l4_certification_cryptographic_bundle_golden_workflow_and_idempotency",
        ),
        "idempotency_key reuse with mutated request payload silently returns stale bundle",
    ),
    Mutant(
        "M44",
        ORCH,
        "                certified_final = prelim_certified and proof_ver.ok\n",
        "                certified_final = True\n",
        (f"{ORCH_T}test_honest_non_promotion_when_trials_or_canary_evidence_insufficient",),
        "insufficient trials (K < 3) or unpromoted canary falsely certified as L4",
    ),
    Mutant(
        "M45",
        ORCH,
        '        if self._closed:\n            raise L4CertificationError("L4CertificationLedgerStore is closed")\n',
        '        if False:\n            raise L4CertificationError("L4CertificationLedgerStore is closed")\n',
        (f"{ORCH_T}test_sqlite_wal_pragmas_context_manager_and_close_lifecycle",),
        "operations on closed L4CertificationLedgerStore fail to raise L4CertificationError",
    ),
    Mutant(
        "M46",
        ORCH,
        "            ordered_gates = {gid: raw_gates[gid] for gid in GATE_ORDER if gid in raw_gates}\n",
        "            ordered_gates = dict(raw_gates)\n",
        (
            f"{ORCH_T}test_full_l4_certification_cryptographic_bundle_golden_workflow_and_idempotency",
        ),
        "JCS lexicographic gate key order breaks L4OperationProofRecord.from_registry_entry on reload",
    ),
    Mutant(
        "M47",
        ORCH,
        '            conn.execute("BEGIN IMMEDIATE")\n            try:\n                try:\n                    verified_actor_id, verified_role = self._verify_actor_rbac_in_tx(conn, actor_id)\n',
        '            conn.execute("BEGIN IMMEDIATE")\n            try:\n                try:\n                    verified_actor_id, verified_role = (actor_id, "CERTIFIER")\n',
        (
            f"{ORCH_T}test_law_r31_rbac_enforcement_inside_begin_immediate_and_revocation_race",
            f"{F7_F8_T}test_d3_d4_strict_numeric_bounds_and_midflight_rbac_revocation_aborts",
        ),
        "Law R31 RBAC verification inside Phase 3 BEGIN IMMEDIATE bypassed",
    ),
    Mutant(
        "M48",
        ORCH,
        "        if row is None:\n            raise UnauthenticatedCertificationActorError(\n",
        '        if row is None:\n            return (actor_id, "VIEWER")\n        if False:\n            raise UnauthenticatedCertificationActorError(\n',
        (f"{ORCH_T}test_law_r31_rbac_enforcement_inside_begin_immediate_and_revocation_race",),
        "unknown actor_id treated as authenticated instead of raising 401 Unauthenticated",
    ),
    # ================================================================== #
    # M49..M60 — allen_interval_algebra.py (12 mutants)
    # ================================================================== #
    Mutant(
        "M49",
        ALLEN,
        '    if isinstance(value, (bool, float)):\n        raise TypeError(f"{name} must be an exact Fraction or int, not {type(value).__name__}")\n',
        '    if isinstance(value, float):\n        return Fraction(value)\n    if isinstance(value, bool):\n        raise TypeError(f"{name} must be an exact Fraction or int, not {type(value).__name__}")\n',
        (f"{ALLEN_T}test_strict_float_and_bool_rejection_across_rational_primitives",),
        "IEEE-754 float accepted into exact rational timeline algebra",
    ),
    Mutant(
        "M50",
        ALLEN,
        "    if isinstance(ticks, (bool, float)) or not isinstance(ticks, int):\n",
        "    if isinstance(ticks, float) or not isinstance(ticks, int):\n",
        (
            f"{ALLEN_T}test_strict_float_and_bool_rejection_across_rational_primitives",
            f"{TRIM_T}test_editorial_clip_invariants_and_float_rejection",
        ),
        "boolean ticks accepted as integer frame count in make_rational_time",
    ),
    Mutant(
        "M51",
        ALLEN,
        "        if e.seconds <= s.seconds:\n            raise ValueError(\n",
        "        if e.seconds < s.seconds:\n            raise ValueError(\n",
        (f"{ALLEN_T}test_strict_float_and_bool_rejection_across_rational_primitives",),
        "zero-length degenerate interval [t, t) accepted into Allen interval algebra",
    ),
    Mutant(
        "M52",
        ALLEN,
        "    if x_hi < y_lo:\n        return AllenRelation.BEFORE\n",
        "    if x_hi <= y_lo:\n        return AllenRelation.BEFORE\n",
        (f"{ALLEN_T}test_all_13_allen_relations_converse_involution_and_mixed_timebases",),
        "sample-accurate MEETS cut boundary misclassified as BEFORE gap",
    ),
    Mutant(
        "M53",
        ALLEN,
        "    if x_lo == y_hi:\n        return AllenRelation.MET_BY\n",
        "    if x_lo == y_hi:\n        return AllenRelation.AFTER\n",
        (f"{ALLEN_T}test_all_13_allen_relations_converse_involution_and_mixed_timebases",),
        "MET_BY relation misclassified as AFTER, breaking converse symmetry",
    ),
    Mutant(
        "M54",
        ALLEN,
        "    if x_lo < y_lo and y_lo < x_hi and x_hi < y_hi:\n        return AllenRelation.OVERLAPS\n",
        "    if x_lo < y_lo and y_lo < x_hi and x_hi < y_hi:\n        return AllenRelation.DURING\n",
        (f"{ALLEN_T}test_all_13_allen_relations_converse_involution_and_mixed_timebases",),
        "OVERLAPS transition misclassified as DURING",
    ),
    Mutant(
        "M55",
        ALLEN,
        "    if x_lo == y_lo and x_hi < y_hi:\n        return AllenRelation.STARTS\n",
        "    if x_lo == y_lo and x_hi < y_hi:\n        return AllenRelation.DURING\n",
        (f"{ALLEN_T}test_all_13_allen_relations_converse_involution_and_mixed_timebases",),
        "shared-in-point STARTS relation misclassified as DURING",
    ),
    Mutant(
        "M56",
        ALLEN,
        "    if y_lo < x_lo and x_hi == y_hi:\n        return AllenRelation.FINISHES\n",
        "    if y_lo < x_lo and x_hi == y_hi:\n        return AllenRelation.DURING\n",
        (f"{ALLEN_T}test_all_13_allen_relations_converse_involution_and_mixed_timebases",),
        "shared-out-point FINISHES relation misclassified as DURING",
    ),
    Mutant(
        "M57",
        ALLEN,
        "        AllenRelation.OVERLAPS: AllenRelation.OVERLAPPED_BY,\n",
        "        AllenRelation.OVERLAPS: AllenRelation.OVERLAPS,\n",
        (f"{ALLEN_T}test_all_13_allen_relations_converse_involution_and_mixed_timebases",),
        "Allen converse involution broken for OVERLAPS <-> OVERLAPPED_BY",
    ),
    Mutant(
        "M58",
        ALLEN,
        "            result.update(ALLEN_COMPOSITION_TABLE[(r1, r2)])\n",
        "            result.update(ALL_ALLEN_RELATIONS)\n",
        (f"{ALLEN_T}test_allen_constraint_network_path_consistency_and_unsatisfiable_cycles",),
        "Allen relational composition ignores transitivity table, masking cyclic contradictions",
    ),
    Mutant(
        "M59",
        ALLEN,
        "        if rel == AllenRelation.MEETS:\n            cuts.append((left.clip_id, right.clip_id))\n",
        "        if rel == AllenRelation.BEFORE:\n            cuts.append((left.clip_id, right.clip_id))\n",
        (f"{ALLEN_T}test_analyze_timeline_topology_detects_cuts_gaps_and_overlaps",),
        "timeline topology audit mistakes BEFORE gaps for sample-accurate MEETS cuts",
    ),
    Mutant(
        "M60",
        ALLEN,
        "            gap_duration = gap_duration + gap_span.duration\n",
        "            gap_duration = gap_duration\n",
        (f"{ALLEN_T}test_analyze_timeline_topology_detects_cuts_gaps_and_overlaps",),
        "uncovered timeline gaps omitted from total_gap_duration, breaking span conservation",
    ),
    # ================================================================== #
    # M61..M72 — nonlinear_trim_calculus.py (12 mutants)
    # ================================================================== #
    Mutant(
        "M61",
        TRIM,
        "        if not (s_min.seconds <= s_in.seconds < s_out.seconds <= s_max.seconds):\n            raise EditorialTrimError(\n",
        "        if False:\n            raise EditorialTrimError(\n",
        (
            f"{TRIM_T}test_editorial_clip_invariants_and_float_rejection",
            f"{TRIM_T}test_ripple_roll_slip_and_slide_trim_conservation_laws",
        ),
        "EditorialClip allows trimming beyond physical source media handle bounds",
    ),
    Mutant(
        "M62",
        TRIM,
        "        if actual_source_dur != expected_source_dur:\n            raise EditorialTrimError(\n",
        "        if False:\n            raise EditorialTrimError(\n",
        (f"{TRIM_T}test_editorial_clip_invariants_and_float_rejection",),
        "EditorialClip accepts mismatched source vs timeline*playback_rate durations",
    ),
    Mutant(
        "M63",
        TRIM,
        "        new_timeline_out = target.timeline_out + delta\n        downstream_shift = delta\n",
        "        new_timeline_out = target.timeline_out + delta\n        downstream_shift = RationalTime(0, delta.time_base)\n",
        (f"{TRIM_T}test_ripple_roll_slip_and_slide_trim_conservation_laws",),
        "ripple_trim OUT fails to shift downstream clips, creating timeline overlaps/gaps",
    ),
    Mutant(
        "M64",
        TRIM,
        '    if rel != AllenRelation.MEETS:\n        raise EditorialTrimError(f"roll_trim requires left MEETS right; got {rel.value}")\n',
        '    if False:\n        raise EditorialTrimError(f"roll_trim requires left MEETS right; got {rel.value}")\n',
        (f"{TRIM_T}test_ripple_roll_slip_and_slide_trim_conservation_laws",),
        "roll_trim allows rolling across non-adjacent clips with a BEFORE gap",
    ),
    Mutant(
        "M65",
        TRIM,
        "    new_right = replace(\n        right,\n        timeline_in=right.timeline_in + delta,\n        source_in=right.source_in + right_src_delta,\n    )\n",
        "    new_right = replace(\n        right,\n        timeline_in=right.timeline_in,\n        source_in=right.source_in,\n    )\n",
        (f"{TRIM_T}test_ripple_roll_slip_and_slide_trim_conservation_laws",),
        "roll_trim updates left clip without counter-trimming right clip, violating conservation",
    ),
    Mutant(
        "M66",
        TRIM,
        "    new_target = replace(\n        target,\n        source_in=target.source_in + source_delta,\n        source_out=target.source_out + source_delta,\n    )\n",
        "    new_target = replace(\n        target,\n        timeline_in=target.timeline_in + source_delta,\n        timeline_out=target.timeline_out + source_delta,\n        source_in=target.source_in + source_delta,\n        source_out=target.source_out + source_delta,\n    )\n",
        (f"{TRIM_T}test_ripple_roll_slip_and_slide_trim_conservation_laws",),
        "slip_trim mutates timeline_in/timeline_out instead of preserving timeline topology",
    ),
    Mutant(
        "M67",
        TRIM,
        "    new_next = replace(\n        next_c,\n        timeline_in=next_c.timeline_in + timeline_delta,\n        source_in=next_c.source_in + next_src_delta,\n    )\n",
        "    new_next = next_c\n",
        (f"{TRIM_T}test_ripple_roll_slip_and_slide_trim_conservation_laws",),
        "slide_trim fails to trim next_c IN point, breaking 3-clip duration conservation",
    ),
    Mutant(
        "M68",
        TRIM,
        "    if len(present) < 3:\n        raise EditorialTrimError(\n",
        "    if len(present) < 1:\n        raise EditorialTrimError(\n",
        (f"{TRIM_T}test_three_point_four_point_edit_solver_and_cadence_classification",),
        "under-constrained 2-point edit accepted without raising EditorialTrimError",
    ),
    Mutant(
        "M69",
        TRIM,
        "        solved_rate = (s_out.seconds - s_in.seconds) / (r_out.seconds - r_in.seconds)\n",
        "        solved_rate = (r_out.seconds - r_in.seconds) / (s_out.seconds - s_in.seconds)\n",
        (f"{TRIM_T}test_three_point_four_point_edit_solver_and_cadence_classification",),
        "4-point fit-to-fill playback_rate inverted to record_dur / source_dur",
    ),
    Mutant(
        "M70",
        TRIM,
        "    if playback_rate == Fraction(1, 1):\n        return CadenceMode.EXACT_UNITY\n",
        "    if playback_rate == Fraction(1, 1):\n        return CadenceMode.OPTICAL_FLOW_REQUIRED\n",
        (f"{TRIM_T}test_three_point_four_point_edit_solver_and_cadence_classification",),
        "unity 1/1 playback rate misclassified as requiring optical flow",
    ),
    Mutant(
        "M71",
        TRIM,
        "    if audio_cut_offset.seconds < 0:\n        split_kind = JLSplitKind.J_CUT\n    elif audio_cut_offset.seconds > 0:\n        split_kind = JLSplitKind.L_CUT\n",
        "    if audio_cut_offset.seconds < 0:\n        split_kind = JLSplitKind.L_CUT\n    elif audio_cut_offset.seconds > 0:\n        split_kind = JLSplitKind.J_CUT\n",
        (f"{TRIM_T}test_jl_split_edit_constant_power_crossfade_and_energy_conservation",),
        "J-cut (audio leads video) and L-cut (audio trails video) classifications swapped",
    ),
    Mutant(
        "M72",
        TRIM,
        "        g_left = math.cos(theta)\n        g_right = math.sin(theta)\n",
        "        g_left = 1.0 - (float(idx) / float(sample_count - 1))\n        g_right = float(idx) / float(sample_count - 1)\n",
        (f"{TRIM_T}test_jl_split_edit_constant_power_crossfade_and_energy_conservation",),
        "constant-power sin/cos crossfade degraded to linear fade with -3 dB midpoint dip",
    ),
    # ----------------------------------------------------------------------- #
    # M73..M85: Forensic D0..D12 Certification-Plane & Studio API Hardening
    # ----------------------------------------------------------------------- #
    Mutant(
        "M73",
        ORACLE,
        "                parent_descriptor = os.open(str(parent), os.O_RDONLY)\n                try:\n                    os.fsync(parent_descriptor)\n                finally:\n                    os.close(parent_descriptor)\n",
        "                dir_fd = os.open(str(parent), os.O_RDONLY)\n                try:\n                    os.fsync(dir_fd)\n                finally:\n                    os.close(dir_fd)\n",
        (f"{HARDENING_T}test_d0_no_mkdtemp_and_no_dir_fd_shadowing_on_certification_plane",),
        "D0: dir_fd local assignment shadowing reintroduced in atomic_write_and_readback",
    ),
    Mutant(
        "M74",
        L4_API,
        '    bound_principal = getattr(request.state, "studio_principal_id", None)\n    if isinstance(bound_principal, str) and bound_principal.strip():\n        return bound_principal.strip()\n',
        "    bound_principal = None\n    if isinstance(bound_principal, str) and bound_principal.strip():\n        return bound_principal.strip()\n",
        (f"{HARDENING_T}test_d1_studio_principal_id_precedence_and_forged_actor_rejection",),
        "D1: request.state.studio_principal_id SSO binding ignored in caller resolution",
    ),
    Mutant(
        "M75",
        L4_API,
        "def _unconfigured_ledger_503_response() -> JSONResponse:\n    return JSONResponse(\n        status_code=503,\n",
        "def _unconfigured_ledger_503_response() -> JSONResponse:\n    return JSONResponse(\n        status_code=200,\n",
        (
            f"{HARDENING_T}test_d2_unconfigured_certification_ledger_fails_closed_with_http_503",
            f"{F7_F8_T}test_d1_d2_zero_default_certifier_in_src_and_503_l4_ledger_not_configured",
        ),
        "D2: unconfigured L4 certification ledger fails open instead of HTTP 503",
    ),
    Mutant(
        "M76",
        TRIM_API,
        '@router.post("/editorial/trim", dependencies=[Depends(require_studio_caller)])\n',
        '@router.post("/editorial/trim")\n',
        (f"{HARDENING_T}test_d3_editorial_trim_and_allen_closure_require_studio_caller_auth",),
        "D3: /editorial/trim route drops require_studio_caller RBAC dependency",
    ),
    Mutant(
        "M77",
        ORCH,
        "    fd = os.open(str(tmp_path), excl_flags, 0o600)\n    try:\n        os.fchmod(fd, 0o600)\n",
        "    fd = os.open(str(tmp_path), excl_flags, 0o644)\n    try:\n        os.fchmod(fd, 0o644)\n",
        (
            f"{HARDENING_T}test_d4_persistent_keyring_file_created_0600_no_world_readable_or_symlink",
            f"{F1_F2_T}test_f1_legacy_schema_refusal_symlink_perms_size_colocation_and_cross_keyring",
        ),
        "D4: persistent Ed25519/HMAC keyring file created with world-readable 0o644 permissions",
    ),
    Mutant(
        "M78",
        CONTRACT,
        "        pydantic_checked = False\n        if strict_pydantic and operation_id in self._input_models:\n            model_cls = self._input_models[operation_id]\n            try:\n                model_cls.model_validate(dict(payload), strict=True)\n",
        "        pydantic_checked = False\n        if strict_pydantic and operation_id in self._input_models:\n            model_cls = self._input_models[operation_id]\n            try:\n                model_cls.model_validate(dict(payload), strict=False)\n",
        (
            f"{HARDENING_T}test_d5_strict_pydantic_operation_contract_rejects_type_coercion_and_unknown_fields",
        ),
        "D5: strict Pydantic model_validate(strict=True) weakened to coercive strict=False",
    ),
    Mutant(
        "M79",
        ORCH,
        "        g3_ok = bool(dual_control_ok and approver_id is not None and bool(approver_id.strip()))\n",
        "        g3_ok = True\n",
        (
            f"{HARDENING_T}test_d6_non_circular_gate_proof_record_forbids_synthetic_and_hardcoded_true_gates",
        ),
        "D6: G3 dual-control gate hardcoded to True when approver_id is missing",
    ),
    Mutant(
        "M80",
        ORACLE,
        "    if n < 3:\n        est_short = kahan_neumaier_sum(xs) / float(n) if n > 0 else 0.0\n",
        "    if n < 2:\n        est_short = kahan_neumaier_sum(xs) / float(n) if n > 0 else 0.0\n",
        (
            f"{HARDENING_T}test_d7_gum_uncertainty_student_t_requires_n_ge_3_and_rejects_constant_multiplier",
        ),
        "D7: GUM Student-t abstention threshold weakened from n < 3 to n < 2",
    ),
    Mutant(
        "M81",
        ORACLE,
        "            return _dc.replace(\n                base_report,\n                real_runtime_handler_invoked=(\n                    len(handler_invoked_trials) == base_report.trial_count\n                ),\n                authority_bridge_verified=(len(authority_ok_trials) == base_report.trial_count),\n            )\n",
        "            return _dc.replace(\n                base_report,\n                real_runtime_handler_invoked=True,\n                authority_bridge_verified=True,\n            )\n",
        (
            f"{HARDENING_T}test_d8_canonical_replay_invokes_real_handler_and_studio_unified_authority_bridge",
        ),
        "D8: revoked StudioUnifiedAuthorityBridge masked by hardcoded authority_bridge_verified=True",
    ),
    Mutant(
        "M82",
        CANARY,
        "    if long_window_total <= short_window_total:\n        raise ValueError(\n",
        "    if long_window_total < short_window_total:\n        raise ValueError(\n",
        (
            f"{HARDENING_T}test_d9_distinct_multi_window_burn_rate_and_producer_signed_canary_telemetry",
        ),
        "D9: identical 1h/6h canary window totals permitted instead of requiring strict superset",
    ),
    Mutant(
        "M83",
        ORCH,
        "                    if expected_fencing_token != current_max_tok:\n                        raise StaleCertificationAttemptError(\n",
        "                    if False and expected_fencing_token != current_max_tok:\n                        raise StaleCertificationAttemptError(\n",
        (
            f"{HARDENING_T}test_d10_three_phase_wal_releases_lock_in_phase2_and_fences_stale_attempts_409",
        ),
        "D10: stale expected_fencing_token CAS check bypassed during concurrent Phase 3 commit",
    ),
    Mutant(
        "M84",
        ORCH,
        "        return (bundle, stored_sha, stored_chain_h, row_errors)\n",
        "        return (bundle, stored_sha, stored_chain_h, [])\n",
        (
            f"{HARDENING_T}test_d11_startup_recovery_reconstructs_l4_tier_and_fails_closed_on_sqlite_tamper",
        ),
        "D11: SQLite column/chain/signature tamper errors suppressed during L4 startup recovery",
    ),
    Mutant(
        "M85",
        TRIM,
        '    else:\n        raise MissingCorrelationError(\n            "correlation_coefficient (rho in [-1.0, 1.0]) or (left_samples, right_samples) "\n            "is required; silent rho=0.0 independence assumption is forbidden"\n        )\n',
        "    else:\n        rho = 0.0\n        independence_assumed = True\n",
        (
            f"{HARDENING_T}test_d12_jl_split_forbids_silent_rho_zero_and_enforces_correlated_power_law",
            f"{F7_F8_T}test_d12_missing_rho_typeerror_and_exact_1_1_4_9_power_vectors",
        ),
        "D12: silent rho=0.0 independence fallback reintroduced in apply_jl_split_edit",
    ),
    # ----------------------------------------------------------------------- #
    # M86..M93: F1..F4, F7, F8 (External Keyring, Keyed HMAC Chain, 422, D6/D7/D12)
    # ----------------------------------------------------------------------- #
    Mutant(
        "M86",
        ORCH,
        "                (\n                    entry.key_id,\n                    entry.ed25519_public_key_hex,\n                    entry.status.value,\n                    entry.created_at.numerator,\n                    entry.created_at.denominator,\n                    entry.hmac_key_fingerprint,\n",
        "                (\n                    entry.key_id,\n                    entry.ed25519_public_key_hex,\n                    entry.status.value,\n                    entry.created_at.numerator,\n                    entry.created_at.denominator,\n                    entry.hmac_secret.hex(),\n",
        (
            f"{F1_F2_T}test_f1_ledger_sqlite_contains_zero_secret_material_and_stores_public_metadata",
        ),
        "F1: raw HMAC secret leaked into SQLite l4_certification_keyring instead of SHA-256 fingerprint",
    ),
    Mutant(
        "M87",
        ORCH,
        "    chain_key = hmac.new(hmac_key, CHAIN_DOMAIN_CONTEXT, hashlib.sha256).digest()\n",
        "    chain_key = hashlib.sha256(CHAIN_DOMAIN_CONTEXT).digest()\n",
        (f"{F1_F2_T}test_f2_keyed_hmac_chain_rejects_unkeyed_sha256_and_quarantines_broken_tail",),
        "F2: keyed HMAC-SHA256 ledger chain_key degraded to unkeyed SHA-256",
    ),
    Mutant(
        "M88",
        L4_API,
        '        status_code=UNKNOWN_OPERATION_STATUS,\n        content={\n            "detail": UNKNOWN_OPERATION_CODE,\n',
        '        status_code=400,\n        content={\n            "detail": UNKNOWN_OPERATION_CODE,\n',
        (
            f"{F3_T}test_f3_unknown_operation_returns_422_with_zero_ledger_rows_and_preserves_precedence",
        ),
        "F3: unknown operation_id returns HTTP 400 instead of 422 UNKNOWN_OPERATION",
    ),
    Mutant(
        "M89",
        ORACLE,
        "                authority_ok_trials.append(True)\n                project, context = _build_runtime_trial_fixture(operation_id, spec, trial_payload)\n                outcome = spec.handler(project, context)\n                handler_invoked_trials.append(True)\n",
        "                authority_ok_trials.append(True)\n                handler_invoked_trials.append(True)\n                project, context = _build_runtime_trial_fixture(operation_id, spec, trial_payload)\n                outcome = spec.handler(project, context)\n",
        (
            f"{F3_T}test_f3_registered_handler_failure_reports_execution_failure_and_never_certifies",
        ),
        "F3: handler_invoked_trials recorded before handler finishes, masking raised handler exception",
    ),
    Mutant(
        "M90",
        L4_API,
        "        if len(set(raw_bytes)) < 16:\n            raise ValueError(\n",
        "        if False:\n            raise ValueError(\n",
        (f"{F7_F8_T}test_f7_actor_binding_secret_separation_length_entropy_and_token_rejection",),
        "F7: low-entropy (<16 distinct bytes) NEXUS_L4_ACTOR_BINDING_SECRET accepted",
    ),
    Mutant(
        "M91",
        VERIFIER,
        '    if violated_reasons:\n        verdict = "VIOLATED"\n',
        '    if violated_reasons:\n        verdict = "PASS"\n',
        (f"{F7_F8_T}test_wave8_branch_coverage_completeness",),
        "F8/D6: AST-isolated independent_l4_verifier returns PASS on violated trial/canary evidence",
    ),
    Mutant(
        "M92",
        ORACLE,
        '        if threshold_direction == "MAX":\n            if lo > thr_val:\n                verdict = "VIOLATED"\n            elif expanded_u <= 0.0:\n                verdict = "UNOBSERVED"\n',
        '        if threshold_direction == "MAX":\n            if lo > thr_val:\n                verdict = "VIOLATED"\n            elif expanded_u <= 0.0:\n                verdict = "PASS"\n',
        (f"{F7_F8_T}test_d5_d6_d7_d8_d9_d10_d11_end_to_end_invariants",),
        "F8/D7: zero-jitter latency sample [10.0, 10.0, 10.0] allowed to pass GUM instead of UNOBSERVED",
    ),
    Mutant(
        "M93",
        TRIM,
        "    cross_term = 2.0 * g_l * g_r * corr * math.sqrt(p_l * p_r)\n",
        "    cross_term = 0.0\n",
        (f"{F7_F8_T}test_d12_missing_rho_typeerror_and_exact_1_1_4_9_power_vectors",),
        "F8/D12: correlated crossfade mixed power drops 2*g_L*g_R*rho*sqrt(P_L*P_R) interference term",
    ),
    # ----------------------------------------------------------------------- #
    # M94..M95: TRUTH030 fail-closed keyring created_at_num / created_at_den parsing
    # ----------------------------------------------------------------------- #
    Mutant(
        "M94",
        ORCH,
        '        if raw_num is None:\n            raise L4CertificationError(\n                f"keyring entry {key_id!r}: created_at_num must be explicitly provided"\n            )\n',
        "        if raw_num is None:\n            raw_num = 1\n",
        (
            f"{W1_T}test_malformed_created_at_fails_closed",
            f"{W1_T}test_missing_created_at_is_not_defaulted_to_one",
            f"{W1_T}test_parser_source_has_no_truthy_get_default",
        ),
        "W1/TRUTH030: absent created_at_num silently defaulted to 1 (the original fail-open defect)",
    ),
    Mutant(
        "M95",
        ORCH,
        "            if isinstance(value, bool) or not isinstance(value, int):\n",
        "            if not isinstance(value, int):\n",
        (f"{W1_T}test_malformed_created_at_fails_closed",),
        "W1/TRUTH030: bool accepted as an integer created_at component (True forges 1)",
    ),
    # ----------------------------------------------------------------------- #
    # M96..M97: _strict_float overflow/bool discipline + D6 AST isolation
    # ----------------------------------------------------------------------- #
    Mutant(
        "M96",
        TRIM_API,
        '    if isinstance(value, bool) or not isinstance(value, (int, float, Fraction)):\n        raise HTTPException(status_code=400, detail=f"invalid_{field_name}")\n',
        '    if not isinstance(value, (int, float, Fraction)):\n        raise HTTPException(status_code=400, detail=f"invalid_{field_name}")\n',
        (
            f"{W2_T}test_strict_float_rejects_with_typed_400",
            f"{W2_T}test_trim_route_answers_400_not_500_on_bad_numeric",
        ),
        "W2: _strict_float accepts bool (True coerced to 1.0 gain) instead of 400 invalid_<field>",
    ),
    Mutant(
        "M97",
        VERIFIER,
        "    violated_reasons: list[str] = []\n",
        "    from nexus_ai_agent.verification.l4_canary_and_replay import (\n        l4_certification_orchestrator as _lazy_orch,  # noqa: F401\n    )\n\n    violated_reasons: list[str] = []\n",
        (
            f"{W2_T}test_independent_verifier_has_no_function_local_lazy_import",
            f"{W2_T}test_independent_verifier_imports_nothing_from_the_claim_producer",
        ),
        "W2/D6: independent_l4_verifier lazily imports the claim producer inside the function body",
    ),
    # ----------------------------------------------------------------------- #
    # M98: unified 422 UNKNOWN_OPERATION across all three L4 write routes
    # ----------------------------------------------------------------------- #
    Mutant(
        "M98",
        L4_API,
        "    if not _is_known_operation(operation_id, store):\n        return _unknown_operation_response(operation_id)\n",
        '    if not _is_known_operation(operation_id, store):\n        raise HTTPException(status_code=400, detail="unknown_operation_id")\n',
        (
            f"{W3_T}test_unknown_operation_is_422_with_the_shared_body",
            f"{W3_T}test_certify_operation_no_longer_answers_a_bare_400",
        ),
        "W3: /certify-operation regresses to 400 unknown_operation_id while the other two routes answer 422",
    ),
    # ----------------------------------------------------------------------- #
    # M99: /readiness & ledger-path hardening (fixed 503, no path disclosure)
    # ----------------------------------------------------------------------- #
    Mutant(
        "M99",
        L4_API,
        '    if "://" in raw:\n        return "url_scheme"\n',
        '    if False:\n        return "url_scheme"\n',
        (
            f"{W4_T}test_url_shaped_ledger_path_is_a_fixed_503",
            f"{W4_T}test_rejection_reasons",
        ),
        "W4: URL-shaped NEXUS_L4_CERT_LEDGER_DB_PATH accepted and silently resolved to a relative directory",
    ),
    # ----------------------------------------------------------------------- #
    # M100..M101: 401 before body parsing + NUL-free identifiers
    # ----------------------------------------------------------------------- #
    Mutant(
        "M100",
        L4_API,
        '            if request.method in ("POST", "PUT", "PATCH"):\n                from nexus_ai_agent.api.studio_session import authenticate_studio_caller\n\n                authenticate_studio_caller(request, request.headers.get("authorization"))\n',
        '            if False:\n                from nexus_ai_agent.api.studio_session import authenticate_studio_caller\n\n                authenticate_studio_caller(request, request.headers.get("authorization"))\n',
        (
            f"{W5_T}test_unauthenticated_malformed_body_is_always_401",
            f"{W5_T}test_wrong_and_missing_tokens_both_401_before_body",
        ),
        "W5: body decoding races ahead of authentication again, so a malformed body answers 422 unauthenticated",
    ),
    Mutant(
        "M101",
        TRIM_API,
        '    if "\\x00" in value:\n        raise HTTPException(status_code=400, detail=f"nul_byte_in_{field_name}")\n',
        '    if False:\n        raise HTTPException(status_code=400, detail=f"nul_byte_in_{field_name}")\n',
        (f"{W5_T}test_authenticated_malformed_body_is_never_401",),
        "W5: NUL byte accepted inside an identifier, persisted into the approval/record tables",
    ),
    # ----------------------------------------------------------------------- #
    # M102..M105: producer-signed canary telemetry + one folding rule
    # ----------------------------------------------------------------------- #
    Mutant(
        "M102",
        L4_API,
        "        if not verify_canary_telemetry_signature(\n            build_telemetry_attestation(",
        "        if False and not verify_canary_telemetry_signature(\n            build_telemetry_attestation(",
        (f"{W6_T}test_unsigned_telemetry_is_rejected",),
        "W6: /canary-evaluate promotes on unsigned or forged telemetry again",
    ),
    Mutant(
        "M103",
        L4_API,
        "    if store is None:\n        raise _L4TelemetryUnconfiguredError(",
        '    if store is None:\n        return b"0" * 32  # type: ignore[return-value]\n        raise _L4TelemetryUnconfiguredError(',
        (f"{W6_T}test_no_secret_anywhere_is_a_fixed_503",),
        "W6: missing telemetry secret silently becomes a usable all-zero key",
    ),
    Mutant(
        "M104",
        CANARY,
        "    if eff_lw_total is None and strict:\n        raise ValueError(",
        "    if False and strict:\n        raise ValueError(",
        (f"{W6_T}test_canonical_body_matches_what_the_gate_signs",),
        "W6: fold accepts a missing long window, so signed windows can be absent",
    ),
    Mutant(
        "M105",
        CANARY,
        "    sw_fail = canary_failures if short_window_failures is None else short_window_failures",
        "    sw_fail = short_window_failures",
        (
            f"{W6_T}test_canonical_body_matches_what_the_gate_signs",
            f"{W6_T}test_signer_and_verifier_agree_on_every_documented_shape",
        ),
        "W6: gate stops folding the global counters into the short window again",
    ),
    # ----------------------------------------------------------------------- #
    # M106..M108: case-insensitive actor identity / dual-control integrity
    # ----------------------------------------------------------------------- #
    Mutant(
        "M106",
        ORCH,
        "        existing_variant = self._case_variant_of_existing_actor(actor_id)",
        "        existing_variant = None",
        (f"{W7_T}test_case_variant_registration_is_rejected",),
        "W7: upsert_actor accepts a case twin again, minting a second identity per human",
    ),
    Mutant(
        "M107",
        ORCH,
        "            if app_id.casefold() == certifier_actor_id.casefold():",
        "            if app_id == certifier_actor_id:",
        (f"{W7_T}test_dual_control_cannot_be_satisfied_by_a_case_twin",),
        "W7: dual control satisfied by an approval from a case-variant of the certifier",
    ),
    Mutant(
        "M108",
        ORCH,
        "            conn.execute(_SCHEMA_ACTORS_CASEFOLD_INDEX)",
        "            pass",
        (f"{W7_T}test_database_refuses_the_duplicate_too",),
        "W7: database no longer enforces case-insensitive actor uniqueness",
    ),
    # ----------------------------------------------------------------------- #
    # M109..M111: reviewable dual-control approvals
    # ----------------------------------------------------------------------- #
    Mutant(
        "M109",
        ORCH,
        "            reviewed_payload = dict(payload_or_sha256)",
        "            reviewed_payload = None",
        (f"{W8_T}test_approval_response_shows_the_reviewed_payload",),
        "W8: approver is shown only a digest again, with no payload to review",
    ),
    Mutant(
        "M110",
        ORCH,
        '        if self.reviewed_payload is not None:\n            out["reviewed_payload"] = self.reviewed_payload',
        '        if True:\n            out["reviewed_payload"] = self.reviewed_payload',
        (f"{W8_T}test_digest_only_approval_has_nothing_to_echo",),
        "W8: a digest-only approval echoes reviewed_payload=null, reading as 'payload is empty'",
    ),
)


_ACTIVE_SRC_ROOT: Path = REPO / "src"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git_diff_targets() -> str:
    proc = subprocess.run(
        ["git", "diff", "--", *(str(p.relative_to(REPO)) for p in ALL_TARGET_MODULES)],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout


def _git_status_porcelain() -> str:
    proc = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.stdout


def _bind_active_src_root(src_root: Path) -> None:
    """Point sys.path, PYTHONPATH, and loaded package __path__ to ``src_root``."""
    global _ACTIVE_SRC_ROOT
    _ACTIVE_SRC_ROOT = src_root
    src_str = str(src_root)
    sys.path[:] = [
        entry
        for entry in sys.path
        if not (entry != _REPO_STR and (Path(entry) / "nexus_ai_agent" / "__init__.py").is_file())
    ]
    if _REPO_STR in sys.path:
        sys.path.remove(_REPO_STR)
    sys.path.insert(0, _REPO_STR)
    sys.path.insert(0, src_str)
    os.environ["PYTHONPATH"] = src_str + os.pathsep + _REPO_STR
    for mod_name, mod_obj in list(sys.modules.items()):
        if mod_name == "nexus_ai_agent" or mod_name.startswith("nexus_ai_agent."):
            pkg_paths = getattr(mod_obj, "__path__", None)
            if pkg_paths is not None:
                rel_parts = mod_name.split(".")
                mod_obj.__path__ = [str(src_root.joinpath(*rel_parts))]


def _purge_bytecode(module: Path | None = None) -> None:
    """Purge cached ``.pyc`` artifacts and invalidate Python import caches."""
    stem = module.stem if module is not None else None
    roots = {_ACTIVE_SRC_ROOT, REPO / "src", REPO / "tests"}
    for root_dir in roots:
        if not root_dir.exists():
            continue
        for cache_dir in root_dir.rglob("__pycache__"):
            if not cache_dir.is_dir():
                continue
            for pyc in cache_dir.glob("*.pyc"):
                if stem is None or pyc.name.startswith(f"{stem}."):
                    pyc.unlink(missing_ok=True)
    importlib.invalidate_caches()


def _evict_wave8_modules() -> None:
    """Evict pure-Python Wave 8 target & test modules while preserving C-extensions."""
    to_remove = [
        mod_name for mod_name in list(sys.modules.keys()) if mod_name.startswith(_EVICT_PREFIXES)
    ]
    for mod_name in to_remove:
        sys.modules.pop(mod_name, None)
    # Clear parent package attributes so re-import binds fresh module objects
    for parent_pkg, attr_name in (
        ("nexus_ai_agent.verification", "l4_canary_and_replay"),
        ("nexus_ai_agent.creative", "editorial_interval_algebra"),
        ("nexus_ai_agent.api", "studio_l4_certification_api"),
        ("nexus_ai_agent.api", "studio_editorial_trim_api"),
        ("nexus_ai_agent.api", "studio_web"),
    ):
        pkg_obj = sys.modules.get(parent_pkg)
        if pkg_obj is not None and hasattr(pkg_obj, attr_name):
            delattr(pkg_obj, attr_name)
    importlib.invalidate_caches()


def _run_in_process(tests: Sequence[str]) -> tuple[int, str]:
    import pytest

    _evict_wave8_modules()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = int(pytest.main([*PYTEST_ARGS, *tests]))
    return code, buf.getvalue()


def _run_subprocess(tests: Sequence[str]) -> tuple[int, str] | None:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    src_root = str(_ACTIVE_SRC_ROOT)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = src_root if not existing else src_root + os.pathsep + existing
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "pytest", *PYTEST_ARGS, *tests],
            cwd=REPO,
            capture_output=True,
            text=True,
            env=env,
            timeout=TEST_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    return completed.returncode, (completed.stdout or "") + (completed.stderr or "")


def _verdict(run_result: tuple[int, str] | None) -> str:
    if run_result is None:
        return "TIMEOUT"
    returncode, output = run_result
    if returncode == 0:
        return "SURVIVED"
    if returncode != 1:
        return f"INVALID_EXIT_{returncode}"
    if any(tok in output for tok in _INFRA_TOKENS):
        return "INVALID_INFRA"
    if not _FAILED_LINE.search(output):
        return "INVALID_NO_FAILED_LINE"
    return "VALID_KILL"


def run_campaign(
    mutants: Sequence[Mutant],
    *,
    use_subprocess: bool = False,
    verbose: bool = True,
) -> tuple[int, list[str]]:
    pre_digests = {p: _sha256(p) for p in ALL_TARGET_MODULES}
    pre_git_diff = _git_diff_targets()
    pre_git_status = _git_status_porcelain()
    _purge_bytecode()

    runner = _run_subprocess if use_subprocess else _run_in_process
    failures: list[str] = []
    killed = 0

    with tempfile.TemporaryDirectory(prefix="nexus-wave8-mut-") as stage_root_str:
        stage_root = Path(stage_root_str)
        stage_src = stage_root / "src"
        shutil.copytree(
            REPO / "src",
            stage_src,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        for support_entry in ("capabilities", "docs", "scripts", "tests", "pyproject.toml"):
            src_entry = REPO / support_entry
            if src_entry.exists():
                (stage_root / support_entry).symlink_to(src_entry)
        _bind_active_src_root(stage_src)
        try:
            # Verify baseline green across all unique referenced test nodes once up front
            unique_tests = tuple(dict.fromkeys(t for m in mutants for t in m.tests))
            if verbose:
                print(
                    f"Pre-flight baseline check across {len(unique_tests)} targeted test nodes "
                    f"(staged at {stage_src})..."
                )
            baseline_verdict = _verdict(runner(unique_tests))
            if baseline_verdict != "SURVIVED":
                return 0, [f"PREFLIGHT_BASELINE_NOT_GREEN ({baseline_verdict})"]
            if verbose:
                print("Pre-flight baseline: GREEN")

            for mutant in mutants:
                rel_module = mutant.module.relative_to(REPO / "src")
                staged_module = stage_src / rel_module
                original_bytes = staged_module.read_bytes()
                expected_sha = hashlib.sha256(original_bytes).hexdigest()
                source_text = original_bytes.decode("utf-8")

                occurrences = source_text.count(mutant.anchor)
                if occurrences != 1:
                    failures.append(
                        f"{mutant.mutant_id}: anchor occurs {occurrences}x in {mutant.module.name} (expected 1)"
                    )
                    continue

                mutated_text = source_text.replace(mutant.anchor, mutant.replacement, 1)
                try:
                    ast.parse(mutated_text, filename=str(staged_module))
                except SyntaxError as exc:
                    failures.append(f"{mutant.mutant_id}: mutated AST failed to parse ({exc})")
                    continue

                if verbose:
                    print(f"[{mutant.mutant_id}] {mutant.module.name}: {mutant.property_broken}")

                _purge_bytecode(staged_module)
                staged_module.write_text(mutated_text, encoding="utf-8")
                try:
                    if _git_status_porcelain() != pre_git_status:
                        failures.append(
                            f"{mutant.mutant_id}: git worktree mutated in-place (R5 violation)!"
                        )
                        break
                    verdict = _verdict(runner(mutant.tests))
                finally:
                    staged_module.write_bytes(original_bytes)
                    _purge_bytecode(staged_module)

                actual_sha = _sha256(staged_module)
                if actual_sha != expected_sha:
                    failures.append(f"{mutant.mutant_id}: byte restoration SHA-256 mismatch!")
                    break

                if verdict != "VALID_KILL":
                    failures.append(f"{mutant.mutant_id}: {verdict} ({mutant.property_broken})")
                    if verbose:
                        print(f"  -> {verdict} (SURVIVED / INVALID)")
                    continue

                killed += 1
                if verbose:
                    print(f"  -> VALID_KILL (restored sha256={actual_sha[:12]})")

            # Post-campaign full restoration & green verification
            _purge_bytecode()
            post_verdict = _verdict(runner(unique_tests))
            if post_verdict != "SURVIVED":
                failures.append(f"POSTFLIGHT_RESTORED_NOT_GREEN ({post_verdict})")
        finally:
            _bind_active_src_root(REPO / "src")
            _purge_bytecode()

    for path, before_sha in pre_digests.items():
        if _sha256(path) != before_sha:
            failures.append(f"FINAL_SHA_DRIFT: {path}")
    if _git_diff_targets() != pre_git_diff:
        failures.append("FINAL_GIT_DIFF_DRIFT on target modules")
    if _git_status_porcelain() != pre_git_status:
        failures.append("FINAL_GIT_STATUS_DRIFT on repository worktree")

    return killed, failures


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--only", action="append", default=[], help="run specific mutant IDs (e.g. M01)"
    )
    parser.add_argument("--list", action="store_true", help="list all 93 mutants and exit")
    parser.add_argument(
        "--subprocess",
        action="store_true",
        help="run each mutant in an isolated pytest subprocess instead of warm in-process runner",
    )
    args = parser.parse_args(argv)

    if len(MUTANTS) < 70:
        raise SystemExit(f"Wave 8 requires >= 70 mutants, found {len(MUTANTS)}")
    ids = [m.mutant_id for m in MUTANTS]
    if len(set(ids)) != len(ids):
        raise SystemExit("Duplicate mutant IDs detected")

    if args.list:
        for m in MUTANTS:
            print(f"{m.mutant_id}  {m.module.name:42s}  {m.property_broken}")
        return 0

    selected: Sequence[Mutant] = MUTANTS
    if args.only:
        wanted = {item.strip().upper() for item in args.only}
        selected = tuple(m for m in MUTANTS if m.mutant_id in wanted)
        if not selected:
            raise SystemExit(f"No mutant matched {sorted(wanted)}")

    killed, failures = run_campaign(selected, use_subprocess=args.subprocess, verbose=True)
    total = len(selected)
    rate = (100.0 * float(killed) / float(total)) if total else 0.0
    print(f"\n=== Wave 8 Mutation Summary: {killed}/{total} VALID_KILL ({rate:.2f}%) ===")
    if failures:
        for f in failures:
            print(f"  FAILURE: {f}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
