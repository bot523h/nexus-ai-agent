"""W8 — an approval must be reviewable, not just a 64-character hex string.

Dual control here is sound on its own terms: approval is bound to
``(operation_id, payload_sha256)``, the digest is computed with JCS, and a
certifier with a different payload does *not* satisfy it (asserted below so the
property cannot regress).  What was missing is the other half of a review.

``POST /approve-operation`` answered with:

    {"approval_id": ..., "operation_id": ..., "payload_sha256": "<64 hex>", ...}

An approver was asked to authorise an operation having been shown only a digest
of the payload — no rendering of what it actually contained, no size, nothing to
compare against the change under review.  In practice that means the second
person clicks approve on a hash, which is indistinguishable from rubber-stamping
and leaves no evidence in the transcript that anything was examined.

The store now echoes the reviewed payload back when the caller supplied one (as
opposed to only a digest, where there is nothing to echo).  This is a deliberate
non-goal: the API does *not* get a "fetch payload by digest" endpoint.  The
digest is a commitment, not a content address; adding a resolver would turn the
approval table into a read oracle over arbitrary operation payloads, which is a
larger decision than this fix should make on its own.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
    jcs_sha256_hex,
)
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ActorRole,
    ActorStatus,
    L4CertificationLedgerStore,
)


# Resolved per-call rather than imported at module scope: a module-level import of
# a symbol the fix introduced turns "revert the fix" into a collection error,
# which proves nothing about behaviour.
def payload_digest_hex(payload: dict[str, Any]) -> str:
    from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
        payload_digest_hex as _impl,
    )

    return _impl(payload)


_PAYLOAD: dict[str, Any] = {
    "clip_asset_id": "asset-1",
    "in_point_us": 500_000,
    "out_point_us": 3_000_000,
}


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[L4CertificationLedgerStore]:
    with L4CertificationLedgerStore(tmp_path / "w8.sqlite3") as ledger:
        ledger.upsert_actor("app-Alice", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
        ledger.upsert_actor("cert-Bob", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
        yield ledger


# --------------------------------------------------------------------------- #
# the review gap
# --------------------------------------------------------------------------- #
def test_approval_response_shows_the_reviewed_payload(
    store: L4CertificationLedgerStore,
) -> None:
    record = store.record_approval("timeline.trim", _PAYLOAD, "app-Alice")
    body = record.to_dict()
    assert body["reviewed_payload"] == _PAYLOAD, (
        "the approver is given a digest but never the payload it commits to, so "
        f"there is nothing to review: {body}"
    )
    assert body["payload_bytes"] == len(
        '{"clip_asset_id":"asset-1","in_point_us":500000,"out_point_us":3000000}'
    )


def test_digest_only_approval_has_nothing_to_echo(
    store: L4CertificationLedgerStore,
) -> None:
    """With only a digest there is no payload to show — say so by omission.

    Returning an empty ``reviewed_payload`` would be worse than omitting the key:
    an empty object reads as "the payload is empty", not "unknown".
    """
    digest = payload_digest_hex(_PAYLOAD)
    body = store.record_approval("timeline.trim", digest, "app-Alice").to_dict()
    assert "reviewed_payload" not in body
    assert "payload_bytes" not in body
    assert body["payload_sha256"] == digest


def test_echoed_payload_matches_the_stored_digest(
    store: L4CertificationLedgerStore,
) -> None:
    """The echo must be the *same bytes* that were hashed, not a re-render.

    If the two ever diverged, the response would show one payload while the
    ledger committed to another — the exact confusion this fix exists to remove.
    """
    record = store.record_approval("timeline.trim", _PAYLOAD, "app-Alice")
    body = record.to_dict()
    assert jcs_sha256_hex(body["reviewed_payload"]) == body["payload_sha256"]
    assert body["payload_sha256"] == payload_digest_hex(_PAYLOAD)


def test_public_digest_helper_agrees_with_the_store(
    store: L4CertificationLedgerStore,
) -> None:
    """A client must not have to reimplement JCS to produce an approvable digest."""
    digest = payload_digest_hex(_PAYLOAD)
    assert digest == jcs_sha256_hex(_PAYLOAD)
    assert store.record_approval("timeline.trim", digest, "app-Alice").payload_sha256 == digest


def test_reviewed_payload_is_detached_from_the_caller(
    store: L4CertificationLedgerStore,
) -> None:
    """Mutating the caller's dict after approval must not rewrite the record."""
    payload = dict(_PAYLOAD)
    record = store.record_approval("timeline.trim", payload, "app-Alice")
    payload["out_point_us"] = 1
    assert record.to_dict()["reviewed_payload"] == _PAYLOAD


# --------------------------------------------------------------------------- #
# properties that must not regress while fixing the above
# --------------------------------------------------------------------------- #
def test_approval_does_not_cover_a_different_payload(
    store: L4CertificationLedgerStore,
) -> None:
    """The binding that makes dual control mean anything.

    An approval for payload A must not authorise certifying payload B for the
    same operation.  Asserted explicitly because it is the reason the digest is
    there in the first place.
    """
    store.record_approval("timeline.trim", _PAYLOAD, "app-Alice")
    different = {**_PAYLOAD, "out_point_us": 9_000_000}
    ok, approver = store._resolve_dual_control_approval_in_tx(
        store._open_connection(),
        operation_id="timeline.trim",
        payload_sha256=jcs_sha256_hex(different),
        certifier_actor_id="cert-Bob",
    )
    assert (ok, approver) == (False, None)


def test_approval_is_scoped_to_one_operation(
    store: L4CertificationLedgerStore,
) -> None:
    store.record_approval("timeline.trim", _PAYLOAD, "app-Alice")
    ok, approver = store._resolve_dual_control_approval_in_tx(
        store._open_connection(),
        operation_id="color.adjust_exposure",
        payload_sha256=jcs_sha256_hex(_PAYLOAD),
        certifier_actor_id="cert-Bob",
    )
    assert (ok, approver) == (False, None)


def test_reviewed_payload_is_never_persisted_as_a_column(
    store: L4CertificationLedgerStore,
) -> None:
    """The echo is a response field, not a new place payloads get stored.

    Persisting payloads would silently widen what a ledger dump exposes.
    """
    store.record_approval("timeline.trim", _PAYLOAD, "app-Alice")
    columns = {
        str(row["name"])
        for row in store._open_connection().execute("PRAGMA table_info(l4_certification_approvals)")
    }
    assert columns == {
        "approval_id",
        "operation_id",
        "payload_sha256",
        "approver_id",
        "approved_at",
    }
