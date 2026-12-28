"""按逻辑左右端匹配。只在获准切面内核实基数、身份和缺席。"""

import re
from collections import defaultdict
from fractions import Fraction

from ..model.descriptor import (
    DataDescriptor,
    DecimalType,
    Enumeration,
    Instant,
    Integer,
    Numeric,
)
from ..model.validation import MISSING, scalar_value
from .plan import MAX_ADDITION_PRECISION
from .refs import InputRef, LogicError
from .relation_types import (
    Bound,
    Budget,
    Join,
    Origin,
    Result,
    Rows,
    decimal_text,
    field,
    project,
    projected_key,
    raw,
    value,
)


def _links(node, mapping):
    if not mapping:
        if node.mapping is not None:
            raise LogicError("mapping_required", ("mapping",))
        return {}
    if (
        mapping.status != "resolved"
        or not mapping.revision
        or not mapping.direction
        or not mapping.writer
        or not mapping.reader
        or (node.mapping and mapping.revision != node.mapping)
    ):
        raise LogicError("mapping_unresolved", ("mapping",))
    links = {}
    for link in mapping.fields:
        if link.operation.action != "equality":
            continue
        key = link.operation.path, link.target
        if key in links or link.missing or link.conflicts:
            raise LogicError("mapping_ambiguous", ("mapping",))
        links[key] = link
    for i, condition in enumerate(node.on):
        if (condition.left, condition.right) not in links:
            raise LogicError("unmapped_field", ("on", i))
    return links


def join_descriptor(node: Join, left, right, mapping) -> DataDescriptor:
    links = _links(node, mapping)
    if mapping:
        for side, ref, model, end in (
            ("left", node.left, left, mapping.writer),
            ("right", node.right, right, mapping.reader),
        ):
            if isinstance(ref, InputRef) and ref.role != end.role:
                raise LogicError("mapping_role", (side,))
            if model.grain != end.grain:
                raise LogicError("mapping_grain", (side,))
            if end.identity != "occurrence" and not node.identity:
                raise LogicError("identity_required", (side,))
        if node.how in ("left", "anti") and mapping.writer.unmatched == "exclude":
            raise LogicError("unmatched_policy", ("how",))
    for i, key in enumerate(node.on):
        a = field(left, key.left, scalar=True)
        b = field(right, key.right, scalar=True)
        x, y = a.value, b.value
        link = links.get((key.left, key.right))
        converted = link and link.relation == "conversion"
        if (
            x.type != y.type
            or (not link and a.meaning != b.meaning)
            or (isinstance(x, Enumeration) and x.vocabulary != y.vocabulary)
            or (
                isinstance(x, Numeric)
                and (x.dimension != y.dimension or (x.unit != y.unit and not converted))
            )
        ):
            raise LogicError("incompatible_match", ("on", i))
        if mapping:
            for spec, end in ((a, mapping.writer), (b, mapping.reader)):
                if (not spec.required and not end.missing) or (
                    spec.nullable and not end.nulls
                ):
                    raise LogicError("missing_policy", ("on", i))
    fields = {}
    for out in node.outputs:
        spec = field(left if out.side == "left" else right, out.path)
        if out.side == "right" and node.how == "left":
            spec = spec.model_copy(update={"nullable": True})
        fields[out.key] = spec

    def key_for(model, side):
        return projected_key(model, [o for o in node.outputs if o.side == side])

    # 声明或实测一次的扇出不能成为下次的唯一性保证。
    base = node.how in ("semi", "anti")
    at_most_one = (
        bool(right.key) and set(right.key) <= {k.right for k in node.on}
    ) or bool(
        mapping
        and mapping.writer.matches.proof == "contract"
        and mapping.writer.matches.maximum == 1
    )
    first, second = key_for(left, "left"), key_for(right, "right")
    key = ()
    if base or at_most_one:
        key = first
    if not key and node.how == "inner" and first and second:
        key = first + second
    coverage = "complete"
    if "unknown" in (left.coverage, right.coverage):
        coverage = "unknown"
    elif "partial" in (left.coverage, right.coverage):
        coverage = "partial"
    return DataDescriptor(
        fields=fields,
        key=key,
        grain=left.grain if base else "pair",
        ordered=left.ordered and (base or at_most_one or right.ordered),
        coverage=coverage,
    )


def _conversion(link, target, conversions, i):
    """转换表由已核准的规则修订提供。只执行已实现的显式转换。"""
    if not link or link.relation != "conversion":
        return None
    rule = link.conversion_rule
    action = conversions.get(rule) if conversions and rule else None
    if not action or link.rounding not in ("exact", "half_even"):
        raise LogicError("conversion_required", ("on", i))
    if target.type == "text" and link.rounding == "exact":
        if action == "casefold":
            return str.casefold
        if action == "strip":
            return str.strip
    if isinstance(target, Instant) and action == "utc" and link.time_basis == "UTC":
        # scalar_value 已按 UTC 解码。不能把超出目标精度的时刻截成另一时刻。
        def instant(data):
            if data.microsecond % 10 ** (6 - target.precision):
                raise LogicError("instant_precision", ("on", i))
            return data

        return instant
    if (
        isinstance(target, (Integer, DecimalType))
        and len(action) <= MAX_ADDITION_PRECISION
        and re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", action)
        and (factor := Fraction(action))
    ):
        scale = target.scale if isinstance(target, DecimalType) else 0
        if scale > MAX_ADDITION_PRECISION:
            raise LogicError("unsupported_precision", ("on", i))

        def convert(data):
            text = decimal_text(Fraction(data) * factor, scale, link.rounding)
            try:
                return scalar_value(target, text)
            except (ValueError, TypeError) as exc:
                raise LogicError(str(exc), ("on", i)) from None

        return convert
    raise LogicError("unsupported_conversion", ("on", i))


