"""P3-AC-18–20、25、26、35。用真实关联、两次完整求值和组成量交叉核对。"""

import json
from dataclasses import replace
from decimal import Decimal, localcontext
from fractions import Fraction

import pytest
from pydantic import ValidationError

from suliu.computation.refs import LogicError, PortRef
from suliu.computation.relational import (
    Aggregate,
    Allocation,
    Column,
    Measure,
    bind,
    evaluate,
    regroup,
    requirements,
)
from suliu.model.descriptor import DecimalType, FieldSpec
from suliu.model.validation import Predicate, validate_shape

from .test_relational import LEFT, NUMBER, TEXT, join, model, out

WEIGHT = FieldSpec(value=DecimalType(type="decimal", precision=6, scale=2))


def metric(op, path=None, key=None, **kw):
    return Measure(key=key or op, op=op, path=(path,) if path else None, **kw)


def aggregate(*metrics, groups=(), **changes):
    return Aggregate(
        key="aggregate",
        port="answer",
        source=changes.pop("source", LEFT),
        groups=[Column(key=k, path=(k,)) for k in groups],
        measures=metrics,
        **changes,
    )


def run(desc, rows, *metrics, **kwargs):
    return evaluate(bind(aggregate(*metrics, **kwargs), (desc,)), (rows,))


def matched(weights=("0.60", "0.40"), *, extra=False):
    left = model(k=TEXT, v=NUMBER)
    right = model(k=TEXT, g=TEXT, w=WEIGHT)
    node = join(
        "left", outputs=[out("left", "v"), out("right", "g"), out("right", "w")]
    )
    rows = [{"k": "a", "v": "100"}]
    if extra:
        rows.append({"k": "b", "v": "50"})
    other = [{"k": "a", "g": str(i), "w": w} for i, w in enumerate(weights)]
    return evaluate(bind(node, (left, right)), (rows, other))


def from_join(result, *metrics, groups=(), **kwargs):
    node = aggregate(*metrics, groups=groups, source=PortRef(node="j", port="rows"))
    return evaluate(
        bind(node, (result.descriptor,)), (result.rows,), upstream=result, **kwargs
    )


def allocation(*, allow_remainder=False):
    rule = Allocation(
        rule="rule", value=("v",), weight=("w",), allow_remainder=allow_remainder
    )
    return metric("sum", "v", "allocated", basis="pair", allocation=rule)


def test_real_fanout_has_independent_pair_base_and_approved_allocation_scopes():
    result = matched()
    share = allocation()
    approved = frozenset({share.allocation})
    metrics = (
        metric("sum", "v", "pairs", basis="pair"),
        metric("sum", "v", "first", basis="base"),
        share,
    )
    with pytest.raises(LogicError, match="contribution_rule"):
        from_join(result, metric("sum", "v"))
    totals = from_join(result, *metrics, approved_allocations=approved)
    assert totals.rows == [
        {"pairs": "200.00", "first": "100.00", "allocated": "100.0000"}
    ]
    observed = totals.explain()["groups"][0]["measures"]
    assert [observed[m.key]["valid"] for m in metrics] == [2, 1, 2]
    assert observed["first"]["units"] == [0]
    assert observed["allocated"]["shares"] == [[0, "3/5"], [1, "2/5"]]
    split = from_join(result, *metrics, groups=("g",), approved_allocations=approved)
    assert [row["allocated"] for row in split.rows] == ["60.0000", "40.0000"]
    assert regroup(split, measures=("allocated",)).rows == [{"allocated": "100.0000"}]
    with pytest.raises(LogicError, match="overlapping_contributions"):
        regroup(split, measures=("first",))
    assert not validate_shape(totals.descriptor, totals.rows).conflicts
    assert not validate_shape(split.descriptor, split.rows).conflicts
    json.dumps(totals.explain())


def test_counting_an_outer_padding_as_a_pair_or_an_entity_is_forbidden():
    result = matched(extra=True)
    counted = from_join(
        result,
        metric("count"),
        metric("count", key="pairs", basis="pair"),
        metric("count", key="base", basis="base"),
        metric("count", "w", "valid"),
    )
    assert counted.rows == [{"count": 3, "pairs": 2, "base": 2, "valid": 2}]
    with pytest.raises(LogicError, match="member_identity_required"):
        from_join(
            result,
            metric("count", basis="entity"),
            member_ids={"entity": {0: "x", 1: "x"}},
        )
    named = from_join(
        result,
        metric("count", basis="entity"),
        member_ids={"entity": {0: "x", 1: "x", 2: "y"}},
    )
    assert named.rows == [{"count": 2}]
    share = allocation(allow_remainder=True)
    allowed = from_join(
        result, share, approved_allocations=frozenset({share.allocation})
    )
    assert allowed.explain()["allocations"]["allocated"]["unallocated"] == [[1, "1"]]


