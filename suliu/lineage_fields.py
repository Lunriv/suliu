"""按实际取用的输出列，从一次求值保留的行依据回到直接父端。"""

from collections import defaultdict

from .computation.grouping import record_condition, record_weight


def key(ref):
    if "role" in ref:
        return "input", ref["role"], ref.get("ordinal", 0)
    return "step", ref["node"], ref["port"]


def _selected(wanted):
    if wanted is None:
        return None
    fields = defaultdict(set)
    for name, *suffix in wanted:
        fields[name].add(tuple(suffix))
    return fields


def _projected(projections, selected, side=0):
    for name, (parent, path) in projections.items():
        if parent == side:
            for tail in ((),) if selected is None else selected.get(name, ()):
                yield (*path, *tail)


class Occurrences:
    def __init__(self, step):
        self.step = step
        self.metrics = step["metrics"]
        self.expansion = self.metrics.get("unnest")
        self.projections = step.get("projections")
        self.parents = []
        self.receivers = defaultdict(dict)
        self.distinct = {name: {()} for name in self.metrics.get("distinctBy", ())}
        self.counted = set(step.get("counted", ()))
        self.offsets = self.metrics.get("columnOffsets")
        self.variants = {
            (tuple(pos) if self.expansion else pos): variant
            for variant, positions in enumerate(
                (self.offsets or {}).get("variants", ()), 1
            )
            for pos in positions
        }
        for op in step["operands"]:
            parent = key(op["source"])
            if op["use"] in ("members", "count"):
                self.parents.append(parent)
            else:
                field = (None, *op["path"]) if op["path"] else parent
                self.receivers[field][op["output"]] = op["use"]

    def path(self, field):
        if isinstance(field, dict):
            return field
        u = self.expansion
        if u and field[0] in (u["key"], u.get("position")):
            return tuple(u["path"])
        return tuple(field)

    def _receiver(self, ref):
        return key(ref) if isinstance(ref, dict) else (None, *self.path(ref))

    def _taken(self, origin, selected, reason):
        refs = origin.get(reason, ())
        if selected is None:
            yield from refs
            return
        if offsets := self.offsets:
            row = origin["row"]
            coordinate = (row, origin["index"]) if self.expansion else row
            cuts = offsets["patterns"][self.variants.get(coordinate, 0)]
            column = 1 if reason == "controls" else 0
            points = [pair[column] for pair in cuts]
            points.append(len(refs))
            yield from refs[: points[0]]
            for i, name in enumerate(offsets["names"]):
                if name in selected:
                    for ref in refs[points[i] : points[i + 1]]:
                        yield from self._taken_field(ref, selected, (name,))
        else:
            seen = set()
            for ref in refs:
                field = self._receiver(ref)
                if field in seen:
                    continue
                seen.add(field)
                owners = self.receivers[field]
                if reason == "controls" and None in owners:
                    yield ref
                else:
                    names = owners.keys() & selected.keys()
                    if len(owners) > 1:
                        names = {
                            name
                            for name in names
                            if (owners[name] == "condition") == (reason == "controls")
                        }
                    yield from self._taken_field(ref, selected, names)

    def _taken_field(self, ref, selected, names):
        # 直接投影保留子路径。表达式值、数组元素及标量端按真实引用回传。
        path = self.path(ref)
        for name in names:
            if (
                isinstance(ref, dict)
                or tuple(ref) != path
                or self.receivers[(None, *path)][name] != "project"
            ):
                yield ref
                return
            for tail in selected[name]:
                yield (*path, *tail)

    def _controls(self, origin, selected):
        if self.expansion:
            yield self.expansion["path"]
        if self.distinct:
            # 未披露的去重键仍决定结果成员。键表达式同样可能短路。
            yield from self._taken(origin, self.distinct, "values")
            if selected is not None:
                selected = selected | self.distinct
        yield from self._taken(origin, selected, "controls")

    def _window(self, row, selected):
        windows = self.metrics["windows"]
        current = windows["rows"][row]
        values = (
            [op["path"] for op in self.step["operands"] if op["use"] == "project"]
            if self.projections is None
            else _projected(self.projections, selected)
        )
        yield (
            "members",
            {
                "row": current["input"],
                "values": values,
                "controls": self.metrics["impact"][0]["controls"],
            },
        )
        for name, fn in current["functions"].items():
            if selected is not None and name not in selected:
                continue
            path = windows.get("functionPaths", {}).get(name)
            paths = [path] if path else ()
            if path and "source" in fn and selected is not None:
                paths = [(*path, *tail) for tail in selected[name]]
            reason = "controls" if name in self.counted else "values"
            for index in (
                [fn["source"]] if "source" in fn else fn.get("contributors", ())
            ):
                yield "supporting", {"row": index, reason: paths}
            for reason in ("missing", "null"):
                for index in fn.get(reason, ()):
                    yield (
                        "supporting",
                        {"row": index, "controls": [path] if path else ()},
                    )

    def _group(self, row, selected):
        group = self.metrics["groups"][row]
        values, controls = defaultdict(set), defaultdict(set)
        grouped = set(_projected(self.projections, selected))
        conditions = set(_projected(self.projections, None))
        for name in selected:
            if name not in self.step["measures"]:
                continue
            measure = self.step["measures"][name]
            details = group["measures"][name]
            for field, scope in (
                ("where", details),
                ("denominatorWhere", details.get("divisor")),
            ):
                if field in measure and scope:
                    record_condition(
                        tuple(measure[field]), group["members"], scope, controls
                    )
            for field, info in (
                ("path", details),
                ("denominator", details.get("divisor")),
            ):
                if info and field in measure:
                    path = tuple(measure[field])
                    for i in info["eligible"]:
                        controls[i].add(path)
                    if not measure.get("count"):
                        for i in info["contributors"]:
                            values[i].add(path)
            if "weight" in measure:
                record_weight(tuple(measure["weight"]), details, values, controls)
        for i in group["members"]:
            yield (
                "members",
                {
                    "row": i,
                    "values": grouped | values[i],
                    "controls": conditions | controls[i],
                },
            )

    def for_row(self, row, wanted):
        selected = _selected(wanted)
        if (
            selected is not None
            and "measures" in self.step
            and (self.step["measures"].keys() | self.projections.keys())
            <= selected.keys()
        ):
            selected = None
        if "windows" in self.metrics:
            yield from self._window(row, selected)
        elif selected is not None and "measures" in self.step:
            yield from self._group(row, selected)
        elif "origins" in self.metrics:
            for origin in self.metrics["origins"][row]:
                if selected is None and not self.distinct and not self.expansion:
                    yield "members", origin
                elif self.projections is not None:
                    yield (
                        "members",
                        {
                            **origin,
                            "values": _projected(
                                self.projections, selected, origin["input"]
                            ),
                        },
                    )
                elif "input" in origin:
                    # 早期关系步骤没有列归属，保留原有行级依据。
                    yield "members", origin
                else:
                    yield (
                        "members",
                        {
                            "row": origin["row"],
                            "values": self._taken(origin, selected, "values"),
                            "controls": self._controls(origin, selected),
                        },
                    )
        else:
            yield "supporting", self.metrics
