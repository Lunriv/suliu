"""类型化值表达式。先核各分支的合法性，运行时贡献按实际取值区分。"""

from collections import Counter
from dataclasses import dataclass, field
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from operator import eq, ge, gt, le, lt
from unicodedata import normalize

from ..model.descriptor import (
    Array,
    DataDescriptor,
    DecimalType,
    Enumeration,
    FieldSpec,
    Integer,
    Numeric,
    Path,
    Record,
    Scalar,
    Value,
)
from ..model.validation import MISSING, scalar_value
from .logic import Constant, Convert, Expression, Mask, ParameterRef
from .plan import MAX_ADDITION_PRECISION, CalculationError, _sum
from .refs import LogicError, PortRef
from .relation_types import field as lookup
from .relation_types import raw

BOOL = Scalar(type="boolean")
TEXT = Scalar(type="text")
COMPARISONS = {"eq": eq, "le": le, "lt": lt, "ge": ge, "gt": gt}


@dataclass(frozen=True)
class Typed:
    expression: Expression
    spec: FieldSpec
    args: tuple["Typed", ...] = ()


@dataclass
class Trace:
    values: list[Path | PortRef] = field(default_factory=list)
    controls: list[Path | PortRef] = field(default_factory=list)
    events: Counter = field(default_factory=Counter)


def _nullable(value, specs):
    return FieldSpec(
        value=value,
        required=all(a.required for a in specs),
        nullable=any(a.nullable for a in specs),
    )


def _check_literal(value: Value, data, at):
    try:
        scalar_value(value, data)
    except (TypeError, ValueError, InvalidOperation) as exc:
        raise LogicError("invalid_literal", at) from exc


def _literal(expr: Constant, expected, at):
    data = expr.literal
    if expected:
        _check_literal(expected, data, at)
        kind = expected
    elif type(data) is bool:
        kind = BOOL
    elif type(data) is int:
        kind = Integer(type="integer", minimum=data, maximum=data)
    elif data is None:
        # 缺少上下文的空常量无法独立声明值域。
        raise LogicError("untyped_null", at)
    else:
        kind = TEXT
    return Typed(expr, FieldSpec(value=kind, nullable=data is None))


def _convert_spec(expr, spec, at):
    src, target = spec.value, expr.to
    if isinstance(src, (Record, Array)) or isinstance(target, (Record, Array)):
        raise LogicError("scalar_required", at)
    if isinstance(src, Numeric):
        if not isinstance(target, Numeric) or (src.unit, src.dimension) != (
            target.unit,
            target.dimension,
        ):
            raise LogicError("conversion_rule_required", at)
        if (
            isinstance(target, DecimalType)
            and target.additive
            and not getattr(src, "additive", False)
        ):
            raise LogicError("additivity_unproven", at)
    elif src.type != "text" and src.type != target.type:
        raise LogicError("conversion_rule_required", at)
    if isinstance(src, Enumeration) and src.vocabulary != target.vocabulary:
        raise LogicError("vocabulary_mismatch", at)
    if isinstance(target, DecimalType) and target.precision > MAX_ADDITION_PRECISION:
        raise LogicError("unsupported_precision", at)
    sub = expr.replacement
    if sub is not None:
        _check_literal(target, sub.literal, (*at, "replacement"))
    return FieldSpec(
        value=target,
        required=spec.required and expr.on_error != "missing",
        nullable=spec.nullable
        or expr.on_error == "null"
        or (sub is not None and sub.literal is None),
    )


def _check_pair(a, b, op, at):
    if isinstance(a, (Record, Array)) or a.type != b.type:
        raise LogicError("incompatible_operands", at)
    if isinstance(a, Numeric) and (a.dimension, a.unit) != (b.dimension, b.unit):
        raise LogicError("incompatible_measure", at)
    if isinstance(a, Enumeration) and a.vocabulary != b.vocabulary:
        raise LogicError("vocabulary_mismatch", at)
    if (
        op in COMPARISONS
        and op != "eq"
        and a.type not in ("decimal", "integer", "date", "instant")
    ):
        raise LogicError("unsupported_range", at)


