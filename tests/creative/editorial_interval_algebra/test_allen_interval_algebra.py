"""Wave 8 — Exhaustive Algebraic & Path-Consistency Tests for Allen Interval Algebra."""

from __future__ import annotations

import itertools
from fractions import Fraction

import pytest

from nexus_ai_agent.creative.composition.rational_time import TimeRange
from nexus_ai_agent.creative.editorial_interval_algebra.allen_interval_algebra import (
    ALL_ALLEN_RELATIONS,
    ALLEN_COMPOSITION_TABLE,
    AllenConstraintNetwork,
    AllenRelation,
    RationalTimeSpan,
    TimelineClipInterval,
    analyze_timeline_topology,
    compose_allen_relations,
    compute_allen_relation,
    converse_allen_relation,
    make_rational_time,
    rational_time_from_exact_seconds,
    validate_exact_fraction,
    validate_rational_time,
)


def _span(a_num: int, a_den: int, b_num: int, b_den: int) -> RationalTimeSpan:
    return RationalTimeSpan(
        start=make_rational_time(a_num, Fraction(1, a_den)),
        end=make_rational_time(b_num, Fraction(1, b_den)),
    )


def test_strict_float_and_bool_rejection_across_rational_primitives() -> None:
    with pytest.raises(TypeError, match="float"):
        validate_exact_fraction(0.5)
    with pytest.raises(TypeError, match="bool"):
        validate_exact_fraction(True)
    with pytest.raises(TypeError, match="Fraction or int"):
        validate_exact_fraction("1/2")

    assert validate_exact_fraction(3) == Fraction(3, 1)
    assert validate_exact_fraction(Fraction(3, 4)) == Fraction(3, 4)

    with pytest.raises(TypeError):
        validate_rational_time(1.25)
    with pytest.raises(TypeError):
        validate_rational_time(False)
    with pytest.raises(TypeError):
        validate_rational_time("not-rt")
    corrupted_val = make_rational_time(5, Fraction(1, 24))
    object.__setattr__(corrupted_val, "value", True)
    with pytest.raises(TypeError):
        validate_rational_time(corrupted_val)
    corrupted_tb = make_rational_time(5, Fraction(1, 24))
    object.__setattr__(corrupted_tb, "time_base", 0.5)
    with pytest.raises(TypeError):
        validate_rational_time(corrupted_tb)

    # Multi-track EQUAL / STARTS / DURING / FINISHES anomaly branches in analyze_timeline_topology
    fps = Fraction(1, 24)
    multi_anom = analyze_timeline_topology(
        [
            TimelineClipInterval(
                clip_id="base",
                span=RationalTimeSpan(make_rational_time(0, fps), make_rational_time(100, fps)),
            ),
            TimelineClipInterval(
                clip_id="eq",
                span=RationalTimeSpan(make_rational_time(0, fps), make_rational_time(100, fps)),
            ),
            TimelineClipInterval(
                clip_id="st",
                span=RationalTimeSpan(make_rational_time(0, fps), make_rational_time(50, fps)),
            ),
            TimelineClipInterval(
                clip_id="du",
                span=RationalTimeSpan(make_rational_time(10, fps), make_rational_time(40, fps)),
            ),
            TimelineClipInterval(
                clip_id="fi",
                span=RationalTimeSpan(make_rational_time(50, fps), make_rational_time(100, fps)),
            ),
        ],
    )
    assert len(multi_anom.overlaps_and_transitions) >= 4
    with pytest.raises(TypeError):
        make_rational_time(1.0, Fraction(1, 24))
    with pytest.raises(TypeError):
        make_rational_time(True, Fraction(1, 24))
    with pytest.raises(TypeError):
        make_rational_time(10, 0.0416667)
    with pytest.raises(ValueError, match="positive"):
        make_rational_time(10, Fraction(0, 1))
    with pytest.raises(ValueError):
        rational_time_from_exact_seconds(Fraction(1, 2), Fraction(0, 1))

    rt = rational_time_from_exact_seconds(Fraction(1001, 24000), Fraction(1001, 24000))
    assert rt.seconds == Fraction(1001, 24000)

    rt_fallback = rational_time_from_exact_seconds(Fraction(1, 7), Fraction(1, 24))
    assert rt_fallback.seconds == Fraction(1, 7)

    span_from_frac = RationalTimeSpan.from_fractions(Fraction(1, 4), Fraction(3, 4))
    assert span_from_frac.duration_seconds == Fraction(1, 2)
    tr = span_from_frac.to_time_range()
    assert isinstance(tr, TimeRange)
    with pytest.raises(ValueError, match="start < end"):
        RationalTimeSpan(
            make_rational_time(5, Fraction(1, 24)),
            make_rational_time(5, Fraction(1, 24)),
        )
    assert RationalTimeSpan.from_time_range(tr).duration_seconds == Fraction(1, 2)

    with pytest.raises(TypeError):
        RationalTimeSpan.from_time_range("bad")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        RationalTimeSpan.from_fractions(Fraction(1, 4), Fraction(3, 4), Fraction(0, 1))
    with pytest.raises(ValueError, match="non-empty"):
        RationalTimeSpan(
            start=make_rational_time(5, Fraction(1, 24)),
            end=make_rational_time(5, Fraction(1, 24)),
        )


