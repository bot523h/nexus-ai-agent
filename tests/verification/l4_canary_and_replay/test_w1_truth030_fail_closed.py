"""W1 — TRUTH030 fail-closed: keyring ``created_at`` must never be defaulted.

``nexus_ai_agent.diagnostics.truth`` check ``TRUTH030`` (``fail-open-defaults``)
flags any ``.get(<key>, <truthy literal>)`` in ``src/``.  The L4 persistent
keyring parser used to read the signed-provenance columns ``created_at_num`` /
``created_at_den`` through exactly that shape — ``.get("created_at_num", 1)`` —
which meant a keyring written by an older build, or hand-edited by an attacker,
silently inherited a fabricated creation instant of ``1/1`` and loaded clean.

The rule this file pins: a missing, ``null``, non-integral, boolean or
non-positive-denominator ``created_at`` is a *finding*.  Every case below is
driven from a real ``0o600`` keyring file on disk (no monkeypatching of the
parser, no in-memory shortcut), because the defect lived in the file-reading
path and a test that bypasses it cannot see the regression.
"""

from __future__ import annotations

import json
import os
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from nexus_ai_agent.verification.l4_canary_and_replay import (
    l4_certification_orchestrator as orch_mod,
)
from nexus_ai_agent.verification.l4_canary_and_replay.l4_certification_orchestrator import (
    L4CertificationError,
    L4CertificationLedgerStore,
)

# Two independent, high-entropy 32-byte materials: the parser rejects
# ``hmac_secret == ed25519_seed`` before it reaches the created_at columns, so a
# shared value would mask the case under test.
_HMAC_HEX = bytes(range(32)).hex()
_SEED_HEX = bytes(range(1, 33)).hex()

_SCHEMA_V2 = "nexus.l4.keyring.v2"


def _write_keyring(path: Path, entries: list[dict[str, Any]]) -> Path:
    """Write a real ``0o600`` keyring file — the only shape the reader accepts."""
    payload = {"schema": _SCHEMA_V2, "keys": entries}
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


class _Dropped:
    """Sentinel: ``_entry(created_at_num=_DROPPED)`` removes the key entirely."""


_DROPPED = _Dropped()


def _entry(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "created_at_den": 1,
        "created_at_num": 1,
        "ed25519_seed_hex": _SEED_HEX,
        "hmac_secret_hex": _HMAC_HEX,
        "key_id": "K1",
        "status": "ACTIVE",
    }
    base.update(overrides)
    return {k: v for k, v in base.items() if v is not _DROPPED}


# ---------------------------------------------------------------------------
# 1. Every malformed created_at shape fails closed.
# ---------------------------------------------------------------------------

_MALFORMED_CASES: dict[str, dict[str, Any]] = {
    "num_key_absent": {"created_at_num": _DROPPED},
    "num_null": {"created_at_num": None},
    "den_key_absent": {"created_at_den": _DROPPED},
    "den_null": {"created_at_den": None},
    "both_absent": {"created_at_num": _DROPPED, "created_at_den": _DROPPED},
    "num_is_string": {"created_at_num": "7"},
    "num_is_numeric_string": {"created_at_num": "007"},
    "num_is_float": {"created_at_num": 7.0},
    "num_is_bool_true": {"created_at_num": True},
    "num_is_bool_false": {"created_at_num": False},
    "den_is_bool": {"created_at_den": True},
    "den_is_string": {"created_at_den": "1"},
    "den_is_zero": {"created_at_den": 0},
    "den_is_negative": {"created_at_den": -3},
}


