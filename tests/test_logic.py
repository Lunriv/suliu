"""P3-AC-01：两种语法的逻辑含义、局部作用域与引用位置。"""

import pytest
from pydantic import ValidationError

from suliu.computation.logic import (
    Assignment,
    Call,
    Computation,
    Constant,
    Convert,
    Export,
    InputRef,
    LogicError,
    Parameter,
    ParameterRef,
    PortRef,
    Project,
    Projection,
    Values,
)
from suliu.computation.plan import Output, Plan
from suliu.model.validation import Predicate
from suliu.storage import compose_slice

from . import test_slices as slices

base_db, client, db, pair = slices.base_db, slices.client, slices.db, slices.pair


def ref(node, port="out"):
    return PortRef(node=node, port=port)


def field(key, expr):
    return Assignment(key=key, expr=expr)


def project(key, source, *outputs, port="out"):
    return Project(
        key=key, source=source, ports=[Projection(key=port, outputs=outputs)]
    )


def export(node, port="out"):
    return Export(key=port, source=ref(node, port))


def test_p1_and_named_selection_have_one_meaning():
    src = InputRef(role="same", ordinal=2)
    legacy = Plan(
        outputs=[
            Output(key="a", path=["a.b"]),
            Output(key="b", path=["a", "b"]),
            Output(key="again", path=["a.b"]),
            Output(key="twice", path=["x"], add=["x"]),
        ],
        predicate={"path": ["p"], "op": "ge", "value": "9007199254740993"},
        distinct=True,
        limit=0,
        require_complete=True,
    )
    named = Projection(
        key="out",
        outputs=[
            field("a", ("a.b",)),
            field("b", ("a", "b")),
            field("again", ("a.b",)),
            field("twice", Call(op="add", args=[("x",), ("x",)])),
        ],
        predicate=Call(op="ge", args=[("p",), Constant(literal="9007199254740993")]),
        distinct=True,
        limit=0,
        require_complete=True,
    )
    expected = Computation(
        inputs=[src],
        nodes=[Project(key="step", source=src, ports=[named])],
        outputs=[export("step")],
    )
    assert Computation.from_plan(legacy, src, ref("step")) == expected
    assert Computation.model_validate_json(expected.model_dump_json()) == expected


def test_fixed_slice_is_one_logical_role_and_needs_no_extra_read(pair, db):
    tx, _, contract, resolve = pair
    plan = Plan(
        outputs=[slices.VALUE, Output(key="again", path=("s",)), slices.SUM],
        predicate=slices.FILTER,
    )
    fixed = compose_slice(resolve(plan), contract_revision=contract, max_members=4)
    before = db.statements
    result = slices.run(tx, fixed, plan)
    assert db.statements - before == 2
    assert result.read.members == [
        {"value": s, "again": s, "total": "2.010" if s == "C" else "1.010"}
        for s in "BBC"
    ]
    source = result.bound.source
    slot = InputRef(role=source.role, ordinal=source.ordinal)
    view = Computation.from_plan(result.bound.plan, slot, ref("project"))
    assert view.inputs == (InputRef(role="input", ordinal=2),)
    assert view.nodes[0].ports[0] == Projection(
        key="out",
        outputs=[
            field("value", ("s",)),
            field("again", ("s",)),
            field("total", Call(op="add", args=[("a",), ("b",)])),
        ],
        predicate=Call(op="ge", args=[("n",), Constant(literal="2")]),
    )
    assert db.statements - before == 2


@pytest.mark.parametrize(
    "op,value",
    [
        ("eq", False),
        ("lt", 0),
        ("gt", ""),
        ("le", 1),
        ("null", None),
        ("missing", None),
    ],
)
def test_predicate_keeps_argument_and_arity(op, value):
    plan = Plan(
        outputs=[Output(key="x", path=("a",))],
        predicate=Predicate(op=op, path=("q",), value=value),
    )
    predicate = Projection.from_plan("out", plan).predicate
    args = (("q",),) if value is None else (("q",), Constant(literal=value))
    assert predicate == Call(op=op, args=args)