def test_all_13_allen_relations_converse_involution_and_mixed_timebases() -> None:
    ref = _span(10, 1, 20, 1)
    witnesses: dict[AllenRelation, RationalTimeSpan] = {
        AllenRelation.BEFORE: _span(1, 1, 5, 1),
        AllenRelation.AFTER: _span(25, 1, 30, 1),
        AllenRelation.MEETS: _span(5, 1, 10, 1),
        AllenRelation.MET_BY: _span(20, 1, 25, 1),
        AllenRelation.OVERLAPS: _span(5, 1, 15, 1),
        AllenRelation.OVERLAPPED_BY: _span(15, 1, 25, 1),
        AllenRelation.STARTS: _span(10, 1, 15, 1),
        AllenRelation.STARTED_BY: _span(10, 1, 25, 1),
        AllenRelation.DURING: _span(12, 1, 18, 1),
        AllenRelation.CONTAINS: _span(8, 1, 22, 1),
        AllenRelation.FINISHES: _span(15, 1, 20, 1),
        AllenRelation.FINISHED_BY: _span(5, 1, 20, 1),
        AllenRelation.EQUALS: _span(10, 1, 20, 1),
    }

    assert set(witnesses.keys()) == set(ALL_ALLEN_RELATIONS)
    for expected_rel, span_a in witnesses.items():
        actual = compute_allen_relation(span_a, ref)
        assert actual == expected_rel
        conv = converse_allen_relation(expected_rel)
        assert converse_allen_relation(conv) == expected_rel
        assert compute_allen_relation(ref, span_a) == conv

    with pytest.raises(TypeError):
        compute_allen_relation("bad", ref)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        converse_allen_relation("BEFORE")  # type: ignore[arg-type]

    # Mixed NTSC 23.976fps (1001/24000) and 48kHz audio (1/48000) exact MEETS check
    ntsc_clip = RationalTimeSpan(
        start=make_rational_time(0, Fraction(1001, 24000)),
        end=make_rational_time(24, Fraction(1001, 24000)),
    )
    pcm_clip = RationalTimeSpan(
        start=make_rational_time(48048, Fraction(1, 48000)),
        end=make_rational_time(96096, Fraction(1, 48000)),
    )
    assert compute_allen_relation(ntsc_clip, pcm_clip) == AllenRelation.MEETS
    assert ntsc_clip.duration_seconds == Fraction(1001, 1000)
    assert ntsc_clip.to_dict()["duration_seconds"] == "1001/1000"


def test_exhaustive_13x13_composition_table_soundness_and_completeness() -> None:
    """Verify all 169 cells of ALLEN_COMPOSITION_TABLE against rank-isomorphic intervals!"""
    assert len(ALLEN_COMPOSITION_TABLE) == 169

    realized: dict[tuple[AllenRelation, AllenRelation], set[AllenRelation]] = {
        (r1, r2): set() for r1 in ALL_ALLEN_RELATIONS for r2 in ALL_ALLEN_RELATIONS
    }

    valid_spans = [_span(x, 1, y, 1) for x in range(6) for y in range(x + 1, 6)]
    for sa, sb, sc in itertools.product(valid_spans, repeat=3):
        rab = compute_allen_relation(sa, sb)
        rbc = compute_allen_relation(sb, sc)
        rac = compute_allen_relation(sa, sc)
        realized[(rab, rbc)].add(rac)

    for (r1, r2), expected_set in realized.items():
        table_entry = compose_allen_relations(frozenset({r1}), frozenset({r2}))
        assert table_entry == frozenset(expected_set), f"Mismatch at ({r1}, {r2})"

    # Identity laws for EQUALS & empty-set annihilation
    for r in ALL_ALLEN_RELATIONS:
        assert compose_allen_relations(
            frozenset({AllenRelation.EQUALS}), frozenset({r})
        ) == frozenset({r})
        assert compose_allen_relations(
            frozenset({r}), frozenset({AllenRelation.EQUALS})
        ) == frozenset({r})
    assert compose_allen_relations(frozenset(), frozenset({AllenRelation.BEFORE})) == frozenset()


