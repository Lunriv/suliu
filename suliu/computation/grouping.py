"""按度量确定贡献身份、资格和分母。先精确组合，最后一步才按声明舍入。"""

import operator
from collections import defaultdict
from dataclasses import dataclass
from dataclasses import field as data_field
from fractions import Fraction

from ..model.descriptor import DataDescriptor, DecimalType, FieldSpec, Integer, Numeric
from ..model.validation import MISSING
from .plan import MAX_ADDITION_PRECISION
from .refs import LogicError, PortRef
from .relation_types import (
    MAX_COUNT,
    Aggregate,
    Bound,
    Budget,
    Join,
    Measure,
    Origin,
    Result,
    Rows,
    decimal_text,
    field,
    project,
    raw,
    value,
)

COUNT = Integer(type="integer", minimum=0, maximum=MAX_COUNT)
COMPARISONS = {
    "eq": operator.eq,
    "lt": operator.lt,
    "le": operator.le,
    "gt": operator.gt,
    "ge": operator.ge,
}


def _additive(model, path):
    spec = field(model, path, scalar=True).value
    if not isinstance(spec, DecimalType):
        raise LogicError("decimal_required", path)
    if not spec.additive or not spec.dimension or not spec.unit:
        raise LogicError("additivity_unproven", path)
    if spec.precision > MAX_ADDITION_PRECISION:
        raise LogicError("unsupported_precision", path)
    return spec


def measure_spec(model: DataDescriptor, m: Measure) -> FieldSpec:
    for predicate in (m.where, m.denominator_where):
        if predicate:
            try:
                predicate.bind(model)
            except (ValueError, TypeError, KeyError):
                raise LogicError("invalid_predicate", predicate.path) from None
    source = field(model, m.path, scalar=True) if m.path else None
    if m.op in ("count", "count_distinct"):
        return FieldSpec(value=COUNT, nullable=model.coverage != "complete")
    if m.op in ("min", "max"):
        kind = source.value
        if isinstance(kind, DecimalType):
            kind = kind.model_copy(update={"additive": False})
        return FieldSpec(value=kind, meaning=source.meaning, nullable=True)

    base = _additive(model, m.path)
    scale = m.scale if m.scale is not None else base.scale
    whole = base.precision - base.scale
    if m.op in ("sum", "ratio"):
        whole += len(str(MAX_COUNT))
    if m.op == "ratio":
        divisor = _additive(model, m.denominator)
        if (base.unit, base.dimension) != (divisor.unit, divisor.dimension):
            raise LogicError("incompatible_measure", m.denominator)
        whole += divisor.scale
    if m.weight or m.allocation:
        path = m.weight or m.allocation.weight
        weight = field(model, path, scalar=True).value
        if not isinstance(weight, Numeric):
            raise LogicError("numeric_weight_required", path)
        if isinstance(weight, DecimalType):
            if weight.precision > MAX_ADDITION_PRECISION:
                raise LogicError("unsupported_precision", path)
            if m.allocation:
                scale += weight.scale
    # 进位只可能在收窄精度或除法的最终舍入发生。
    if m.rounding != "exact" and (scale < base.scale or m.op == "ratio"):
        whole += 1
    precision = max(1, whole + scale)
    if precision > MAX_ADDITION_PRECISION:
        raise LogicError("unsupported_precision", m.path)
    return FieldSpec(
        value=DecimalType(
            type="decimal",
            precision=precision,
            scale=scale,
            dimension=None if m.op == "ratio" else base.dimension,
            unit=None if m.op == "ratio" else base.unit,
            additive=m.op == "sum"
            and not m.required_groups
            and m.basis in (None, "row", "pair"),
        ),
        nullable=True,
    )


def components(node):
    """只认可原分组端直接产出的度量。投影或另一轮任意转换不携带组成量证明。"""
    if isinstance(node, Aggregate) and node.groups:
        return {(m.key,): m for m in node.measures}
    return {}


def _check_mean(m, model, upstream):
    total, valid = (upstream.get(p) for p in (m.path, m.denominator))
    if (
        model.coverage != "complete"
        or not total
        or not valid
        or total.op != "sum"
        or valid.op != "count"
        or total.path != valid.path
        or total.where != valid.where
        or total.basis not in (None, "row")
        or valid.basis not in (None, "row")
        or total.required_groups
        or valid.required_groups
        or total.allocation
        or m.basis not in (None, "row")
    ):
        raise LogicError("unproven_components", (m.key,))


