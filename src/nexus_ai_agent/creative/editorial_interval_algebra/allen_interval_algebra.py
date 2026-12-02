"""James F. Allen's (1983) 13-Relation Interval Algebra over Exact Media Time Q.

Implements:
1. ``RationalTimeSpan``: non-empty half-open rational interval ``[start, end)``
   built over :class:`~nexus_ai_agent.creative.composition.rational_time.RationalTime`,
   rejecting ``float`` and ``bool`` inputs with ``TypeError``.
2. ``AllenRelation``: the 13 mutually exclusive and jointly exhaustive binary
   relations between non-empty intervals over ``(Q, <)``.
3. ``compute_allen_relation``, ``converse_allen_relation``, and the exact
   ``13 x 13`` transitivity composition table ``compose_allen_relations``.
4. ``AllenConstraintNetwork``: Allen's ``O(n^3)`` worklist path-consistency
   (algebraic closure) algorithm ``R_ik <- R_ik intersect (R_ij o R_jk)``.
5. ``analyze_timeline_topology``: exact rational gap, sample-accurate cut,
   overlap/transition, and span-conservation audit over editorial tracks.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
from types import MappingProxyType
from typing import Any, Final

from nexus_ai_agent.creative.composition.rational_time import (
    RationalTime,
    TimeRange,
    common_time_base,
)

__all__ = [
    "ALLEN_COMPOSITION_TABLE",
    "ALL_ALLEN_RELATIONS",
    "AllenConsistencyReport",
    "AllenConstraintNetwork",
    "AllenRelation",
    "RationalTimeSpan",
    "TimelineClipInterval",
    "TimelineTopologyAudit",
    "analyze_timeline_topology",
    "compose_allen_relations",
    "compute_allen_relation",
    "converse_allen_relation",
    "make_rational_time",
    "validate_exact_fraction",
    "validate_rational_time",
]


def validate_exact_fraction(value: Any, *, name: str = "value") -> Fraction:
    """Validate an exact rational value (Fraction or int), rejecting float and bool."""
    if isinstance(value, (bool, float)):
        raise TypeError(f"{name} must be an exact Fraction or int, not {type(value).__name__}")
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value, 1)
    raise TypeError(f"{name} must be an exact Fraction or int, got {type(value).__name__}")


def validate_rational_time(value: Any, *, name: str = "time") -> RationalTime:
    """Validate a RationalTime instance, explicitly rejecting float and bool ticks."""
    if isinstance(value, (bool, float)):
        raise TypeError(f"{name} must be a RationalTime, not {type(value).__name__}")
    if not isinstance(value, RationalTime):
        raise TypeError(f"{name} must be a RationalTime, got {type(value).__name__}")
    raw_val: object = value.value
    if isinstance(raw_val, bool) or not isinstance(raw_val, int):
        raise TypeError(f"{name}.value must be an int (not bool)")
    raw_tb: object = value.time_base
    if isinstance(raw_tb, (bool, float)) or not isinstance(raw_tb, Fraction):
        raise TypeError(f"{name}.time_base must be a Fraction")
    return value


def make_rational_time(ticks: Any, time_base: Any = Fraction(1, 1)) -> RationalTime:
    """Construct a RationalTime while strictly rejecting bool and float inputs."""
    if isinstance(ticks, (bool, float)) or not isinstance(ticks, int):
        raise TypeError(f"ticks must be an exact int (not bool/float), got {type(ticks).__name__}")
    tb = validate_exact_fraction(time_base, name="time_base")
    if tb <= 0:
        raise ValueError(f"time_base must be strictly positive, got {tb}")
    return RationalTime(ticks, tb)


def rational_time_from_exact_seconds(
    seconds: Fraction, preferred_base: Fraction = Fraction(1, 1)
) -> RationalTime:
    """Represent exact ``seconds`` in Q as a RationalTime aligned to ``preferred_base``."""
    sec = validate_exact_fraction(seconds, name="seconds")
    pref = validate_exact_fraction(preferred_base, name="preferred_base")
    if pref <= 0:
        raise ValueError("preferred_base must be > 0")
    base = common_time_base(Fraction(1, sec.denominator), pref)
    ticks = sec / base
    return RationalTime(int(ticks.numerator), base)


@dataclass(frozen=True)
class RationalTimeSpan:
    """Non-empty half-open rational interval ``[start, end)`` with ``start < end``."""

    start: RationalTime
    end: RationalTime

    def __post_init__(self) -> None:
        s = validate_rational_time(self.start, name="start")
        e = validate_rational_time(self.end, name="end")
        if e.seconds <= s.seconds:
            raise ValueError(
                f"RationalTimeSpan requires non-empty interval start < end; "
                f"got [{s.seconds}, {e.seconds})"
            )

    @property
    def duration(self) -> RationalTime:
        return self.end - self.start

    @property
    def start_seconds(self) -> Fraction:
        return self.start.seconds

    @property
    def end_seconds(self) -> Fraction:
        return self.end.seconds

    @property
    def duration_seconds(self) -> Fraction:
        return self.end.seconds - self.start.seconds

    def to_time_range(self) -> TimeRange:
        return TimeRange(start=self.start, duration=self.duration)

    @classmethod
    def from_time_range(cls, time_range: TimeRange) -> RationalTimeSpan:
        if isinstance(time_range, (bool, float)) or not isinstance(time_range, TimeRange):
            raise TypeError(f"time_range must be a TimeRange, got {type(time_range).__name__}")
        validate_rational_time(time_range.start, name="time_range.start")
        validate_rational_time(time_range.duration, name="time_range.duration")
        return cls(start=time_range.start, end=time_range.end)

    @classmethod
    def from_fractions(
        cls,
        start: Any,
        end: Any,
        time_base: Any = Fraction(1, 1),
    ) -> RationalTimeSpan:
        s_frac = validate_exact_fraction(start, name="start")
        e_frac = validate_exact_fraction(end, name="end")
        tb = validate_exact_fraction(time_base, name="time_base")
        if tb <= 0:
            raise ValueError("time_base must be > 0")
        return cls(
            start=rational_time_from_exact_seconds(s_frac, tb),
            end=rational_time_from_exact_seconds(e_frac, tb),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_seconds": f"{self.start_seconds.numerator}/{self.start_seconds.denominator}",
            "end_seconds": f"{self.end_seconds.numerator}/{self.end_seconds.denominator}",
            "duration_seconds": (
                f"{self.duration_seconds.numerator}/{self.duration_seconds.denominator}"
            ),
        }


class AllenRelation(str, Enum):
    """James F. Allen's (1983) 13 basic binary interval relations."""

    BEFORE = "BEFORE"
    AFTER = "AFTER"
    MEETS = "MEETS"
    MET_BY = "MET_BY"
    OVERLAPS = "OVERLAPS"
    OVERLAPPED_BY = "OVERLAPPED_BY"
    STARTS = "STARTS"
    STARTED_BY = "STARTED_BY"
    DURING = "DURING"
    CONTAINS = "CONTAINS"
    FINISHES = "FINISHES"
    FINISHED_BY = "FINISHED_BY"
    EQUALS = "EQUALS"

    @property
    def symbol(self) -> str:
        return _ALLEN_SYMBOLS[self]