def test_value_sources_and_names_are_scoped():
    first, second = InputRef(role="same"), InputRef(role="same", ordinal=1)
    threshold = Parameter(key="t", spec={"value": {"type": "text"}})
    scalar = Values(key="v", ports=[field("t", ParameterRef(parameter="t"))])
    left = Project(
        key="left",
        source=first,
        ports=[
            Projection(key="a", outputs=[field("label", ("x",))]),
            Projection(key="b", outputs=[field("label", ("y",))]),
        ],
    )
    right = project("right", second, field("label", ("x",)), port="a")
    target = project(
        "last",
        ref("left", "b"),
        field("label", ("label", "child")),
        field("constant", Constant(literal=None)),
        field(
            "value",
            Call(
                op="if",
                args=[
                    Call(op="missing", args=[("label",)]),
                    ref("v", "t"),
                    Convert(operand=("label",), to={"type": "text"}),
                ],
            ),
        ),
    )
    result = Computation(
        inputs=[first, second],
        parameters=[threshold],
        nodes=[target, right, scalar, left],
        outputs=[export("last"), export("right", "a"), export("left", "b")],
    )
    assert result.nodes[0].source == result.outputs[2].source
    assert result.nodes[0].ports[0].outputs[2].expr.args[1] == ref("v", "t")
    assert result.outputs[1].source != ref("left", "a")
    assert Computation.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize("boolean,number", [(True, 1), (False, 0)])
def test_boolean_and_number_are_different_in_the_normalized_condition(boolean, number):
    def normalized(value):
        plan = Plan(
            outputs=[Output(key="x", path=("x",))],
            predicate=Predicate(path=("flag",), value=value),
        )
        return Computation.from_plan(plan, InputRef(role="r"), ref("query"))

    assert normalized(boolean) != normalized(number)


def test_same_scalar_port_can_control_and_supply_a_value():
    gate = ref("gate")
    source = Values(key="gate", ports=[field("out", Constant(literal=True))])
    test = Call(
        op="and",
        args=[
            gate,
            Call(
                op="not",
                args=[
                    Call(
                        op="or",
                        args=[
                            Call(op="missing", args=[("x",)]),
                            Call(op="null", args=[("x",)]),
                        ],
                    )
                ],
            ),
        ],
    )
    branch = Projection(key="out", outputs=[field("observed", gate)], predicate=test)
    project_node = Project(key="read", source=InputRef(role="r"), ports=[branch])
    result = Computation(
        inputs=[InputRef(role="r")],
        nodes=[project_node, source],
        outputs=[export("read")],
    )
    port = result.nodes[0].ports[0]
    assert port.predicate.args[0] == port.outputs[0].expr == gate


def test_no_synthetic_input_for_constants():
    result = Computation(
        nodes=[Values(key="s", ports=[field("out", Constant(literal=""))])],
        outputs=[export("s")],
    )
    assert not result.inputs
    with pytest.raises(ValidationError, match="invalid_arity"):
        Call(op="add", args=[("x",)])
    with pytest.raises(ValidationError):
        Call(op="sql", args=[])
    with pytest.raises(ValidationError):
        Constant(literal=0.1)


SRC = InputRef(role="r")
X = field("x", ("x",))
BASE = project("base", SRC, X)
PORT = BASE.ports[0]
OUT = export("base")


def error(
    code, location, *, nodes=(BASE,), inputs=(SRC,), outputs=(OUT,), parameters=()
):
    with pytest.raises(LogicError) as exc:
        Computation(inputs=inputs, nodes=nodes, outputs=outputs, parameters=parameters)
    assert (exc.value.code, exc.value.location) == (code, location)