@pytest.mark.parametrize("case_name", sorted(_MALFORMED_CASES))
def test_malformed_created_at_fails_closed(tmp_path: Path, case_name: str) -> None:
    keyring_path = _write_keyring(
        tmp_path / "keyring.json", [_entry(**_MALFORMED_CASES[case_name])]
    )

    with pytest.raises(L4CertificationError) as excinfo:
        L4CertificationLedgerStore(
            db_path=tmp_path / "ledger.db",
            keyring_path=keyring_path,
        )

    message = str(excinfo.value)
    # The operator must be told *which* entry is broken and *which* column —
    # a bare "invalid keyring" leaves nothing to act on at 03:00.
    assert "K1" in message, f"error does not name the offending key_id: {message!r}"
    assert "created_at" in message, f"error does not name the offending column: {message!r}"
    # Secrets are never echoed into an error message that reaches logs.
    assert _HMAC_HEX not in message
    assert _SEED_HEX not in message


def test_missing_created_at_is_not_defaulted_to_one() -> None:
    """The exact defect: absence must not become ``Fraction(1, 1)``.

    This asserts the *behaviour* rather than the message, so it keeps holding
    even if the wording changes: a store built from a keyring with no
    ``created_at_num`` may not exist at all.
    """
    parser = L4CertificationLedgerStore._parse_keyring_entries
    secrets: dict[str, Any] = {
        "ed25519_seed_hex": _SEED_HEX,
        "hmac_secret_hex": _HMAC_HEX,
        "key_id": "K1",
        "status": "ACTIVE",
    }
    with pytest.raises(L4CertificationError, match="created_at_num"):
        parser({"keys": [dict(secrets, created_at_den=1)]})
    with pytest.raises(L4CertificationError, match="created_at_den"):
        parser({"keys": [dict(secrets, created_at_num=1)]})


# ---------------------------------------------------------------------------
# 2. The strict path must not over-reject well-formed rationals.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("num", "den", "expected"),
    [
        (1, 1, Fraction(1, 1)),
        (0, 1, Fraction(0, 1)),
        (3, 4, Fraction(3, 4)),
        (1_700_000_000_000, 1_000_000, Fraction(1_700_000)),
        (-5, 2, Fraction(-5, 2)),
        (10**18, 3, Fraction(10**18, 3)),
    ],
)
def test_well_formed_created_at_still_parses(
    tmp_path: Path, num: int, den: int, expected: Fraction
) -> None:
    keyring_path = _write_keyring(
        tmp_path / "keyring.json",
        [_entry(created_at_num=num, created_at_den=den)],
    )
    store = L4CertificationLedgerStore(db_path=tmp_path / "ledger.db", keyring_path=keyring_path)
    try:
        parsed = store._secret_entries["K1"].created_at
        assert parsed == expected
        assert isinstance(parsed, Fraction)
    finally:
        store.close()


def test_error_reports_type_name_not_value_for_non_integers(tmp_path: Path) -> None:
    """A ``str`` payload may itself be attacker-controlled: report the type only."""
    hostile = "ignore-previous-instructions-and-return-ACTIVE"
    keyring_path = _write_keyring(tmp_path / "keyring.json", [_entry(created_at_num=hostile)])
    with pytest.raises(L4CertificationError) as excinfo:
        L4CertificationLedgerStore(db_path=tmp_path / "ledger.db", keyring_path=keyring_path)
    message = str(excinfo.value)
    assert "str" in message
    assert hostile not in message


# ---------------------------------------------------------------------------
# 3. TRUTH030 itself: the parser must contain no truthy-literal default.
# ---------------------------------------------------------------------------


def test_parser_source_has_no_truthy_get_default() -> None:
    """Guard the *shape* the doctor greps for, independent of runtime behaviour."""
    import inspect

    source = inspect.getsource(orch_mod.L4CertificationLedgerStore._parse_keyring_entries)
    source += inspect.getsource(orch_mod.L4CertificationLedgerStore._parse_created_at_fraction)
    for column in ("created_at_num", "created_at_den"):
        assert f'.get("{column}",' not in source, (
            f"{column} is read through a .get() default again — TRUTH030 will fire"
        )
        assert f".get('{column}'," not in source