def typed(
    expr: Expression,
    model: DataDescriptor | None,
    params: dict[str, FieldSpec],
    scalars: dict[PortRef, FieldSpec],
    at=(),
    expected=None,
) -> Typed:
    """常量以运算的另一侧为上下文；禁止依据一批值缩小输入声明。"""
    if isinstance(expr, tuple):
        return Typed(expr, lookup(model, expr))
    if isinstance(expr, Constant):
        return _literal(expr, expected, at)
    if isinstance(expr, ParameterRef):
        return Typed(expr, params[expr.parameter])
    if isinstance(expr, PortRef):
        return Typed(expr, scalars[expr])
    if isinstance(expr, Mask):
        spec = lookup(model, expr.path, scalar=True)
        if expr.method == "redact":
            if spec.value.type != "text":
                raise LogicError("text_required", at)
            value = TEXT
        else:
            src = spec.value
            if not isinstance(src, DecimalType) or expr.scale >= src.scale:
                raise LogicError("lower_precision_required", at)
            precision = src.precision - src.scale + 1 + expr.scale
            if precision > MAX_ADDITION_PRECISION:
                raise LogicError("unsupported_precision", at)
            value = src.model_copy(
                update={"scale": expr.scale, "precision": precision, "additive": None}
            )
        return Typed(expr, _nullable(value, [spec]))

    if isinstance(expr, Convert):
        child = typed(
            expr.operand,
            model,
            params,
            scalars,
            (*at, "operand"),
            expr.to
            if isinstance(expr.operand, Constant) and expr.operand.literal is None
            else None,
        )
        return Typed(expr, _convert_spec(expr, child.spec, at), (child,))

    def arg(i, hint=None):
        return typed(expr.args[i], model, params, scalars, (*at, "args", i), hint)

    op = expr.op
    if op in ("not", "and", "or", "if"):
        test = arg(0, BOOL)
        if test.spec.value != BOOL:
            raise LogicError("boolean_required", at)
        if op == "not":
            return Typed(expr, _nullable(BOOL, [test.spec]), (test,))
        if op != "if":
            other = arg(1, BOOL)
            if other.spec.value != BOOL:
                raise LogicError("boolean_required", at)
            return Typed(expr, _nullable(BOOL, [test.spec, other.spec]), (test, other))
    if op in ("missing", "null", "trim", "normalize"):
        child = arg(0)
        if op in ("missing", "null"):
            return Typed(expr, FieldSpec(value=BOOL), (child,))
        if child.spec.value != TEXT:
            raise LogicError("text_required", at)
        return Typed(expr, _nullable(TEXT, [child.spec]), (child,))

    i = 1 if op == "if" else 0
    if isinstance(expr.args[i], Constant) and not isinstance(
        expr.args[i + 1], Constant
    ):
        right = arg(i + 1)
        left = arg(i, right.spec.value)
    else:
        left = arg(i, expected)
        right = arg(
            i + 1,
            left.spec.value if not isinstance(expr.args[i], Constant) else expected,
        )
    a, b = left.spec, right.spec
    if op == "add":
        try:
            out = _sum(a, b)
        except CalculationError as exc:
            raise LogicError(str(exc), at) from None
    elif op in COMPARISONS:
        _check_pair(a.value, b.value, op, at)
        out = _nullable(BOOL, [a, b])
    else:
        _check_pair(a.value, b.value, op, at)
        if a.value != b.value:
            raise LogicError("branch_conversion_required", at)
        if op == "if":
            return Typed(
                expr, _nullable(a.value, [test.spec, a, b]), (test, left, right)
            )
        out = FieldSpec(
            value=a.value,
            required=(a.required or b.required)
            if op == "fill_missing"
            else a.required and (not a.nullable or b.required),
            nullable=(a.nullable and b.nullable)
            if op == "fill_null"
            else a.nullable or (not a.required and b.nullable),
        )
    return Typed(expr, out, (left, right))


def _encode(spec, value):
    if value is None or value is MISSING:
        return value
    if isinstance(spec, DecimalType):
        return format(Decimal(value), "f")
    if isinstance(spec, Integer):
        return str(value)
    return value


def _convert(expr, value, trace):
    target = expr.to
    try:
        if target == BOOL and isinstance(value, str):
            value = {"true": True, "false": False}[value]
        scalar_value(target, value)
        trace.events["converted"] += 1
        return _encode(target, value)
    except (KeyError, TypeError, ValueError, InvalidOperation):
        trace.events["invalid"] += 1
        if expr.on_error == "fail":
            raise LogicError("conversion_failed", ()) from None
        if expr.on_error == "missing":
            return MISSING
        if expr.on_error == "null":
            return None
        trace.events["substituted"] += 1
        return _encode(target, expr.replacement.literal)


def evaluate(
    expr: Typed, row: dict, params: dict, scalars: dict, trace: Trace, *, control=False
):
    item = expr.expression
    taken = trace.controls if control else trace.values
    if isinstance(item, tuple):
        taken.append(item)
        return raw(row, item)
    if isinstance(item, PortRef):
        taken.append(item)
        return scalars[item]
    if isinstance(item, ParameterRef):
        return _encode(expr.spec.value, params[item.parameter])
    if isinstance(item, Constant):
        return _encode(expr.spec.value, item.literal)
    if isinstance(item, Mask):
        taken.append(item.path)
        value = raw(row, item.path)
        if value is MISSING or value is None:
            return value
        trace.events["masked"] += 1
        if item.method == "redact":
            return "***"
        with localcontext() as ctx:
            ctx.prec = MAX_ADDITION_PRECISION
            rounded = Decimal(value).quantize(
                Decimal(1).scaleb(-item.scale), rounding=ROUND_HALF_EVEN
            )
            return format(rounded, "f")

    def visit(i, condition=control):
        return evaluate(expr.args[i], row, params, scalars, trace, control=condition)

    if isinstance(item, Convert):
        value = visit(0)
        if value is MISSING or value is None:
            trace.events["missing" if value is MISSING else "null"] += 1
            return value
        return _convert(item, value, trace)

    op = item.op
    first = visit(0, control or op in ("if", "missing", "null"))
    if op == "missing":
        return first is MISSING
    if op == "null":
        return first is None
    if op in ("fill_missing", "fill_null"):
        if first is (MISSING if op == "fill_missing" else None):
            trace.events["filled"] += 1
            return visit(1)
        return first
    if op in ("and", "or"):
        decisive = op == "or"
        if first is decisive:
            return first
        second = visit(1)
        if second is decisive:
            return second
        return first if first is MISSING or first is None else second
    if first is MISSING or first is None:
        return first
    if op == "if":
        return visit(1 if first else 2)
    if op == "not":
        return not first
    if op == "trim":
        return first.strip()
    if op == "normalize":
        return normalize("NFC", first)
    other = visit(1)
    if other is MISSING or other is None:
        return other
    a = scalar_value(expr.args[0].spec.value, first)
    b = scalar_value(expr.args[1].spec.value, other)
    if op == "add":
        with localcontext() as ctx:
            ctx.prec = expr.spec.value.precision
            return format(a + b, f".{expr.spec.value.scale}f")
    return COMPARISONS[op](a, b)
