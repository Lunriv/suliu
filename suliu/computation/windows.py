"""完整分区先决定顺序和同分，再取行、框架及返回顺序。"""

import re
from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date, datetime
from fractions import Fraction
from functools import cmp_to_key
from itertools import groupby, pairwise

from ..model.descriptor import DataDescriptor, DecimalType, FieldSpec
from ..model.validation import MISSING
from .grouping import (
    COUNT,
    MovingMeasure,
    _contribution_paths,
    measure_spec,
)
from .plan import MAX_ADDITION_PRECISION
from .refs import LogicError
from .relation_types import (
    Bound,
    Budget,
    Measure,
    Order,
    Origin,
    Result,
    Rows,
    Window,
    field,
    project,
    projected_key,
    raw,
    value,
)


def _measure(fn):
    return Measure(
        key=fn.key, op=fn.op, path=fn.path, scale=fn.scale, rounding=fn.rounding
    )


def _bounds(frame, axis_type):
    def offset(raw):
        if raw is None or isinstance(raw, int):
            return raw
        if (
            frame.mode == "rows"
            or len(raw) > MAX_ADDITION_PRECISION
            or not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", raw)
        ):
            raise LogicError("invalid_frame_offset", ())
        number = Fraction(raw)
        if axis_type == "date" and number.denominator != 1:
            raise LogicError("whole_days_required", ())
        if axis_type == "instant" and (number * 1000000).denominator != 1:
            raise LogicError("unsupported_precision", ())
        return number

    start, end = offset(frame.start), offset(frame.end)
    if start is not None and end is not None and start > end:
        raise LogicError("invalid_frame_bounds", ())
    return start, end


def _needs_positions(node):
    return any(
        f.op in ("row_number", "lag", "lead") or (f.frame and f.frame.mode == "rows")
        for f in node.functions
    )


def window_descriptor(node: Window, model: DataDescriptor) -> DataDescriptor:
    fields = {out.key: field(model, out.path) for out in node.outputs}
    axis = field(model, node.order_by[0].path, scalar=True).value
    for i, f in enumerate(node.functions):
        if f.frame:
            if f.frame.mode == "range":
                if len(node.order_by) != 1 or axis.type not in (
                    "decimal",
                    "integer",
                    "date",
                    "instant",
                ):
                    raise LogicError("single_range_axis_required", ("functions", i))
                if (
                    isinstance(axis, DecimalType)
                    and axis.precision > MAX_ADDITION_PRECISION
                ):
                    raise LogicError("unsupported_precision", ("order_by", 0))
            _bounds(f.frame, axis.type)
            spec = measure_spec(model, _measure(f))
            if isinstance(spec.value, DecimalType):
                # 相邻框架可能重叠，滚动和不能被直接当作互斥分片。
                spec = spec.model_copy(
                    update={"value": spec.value.model_copy(update={"additive": False})}
                )
        elif f.path:
            spec = field(model, f.path).model_copy(update={"nullable": True})
        else:
            spec = FieldSpec(value=COUNT)
        fields[f.key] = spec
    ordering = set(node.partition_by) | {
        x.path for x in (*node.order_by, *node.tie_break)
    }
    guaranteed = bool(model.key) and set(model.key) <= ordering
    ordered = (
        model.ordered
        if node.return_order == "input"
        else (guaranteed or _needs_positions(node))
    )
    return DataDescriptor(
        fields=fields,
        ordered=ordered,
        grain=model.grain,
        key=projected_key(model, node.outputs),
        coverage=model.coverage,
    )


def _category(item, key):
    # 空缺位置与方向独立。均置前时缺席最先，均置后时缺席最后。
    if item is MISSING:
        return 0 if key.missing == "first" else 4
    if item is None:
        return 1 if key.nulls == "first" else 3
    return 2


def _compare(left, right, keys, budget):
    for x, y, key in zip(left, right, keys):
        budget.spend()
        if x == y:
            continue
        a, b = _category(x, key), _category(y, key)
        if a != b:
            return a - b
        return (1 if x > y else -1) * (-1 if key.descending else 1)
    return 0


def _axis(item, order):
    if item is None or item is MISSING:
        raise LogicError("range_axis_required", order.path)
    if isinstance(item, datetime):
        # scalar_value 已转 UTC，不借助浮点时间戳。
        point = (
            item.toordinal() * 86400
            + item.hour * 3600
            + item.minute * 60
            + item.second
            + Fraction(item.microsecond, 1000000)
        )
    elif isinstance(item, date):
        point = item.toordinal()
    else:
        point = Fraction(item)
    return -point if order.descending else point


def _interval(frame, offsets, pos, length, axis):
    """返回局部半开区间。先处理端点开闭，再裁剪到已读分区。"""
    start, end = offsets
    lo, hi = 0, length
    if frame.mode == "rows":
        if start is not None:
            lo = min(length, max(0, pos + start + int(not frame.start_inclusive)))
        if end is not None:
            hi = min(length, max(0, pos + end + int(frame.end_inclusive)))
    else:
        if start is not None:
            seek = bisect_left if frame.start_inclusive else bisect_right
            lo = seek(axis, axis[pos] + start)
        if end is not None:
            seek = bisect_right if frame.end_inclusive else bisect_left
            hi = seek(axis, axis[pos] + end)
    return lo, max(lo, hi)