@pytest.mark.parametrize(
    "weights", [("0.60", "0.30"), ("0.60", "0.41"), ("-0.1", "1.1"), ("0", "0")]
)
def test_allocation_must_be_approved_and_conserve_each_actual_base(weights):
    result = matched(weights)
    share = allocation()
    with pytest.raises(LogicError, match="allocation_not_approved"):
        from_join(result, share)
    with pytest.raises(LogicError, match="invalid_allocation_total|invalid_weight"):
        from_join(result, share, approved_allocations=frozenset({share.allocation}))
    if weights[1] == "0.30":
        partial = allocation(allow_remainder=True)
        check = from_join(
            result, partial, approved_allocations=frozenset({partial.allocation})
        )
        assert check.rows == [{"allocated": "90.0000"}]
        assert check.explain()["allocations"]["allocated"]["unallocated"] == [
            [0, "1/10"]
        ]


def test_identity_is_not_inferred_from_equal_values_or_aggregate_group_keys():
    desc = model(v=NUMBER)
    rows = [{"v": "3.00"}, {"v": "3"}, {"v": "4.00"}]
    metrics = [
        metric("sum", "v", basis="source_object"),
        metric("count", basis="entity"),
    ]
    bound = bind(aggregate(*metrics), (desc,))
    ids = {
        "source_object": {0: "a", 1: "b", 2: "c"},
        "entity": {0: "x", 1: "x", 2: "y"},
    }
    assert evaluate(bound, (rows,), member_ids=ids).rows == [
        {"sum": "10.00", "count": 2}
    ]
    ids["source_object"][1] = "a"
    assert evaluate(bound, (rows,), member_ids=ids).rows == [
        {"sum": "7.00", "count": 2}
    ]
    ids["source_object"][2] = "a"
    with pytest.raises(LogicError, match="conflicting_contribution"):
        evaluate(bound, (rows,), member_ids=ids)
    with pytest.raises(LogicError, match="matching_evidence_required"):
        run(desc, rows, metric("count", basis="base"))


def test_regroup_recombines_exact_components_and_cross_group_equivalence_classes():
    desc = model(g=TEXT, k=TEXT, v=NUMBER)
    rows = [
        {"g": group, "v": amount, "k": str(i)}
        for group, amount, count in (("a", "10", 10), ("b", "30", 30))
        for i in range(count)
    ]
    ops = [
        metric("avg", "v"),
        metric("sum", "v"),
        metric("count"),
        metric("count_distinct", "k"),
        metric("min", "v"),
        metric("max", "v"),
    ]
    partials = run(desc, rows, *ops, groups=("g",))
    assert [(r["sum"], r["count"], r["avg"]) for r in partials.rows] == [
        ("100.00", 10, "10.00"),
        ("900.00", 30, "30.00"),
    ]
    combined = regroup(partials)
    assert (
        combined.rows
        == run(desc, rows, *ops).rows
        == [
            {
                "sum": "1000.00",
                "count": 40,
                "count_distinct": 30,
                "min": "10",
                "max": "30",
                "avg": "25.00",
            }
        ]
    )
    evidence = combined.explain()["groups"][0]["measures"]
    assert (evidence["avg"]["numerator"], evidence["avg"]["denominator"]) == (
        "1000",
        "40",
    )
    assert evidence["min"]["contributors"] == list(range(10))
    assert evidence["max"]["contributors"] == list(range(10, 40))
    with pytest.raises(LogicError, match="restricted_contributions"):
        regroup(partials, permitted_members=frozenset(range(39)))
    with pytest.raises(LogicError, match="missing_components"):
        regroup(replace(partials, evidence={}))
    with pytest.raises(LogicError, match="incompatible_regroup"):
        regroup(partials, groups=("k",))
    with pytest.raises(LogicError, match="missing_components"):
        del partials.evidence["groups"][0]["measures"]["avg"]["denominator"]
        regroup(partials, measures=("avg",))


def test_group_changes_remove_the_last_group_but_not_the_global_count():
    desc = model(g=TEXT, v=NUMBER)
    ops = [metric("count"), metric("sum", "v")]
    before = [{"g": "a", "v": "10"}, {"g": "b", "v": "30"}]
    added = before + [{"g": "a", "v": "20"}]
    moved = [*before, {"g": "b", "v": "20"}]
    for rows, expected in [
        (before, [("a", 1, "10.00"), ("b", 1, "30.00")]),
        (added, [("a", 2, "30.00"), ("b", 1, "30.00")]),
        (moved, [("a", 1, "10.00"), ("b", 2, "50.00")]),
        (moved[1:], [("b", 2, "50.00")]),
        ([], []),
    ]:
        grouped = run(desc, rows, *ops, groups=("g",))
        assert [(x["g"], x["count"], x["sum"]) for x in grouped.rows] == expected
        assert grouped.descriptor.key == (("g",),)
        assert grouped.explain()["changes"]["form"] == "keyed"
    total = run(desc, [], *ops)
    assert total.rows == regroup(grouped).rows == [{"count": 0, "sum": None}]
    assert total.explain()["changes"]["form"] == "replace_value"
    assert run(desc, [], metric("count"), scalar=True).rows == [{"count": 0}]
    with pytest.raises(ValidationError, match="scalar_requires_one_global_measure"):
        aggregate(*ops, scalar=True)


