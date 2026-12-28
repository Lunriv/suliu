"""有界逐项变换。输出键是局部名字，出现位置只在本次输入中解释。"""

from collections import Counter
from dataclasses import dataclass

from ..model.descriptor import Array, DataDescriptor, FieldSpec, Integer
from ..model.validation import MISSING, scalar_value
from .expressions import BOOL, Trace, Typed, evaluate, typed
from .logic import Assignment, Call, Constant, Projection
from .plan import supports_distinct
from .refs import LogicError, PortRef
from .relation_types import Budget, Column, field, project, projected_key, raw


@dataclass(frozen=True)
class Transform:
    port: Projection | Assignment
    descriptor: DataDescriptor
    columns: dict[str, Typed]
    condition: Typed | None = None
    observe: Typed | None = None


def _expanded(model, u):
    spec = field(model, u.path).value
    if not isinstance(spec, Array):
        raise LogicError("array_required", u.path)
    keys = set(model.fields)
    if u.key in keys or u.position in keys or u.key == u.position:
        raise LogicError("ambiguous_expansion", u.path)
    fields = model.fields.copy()
    fields[u.key] = FieldSpec(
        value=spec.items, required=not u.keep_empty, nullable=spec.item_nullable
    )
    if u.position:
        fields[u.position] = FieldSpec(
            value=Integer(type="integer", minimum=0, maximum=2**63 - 1),
            required=not u.keep_empty,
        )
    return DataDescriptor(
        fields=fields,
        grain="array_occurrence",
        ordered=model.ordered,
        coverage=model.coverage,
    )


def bind(port, model, parameters, scalars):
    if isinstance(port, Assignment):
        column = typed(port.expr, None, parameters, scalars)
        descriptor = DataDescriptor(
            fields={port.key: column.spec},
            grain="scalar",
            ordered=False,
            coverage="complete",
        )
        return Transform(port, descriptor, {port.key: column})
    if port.require_complete and model.coverage != "complete":
        raise LogicError("incomplete_input", ())
    if port.unnest:
        model = _expanded(model, port.unnest)
    test = None
    if port.predicate is not None:
        test = typed(port.predicate, model, parameters, scalars, ("predicate",), BOOL)
        if test.spec.value != BOOL:
            raise LogicError("boolean_required", ("predicate",))
    columns = {
        c.key: typed(c.expr, model, parameters, scalars, ("outputs", i))
        for i, c in enumerate(port.outputs)
    }
    fields = {k: v.spec for k, v in columns.items()}
    key = projected_key(
        model,
        [
            Column(key=c.key, path=c.expr)
            for c in port.outputs
            if isinstance(c.expr, tuple)
        ],
    )
    grain = model.grain
    if port.distinct:
        for name, f in fields.items():
            if not supports_distinct(f.value):
                raise LogicError("compound_distinct", (name,))
        names = port.distinct_by or tuple(columns)
        if not key or not all(p[0] in names for p in key):
            grain = "distinct_tuple"
            key = (
                tuple((k,) for k in names)
                if all(fields[k].required and not fields[k].nullable for k in names)
                else ()
            )
    desc = DataDescriptor(
        fields=fields,
        grain=grain,
        ordered=model.ordered,
        coverage=model.coverage,
        key=key,
    )
    observe = None
    if p := port.observe:
        args = (p.path,) if p.value is None else (p.path, Constant(literal=p.value))
        observe = typed(Call(op=p.op, args=args), desc, {}, {}, ("observe",))
    return Transform(port, desc, columns, test, observe)


def _candidates(rows, u, counts):
    for i, member in enumerate(rows):
        if not u:
            yield i, None, member
            continue
        children = raw(member, u.path)
        if not children or children is MISSING:
            counts[
                "absent"
                if children is MISSING
                else "nullArray"
                if children is None
                else "emptyArray"
            ] += 1
            if u.keep_empty:
                yield i, None, member
            continue
        for index, child in enumerate(children):
            counts["elements"] += 1
            if child is None:
                counts["nullElements"] += 1
            expanded = {**member, u.key: child}
            if u.position:
                expanded[u.position] = str(index)
            yield i, index, expanded


def _counts(counts, total):
    return {
        "total": total,
        "passed": counts["passed"],
        "failed": counts["failed"],
        "unknown": counts["unknown"],
        "unchecked": total - sum(counts.values()),
    }


def _outcome(value):
    return "passed" if value is True else "failed" if value is False else "unknown"


def _ref(p):
    return p.model_dump(mode="json") if isinstance(p, PortRef) else p