def group_descriptor(
    node: Aggregate, model: DataDescriptor, upstream=None
) -> DataDescriptor:
    fields = {g.key: field(model, g.path, scalar=True) for g in node.groups}
    retained = {g.path for g in node.groups}
    key = ()
    if all(f.required and not f.nullable for f in fields.values()):
        key = tuple((g.key,) for g in node.groups)
    for measure in node.measures:
        if measure.op == "avg" and measure.denominator:
            _check_mean(measure, model, upstream or {})
        for path in measure.required_groups:
            if path not in retained:
                raise LogicError("nonadditive_dimension", (measure.key, *path))
        fields[measure.key] = measure_spec(model, measure)
    return DataDescriptor(
        fields=fields,
        grain="group" if node.groups else "global",
        key=key,
        ordered=False,
        coverage=model.coverage,
    )


@dataclass
class Measurement:
    """unit 用本次局部编号。身份映射与消重等价类均不对外还原原值。"""

    spec: Measure
    unit: list[int | None] | None = None
    base: list[int] | None = None
    shares: dict[int, Fraction] = data_field(default_factory=dict)
    classes: dict = data_field(default_factory=dict)


def _prepare(m, rows, upstream, member_ids, approvals):
    measure = Measurement(m)
    joined = upstream and isinstance(upstream.bound.node, Join)
    if joined and m.basis is None and m.op in ("sum", "avg", "weighted_avg", "ratio"):
        raise LogicError("contribution_rule", (m.key,))
    if m.basis in ("source_object", "entity"):
        ids = (member_ids or {}).get(m.basis, {})
        codes = {}
        measure.unit = [
            codes.setdefault(ids[i], i) if ids.get(i) is not None else None
            for i in range(len(rows))
        ]
    elif m.basis in ("base", "pair"):
        if not joined or upstream.bound.node.how not in ("inner", "left"):
            raise LogicError("matching_evidence_required", (m.key,))
        measure.base = [uses[0].row for uses in upstream.origins]
        if m.basis == "base":
            measure.unit = measure.base
        else:
            padded = set(upstream.evidence["matching"]["padded"])
            measure.unit = [None if i in padded else i for i in range(len(rows))]
    if m.allocation:
        if m.allocation not in approvals:
            raise LogicError("allocation_not_approved", (m.key,))
        if upstream.descriptor.coverage != "complete":
            raise LogicError("allocation_incomplete", (m.key,))
        sides = {out.key: out.side for out in upstream.bound.node.outputs}
        if sides[m.path[0]] != "left" or sides[m.allocation.weight[0]] != "right":
            raise LogicError("allocation_basis", (m.key,))
        measure.shares = dict.fromkeys(measure.base, Fraction())
    return measure


def _accepts(model, row, condition, target):
    if not condition:
        return True
    observed = value(model, row, condition.path)
    if condition.op == "missing":
        return observed is MISSING
    if condition.op == "null":
        return observed is None
    if observed is MISSING or observed is None:
        return None
    return COMPARISONS[condition.op](observed, target)


def _select(model, rows, positions, measure, path, condition, weight=None):
    """资格先于取值。只按明示身份归并，同一身份的相异贡献不能任取一项。"""
    m = measure.spec
    selected = {}
    eligible, unknown, missing, nulls = [], [], [], []
    skipped, weight_checks = [], []
    target = condition.bind(model) if condition else None
    for i in positions:
        unit = i if measure.unit is None else measure.unit[i]
        if unit is None and m.basis == "pair":
            if condition:
                skipped.append(i)
            continue
        accepted = _accepts(model, rows[i], condition, target)
        if accepted is None:
            unknown.append(i)
        if not accepted:
            continue
        eligible.append(i)
        item = value(model, rows[i], path) if path else 1
        if item is MISSING or item is None:
            (missing if item is MISSING else nulls).append(i)
            continue
        if unit is None:
            raise LogicError("member_identity_required", (m.key, i))
        if m.op == "count":
            item = 1
        mass = 1
        if weight:
            mass = value(model, rows[i], weight)
            if mass is MISSING or mass is None:
                if m.allocation:
                    raise LogicError("invalid_weight", (m.key, i))
                weight_checks.append(i)
                (missing if mass is MISSING else nulls).append(i)
                continue
            if mass < 0:
                raise LogicError("invalid_weight", (m.key, i))
            if m.allocation:
                measure.shares[measure.base[i]] += Fraction(mass)
        if unit in selected:
            if selected[unit][1:] != (item, mass):
                raise LogicError("conflicting_contribution", (m.key, i))
            if weight:
                weight_checks.append(i)
        else:
            selected[unit] = (i, item, mass)
    details = {
        "eligible": eligible,
        "contributors": [p[0] for p in selected.values()],
        "valid": len(selected),
    }
    # 贡献行已能确定权重取用，只另记实取权重但未贡献的行及未检查条件的补位行。
    for name, affected in (
        ("unknown", unknown),
        ("missing", missing),
        ("null", nulls),
        ("conditionSkipped", skipped),
        ("weightChecks", weight_checks),
    ):
        if affected:
            details[name] = affected
    if m.basis in ("base", "source_object", "entity"):
        details["units"] = list(selected)
    return selected.values(), details


