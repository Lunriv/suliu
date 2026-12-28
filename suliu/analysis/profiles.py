"""以可比较的统计量筛选问题。统计口径不依赖字段名、行业或建议模型。"""

from collections import Counter
from fractions import Fraction
from hashlib import sha256
from json import dumps
from typing import Literal

from ..model.descriptor import Path, Spec
from .exploration import feature_values
from .methods import mean_summary, number

PROFILE_VERSION = "slice-profile-v1"
type Kind = Literal["presence", "measure", "length", "category", "time"]


class ProfileField(Spec):
    path: Path
    kind: Kind
    type: str
    unit: str | None = None
    dimension: str | None = None
    present: int
    missing: int
    nulls: int
    distinct: int
    minimum: str | None = None
    maximum: str | None = None
    mean: str | None = None
    mean_fraction: dict[str, str] | None = None


class Question(Spec):
    path: Path
    kind: Kind
    reason: Literal[
        "coverage_changed",
        "availability_changed",
        "distribution_changed",
        "range_changed",
        "volume_changed",
    ]
    check: Literal["coverage", "frequency", "describe", "range", "count"]


def _distribution(values):
    """比例约分后比较。分布保持不变的全量倍增只算规模变化。"""
    counts = Counter(values)
    normalized = [
        (str(k), str(Fraction(n, len(values)))) for k, n in sorted(counts.items())
    ]
    return sha256(dumps(normalized, ensure_ascii=False).encode()).hexdigest()


def summarize(observed, columns):
    rows = observed.read.members
    fields = []
    signatures = []
    for name, feature in columns.items():
        spec = observed.descriptor.fields[name].value
        values = [v for v in feature_values(observed, name, feature) if v is not None]
        missing = sum(name not in row for row in rows)
        entry = {
            "path": list(feature.path),
            "kind": feature.kind,
            "type": spec.type,
            "present": len(values),
            "missing": missing,
            "nulls": len(rows) - len(values) - missing,
            "distinct": len(set(values)),
        }
        if feature.kind == "measure":
            entry.update(unit=spec.unit, dimension=spec.dimension)
        elif feature.kind == "length":
            entry["unit"] = "characters" if spec.type == "text" else "items"
        if values and feature.kind in ("length", "measure"):
            entry.update(
                minimum=number(min(values)),
                maximum=number(max(values)),
                **mean_summary(values),
            )
        if values and feature.kind == "time":
            entry.update(
                minimum=min(values).isoformat(), maximum=max(values).isoformat()
            )
        fields.append(entry)
        signatures.append(None if feature.kind == "presence" else _distribution(values))
    return {
        "members": len(rows),
        "coverage": observed.descriptor.coverage,
        "truncated": observed.read.truncated,
        "fields": fields,
        "signatures": signatures,
    }


def questions(current, prior, minimum, maximum):
    """同口径逐列筛选。先看覆盖和缺失，再比较有支持的分布，不用候选给自己作证。"""
    limitations = ["exploratory_only", "no_causal_inference"]
    if any(
        p and (p["coverage"] != "complete" or p["truncated"]) for p in (current, prior)
    ):
        limitations.append("incomplete_input")
    if not prior:
        return [], [*limitations, "no_comparable_history"]
    candidates = []
    n, m = current["members"], prior["members"]
    for index, (a, b) in enumerate(
        zip(current["fields"], prior["fields"], strict=True)
    ):
        if a["kind"] == "presence":
            continue
        if (
            current["coverage"] != prior["coverage"]
            or current["truncated"] != prior["truncated"]
        ):
            signal = (0, "coverage_changed", "coverage")
        elif any(a[k] * m != b[k] * n for k in ("missing", "nulls")):
            signal = (1, "availability_changed", "count")
        elif min(a["present"], b["present"]) < minimum:
            if "insufficient_support" not in limitations:
                limitations.append("insufficient_support")
            if n == m:
                continue
            signal = (4, "volume_changed", "count")
        elif any(a.get(k) != b.get(k) for k in ("minimum", "maximum")):
            signal = (2, "range_changed", "range")
        elif current["signatures"][index] != prior["signatures"][index]:
            check = {"category": "frequency", "time": "range"}.get(
                a["kind"], "describe"
            )
            signal = (3, "distribution_changed", check)
        elif n != m:
            signal = (4, "volume_changed", "count")
        else:
            continue
        rank, reason, check = signal
        candidates.append(
            (
                rank,
                {
                    "path": a["path"],
                    "kind": a["kind"],
                    "reason": reason,
                    "check": check,
                },
            )
        )
    candidates.sort(key=lambda item: (item[0], item[1]["path"]))
    return [item for _, item in candidates[:maximum]], limitations
