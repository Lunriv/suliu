"""P3-AC-36 一个获准的有界分组摘要，两处执行同一条定点加法。"""

from decimal import localcontext

import pytest

from suliu.computation.refs import LogicError
from suliu.computation.relational import summary_add
from suliu.config import Settings
from suliu.database import Database
from suliu.model.descriptor import DecimalType, FieldSpec
from suliu.model.validation import MISSING

from .test_relational import NUMBER
from .test_relational_grouping import TEXT, metric, model, run

LEFT = NUMBER.model_copy(update={"required": False, "nullable": True})
RIGHT = FieldSpec(
    value=DecimalType(
        type="decimal",
        unit="u",
        dimension="amount",
        additive=True,
        precision=32,
        scale=4,
    ),
    required=False,
    nullable=True,
)
OPERANDS = [
    ("9007199254740993.10", "0.0105"),
    (MISSING, None),
    (None, MISSING),
    (None, "0"),
    ("1", None),
    ("-0.00", "-0.0000"),
    ("9999999999999999999999999999.99", "0.0100"),
    ("1", "0.0123"),
    ("1", "0.0123"),
]
EXPECTED = [
    "9007199254740993.1105",
    MISSING,
    MISSING,
    None,
    None,
    "0.0000",
    "10000000000000000000000000000.0000",
    "1.0123",
    "1.0123",
]


def test_summary_decimal_missing_null_repetition_and_strict_limits():
    with localcontext() as ctx:
        ctx.prec = 2
        result, values = summary_add(LEFT, RIGHT, OPERANDS)
    assert values == EXPECTED
    assert result.value.precision == 33 and result.value.scale == 4
    assert result.value.unit == "u" and result.value.dimension == "amount"
    assert result.nullable and not result.required
    with pytest.raises(LogicError, match="input_limit"):
        summary_add(LEFT, RIGHT, OPERANDS, max_rows=8)
    with pytest.raises(LogicError, match="decimal_scale"):
        summary_add(LEFT, RIGHT, [("1.234", "0")])
    with pytest.raises(LogicError, match="null"):
        summary_add(NUMBER, RIGHT, [(None, None)])
    with pytest.raises(LogicError, match="required"):
        summary_add(NUMBER, RIGHT, [(MISSING, "0")])
    incompatible = FieldSpec(value=NUMBER.value.model_copy(update={"unit": "v"}))
    with pytest.raises(LogicError, match="incompatible_measure"):
        summary_add(NUMBER, incompatible, [])
    too_wide = FieldSpec(value=NUMBER.value.model_copy(update={"precision": 1000}))
    with pytest.raises(LogicError, match="unsupported_precision"):
        summary_add(too_wide, too_wide, [])


def test_postgres_and_python_summary_have_identical_exact_operands(postgres):
    db = Database(
        Settings(
            database_url=postgres,
            max_request_bytes=4096,
            max_members=100,
            max_response_bytes=4096,
            statement_timeout_ms=5000,
        )
    )
    summary = run(
        model(g=TEXT, a=LEFT, b=RIGHT),
        [
            {"g": "x", "a": "9007199254740993.10", "b": "0.0105"},
            {"g": "x", "a": "-5.00", "b": "0.0005"},
            {"g": "y", "a": "2.05", "b": "1"},
            {"g": "z", "a": None, "b": "1.5"},
        ],
        metric("sum", "a", "a"),
        metric("sum", "b", "b"),
        groups=("g",),
    )
    operands = [(r["a"], r["b"]) for r in summary.rows]
    a, b = (summary.descriptor.fields[k] for k in ("a", "b"))
    with db.transaction() as tx:
        for left, right, items, expected in [
            (a, b, operands, ["9007199254740988.1110", "3.0500", None]),
            (LEFT, RIGHT, OPERANDS, EXPECTED),
            (LEFT, RIGHT, [], []),
        ]:
            before = db.statements
            python = summary_add(left, right, items)
            assert db.statements == before
            sql = summary_add(left, right, items, tx=tx)
            assert sql == python and sql[1] == expected
            assert db.statements == before + 1
        before = db.statements
        with pytest.raises(LogicError, match="input_limit"):
            summary_add(LEFT, RIGHT, OPERANDS, tx=tx, max_rows=1)
        assert db.statements == before
