"""Wave 7 multi-host lease fencing (``fenced_lease_consensus``).

The ledger is the single fencing authority: tokens are monotonic, expiry is
decided only by the ledger's own monotonic clock, stale tokens are refused with
``ABA_SPLIT_BRAIN_PREVENTED`` (the ABA case — a zombie writer replaying an old
token after a takeover — is the headline scenario), Lamport clocks follow
``L(e) = max(L_local, L_msg) + 1`` and a wall-clock skew beyond ``tau_max_skew``
is flagged as a :class:`ClockSkewAnomaly` without ever changing the ordering.
"""

from __future__ import annotations

import multiprocessing
import sqlite3
from collections.abc import Iterator
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from nexus_ai_agent.execution.multihost_fencing_and_dr import fenced_lease_consensus as flc

KEY = b"wave7-fencing-seal-key-0123456789"
WALL = 1_700_000_000_000_000_000
LEASE_NS = 60 * 10**9
PAYLOAD_A = "a" * 64
PAYLOAD_B = "b" * 64


class Clock:
    """Deterministic monotonic + wall clocks handed to the ledger."""

    def __init__(self, *, mono: int = 10**12, wall: int = WALL) -> None:
        self.mono = mono
        self.wall = wall

    def monotonic_ns(self) -> int:
        return self.mono

    def wall_ns(self) -> int:
        return self.wall

    def advance(self, ns: int) -> None:
        self.mono += ns
        self.wall += ns


@pytest.fixture()
def clock() -> Clock:
    return Clock()


@pytest.fixture()
def ledger(tmp_path: Path, clock: Clock) -> Iterator[flc.FencedLeaseLedger]:
    with flc.FencedLeaseLedger(
        tmp_path / "fence.sqlite3",
        sealing_key=KEY,
        monotonic_now_ns=clock.monotonic_ns,
        wall_now_ns=clock.wall_ns,
    ) as ledger:
        yield ledger


def _sha(char: str) -> str:
    return char * 64


# --------------------------------------------------------------------------- #
# token minting + lease lifecycle
# --------------------------------------------------------------------------- #
def test_grant_mints_a_monotonic_token_and_seals_itself(ledger: flc.FencedLeaseLedger) -> None:
    first = ledger.acquire_lease(
        "asset/hero", "host-a", lease_duration_ns=LEASE_NS, wall_clock_ns=WALL, monotonic_ns=10**12
    )
    second = ledger.acquire_lease(
        "asset/villain",
        "host-b",
        lease_duration_ns=LEASE_NS,
        wall_clock_ns=WALL,
        monotonic_ns=10**12,
    )
    assert first.disposition is flc.LeaseDisposition.GRANTED
    assert first.epoch_id == 1
    assert first.owner_host_id == "host-a"
    assert first.expires_at_ns == first.acquired_ns + LEASE_NS
    assert second.fencing_token > first.fencing_token > 0, "tokens are strictly monotonic"
    assert ledger.verify_grant_seal(first) and ledger.verify_grant_seal(second)
    assert "redacted" in repr(ledger) and KEY.decode() not in str(ledger)
    assert ledger.current_lease("asset/hero") == first
    assert ledger.current_lease("asset/none") is None


def test_same_owner_renews_and_other_host_is_refused(ledger: flc.FencedLeaseLedger) -> None:
    grant = ledger.acquire_lease(
        "asset/hero", "host-a", lease_duration_ns=LEASE_NS, wall_clock_ns=WALL, monotonic_ns=10**12
    )
    renewed = ledger.acquire_lease(
        "asset/hero", "host-a", lease_duration_ns=LEASE_NS, wall_clock_ns=WALL, monotonic_ns=10**12
    )
    assert renewed.disposition is flc.LeaseDisposition.RENEWED
    assert renewed.epoch_id == grant.epoch_id
    assert renewed.fencing_token > grant.fencing_token

    with pytest.raises(flc.LeaseHeldError) as held:
        ledger.acquire_lease(
            "asset/hero",
            "host-b",
            lease_duration_ns=LEASE_NS,
            wall_clock_ns=WALL,
            monotonic_ns=10**12,
        )
    assert held.value.holder.owner_host_id == "host-a"
    # The zombie renewal token is already stale the moment the renewal minted.
    with pytest.raises(flc.StaleFencingTokenError) as stale:
        ledger.verify_and_advance_storage_fence(
            "asset/hero",
            grant.fencing_token,
            PAYLOAD_A,
            wall_clock_ns=WALL,
            monotonic_ns=10**12,
        )
    assert stale.value.reason == "SUPERSEDED_FENCING_TOKEN"


