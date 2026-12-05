"""Coverage: the validation-branch helpers of the editorial-trim API.

The HTTP happy-path suites post well-formed clips; the helpers below only fire on
malformed input.  These tests drive each refusal arm directly so the whole-file
coverage of ``studio_editorial_trim_api`` reaches the floor.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from nexus_ai_agent.api.studio_editorial_trim_api import (
    _allen_closure_sync,
    _editorial_trim_sync,
    _float_sequence,
    _parse_editorial_clip,
    _parse_exact_fraction,
    _parse_rational_time,
    _strict_float,
    _strict_int,
)


# --------------------------------------------------------------------------- #
# _strict_int / _strict_float
# --------------------------------------------------------------------------- #
def test_strict_int_rejects_bool_and_non_int() -> None:
    with pytest.raises(HTTPException) as exc:
        _strict_int(True, "x")
    assert exc.value.detail == "invalid_x"
    with pytest.raises(HTTPException):
        _strict_int("5", "x")


def test_strict_float_rejects_bool() -> None:
    with pytest.raises(HTTPException) as exc:
        _strict_float(True, "x")
    assert exc.value.detail == "invalid_x"


def test_strict_float_rejects_non_finite() -> None:
    with pytest.raises(HTTPException) as exc:
        _strict_float(float("inf"), "x")
    assert exc.value.detail == "non_finite_x"
    with pytest.raises(HTTPException) as exc:
        _strict_float(float("nan"), "x")
    assert exc.value.detail == "non_finite_x"


def test_float_sequence_rejects_empty_and_non_sequence() -> None:
    with pytest.raises(HTTPException) as exc:
        _float_sequence([], "x")
    assert exc.value.detail == "invalid_x"
    with pytest.raises(HTTPException):
        _float_sequence("abc", "x")


def test_float_sequence_rejects_negative_when_not_allowed() -> None:
    with pytest.raises(HTTPException) as exc:
        _float_sequence([1.0, -2.0], "x")
    assert exc.value.detail == "negative_x"
    # allowed when allow_negative=True
    assert _float_sequence([-1.0], "x", allow_negative=True) == [-1.0]


# --------------------------------------------------------------------------- #
# _parse_exact_fraction
# --------------------------------------------------------------------------- #
def test_parse_exact_fraction_rejects_bool_and_float() -> None:
    for bad in (True, 1.5):
        with pytest.raises(HTTPException) as exc:
            _parse_exact_fraction(bad, "t")
        assert exc.value.detail == "float_or_bool_rejected_for_t"


def test_parse_exact_fraction_rejects_bad_string() -> None:
    for bad in ("", "1.5", "1e5", "abc", "1/0"):
        with pytest.raises(HTTPException) as exc:
            _parse_exact_fraction(bad, "t")
        assert exc.value.detail == "invalid_rational_t"


def test_parse_exact_fraction_accepts_int_string_and_mapping() -> None:
    from fractions import Fraction

    assert _parse_exact_fraction(3, "t") == Fraction(3, 1)
    assert _parse_exact_fraction("3/4", "t") == Fraction(3, 4)
    assert _parse_exact_fraction({"numerator": 1, "denominator": 4}, "t") == Fraction(1, 4)
    assert _parse_exact_fraction({"numerator": 2}, "t") == Fraction(2, 1)


def test_parse_exact_fraction_rejects_bad_mapping() -> None:
    for bad in (
        {"numerator": 1.0, "denominator": 2},
        {"numerator": 1, "denominator": 0},
        {"numerator": "x", "denominator": 2},
        {"numerator": True, "denominator": 2},
        {"numerator": 1, "denominator": False},
    ):
        with pytest.raises(HTTPException) as exc:
            _parse_exact_fraction(bad, "t")
        assert exc.value.detail == "invalid_rational_t"


def test_parse_exact_fraction_rejects_unsupported_type() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_exact_fraction([1, 2], "t")
    assert exc.value.detail == "invalid_rational_t"


# --------------------------------------------------------------------------- #
# _parse_rational_time
# --------------------------------------------------------------------------- #
def test_parse_rational_time_rejects_float_or_bool() -> None:
    for bad in (True, 1.5):
        with pytest.raises(HTTPException) as exc:
            _parse_rational_time(bad, "t")
        assert exc.value.detail == "float_or_bool_rejected_for_t"


def test_parse_rational_time_ticks_mapping_rejects_bad_time_base() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_rational_time({"ticks": 10, "time_base": "0/1"}, "t")
    assert exc.value.detail == "invalid_t_time_base"


def test_parse_rational_time_ticks_mapping_rejects_bad_ticks() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_rational_time({"ticks": "x", "time_base": "24/1"}, "t")
    assert exc.value.detail.startswith("invalid_t.ticks")


# --------------------------------------------------------------------------- #
# _parse_editorial_clip
# --------------------------------------------------------------------------- #
def test_parse_editorial_clip_rejects_non_mapping() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_editorial_clip("nope")
    assert exc.value.detail == "invalid_clip_object"


def test_parse_editorial_clip_rejects_bad_clip_id() -> None:
    with pytest.raises(HTTPException) as exc:
        _parse_editorial_clip({"clip_id": "", "source_in": "0", "source_out": "1"})
    assert exc.value.detail == "invalid_clip_id"


# --------------------------------------------------------------------------- #
# _allen_closure_sync
# --------------------------------------------------------------------------- #
def test_allen_closure_sync_rejects_non_mapping_nodes() -> None:
    with pytest.raises(HTTPException) as exc:
        _allen_closure_sync({"nodes": "not-a-list"})
    assert exc.value.detail == "invalid_nodes"


def test_allen_closure_sync_rejects_non_mapping_constraints() -> None:
    with pytest.raises(HTTPException) as exc:
        _allen_closure_sync({"nodes": ["a"], "constraints": "nope"})
    assert exc.value.detail == "invalid_constraints"


def test_allen_closure_sync_rejects_bad_constraint_entry() -> None:
    with pytest.raises(HTTPException) as exc:
        _allen_closure_sync({"nodes": ["a", "b"], "constraints": ["not-a-mapping"]})
    assert exc.value.detail == "invalid_constraint_entry"


def test_allen_closure_sync_rejects_bad_relations() -> None:
    with pytest.raises(HTTPException) as exc:
        _allen_closure_sync(
            {"nodes": ["a", "b"], "constraints": [{"from": "a", "to": "b", "relations": "bad"}]}
        )
    assert exc.value.detail == "invalid_constraint_relations"


def test_allen_closure_sync_rejects_unknown_relation() -> None:
    with pytest.raises(HTTPException) as exc:
        _allen_closure_sync(
            {
                "nodes": ["a", "b"],
                "constraints": [{"from": "a", "to": "b", "relations": [{"rel": "not_a_relation"}]}],
            }
        )
    assert exc.value.detail == "unknown_allen_relation"


def test_allen_closure_sync_rejects_bad_clips() -> None:
    with pytest.raises(HTTPException) as exc:
        _allen_closure_sync({"nodes": ["a"], "clips": "nope"})
    assert exc.value.detail == "invalid_clips"


def test_allen_closure_sync_rejects_non_mapping_clip_interval() -> None:
    with pytest.raises(HTTPException) as exc:
        _allen_closure_sync({"nodes": ["a"], "clips": ["not-a-mapping"]})
    assert exc.value.detail == "invalid_clip_interval"


def test_allen_closure_sync_rejects_bad_span() -> None:
    with pytest.raises(HTTPException) as exc:
        _allen_closure_sync(
            {
                "nodes": ["a"],
                "clips": [{"clip_id": "c1", "start": "1", "end": "0"}],
            }
        )
    assert exc.value.detail == {"code": "INVALID_SPAN"}


# --------------------------------------------------------------------------- #
# _editorial_trim_sync
# --------------------------------------------------------------------------- #
def test_editorial_trim_sync_rejects_bad_clips() -> None:
    with pytest.raises(HTTPException) as exc:
        _editorial_trim_sync({"operator": "ripple", "clips": "nope"})
    assert exc.value.detail == "invalid_clips"


def test_editorial_trim_sync_rejects_bad_trim_edge() -> None:
    with pytest.raises(HTTPException) as exc:
        _editorial_trim_sync(
            {
                "operator": "ripple",
                "clips": [
                    {
                        "clip_id": "c1",
                        "asset_id": "a",
                        "timeline_in": "0",
                        "timeline_out": "10",
                        "source_in": "0",
                        "source_out": "10",
                        "source_max_bound": "20",
                    }
                ],
                "target_clip_id": "c1",
                "edge": "not_an_edge",
                "delta": "1",
            }
        )
    assert exc.value.detail == "invalid_trim_edge"


def test_editorial_trim_sync_rejects_unsupported_operator() -> None:
    with pytest.raises(HTTPException) as exc:
        _editorial_trim_sync(
            {
                "operator": "not_a_real_operator",
                "clips": [
                    {
                        "clip_id": "c1",
                        "asset_id": "a",
                        "timeline_in": "0",
                        "timeline_out": "10",
                        "source_in": "0",
                        "source_out": "10",
                        "source_max_bound": "20",
                    }
                ],
            }
        )
    assert exc.value.detail == "unsupported_operator:not_a_real_operator"


def test_editorial_trim_sync_rejects_bad_clip_object() -> None:
    with pytest.raises(HTTPException) as exc:
        _editorial_trim_sync({"operator": "ripple", "clips": ["not-a-mapping"]})
    assert exc.value.detail == "invalid_clip_object"


# --------------------------------------------------------------------------- #
# Happy-path trim operations (ripple, roll, slip, slide) and the INVALID_CLIP
# handler — these were uncovered because the validation tests above all refused.
# --------------------------------------------------------------------------- #
def _contiguous_clips() -> list[dict[str, object]]:
    """Three contiguous 24fps clips with media handles, as API dicts."""
    return [
        {
            "clip_id": "c1",
            "asset_id": "asset_1",
            "timeline_in": "0",
            "timeline_out": "100/24",
            "source_in": "50/24",
            "source_out": "150/24",
            "source_min_bound": "0",
            "source_max_bound": "300/24",
        },
        {
            "clip_id": "c2",
            "asset_id": "asset_2",
            "timeline_in": "100/24",
            "timeline_out": "200/24",
            "source_in": "50/24",
            "source_out": "150/24",
            "source_min_bound": "0",
            "source_max_bound": "300/24",
        },
        {
            "clip_id": "c3",
            "asset_id": "asset_3",
            "timeline_in": "200/24",
            "timeline_out": "300/24",
            "source_in": "50/24",
            "source_out": "150/24",
            "source_min_bound": "0",
            "source_max_bound": "300/24",
        },
    ]


def test_parse_editorial_clip_invalid_clip_handler() -> None:
    """A clip that constructs an invalid EditorialClip maps to INVALID_CLIP."""
    # timeline_out before timeline_in is an EditorialTrimError.
    with pytest.raises(HTTPException) as exc:
        _parse_editorial_clip(
            {
                "clip_id": "c1",
                "timeline_in": "100/24",
                "timeline_out": "0",
                "source_in": "0",
                "source_out": "100/24",
                "source_max_bound": "200/24",
            }
        )
    assert exc.value.detail == {"code": "INVALID_CLIP"}


def test_editorial_trim_sync_ripple_happy_path() -> None:
    result = _editorial_trim_sync(
        {
            "operator": "ripple",
            "clips": _contiguous_clips(),
            "target_clip_id": "c1",
            "edge": "IN",
            "delta": "25/24",
        }
    )
    assert isinstance(result, dict)


def test_editorial_trim_sync_roll_happy_path() -> None:
    result = _editorial_trim_sync(
        {
            "operator": "roll",
            "clips": _contiguous_clips(),
            "left_clip_id": "c1",
            "right_clip_id": "c2",
            "delta": "25/24",
        }
    )
    assert isinstance(result, dict)


def test_editorial_trim_sync_slip_happy_path() -> None:
    result = _editorial_trim_sync(
        {
            "operator": "slip",
            "clips": _contiguous_clips(),
            "target_clip_id": "c1",
            "source_delta": "25/24",
        }
    )
    assert isinstance(result, dict)


def test_editorial_trim_sync_slide_happy_path() -> None:
    result = _editorial_trim_sync(
        {
            "operator": "slide",
            "clips": _contiguous_clips(),
            "prev_clip_id": "c1",
            "target_clip_id": "c2",
            "next_clip_id": "c3",
            "timeline_delta": "30/24",
        }
    )
    assert isinstance(result, dict)


def test_allen_closure_sync_happy_path() -> None:
    """The allen-closure happy path appends clip intervals and returns topology."""
    result = _allen_closure_sync(
        {
            "nodes": ["a"],
            "clips": [{"clip_id": "c1", "start": "0", "end": "10"}],
        }
    )
    assert "closure" in result
    assert "topology" in result
