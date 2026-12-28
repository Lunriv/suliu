"""确定测量只支持本次切面。预先隔离、实际未见且无同源重叠时才计算独立复验。"""

from dataclasses import dataclass

from ..computation.plan import CalculationError
from .methods import Measurement, Threshold


@dataclass(frozen=True)
class Judgment:
    verdict: str
    independence: str
    role: str
    independent_windows: int
    groups: int | None
    missing: tuple[str, ...]

    def public(self):
        return {
            "verdict": self.verdict,
            "independence": self.independence,
            "evidenceRole": self.role,
            "independentWindows": self.independent_windows,
            "observedGroups": self.groups,
            "missingEvidence": list(self.missing),
        }


def assess(
    rule: Threshold,
    original: Measurement,
    additional: Measurement | None = None,
    *,
    duplicate=False,
    committed=False,
    fresh=False,
    full_selection=False,
):
    first = original.assess(rule)
    issues = ("complete_observations",) if first == "inconclusive" else ()
    if rule.independent_by is None:
        if additional and not duplicate:
            raise CalculationError("incompatible_input")
        return Judgment(
            first,
            "repeat" if duplicate else "not_required",
            "replay" if duplicate else "observation",
            0,
            None,
            issues,
        )
    units = set(original.units)
    if not additional or duplicate:
        return Judgment(
            "refuted" if first == "refuted" else "inconclusive",
            "repeat" if duplicate else "awaiting",
            "replay" if duplicate else "screening",
            0,
            len(units),
            (*issues, "independent_confirmation"),
        )

    checked = additional.assess(rule)
    overlap = not units.isdisjoint(additional.units)
    disjoint = (
        bool(units and additional.units)
        and not overlap
        and full_selection
        and len(units) == len(original.units)
        and len(set(additional.units)) == len(additional.units)
    )
    isolated = committed and disjoint and fresh
    independence = "isolated" if isolated else "overlap" if overlap else "unproven"
    if first == "refuted" or checked == "refuted" and disjoint:
        # 已见过的可比反例仍需复核。只有预先指定且首次使用的窗口可增加独立确认。
        verdict = "refuted"
    elif first == checked == "supported" and isolated:
        verdict = "supported"
    else:
        verdict = "inconclusive"
    missing = list(issues)
    if checked == "inconclusive":
        missing.append("complete_confirmation")
    if not isolated:
        missing.append("independent_confirmation")
    return Judgment(
        verdict,
        independence,
        "counter" if checked == "refuted" else "confirmation",
        int(isolated),
        len(units.union(additional.units)) if isolated else len(units),
        tuple(missing),
    )
