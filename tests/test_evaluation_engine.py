"""组合语义回归。期望值独立给定，包含 P1 等价式与会收窄保证的反例。"""

from collections import Counter
from copy import deepcopy
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from suliu.computation import engine
from suliu.computation.logic import Alias, Computation
from suliu.computation.planning import layout, plan
from suliu.computation.refs import InputRef, LogicError
from suliu.governance.quality import Observation, QualityRule
from suliu.model.descriptor import DataDescriptor

SRC = InputRef(role="main")
OTHER = InputRef(role="other")
TEXT = {"value": {"type": "text"}}
N = {
    "type": "decimal",
    "scale": 3,
    "precision": 40,
    "unit": "u",
    "dimension": "d",
    "additive": True,
}
NUM = {"value": N}
FLAG = {"value": {"type": "boolean"}}


def model(**values):
    return DataDescriptor(
        grain="observation", ordered=False, coverage="complete", fields=values
    )


def one(outputs, *, predicate=None, req=None, **kw):
    return Computation(
        inputs=[SRC],
        requirements=[{"source": SRC, **req}] if req else [],
        nodes=[
            {
                "key": "p",
                "source": SRC,
                "ports": [
                    {
                        "key": "out",
                        "predicate": predicate,
                        "outputs": [{"key": k, "expr": v} for k, v in outputs.items()],
                        **kw,
                    }
                ],
            }
        ],
        outputs=[{"key": "end", "source": {"node": "p", "port": "out"}}],
    )


def run(definition, actual, rows, aliases=(), **kw):
    route = plan(definition, ("end",))
    inp = layout(route, SRC, actual, aliases, **kw)
    return engine.execute(engine.bind(route, {SRC: inp}), {SRC: rows}, {}).outputs[
        "end"
    ]


def test_input_mapping_and_identity():
    a = one({"copy": ["first"]}, req={"fields": [{"path": ["first"], "spec": NUM}]})
    source = model(
        foo={"value": {"type": "object", "fields": {"a.b": NUM}}}, unrelated=TEXT
    )
    assert run(
        a,
        source,
        [{"foo": {"a.b": "1.090"}}],
        (Alias(path=("first",), actual=("foo", "a.b")),),
    ).members == [{"copy": "1.090"}]
    other = model(measure=NUM, **{"foo.a.b": TEXT})
    assert run(
        a, other, [{"measure": "1.090"}], (Alias(path=("first",), actual=("measure",)),)
    ).members == [{"copy": "1.090"}]
    pinned = one({"copy": ["first"]}, req={"revision": uuid4()})
    with pytest.raises(LogicError, match="identity"):
        run(pinned, model(first=NUM), [], revision=uuid4())
    with pytest.raises(LogicError, match="nullable"):
        run(a, model(first={**NUM, "nullable": True}), [])
    with pytest.raises(LogicError, match="key_not_guaranteed"):
        run(one({"x": ["a"]}, req={"key": [["a"]]}), model(a=TEXT), [{"a": "unique"}])


def test_arithmetic_uses_type_not_sample():
    expr = one({"sum": {"op": "add", "args": [["a"], ["b"]]}})
    inputs = model(a=NUM, b=NUM)
    different = model(a=NUM, b={"value": {**N, "unit": "other"}})
    assert (
        run(one({"k": ["b"]}), different, []).descriptor.field(("k",)).value.unit
        == "other"
    )
    with pytest.raises(LogicError, match="incompatible_measure"):
        run(expr, different, [{"a": "1.002", "b": "1.001"}])
    with pytest.raises(LogicError, match="unsupported_precision"):
        run(expr, model(a=NUM, b={"value": {**N, "precision": 1000}}), [])
    assert run(
        expr, inputs, [{"a": "9999999999999999999999999999999999999.999", "b": "0.001"}]
    ).members == [{"sum": "10000000000000000000000000000000000000.000"}]