_ALLEN_SYMBOLS: Final[Mapping[AllenRelation, str]] = MappingProxyType(
    {
        AllenRelation.BEFORE: "<",
        AllenRelation.AFTER: ">",
        AllenRelation.MEETS: "m",
        AllenRelation.MET_BY: "mi",
        AllenRelation.OVERLAPS: "o",
        AllenRelation.OVERLAPPED_BY: "oi",
        AllenRelation.STARTS: "s",
        AllenRelation.STARTED_BY: "si",
        AllenRelation.DURING: "d",
        AllenRelation.CONTAINS: "di",
        AllenRelation.FINISHES: "f",
        AllenRelation.FINISHED_BY: "fi",
        AllenRelation.EQUALS: "=",
    }
)

ALL_ALLEN_RELATIONS: Final[frozenset[AllenRelation]] = frozenset(AllenRelation)

_CONVERSE_MAP: Final[Mapping[AllenRelation, AllenRelation]] = MappingProxyType(
    {
        AllenRelation.BEFORE: AllenRelation.AFTER,
        AllenRelation.AFTER: AllenRelation.BEFORE,
        AllenRelation.MEETS: AllenRelation.MET_BY,
        AllenRelation.MET_BY: AllenRelation.MEETS,
        AllenRelation.OVERLAPS: AllenRelation.OVERLAPPED_BY,
        AllenRelation.OVERLAPPED_BY: AllenRelation.OVERLAPS,
        AllenRelation.STARTS: AllenRelation.STARTED_BY,
        AllenRelation.STARTED_BY: AllenRelation.STARTS,
        AllenRelation.DURING: AllenRelation.CONTAINS,
        AllenRelation.CONTAINS: AllenRelation.DURING,
        AllenRelation.FINISHES: AllenRelation.FINISHED_BY,
        AllenRelation.FINISHED_BY: AllenRelation.FINISHES,
        AllenRelation.EQUALS: AllenRelation.EQUALS,
    }
)


def _coerce_span(span: Any, *, name: str) -> RationalTimeSpan:
    if isinstance(span, RationalTimeSpan):
        return span
    if isinstance(span, TimeRange):
        return RationalTimeSpan.from_time_range(span)
    raise TypeError(f"{name} must be a RationalTimeSpan or TimeRange, got {type(span).__name__}")


