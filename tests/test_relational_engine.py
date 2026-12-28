"""由公开的计算定义走全程本地计划，核对多端选择、临时端与真实控制。"""

import pytest

from suliu.computation import engine
from suliu.computation.logic import Computation
from suliu.computation.planning import layout, plan
from suliu.computation.refs import LogicError, PortRef
from suliu.computation.relational import (
    Aggregate,
    Column,
    Measure,
    Order,
    Window,
)

from .test_relational import LEFT, NUMBER, RIGHT, TEXT, join, model, out


def execute(definition, targets, descriptors, rows, **kwargs):
    # JSON 往返先排除直接传入内部 Python 节点才可执行的情况。
    restored = Computation.model_validate_json(definition.model_dump_json())
    assert restored == definition
    route = plan(restored, targets)
    layouts = {ref: layout(route, ref, descriptors[ref]) for ref in route.inputs}
    return route, engine.execute(engine.bind(route, layouts), rows, {}, **kwargs)


def test_aggregate_as_other_input_threshold_preserves_hidden_control_and_selectivity():
    scalar = PortRef(node="average", port="reference")
    computation = Computation(
        inputs=[LEFT, RIGHT],
        nodes=[
            Aggregate(
                key=scalar.node,
                port=scalar.port,
                source=LEFT,
                scalar=True,
                measures=[Measure(key="mean", op="avg", path=("n",))],
            ),
            {
                "key": "select",
                "source": RIGHT,
                "ports": [
                    {
                        "key": "above",
                        "outputs": [{"key": "id", "expr": ["id"]}],
                        "predicate": {"op": "gt", "args": [["score"], scalar]},
                    },
                    {"key": "all", "outputs": [{"key": "id", "expr": ["id"]}]},
                ],
            },
        ],
        outputs=[
            {"key": "all", "source": {"node": "select", "port": "all"}},
            {"key": "above", "source": {"node": "select", "port": "above"}},
        ],
    )
    desc = {RIGHT: model(id=TEXT, score=NUMBER)}
    inputs = {RIGHT: [{"id": "a", "score": "4"}, {"id": "b", "score": "5"}]}
    independent, single = execute(computation, ("all",), desc, inputs)
    assert tuple(independent.inputs) == (RIGHT,)
    desc[LEFT] = model(n=NUMBER)
    inputs[LEFT] = [{"n": "2"}, {"n": "6"}]
    route, both = execute(computation, ("all", "above"), desc, inputs)
    assert both.outputs["all"] == single.outputs["all"]
    assert both.outputs["above"].members == [{"id": "b"}]
    assert route.for_output("above") == (LEFT, RIGHT)
    assert route.for_output("all") == (RIGHT,)
    assert both.steps[scalar].value == "4.00"
    metrics = both.steps[scalar].evidence["groups"][0]["measures"]["mean"]
    assert metrics["denominator"] == "2" and metrics["contributors"] == [0, 1]
    origin = both.outputs["above"].evidence["origins"][0][0]
    assert scalar.model_dump() in origin["controls"]
    assert origin["values"] == [("id",)]

    # 同值常量的结果相同，但不依赖左端。改变左端均值只会改变原计算的入选资格。
    literal = computation.model_dump(mode="json")
    literal["nodes"][1]["ports"][0]["predicate"]["args"][1] = {"literal": "4.00"}
    fixed, answer = execute(
        Computation.model_validate(literal),
        ("above",),
        {RIGHT: desc[RIGHT]},
        {RIGHT: inputs[RIGHT]},
    )
    assert fixed.for_output("above") == (RIGHT,) and scalar not in answer.steps
    assert answer.outputs["above"].members == both.outputs["above"].members
    direct = answer.outputs["above"].evidence["origins"][0][0]
    assert direct["controls"] == [("score",)] and direct["values"] == [("id",)]
    _, changed = execute(computation, ("above",), desc, inputs | {LEFT: [{"n": "6"}]})
    assert changed.outputs["above"].members == []


def test_named_join_aggregate_and_window_share_actual_members_and_check_expansion():
    matched = PortRef(node="j", port="rows")
    totals = PortRef(node="totals", port="groups")
    definition = Computation(
        inputs=[LEFT, RIGHT],
        nodes=[
            Window(
                key="rank",
                port="top",
                source=totals,
                top_k=1,
                order_by=[Order(path=("sum",), descending=True)],
                tie_break=[Order(path=("k",))],
                outputs=[
                    Column(key="id", path=("k",)),
                    Column(key="value", path=("sum",)),
                ],
            ),
            Aggregate(
                key=totals.node,
                port=totals.port,
                source=matched,
                groups=[Column(key="k", path=("k",))],
                measures=[
                    Measure(key="sum", op="sum", path=("v",), basis="pair"),
                    Measure(key="base", op="sum", path=("v",), basis="base"),
                ],
            ),
            join(outputs=[out("left", "k"), out("left", "v")]),
        ],
        outputs=[{"key": "winner", "source": {"node": "rank", "port": "top"}}],
    )
    descriptors = {LEFT: model(k=TEXT, v=NUMBER), RIGHT: model(k=TEXT)}
    rows = {
        LEFT: [{"k": "a", "v": "9"}, {"k": "a", "v": "6"}, {"k": "b", "v": "20"}],
        RIGHT: [{"k": "a"}, {"k": "a"}, {"k": "b"}],
    }
    route, result = execute(definition, ("winner",), descriptors, rows)
    assert result.outputs["winner"].members == [{"id": "a", "value": "30.00"}]
    assert result.steps[matched].evidence["matching"]["emitted"] == [2, 2, 1]
    assert result.steps[totals].members == [
        {"k": "a", "sum": "30.00", "base": "15.00"},
        {"k": "b", "sum": "20.00", "base": "20.00"},
    ]
    assert [(op.path, op.use) for op in route.inputs[RIGHT]] == [
        (None, "members"),
        (("k",), "match"),
    ]
    with pytest.raises(LogicError, match="intermediate_limit"):
        execute(definition, ("winner",), descriptors, rows, max_rows=4)
    from suliu.computation.relation_types import Budget

    with pytest.raises(LogicError, match="calculation_byte_limit"):
        execute(
            definition,
            ("winner",),
            descriptors,
            rows,
            budget=Budget(10, 500, remaining_bytes=12),
            independent=True,
        )
    with pytest.raises(LogicError, match="calculation_timeout"):
        execute(
            definition,
            ("winner",),
            descriptors,
            rows,
            budget=Budget(10, 500, deadline=0),
            independent=True,
        )


def test_filter_after_left_join_does_not_turn_rejected_matches_into_padding():
    definition = Computation(
        inputs=[LEFT, RIGHT],
        nodes=[
            join("left"),
            {
                "key": "filter",
                "source": {"node": "j", "port": "rows"},
                "ports": [
                    {
                        "key": "absent",
                        "outputs": [{"key": "id", "expr": ["l"]}],
                        "predicate": {"op": "null", "args": [["r"]]},
                    }
                ],
            },
        ],
        outputs=[{"key": "selected", "source": {"node": "filter", "port": "absent"}}],
    )
    _, result = execute(
        definition,
        ("selected",),
        {LEFT: model(k=TEXT, l=TEXT), RIGHT: model(k=TEXT, r=TEXT)},
        {
            LEFT: [{"k": "a", "l": "matched"}, {"k": "b", "l": "unmatched"}],
            RIGHT: [{"k": "a", "r": "rejected"}],
        },
    )
    assert result.outputs["selected"].members == [{"id": "unmatched"}]
    assert result.steps[PortRef(node="j", port="rows")].evidence["matching"][
        "padded"
    ] == [1]