def test_expired_lease_is_taken_over_into_a_new_epoch(
    ledger: flc.FencedLeaseLedger, clock: Clock
) -> None:
    grant = ledger.acquire_lease(
        "asset/hero", "host-a", lease_duration_ns=LEASE_NS, wall_clock_ns=WALL, monotonic_ns=10**12
    )
    with pytest.raises(flc.LeaseStillHeldError):
        ledger.attempt_fenced_takeover(
            "asset/hero",
            "host-b",
            clock.mono,
            wall_clock_ns=WALL,
            lease_duration_ns=LEASE_NS,
        )
    clock.advance(LEASE_NS + 1)
    takeover = ledger.attempt_fenced_takeover(
        "asset/hero",
        "host-b",
        clock.mono,
        wall_clock_ns=clock.wall,
        lease_duration_ns=LEASE_NS,
    )
    assert takeover.disposition is flc.LeaseDisposition.TAKEN_OVER
    assert takeover.epoch_id == grant.epoch_id + 1
    assert takeover.owner_host_id == "host-b"
    assert takeover.fencing_token > grant.fencing_token


def test_release_expires_the_lease_and_leaves_the_fence_untouched(
    ledger: flc.FencedLeaseLedger, clock: Clock
) -> None:
    grant = ledger.acquire_lease(
        "asset/hero", "host-a", lease_duration_ns=LEASE_NS, wall_clock_ns=WALL, monotonic_ns=10**12
    )
    ledger.release_lease(grant, wall_clock_ns=WALL, monotonic_ns=clock.mono)
    with pytest.raises(flc.StaleFencingTokenError) as expired:
        ledger.verify_and_advance_storage_fence(
            "asset/hero",
            grant.fencing_token,
            PAYLOAD_A,
            wall_clock_ns=WALL,
            monotonic_ns=clock.mono,
        )
    assert expired.value.reason == "EXPIRED_LEASE_TOKEN"
    # A released grant can no longer be released again.
    with pytest.raises(flc.StaleFencingTokenError):
        ledger.release_lease(grant, wall_clock_ns=WALL, monotonic_ns=clock.mono)
    forged = replace(grant, hmac_seal="00" * 32)
    with pytest.raises(flc.LeaseSealMismatchError):
        ledger.release_lease(forged, wall_clock_ns=WALL, monotonic_ns=clock.mono)