def _finish(m, spec, details, numerator, denominator=None):
    """合并用的组成量保持精确，分母与输出的舍入分离。"""
    details["numerator"] = str(numerator) if numerator is not None else None
    if m.op in ("avg", "weighted_avg", "ratio"):
        details["denominator"] = str(denominator) if denominator is not None else None
        if denominator is None:
            details["status"] = "unknown_denominator"
            return None
        if not denominator:
            details["status"] = "zero_denominator"
            return None
    if numerator is None:
        details["status"] = "empty"
        return None
    result = numerator if denominator is None else numerator / denominator
    text = decimal_text(result, spec.value.scale, m.rounding)
    details["rounded"] = Fraction(text) != result
    return text


def reduce_measure(model, rows, positions, measure, spec):
    m = measure.spec
    weight = m.allocation.weight if m.allocation else m.weight
    items, details = _select(model, rows, positions, measure, m.path, m.where, weight)
    return _summarize(model, rows, positions, measure, spec, items, details)


def _summarize(model, rows, positions, measure, spec, items, details, total=None):
    m = measure.spec
    details["basis"] = m.basis or "row"
    details["status"] = "ok"
    if not positions and model.coverage != "complete":
        details["status"] = "uncovered"
        return None, details
    if m.op == "count":
        return len(items), details
    if m.op == "count_distinct":
        classes = {measure.classes.setdefault(x, i) for i, x, _ in items}
        details["classes"] = sorted(classes)
        return len(classes), details
    if m.op in ("min", "max"):
        if not items:
            details["status"] = "empty"
            return None, details
        extreme = (min if m.op == "min" else max)(x for _, x, _ in items)
        details["contributors"] = [i for i, x, _ in items if x == extreme]
        return raw(rows[details["contributors"][0]], m.path), details
    if not items:
        total = None
    elif total is None:
        if m.weight or m.allocation:
            total = sum((Fraction(x) * Fraction(w) for _, x, w in items), Fraction())
        else:
            total = sum((Fraction(x) for _, x, _ in items), Fraction())
    divisor = None
    if m.op == "avg" and not m.denominator:
        divisor = len(items)
    elif m.op == "weighted_avg":
        divisor = sum((Fraction(w) for _, _, w in items), Fraction())
    elif m.denominator:
        values, denom = _select(
            model,
            rows,
            positions,
            measure,
            m.denominator,
            m.where if m.op == "avg" else m.denominator_where,
        )
        details["divisor"] = denom
        if values:
            divisor = sum((Fraction(x) for _, x, _ in values), Fraction())
    if m.allocation:
        details["shares"] = [[i, str(Fraction(w))] for i, _, w in items]
    return _finish(m, spec, details, total, divisor), details