def test_duplicate_scopes_point_to_second_declaration():
    error("duplicate_input", ("inputs", 1), inputs=[SRC, SRC])
    param = Parameter(key="p", spec={"value": {"type": "text"}})
    error("duplicate_parameter", ("parameters", 1, "key"), parameters=[param, param])
    error("duplicate_node", ("nodes", 1, "key"), nodes=[BASE, BASE])
    error(
        "duplicate_port",
        ("nodes", 0, "ports", 1, "key"),
        nodes=[Project(key="base", source=SRC, ports=[PORT, PORT])],
    )
    error("duplicate_output", ("outputs", 1, "key"), outputs=[OUT, OUT])
    error(
        "duplicate_field",
        ("nodes", 0, "ports", 0, "outputs", 1, "key"),
        nodes=[project("base", SRC, X, X)],
    )


def test_dangling_reference_even_in_unselected_branch():
    error("unknown_node", ("outputs", 0, "source", "node"), outputs=[export("bad")])
    error(
        "unknown_port",
        ("outputs", 0, "source", "port"),
        outputs=[export("base", "bad")],
    )
    error(
        "unknown_input", ("nodes", 0, "source"), inputs=[InputRef(role="r", ordinal=1)]
    )
    error(
        "unknown_port",
        ("nodes", 1, "source", "port"),
        nodes=[BASE, project("next", ref("base", "missing"), X)],
    )
    error(
        "unknown_local_field",
        ("nodes", 1, "ports", 0, "outputs", 0, "expr", 0),
        nodes=[BASE, project("next", ref("base"), field("y", ("other",)))],
    )
    test = Call(op="eq", args=[("x",), ParameterRef(parameter="p")])
    node = Project(
        key="extra",
        source=SRC,
        ports=[Projection(key="out", outputs=[X], predicate=test)],
    )
    error(
        "unknown_parameter",
        ("nodes", 1, "ports", 0, "predicate", "args", 1, "parameter"),
        nodes=[BASE, node],
    )
    bad = Convert(operand=ref("base", "bad"), to={"type": "text"})
    error(
        "unknown_port",
        ("nodes", 1, "ports", 0, "expr", "operand", "port"),
        nodes=[BASE, Values(key="v", ports=[field("out", bad)])],
    )


def test_no_implicit_member_or_scalar_conversion():
    value = Values(key="v", ports=[field("out", Constant(literal=True))])
    error(
        "members_required",
        ("nodes", 0, "source"),
        nodes=[project("base", ref("v"), X), value],
    )
    error(
        "scalar_required",
        ("nodes", 1, "ports", 0, "expr"),
        nodes=[BASE, Values(key="v", ports=[field("out", ref("base"))])],
    )
    error(
        "field_without_member",
        ("nodes", 1, "ports", 0, "expr"),
        nodes=[BASE, Values(key="v", ports=[X])],
    )


def test_cycle_points_to_reference_instead_of_a_dependent_output():
    error("cycle", ("nodes", 0, "source"), nodes=[project("base", ref("base"), X)])
    error(
        "cycle",
        ("nodes", 2, "source"),
        nodes=[BASE, project("a", ref("b"), X), project("b", ref("a"), X)],
    )
    left = Values(key="a", ports=[field("out", ref("b"))])
    right = Values(
        key="b",
        ports=[field("out", Call(op="add", args=[Constant(literal=1), ref("a")]))],
    )
    error(
        "cycle", ("nodes", 2, "ports", 0, "expr", "args", 1), nodes=[BASE, left, right]
    )


def test_dependency_returns_to_another_port_without_closing_a_cycle():
    # A.first → B.out → A.last 是有限链，不能按节点名合并成环。
    first = field("first", Constant(literal=1))
    last = field("last", ref("B"))
    a = Values(key="A", ports=[first, last])
    b = Values(key="B", ports=[field("out", ref("A", "first"))])
    result = Computation(nodes=[a, b], outputs=[export("A", "last")])
    assert result.outputs[0].source == ref("A", "last")
    loop = Values(key="B", ports=[field("out", ref("A", "last"))])
    error(
        "cycle",
        ("nodes", 1, "ports", 0, "expr"),
        nodes=[a, loop],
        outputs=[export("A", "first")],
    )