# --------------------------------------------------------------------------- #
# storage fence: the ABA / split-brain case
# --------------------------------------------------------------------------- #
def test_storage_fence_rejects_zombie_token_after_takeover(
    ledger: flc.FencedLeaseLedger, clock: Clock
) -> None:
    zombie = ledger.acquire_lease(
        "asset/hero", "host-a", lease_duration_ns=LEASE_NS, wall_clock_ns=WALL, monotonic_ns=10**12
    )
    first = ledger.verify_and_advance_storage_fence(
        "asset/hero", zombie.fencing_token, PAYLOAD_A, wall_clock_ns=WALL, monotonic_ns=clock.mono
    )
    assert first.committed_token == zombie.fencing_token
    assert first.previous_high_watermark == 0
    assert first.payload_sha256 == PAYLOAD_A
    assert ledger.verify_receipt_seal(first)
    assert ledger.storage_high_watermark("asset/hero") == zombie.fencing_token
    # Unknown resource never committed anything.
    assert ledger.storage_high_watermark("asset/other") == 0

    # host-a pauses (GC, network partition); its lease expires; host-b takes over.
    clock.advance(LEASE_NS + 1)
    winner = ledger.attempt_fenced_takeover(
        "asset/hero",
        "host-b",
        clock.mono,
        wall_clock_ns=clock.wall,
        lease_duration_ns=LEASE_NS,
    )
    winner_receipt = ledger.verify_and_advance_storage_fence(
        "asset/hero",
        winner.fencing_token,
        PAYLOAD_B,
        wall_clock_ns=clock.wall,
        monotonic_ns=clock.mono,
    )
    assert winner_receipt.previous_high_watermark == zombie.fencing_token

    # host-a resumes and replays its old token: the fence must refuse it even
    # though the payload differs — the token itself is what is obsolete (ABA).
    with pytest.raises(flc.StaleFencingTokenError) as refused:
        ledger.verify_and_advance_storage_fence(
            "asset/hero",
            zombie.fencing_token,
            _sha("c"),
            wall_clock_ns=clock.wall,
            monotonic_ns=clock.mono,
        )
    assert refused.value.reason == flc.ABA_SPLIT_BRAIN_PREVENTED
    assert "ABA_SPLIT_BRAIN_PREVENTED" in str(refused.value)
    # Replaying the live token is a stale replay too (<= high-watermark).
    with pytest.raises(flc.StaleFencingTokenError) as replay:
        ledger.verify_and_advance_storage_fence(
            "asset/hero",
            winner.fencing_token,
            PAYLOAD_B,
            wall_clock_ns=clock.wall,
            monotonic_ns=clock.mono,
        )
    assert replay.value.reason == flc.ABA_SPLIT_BRAIN_PREVENTED

    history = ledger.commit_history("asset/hero")
    assert [r.committed_token for r in history] == [zombie.fencing_token, winner.fencing_token]
    assert [r.previous_high_watermark for r in history] == [0, zombie.fencing_token]
    assert history[1].epoch_id == winner.epoch_id == 2


def test_storage_fence_rejects_unknown_or_cross_resource_tokens(
    ledger: flc.FencedLeaseLedger,
) -> None:
    grant = ledger.acquire_lease(
        "asset/hero", "host-a", lease_duration_ns=LEASE_NS, wall_clock_ns=WALL, monotonic_ns=10**12
    )
    with pytest.raises(flc.UnknownFencingTokenError):
        ledger.verify_and_advance_storage_fence(
            "asset/hero",
            grant.fencing_token + 99,
            PAYLOAD_A,
            wall_clock_ns=WALL,
            monotonic_ns=10**12,
        )
    with pytest.raises(flc.UnknownFencingTokenError):
        # A valid token of another resource is unknown for this one.
        ledger.verify_and_advance_storage_fence(
            "asset/other",
            grant.fencing_token,
            PAYLOAD_A,
            wall_clock_ns=WALL,
            monotonic_ns=10**12,
        )
    # A tampered persisted seal is refused when read back.
    conn = sqlite3.connect(ledger.path)
    conn.execute(
        "UPDATE lease_tokens SET hmac_seal = 'ff' WHERE fencing_token = ?", (grant.fencing_token,)
    )
    conn.commit()
    conn.close()
    with pytest.raises(flc.LeaseSealMismatchError):
        ledger.current_lease("asset/hero")


# --------------------------------------------------------------------------- #
# Lamport clocks + skew anomalies
# --------------------------------------------------------------------------- #
def test_lamport_clock_is_max_plus_one_and_never_goes_backwards(
    ledger: flc.FencedLeaseLedger,
) -> None:
    grant = ledger.acquire_lease(
        "asset/hero", "host-a", lease_duration_ns=LEASE_NS, wall_clock_ns=WALL, monotonic_ns=10**12
    )
    beat = ledger.heartbeat("host-b", wall_clock_ns=WALL, monotonic_ns=10**12)
    assert beat.lamport_clock == grant.lamport_clock + 1  # max(L_local, L_msg) + 1
    other = ledger.acquire_lease(
        "asset/villain",
        "host-c",
        lease_duration_ns=LEASE_NS,
        wall_clock_ns=WALL,
        monotonic_ns=10**12,
    )
    assert other.lamport_clock > beat.lamport_clock
    assert ledger.host_anomaly("host-b") is None
    assert ledger.host_anomaly("nobody") is None