def compute_allen_relation(span_a: RationalTimeSpan, span_b: RationalTimeSpan) -> AllenRelation:
    """Compute the unique exact Allen relation R(A, B) over Q."""
    a = _coerce_span(span_a, name="span_a")
    b = _coerce_span(span_b, name="span_b")
    x_lo = a.start_seconds
    x_hi = a.end_seconds
    y_lo = b.start_seconds
    y_hi = b.end_seconds

    if x_hi < y_lo:
        return AllenRelation.BEFORE
    if x_lo > y_hi:
        return AllenRelation.AFTER
    if x_hi == y_lo:
        return AllenRelation.MEETS
    if x_lo == y_hi:
        return AllenRelation.MET_BY
    if x_lo < y_lo and y_lo < x_hi and x_hi < y_hi:
        return AllenRelation.OVERLAPS
    if y_lo < x_lo and x_lo < y_hi and y_hi < x_hi:
        return AllenRelation.OVERLAPPED_BY
    if x_lo == y_lo and x_hi < y_hi:
        return AllenRelation.STARTS
    if x_lo == y_lo and x_hi > y_hi:
        return AllenRelation.STARTED_BY
    if y_lo < x_lo and x_hi < y_hi:
        return AllenRelation.DURING
    if x_lo < y_lo and x_hi > y_hi:
        return AllenRelation.CONTAINS
    if y_lo < x_lo and x_hi == y_hi:
        return AllenRelation.FINISHES
    if x_lo < y_lo and x_hi == y_hi:
        return AllenRelation.FINISHED_BY
    return AllenRelation.EQUALS


def converse_allen_relation(rel: AllenRelation) -> AllenRelation:
    """Return the exact algebraic converse relation R^~ so R(B, A) == converse(R(A, B))."""
    if not isinstance(rel, AllenRelation):
        raise TypeError(f"rel must be an AllenRelation, got {type(rel).__name__}")
    return _CONVERSE_MAP[rel]


_B = AllenRelation.BEFORE
_A = AllenRelation.AFTER
_M = AllenRelation.MEETS
_MI = AllenRelation.MET_BY
_O = AllenRelation.OVERLAPS
_OI = AllenRelation.OVERLAPPED_BY
_S = AllenRelation.STARTS
_SI = AllenRelation.STARTED_BY
_D = AllenRelation.DURING
_DI = AllenRelation.CONTAINS
_F = AllenRelation.FINISHES
_FI = AllenRelation.FINISHED_BY
_EQ = AllenRelation.EQUALS


def _fs(*rels: AllenRelation) -> frozenset[AllenRelation]:
    return frozenset(rels)