def test_missing_null_empty_equal_decimals_and_unknown_coverage():
    optional = NUMBER.model_copy(update={"required": False, "nullable": True})
    desc = model(g=optional)
    rows = [{}, {"g": None}, {"g": "2.00"}, {"g": "2"}]
    metrics = [metric("count"), metric("count", "g", "n"), metric("sum", "g", "s")]
    result = run(desc, rows, *metrics, groups=("g",))
    assert result.rows == [
        {"count": 1, "n": 0, "s": None},
        {"g": None, "count": 1, "n": 0, "s": None},
        {"g": "2.00", "count": 2, "n": 2, "s": "4.00"},
    ]
    assert result.descriptor.key == ()
    assert result.explain()["changes"]["form"] == "replace_range"
    for coverage in ("partial", "unknown"):
        limited = desc.model_copy(update={"coverage": coverage})
        with pytest.raises(LogicError, match="incomplete_input"):
            run(limited, [], *metrics)
        empty = run(limited, [], *metrics, require_complete=False)
        assert empty.rows == [{"count": None, "n": None, "s": None}]
        assert not validate_shape(empty.descriptor, empty.rows).conflicts
        assert empty.explain()["groups"][0]["measures"]["n"]["status"] == "uncovered"
        with pytest.raises(LogicError, match="complete_aggregate_required"):
            regroup(empty)


def test_different_conditions_and_denominators_have_separate_contributors():
    optional = NUMBER.model_copy(update={"required": False, "nullable": True})
    desc = model(v=optional, w=WEIGHT, g=TEXT)
    rows = [
        {"v": "2.00", "w": "1.00", "g": "a"},
        {"v": "4", "w": "3.00", "g": "b"},
        {"v": None, "w": "3.00", "g": "b"},
        {"w": "4.00", "g": "a"},
    ]
    a = Predicate(path=("g",), value="a")
    b = Predicate(path=("g",), value="b")
    valid = Predicate(path=("v",), op="gt", value="2")
    measures = [
        metric("ratio", "v", denominator=("v",), where=a, denominator_where=b),
        metric("weighted_avg", "v", weight=("w",)),
        metric("count", where=valid),
    ]
    result = run(desc, rows, *measures)
    assert result.rows == [{"ratio": "0.50", "weighted_avg": "3.50", "count": 1}]
    assert result.rows == regroup(run(desc, rows, *measures, groups=("g",))).rows
    facts = result.explain()["groups"][0]["measures"]
    assert facts["ratio"]["contributors"] == [0]
    assert facts["ratio"]["divisor"]["contributors"] == [1]
    assert facts["weighted_avg"]["denominator"] == "4"
    assert facts["count"]["unknown"] == [2, 3]
    only = run(desc, rows, metric("sum", "v", where=b))
    assert only.origins[0][0].controls == {("g",)} and not only.origins[0][0].values
    assert only.origins[0][1].values == {("v",)}
    assert not only.origins[0][2].values and not only.origins[0][3].values
    (demand,) = requirements(aggregate(*measures))
    assert demand.controls == {("g",), ("v",)}
    assert demand.values == {("v",), ("w",)}


def test_zero_and_unavailable_denominators_are_distinct():
    desc = model(v=NUMBER, w=WEIGHT, g=TEXT)
    rows = [{"v": "10", "w": "0", "g": "a"}, {"v": "-10", "w": "0", "g": "a"}]
    absent = Predicate(path=("g",), value="b")
    result = run(
        desc,
        rows,
        metric("weighted_avg", "v", weight=("w",)),
        metric("ratio", "v", denominator=("v",)),
        metric("ratio", "v", "unknown", denominator=("v",), denominator_where=absent),
    )
    assert result.rows == [{"weighted_avg": None, "ratio": None, "unknown": None}]
    facts = result.explain()["groups"][0]["measures"]
    assert (
        facts["weighted_avg"]["status"]
        == facts["ratio"]["status"]
        == "zero_denominator"
    )
    assert facts["unknown"]["status"] == "unknown_denominator"


