"""不连接数据库，不启动 HTTP，仅使用模型描述和符号路径。"""

from dataclasses import replace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from suliu.computation.plan import (
    CalculationError,
    Input,
    Output,
    Plan,
    bind_inputs,
)
from suliu.model.descriptor import DataDescriptor

TEXT = {"value": {"type": "text"}}
DEC = {
    "type": "decimal",
    "precision": 6,
    "scale": 2,
    "dimension": "d",
    "unit": "u",
    "additive": True,
}


def source(**changes):
    descriptor = DataDescriptor.model_validate(
        {
            "grain": "item",
            "ordered": True,
            "key": [["obj", "id"], ["part"]],
            "fields": {
                "part": TEXT,
                "obj": {
                    "value": {"type": "object", "fields": {"id": TEXT, "other": TEXT}}
                },
                "p": {
                    "required": False,
                    "nullable": True,
                    "value": {"type": "object", "fields": {"x": TEXT}},
                },
                "arr": {"value": {"type": "array", "items": {"type": "text"}}},
                "a": {"value": DEC, "label": "old", "meaning": "first"},
                "b": {"value": DEC | {"precision": 7, "scale": 4}, "nullable": True},
                **changes,
            },
        }
    )
    return Input("left", 0, uuid4(), uuid4(), descriptor)


def test_roles_keys_and_projection():
    src = source()
    plan = Plan(
        outputs=[
            Output(key="renamed", path=("obj",)),
            Output(key="part2", path=("part",)),
            Output(key="copy", path=("part",)),
            Output(key="x", path=("p", "x")),
        ]
    )
    left, right, following = bind_inputs(
        plan, (src, replace(src, role="right"), replace(src, ordinal=1))
    )
    assert (
        len({(b.source.role, b.source.ordinal) for b in (left, right, following)}) == 3
    )
    assert left.descriptor.key == (("renamed", "id"), ("part2",))
    assert left.descriptor.ordered and left.descriptor.grain == "item"
    assert left.origins["copy"] == left.origins["part2"] == (("part",),)
    assert left.origins["renamed"] == (("obj", "id"), ("obj", "other"))
    assert left.descriptor.fields["x"].required is False
    assert left.properties["key"] == "preserved"
    (projected,) = bind_inputs(Plan(outputs=plan.outputs[1:]), (src,))
    assert projected.descriptor.key == () and projected.properties["key"] == "lost"
    assert projected.properties["multiplicity"] == "preserved"
    with pytest.raises(CalculationError, match="invalid_input_role"):
        bind_inputs(plan, (src, src))


def test_semantics_independent_of_display():
    plan = Plan(outputs=[Output(key="z", path=("a",), add=("b",))])
    original, changed = bind_inputs(
        plan,
        (
            source(),
            replace(
                source(
                    a={"value": DEC, "label": "new", "meaning": "first"},
                    extra=TEXT | {"required": False},
                ),
                role="second",
            ),
        ),
    )
    assert (
        original.descriptor == changed.descriptor
        and original.origins == changed.origins
    )
    field = original.descriptor.fields["z"]
    assert field.value.precision == 9 and field.value.scale == 4
    assert field.nullable and field.label is None and field.meaning is None
    assert original.properties["key"] == "lost"


@pytest.mark.parametrize(
    "other,reason",
    [
        ({"unit": "other"}, "incompatible_measure"),
        ({"dimension": "different"}, "incompatible_measure"),
        ({"unit": None}, "incompatible_measure"),
        ({"additive": False}, "additivity_unproven"),
        ({"additive": None}, "additivity_unproven"),
    ],
)
def test_unproven_addition(other, reason):
    with pytest.raises(CalculationError, match=reason):
        bind_inputs(
            Plan(outputs=[Output(key="sum", path=("a",), add=("b",))]),
            (source(b={"value": DEC | other}),),
        )


def test_reject_unsupported_operations():
    out = Output(key="x", path=("obj",))
    with pytest.raises(ValidationError):
        Plan(outputs=[out, out])
    with pytest.raises(ValidationError):
        Plan(outputs=[out], sql="unavailable")
    with pytest.raises(ValidationError):
        Plan(outputs=[out], predicate={"op": "custom", "path": ["part"]})
    for plan, error in [
        (Plan(outputs=[out], distinct=True), "compound_distinct"),
        (Plan(outputs=[Output(key="x", path=("arr", "0"))]), "unsupported_path"),
        (
            Plan(outputs=[out], predicate={"op": "gt", "path": ["part"], "value": "a"}),
            "invalid_predicate",
        ),
        (
            Plan(outputs=[Output(key="x", path=("part",), add=("a",))]),
            "decimal_required",
        ),
    ]:
        with pytest.raises(CalculationError, match=error):
            bind_inputs(plan, (source(),))


def test_discovery_and_execution_share_decimal_limits():
    from suliu.computation.plan import operations

    item = source(
        a={"value": DEC | {"precision": 600, "scale": 0}},
        b={"value": DEC | {"precision": 600, "scale": 600}},
        c={"value": DEC | {"precision": 1000}},
    )
    fields = frozenset({("a",), ("b",), ("c",)})
    assert set(operations(item.descriptor, fields, fields)["add"]) == {("a",), ("b",)}
    for path in ("a", "b"):
        bind_inputs(
            Plan(outputs=[Output(key="same", path=(path,), add=(path,))]), (item,)
        )
    with pytest.raises(CalculationError, match="unsupported_precision"):
        bind_inputs(Plan(outputs=[Output(key="sum", path=("a",), add=("b",))]), (item,))
