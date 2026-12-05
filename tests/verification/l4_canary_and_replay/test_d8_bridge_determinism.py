"""ADDENDUM-6 Part C — D8 determinism test for ``StudioUnifiedAuthorityBridge``.

D8 asserts the bridge's authority proof is *deterministic*: the same canonical
input, resolved through the same ACTIVE channel binding, yields the same
JCS (RFC 8785) SHA-256 digest on every trial. This file runs K >= 3 trials,
prints every 64-hex digest, and proves the negative controls — a synthetic
probe and a tampered canonical tuple — never satisfy the replay gate.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from nexus_ai_agent.adapters.studio_directory_bridge import (
    StudioAuthorityBridgeError,
    StudioUnifiedAuthorityBridge,
)
from nexus_ai_agent.adapters.studio_principal_auth import StudioPrincipalAuthStore
from nexus_ai_agent.nagar.ibpc.authority import StudioRole
from nexus_ai_agent.provenance.canonicalization import (
    CanonicalizationScheme,
    canonical_digest,
)

PROJECT = "proj-d8"
TENANT = "ten-d8"
OWNER_ID = "prn_" + "d" * 32
_FIXED_NOW = "2026-11-26T00:00:00+00:00"


def _seed(tmp_path: Path) -> StudioPrincipalAuthStore:
    """One tenant, one project, one OWNER with an ACTIVE studio binding."""
    store = StudioPrincipalAuthStore(tmp_path / "studio_auth.sqlite3", now=lambda: _FIXED_NOW)
    store.ensure_project(PROJECT, tenant_id=TENANT)
    store.register_principal(
        OWNER_ID,
        tenant_id=TENANT,
        raw_token="tok-d8-owner-secret",
        display_name="Owner",
        allow_system_bootstrap=True,
    )
    store.grant_membership(
        PROJECT, OWNER_ID, role=StudioRole.OWNER, granted_by="system", allow_system_bootstrap=True
    )
    store.bind_channel(
        OWNER_ID,
        channel="studio",
        external_subject="subject-d8",
        user_id=1,
        chat_id=2,
        allow_system_bootstrap=True,
    )
    return store


def _binding(store: StudioPrincipalAuthStore) -> str:
    ref = store.default_binding_for(OWNER_ID)
    assert ref is not None
    return ref


def _jcs_hex(proof: Any) -> str:
    """The 64-hex JCS SHA-256 of a proof's canonical tuple (no ``sha256:``)."""
    digest = canonical_digest(proof.to_canonical_dict(), CanonicalizationScheme.JCS_RFC8785_V2)
    assert digest.startswith("sha256:"), digest
    return digest[len("sha256:") :]


def test_d8_bridge_proof_is_deterministic_across_k_trials(tmp_path: Path) -> None:
    store = _seed(tmp_path)
    try:
        bridge = StudioUnifiedAuthorityBridge(store, now=lambda: _FIXED_NOW)
        binding_ref = _binding(store)

        k = 5
        digests: list[str] = []
        for _ in range(k):
            proof = bridge.verify_worker_execution_authority(
                principal_id=OWNER_ID,
                project_id=PROJECT,
                tenant_id=TENANT,
                binding_ref=binding_ref,
            )
            assert proof.verify_integrity() is True
            digests.append(_jcs_hex(proof))

        # print every 64-hex digest for the record
        for idx, digest in enumerate(digests, start=1):
            print(f"D8-trial-{idx}: {digest}")

        # every trial is 64 hex chars and identical -> deterministic
        assert all(len(d) == 64 for d in digests)
        assert len(set(digests)) == 1, f"digests diverged: {set(digests)}"
        assert digests[0] == digests[-1]
    finally:
        store.close()


def test_d8_negative_control_synthetic_probe_never_satisfies_the_gate(
    tmp_path: Path,
) -> None:
    """A synthetic probe (a foreign binding) must never produce the canonical digest."""
    store = _seed(tmp_path)
    try:
        bridge = StudioUnifiedAuthorityBridge(store, now=lambda: _FIXED_NOW)
        binding_ref = _binding(store)

        # the legitimate proof's digest
        legit = bridge.verify_worker_execution_authority(
            principal_id=OWNER_ID,
            project_id=PROJECT,
            tenant_id=TENANT,
            binding_ref=binding_ref,
        )
        legit_hex = _jcs_hex(legit)

        # a synthetic probe: a binding_ref that belongs to nobody -> the bridge
        # fails closed and never mints a proof, so the gate is not satisfied
        with pytest.raises(StudioAuthorityBridgeError):
            bridge.verify_worker_execution_authority(
                principal_id=OWNER_ID,
                project_id=PROJECT,
                tenant_id=TENANT,
                binding_ref="studio:ten-d8:prn_synthetic_probe",
            )

        # a hand-built synthetic canonical tuple that mimics the proof but with a
        # wrong binding_ref must NOT hash to the legitimate digest
        synthetic = legit.to_canonical_dict()
        synthetic["binding_ref"] = "studio:ten-d8:prn_synthetic_probe"
        synthetic_hex = canonical_digest(synthetic, CanonicalizationScheme.JCS_RFC8785_V2)[
            len("sha256:") :
        ]
        assert synthetic_hex != legit_hex
        print(f"D8-legit:    {legit_hex}")
        print(f"D8-synthetic:{synthetic_hex}")
    finally:
        store.close()


def test_d8_negative_control_tampered_tuple_diverges(tmp_path: Path) -> None:
    store = _seed(tmp_path)
    try:
        bridge = StudioUnifiedAuthorityBridge(store, now=lambda: _FIXED_NOW)
        binding_ref = _binding(store)
        proof = bridge.verify_worker_execution_authority(
            principal_id=OWNER_ID,
            project_id=PROJECT,
            tenant_id=TENANT,
            binding_ref=binding_ref,
        )
        canonical_hex = _jcs_hex(proof)

        # tampering any field of the canonical tuple changes the digest
        for field in ("principal_id", "project_id", "role"):
            tampered = proof.to_canonical_dict()
            tampered[field] = f"tampered-{field}"
            tampered_hex = canonical_digest(tampered, CanonicalizationScheme.JCS_RFC8785_V2)[
                len("sha256:") :
            ]
            assert tampered_hex != canonical_hex, field
        print(f"D8-canonical:{canonical_hex}")
    finally:
        store.close()