def test_endpoint_closure_hidden_dependencies_and_ordinal():
    repeated = InputRef(role="main", ordinal=2)
    d = Computation(
        inputs=[SRC, OTHER, repeated],
        nodes=[
            {
                "key": "select",
                "source": {"node": "project", "port": "a"},
                "ports": [
                    {
                        "key": "out",
                        "outputs": [{"key": "v", "expr": ["v"]}],
                        "predicate": {
                            "op": "ge",
                            "args": [["v"], {"node": "parameter", "port": "g"}],
                        },
                    }
                ],
            },
            {
                "key": "parameter",
                "ports": [
                    {"key": "g", "expr": {"operand": {"literal": "100"}, "to": N}}
                ],
            },
            {
                "key": "project",
                "source": repeated,
                "ports": [
                    {
                        "key": "a",
                        "outputs": [
                            {"key": "v", "expr": {"op": "add", "args": [["a"], ["a"]]}}
                        ],
                    },
                    {"key": "b", "outputs": [{"key": "unused", "expr": ["secret"]}]},
                ],
            },
            {
                "key": "unrelated",
                "source": OTHER,
                "ports": [{"key": "b", "outputs": [{"key": "y", "expr": ["z"]}]}],
            },
        ],
        outputs=[
            {"key": "end", "source": {"node": "select", "port": "out"}},
            {"key": "b", "source": {"node": "unrelated", "port": "b"}},
        ],
    )
    route = plan(d, ("end",))
    assert list(route.inputs) == [repeated]
    assert [o.path for o in route.inputs[repeated] if o.path] == [("a",), ("a",)]
    inp = layout(route, repeated, model(a=NUM), append_only=True)
    result = engine.execute(
        engine.bind(route, {repeated: inp}),
        {repeated: [{"a": "4.001"}, {"a": "51"}]},
        {},
    )
    assert result.outputs["end"].members == [{"v": "102.000"}]
    ev = result.explain(route, "end")
    assert ev[-1]["metrics"]["origins"][0][0]["controls"] == [
        ("v",),
        {"node": "parameter", "port": "g"},
    ]
    assert ev[-1]["metrics"]["changes"]["appendOnly"] is False
    assert ev[-1]["metrics"]["excluded"] == [[0, None, "failed"]]


def test_cleaning_preserves_absence_invalid_and_branch_evidence():
    src = model(
        parent={
            "required": False,
            "nullable": True,
            "value": {
                "type": "object",
                "fields": {"x": {**TEXT, "required": False, "nullable": True}},
            },
        },
        b={**FLAG, "required": False},
    )
    raw = [
        {},
        {"parent": None},
        {"parent": {}},
        {"parent": {"x": None}},
        {"parent": {"x": ""}},
        {"parent": {"x": "not_numeric"}},
        {"parent": {"x": "111.010"}},
        {"parent": {"x": "9007199254740993.001"}},
    ]
    original = deepcopy(raw)
    d = one(
        {
            "v": {
                "operand": ["parent", "x"],
                "to": N,
                "onError": "substitute",
                "replacement": {"literal": "-1"},
            }
        }
    )
    result = run(d, src, raw)
    assert result.members == [
        {},
        {},
        {},
        {"v": None},
        {"v": "-1"},
        {"v": "-1"},
        {"v": "111.010"},
        {"v": "9007199254740993.001"},
    ]
    assert result.evidence["events"] == {
        "null": 1,
        "missing": 3,
        "invalid": 2,
        "substituted": 2,
        "converted": 2,
    }
    assert raw == original
    d = one(
        {
            "v": {
                "op": "if",
                "args": [
                    ["b"],
                    {"operand": ["parent", "x"], "to": N},
                    {"literal": "2.000"},
                ],
            }
        }
    )
    for invalid in raw[4:6]:
        ok = run(d, src, [{**invalid, "b": False}])
        assert ok.members == [{"v": "2.000"}]
        assert ok.evidence["origins"][0][0] == {
            "row": 0,
            "values": [],
            "controls": [("b",)],
        }
        with pytest.raises(LogicError, match="conversion_failed"):
            run(d, src, [{**invalid, "b": True}])
    assert raw == original