def test_exact_arithmetic_is_independent_of_decimal_context_and_rounds_only_at_output():
    desc = model(v=NUMBER, g=TEXT)
    rows = [
        {"v": "90071992547409939999999999.01", "g": "a"},
        {"v": "0.02", "g": "a"},
        {"v": "0.02", "g": "b"},
    ]
    with localcontext() as ctx:
        ctx.prec = 3
        with pytest.raises(LogicError, match="inexact_result"):
            run(desc, rows, metric("avg", "v"))
        metrics = [
            metric("avg", "v", scale=2, rounding="half_even"),
            metric("sum", "v"),
        ]
        result = run(desc, rows, *metrics)
        assert result.rows == [
            {
                "avg": "30023997515803313333333333.02",
                "sum": "90071992547409939999999999.05",
            }
        ]
        partials = run(desc, rows, *metrics, groups=("g",))
        assert regroup(partials).rows == result.rows
        proof = result.explain()["groups"][0]["measures"]["avg"]
        assert Fraction(proof["numerator"]) == Fraction(Decimal(result.rows[0]["sum"]))
        assert proof["rounded"]
    for values, expected in [(["1.00", "1.01"], "1.00"), (["-1.01", "-1.02"], "-1.02")]:
        result = run(desc, [{"v": v} for v in values], metrics[0])
        assert result.rows[0]["avg"] == expected


def test_nonadditive_incompatible_and_out_of_range_measures_are_rejected_even_when_empty():
    def changed(**kw):
        return FieldSpec(value=NUMBER.value.model_copy(update=kw))

    for item in (changed(additive=False), changed(unit=None), changed(dimension=None)):
        with pytest.raises(LogicError, match="additivity_unproven"):
            run(model(v=item), [], metric("sum", "v"))
    with pytest.raises(LogicError, match="incompatible_measure"):
        run(
            model(v=NUMBER, d=changed(unit="other")),
            [],
            metric("ratio", "v", denominator=("d",)),
        )
    with pytest.raises(LogicError, match="unsupported_precision"):
        run(model(v=changed(precision=1000)), [], metric("sum", "v"))
    with pytest.raises(LogicError, match="work_limit"):
        evaluate(
            bind(aggregate(metric("count")), (model(),)), ([{}] * 100,), max_work=101
        )


def test_snapshot_sums_keep_the_required_dimension_on_initial_use_and_reuse():
    desc = model(at=TEXT, k=TEXT, v=NUMBER)
    rows = [
        {"at": "t1", "k": "a", "v": "5"},
        {"at": "t1", "k": "b", "v": "4"},
        {"at": "t2", "k": "a", "v": "10"},
    ]
    measure = metric("sum", "v", required_groups=[("at",)])
    result = run(desc, rows, measure, groups=("at", "k"))
    combined = regroup(result, groups=("at",))
    assert combined.rows == [{"at": "t1", "sum": "9.00"}, {"at": "t2", "sum": "10.00"}]
    assert not combined.descriptor.fields["sum"].value.additive
    with pytest.raises(LogicError, match="nonadditive_dimension"):
        run(desc, rows, measure, groups=("k",))
    with pytest.raises(LogicError, match="nonadditive_dimension"):
        regroup(result)
    with pytest.raises(LogicError, match="additivity_unproven"):
        run(combined.descriptor, combined.rows, metric("sum", "sum"))


def test_impact_is_limited_to_affected_group_and_actual_measure_eligibility():
    desc = model(k=TEXT, test=TEXT, v=NUMBER)
    rows = [
        {"k": "a", "test": "yes", "v": "5"},
        {"k": "a", "test": "no", "v": "4"},
        {"k": "b", "test": "yes", "v": "10"},
    ]
    measure = metric("sum", "v", where=Predicate(path=("test",), value="yes"))
    before = run(desc, rows, measure, groups=("k",))
    after = run(desc, [rows[0], rows[1] | {"k": "b"}, rows[2]], measure, groups=("k",))
    assert before.affected(0, [1], [("v",)])["rows"] == []
    assert before.affected(0, [1], [("test",)]) == {"rows": [0], "inputs": [[0, 1]]}
    assert before.affected(0, [1], [("k",)]) == {"rows": [0], "inputs": [[0, 1]]}
    assert after.affected(0, [1], [("k",)]) == {"rows": [1], "inputs": [[1, 2]]}


def test_count_values_per_entity_reconciles_validity_not_the_unprojected_value():
    rows = [{"v": "5"}, {"v": "6"}]
    op = aggregate(metric("count", "v", basis="entity"))
    result = evaluate(
        bind(op, (model(v=NUMBER),)), (rows,), member_ids={"entity": {0: "a", 1: "a"}}
    )
    assert result.rows == [{"count": 1}]
    assert all(not origin.values for origin in result.origins[0])
