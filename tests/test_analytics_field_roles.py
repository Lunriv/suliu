"""按实发列和实际短路路径核对成员来源。历史证据经 JSON 往返后再查。"""

import json
from itertools import product

from suliu import lineage_members

from . import test_analytics_members as members
from . import test_relational_grouping as grouping
from .test_evaluation_engine import (
    FLAG,
    NUM,
    OTHER,
    SRC,
    TEXT,
    Computation,
    engine,
    layout,
    model,
    one,
    plan,
)

db = members.db
client = members.client


def accepted(projection):
    graph = projection.model_dump(mode="json")
    graph["nodes"].append(
        {
            "key": "check",
            "source": {"node": "p", "port": "out"},
            "ports": [
                {
                    "key": "filtered",
                    "predicate": {"op": "gt", "args": [["amount"], {"literal": "5"}]},
                    "outputs": [{"key": "name", "expr": ["key"]}],
                }
            ],
        }
    )
    graph["outputs"] = [{"key": "end", "source": {"node": "check", "port": "filtered"}}]
    return Computation.model_validate(graph)


def execute(definition, *sources):
    route = plan(definition, ("end",))
    slots = dict(zip((SRC, OTHER)[: len(sources)], sources, strict=True))
    bound = engine.bind(
        route, {k: layout(route, k, desc) for k, (desc, _) in slots.items()}
    )
    execution = engine.execute(bound, {k: rows for k, (_, rows) in slots.items()}, {})
    proof = json.loads(
        json.dumps(
            {
                "source": route.exports["end"].source.model_dump(),
                "steps": execution.explain(route, "end"),
            }
        )
    )

    def use(*path, fields=None, source=SRC, limit=None):
        actual = {
            "role": source.role,
            "ordinal": 0,
            "readPositions": list(range(len(slots[source][1]))),
        }
        lineage_members.attach_members([actual], proof, limit, path=path, fields=fields)
        return actual["memberUse"]

    return execution.outputs["end"].members, proof["steps"][0]["metrics"], use


def test_renamed_input_is_a_condition_only_and_does_not_taint_the_value_field():
    graph = accepted(one({"amount": ["x"], "key": ["id"]}))
    rows, step, use = execute(
        graph,
        (model(x=NUM, id=TEXT), [{"x": "6", "id": "yes"}, {"x": "2", "id": "no"}]),
    )
    assert rows == [{"name": "yes"}] and "columnOffsets" not in step
    assert use("x")["values"] == []
    assert use("x")["controls"] == [0] and use("x")["excludedControls"] == [1]
    assert use("id")["values"] == [0]
    assert use("id")["controls"] == use("id")["excludedControls"] == []
    assert use("x")["otherCandidates"] == use("id")["otherCandidates"] == [1]


def test_same_field_in_skipped_expression_and_unrelated_direct_output():
    # x 在第二列始终被读取，第一列只在 flag 成立时取用它。
    projection = one(
        {
            "amount": {"op": "if", "args": [["flag"], ["x"], {"literal": "0"}]},
            "ignored": ["x"],
            "key": ["id"],
        }
    )
    args = (
        model(x=NUM, id=TEXT, flag=FLAG),
        [
            {"x": "6", "id": "yes", "flag": True},
            {"x": "9", "id": "skipped", "flag": False},
            {"x": "2", "id": "low", "flag": True},
        ],
    )
    rows, step, use = execute(accepted(projection), args)
    assert rows == [{"name": "yes"}]
    assert len(step["columnOffsets"]["patterns"]) == 2
    assert step["columnOffsets"]["variants"] == [[1]]
    assert "columnPattern" not in str(step["origins"])
    assert use("x")["values"] == []
    assert use("x")["controls"] == [0] and use("x")["excludedControls"] == [2]
    assert use("flag")["controls"] == [0] and use("flag")["excludedControls"] == [1, 2]
    assert use("id")["excludedControls"] == []
    _, _, shown = execute(projection, args)
    assert shown("x", fields=[["amount"]])["values"] == [0, 2]
    assert shown("x", fields=[["ignored"]])["values"] == [0, 1, 2]
    assert shown("flag", fields=[["ignored"]])["controls"] == []