class MovingMeasure:
    """固定框架的左右界单调推进。只解释新进入的成员，跨过的空段不取值。"""

    def __init__(self, spec):
        self.measure = Measurement(spec)
        self.lo = self.hi = 0
        self.live = {}
        self.gaps = {"null": {}, "missing": {}}
        self.total = Fraction()

    def apply(self, model, rows, ordered, lo, hi, output):
        m = self.measure.spec
        numeric = m.op in ("sum", "avg")
        for i in ordered[self.lo : min(lo, self.hi)]:
            old = self.live.pop(i, None)
            if old is None:
                for gaps in self.gaps.values():
                    gaps.pop(i, None)
            elif numeric:
                self.total -= Fraction(old[1])
        for i in ordered[max(lo, self.hi) : hi]:
            item = value(model, rows[i], m.path) if m.path else 1
            if item is MISSING or item is None:
                self.gaps["missing" if item is MISSING else "null"][i] = None
                continue
            self.live[i] = (i, item, 1)
            if numeric:
                self.total += Fraction(item)
        self.lo, self.hi = lo, hi
        positions = ordered[lo:hi]
        details = {
            "eligible": positions,
            "contributors": list(self.live),
            "valid": len(self.live),
        }
        for name, gaps in self.gaps.items():
            if gaps:
                details[name] = list(gaps)
        return _summarize(
            model,
            rows,
            positions,
            self.measure,
            output,
            self.live.values(),
            details,
            self.total,
        )


def record_condition(path, positions, details, controls):
    skipped = set(details.get("conditionSkipped", ()))
    for i in positions:
        if i not in skipped:
            controls[i].add(path)


def record_weight(weight, details, values, controls):
    for i in details["contributors"]:
        controls[i].add(weight)
        values[i].add(weight)
    for i in details.get("weightChecks", ()):
        controls[i].add(weight)


def _contribution_paths(m, details, values, controls):
    # 条件决定资格。未入选者没有该度量的取值贡献。
    for path, info in ((m.path, details), (m.denominator, details.get("divisor"))):
        if not path or not info:
            continue
        for i in info["eligible"]:
            controls[i].add(path)
        if m.op != "count":
            for i in info["contributors"]:
                values[i].add(path)
    if m.weight or m.allocation:
        record_weight(m.weight or m.allocation.weight, details, values, controls)


def _origins(node, positions, details):
    grouped = frozenset(g.path for g in node.groups)
    values, controls = defaultdict(set), defaultdict(set)
    for m in node.measures:
        info = details[m.key]
        for condition, scope in (
            (m.where, info),
            (m.denominator_where, info.get("divisor")),
        ):
            if condition and scope:
                record_condition(condition.path, positions, scope, controls)
        _contribution_paths(m, info, values, controls)
    return tuple(
        Origin(0, i, grouped.union(values[i]), grouped.union(controls[i]))
        for i in positions
    )


def _partitions(model, rows, groups):
    if not groups:
        return [list(range(len(rows)))]
    members = defaultdict(list)
    for i, row in enumerate(rows):
        key = tuple(value(model, row, g.path) for g in groups)
        members[key].append(i)
    return list(members.values())


def group_rows(
    bound: Bound, rows: Rows, upstream, member_ids, approvals, budget: Budget
) -> Result:
    node, model = bound.node, bound.inputs[0]
    if upstream is not None and (
        (rows is not upstream.rows and list(rows) != upstream.rows)
        or upstream.descriptor != model
        or (
            isinstance(node.source, PortRef)
            and node.source
            != PortRef(node=upstream.bound.node.key, port=upstream.bound.node.port)
        )
    ):
        raise LogicError("upstream_mismatch", ("source",))
    budget.spend(max(len(rows), 1) * (len(node.groups) + len(node.measures)))
    measures = [
        _prepare(m, rows, upstream, member_ids, approvals) for m in node.measures
    ]
    groups = _partitions(model, rows, node.groups)
    budget.check_rows(len(groups))
    output, origins, facts = [], [], []
    for positions in groups:
        item, details = {}, {}
        for col in node.groups:
            project(item, col.key, raw(rows[positions[0]], col.path))
        for measurement in measures:
            key = measurement.spec.key
            item[key], details[key] = reduce_measure(
                model, rows, positions, measurement, bound.descriptor.fields[key]
            )
        budget.emit(item)
        output.append(item)
        origins.append(_origins(node, positions, details))
        facts.append({"members": positions, "measures": details})
    evidence = {"groups": facts, "population": len(rows)}
    for measure in measures:
        if not measure.spec.allocation:
            continue
        allocation = measure.spec.allocation
        missing = []
        for i, share in measure.shares.items():
            if share > 1 or (share != 1 and not allocation.allow_remainder):
                raise LogicError("invalid_allocation_total", (measure.spec.key, i))
            if share < 1:
                missing.append([i, str(1 - share)])
        evidence.setdefault("allocations", {})[measure.spec.key] = {
            "rule": allocation.rule,
            "unallocated": missing,
        }
    return Result(
        bound, bound.descriptor, output, tuple(origins), budget.work, evidence
    )