#: Exact 13 x 13 Allen (1983) transitivity composition table over (Q, <).
ALLEN_COMPOSITION_TABLE: Final[
    Mapping[tuple[AllenRelation, AllenRelation], frozenset[AllenRelation]]
] = MappingProxyType(
    {
        # BEFORE (<)
        (_B, _B): _fs(_B),
        (_B, _A): ALL_ALLEN_RELATIONS,
        (_B, _M): _fs(_B),
        (_B, _MI): _fs(_B, _M, _O, _S, _D),
        (_B, _O): _fs(_B),
        (_B, _OI): _fs(_B, _M, _O, _S, _D),
        (_B, _S): _fs(_B),
        (_B, _SI): _fs(_B),
        (_B, _D): _fs(_B, _M, _O, _S, _D),
        (_B, _DI): _fs(_B),
        (_B, _F): _fs(_B, _M, _O, _S, _D),
        (_B, _FI): _fs(_B),
        (_B, _EQ): _fs(_B),
        # AFTER (>)
        (_A, _B): ALL_ALLEN_RELATIONS,
        (_A, _A): _fs(_A),
        (_A, _M): _fs(_A, _MI, _OI, _D, _F),
        (_A, _MI): _fs(_A),
        (_A, _O): _fs(_A, _MI, _OI, _D, _F),
        (_A, _OI): _fs(_A),
        (_A, _S): _fs(_A, _MI, _OI, _D, _F),
        (_A, _SI): _fs(_A),
        (_A, _D): _fs(_A, _MI, _OI, _D, _F),
        (_A, _DI): _fs(_A),
        (_A, _F): _fs(_A),
        (_A, _FI): _fs(_A),
        (_A, _EQ): _fs(_A),
        # MEETS (m)
        (_M, _B): _fs(_B),
        (_M, _A): _fs(_A, _MI, _OI, _SI, _DI),
        (_M, _M): _fs(_B),
        (_M, _MI): _fs(_F, _FI, _EQ),
        (_M, _O): _fs(_B),
        (_M, _OI): _fs(_O, _S, _D),
        (_M, _S): _fs(_M),
        (_M, _SI): _fs(_M),
        (_M, _D): _fs(_O, _S, _D),
        (_M, _DI): _fs(_B),
        (_M, _F): _fs(_O, _S, _D),
        (_M, _FI): _fs(_B),
        (_M, _EQ): _fs(_M),
        # MET_BY (mi)
        (_MI, _B): _fs(_B, _M, _O, _DI, _FI),
        (_MI, _A): _fs(_A),
        (_MI, _M): _fs(_S, _SI, _EQ),
        (_MI, _MI): _fs(_A),
        (_MI, _O): _fs(_OI, _D, _F),
        (_MI, _OI): _fs(_A),
        (_MI, _S): _fs(_OI, _D, _F),
        (_MI, _SI): _fs(_A),
        (_MI, _D): _fs(_OI, _D, _F),
        (_MI, _DI): _fs(_A),
        (_MI, _F): _fs(_MI),
        (_MI, _FI): _fs(_MI),
        (_MI, _EQ): _fs(_MI),
        # OVERLAPS (o)
        (_O, _B): _fs(_B),
        (_O, _A): _fs(_A, _MI, _OI, _SI, _DI),
        (_O, _M): _fs(_B),
        (_O, _MI): _fs(_OI, _SI, _DI),
        (_O, _O): _fs(_B, _M, _O),
        (_O, _OI): _fs(_O, _OI, _S, _SI, _D, _DI, _F, _FI, _EQ),
        (_O, _S): _fs(_O),
        (_O, _SI): _fs(_O, _DI, _FI),
        (_O, _D): _fs(_O, _S, _D),
        (_O, _DI): _fs(_B, _M, _O, _DI, _FI),
        (_O, _F): _fs(_O, _S, _D),
        (_O, _FI): _fs(_B, _M, _O),
        (_O, _EQ): _fs(_O),
        # OVERLAPPED_BY (oi)
        (_OI, _B): _fs(_B, _M, _O, _DI, _FI),
        (_OI, _A): _fs(_A),
        (_OI, _M): _fs(_O, _DI, _FI),
        (_OI, _MI): _fs(_A),
        (_OI, _O): _fs(_O, _OI, _S, _SI, _D, _DI, _F, _FI, _EQ),
        (_OI, _OI): _fs(_A, _MI, _OI),
        (_OI, _S): _fs(_OI, _D, _F),
        (_OI, _SI): _fs(_A, _MI, _OI),
        (_OI, _D): _fs(_OI, _D, _F),
        (_OI, _DI): _fs(_A, _MI, _OI, _SI, _DI),
        (_OI, _F): _fs(_OI),
        (_OI, _FI): _fs(_OI, _SI, _DI),
        (_OI, _EQ): _fs(_OI),
        # STARTS (s)
        (_S, _B): _fs(_B),
        (_S, _A): _fs(_A),
        (_S, _M): _fs(_B),
        (_S, _MI): _fs(_MI),
        (_S, _O): _fs(_B, _M, _O),
        (_S, _OI): _fs(_OI, _D, _F),
        (_S, _S): _fs(_S),
        (_S, _SI): _fs(_S, _SI, _EQ),
        (_S, _D): _fs(_D),
        (_S, _DI): _fs(_B, _M, _O, _DI, _FI),
        (_S, _F): _fs(_D),
        (_S, _FI): _fs(_B, _M, _O),
        (_S, _EQ): _fs(_S),
        # STARTED_BY (si)
        (_SI, _B): _fs(_B, _M, _O, _DI, _FI),
        (_SI, _A): _fs(_A),
        (_SI, _M): _fs(_O, _DI, _FI),
        (_SI, _MI): _fs(_MI),
        (_SI, _O): _fs(_O, _DI, _FI),
        (_SI, _OI): _fs(_OI),
        (_SI, _S): _fs(_S, _SI, _EQ),
        (_SI, _SI): _fs(_SI),
        (_SI, _D): _fs(_OI, _D, _F),
        (_SI, _DI): _fs(_DI),
        (_SI, _F): _fs(_OI),
        (_SI, _FI): _fs(_DI),
        (_SI, _EQ): _fs(_SI),
        # DURING (d)
        (_D, _B): _fs(_B),
        (_D, _A): _fs(_A),
        (_D, _M): _fs(_B),
        (_D, _MI): _fs(_A),
        (_D, _O): _fs(_B, _M, _O, _S, _D),
        (_D, _OI): _fs(_A, _MI, _OI, _D, _F),
        (_D, _S): _fs(_D),
        (_D, _SI): _fs(_A, _MI, _OI, _D, _F),
        (_D, _D): _fs(_D),
        (_D, _DI): ALL_ALLEN_RELATIONS,
        (_D, _F): _fs(_D),
        (_D, _FI): _fs(_B, _M, _O, _S, _D),
        (_D, _EQ): _fs(_D),
        # CONTAINS (di)
        (_DI, _B): _fs(_B, _M, _O, _DI, _FI),
        (_DI, _A): _fs(_A, _MI, _OI, _SI, _DI),
        (_DI, _M): _fs(_O, _DI, _FI),
        (_DI, _MI): _fs(_OI, _SI, _DI),
        (_DI, _O): _fs(_O, _DI, _FI),
        (_DI, _OI): _fs(_OI, _SI, _DI),
        (_DI, _S): _fs(_O, _DI, _FI),
        (_DI, _SI): _fs(_DI),
        (_DI, _D): _fs(_O, _OI, _S, _SI, _D, _DI, _F, _FI, _EQ),
        (_DI, _DI): _fs(_DI),
        (_DI, _F): _fs(_OI, _SI, _DI),
        (_DI, _FI): _fs(_DI),
        (_DI, _EQ): _fs(_DI),
        # FINISHES (f)
        (_F, _B): _fs(_B),
        (_F, _A): _fs(_A),
        (_F, _M): _fs(_M),
        (_F, _MI): _fs(_A),
        (_F, _O): _fs(_O, _S, _D),
        (_F, _OI): _fs(_A, _MI, _OI),
        (_F, _S): _fs(_D),
        (_F, _SI): _fs(_A, _MI, _OI),
        (_F, _D): _fs(_D),
        (_F, _DI): _fs(_A, _MI, _OI, _SI, _DI),
        (_F, _F): _fs(_F),
        (_F, _FI): _fs(_F, _FI, _EQ),
        (_F, _EQ): _fs(_F),
        # FINISHED_BY (fi)
        (_FI, _B): _fs(_B),
        (_FI, _A): _fs(_A, _MI, _OI, _SI, _DI),
        (_FI, _M): _fs(_M),
        (_FI, _MI): _fs(_OI, _SI, _DI),
        (_FI, _O): _fs(_O),
        (_FI, _OI): _fs(_OI, _SI, _DI),
        (_FI, _S): _fs(_O),
        (_FI, _SI): _fs(_DI),
        (_FI, _D): _fs(_O, _S, _D),
        (_FI, _DI): _fs(_DI),
        (_FI, _F): _fs(_F, _FI, _EQ),
        (_FI, _FI): _fs(_FI),
        (_FI, _EQ): _fs(_FI),
        # EQUALS (=)
        (_EQ, _B): _fs(_B),
        (_EQ, _A): _fs(_A),
        (_EQ, _M): _fs(_M),
        (_EQ, _MI): _fs(_MI),
        (_EQ, _O): _fs(_O),
        (_EQ, _OI): _fs(_OI),
        (_EQ, _S): _fs(_S),
        (_EQ, _SI): _fs(_SI),
        (_EQ, _D): _fs(_D),
        (_EQ, _DI): _fs(_DI),
        (_EQ, _F): _fs(_F),
        (_EQ, _FI): _fs(_FI),
        (_EQ, _EQ): _fs(_EQ),
    }
)