def test_allen_constraint_network_path_consistency_and_unsatisfiable_cycles() -> None:
    # 1. Satisfiable network: A BEFORE B, B MEETS C => A BEFORE C singleton deduced!
    net = AllenConstraintNetwork(["clip_a", "clip_b", "clip_c"])
    assert net.nodes == ("clip_a", "clip_b", "clip_c")
    net.add_constraint("clip_a", "clip_b", [AllenRelation.BEFORE])
    net.add_constraint("clip_b", "clip_c", [AllenRelation.MEETS])

    report = net.propagate_path_consistency()
    assert report.is_consistent is True
    assert report.unsatisfiable_pair is None
    assert report.relation_matrix[("clip_a", "clip_c")] == frozenset({AllenRelation.BEFORE})
    assert report.relation_matrix[("clip_c", "clip_a")] == frozenset({AllenRelation.AFTER})
    assert report.to_dict()["is_consistent"] is True

    # 2. Unsatisfiable cycle: X BEFORE Y, Y BEFORE Z, Z BEFORE X => contradiction!
    bad_net = AllenConstraintNetwork(["X", "Y", "Z"])
    bad_net.add_constraint("X", "Y", [AllenRelation.BEFORE])
    bad_net.add_constraint("Y", "Z", [AllenRelation.BEFORE])
    bad_net.add_constraint("Z", "X", [AllenRelation.BEFORE])

    bad_report = bad_net.propagate_path_consistency()
    assert bad_report.is_consistent is False
    assert bad_report.unsatisfiable_pair is not None

    # 3. Direct conflicting constraints on same edge collapse immediately
    direct_conflict = AllenConstraintNetwork(["M", "N"])
    direct_conflict.add_constraint("M", "N", [AllenRelation.BEFORE])
    direct_conflict.add_constraint("M", "N", [AllenRelation.AFTER])
    direct_rep = direct_conflict.propagate_path_consistency()
    assert direct_rep.is_consistent is False
    assert direct_rep.unsatisfiable_pair == ("M", "N")

    # 4. Self-constraint excluding EQUALS renders network inconsistent
    self_net = AllenConstraintNetwork(["solo"])
    self_net.add_constraint("solo", "solo", [AllenRelation.BEFORE])
    self_rep = self_net.propagate_path_consistency()
    assert self_rep.is_consistent is False
    assert self_rep.unsatisfiable_pair == ("solo", "solo")

    # Self-constraint WITH EQUALS succeeds
    self_ok = AllenConstraintNetwork(["solo"])
    self_ok.add_constraint("solo", "solo", [AllenRelation.EQUALS])
    assert self_ok.propagate_path_consistency().is_consistent is True

    # Validation guards
    with pytest.raises(TypeError):
        net.add_constraint("clip_a", "clip_b", ["BEFORE"])  # type: ignore[list-item]
    with pytest.raises(ValueError):
        net.add_node("   ")

    # 4-node out-of-order insertion (A, D, B, C) forces multi-hop re-enqueueing after drain
    net4 = AllenConstraintNetwork()
    for nid in ("A", "D", "B", "C"):
        net4.add_node(nid)
    net4.add_constraint("A", "B", [AllenRelation.BEFORE])
    net4.add_constraint("B", "C", [AllenRelation.BEFORE])
    net4.add_constraint("C", "D", [AllenRelation.BEFORE])
    res4 = net4.propagate_path_consistency()
    assert res4.is_consistent is True
    assert res4.relation_matrix[("A", "D")] == frozenset({AllenRelation.BEFORE})

    # 4-node unsatisfiable multi-hop chain
    net4_unsat = AllenConstraintNetwork()
    for nid in ("A", "D", "B", "C"):
        net4_unsat.add_node(nid)
    net4_unsat.add_constraint("D", "A", [AllenRelation.BEFORE])
    net4_unsat.add_constraint("A", "B", [AllenRelation.BEFORE])
    net4_unsat.add_constraint("B", "C", [AllenRelation.BEFORE])
    net4_unsat.add_constraint("C", "D", [AllenRelation.BEFORE])
    assert net4_unsat.propagate_path_consistency().is_consistent is False