def test_unnest_key_loss_changes_distinct_and_representatives():
    data = model(
        id=TEXT,
        items={
            "required": False,
            "value": {"type": "array", "items": TEXT["value"], "itemNullable": True},
        },
    )
    data = data.model_copy(update={"key": (("id",),)})
    raw = [
        {"id": "i", "items": ["a", "a", None]},
        {"id": "z", "items": []},
        {"id": "y"},
    ]
    u = {"path": ["items"], "key": "item", "position": "i", "keepEmpty": True}
    result = run(
        one({"a": ["item"], "k": ["id"], "pos": ["i"]}, unnest=u),
        data,
        raw,
        stable_key=True,
    )
    assert result.members == [
        {"a": "a", "k": "i", "pos": "0"},
        {"a": "a", "k": "i", "pos": "1"},
        {"a": None, "k": "i", "pos": "2"},
        {"k": "z"},
        {"k": "y"},
    ]
    assert result.descriptor.key == ()
    assert result.evidence["changes"] == {
        "form": "replace_range",
        "appendOnly": False,
        "key": (),
        "parentKey": (("id",),),
    }
    assert result.evidence["events"] == {
        "elements": 3,
        "emptyArray": 1,
        "absent": 1,
        "nullElements": 1,
    }
    unique = run(one({"a": ["item"]}, unnest=u, distinct=True), data, raw)
    assert unique.members == [{"a": "a"}, {"a": None}, {}]
    assert [len(x) for x in unique.evidence["origins"]] == [2, 1, 2]
    with pytest.raises(LogicError, match="conflicting_representative"):
        run(
            one(
                {"a": ["item"], "pos": ["i"]}, unnest=u, distinct=True, distinctBy=["a"]
            ),
            data,
            raw,
        )


def test_unnest_filter_and_reordering_keep_offsets_local_to_each_parent():
    source = model(
        id=TEXT, items={"value": {"type": "array", "items": TEXT["value"]}}
    ).model_copy(update={"key": (("id",),)})
    rows = [
        {"id": "a", "items": ["keep", "drop", "keep"]},
        {"id": "b", "items": ["keep"]},
    ]
    columns = {"parent": ["id"], "value": ["item"], "pos": ["offset"]}
    expand = {"path": ["items"], "key": "item", "position": "offset"}
    filtered = one(
        columns,
        unnest=expand,
        predicate={"op": "eq", "args": [["item"], {"literal": "keep"}]},
    )
    initial = run(one(columns, unnest=expand), source, rows, stable_key=True)
    kept = run(filtered, source, rows, stable_key=True)
    moved = [{"id": "a", "items": ["drop", "keep", "keep"]}, rows[1]]
    reordered = run(filtered, source, moved, stable_key=True)
    assert initial.members[1] == {"parent": "a", "value": "drop", "pos": "1"}
    assert kept.evidence["excluded"] == [[0, 1, "failed"]]
    assert reordered.evidence["excluded"] == [[0, 0, "failed"]]
    for result, first in ((kept, 0), (reordered, 1)):
        assert result.members == [
            {"parent": "a", "value": "keep", "pos": str(first)},
            {"parent": "a", "value": "keep", "pos": "2"},
            {"parent": "b", "value": "keep", "pos": "0"},
        ]
        assert [
            (origin["row"], origin["index"]) for (origin,) in result.evidence["origins"]
        ] == [(0, first), (0, 2), (1, 0)]
        assert not result.descriptor.key
        assert result.evidence["changes"] == {
            "form": "replace_range",
            "appendOnly": False,
            "key": (),
            "parentKey": (("id",),),
        }
    incomplete = source.model_copy(update={"coverage": "partial"})
    changes = run(filtered, incomplete, moved, stable_key=True).evidence["changes"]
    assert changes == {
        "form": "snapshot",
        "appendOnly": False,
        "key": (),
        "parentKey": (),
    }