def test_only_ambiguous_branches_need_offsets_and_sibling_children_stay_distinct():
    shared = {"op": "add", "args": [["x"], {"literal": "0"}]}
    _, fixed, _ = execute(one({"a": shared, "b": ["x"]}), (model(x=NUM), [{"x": "1"}]))
    assert "columnOffsets" not in fixed
    expanded = one(
        {
            "amount": {"op": "if", "args": [["flag"], ["x"], {"literal": "0"}]},
            "ignored": ["x"],
        },
        unnest={"path": ["flags"], "key": "flag"},
    )
    desc = model(x=NUM, flags={"value": {"type": "array", "items": FLAG["value"]}})
    _, step, use = execute(
        expanded,
        (desc, [{"x": "9", "flags": [False, True]}, {"x": "7", "flags": [False]}]),
    )
    assert step["columnOffsets"]["variants"] == [[[0, 1]]]
    assert use("x", fields=[["amount"]], limit=1)["values"] == []
    assert use("x", fields=[["amount"]])["values"] == [0]
    assert use("x", fields=[["ignored"]])["values"] == [0, 1]


def test_condition_and_direct_value_of_same_field_stay_separate_without_skipping():
    source = (model(flag=FLAG), [{"flag": True}, {"flag": False}])
    for expr in (
        {"op": "if", "args": [["flag"], {"literal": "yes"}, {"literal": "no"}]},
        {"op": "missing", "args": [["flag"]]},
        {"op": "null", "args": [["flag"]]},
    ):
        _, _, use = execute(one({"derived": expr, "direct": ["flag"]}), source)
        condition = use("flag", fields=[["derived"]])
        value = use("flag", fields=[["direct"]])
        assert condition["controls"] == value["values"] == [0, 1]
        assert condition["values"] == value["controls"] == []


def relational(node, inputs=(SRC,)):
    return Computation(
        inputs=inputs,
        nodes=[node],
        outputs=[{"key": "end", "source": {"node": node["key"], "port": node["port"]}}],
    )


def test_one_of_two_measures_uses_only_its_own_contributors_and_conditions():
    graph = relational(
        {
            "key": "group",
            "port": "all",
            "source": SRC,
            "measures": [
                {"key": "all", "op": "sum", "path": ["x"]},
                {
                    "key": "some",
                    "op": "sum",
                    "path": ["x"],
                    "where": {"path": ["flag"], "op": "eq", "value": True},
                },
            ],
        }
    )
    _, _, use = execute(
        graph,
        (
            model(x=NUM, flag=FLAG),
            [{"x": "1", "flag": False}, {"x": "2", "flag": True}],
        ),
    )
    assert use("x", fields=[["some"]])["values"] == [1]
    assert use("x", fields=[["some"]])["controls"] == [1]
    assert use("x", fields=[["all"]])["values"] == [0, 1]
    assert use("flag", fields=[["all"]])["controls"] == []
    assert use("flag", fields=[["some"]])["controls"] == [0, 1]


def test_missing_weight_checks_are_distinct_from_unread_weight_and_survive_regroup():
    optional = NUM | {"nullable": True, "required": False}
    source = model(x=optional, weight=optional, label=TEXT)
    records = [
        {"x": "4", "weight": "1", "label": "a"},
        {"x": "8", "weight": None, "label": "a"},
        {"x": None, "weight": "5", "label": "a"},
        {"x": "8", "label": "b"},
        {"weight": "7", "label": "b"},
        {"x": "6", "weight": "1", "label": "b"},
    ]
    metrics = [
        grouping.metric("weighted_avg", "x", "mean", weight=("weight",)),
        grouping.metric("sum", "x", "total"),
    ]
    graph = relational({"key": "g", "port": "rows", "source": SRC, "measures": metrics})
    rows, _, use = execute(graph, (source, records))
    assert float(rows[0]["mean"]) == 5
    for fields in (None, [["mean"]]):
        weight = use("weight", fields=fields)
        assert weight["values"] == [0, 5]
        assert weight["controls"] == [0, 1, 3, 5]
    assert use("weight", fields=[["total"]])["controls"] == []
    split = grouping.run(source, records, *metrics, groups=("label",))
    merged = grouping.regroup(split, measures=("mean",))
    assert [r.row for r in merged.origins[0] if ("weight",) in r.controls] == [
        0,
        1,
        3,
        5,
    ]