def _combine_scope(parts):
    details = {
        "valid": sum(p["valid"] for p in parts),
        "eligible": [i for p in parts for i in p["eligible"]],
        "contributors": [i for p in parts for i in p["contributors"]],
    }
    for name in (
        "unknown",
        "missing",
        "null",
        "units",
        "shares",
        "conditionSkipped",
        "weightChecks",
    ):
        if any(name in p for p in parts):
            details[name] = [i for p in parts for i in p.get(name, ())]
    units = details.get("units", ())
    if len(units) != len(set(units)):
        raise LogicError("overlapping_contributions", ())
    return details


def _combine_measure(result, group_ids, measure, spec):
    parts = [result.evidence["groups"][i]["measures"][measure.key] for i in group_ids]
    details = _combine_scope(parts)
    details.update(basis=measure.basis or "row", status="ok")
    if measure.op == "count":
        return details["valid"], details
    if measure.op == "count_distinct":
        classes = sorted({c for p in parts for c in p["classes"]})
        details["classes"] = classes
        return len(classes), details
    if measure.op in ("min", "max"):
        candidates = [
            (i, p, value(result.descriptor, result.rows[i], (measure.key,)))
            for i, p in zip(group_ids, parts)
            if p["valid"]
        ]
        if not candidates:
            details["status"] = "empty"
            return None, details
        find = min if measure.op == "min" else max
        winner, _, extreme = find(candidates, key=operator.itemgetter(2))
        details["contributors"] = [
            i for _, p, x in candidates if x == extreme for i in p["contributors"]
        ]
        return result.rows[winner][measure.key], details

    def total(name):
        numbers = [Fraction(p[name]) for p in parts if p[name] is not None]
        return sum(numbers, Fraction()) if numbers else None

    numerator = total("numerator")
    denominator = None
    if measure.op in ("avg", "weighted_avg", "ratio"):
        denominator = total("denominator")
        if measure.denominator:
            details["divisor"] = _combine_scope([p["divisor"] for p in parts])
        elif denominator is None:
            denominator = 0
    return _finish(measure, spec, details, numerator, denominator), details


def merge_rows(bound, result, permitted, budget):
    """合并局限在同一已封闭总体。数值相同也不能跳过贡献和资格检查。"""
    node = bound.node
    facts = result.evidence.get("groups")
    population = result.evidence.get("population")
    if facts is None or population is None or len(facts) != len(result.rows):
        raise LogicError("missing_components", ())
    budget.check_rows(len(result.rows))
    budget.spend((len(facts) + population) * len(node.fields))
    members = set()
    for group in facts:
        for i in group["members"]:
            if i in members:
                raise LogicError("overlapping_contributions", ())
            if permitted is not None and i not in permitted:
                raise LogicError("restricted_contributions", ())
            members.add(i)
    if len(members) != population or any(i < 0 or i >= population for i in members):
        raise LogicError("incomplete_population", ())
    if node.groups:
        partitions = defaultdict(list)
        for i, row in enumerate(result.rows):
            key = tuple(value(result.descriptor, row, (g.key,)) for g in node.groups)
            partitions[key].append(i)
        groups = list(partitions.values())
    else:
        groups = [list(range(len(result.rows)))]
    budget.check_rows(len(groups))
    output, origins, combined = [], [], []
    for ids in groups:
        row, details = {}, {}
        for g in node.groups:
            project(row, g.key, raw(result.rows[ids[0]], (g.key,)))
        positions = [i for j in ids for i in facts[j]["members"]]
        for m in node.measures:
            try:
                row[m.key], details[m.key] = _combine_measure(
                    result, ids, m, bound.descriptor.fields[m.key]
                )
            except (KeyError, ValueError, TypeError, ZeroDivisionError):
                raise LogicError("missing_components", (m.key,)) from None
        output.append(row)
        origins.append(_origins(node, positions, details))
        combined.append({"members": positions, "measures": details})
    evidence = {"groups": combined, "population": population, "reusedGroups": groups}
    for m in node.measures:
        if m.allocation:
            evidence.setdefault("allocations", {})[m.key] = result.evidence[
                "allocations"
            ][m.key]
    return Result(
        bound, bound.descriptor, output, tuple(origins), budget.work, evidence
    )
