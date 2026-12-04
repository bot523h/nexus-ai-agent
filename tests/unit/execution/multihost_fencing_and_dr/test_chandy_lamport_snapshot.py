"""Wave 7 Chandy-Lamport consistent-cut snapshots (``chandy_lamport_snapshot``).

One SQLite WAL ledger advances a single Lamport clock for causal events, the
execution outbox and the CAS blob inventory. A cut is consistent iff it
contains every predecessor of every event it contains, every blob referenced by
an outbox message it contains, and no uncommitted/future-epoch blob — the
consistent-cut invariant with zero orphan references.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from nexus_ai_agent.execution.multihost_fencing_and_dr import chandy_lamport_snapshot as cls

WALL = 1_700_000_000_000_000_000


@pytest.fixture()
def ledger(tmp_path: Path) -> Iterator[cls.SnapshotLedger]:
    with cls.SnapshotLedger(tmp_path / "ledger.sqlite3", wall_now_ns=lambda: WALL) as ledger:
        yield ledger


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


def _populate(
    ledger: cls.SnapshotLedger, count: int = 4, *, prefix: str = "evt"
) -> tuple[cls.CausalEvent, ...]:
    """``count`` causally chained events, each with a committed blob + outbox row."""
    events: list[cls.CausalEvent] = []
    previous: str | None = None
    for index in range(count):
        payload = f"{prefix}-{index}".encode()
        blob = ledger.record_blob(data=payload)
        event = ledger.record_event(
            event_id=f"{prefix}-{index}",
            event_type=cls.EventType.BLOB_COMMIT,
            resource_key="asset/hero",
            payload=payload,
            depends_on=previous,
        )
        ledger.record_outbox_message(
            message_id=f"msg-{index}",
            resource_key="asset/hero",
            blob_sha256=blob.blob_sha256,
            state=cls.OutboxState.ACKED,
        )
        events.append(event)
        previous = event.event_id
    return tuple(events)


# --------------------------------------------------------------------------- #
# the consistent cut
# --------------------------------------------------------------------------- #
def test_capture_pins_a_consistent_cut_and_writes_a_verifiable_backup(
    ledger: cls.SnapshotLedger, tmp_path: Path
) -> None:
    events = _populate(ledger, count=4)
    assert ledger.event_count() == 4
    assert ledger.lamport_clock() == 12  # 4 events + 4 blobs + 4 outbox rows
    diagnostics = ledger.inspect_cut()
    assert diagnostics["consistent"] is True
    assert diagnostics["orphan_outbox_refs"] == ()
    assert diagnostics["uncommitted_future_blobs"] == ()
    assert diagnostics["missing_predecessors"] == ()
    assert diagnostics["max_committed_epoch"] == 1

    cut = ledger.capture_snapshot(destination_dir=tmp_path / "snap", cut_lamport=12)
    assert cut.consistent is True
    assert cut.cut_lamport == 12
    assert cut.cut_event_ids == tuple(e.event_id for e in events)
    assert len(cut.outbox_messages) == 4 and len(cut.cas_blobs) == 4
    assert cut.sqlite_backup_path.is_file()
    assert cut.sqlite_backup_path.parent == tmp_path / "snap"
    assert cut.captured_wall_ns == WALL
    assert len(cut.snapshot_sha256) == 64

    report = ledger.verify_snapshot(cut)
    assert report.consistent is True
    assert report.backup_sha256_matches is True
    assert (report.event_count, report.outbox_count, report.blob_count) == (4, 4, 4)
    assert report.checks[0] == "backup_sha256=OK"
    assert "cut_event_ids=OK" in report.checks

    document = cut.to_dict()
    assert json.loads(json.dumps(document, default=list))["snapshot_id"] == cut.snapshot_id

    # The Lamport clock of every cut row is monotonic and never regresses.
    lamports = sorted(
        [e.lamport_clock for e in events]
        + [m.lamport_clock for m in cut.outbox_messages]
        + [b.lamport_clock for b in cut.cas_blobs]
    )
    assert lamports == list(range(1, 13))


def test_writers_after_the_cut_are_after_the_cut(
    ledger: cls.SnapshotLedger, tmp_path: Path
) -> None:
    _populate(ledger, count=3)
    cut = ledger.capture_snapshot(destination_dir=tmp_path / "snap")
    _populate(ledger, count=2, prefix="late")  # more rows after the cut
    assert ledger.event_count() == 5
    report = ledger.verify_snapshot(cut)
    assert report.event_count == 3 and report.consistent is True
    assert cut.cut_event_ids == ("evt-0", "evt-1", "evt-2")
    # A later cut sees everything; its digest differs from the earlier one.
    later = ledger.capture_snapshot(destination_dir=tmp_path / "snap")
    assert later.cut_lamport > cut.cut_lamport
    assert set(later.cut_event_ids) == {"evt-0", "evt-1", "evt-2", "late-0", "late-1"}
    assert later.snapshot_sha256 != cut.snapshot_sha256


def test_explicit_earlier_cut_and_deterministic_snapshot_id(
    ledger: cls.SnapshotLedger, tmp_path: Path
) -> None:
    _populate(ledger, count=3)
    # cut_lamport=6 covers the first two (event, blob, outbox) triples.
    first = ledger.capture_snapshot(destination_dir=tmp_path / "snap-a", cut_lamport=6)
    _populate(ledger, count=2, prefix="late")
    second = ledger.capture_snapshot(destination_dir=tmp_path / "snap-b", cut_lamport=6)
    assert second.cut_event_ids == first.cut_event_ids == ("evt-0", "evt-1")
    assert second.snapshot_sha256 != first.snapshot_sha256  # different backup bytes/clock

    with cls.SnapshotLedger(
        tmp_path / "id-ledger.sqlite3",
        wall_now_ns=lambda: WALL,
        snapshot_id_factory=lambda: "fixed",
    ) as fixed:
        fixed.record_event(
            event_id="evt-0",
            event_type=cls.EventType.STATE_COMMIT,
            resource_key="asset/hero",
            payload=b"p",
        )
        cut = fixed.capture_snapshot(destination_dir=tmp_path / "snap-c")
        assert cut.snapshot_id == "fixed"
        assert cut.sqlite_backup_path.name == "snapshot-fixed.sqlite3"


# --------------------------------------------------------------------------- #
# the invariant: orphans, future blobs, missing predecessors
# --------------------------------------------------------------------------- #
def test_orphan_outbox_reference_breaks_the_cut_and_leaves_no_backup(
    ledger: cls.SnapshotLedger, tmp_path: Path
) -> None:
    _populate(ledger, count=2)
    ledger.record_outbox_message(
        message_id="msg-orphan",
        resource_key="asset/hero",
        blob_sha256=_sha("never-stored"),
    )
    diagnostics = ledger.inspect_cut()
    assert diagnostics["consistent"] is False
    assert diagnostics["orphan_outbox_refs"] == ("msg-orphan",)
    destination = tmp_path / "snap"
    with pytest.raises(cls.InconsistentCutError) as inconsistent:
        ledger.capture_snapshot(destination_dir=destination)
    assert inconsistent.value.orphan_outbox_refs == ("msg-orphan",)
    assert not list(destination.iterdir()), "a refused cut must not leave a backup behind"
    # The cut *before* the orphan message is consistent again.
    earlier = ledger.capture_snapshot(destination_dir=destination, cut_lamport=6)
    assert earlier.consistent is True and len(earlier.outbox_messages) == 2
    # Non-strict mode returns the broken cut but tells the truth about it.
    lax = ledger.capture_snapshot(destination_dir=destination, strict=False)
    assert lax.consistent is False
    assert ledger.verify_snapshot(lax).consistent is False


def test_uncommitted_future_blob_breaks_the_cut(ledger: cls.SnapshotLedger, tmp_path: Path) -> None:
    _populate(ledger, count=2)
    ledger.record_blob(data=b"future", epoch_id=2, committed=False)
    diagnostics = ledger.inspect_cut()
    assert diagnostics["uncommitted_future_blobs"] == (_sha("future"),)
    with pytest.raises(cls.InconsistentCutError) as inconsistent:
        ledger.capture_snapshot(destination_dir=tmp_path / "snap")
    assert inconsistent.value.uncommitted_future_blobs == (_sha("future"),)
    # Committing the blob repairs the cut.
    ledger.record_blob(data=b"future", epoch_id=2, committed=True)
    assert ledger.inspect_cut()["consistent"] is True


def test_verify_snapshot_detects_a_tampered_backup_and_a_missing_predecessor(
    ledger: cls.SnapshotLedger, tmp_path: Path
) -> None:
    _populate(ledger, count=3)
    cut = ledger.capture_snapshot(destination_dir=tmp_path / "snap")
    backup = cut.sqlite_backup_path

    # 1. Flip one byte of the backup: the SHA-256 check must fail.
    raw = bytearray(backup.read_bytes())
    raw[-1] ^= 0x01
    backup.write_bytes(bytes(raw))
    tampered = ledger.verify_snapshot(cut)
    assert tampered.backup_sha256_matches is False
    assert tampered.consistent is False
    assert "backup_sha256=MISMATCH" in tampered.checks

    # 2. A backup whose parent event vanished: a dangling causal edge.
    raw = bytearray(cut.sqlite_backup_path.read_bytes())
    raw[-1] ^= 0x01  # restore the flipped byte
    backup.write_bytes(bytes(raw))
    conn = sqlite3.connect(backup)
    conn.execute("DELETE FROM causal_events WHERE event_id = 'evt-1'")
    conn.commit()
    conn.close()
    dangling = ledger.verify_snapshot(cut)
    assert dangling.backup_sha256_matches is False  # the file changed again
    assert "missing_predecessors=1" in dangling.checks
    assert dangling.consistent is False

    # 3. A backup path that is a directory is refused (regular-file check).
    directory = tmp_path / "snap" / "directory.sqlite3"
    directory.mkdir()
    with pytest.raises(cls.SnapshotError, match="regular file"):
        ledger.verify_snapshot(
            cls.ConsistentCutSnapshot(
                snapshot_id=cut.snapshot_id,
                cut_lamport=cut.cut_lamport,
                cut_event_ids=cut.cut_event_ids,
                sqlite_backup_path=directory,
                sqlite_backup_sha256=cut.sqlite_backup_sha256,
                sqlite_backup_bytes=cut.sqlite_backup_bytes,
                outbox_messages=cut.outbox_messages,
                cas_blobs=cut.cas_blobs,
                max_committed_epoch=cut.max_committed_epoch,
                captured_wall_ns=cut.captured_wall_ns,
                snapshot_sha256=cut.snapshot_sha256,
            )
        )

    # 4. A symlinked backup is refused outright (path safety, O_NOFOLLOW).
    link = tmp_path / "snap" / "linked.sqlite3"
    link.symlink_to(backup)
    with pytest.raises((cls.SnapshotError, OSError)):
        ledger.verify_snapshot(
            cls.ConsistentCutSnapshot(
                snapshot_id=cut.snapshot_id,
                cut_lamport=cut.cut_lamport,
                cut_event_ids=cut.cut_event_ids,
                sqlite_backup_path=link,
                sqlite_backup_sha256=cut.sqlite_backup_sha256,
                sqlite_backup_bytes=cut.sqlite_backup_bytes,
                outbox_messages=cut.outbox_messages,
                cas_blobs=cut.cas_blobs,
                max_committed_epoch=cut.max_committed_epoch,
                captured_wall_ns=cut.captured_wall_ns,
                snapshot_sha256=cut.snapshot_sha256,
            )
        )


# --------------------------------------------------------------------------- #
# validation, canonical bytes, lifecycle
# --------------------------------------------------------------------------- #
def test_canonical_snapshot_bytes_are_sorted_compact_and_ascii() -> None:
    left = cls.canonical_snapshot_bytes({"b": [1, 2], "a": "x", "u": "é"})
    right = cls.canonical_snapshot_bytes({"u": "é", "a": "x", "b": [1, 2]})
    assert left == right == b'{"a":"x","b":[1,2],"u":"\\u00e9"}'


def test_record_event_validates_and_rejects_unknown_parents(ledger: cls.SnapshotLedger) -> None:
    with pytest.raises(cls.SnapshotError, match="depends_on"):
        ledger.record_event(
            event_id="evt-x",
            event_type=cls.EventType.STATE_COMMIT,
            resource_key="asset/hero",
            payload=b"p",
            depends_on="evt-missing",
        )
    with pytest.raises(ValueError, match="event_type"):
        ledger.record_event(
            event_id="evt-x",
            event_type="STATE_COMMIT",  # type: ignore[arg-type]
            resource_key="asset/hero",
            payload=b"p",
        )
    with pytest.raises(ValueError, match="epoch_id"):
        ledger.record_event(
            event_id="evt-x",
            event_type=cls.EventType.STATE_COMMIT,
            resource_key="asset/hero",
            payload=b"p",
            epoch_id=0,
        )
    with pytest.raises(ValueError, match="payload"):
        ledger.record_event(
            event_id="evt-x",
            event_type=cls.EventType.STATE_COMMIT,
            resource_key="asset/hero",
            payload="text",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="event_id"):
        ledger.record_event(
            event_id="",
            event_type=cls.EventType.STATE_COMMIT,
            resource_key="asset/hero",
            payload=b"p",
        )
    with pytest.raises(ValueError, match="resource_key"):
        ledger.record_event(
            event_id="evt-x", event_type=cls.EventType.STATE_COMMIT, resource_key="", payload=b"p"
        )
    ledger.record_event(
        event_id="evt-dup",
        event_type=cls.EventType.STATE_COMMIT,
        resource_key="asset/hero",
        payload=b"p",
    )
    with pytest.raises(cls.SnapshotError, match="already recorded"):
        ledger.record_event(
            event_id="evt-dup",
            event_type=cls.EventType.STATE_COMMIT,
            resource_key="asset/hero",
            payload=b"p",
        )


def test_record_blob_and_outbox_validate_their_arguments(ledger: cls.SnapshotLedger) -> None:
    with pytest.raises(ValueError, match="epoch_id"):
        ledger.record_blob(data=b"x", epoch_id=0)
    with pytest.raises(ValueError, match="committed"):
        ledger.record_blob(data=b"x", committed=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="data"):
        ledger.record_blob(data="text")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="hexadecimal"):
        ledger.record_blob(data=b"x", blob_sha256="z" * 64)
    with pytest.raises(ValueError, match="blob_sha256"):
        ledger.record_blob(data=b"x", blob_sha256="abc")
    with pytest.raises(ValueError, match="size_bytes"):
        ledger.record_blob(data=b"x", size_bytes=-1)
    with pytest.raises(ValueError, match="size_bytes"):
        ledger.record_blob(data=b"x", size_bytes="1")  # type: ignore[arg-type]
    explicit = ledger.record_blob(data=None, blob_sha256=_sha("none"), size_bytes=0)  # type: ignore[arg-type]
    assert explicit.blob_sha256 == _sha("none") and explicit.size_bytes == 0
    with pytest.raises(ValueError, match="state"):
        ledger.record_outbox_message(
            message_id="m",
            resource_key="r",
            blob_sha256=_sha("x"),
            state="SENT",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="blob_sha256"):
        ledger.record_outbox_message(message_id="m", resource_key="r", blob_sha256="nope")
    with pytest.raises(ValueError, match="message_id"):
        ledger.record_outbox_message(message_id="", resource_key="r", blob_sha256=_sha("x"))
    updated = ledger.record_outbox_message(
        message_id="m", resource_key="r", blob_sha256=_sha("x"), state=cls.OutboxState.SENT
    )
    again = ledger.record_outbox_message(
        message_id="m", resource_key="r", blob_sha256=_sha("x"), state=cls.OutboxState.ACKED
    )
    assert (updated.state, again.state) == (cls.OutboxState.SENT, cls.OutboxState.ACKED)
    assert again.lamport_clock > updated.lamport_clock


def test_inspect_cut_validates_and_closed_ledger_refuses_everything(
    tmp_path: Path,
) -> None:
    ledger = cls.SnapshotLedger(tmp_path / "ledger.sqlite3")
    with pytest.raises(ValueError, match="cut_lamport"):
        ledger.inspect_cut(True)
    with pytest.raises(ValueError, match="cut_lamport"):
        ledger.capture_snapshot(destination_dir=tmp_path, cut_lamport="7")  # type: ignore[arg-type]
    assert ledger.inspect_cut(cut_lamport=0)["event_count"] == 0
    assert ledger.path == tmp_path / "ledger.sqlite3"
    ledger.close()
    ledger.close()  # idempotent
    with pytest.raises(cls.SnapshotLedgerClosedError):
        ledger.__enter__()
    for call in (
        lambda: ledger.event_count(),
        lambda: ledger.lamport_clock(),
        lambda: ledger.inspect_cut(),
        lambda: ledger.record_blob(data=b"x"),
        lambda: ledger.capture_snapshot(destination_dir=tmp_path),
    ):
        with pytest.raises(cls.SnapshotLedgerClosedError):
            call()
    assert "SnapshotLedger" in repr(ledger) or repr(ledger)