def test_duplicate_weight_checks_do_not_add_a_second_contributor():
    source = model(x=NUM, weight=NUM)
    metric = grouping.metric(
        "weighted_avg", "x", basis="source_object", weight=("weight",)
    )
    row = {"x": "6", "weight": "1"}
    result = grouping.evaluate(
        grouping.bind(grouping.aggregate(metric), (source,)),
        ([row, row.copy()],),
        member_ids={"source_object": {0: "first", 1: "first"}},
    )
    assert [r.row for r in result.origins[0] if ("weight",) in r.controls] == [0, 1]
    assert [r.row for r in result.origins[0] if ("weight",) in r.values] == [0]


def test_unmatched_pair_does_not_consult_a_measure_condition():
    left = model(id=TEXT, flag=FLAG)
    right = model(id=TEXT, x=NUM)
    graph = Computation(
        inputs=(SRC, OTHER),
        nodes=[
            {
                "key": "j",
                "port": "rows",
                "how": "left",
                "left": SRC,
                "right": OTHER,
                "on": [{"left": ["id"], "right": ["id"]}],
                "outputs": [
                    {"key": "pass", "side": "left", "path": ["flag"]},
                    {"key": "x", "side": "right", "path": ["x"]},
                ],
            },
            {
                "key": "g",
                "port": "rows",
                "source": {"node": "j", "port": "rows"},
                "measures": [
                    {
                        "key": "paired",
                        "op": "count",
                        "basis": "pair",
                        "where": {"path": ["pass"], "op": "eq", "value": True},
                    },
                    {
                        "key": "rate",
                        "op": "ratio",
                        "path": ["x"],
                        "basis": "pair",
                        "denominator": ["x"],
                        "denominatorWhere": {
                            "path": ["pass"],
                            "op": "eq",
                            "value": True,
                        },
                    },
                    {"key": "all", "op": "count"},
                ],
            },
        ],
        outputs=[{"key": "end", "source": {"node": "g", "port": "rows"}}],
    )
    rows, _, use = execute(
        graph,
        (left, [{"id": "a", "flag": True}, {"id": "b", "flag": True}]),
        (right, [{"id": "a", "x": "1"}]),
    )
    assert (
        rows[0]["paired"] == 1 and rows[0]["all"] == 2 and float(rows[0]["rate"]) == 1
    )
    for fields in (None, [["paired"]], [["rate"]]):
        assert use("flag", fields=fields)["controls"] == [0]
    assert use("flag", fields=[["all"]])["controls"] == []


def test_sides_with_same_field_name_remain_distinct_after_join():
    graph = relational(
        {
            "key": "pairs",
            "port": "all",
            "how": "inner",
            "left": SRC,
            "right": OTHER,
            "on": [{"left": ["id"], "right": ["id"]}],
            "outputs": [
                {"key": s, "side": s, "path": ["x"]} for s in ("left", "right")
            ],
        },
        (SRC, OTHER),
    )
    desc = model(x=NUM, id=TEXT)
    _, _, use = execute(
        graph, (desc, [{"x": "1", "id": "a"}]), (desc, [{"x": "2", "id": "a"}])
    )
    for side, other in ((SRC, OTHER), (OTHER, SRC)):
        fields = [["left" if side == SRC else "right"]]
        assert use("x", fields=fields, source=side)["values"] == [0]
        assert use("x", fields=fields, source=other)["values"] == []
        assert use("id", fields=fields, source=other)["controls"] == [0]


def test_clipped_window_columns_do_not_attribute_unreturned_neighbor_values():
    node = members.ranking("unused")["definition"]["nodes"][0]
    node["source"] = SRC
    _, _, use = execute(
        relational(node),
        (
            model(score=NUM, id=TEXT),
            [
                {"score": "9", "id": "a"},
                {"score": "7", "id": "b"},
                {"score": "8", "id": "c"},
            ],
        ),
    )
    identifier = use("score", fields=[["identifier"]], limit=1)
    assert identifier["values"] == identifier["supporting"] == []
    assert identifier["controls"] == [0] and identifier["otherCandidates"] == [1, 2]
    assert use("score", fields=[["next"]], limit=1)["values"] == [2]
    assert use("score", fields=[["pair"]], limit=1)["values"] == [0, 2]