def test_wall_clock_skew_beyond_tau_is_flagged_not_trusted(
    ledger: flc.FencedLeaseLedger, clock: Clock
) -> None:
    skewed = WALL + ledger.max_skew_ns + 5
    report = ledger.heartbeat("host-skewed", wall_clock_ns=skewed, monotonic_ns=10**12)
    assert report.anomaly is not None
    assert report.anomaly.host_id == "host-skewed"
    assert report.anomaly.skew_ns == report.skew_ns == ledger.max_skew_ns + 5
    assert report.anomaly.max_skew_ns == ledger.max_skew_ns
    assert report.anomaly.ordering_authority == "EPOCH_ID_FENCING_TOKEN_LAMPORT"
    assert ledger.host_anomaly("host-skewed") == report.anomaly
    # Drift (wall advancing faster than the host's own monotonic reading) is
    # flagged too — here with zero skew, so only the drift term fires.
    ledger.heartbeat("host-drift", wall_clock_ns=clock.wall, monotonic_ns=clock.mono)
    clock.advance(3_000_000_000)
    drift = ledger.heartbeat(
        "host-drift", wall_clock_ns=clock.wall, monotonic_ns=clock.mono - 3_000_000_000
    )
    assert drift.anomaly is not None
    assert drift.skew_ns == 0
    assert drift.anomaly.drift_ns == 3_000_000_000
    assert ledger.host_anomaly("host-drift") == drift.anomaly
    # ... and a skewed host can still acquire a lease: skew never orders anything.
    grant = ledger.acquire_lease(
        "asset/hero",
        "host-skewed",
        lease_duration_ns=LEASE_NS,
        wall_clock_ns=skewed,
        monotonic_ns=10**12,
    )
    assert grant.disposition is flc.LeaseDisposition.GRANTED


# --------------------------------------------------------------------------- #
# multi-process contention: exactly one winner
# --------------------------------------------------------------------------- #
def _contend(args: tuple[str, str, int]) -> tuple[str, str, int]:
    path, host, lease_ns = args
    ledger = flc.FencedLeaseLedger(path, sealing_key=KEY)
    try:
        grant = ledger.attempt_fenced_takeover(
            "asset/contended",
            host,
            0,  # the challenger's own monotonic reading (compared for skew only)
            wall_clock_ns=0,
            lease_duration_ns=lease_ns,
        )
    except flc.LeaseStillHeldError as error:
        return host, "REFUSED", error.holder.fencing_token
    except flc.FencingError as error:  # pragma: no cover - diagnostic only
        return host, type(error).__name__, -1
    finally:
        ledger.close()
    return host, "GRANTED", grant.fencing_token


def test_exactly_one_challenger_wins_under_multiprocess_contention(tmp_path: Path) -> None:
    path = str(tmp_path / "contended.sqlite3")
    challenger_count = 8
    lease_ns = 3_600 * 10**9
    # A real-clock ledger: the first lease is released so the takeover is allowed.
    with flc.FencedLeaseLedger(path, sealing_key=KEY) as ledger:
        grant = ledger.acquire_lease(
            "asset/contended",
            "host-original",
            lease_duration_ns=lease_ns,
            wall_clock_ns=0,
            monotonic_ns=0,
        )
        ledger.release_lease(grant, wall_clock_ns=0, monotonic_ns=0)

    context = multiprocessing.get_context("fork")
    with ProcessPoolExecutor(max_workers=challenger_count, mp_context=context) as pool:
        outcomes = list(
            pool.map(
                _contend,
                [(path, f"host-{index}", lease_ns) for index in range(challenger_count)],
            )
        )

    winners = [host for host, outcome, _ in outcomes if outcome == "GRANTED"]
    refused = [host for host, outcome, _ in outcomes if outcome == "REFUSED"]
    assert len(winners) == 1, outcomes
    assert len(refused) == challenger_count - 1, outcomes
    winning_token = next(token for host, outcome, token in outcomes if outcome == "GRANTED")
    assert all(token == winning_token for _, outcome, token in outcomes if outcome == "REFUSED")

    with flc.FencedLeaseLedger(path, sealing_key=KEY) as ledger:
        live = ledger.current_lease("asset/contended")
        assert live is not None and live.owner_host_id == winners[0]
        assert live.fencing_token == winning_token
        assert live.epoch_id == 2 and live.disposition is flc.LeaseDisposition.TAKEN_OVER