def compose_allen_relations(
    rel_ab: frozenset[AllenRelation],
    rel_bc: frozenset[AllenRelation],
) -> frozenset[AllenRelation]:
    """Compose disjunctive sets of Allen relations R(A, B) o R(B, C)."""
    if not isinstance(rel_ab, (set, frozenset)) or not isinstance(rel_bc, (set, frozenset)):
        raise TypeError("rel_ab and rel_bc must be sets/frozensets of AllenRelation")
    result: set[AllenRelation] = set()
    for r1 in rel_ab:
        if not isinstance(r1, AllenRelation):
            raise TypeError(f"rel_ab contains non-AllenRelation {r1!r}")
        for r2 in rel_bc:
            if not isinstance(r2, AllenRelation):
                raise TypeError(f"rel_bc contains non-AllenRelation {r2!r}")
            result.update(ALLEN_COMPOSITION_TABLE[(r1, r2)])
    return frozenset(result)


@dataclass(frozen=True)
class AllenConsistencyReport:
    """Immutable algebraic closure report emitted by AllenConstraintNetwork."""

    is_consistent: bool
    nodes: tuple[str, ...]
    unsatisfiable_pair: tuple[str, str] | None
    relation_matrix: Mapping[tuple[str, str], frozenset[AllenRelation]]
    propagation_steps: int

    def __post_init__(self) -> None:
        if not isinstance(self.is_consistent, bool):
            raise TypeError("is_consistent must be bool")
        object.__setattr__(self, "nodes", tuple(self.nodes))
        if self.unsatisfiable_pair is not None:
            pair = (str(self.unsatisfiable_pair[0]), str(self.unsatisfiable_pair[1]))
            object.__setattr__(self, "unsatisfiable_pair", pair)
        if not isinstance(self.relation_matrix, MappingProxyType):
            frozen_mat = {
                (str(k[0]), str(k[1])): frozenset(v) for k, v in self.relation_matrix.items()
            }
            object.__setattr__(self, "relation_matrix", MappingProxyType(frozen_mat))

    def to_dict(self) -> dict[str, Any]:
        serialized_matrix: dict[str, list[str]] = {}
        for (u, v), rel_set in sorted(self.relation_matrix.items()):
            serialized_matrix[f"{u}->{v}"] = sorted(r.value for r in rel_set)
        return {
            "is_consistent": self.is_consistent,
            "nodes": list(self.nodes),
            "unsatisfiable_pair": (
                list(self.unsatisfiable_pair) if self.unsatisfiable_pair is not None else None
            ),
            "propagation_steps": self.propagation_steps,
            "relation_matrix": serialized_matrix,
        }