def test_hidden_distinct_key_and_expansion_determine_membership():
    graph = one({"n": ["x"], "visible": ["id"]}, distinct=True, distinct_by=["n"])
    rows, _, use = execute(
        graph, (model(x=NUM, id=TEXT), [{"x": "2", "id": "a"}, {"x": "2", "id": "a"}])
    )
    assert rows == [{"n": "2", "visible": "a"}]
    hidden = use("x", fields=[["visible"]])
    assert hidden["members"] == hidden["controls"] == [0, 1] and hidden["values"] == []
    assert use("id", fields=[["visible"]])["controls"] == []
    graph = one({"visible": ["id"]}, unnest={"key": "part", "path": ["items"]})
    desc = model(id=TEXT, items={"value": {"type": "array", "items": TEXT["value"]}})
    _, _, use = execute(
        graph, (desc, [{"id": "a", "items": ["yes", "no"]}, {"id": "b", "items": []}])
    )
    assert use("items")["controls"] == [0] and use("items")["values"] == []
    assert use("items")["otherCandidates"] == [1]


def test_nested_output_clipping_maps_only_the_requested_leaf():
    desc = model(data={"value": {"type": "object", "fields": {"x": NUM, "id": TEXT}}})
    graph = one({"renamed": ["data"]})
    _, _, use = execute(graph, (desc, [{"data": {"x": "2", "id": "a"}}]))
    assert use("data", "id", fields=[["renamed", "id"]])["values"] == [0]
    assert use("data", "x", fields=[["renamed", "id"]])["values"] == []


def _count_condition(skip):
    return Computation(
        inputs=[SRC, OTHER],
        nodes=[
            {
                "key": "filter",
                "source": OTHER,
                "ports": [
                    {
                        "key": "selected",
                        "predicate": {"op": "gt", "args": [["x"], {"literal": "5"}]},
                        "outputs": [{"key": "amount", "expr": ["x"]}],
                    }
                ],
            },
            {
                "key": "count",
                "port": "n",
                "scalar": True,
                "source": {"node": "filter", "port": "selected"},
                "measures": [{"key": "n", "op": "count"}],
            },
            {
                "key": "main",
                "source": SRC,
                "ports": [
                    {
                        "key": "out",
                        "predicate": {
                            "op": "or",
                            "args": [
                                {"literal": skip},
                                {
                                    "op": "gt",
                                    "args": [
                                        {"node": "count", "port": "n"},
                                        {"literal": 0},
                                    ],
                                },
                            ],
                        },
                        "outputs": [{"key": "label", "expr": ["id"]}],
                    }
                ],
            },
        ],
        outputs=[{"key": "end", "source": {"node": "main", "port": "out"}}],
    )


def test_unused_scalar_parent_does_not_turn_its_filter_into_an_output_condition():
    labels = model(id=TEXT), [{"id": "a"}]
    values = model(x=NUM), [{"x": "1"}, {"x": "8"}]
    selected, _, skipped = execute(_count_condition(True), labels, values)
    admitted, _, taken = execute(_count_condition(False), labels, values)
    assert selected == admitted == [{"label": "a"}]
    unused = skipped("x", source=OTHER)
    assert unused["controls"] == unused["excludedControls"] == []
    assert unused["otherCandidates"] == [0, 1]
    active = taken("x", source=OTHER)
    assert active["controls"] == [1] and active["excludedControls"] == [0]
    assert active["values"] == [] and active["otherCandidates"] == [0]
    empty, _, filtered = execute(
        _count_condition(False), labels, (model(x=NUM), [{"x": "2"}])
    )
    assert empty == [] and filtered("x", source=OTHER)["excludedControls"] == [0]


