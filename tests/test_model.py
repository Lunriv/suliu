from decimal import Decimal

import pytest
from pydantic import ValidationError

from suliu.model.comparison import Operation, compare_contract
from suliu.model.descriptor import DataDescriptor, FieldSpec
from suliu.model.validation import MISSING, Issue, scalar_value, validate_shape


def field(kind, **options):
    return {"value": {"type": kind, **options}}


def describe(fields, **options):
    return DataDescriptor(fields=fields, grain="entry", ordered=False, **options)


def test_optional_parent_empty_values_and_unknown_paths():
    desc = describe(
        {
            "p": field("object", fields={"s": field("text") | {"nullable": True}})
            | {"required": False}
        }
    )
    rows = [
        {},
        {"p": {}},
        {"p": {"s": None}},
        {"p": {"s": ""}},
        {"p": None},
        {"p": {"s": "x", "u": 1}},
    ]
    result = validate_shape(desc, rows)
    assert result.valid == [0, 2, 3]
    assert result.conflicts == [
        Issue(1, ("p", "s"), "required"),
        Issue(4, ("p",), "null"),
    ]
    assert result.unknown == [Issue(5, ("p", "u"), "unknown_field")]
    text = desc.field(("p", "s")).value
    assert (
        len(
            {
                scalar_value(text, x)
                for x in [MISSING, None, "", "a", "A", "a ", "é", "é"]
            }
        )
        == 8
    )


def test_array_items_and_scoped_keys_preserve_multiplicity():
    desc = describe(
        {
            "x": field("text"),
            "a": field(
                "array", items={"type": "object", "fields": {"x": field("boolean")}}
            ),
        }
    )
    row = {"x": "a", "a": [{"x": True}, {"x": True}, {"x": False}]}
    result = validate_shape(desc, [row, row, {"x": "a", "a": [{}, {"x": 1}, None]}])
    assert desc.field(("x",)).value.type == "text"
    assert desc.field(("a", "x")).value.type == "boolean"
    assert result.valid == [0, 1]
    assert result.conflicts == [
        Issue(2, ("a", 0, "x"), "required"),
        Issue(2, ("a", 1, "x"), "boolean"),
        Issue(2, ("a", 2), "null"),
    ]
    assert row["a"] == [{"x": True}, {"x": True}, {"x": False}]
    assert not desc.ordered and not desc.key and desc.coverage == "unknown"


def test_exact_combined_key():
    desc = describe(
        {
            "p": field("object", fields={"n": field("decimal", precision=4, scale=2)}),
            "t": field("instant", precision=3),
        },
        key=(("p", "n"), ("t",)),
    )
    result = validate_shape(
        desc,
        [
            {"p": {"n": "1.2"}, "t": "2026-01-01T00:00:00Z"},
            {"p": {"n": "1.20"}, "t": "2026-01-01T08:00:00+08:00"},
            {"p": {"n": Decimal("1.21")}, "t": "2026-01-01T00:00:00Z"},
        ],
    )
    assert result.valid == [2]
    assert result.conflicts == [
        Issue(i, path, "duplicate_key") for i in [0, 1] for path in desc.key
    ]


@pytest.mark.parametrize(
    "value,good,bad",
    [
        (
            field("integer", minimum="-5", maximum="9007199254740993"),
            ["9007199254740993", -5],
            [True, -6, 9007199254740994, 1.0],
        ),
        (
            field("decimal", precision=4, scale=2),
            ["-99.99", "0.00", "1.0"],
            [1.1, True, "100", "0.001", "NaN"],
        ),
        (field("date"), ["2024-02-29"], ["2025-02-29", "2024-02-29T00:00:00Z"]),
        (
            field("instant", precision=2),
            ["2024-01-01T00:00:00.12Z"],
            [
                "2024-01-01T00:00:00",
                "2024-01-01T00:00:00.123Z",
                "2024-01-01T00:00:00+00:60",
            ],
        ),
        (field("enum", vocabulary="v1", values=["A", "B"]), ["A"], ["a", "C"]),
    ],
)
def test_scalar_domains(value, good, bad):
    desc = describe({"v": value})
    result = validate_shape(desc, [{"v": x} for x in good + bad])
    assert result.valid == list(range(len(good)))
    assert [x.member for x in result.conflicts] == list(
        range(len(good), len(good + bad))
    )
    assert (
        DataDescriptor.model_validate_json(desc.model_dump_json(by_alias=True)) == desc
    )


@pytest.mark.parametrize(
    "value",
    [
        field("integer", minimum=2, maximum=1),
        field("decimal", precision=1, scale=2),
        field("instant", precision=7),
        field("vector"),
        field("enum", vocabulary="v", values=["a", "a"]),
    ],
)
def test_invalid_or_unavailable_type(value):
    with pytest.raises(ValidationError):
        FieldSpec.model_validate(value)


@pytest.mark.parametrize(
    "value",
    [
        field("text") | {"required": False},
        field("text") | {"nullable": True},
        field("array", items={"type": "text"}),
    ],
)
def test_invalid_declared_key(value):
    with pytest.raises(ValidationError):
        describe({"x": value}, key=(("x",),))


def test_directional_compatibility_and_limits():
    a = describe(
        {
            "n": field("integer", minimum=0, maximum=10, unit="u")
            | {"required": False},
            "s": field("text"),
        }
    )
    b = describe(
        {
            "n": field("integer", minimum=0, maximum=8, unit="u"),
            "s": field("text") | {"meaning": "tag"},
        }
    )
    op = Operation(action="range", path=("n",))
    assert compare_contract(b, a, (op,)) == []
    assert [d.reason for d in compare_contract(a, b, (op,))] == [
        "required",
        "integer_range",
    ]
    assert [
        (d.reason, d.status) for d in compare_contract(a, b, (Operation(path=("s",)),))
    ] == [("meaning", "unknown")]
    assert (
        compare_contract(a, a, (Operation(action="range", path=("s",)),))[0].reason
        == "unsupported_range"
    )


def test_display_names_do_not_change_paths_or_compatibility():
    left = describe({"f": field("text") | {"label": "old"}})
    right = describe({"f": field("text") | {"label": "new"}})
    assert compare_contract(left, right, (Operation(),)) == []
    assert validate_shape(right, [{"f": ""}]).valid == [0]
    with pytest.raises(KeyError):
        right.field(("new",))


def test_directional_nested_array_and_enum_changes():
    def shape(values, nullable):
        item = {
            "type": "object",
            "fields": {"code": field("enum", vocabulary="v", values=values)},
        }
        return describe({"items": field("array", items=item, item_nullable=nullable)})

    a = shape(["a", "b"], True)
    b = shape(["a"], False)
    assert compare_contract(b, a, (Operation(),)) == []
    assert [(d.path, d.reason) for d in compare_contract(a, b, (Operation(),))] == [
        (("items",), "item_nullable"),
        (("items", "[]", "code"), "enum"),
    ]
