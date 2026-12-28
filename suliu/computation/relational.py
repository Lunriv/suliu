"""M04 只对已获准且有界的输入求值。输入角色、物理位置和披露由调用方确定。"""

from collections.abc import Hashable, Mapping, Sequence
from decimal import Context, Decimal, localcontext

from psycopg import sql
from psycopg.types.json import Jsonb

from ..database import Session
from ..model.descriptor import DataDescriptor, FieldSpec, Path, leaf_paths
from ..model.mapping import MappingResolution
from ..model.relations import Allocation
from ..model.validation import MISSING, scalar_value
from .grouping import group_descriptor, group_rows, merge_rows
from .joins import join_descriptor, join_rows
from .plan import CalculationError, _sum
from .refs import LogicError
from .relation_types import (
    Aggregate,
    Bound,
    Budget,
    Column,
    Demand,
    Frame,
    Join,
    JoinField,
    JoinKey,
    Measure,
    Order,
    Origin,
    Relation,
    Result,
    Rows,
    Window,
    WindowFunction,
    field,
)
from .windows import window_descriptor, window_rows

__all__ = [
    "Aggregate",
    "Allocation",
    "Bound",
    "Column",
    "Demand",
    "Frame",
    "Join",
    "JoinField",
    "JoinKey",
    "Measure",
    "Order",
    "Origin",
    "Relation",
    "Result",
    "Window",
    "WindowFunction",
    "bind",
    "evaluate",
    "regroup",
    "requirements",
    "summary_add",
]


def requirements(node: Relation) -> tuple[Demand, ...]:
    """按输入位置保留作用。零投影、计数和纯身份匹配仍须取得相应成员范围。"""
    if isinstance(node, Join):
        return tuple(
            Demand(
                getattr(node, side),
                frozenset(o.path for o in node.outputs if o.side == side),
                frozenset(getattr(c, side) for c in node.on),
            )
            for side in ("left", "right")
        )
    if isinstance(node, Aggregate):
        values = {g.path for g in node.groups}
        controls = values.copy()
        for m in node.measures:
            values.update(p for p in (m.path, m.weight, m.denominator) if p)
            controls.update(c.path for c in (m.where, m.denominator_where) if c)
            controls.update(m.required_groups)
            if m.allocation:
                values.add(m.allocation.weight)
    else:
        values = {o.path for o in node.outputs}
        values.update(f.path for f in node.functions if f.path)
        controls = set(node.partition_by)
        controls.update(o.path for o in (*node.order_by, *node.tie_break))
    return (Demand(node.source, frozenset(values), frozenset(controls)),)


def bind(
    node: Relation,
    inputs: tuple[DataDescriptor, ...],
    *,
    mapping: MappingResolution | None = None,
    components: Mapping[Path, Measure] | None = None,
) -> Bound:
    demands = requirements(node)
    if len(inputs) != len(demands):
        raise LogicError("invalid_input_count", ())
    expanded = []
    for i, (model, demand) in enumerate(zip(inputs, demands)):
        if node.require_complete and model.coverage != "complete":
            raise LogicError("incomplete_input", (i,))
        values = frozenset(
            leaf
            for path in demand.values
            for leaf in leaf_paths(field(model, path).value, path)
        )
        for path in demand.controls:
            field(model, path, scalar=True)
        expanded.append(Demand(demand.source, values, demand.controls))
    if isinstance(node, Join):
        descriptor = join_descriptor(node, *inputs, mapping)
    elif isinstance(node, Aggregate):
        descriptor = group_descriptor(node, inputs[0], components)
    else:
        descriptor = window_descriptor(node, inputs[0])
    return Bound(node, inputs, descriptor, tuple(expanded), mapping)