class AllenConstraintNetwork:
    """Allen's O(n^3) path-consistency constraint network over interval variables."""

    def __init__(self, nodes: Sequence[str] = ()) -> None:
        self._nodes: list[str] = []
        self._matrix: dict[tuple[str, str], frozenset[AllenRelation]] = {}
        for node in nodes:
            self.add_node(node)

    @property
    def nodes(self) -> tuple[str, ...]:
        return tuple(self._nodes)

    def add_node(self, node_id: str) -> None:
        if not isinstance(node_id, str) or not node_id.strip():
            raise ValueError("node_id must be a non-empty string")
        if node_id in self._nodes:
            return
        for existing in self._nodes:
            self._matrix[(existing, node_id)] = ALL_ALLEN_RELATIONS
            self._matrix[(node_id, existing)] = ALL_ALLEN_RELATIONS
        self._nodes.append(node_id)
        self._matrix[(node_id, node_id)] = frozenset({AllenRelation.EQUALS})

    def add_constraint(
        self,
        node_a: str,
        node_b: str,
        allowed_relations: Iterable[AllenRelation],
    ) -> None:
        """Intersect R_{a,b} with ``allowed_relations`` and maintain converse symmetry."""
        self.add_node(node_a)
        self.add_node(node_b)
        rel_set = frozenset(allowed_relations)
        for item in rel_set:
            if not isinstance(item, AllenRelation):
                raise TypeError(f"allowed_relations contains non-AllenRelation {item!r}")
        if node_a == node_b:
            self._matrix[(node_a, node_a)] = self._matrix[(node_a, node_a)] & rel_set
            return
        conv_set = frozenset(converse_allen_relation(r) for r in rel_set)
        updated_ab = (
            self._matrix[(node_a, node_b)]
            & rel_set
            & frozenset(
                converse_allen_relation(r) for r in (self._matrix[(node_b, node_a)] & conv_set)
            )
        )
        self._matrix[(node_a, node_b)] = updated_ab
        self._matrix[(node_b, node_a)] = frozenset(converse_allen_relation(r) for r in updated_ab)

    def propagate_path_consistency(self) -> AllenConsistencyReport:
        """Execute Allen's O(n^3) worklist algebraic closure R_ik <- R_ik & (R_ij o R_jk)."""
        work_matrix: dict[tuple[str, str], frozenset[AllenRelation]] = dict(self._matrix)
        nodes = tuple(self._nodes)

        for (u, v), rels in sorted(work_matrix.items()):
            if not rels:
                return AllenConsistencyReport(
                    is_consistent=False,
                    nodes=nodes,
                    unsatisfiable_pair=(u, v),
                    relation_matrix=MappingProxyType(work_matrix),
                    propagation_steps=0,
                )

        queue: deque[tuple[str, str]] = deque()
        in_queue: set[tuple[str, str]] = set()
        for i in nodes:
            for j in nodes:
                if i != j:
                    queue.append((i, j))
                    in_queue.add((i, j))

        steps = 0
        while queue:
            i, j = queue.popleft()
            in_queue.discard((i, j))
            r_ij = work_matrix[(i, j)]
            for k in nodes:
                if k == i or k == j:
                    continue
                steps += 1
                # Triangle 1: (i, k) <- (i, k) intersect (R_ij o R_jk)
                composed_ik = compose_allen_relations(r_ij, work_matrix[(j, k)])
                refined_ik = work_matrix[(i, k)] & composed_ik
                if refined_ik != work_matrix[(i, k)]:
                    work_matrix[(i, k)] = refined_ik
                    work_matrix[(k, i)] = frozenset(converse_allen_relation(r) for r in refined_ik)
                    if not refined_ik:
                        return AllenConsistencyReport(
                            is_consistent=False,
                            nodes=nodes,
                            unsatisfiable_pair=(i, k),
                            relation_matrix=MappingProxyType(work_matrix),
                            propagation_steps=steps,
                        )
                    if (i, k) not in in_queue:
                        queue.append((i, k))
                        in_queue.add((i, k))
                    if (k, i) not in in_queue:
                        queue.append((k, i))
                        in_queue.add((k, i))

                # Triangle 2: (k, j) <- (k, j) intersect (R_ki o R_ij)
                composed_kj = compose_allen_relations(work_matrix[(k, i)], r_ij)
                refined_kj = work_matrix[(k, j)] & composed_kj
                if refined_kj != work_matrix[(k, j)]:
                    work_matrix[(k, j)] = refined_kj
                    work_matrix[(j, k)] = frozenset(converse_allen_relation(r) for r in refined_kj)
                    if not refined_kj:
                        return AllenConsistencyReport(
                            is_consistent=False,
                            nodes=nodes,
                            unsatisfiable_pair=(k, j),
                            relation_matrix=MappingProxyType(work_matrix),
                            propagation_steps=steps,
                        )
                    if (k, j) not in in_queue:
                        queue.append((k, j))
                        in_queue.add((k, j))
                    if (j, k) not in in_queue:
                        queue.append((j, k))
                        in_queue.add((j, k))

        return AllenConsistencyReport(
            is_consistent=True,
            nodes=nodes,
            unsatisfiable_pair=None,
            relation_matrix=MappingProxyType(work_matrix),
            propagation_steps=steps,
        )


