"""在已核同口径样本上判定上限。相等仅能说明未观测到退化。"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Measure:
    members: int
    handoff_us: int
    response_bytes: int


def summarize(samples):
    count = len(samples)
    # 离散 95 分位取覆盖至少 95% 观察的最小实测值。
    index = (95 * count + 99) // 100 - 1
    return {
        "samples": count,
        "members": sum(sample.members for sample in samples),
        "totalBytes": sum(sample.response_bytes for sample in samples),
        "p95HandoffUs": sorted(s.handoff_us for s in samples)[index],
        "p95ResponseBytes": sorted(s.response_bytes for s in samples)[index],
    }


def compare(baseline, candidate, objective, ceiling):
    metric = "p95HandoffUs" if objective == "handoff_us" else "p95ResponseBytes"
    if candidate[metric] > ceiling:
        return "above_limit"
    if candidate[metric] > baseline[metric]:
        return "regressed"
    if candidate[metric] == baseline[metric]:
        return "unchanged"
    return "improved"