def evaluate(
    bound: Bound,
    inputs: tuple[Rows, ...],
    *,
    identities: Mapping[tuple[int, int], bool | None] | None = None,
    conversions: Mapping[str, str] | None = None,
    upstream: Result | None = None,
    member_ids: Mapping[str, Mapping[int, Hashable]] | None = None,
    approved_allocations: frozenset[Allocation] = frozenset(),
    max_rows: int = 10000,
    max_work: int = 1000000,
    budget: Budget | None = None,
) -> Result:
    """预算约束真实输入、中间重数和计算量。响应截断应在此函数返回后单独处理。"""
    if len(inputs) != len(bound.inputs):
        raise LogicError("invalid_input_count", ())
    budget = budget or Budget(max_rows, max_work)
    for rows in inputs:
        budget.check_rows(len(rows))
        budget.spend(len(rows))
    if isinstance(bound.node, Join):
        return join_rows(bound, *inputs, identities, conversions, budget)
    if isinstance(bound.node, Aggregate):
        return group_rows(
            bound, inputs[0], upstream, member_ids, approved_allocations, budget
        )
    return window_rows(bound, inputs[0], budget)


def regroup(
    result: Result,
    *,
    groups: tuple[str, ...] = (),
    measures: tuple[str, ...] | None = None,
    permitted_members: frozenset[int] | None = None,
    max_rows: int = 10000,
    max_work: int = 1000000,
) -> Result:
    """仅合并一次已证完整求值的组成量。沿用原资格、计量口径及输入位置。"""
    node = result.bound.node
    if not isinstance(node, Aggregate) or result.descriptor.coverage != "complete":
        raise LogicError("complete_aggregate_required", ())
    columns = {g.key: g for g in node.groups}
    metrics = {m.key: m for m in node.measures}
    names = tuple(metrics) if measures is None else measures
    if (
        not names
        or not set(groups) <= columns.keys()
        or not set(names) <= metrics.keys()
        or len(set(groups)) != len(groups)
        or len(set(names)) != len(names)
        or not {*groups, *names} <= result.descriptor.fields.keys()
    ):
        raise LogicError("incompatible_regroup", ())
    target = node.model_copy(
        update={
            "groups": tuple(columns[k] for k in groups),
            "measures": tuple(metrics[k] for k in names),
        }
    )
    return merge_rows(
        bind(target, result.bound.inputs),
        result,
        permitted_members,
        Budget(max_rows, max_work),
    )


def summary_add(
    left: FieldSpec,
    right: FieldSpec,
    rows: Sequence[tuple[object, object]],
    *,
    tx: Session | None = None,
    max_rows: int = 10000,
) -> tuple[FieldSpec, list[object]]:
    """两处执行同一条已授权的定点摘要表达式，仅将两个操作数送入执行位置。"""
    if len(rows) > max_rows:
        raise LogicError("input_limit", ())
    try:
        result = _sum(left, right)
    except CalculationError as exc:
        raise LogicError(str(exc), ()) from None
    spec = result.value
    payload = []
    for i, pair in enumerate(rows):
        row = {}
        for side, model, operand in zip(("a", "b"), (left, right), pair, strict=True):
            if operand is MISSING:
                if model.required:
                    raise LogicError("required", (i, side))
                continue
            if operand is None and not model.nullable:
                raise LogicError("null", (i, side))
            try:
                number = scalar_value(model.value, operand)
            except (TypeError, ValueError) as exc:
                raise LogicError(str(exc), (i, side)) from None
            row[side] = None if number is None else format(number, "f")
        payload.append(row)
    if tx is not None:
        query = sql.SQL("""
            SELECT item ?& ARRAY['a', 'b'],
                   (((item->>'a')::numeric + (item->>'b')::numeric)::numeric({},{}))::text
            FROM jsonb_array_elements(%s) WITH ORDINALITY AS items(item, position)
            ORDER BY position
        """).format(spec.precision, spec.scale)
        values = [
            v if present else MISSING
            for present, v in tx.execute(query, (Jsonb(payload),))
        ]
    else:
        values = []
        with localcontext(Context(prec=spec.precision)):
            for row in payload:
                if len(row) < 2:
                    values.append(MISSING)
                elif None in row.values():
                    values.append(None)
                else:
                    number = Decimal(row["a"]) + Decimal(row["b"])
                    values.append(format(number or 0, f".{spec.scale}f"))
    return result, values