def test_analyze_timeline_topology_detects_cuts_gaps_and_overlaps() -> None:
    empty_audit = analyze_timeline_topology([])
    assert empty_audit.span_conserved is True
    assert empty_audit.envelope_span is None

    # Clean contiguous 3-clip cut assembly
    clean = [
        TimelineClipInterval("c1", _span(0, 1, 10, 1)),
        TimelineClipInterval("c2", _span(10, 1, 25, 1)),
        TimelineClipInterval("c3", _span(25, 1, 40, 1)),
    ]
    audit_clean = analyze_timeline_topology(clean)
    assert audit_clean.span_conserved is True
    assert audit_clean.gaps == ()
    assert audit_clean.overlaps_and_transitions == ()
    assert len(audit_clean.sample_accurate_cuts) == 2
    assert audit_clean.active_coverage_duration.seconds == Fraction(40, 1)

    # Gap + overlap + contained clip timeline (given out-of-order to test sorting & interval merge)
    messy = [
        TimelineClipInterval("c4_after_gap", _span(30, 1, 40, 1)),
        TimelineClipInterval("c1", _span(0, 1, 15, 1)),
        TimelineClipInterval("c2_inside_c1", _span(3, 1, 8, 1)),
        TimelineClipInterval("c3_overlaps_c1", _span(10, 1, 20, 1)),
    ]
    audit_messy = analyze_timeline_topology(messy)
    assert audit_messy.span_conserved is True
    assert len(audit_messy.overlaps_and_transitions) >= 2
    assert len(audit_messy.gaps) == 1
    assert audit_messy.total_gap_duration.seconds == Fraction(10, 1)
    assert audit_messy.active_coverage_duration.seconds == Fraction(30, 1)
    assert audit_messy.to_dict()["span_conserved"] is True

    with pytest.raises(ValueError):
        analyze_timeline_topology(
            [
                TimelineClipInterval("dup", _span(0, 1, 5, 1)),
                TimelineClipInterval("dup", _span(5, 1, 10, 1)),
            ]
        )
    with pytest.raises(ValueError):
        TimelineClipInterval(" ", _span(0, 1, 5, 1))
    with pytest.raises(TypeError):
        TimelineClipInterval("ok", "not-span")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        analyze_timeline_topology(["not-clip"])  # type: ignore[list-item]

    # Exercise symbol property, TimeRange coercion, compose guards, and multi-hop Triangle 2
    assert AllenRelation.BEFORE.symbol == "<"
    assert (
        compute_allen_relation(
            _span(0, 1, 5, 1).to_time_range(),  # type: ignore[arg-type]
            _span(5, 1, 10, 1),
        )
        == AllenRelation.MEETS
    )
    with pytest.raises(TypeError):
        compose_allen_relations([AllenRelation.BEFORE], frozenset({AllenRelation.MEETS}))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        compose_allen_relations(frozenset({"BAD"}), frozenset({AllenRelation.MEETS}))  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        compose_allen_relations(frozenset({AllenRelation.MEETS}), frozenset({"BAD"}))  # type: ignore[arg-type]

    # Multi-hop chain exercising Triangle 1, Triangle 2, re-queueing, and Triangle 2 unsat
    tri2_ok = AllenConstraintNetwork(["A", "B", "C", "D"])
    tri2_ok.add_constraint("C", "A", [AllenRelation.BEFORE])
    tri2_ok.add_constraint("A", "B", [AllenRelation.BEFORE])
    tri2_ok.add_constraint("B", "D", [AllenRelation.BEFORE])
    tri2_rep = tri2_ok.propagate_path_consistency()
    assert tri2_rep.is_consistent is True
    assert tri2_rep.relation_matrix[("C", "D")] == frozenset({AllenRelation.BEFORE})

    tri2_unsat = AllenConstraintNetwork(["A", "B", "C"])
    tri2_unsat.add_constraint("C", "A", [AllenRelation.BEFORE])
    tri2_unsat.add_constraint("A", "B", [AllenRelation.BEFORE])
    tri2_unsat.add_constraint("C", "B", [AllenRelation.AFTER])
    assert tri2_unsat.propagate_path_consistency().is_consistent is False

    # Late refinement after initial queue pop forces re-enqueue of both (i, k) and (k, j)
    requeue_net = AllenConstraintNetwork(["N0", "N1", "N2", "N3", "N4"])
    requeue_net.add_constraint("N4", "N3", [AllenRelation.BEFORE])
    requeue_net.add_constraint("N3", "N2", [AllenRelation.BEFORE])
    requeue_net.add_constraint("N2", "N1", [AllenRelation.BEFORE])
    requeue_net.add_constraint("N1", "N0", [AllenRelation.BEFORE])
    rq_rep = requeue_net.propagate_path_consistency()
    assert rq_rep.is_consistent is True
    assert rq_rep.relation_matrix[("N4", "N0")] == frozenset({AllenRelation.BEFORE})

    from nexus_ai_agent.creative.editorial_interval_algebra.allen_interval_algebra import (
        AllenConsistencyReport,
    )

    rep_plain_dict = AllenConsistencyReport(
        is_consistent=True,
        nodes=("A",),
        unsatisfiable_pair=None,
        relation_matrix={("A", "A"): frozenset({AllenRelation.EQUALS})},
        propagation_steps=0,
    )
    assert rep_plain_dict.is_consistent is True
    with pytest.raises(TypeError):
        AllenConsistencyReport(
            is_consistent="yes",  # type: ignore[arg-type]
            nodes=("A",),
            unsatisfiable_pair=None,
            relation_matrix={},
            propagation_steps=0,
        )
