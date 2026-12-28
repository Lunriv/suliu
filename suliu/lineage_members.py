"""从原求值证据识别所供成员的来源。候选范围仍由当时获准的读取决定。"""

from collections import defaultdict

from .computation.logic import Alias
from .computation.planning import actual_path
from .lineage_fields import Occurrences, key


def _evidence(proof, supplied, path, fields):
    steps = proof["steps"]
    totals = {key(s): s["metrics"]["members"] for s in steps}
    aliases = {
        key(entry["source"]): tuple(Alias.model_validate(a) for a in entry["aliases"])
        for entry in proof.get("aliases", ())
    }
    marks = defaultdict(lambda: defaultdict(set))
    # 每个端按行、用途合并父级所需的列。None 表示取整个端，空集表示只需要成员资格。
    pending = defaultdict(lambda: defaultdict(dict))
    root = key(proof["source"])
    wanted = None if fields is None else frozenset(map(tuple, fields))
    pending[root]["members"] = dict.fromkeys(
        range(totals[root] if supplied is None else supplied), wanted
    )
    for ref in proof.get("requires", ()):
        required = key(ref)
        pending[required]["prerequisites"] = dict.fromkeys(range(totals[required]))

    def uses(source, field):
        if not path:
            return True
        actual = actual_path(field, aliases.get(source, ()))
        return actual[: len(path)] == path or path[: len(actual)] == actual

    def propagate(source, row, flow, reason, field):
        branch = flow in ("prerequisites", "controls", "excludedControls")
        if isinstance(field, dict):
            link = "controls" if reason == "controls" else "supporting"
            pending[key(field)][flow if branch else link][0] = None
        elif source[0] == "input":
            if uses(source, field):
                marks[source][flow if branch else reason].add(row)
        else:
            link = flow if branch or reason == "values" else "controls"
            columns = pending[source][link].setdefault(row, set())
            if columns is not None:
                columns.add(field)

    for step in reversed(steps):
        requested = pending.pop(key(step), None)
        if requested is None:
            # 上游标量可能已求值，但本端实际取值或条件中没有用过它。
            continue
        refs = Occurrences(step)
        for parent in refs.parents:
            if parent[0] == "step":
                # 空集合仍可能由父端全部排除产生，需保留该端的排除依据。
                pending.setdefault(parent, defaultdict(dict))
        metrics = step["metrics"]
        for index, controls in metrics.get("excludedControls", {}).items():
            row = metrics["excluded"][int(index)][0]
            for field in controls:
                propagate(
                    refs.parents[0],
                    row,
                    "excludedControls",
                    "controls",
                    refs.path(field),
                )
        for use, rows in requested.items():
            for row, wanted in rows.items():
                for role, occurrence in refs.for_row(row, wanted):
                    flow = role if use == "members" else use
                    index = occurrence.get("row")
                    parent = (
                        refs.parents[occurrence.get("input", 0)]
                        if index is not None
                        else None
                    )
                    if parent and parent[0] == "step":
                        pending[parent][flow].setdefault(index, set())
                    elif parent and (
                        flow in ("members", "supporting", "prerequisites") or not path
                    ):
                        marks[parent][flow].add(index)
                    for reason in ("values", "controls"):
                        for field in occurrence.get(reason, ()):
                            propagate(
                                parent,
                                index,
                                flow,
                                reason,
                                refs.path(field),
                            )
    return marks


def attach_members(
    inputs, proof, supplied=None, *, path=None, output=None, fields=None
):
    """只向已通过域与范围检查的输入段附加位置。原先无坐标的旧证据不推算。"""
    if not proof or not inputs:
        return
    retained = proof.get("engine") == "retained"
    if not retained and (not proof.get("source") or not proof.get("steps")):
        return
    by_scope = {}
    for item in inputs:
        link = item
        if output is not None:
            link = next((o for o in item["outputs"] if o["key"] == output), None)
        read = item.get("readPositions")
        if link is None or read is None:
            continue
        order = item.get("_readOrdinals")
        if order is None:
            if item.get("segment"):
                continue
            order = range(len(read))
        key = ("input", item["role"], item.get("inputOrdinal", item["ordinal"]))
        if retained:
            used = {"members": range(len(read) if supplied is None else supplied)}
        else:
            # 上游限定已由生产关系定位。这里的路径、别名和位置只在本次实参内成立。
            local = () if item.get("inherited") else tuple(path or ())
            if local not in by_scope:
                by_scope[local] = _evidence(proof, supplied, local, fields)
            used = by_scope[local].get(key, {})
        reasons = ("members", "values", "controls", "supporting", "prerequisites")
        positions = {
            name: [] for name in (*reasons, "otherCandidates", "excludedControls")
        }
        for index, pos in zip(order, read, strict=True):
            if index in used.get("excludedControls", ()):
                positions["excludedControls"].append(pos)
            related = False
            for name in reasons:
                if index in used.get(name, ()):
                    positions[name].append(pos)
                    related = True
            if not related:
                positions["otherCandidates"].append(pos)
        link["memberUse"] = positions


def finalize(inputs):
    for item in inputs or ():
        item.pop("_readOrdinals", None)