def test_observation_denominators_and_rejudgment():
    rows = [{"v": "ok"}] * 8 + [{"v": "x"}] * 2
    d = one(
        {"checked": ["v"]},
        predicate={"op": "eq", "args": [["v"], {"literal": "ok"}]},
        observe={"path": ["checked"], "value": "ok"},
    )
    result = run(d, model(v=TEXT), rows)
    metrics = result.evidence
    before = Observation.model_validate(metrics["input"])
    after = Observation.model_validate(metrics["output"])
    assert (
        before.rates()["lower"],
        metrics["selected"] / metrics["parents"],
        after.rates()["lower"],
    ) == (0.8, 0.8, 1)
    for threshold, expected in ((80, "passed"), (81, "quality_failed")):
        assert (
            before.verdict(
                QualityRule(purpose="use", minimum_percent=threshold),
                "use",
                datetime.now(UTC),
            )
            == expected
        )
    assert (
        run(d, model(v={**TEXT, "nullable": True}), [{"v": None}]).evidence["input"][
            "unknown"
        ]
        == 1
    )


def test_filling_preserves_raw_failure_unknown_and_both_denominators():
    rows = [{"v": "ok"} for _ in range(8)] + [{"v": " ok "}, {"v": None}]
    original = {
        "key": "raw",
        "outputs": [{"key": "checked", "expr": ["v"]}],
        "observe": {"path": ["checked"], "value": "ok"},
    }
    filled = {
        "op": "fill_null",
        "args": [{"op": "trim", "args": [["v"]]}, {"literal": "ok"}],
    }
    clean = original | {
        "key": "clean",
        "outputs": [{"key": "checked", "expr": filled}],
    }
    definition = Computation(
        inputs=[SRC],
        nodes=[{"key": "p", "source": SRC, "ports": [original, clean]}],
        outputs=[
            {"key": k, "source": {"node": "p", "port": k}} for k in ("raw", "clean")
        ],
    )
    route = plan(definition, ("raw", "clean"))
    inp = layout(route, SRC, model(v=TEXT | {"nullable": True}))
    outputs = engine.execute(engine.bind(route, {SRC: inp}), {SRC: rows}, {}).outputs
    assert rows[-2:] == [{"v": " ok "}, {"v": None}]
    assert outputs["raw"].members == [{"checked": row["v"]} for row in rows]
    assert outputs["clean"].members == [{"checked": "ok"}] * 10
    raw, derived = (outputs[key].evidence for key in ("raw", "clean"))
    assert not raw["events"] and derived["events"] == {"filled": 1}
    assert raw["selected"] == derived["selected"] == 10
    before, after = (Observation.model_validate(m["output"]) for m in (raw, derived))
    assert (before.total, before.passed, before.failed, before.unknown) == (10, 8, 1, 1)
    assert (after.total, after.passed, after.failed, after.unknown) == (10, 10, 0, 0)
    assert (before.rates()["lower"], before.rates()["upper"]) == (0.8, 0.9)
    assert after.rates()["lower"] == 1
    rule = QualityRule(purpose="use", minimum_percent=95)
    at = datetime.now(UTC)
    assert before.verdict(rule, "use", at) == "quality_failed"
    assert after.verdict(rule, "use", at) == "passed"


