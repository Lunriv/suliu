"""固定观察单位与口径的有界统计。测量和阈值判断使用有理数，输出时才舍入。"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StrictInt, model_validator

from ..computation.plan import MAX_ADDITION_PRECISION, CalculationError
from ..model.descriptor import DataDescriptor, DecimalType, Integer, Name, Path, Spec
from ..model.validation import MISSING, scalar_value

METHOD_VERSION = "finite-observation-v1"
type Number = Annotated[str, Field(pattern=r"^-?[0-9]+(\.[0-9]+)?$", max_length=1002)]


class Window(Spec):
    path: Path
    start: Name
    end: Name


class Comparison(Spec):
    path: Path
    reference: Name | StrictBool | StrictInt
    current: Name | StrictBool | StrictInt


class Threshold(Spec):
    statistic: Literal["mean", "median", "minimum", "maximum", "sum"]
    direction: Literal["above", "below"]
    threshold: Number
    minimum_support: StrictInt = Field(default=1, ge=1)
    independent_by: Path | None = None

    def satisfied(self, value: Fraction) -> bool:
        bound = Fraction(Decimal(self.threshold))
        return value > bound if self.direction == "above" else value < bound


class Method(Spec):
    method: Literal["describe", "frequency", "trend", "anomaly", "contribution"]
    measure: Path
    by: Path | None = None
    window: Window | None = None
    comparison: Comparison | None = None
    criterion: Threshold | None = None

    @model_validator(mode="after")
    def check_options(self) -> Self:
        if (self.method in ("trend", "contribution")) != bool(self.by):
            raise ValueError("invalid_dimension")
        if (self.method == "contribution") != bool(self.comparison):
            raise ValueError("comparison_required")
        if self.criterion and self.method != "describe":
            raise ValueError("description_required")
        return self

    def fields(self):
        paths = {"measure": self.measure}
        if self.by:
            paths["group"] = self.by
        if self.comparison:
            paths["period"] = self.comparison.path
        if self.window:
            paths["time"] = self.window.path
        if self.criterion and self.criterion.independent_by:
            paths["identity"] = self.criterion.independent_by
        return paths

    def check(self, descriptor: DataDescriptor):
        fields = descriptor.fields
        measure = fields["measure"].value
        if self.method == "frequency":
            if measure.type in ("array", "object"):
                raise CalculationError("scalar_required")
        elif not is_measure(measure) or ("measure",) in descriptor.key:
            raise CalculationError("measure_required")
        additive = self.method == "contribution" or (
            self.criterion and self.criterion.statistic == "sum"
        )
        if additive and not (isinstance(measure, DecimalType) and measure.additive):
            raise CalculationError("additivity_unproven")
        if self.method == "trend" and fields["group"].value.type not in (
            "date",
            "instant",
        ):
            raise CalculationError("time_required")
        if self.comparison:
            if fields["group"].value.type in ("array", "object") or fields[
                "period"
            ].value.type in ("array", "object"):
                raise CalculationError("scalar_required")
            pair = self.comparison
            _bounds(fields["period"].value, pair.reference, pair.current, ordered=False)
        if self.window:
            if fields["time"].value.type not in ("date", "instant"):
                raise CalculationError("time_required")
            _bounds(
                fields["time"].value, self.window.start, self.window.end, ordered=True
            )
        if "identity" in fields and descriptor.key != (("identity",),):
            raise CalculationError("observation_key_required")


def is_measure(spec):
    return isinstance(spec, (Integer, DecimalType)) and bool(
        spec.dimension and spec.unit
    )


def _bounds(spec, lo, hi, *, ordered):
    try:
        a, b = scalar_value(spec, lo), scalar_value(spec, hi)
        if a == b or (ordered and a > b):
            raise ValueError
        return a, b
    except (TypeError, ValueError):
        raise CalculationError("invalid_comparison") from None


def exact(value) -> Fraction:
    number = Decimal(value)
    # 与计算引擎的加法使用相同量级的上限，限制极长指数和比例分母。
    if (
        number.adjusted() >= MAX_ADDITION_PRECISION
        or number.as_tuple().exponent < -MAX_ADDITION_PRECISION
    ):
        raise CalculationError("unsupported_precision")
    return Fraction(number)


def number(value: Fraction) -> str:
    """保留所有有限小数。循环均值按 34 位有效数字显示，另给出精确分子和分母。"""
    n, d = value.numerator, value.denominator
    with localcontext() as context:
        context.prec = MAX_ADDITION_PRECISION * 2 + 32
        context.rounding = ROUND_HALF_EVEN
        quotient = Decimal(n) / Decimal(d)
        if Fraction(quotient) != value:
            context.prec = 34
            quotient = Decimal(n) / Decimal(d)
        text = format(quotient, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _public(value):
    if type(value) is bool:
        return value
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return number(exact(value))
    return str(value)


def identity_values(spec, rows, column):
    """同一整数、时刻或十进制有多种序列化形式，按声明值判重。"""
    for row in rows:
        raw = row.get(column, MISSING)
        if raw is MISSING:
            yield ["missing"]
        elif raw is None:
            yield ["null"]
        else:
            yield ["value", _public(scalar_value(spec, raw))]


def quantile(ordered, numerator, denominator=4):
    """按 (n-1)p 在两端相邻的次序统计量间线性插值。"""
    left, remainder = divmod((len(ordered) - 1) * numerator, denominator)
    if remainder == 0:
        return ordered[left]
    return ordered[left] + (ordered[left + 1] - ordered[left]) * Fraction(
        remainder, denominator
    )


@dataclass(frozen=True)
class Measurement:
    counts: dict[str, int]
    result: dict
    limitations: tuple[str, ...]
    units: tuple[str | bool, ...]
    statistic: Fraction | None
    ordinals: tuple[int, ...]

    def assess(self, rule: Threshold) -> str:
        if (
            self.statistic is None
            or self.counts["observed"] < rule.minimum_support
            or any(self.counts[k] for k in ("missing", "null", "unknownTime"))
            or "incomplete_input" in self.limitations
        ):
            return "inconclusive"
        return "supported" if rule.satisfied(self.statistic) else "refuted"


def _distribution(values):
    ordered = sorted(values)
    return {
        "minimum": ordered[0],
        "q1": quantile(ordered, 1),
        "median": quantile(ordered, 2),
        "q3": quantile(ordered, 3),
        "maximum": ordered[-1],
        "mean": sum(ordered) / len(ordered),
    }


def mean_summary(values):
    mean = sum(values) / len(values)
    return {
        "mean": number(mean),
        "meanFraction": {
            "numerator": str(mean.numerator),
            "denominator": str(mean.denominator),
        },
    }


def _describe(sample, measure, method):
    values = [value for _, _, value in sample]
    stats = _distribution(values)
    if isinstance(measure, DecimalType) and measure.additive:
        stats["sum"] = sum(values)
    result = {key: number(value) for key, value in stats.items()}
    result.update(mean_summary(values), quantiles="linear_n_minus_one")
    if method.method == "anomaly":
        margin = (stats["q3"] - stats["q1"]) * Fraction(3, 2)
        lo, hi = stats["q1"] - margin, stats["q3"] + margin
        result.update(
            fences=[number(lo), number(hi)],
            outliers=[
                {"record": ordinal, "value": number(value)}
                for ordinal, _, value in sample
                if not lo <= value <= hi
            ],
        )
    return result, stats[method.criterion.statistic] if method.criterion else None


def _trend(sample, fields, limitations):
    groups = defaultdict(list)
    unknown = 0
    for _, row, value in sample:
        when = scalar_value(fields["group"].value, row.get("group"))
        if when is None:
            unknown += 1
        else:
            groups[when].append(value)
    points = [
        {"time": _public(t), "count": len(group), **mean_summary(group)}
        for t, group in sorted(groups.items())
    ]
    result = {"series": points, "unknownOrder": unknown}
    if len(points) < 2:
        limitations.append("insufficient_time_points")
    else:
        start, end = groups[min(groups)], groups[max(groups)]
        result["change"] = number(sum(end) / len(end) - sum(start) / len(start))
    if unknown:
        limitations.append("unknown_order")
    limitations.append("observed_times_only")
    return result


def _category(value, row):
    if "group" not in row:
        return ("missing", None)
    if row["group"] is None:
        return ("null", None)
    return ("value", _public(scalar_value(value, row["group"])))


def _contribution(sample, fields, pair, limitations):
    ref, cur = _bounds(
        fields["period"].value, pair.reference, pair.current, ordered=False
    )
    groups = defaultdict(lambda: [Fraction(), Fraction()])
    totals = [Fraction(), Fraction()]
    sizes = [0, 0]
    unassigned = 0
    for _, row, value in sample:
        period = scalar_value(fields["period"].value, row.get("period"))
        if period not in (ref, cur):
            unassigned += 1
            continue
        side = int(period == cur)
        group = _category(fields["group"].value, row)
        groups[group][side] += value
        totals[side] += value
        sizes[side] += 1
    result = {
        "referenceCount": sizes[0],
        "currentCount": sizes[1],
        "unassigned": unassigned,
    }
    if not all(sizes):
        limitations.append("missing_comparison")
        return result
    changes = [
        (
            b - a,
            {
                "kind": group[0],
                **({"value": group[1]} if group[0] == "value" else {}),
                "reference": number(a),
                "current": number(b),
                "change": number(b - a),
            },
        )
        for group, (a, b) in groups.items()
    ]
    changes.sort(key=lambda p: (-abs(p[0]), p[1]["kind"], str(p[1].get("value"))))
    positive = sum((d for d, _ in changes if d > 0), Fraction())
    negative = sum((d for d, _ in changes if d < 0), Fraction())
    difference = totals[1] - totals[0]
    if positive + negative != difference:
        raise CalculationError("control_count_mismatch")
    return result | {
        "reference": number(totals[0]),
        "current": number(totals[1]),
        "change": number(difference),
        "positive": number(positive),
        "negative": number(negative),
        "residual": "0",
        "groups": [entry for _, entry in changes],
    }


def measure(
    method: Method, descriptor: DataDescriptor, rows: list[dict], *, truncated: bool
) -> Measurement:
    method.check(descriptor)
    fields = descriptor.fields
    spec = fields["measure"].value
    counts = {
        "rows": len(rows),
        "observed": 0,
        "missing": 0,
        "null": 0,
        "unknownTime": 0,
        "outsideWindow": 0,
    }
    if method.window:
        start, end = _bounds(
            fields["time"].value, method.window.start, method.window.end, ordered=True
        )
    sample = []
    keys = []
    for ordinal, row in enumerate(rows):
        if method.window:
            t = scalar_value(fields["time"].value, row.get("time"))
            if t is None:
                counts["unknownTime"] += 1
                continue
            if not start <= t < end:
                counts["outsideWindow"] += 1
                continue
        value = scalar_value(spec, row.get("measure", MISSING))
        if value is MISSING or value is None:
            counts["missing" if value is MISSING else "null"] += 1
            continue
        if "identity" in fields:
            keys.append(
                _public(scalar_value(fields["identity"].value, row["identity"]))
            )
        sample.append(
            (ordinal, row, value if method.method == "frequency" else exact(value))
        )
    counts["observed"] = len(sample)
    limitations = ["authorized_slice_only"]
    if descriptor.coverage != "complete" or truncated:
        limitations.append("incomplete_input")
    if counts["missing"] or counts["null"] or counts["unknownTime"]:
        limitations.append("missing_observations")
    if method.method in ("trend", "contribution", "anomaly"):
        limitations.append("no_causal_inference")
    statistic = None
    if not sample:
        data = {}
        limitations.append("no_observations")
    elif method.method == "frequency":
        groups = Counter(value for _, _, value in sample)
        data = {
            "frequencies": [
                {"value": _public(value), "count": amount}
                for value, amount in sorted(
                    groups.items(), key=lambda item: (-item[1], item[0])
                )
            ]
        }
    elif method.method == "trend":
        data = _trend(sample, fields, limitations)
    elif method.method == "contribution":
        data = _contribution(sample, fields, method.comparison, limitations)
    else:
        data, statistic = _describe(sample, spec, method)
        if method.method == "anomaly":
            limitations.append("outlier_candidates_only")
    return Measurement(
        counts,
        data,
        tuple(limitations),
        tuple(keys),
        statistic,
        tuple(index for index, _, _ in sample),
    )