def _key(model, row, paths, end, transforms):
    components = []
    valid = True
    for i, path in enumerate(paths):
        item = value(model, row, path)
        if item is MISSING or item is None:
            if end and (end.missing if item is MISSING else end.nulls) == "reject":
                raise LogicError(
                    "missing_match_key" if item is MISSING else "null_match_key", path
                )
            valid = False
        else:
            transform = transforms[i] if transforms else None
            components.append(transform(item) if transform else item)
    return tuple(components) if valid else None


def _bounds(end, counts, pending, other, side):
    verified = other.coverage == "complete" and not pending
    if other.coverage != "complete":
        pending = pending | {i for i, count in enumerate(counts) if not count}
    if end:
        minimum = max(end.matches.minimum, int(end.unmatched == "reject"))
        maximum = end.matches.maximum
        for i, count in enumerate(counts):
            if maximum is not None and count > maximum:
                raise LogicError("maximum_cardinality", (side, i))
            if count < minimum and other.coverage == "complete" and i not in pending:
                raise LogicError("minimum_cardinality", (side, i))
    return {
        "expected": end.matches.model_dump() if end else None,
        "observed": counts,
        "verified": verified,
        "pending": sorted(pending),
    }


def join_rows(
    bound: Bound, left: Rows, right: Rows, identities, conversions, budget: Budget
) -> Result:
    node, mapping = bound.node, bound.mapping
    if node.identity and identities is None:
        raise LogicError("identity_required", ("identity",))
    a, b = bound.inputs
    writer, reader = (mapping.writer, mapping.reader) if mapping else (None, None)
    links = _links(node, mapping)
    transforms = [
        _conversion(
            links.get((k.left, k.right)), b.field(k.right).value, conversions, i
        )
        for i, k in enumerate(node.on)
    ]
    paths = tuple(k.left for k in node.on), tuple(k.right for k in node.on)
    budget.spend((len(left) + len(right)) * len(node.on))
    index = defaultdict(list)
    # 右端同键桶以桶内第一次出现作本批局部编号，不保留敏感键值或候选对矩阵。
    left_classes, right_classes = [], []
    for j, row in enumerate(right):
        key = _key(b, row, paths[1], reader, ())
        if key is not None:
            index[key].append(j)
        right_classes.append(index[key][0] if key is not None else None)

    rows, origins = [], []
    left_counts, right_counts = [], [0] * len(right)
    left_pending, right_pending = set(), set()
    padded, unmatched, emitted = [], [], []
    first, second = bound.demands
    examined = 0

    def emit(i, j=None, witnesses=()):
        budget.check_rows(len(rows) + 1)
        budget.spend(len(node.outputs))
        data = {}
        for out in node.outputs:
            if out.side == "left":
                project(data, out.key, raw(left[i], out.path))
            elif j is None:
                data[out.key] = None
            else:
                project(data, out.key, raw(right[j], out.path))
        uses = [Origin(0, i, first.values, first.controls)]
        if j is not None:
            uses.append(Origin(1, j, second.values, second.controls))
        else:
            uses.extend(Origin(1, pos, controls=second.controls) for pos in witnesses)
        budget.emit(data)
        rows.append(data)
        origins.append(tuple(uses))

    for i, row in enumerate(left):
        key = _key(a, row, paths[0], writer, transforms)
        candidates = index.get(key, ())
        left_classes.append(candidates[0] if candidates else None)
        budget.spend(len(candidates))
        examined += len(candidates)
        matched = []
        for j in candidates:
            if node.identity:
                state = identities.get((i, j))
                if state is None:
                    left_pending.add(i)
                    right_pending.add(j)
                    continue
                if state is False:
                    continue
                if state is not True:
                    raise LogicError("invalid_identity", (i, j))
            matched.append(j)
            right_counts[j] += 1
        left_counts.append(len(matched))
        before = len(rows)
        if matched:
            if node.how == "semi":
                emit(i, witnesses=matched)
            elif node.how != "anti":
                for j in matched:
                    emit(i, j)
        elif i not in left_pending and b.coverage == "complete":
            unmatched.append(i)
            if node.how in ("left", "anti"):
                if node.how == "left":
                    padded.append(len(rows))
                emit(i, witnesses=candidates)
        emitted.append(len(rows) - before)

    descriptor = bound.descriptor
    if left_pending:
        if node.require_complete:
            raise LogicError("unresolved_identity", ("identity",))
        if descriptor.coverage == "complete":
            descriptor = descriptor.model_copy(update={"coverage": "partial"})
    details = {
        "mapping": str(mapping.revision) if mapping else None,
        "direction": mapping.direction if mapping else None,
        "left": _bounds(writer, left_counts, left_pending, b, "left"),
        "right": _bounds(reader, right_counts, right_pending, a, "right"),
        "rightRange": [0, len(right)],
        "keyClasses": [left_classes, right_classes],
        "examinedPairs": examined,
        "matchedPairs": sum(left_counts),
        "emitted": emitted,
        "unmatched": unmatched,
        "padded": padded,
    }
    return Result(
        bound, descriptor, rows, tuple(origins), budget.work, {"matching": details}
    )