@dataclass(frozen=True)
class TimelineClipInterval:
    """Named clip interval on a single editorial track."""

    clip_id: str
    span: RationalTimeSpan

    def __post_init__(self) -> None:
        if not isinstance(self.clip_id, str) or not self.clip_id.strip():
            raise ValueError("clip_id must be a non-empty string")
        if not isinstance(self.span, RationalTimeSpan):
            raise TypeError(f"span must be a RationalTimeSpan, got {type(self.span).__name__}")


@dataclass(frozen=True)
class TimelineTopologyAudit:
    """Exact topological classification of clips on an editorial track."""

    ordered_clip_ids: tuple[str, ...]
    adjacent_relations: tuple[tuple[str, str, AllenRelation], ...]
    pairwise_relations: tuple[tuple[str, str, AllenRelation], ...]
    gaps: tuple[tuple[str, str, RationalTimeSpan], ...]
    sample_accurate_cuts: tuple[tuple[str, str], ...]
    overlaps_and_transitions: tuple[tuple[str, str, AllenRelation, RationalTimeSpan], ...]
    envelope_span: RationalTimeSpan | None
    active_coverage_duration: RationalTime
    total_gap_duration: RationalTime
    span_conserved: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "ordered_clip_ids": list(self.ordered_clip_ids),
            "adjacent_relations": [
                {"left": a, "right": b, "relation": r.value} for a, b, r in self.adjacent_relations
            ],
            "gaps": [{"left": a, "right": b, "span": sp.to_dict()} for a, b, sp in self.gaps],
            "sample_accurate_cuts": [{"left": a, "right": b} for a, b in self.sample_accurate_cuts],
            "overlaps_and_transitions": [
                {"left": a, "right": b, "relation": r.value, "overlap_span": sp.to_dict()}
                for a, b, r, sp in self.overlaps_and_transitions
            ],
            "envelope_span": (None if self.envelope_span is None else self.envelope_span.to_dict()),
            "active_coverage_seconds": (
                f"{self.active_coverage_duration.seconds.numerator}/"
                f"{self.active_coverage_duration.seconds.denominator}"
            ),
            "total_gap_seconds": (
                f"{self.total_gap_duration.seconds.numerator}/"
                f"{self.total_gap_duration.seconds.denominator}"
            ),
            "span_conserved": self.span_conserved,
        }


_OVERLAP_RELATIONS: Final[frozenset[AllenRelation]] = frozenset(
    {
        AllenRelation.OVERLAPS,
        AllenRelation.OVERLAPPED_BY,
        AllenRelation.STARTS,
        AllenRelation.STARTED_BY,
        AllenRelation.DURING,
        AllenRelation.CONTAINS,
        AllenRelation.FINISHES,
        AllenRelation.FINISHED_BY,
        AllenRelation.EQUALS,
    }
)