def test_combined_columns_have_the_same_uses_as_their_independent_evaluation():
    optional = FLAG | {"required": False, "nullable": True}
    missing = object()
    rows = [
        {k: v for k, v in zip("abc", values, strict=True) if v is not missing}
        for values in product([True, False, None, missing], repeat=3)
    ]
    args = model(a=optional, b=optional, c=optional), rows
    expressions = {
        "direct": ["a"],
        "selected": {"op": "if", "args": [["a"], ["b"], ["c"]]},
        "unknown": {"op": "missing", "args": [["a"]]},
        "empty": {"op": "null", "args": [["a"]]},
        "both": {"op": "and", "args": [["a"], ["b"]]},
        "either": {"op": "or", "args": [["a"], ["c"]]},
        "fill": {"op": "fill_null", "args": [["a"], ["c"]]},
        "nested": {
            "op": "if",
            "args": [{"op": "missing", "args": [["a"]]}, ["b"], ["a"]],
        },
    }
    for test in (None, {"op": "or", "args": [["a"], ["b"]]}):
        _, _, combined = execute(one(expressions, predicate=test), args)
        for name, expr in expressions.items():
            _, _, standalone = execute(one({name: expr}, predicate=test), args)
            for source in "abc":
                assert combined(source, fields=[[name]]) == standalone(source), (
                    name,
                    source,
                )


def test_window_count_uses_validity_and_neighbor_records_keep_leaf_selection():
    desc = model(
        id=TEXT,
        score=NUM,
        data={"value": {"type": "object", "fields": {"x": NUM, "s": TEXT}}},
    )
    args = (
        desc,
        [
            {"id": "a", "score": "1", "data": {"x": "6", "s": "yes"}},
            {"id": "b", "score": "2", "data": {"x": "7", "s": "no"}},
        ],
    )
    defn = relational(
        {
            "key": "w",
            "port": "one",
            "source": SRC,
            "outputs": [{"key": "id", "path": ["id"]}],
            "orderBy": [{"path": ["id"]}],
            "functions": [
                {"key": "next", "op": "lead", "path": ["data"]},
                {
                    "key": "size",
                    "op": "count",
                    "path": ["score"],
                    "frame": {"mode": "rows", "start": 0, "end": 1},
                },
            ],
        }
    )
    _, _, use = execute(defn, args)
    assert use("data", "s", fields=[["next", "s"]], limit=1)["values"] == [1]
    assert use("data", "x", fields=[["next", "s"]], limit=1)["values"] == []
    counted = use("score", fields=[["size"]], limit=1)
    assert counted["controls"] == counted["supporting"] == [0, 1]
    assert counted["values"] == []


def test_persisted_delivery_and_result_trace_follow_actual_public_fields(client):
    binding = members.analysis.numeric_source(client, actions=["evaluate", "retain"])
    ref = members.sequence(client, binding, [6, 2, 8])
    members.authorize(client)
    request = members.request_for(ref, "x")
    definition = request["definition"]
    definition["nodes"][0]["ports"][0]["outputs"] = [
        {"key": "amount", "expr": ["x"]},
        {"key": "key", "expr": ["id"]},
    ]
    definition["nodes"].append(
        {
            "key": "check",
            "source": {"node": "project", "port": "x"},
            "ports": [
                {
                    "key": "filtered",
                    "predicate": {"op": "gt", "args": [["amount"], {"literal": "5"}]},
                    "outputs": [
                        {"key": "name", "expr": ["key"]},
                        {"key": "metric", "expr": ["amount"]},
                    ],
                }
            ],
        }
    )
    definition["outputs"][0]["source"] = {"node": "check", "port": "filtered"}
    clipped = request | {"outputs": [{"key": "x", "fields": [["name"]], "limit": 1}]}
    actual = members.evaluate(client, clipped)
    assert actual["outputs"][0]["rows"] == [{"name": "1"}]

    def find(path):
        (hit,) = members.trace(client, ref, scope={"path": [path]})["items"]
        assert "_fields" not in str(hit)
        return hit["processingInputs"][0]["outputs"][0]["memberUse"]

    assert find("x")["controls"] == [0] and find("x")["excludedControls"] == [1]
    assert find("x")["values"] == []
    assert find("id")["values"] == [0] and find("id")["excludedControls"] == []
    kept = members.retained(client, request, "x")
    (recorded,) = members.production(client, kept, "result", backward=True)["items"]
    whole = recorded["inputs"][0]["memberUse"]
    assert whole["members"] == whole["controls"] == whole["values"] == [0, 2]
    assert whole["excludedControls"] == [1]