# --------------------------------------------------------------------------- #
# validation, canonicalisation and lifecycle
# --------------------------------------------------------------------------- #
def test_canonical_seal_bytes_are_rfc8785_shaped_and_order_independent() -> None:
    left = flc.canonical_seal_bytes({"b": 1, "a": "x", "z": [3, 2]})
    right = flc.canonical_seal_bytes({"z": [3, 2], "a": "x", "b": 1})
    assert left == right == b'{"a":"x","b":1,"z":[3,2]}'
    assert flc.canonical_seal_bytes({"n": 1.5}) == b'{"n":1.5}'


def test_constructor_and_argument_validation(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="sealing_key"):
        flc.FencedLeaseLedger(tmp_path / "x.sqlite3", sealing_key=b"short")
    with pytest.raises(ValueError, match="max_skew_ns"):
        flc.FencedLeaseLedger(tmp_path / "x.sqlite3", sealing_key=KEY, max_skew_ns=-1)
    with pytest.raises(ValueError, match="max_skew_ns"):
        flc.FencedLeaseLedger(tmp_path / "x.sqlite3", sealing_key=KEY, max_skew_ns="1")  # type: ignore[arg-type]
    ledger = flc.FencedLeaseLedger(tmp_path / "ok.sqlite3", sealing_key=KEY)
    ledger.close()
    ledger.close()  # idempotent
    with pytest.raises(flc.ClosedLedgerError):
        ledger.acquire_lease(
            "asset/hero", "host-a", lease_duration_ns=LEASE_NS, wall_clock_ns=WALL, monotonic_ns=1
        )
    with pytest.raises(flc.ClosedLedgerError):
        ledger.__enter__()
    assert ledger.path == tmp_path / "ok.sqlite3"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"resource_key": ""}, "resource_key"),
        ({"resource_key": "bad\x00key"}, "resource_key"),
        ({"owner_host_id": ""}, "owner_host_id"),
        ({"lease_duration_ns": 0}, "lease_duration_ns"),
        ({"lease_duration_ns": "10"}, "lease_duration_ns"),
        ({"wall_clock_ns": None}, "wall_clock_ns"),
        ({"monotonic_ns": 1.5}, "monotonic_ns"),
    ],
)
def test_acquire_lease_validates_its_arguments(
    ledger: flc.FencedLeaseLedger, kwargs: dict[str, object], message: str
) -> None:
    base: dict[str, object] = {
        "resource_key": "asset/hero",
        "owner_host_id": "host-a",
        "lease_duration_ns": LEASE_NS,
        "wall_clock_ns": WALL,
        "monotonic_ns": 10**12,
    }
    base.update(kwargs)
    with pytest.raises(ValueError, match=message):
        ledger.acquire_lease(**base)  # type: ignore[arg-type]


def test_fence_and_takeover_validate_their_arguments(ledger: flc.FencedLeaseLedger) -> None:
    with pytest.raises(ValueError, match="payload_sha256"):
        ledger.verify_and_advance_storage_fence(
            "asset/hero", 1, "zz", wall_clock_ns=WALL, monotonic_ns=1
        )
    with pytest.raises(ValueError, match="fencing_token"):
        ledger.verify_and_advance_storage_fence(
            "asset/hero", 0, PAYLOAD_A, wall_clock_ns=WALL, monotonic_ns=1
        )
    with pytest.raises(ValueError, match="challenger_host_id"):
        ledger.attempt_fenced_takeover(
            "asset/hero", "", 0, wall_clock_ns=WALL, lease_duration_ns=LEASE_NS
        )
    with pytest.raises(ValueError, match="lease_duration_ns"):
        ledger.attempt_fenced_takeover(
            "asset/hero", "host", 0, wall_clock_ns=WALL, lease_duration_ns=-5
        )
    with pytest.raises(ValueError, match="host_id"):
        ledger.heartbeat("", wall_clock_ns=WALL, monotonic_ns=1)
    with pytest.raises(ValueError, match="resource_key"):
        ledger.current_lease("")
    with pytest.raises(ValueError, match="resource_key"):
        ledger.commit_history("")
    with pytest.raises(ValueError, match="host_id"):
        ledger.host_anomaly("")