def _peers(ordered, sort_keys, primary, node):
    groups = []
    rank = 0
    for _, peers in groupby(ordered, key=lambda i: sort_keys[i][:primary]):
        count = sum(1 for _ in peers)
        groups.append((rank, rank + count))
        rank += count
    total_order = all(sort_keys[i] != sort_keys[j] for i, j in pairwise(ordered))
    if not total_order and _needs_positions(node):
        raise LogicError("deterministic_order_required", ("tie_break",))
    take = len(ordered) if node.top_k is None else min(node.top_k, len(ordered))
    if 0 < take < len(ordered):
        if node.with_ties:
            take = next(end for _, end in groups if end >= take)
        elif sort_keys[ordered[take - 1]] == sort_keys[ordered[take]]:
            raise LogicError("deterministic_order_required", ("tie_break",))
    return groups, total_order, take


def window_rows(bound: Bound, rows: Rows, budget: Budget) -> Result:
    node, model = bound.node, bound.inputs[0]
    keys = (*node.order_by, *node.tie_break)
    partition_keys = tuple(Order(path=p) for p in node.partition_by)
    budget.spend(len(rows) * (len(keys) + len(partition_keys)))
    partitions = defaultdict(list)
    sort_keys = []
    for i, row in enumerate(rows):
        part = tuple(value(model, row, p) for p in node.partition_by)
        partitions[part].append(i)
        sort_keys.append(tuple(value(model, row, order.path) for order in keys))

    def compare_part(a, b):
        return _compare(a, b, partition_keys, budget)

    def compare_row(i, j):
        return _compare(sort_keys[i], sort_keys[j], keys, budget)

    axis_type = model.field(node.order_by[0].path).value.type
    frames = {
        f.key: (_bounds(f.frame, axis_type), _measure(f))
        for f in node.functions
        if f.frame
    }
    needs_axis = any(f.frame and f.frame.mode == "range" for f in node.functions)
    projected = {
        p
        for out in node.outputs
        for p in bound.demands[0].values
        if p[: len(out.path)] == out.path
    }
    selections, candidates = [], []
    for number, part in enumerate(sorted(partitions, key=cmp_to_key(compare_part))):
        moving = {key: MovingMeasure(m) for key, (_, m) in frames.items()}
        shared = {}
        ordered = sorted(partitions[part], key=cmp_to_key(compare_row))
        peers, stable, take = _peers(ordered, sort_keys, len(node.order_by), node)
        axis = (
            [_axis(sort_keys[i][0], node.order_by[0]) for i in ordered]
            if needs_axis
            else ()
        )
        candidates.append(
            {
                "candidates": ordered,
                "peers": peers,
                "selected": take,
                "totalOrder": stable,
            }
        )
        budget.check_rows(len(selections) + take)
        budget.spend(take * len(node.fields))
        for dense_rank, (begin, end) in enumerate(peers, 1):
            if begin >= take:
                break
            for pos in range(begin, min(end, take)):
                i = ordered[pos]
                output, functions = {}, {}
                values, controls = defaultdict(set), defaultdict(set)
                controls[i].update(bound.demands[0].controls)
                values[i].update(projected)
                for out in node.outputs:
                    project(output, out.key, raw(rows[i], out.path))
                for fn in node.functions:
                    if fn.op == "row_number":
                        output[fn.key] = pos + 1
                    elif fn.op == "rank":
                        output[fn.key] = begin + 1
                    elif fn.op == "dense_rank":
                        output[fn.key] = dense_rank
                    elif fn.op in ("lag", "lead"):
                        target = pos + (fn.offset or 1) * (-1 if fn.op == "lag" else 1)
                        if 0 <= target < len(ordered):
                            source = ordered[target]
                            project(output, fn.key, raw(rows[source], fn.path))
                            values[source].add(fn.path)
                            functions[fn.key] = {"source": source}
                        else:
                            output[fn.key] = None
                            functions[fn.key] = {
                                "status": "boundary"
                                if model.coverage == "complete"
                                else "uncovered"
                            }
                    else:
                        offsets, measurement = frames[fn.key]
                        lo, hi = _interval(fn.frame, offsets, pos, len(ordered), axis)
                        budget.spend(hi - lo)
                        output[fn.key], details = moving[fn.key].apply(
                            model,
                            rows,
                            ordered,
                            lo,
                            hi,
                            bound.descriptor.fields[fn.key],
                        )
                        _contribution_paths(measurement, details, values, controls)
                        if not fn.path:
                            for member in details["contributors"]:
                                controls[member].update(bound.demands[0].controls)
                        del details["eligible"]  # 可由分区和半开区间直接还原。
                        functions[fn.key] = {"frame": [lo, hi], **details}
                uses = []
                for index in dict.fromkeys((i, *values, *controls)):
                    identity = (
                        index,
                        frozenset(values[index]),
                        frozenset(controls[index]),
                    )
                    if identity not in shared:
                        shared[identity] = Origin(0, *identity)
                    uses.append(shared[identity])
                budget.emit(output)
                selections.append(
                    (
                        i,
                        output,
                        tuple(uses),
                        {
                            "partition": number,
                            "position": pos,
                            "input": i,
                            "functions": functions,
                        },
                    )
                )

    if node.return_order == "input":
        selections.sort(key=lambda s: s[0])
    evidence = {
        "windows": {
            "returnOrder": node.return_order,
            "coverage": model.coverage,
            "functionPaths": {fn.key: fn.path for fn in node.functions if fn.path},
            "partitions": candidates,
            "rows": [s[3] for s in selections],
        }
    }
    return Result(
        bound,
        bound.descriptor,
        [s[1] for s in selections],
        tuple(s[2] for s in selections),
        budget.work,
        evidence,
    )
