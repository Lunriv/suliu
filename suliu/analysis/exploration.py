"""Dreaming 先按可见元数据确定有限切面，再从同一份获准观察提出可证伪的候选。"""

from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from pydantic import Field, StrictFloat, StrictInt

from ..computation.plan import CalculationError
from ..model.descriptor import Array, DecimalType, Path, Record, Spec
from ..model.validation import scalar_value
from .methods import (
    Method,
    Threshold,
    exact,
    identity_values,
    is_measure,
    number,
    quantile,
)

EXPLORATION_VERSION = "finite-screening-v3"


class Suggestion(Spec):
    index: StrictInt = Field(ge=0)
    alternative: Literal[
        "selection_change", "population_mix", "time_alignment", "partial_coverage"
    ]
    confidence: StrictFloat = Field(ge=0, le=1, allow_inf_nan=False)


@dataclass(frozen=True)
class Adviser:
    """部署方的本地建议查询。只有准入后的特征类型可见，无成员、字段名、数值或调用者。"""

    suggest: Callable[[tuple[str, ...]], dict]
    minimum_confidence: float

    def __post_init__(self):
        if not 0 < self.minimum_confidence <= 1:
            raise ValueError("invalid_confidence_threshold")

    def select(self, kinds):
        try:
            answer = self.suggest(kinds)
            if type(answer) is not dict:
                return None
            proposal = Suggestion.model_validate(answer)
        except (
            ArithmeticError,
            LookupError,
            OSError,
            RuntimeError,
            TypeError,
            ValueError,
        ):
            # 建议缺失、格式错误或本地提供方不可用，仍按原取证范围完成确定计算。
            return None
        if (
            proposal.index < len(kinds)
            and proposal.confidence >= self.minimum_confidence
        ):
            return proposal
        return None


@dataclass(frozen=True)
class Feature:
    path: Path
    kind: str


def features(descriptor, allowed, requested, *, profile=False) -> list[Feature]:
    """不从字段名猜语义。编号、未说明含义的数值、未显式指定的原文不作度量。"""
    chosen = set(requested) if requested else None
    options = []

    def visit(fields, prefix=()):
        for name, field in sorted(fields.items()):
            path = (*prefix, name)
            spec = field.value
            if isinstance(spec, Record):
                visit(spec.fields, path)
            elif path in allowed and (not chosen or path in chosen):
                if path in descriptor.key:
                    if profile:
                        options.append(Feature(path, "presence"))
                elif is_measure(spec):
                    options.append(Feature(path, "measure"))
                elif spec.type in ("enum", "boolean"):
                    options.append(Feature(path, "category"))
                elif spec.type in ("date", "instant"):
                    options.append(Feature(path, "time"))
                elif chosen and (
                    spec.type == "text"
                    or isinstance(spec, Array)
                    and not isinstance(spec.items, Record)
                ):
                    options.append(Feature(path, "length"))
                elif profile and spec.type not in ("text", "array"):
                    options.append(Feature(path, "presence"))

    visit(descriptor.fields)
    return options


@dataclass(frozen=True)
class Candidate:
    priority: int
    feature: Feature
    detail: dict
    method: Method | None = None

    def public(self):
        return {"path": list(self.feature.path), **self.detail}


def feature_values(result, column, feature):
    spec = result.descriptor.fields[column].value
    for row in result.read.members:
        value = row.get(column)
        if value is None:
            yield None
        elif feature.kind == "measure":
            yield exact(value)
        elif feature.kind == "length":
            yield Fraction(len(value))
        else:
            yield scalar_value(spec, value)


def comparable_rows(result, columns):
    """按实际观察口径归一。保留行内各列的配对；长度特征不使用未观察的正文。"""
    fields = result.descriptor.fields
    rows = result.read.members
    values = []
    for column, feature in columns.items():
        if feature.kind == "length":
            values.append(
                [
                    len(row[column]) if row.get(column) is not None else None
                    for row in rows
                ]
            )
        else:
            values.append(identity_values(fields[column].value, rows, column))
    if "identity" in fields:
        values.append(identity_values(fields["identity"].value, rows, "identity"))
    return zip(*values, strict=True)


def _insufficient(feature, current, previous, minimum):
    observed = len(current) - current.count(None)
    baseline = len(previous) - previous.count(None) if previous is not None else None
    if observed >= minimum and (baseline is None or baseline >= minimum):
        return None
    detail = {
        "kind": "coverage",
        "reason": "insufficient_support",
        "observed": observed,
        "rows": len(current),
        "missing": len(current) - observed,
        "minimumSupport": minimum,
    }
    if previous is not None:
        detail.update(
            referenceCount=baseline, referenceMissing=len(previous) - baseline
        )
    return Candidate(4, feature, detail)


