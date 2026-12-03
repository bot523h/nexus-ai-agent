"""W7 — dual control assumes one identity has one spelling. It did not.

Dual control here is enforced by an exact string comparison:
``approver_id != certifier_actor_id``.  That comparison is only worth anything if
actor ids are unique *as identities* rather than as byte strings, and nothing
made them so:

    upsert_actor("app-Drake", role=APPROVER)     # row 1
    upsert_actor("APP-DRAKE", role=CERTIFIER)    # row 2, accepted

SQLite compares ``TEXT`` byte-exactly, so one person legitimately held two
identities with two roles, approved their own operation, and then passed the
self-approval check because the strings differed.  Reproduced against the real
resolver before the fix: ``(True, "app-Drake")``.

This is not a hypothetical: operator-supplied ids arrive from spreadsheets, SSO
display names and CLI arguments, where case is noise rather than signal.  The fix
is in three layers so it does not depend on any single one:

1. ``upsert_actor`` refuses a case variant of an existing id (the error an
   operator actually sees);
2. a ``UNIQUE INDEX ... ON (lower(actor_id))`` makes the database refuse it too,
   so a direct SQL client cannot reintroduce the duplicate;
3. the dual-control comparisons use ``casefold()``, so even a ledger built before
   this change cannot satisfy dual control with two spellings of one id.

Note the deliberate asymmetry: ids are case-*insensitively unique* but are still
*stored and displayed* exactly as given.  Silently lowercasing would rewrite
existing approvals' provenance and make two different historic ids look like one.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from nexus_ai_agent.verification.l4_canary_and_replay.deterministic_replay_oracle import (
    jcs_sha256_hex,
)
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    ActorRole,
    ActorStatus,
    InvalidCertificationRequestError,
    L4CertificationLedgerStore,
)


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[L4CertificationLedgerStore]:
    with L4CertificationLedgerStore(tmp_path / "w7.sqlite3") as ledger:
        yield ledger


def test_case_variant_registration_is_rejected(
    store: L4CertificationLedgerStore,
) -> None:
    store.upsert_actor("app-Drake", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
    with pytest.raises(InvalidCertificationRequestError) as exc:
        store.upsert_actor("APP-DRAKE", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
    message = str(exc.value)
    assert "case-insensitive" in message
    # The message must name the collision so the operator can fix it.
    assert "APP-DRAKE" in message and "app-Drake" in message


@pytest.mark.parametrize(
    "variant",
    ["APP-DRAKE", "App-Drake", "app-drake", "aPP-dRAKE"],
)
def test_every_case_variant_collides(store: L4CertificationLedgerStore, variant: str) -> None:
    store.upsert_actor("app-Drake", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
    with pytest.raises(InvalidCertificationRequestError):
        store.upsert_actor(variant, role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)


def test_same_id_update_still_works(store: L4CertificationLedgerStore) -> None:
    """Case-insensitive uniqueness must not make ids immutable."""
    store.upsert_actor("app-Drake", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
    store.upsert_actor("app-Drake", role=ActorRole.CERTIFIER, status=ActorStatus.SUSPENDED)
    actor = store.get_actor("app-Drake")
    assert actor is not None
    assert actor.role is ActorRole.CERTIFIER
    assert actor.status is ActorStatus.SUSPENDED


def test_id_is_stored_exactly_as_given(store: L4CertificationLedgerStore) -> None:
    """Uniqueness is case-insensitive; storage is not silently lowercased.

    Lowercasing on write would rewrite the provenance of every existing approval
    and make two historically distinct ids collapse into one.
    """
    store.upsert_actor("App-Drake", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
    assert store.get_actor("App-Drake") is not None
    assert store.get_actor("app-drake") is None


def test_database_refuses_the_duplicate_too(store: L4CertificationLedgerStore) -> None:
    """A direct SQL client must not be able to reintroduce the duplicate.

    The Python check is the friendly error; this constraint is the guarantee.
    """
    store.upsert_actor("app-Drake", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
    with pytest.raises(sqlite3.IntegrityError):
        store._open_connection().execute(
            "INSERT INTO l4_certification_actors VALUES ('APP-DRAKE','OWNER','ACTIVE','x')"
        )


def test_self_approval_rejected_across_case_spellings(
    store: L4CertificationLedgerStore,
) -> None:
    store.upsert_actor("app-Drake", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
    with pytest.raises(InvalidCertificationRequestError) as exc:
        store.record_approval(
            "timeline.trim", {"x": 1}, "app-Drake", certifier_actor_id="APP-DRAKE"
        )
    assert "self-approval" in str(exc.value).lower()


def test_dual_control_cannot_be_satisfied_by_a_case_twin(
    store: L4CertificationLedgerStore,
) -> None:
    """The original exploit, at the resolver that certification actually calls.

    A ledger written *before* this fix can already contain both spellings, so the
    resolver must not rely on the write-time check alone.
    """
    store.upsert_actor("app-Drake", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
    store.upsert_actor("cert-other", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
    store.record_approval("timeline.trim", {"x": 1}, "app-Drake")

    conn = store._open_connection()
    # Simulate the pre-fix ledger: inject the case twin past upsert_actor. The
    # unique index refuses it, so drop and rebuild the index for this assertion —
    # the point is that the *resolver* holds even when the data does not.
    conn.execute("DROP INDEX IF EXISTS idx_l4_actors_casefold_unique")
    conn.execute(
        "INSERT INTO l4_certification_actors VALUES ('APP-DRAKE','CERTIFIER','ACTIVE','x')"
    )
    conn.commit()

    payload_sha = jcs_sha256_hex({"x": 1})
    # Before the fix this returned (True, "app-Drake"): the twin's own approval
    # satisfied dual control.  Now the case-insensitive comparison recognises it
    # as self-approval and fails closed with the explicit dual-control error.
    with pytest.raises(InvalidCertificationRequestError) as exc:
        store._resolve_dual_control_approval_in_tx(
            conn,
            operation_id="timeline.trim",
            payload_sha256=payload_sha,
            certifier_actor_id="APP-DRAKE",
        )
    assert "self-approval" in str(exc.value).lower(), (
        "an approval by 'app-Drake' must not satisfy dual control for certifier "
        f"'APP-DRAKE'; got {exc.value}"
    )


def test_genuinely_distinct_approver_still_satisfies_dual_control(
    store: L4CertificationLedgerStore,
) -> None:
    """The fix must not break the legitimate two-person path."""
    store.upsert_actor("app-Alice", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
    store.upsert_actor("cert-Bob", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
    store.record_approval("timeline.trim", {"x": 1}, "app-Alice")

    ok, approver = store._resolve_dual_control_approval_in_tx(
        store._open_connection(),
        operation_id="timeline.trim",
        payload_sha256=jcs_sha256_hex({"x": 1}),
        certifier_actor_id="cert-Bob",
    )
    assert (ok, approver) == (True, "app-Alice")


def test_reopening_a_ledger_keeps_the_constraint(tmp_path: Path) -> None:
    """``_init_schema`` is idempotent, and the index must survive a reopen."""
    db = tmp_path / "reopen.sqlite3"
    with L4CertificationLedgerStore(db) as ledger:
        ledger.upsert_actor("app-Drake", role=ActorRole.APPROVER, status=ActorStatus.ACTIVE)
    with L4CertificationLedgerStore(db) as ledger:
        with pytest.raises(InvalidCertificationRequestError):
            ledger.upsert_actor("APP-DRAKE", role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)


def test_blank_actor_id_is_rejected(store: L4CertificationLedgerStore) -> None:
    for bad in ("", "   "):
        with pytest.raises(InvalidCertificationRequestError):
            store.upsert_actor(bad, role=ActorRole.CERTIFIER, status=ActorStatus.ACTIVE)