def _column_offsets(columns, patterns, origins):
    if not patterns:
        return {}
    info = {"names": tuple(columns), "patterns": tuple(patterns)}
    if len(patterns) > 1:
        # 只保留已入选成员的差异坐标。展开时父行号需和子位置共同定位。
        variants = [[] for _ in range(len(patterns) - 1)]
        for group in origins:
            for item in group:
                if variant := item.pop("columnPattern", 0):
                    row = item["row"]
                    variants[variant - 1].append(
                        (row, item["index"]) if "index" in item else row
                    )
        info["variants"] = variants
    return {"columnOffsets": info}


def apply(
    op: Transform, rows, parameters, scalars, budget: Budget, *, split_columns=False
):
    """条件先于变换。保留通过、未判、排除、替代发生的阶段和实际对应。"""
    port = op.port
    if isinstance(port, Assignment):
        trace = Trace()
        budget.spend()
        result = {}
        project(
            result,
            port.key,
            evaluate(op.columns[port.key], {}, parameters, scalars, trace),
        )
        budget.emit(result)
        return (
            op.descriptor,
            [result],
            {
                "values": [_ref(p) for p in trace.values],
                "controls": [_ref(p) for p in trace.controls],
                "changes": {"form": "replace_value", "appendOnly": False},
                "events": dict(trace.events),
            },
        )

    events = Counter()
    selected = Counter()
    post = Counter()
    members, origins, excluded = [], [], []
    excluded_controls = {}
    patterns = {}
    groups = {}
    candidates = 0
    phase = ("condition",)
    for i, index, member in _candidates(rows, port.unnest, events):
        candidates += 1
        budget.spend()
        trace = Trace(events=events)
        try:
            phase = ("predicate",)
            condition = (
                True
                if not op.condition
                else evaluate(
                    op.condition, member, parameters, scalars, trace, control=True
                )
            )
            selected[_outcome(condition)] += 1
            if condition is not True:
                # 按排除项序号引用父行和数组子项。短路未执行的分支无控制贡献。
                if trace.controls:
                    excluded_controls[str(len(excluded))] = [
                        _ref(p) for p in dict.fromkeys(trace.controls)
                    ]
                excluded.append([i, index, _outcome(condition)])
                continue
            budget.spend(len(op.columns))
            out = {}
            offsets = [] if split_columns else None
            for name, expr in op.columns.items():
                phase = ("outputs", name)
                if offsets is not None:
                    offsets.append((len(trace.values), len(trace.controls)))
                project(out, name, evaluate(expr, member, parameters, scalars, trace))
        except LogicError as exc:
            raise LogicError(exc.code, (*phase, "member", i, *exc.location)) from None

        occurrence = {
            "row": i,
            "values": [_ref(p) for p in trace.values],
            "controls": [_ref(p) for p in trace.controls],
        }
        if port.unnest:
            occurrence["index"] = index
        # 行级证据沿用原取值序列，只有分界与首种模式不同时才记编号。
        if offsets is not None and (
            variant := patterns.setdefault(tuple(offsets), len(patterns))
        ):
            occurrence["columnPattern"] = variant
        if port.distinct:
            canonical = {
                k: scalar_value(spec.value, out.get(k, MISSING))
                for k, spec in op.descriptor.fields.items()
            }
            equiv = tuple(canonical[k] for k in (port.distinct_by or canonical))
            if equiv in groups:
                j, old = groups[equiv]
                if old != canonical:
                    raise LogicError("conflicting_representative", ("member", i))
                origins[j].append(occurrence)
                continue
            groups[equiv] = (len(members), canonical)
        budget.check_rows(len(members) + 1)
        budget.emit(out)
        members.append(out)
        origins.append([occurrence])
    before_limit = len(members)
    truncated = port.limit is not None and before_limit > port.limit
    desc = op.descriptor
    if truncated:
        if port.require_complete:
            raise LogicError("output_limit", ())
        members = members[: port.limit]
        origins = origins[: port.limit]
        desc = desc.model_copy(update={"coverage": "partial"})
    if op.observe:
        budget.spend(len(members))
        for m in members:
            post[_outcome(evaluate(op.observe, m, {}, {}, Trace()))] += 1
    return (
        desc,
        members,
        {
            "parents": len(rows),
            "candidates": candidates,
            "input": _counts(selected, candidates),
            "selected": selected["passed"],
            "beforeLimit": before_limit,
            "truncated": truncated,
            "output": _counts(post, len(members)),
            "events": dict(events),
            "origins": origins,
            **(
                {"distinctBy": port.distinct_by or tuple(op.columns)}
                if port.distinct
                else {}
            ),
            **_column_offsets(op.columns, patterns, origins),
            **(
                {
                    "unnest": port.unnest.model_dump(
                        include={"path", "key", "position"}, exclude_none=True
                    )
                }
                if port.unnest
                else {}
            ),
            "excluded": excluded,
            **({"excludedControls": excluded_controls} if excluded_controls else {}),
        },
    )