def _numeric(feature, current, previous, minimum, identity):
    active = sorted(v for v in current if v is not None)
    baseline = [v for v in previous if v is not None] if previous is not None else None
    total = sum(active)
    center = total / len(active)
    control = sum(baseline) / len(baseline) if baseline else quantile(active, 2)
    delta = center - control
    base = {
        "kind": "mean_shift" if baseline else "mean_median_gap",
        "reason": "reference_window" if baseline else "new_numeric_slice",
        "scale": feature.kind,
        "observed": len(active),
        "mean": number(center),
        "comparison": number(control),
        "change": number(delta),
        "missing": len(current) - len(active),
        "alternative": "single_extreme",
    }
    if baseline:
        base.update(
            referenceCount=len(baseline), referenceMissing=len(previous) - len(baseline)
        )
    if not delta:
        return Candidate(4, feature, base | {"check": "equal_centers"})
    extreme = active[-1] if delta > 0 else active[0]
    direction = "above" if delta > 0 else "below"
    robust = False
    if len(active) - 1 >= minimum:
        counter = (total - extreme) / (len(active) - 1)
        base["withoutExtreme"] = number(counter)
        robust = (counter - control) * delta > 0
        base["check"] = "direction_persists" if robust else "direction_not_robust"
    else:
        base["check"] = "insufficient_after_exclusion"
    method = None
    boundary = number(control)
    if (
        identity
        and feature.kind == "measure"
        and robust
        and len(active) == len(current)
        and (not baseline or len(previous) == len(baseline))
        and len(boundary) <= 1002
        and (center - exact(boundary)) * delta > 0
    ):
        method = Method(
            method="describe",
            measure=feature.path,
            criterion=Threshold(
                statistic="mean",
                direction=direction,
                threshold=boundary,
                minimum_support=minimum,
                independent_by=identity,
            ),
        )
    return Candidate(
        1 if robust else 3, feature, base | {"direction": direction}, method
    )


def _category(feature, current, previous):
    counts = Counter(v for v in current if v is not None)
    detail = {
        "kind": "category_profile",
        "reason": "new_category_slice",
        "observed": counts.total(),
        "missing": len(current) - counts.total(),
        "categories": len(counts),
    }
    if previous is None:
        return Candidate(4, feature, detail)
    prior = Counter(v for v in previous if v is not None)
    current_total, prior_total = counts.total(), prior.total()
    distance = (
        sum(
            abs(Fraction(counts[k], current_total) - Fraction(prior[k], prior_total))
            for k in counts.keys() | prior.keys()
        )
        / 2
    )
    return Candidate(
        2 if distance else 4,
        feature,
        detail
        | {
            "kind": "composition_change",
            "reason": "reference_window",
            "totalVariation": number(distance),
            "referenceCount": prior_total,
            "referenceMissing": len(previous) - prior_total,
            "entered": len(counts.keys() - prior.keys()),
            "exited": len(prior.keys() - counts.keys()),
            "alternative": "denominator_change",
            "check": "equal_denominators"
            if current_total == prior_total
            else "different_denominators",
        },
    )


def _offsetting(feature, group, current, previous, categories, old_categories):
    parts = defaultdict(Fraction)
    # 缺少分组标识时无法证明正负两组相互抵消。
    if any(
        None in values for values in (current, previous, categories, old_categories)
    ):
        return None
    for value, key in zip(current, categories, strict=True):
        parts[key] += value
    for value, key in zip(previous, old_categories, strict=True):
        parts[key] -= value
    positive = sum((d for d in parts.values() if d > 0), Fraction())
    negative = sum((d for d in parts.values() if d < 0), Fraction())
    difference = sum(current) - sum(previous)
    if positive + negative != difference:
        raise CalculationError("control_count_mismatch")
    if not positive or not negative:
        return None
    return Candidate(
        0,
        feature,
        {
            "kind": "offsetting_contributions",
            "reason": "opposite_group_movements",
            "by": list(group.path),
            "positive": number(positive),
            "negative": number(negative),
            "change": number(difference),
            "residual": "0",
            "check": "totals_reconciled",
            "alternative": "composition_change",
        },
    )


def propose(columns, current, previous, minimum, maximum, identity=None):
    """只沿一个已核类别检查抵消，避免枚举所有列对。并列以字段路径确定顺序。"""
    candidates = []
    group = next(
        ((name, f) for name, f in columns.items() if f.kind == "category"), None
    )
    if group and previous:
        categories = list(feature_values(current, *group))
        old_categories = list(feature_values(previous, *group))
    for name, feature in columns.items():
        observed = list(feature_values(current, name, feature))
        prior = list(feature_values(previous, name, feature)) if previous else None
        if short := _insufficient(feature, observed, prior, minimum):
            candidates.append(short)
            continue
        if feature.kind in ("measure", "length"):
            candidates.append(_numeric(feature, observed, prior, minimum, identity))
            spec = current.descriptor.fields[name].value
            if group and previous and isinstance(spec, DecimalType) and spec.additive:
                candidate = _offsetting(
                    feature,
                    group[1],
                    observed,
                    prior,
                    categories,
                    old_categories,
                )
                if candidate:
                    candidates.append(candidate)
        elif feature.kind == "category":
            candidates.append(_category(feature, observed, prior))
        else:
            known = [v for v in observed if v is not None]
            candidates.append(
                Candidate(
                    4,
                    feature,
                    {
                        "kind": "time_coverage",
                        "reason": "new_time_slice",
                        "observed": len(known),
                        "observedTimes": len(set(known)),
                        "missing": len(observed) - len(known),
                        "check": "window_closure_unproven",
                    },
                )
            )
    candidates.sort(key=lambda c: (c.priority, c.feature.path))
    return candidates[:maximum]