def analyze_timeline_topology(
    clips: Sequence[TimelineClipInterval],
) -> TimelineTopologyAudit:
    """Classify adjacent and pairwise Allen relations and verify exact span conservation."""
    seen_ids: set[str] = set()
    validated: list[TimelineClipInterval] = []
    for item in clips:
        if not isinstance(item, TimelineClipInterval):
            raise TypeError(
                f"clips must contain TimelineClipInterval instances, got {type(item).__name__}"
            )
        if item.clip_id in seen_ids:
            raise ValueError(f"duplicate clip_id in timeline topology audit: {item.clip_id!r}")
        seen_ids.add(item.clip_id)
        validated.append(item)

    zero_rt = RationalTime(0, Fraction(1, 1))
    if not validated:
        return TimelineTopologyAudit(
            ordered_clip_ids=(),
            adjacent_relations=(),
            pairwise_relations=(),
            gaps=(),
            sample_accurate_cuts=(),
            overlaps_and_transitions=(),
            envelope_span=None,
            active_coverage_duration=zero_rt,
            total_gap_duration=zero_rt,
            span_conserved=True,
        )

    ordered = sorted(
        validated,
        key=lambda c: (c.span.start_seconds, c.span.end_seconds, c.clip_id),
    )
    ordered_ids = tuple(c.clip_id for c in ordered)

    adjacent: list[tuple[str, str, AllenRelation]] = []
    cuts: list[tuple[str, str]] = []
    for idx in range(len(ordered) - 1):
        left = ordered[idx]
        right = ordered[idx + 1]
        rel = compute_allen_relation(left.span, right.span)
        adjacent.append((left.clip_id, right.clip_id, rel))
        if rel == AllenRelation.MEETS:
            cuts.append((left.clip_id, right.clip_id))

    pairwise: list[tuple[str, str, AllenRelation]] = []
    overlaps: list[tuple[str, str, AllenRelation, RationalTimeSpan]] = []
    for i in range(len(ordered)):
        for j in range(i + 1, len(ordered)):
            ci = ordered[i]
            cj = ordered[j]
            rel = compute_allen_relation(ci.span, cj.span)
            pairwise.append((ci.clip_id, cj.clip_id, rel))
            if rel in _OVERLAP_RELATIONS:
                ov_start = (
                    ci.span.start
                    if ci.span.start_seconds >= cj.span.start_seconds
                    else cj.span.start
                )
                ov_end = ci.span.end if ci.span.end_seconds <= cj.span.end_seconds else cj.span.end
                overlaps.append((ci.clip_id, cj.clip_id, rel, RationalTimeSpan(ov_start, ov_end)))

    # Sweep merged intervals to compute exact union coverage and exact uncovered gaps
    merged_segments: list[tuple[str, RationalTime, RationalTime]] = []
    for clip in ordered:
        if not merged_segments:
            merged_segments.append((clip.clip_id, clip.span.start, clip.span.end))
            continue
        last_id, last_start, last_end = merged_segments[-1]
        if clip.span.start_seconds <= last_end.seconds:
            new_end = clip.span.end if clip.span.end_seconds > last_end.seconds else last_end
            new_id = clip.clip_id if clip.span.end_seconds >= last_end.seconds else last_id
            merged_segments[-1] = (new_id, last_start, new_end)
        else:
            merged_segments.append((clip.clip_id, clip.span.start, clip.span.end))

    gaps: list[tuple[str, str, RationalTimeSpan]] = []
    active_duration = zero_rt
    gap_duration = zero_rt
    for idx, (_cid, seg_start, seg_end) in enumerate(merged_segments):
        active_duration = active_duration + (seg_end - seg_start)
        if idx + 1 < len(merged_segments):
            left_owner = merged_segments[idx][0]
            next_start = merged_segments[idx + 1][1]
            # Find first clip starting at next_start
            right_owner = next(
                c.clip_id for c in ordered if c.span.start_seconds == next_start.seconds
            )
            gap_span = RationalTimeSpan(seg_end, next_start)
            gaps.append((left_owner, right_owner, gap_span))
            gap_duration = gap_duration + gap_span.duration

    min_start = ordered[0].span.start
    max_end = max(ordered, key=lambda c: c.span.end_seconds).span.end
    envelope = RationalTimeSpan(min_start, max_end)
    conserved = (active_duration + gap_duration).seconds == envelope.duration_seconds

    return TimelineTopologyAudit(
        ordered_clip_ids=ordered_ids,
        adjacent_relations=tuple(adjacent),
        pairwise_relations=tuple(pairwise),
        gaps=tuple(gaps),
        sample_accurate_cuts=tuple(cuts),
        overlaps_and_transitions=tuple(overlaps),
        envelope_span=envelope,
        active_coverage_duration=active_duration,
        total_gap_duration=gap_duration,
        span_conserved=conserved,
    )