def test_expired_holder_is_taken_over_by_acquire_and_orphaned_rows_fail_closed(
    ledger: flc.FencedLeaseLedger, clock: Clock
) -> None:
    first = ledger.acquire_lease(
        "asset/hero",
        "host-a",
        lease_duration_ns=LEASE_NS,
        wall_clock_ns=WALL,
        monotonic_ns=clock.mono,
    )
    clock.advance(LEASE_NS)
    second = ledger.acquire_lease(
        "asset/hero",
        "host-b",
        lease_duration_ns=LEASE_NS,
        wall_clock_ns=clock.wall,
        monotonic_ns=clock.mono,
    )
    assert second.disposition is flc.LeaseDisposition.TAKEN_OVER
    assert second.epoch_id == first.epoch_id + 1
    # The superseded holder can neither release nor commit.
    with pytest.raises(flc.StaleFencingTokenError) as superseded:
        ledger.release_lease(first, wall_clock_ns=clock.wall, monotonic_ns=clock.mono)
    assert superseded.value.reason == "SUPERSEDED_FENCING_TOKEN"

    conn = sqlite3.connect(ledger.path)
    try:
        # A resource row whose token row vanished: treated as never held.
        conn.execute("DELETE FROM lease_tokens WHERE resource_key = 'asset/ghost'")
        conn.execute(
            "INSERT INTO lease_resources (resource_key, high_watermark_token, epoch_id,"
            " owner_host_id, acquired_ns, lease_duration_ns, expires_at_ns, lamport_clock,"
            " hmac_seal) VALUES ('asset/ghost', 4242, 1, 'ghost', 0, 1, 1, 1, 'x')"
        )
        conn.commit()
        ghost = ledger.acquire_lease(
            "asset/ghost",
            "host-a",
            lease_duration_ns=LEASE_NS,
            wall_clock_ns=WALL,
            monotonic_ns=clock.mono,
        )
        assert ghost.disposition is flc.LeaseDisposition.TAKEN_OVER and ghost.epoch_id == 1
        # A tampered token seal is refused by the fence itself.
        conn.execute(
            "UPDATE lease_tokens SET hmac_seal = '00' WHERE fencing_token = ?",
            (second.fencing_token,),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(flc.LeaseSealMismatchError):
        ledger.verify_and_advance_storage_fence(
            "asset/hero",
            second.fencing_token,
            PAYLOAD_A,
            wall_clock_ns=clock.wall,
            monotonic_ns=clock.mono,
        )
    with pytest.raises(ValueError, match="hexadecimal"):
        ledger.verify_and_advance_storage_fence(
            "asset/hero", ghost.fencing_token, "z" * 64, wall_clock_ns=WALL, monotonic_ns=clock.mono
        )


def test_tampered_persisted_receipt_is_refused_by_commit_history(
    ledger: flc.FencedLeaseLedger, clock: Clock
) -> None:
    grant = ledger.acquire_lease(
        "asset/hero",
        "host-a",
        lease_duration_ns=LEASE_NS,
        wall_clock_ns=WALL,
        monotonic_ns=clock.mono,
    )
    ledger.verify_and_advance_storage_fence(
        "asset/hero", grant.fencing_token, PAYLOAD_A, wall_clock_ns=WALL, monotonic_ns=clock.mono
    )
    conn = sqlite3.connect(ledger.path)
    conn.execute("UPDATE storage_fence_commits SET hmac_seal = 'ff'")
    conn.commit()
    conn.close()
    with pytest.raises(flc.LeaseSealMismatchError):
        ledger.commit_history("asset/hero")
    # A resource row that disappeared entirely: the grant's own expiry applies.
    second = ledger.acquire_lease(
        "asset/villain",
        "host-b",
        lease_duration_ns=LEASE_NS,
        wall_clock_ns=WALL,
        monotonic_ns=clock.mono,
    )
    conn = sqlite3.connect(ledger.path)
    conn.execute("DELETE FROM lease_resources WHERE resource_key = 'asset/villain'")
    conn.commit()
    conn.close()
    receipt = ledger.verify_and_advance_storage_fence(
        "asset/villain",
        second.fencing_token,
        PAYLOAD_B,
        wall_clock_ns=WALL,
        monotonic_ns=clock.mono,
    )
    assert receipt.committed_token == second.fencing_token