def test_masks_and_reduction_of_guarantees():
    desc = model(id=TEXT, n=NUM).model_copy(update={"key": (("id",),)})
    rows = [{"id": "a", "n": "19.950"}, {"id": "b", "n": "2.250"}]
    d = one(
        {
            "anon": {"method": "redact", "path": ["id"]},
            "rounded": {"method": "round", "scale": 1, "path": ["n"]},
        }
    )
    r = run(d, desc, rows, stable_key=True)
    assert r.members == [
        {"anon": "***", "rounded": "20.0"},
        {"anon": "***", "rounded": "2.2"},
    ]
    assert not r.descriptor.key
    assert r.evidence["changes"]["form"] == "multiset"
    extended = [*rows, {"id": "c", "n": "19.950"}]
    identity = one({"id": ["id"], "n": ["n"]})
    ordered = desc.model_copy(update={"ordered": True})
    before, after = (
        run(identity, ordered, batch, append_only=True) for batch in (rows, extended)
    )
    assert before.members == [{"id": "a", "n": "19.950"}, {"id": "b", "n": "2.250"}]
    assert after.members == [
        {"id": "a", "n": "19.950"},
        {"id": "b", "n": "2.250"},
        {"id": "c", "n": "19.950"},
    ]
    assert after.members[: len(before.members)] == before.members
    for result in (before, after):
        assert result.evidence["changes"]["form"] == "append"
        assert result.evidence["changes"]["appendOnly"]
        assert result.descriptor.ordered and result.descriptor.key == (("id",),)
    assert (
        run(one({"k": ["id"]}), desc, rows, stable_key=True).evidence["changes"]["form"]
        == "keyed"
    )
    assert (
        run(one({"k": ["id"]}, limit=1), desc, rows, stable_key=True).evidence[
            "changes"
        ]["form"]
        == "snapshot"
    )
    without_key = one({"a": ["n"]})
    for batch, expected in (
        (rows, {"19.950": 1, "2.250": 1}),
        (extended, {"19.950": 2, "2.250": 1}),
    ):
        projected = run(without_key, desc, batch, stable_key=True)
        assert not projected.descriptor.key
        assert projected.evidence["changes"]["form"] == "multiset"
        assert Counter(row["a"] for row in projected.members) == expected
    with pytest.raises(LogicError, match="precision"):
        run(one({"k": {"method": "round", "scale": 3, "path": ["n"]}}), desc, rows)


def test_guard_required_parameter_and_result_isolation():
    d = Computation(
        inputs=[SRC, OTHER],
        parameters=[{"key": "cfg", "spec": FLAG}],
        nodes=[
            {
                "key": "ok",
                "source": SRC,
                "ports": [{"key": "v", "outputs": [{"key": "v", "expr": ["v"]}]}],
            },
            {
                "key": "bad",
                "source": OTHER,
                "ports": [
                    {
                        "key": "v",
                        "outputs": [
                            {"key": "d", "expr": {"operand": ["raw"], "to": N}}
                        ],
                    }
                ],
            },
            {"key": "flag", "ports": [{"key": "allow", "expr": {"parameter": "cfg"}}]},
        ],
        outputs=[
            {
                "key": "ok",
                "source": {"node": "ok", "port": "v"},
                "requires": [{"node": "flag", "port": "allow"}],
            },
            {"key": "other", "source": {"node": "bad", "port": "v"}},
        ],
    )
    r = plan(d, ("ok", "other"))
    bound = engine.bind(
        r,
        {SRC: layout(r, SRC, model(v=TEXT)), OTHER: layout(r, OTHER, model(raw=TEXT))},
    )
    rows = {SRC: [{"v": "a"}], OTHER: [{"raw": "?"}]}
    result = engine.execute(bound, rows, {"cfg": True}, independent=True)
    assert (
        list(result.outputs) == ["ok"]
        and result.failures["other"].code == "conversion_failed"
    )
    result = engine.execute(bound, rows, {"cfg": False}, independent=True)
    assert result.failures["ok"].code == "condition_not_proved"
    for params, reason in [
        ({}, "missing_parameter"),
        ({"cfg": "false"}, "invalid_parameter"),
    ]:
        with pytest.raises(LogicError, match=reason):
            engine.execute(bound, rows, params)
    with pytest.raises(LogicError, match="work_limit"):
        engine.execute(bound, rows, {"cfg": True}, max_work=1)
