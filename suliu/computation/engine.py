"""逻辑端按需求绑定、按拓扑顺序求值。此处只持有一次执行期间的值。"""

from dataclasses import dataclass
from typing import Literal

from ..model.descriptor import DataDescriptor, FieldSpec
from ..model.validation import MISSING, scalar_value
from . import relational, transform
from .expressions import BOOL
from .grouping import components
from .logic import Call, Projection
from .plan import supports_distinct
from .planning import Layout, Route
from .refs import InputRef, LogicError, PortRef, Source
from .relation_types import Aggregate, Budget, Join, Window


@dataclass(frozen=True)
class Bound:
    route: Route
    inputs: dict[InputRef, Layout]
    steps: dict[PortRef, transform.Transform | relational.Bound]
    scalars: dict[PortRef, FieldSpec]


@dataclass(frozen=True)
class Output:
    descriptor: DataDescriptor
    members: list[dict]
    shape: Literal["scalar", "record", "collection"]
    evidence: dict

    @property
    def value(self):
        if self.shape == "collection":
            return self.members
        if self.shape == "record":
            return self.members[0]
        name = next(iter(self.descriptor.fields))
        return self.members[0].get(name, MISSING)


def _field_links(node):
    """关系算子的 operands 只记输入字段并集。补充局部输出名和取值来源，不记条件字面量。"""
    if isinstance(node, Join):
        return {
            "projections": {
                c.key: (0 if c.side == "left" else 1, c.path) for c in node.outputs
            }
        }
    if isinstance(node, Window):
        counted = tuple(f.key for f in node.functions if f.op == "count" and f.path)
        return {
            "projections": {c.key: (0, c.path) for c in node.outputs},
            **({"counted": counted} if counted else {}),
        }
    if isinstance(node, Aggregate):
        return {
            "projections": {c.key: (0, c.path) for c in node.groups},
            "measures": {
                m.key: {
                    key: value
                    for key, value in (
                        ("path", m.path),
                        ("where", m.where.path if m.where else None),
                        ("weight", m.allocation.weight if m.allocation else m.weight),
                        ("denominator", m.denominator),
                        (
                            "denominatorWhere",
                            m.denominator_where.path if m.denominator_where else None,
                        ),
                        ("count", m.op == "count"),
                    )
                    if value
                }
                for m in node.measures
            },
        }
    return {}


def _needs_column_offsets(step, op):
    """同一路径可能经短路进入不同输出时，单靠一行的取值并集不能还原归属。"""
    if not isinstance(step.port, Projection):
        return False
    receivers = {}
    for operand in step.operands:
        if operand.use == "members":
            continue
        receivers.setdefault(operand.path or operand.source, set()).add(operand.output)
    shared = {path for path, outputs in receivers.items() if len(outputs) > 1}
    if not shared:
        return False

    def ambiguous(expr, conditional=False):
        # 首操作数必取。其余操作数可能短路。判空和缺键的参数虽登记为表达式，
        # 实际进入条件序列，不能与另一列的普通表达式混用。
        if expr.args:
            test = isinstance(expr.expression, Call) and expr.expression.op in (
                "missing",
                "null",
            )
            return any(
                ambiguous(arg, conditional or test or i > 0)
                for i, arg in enumerate(expr.args)
            )
        path = expr.expression
        if not conditional or not isinstance(path, (tuple, PortRef)):
            return False
        u = step.port.unnest
        if u and isinstance(path, tuple) and path[0] in (u.key, u.position):
            path = u.path
        return path in shared

    return any(ambiguous(expr) for expr in (*op.columns.values(), op.condition) if expr)


@dataclass(frozen=True)
class Execution:
    outputs: dict[str, Output]
    steps: dict[PortRef, Output]
    work: int
    failures: dict[str, LogicError]

    def explain(self, route: Route, key: str):
        """只回溯被选端，不将联取的独立分支记入该端。"""
        endpoint = route.exports[key]
        used = {endpoint.source, *endpoint.requires}
        for ref, step in reversed(route.steps.items()):
            if ref in used:
                used.update(step.parents)
        return [
            {
                **ref.model_dump(),
                "parents": [p.model_dump() for p in step.parents],
                "operands": [
                    {
                        "source": op.source.model_dump(),
                        "path": op.path,
                        "use": op.use,
                        "output": op.output,
                    }
                    for op in step.operands
                ],
                **_field_links(step.node),
                "metrics": self.steps[ref].evidence,
            }
            for ref, step in route.steps.items()
            if ref in used
        ]


def bind(route: Route, inputs: dict[InputRef, Layout], *, mappings=None) -> Bound:
    missing = route.inputs.keys() - inputs.keys()
    if missing:
        ref = next(iter(missing))
        raise LogicError("missing_input", (ref.role, ref.ordinal))
    steps = {}
    scalars = {}
    descriptors: dict[Source, DataDescriptor] = {
        r: inputs[r].descriptor for r in route.inputs
    }
    for ref, step in route.steps.items():
        try:
            if step.port is None:
                models = tuple(
                    descriptors[d.source] for d in relational.requirements(step.node)
                )
                # 受限的右侧可证明已有匹配，不能据此宣告完整总体中不存在匹配。
                if (
                    isinstance(step.node, Join)
                    and step.node.how in ("anti", "left")
                    and models[1].coverage == "complete"
                    and any(
                        inputs[s].restricted for s in route.sources(step.node.right)
                    )
                ):
                    models = (
                        models[0],
                        models[1].model_copy(update={"coverage": "partial"}),
                    )
                upstream = None
                if isinstance(step.node, Aggregate):
                    src = step.node.source
                    upstream = (
                        inputs[src].components
                        if isinstance(src, InputRef)
                        else components(route.steps[src].node)
                    )
                current = relational.bind(
                    step.node,
                    models,
                    mapping=(mappings or {}).get(ref),
                    components=upstream,
                )
            else:
                model = (
                    descriptors[step.node.source]
                    if isinstance(step.port, Projection)
                    else None
                )
                current = transform.bind(step.port, model, route.parameters, scalars)
        except LogicError as exc:
            raise LogicError(exc.code, (ref.node, ref.port, *exc.location)) from None
        steps[ref] = current
        descriptors[ref] = current.descriptor
        if step.shape == "scalar":
            scalars[ref] = next(iter(current.descriptor.fields.values()))
    for key, export in route.exports.items():
        for guard in export.requires:
            if scalars[guard].value != BOOL:
                raise LogicError("boolean_required", (key, "requires"))
    return Bound(route, inputs, steps, scalars)


def bind_parameters(route: Route, values: dict):
    params = {}
    for name, spec in route.parameters.items():
        value = values.get(name, MISSING)
        if value is MISSING and spec.required:
            raise LogicError("missing_parameter", (name,))
        if value is None and not spec.nullable:
            raise LogicError("null_parameter", (name,))
        try:
            scalar_value(spec.value, value)
        except (KeyError, ValueError, TypeError):
            raise LogicError("invalid_parameter", (name,)) from None
        params[name] = value
    return params


def _change(port, descriptor, origin, append, stable_key, has_scalar):
    """只能在输入承诺固定时推导长期性质。输出顺序也属于结果语义。"""
    form = "snapshot"
    key = ()
    if descriptor.coverage == "complete":
        if append and not has_scalar and port.limit is None and not port.distinct:
            form = "append"
        elif port.unnest:
            form = "replace_range"
        elif descriptor.key and stable_key and not descriptor.ordered:
            form = "keyed"
            key = descriptor.key
        elif not descriptor.ordered and all(
            supports_distinct(v.value) for v in descriptor.fields.values()
        ):
            form = "multiset"
        else:
            form = "replace_range"
    return {
        "form": form,
        "appendOnly": form == "append",
        "key": key,
        "parentKey": origin.key
        if port.unnest and stable_key and form == "replace_range"
        else (),
    }


def _positions(route, frames, ref):
    """沿保留成员的投影逐步回到实际输入，筛选后的行号不能用作源位置。"""
    indices = range(len(frames[ref].members))
    while isinstance(ref, PortRef):
        origins = frames[ref].evidence["origins"]
        indices = [origins[i][0]["row"] for i in indices]
        ref = route.steps[ref].node.source
    return indices


def _compute(route, step, op, budget, frames, params, scalars, relations, options):
    if isinstance(op, transform.Transform):
        rows = []
        if isinstance(step.port, Projection):
            source = frames[step.node.source]
            rows = source.members
            if step.port.require_complete and source.descriptor.coverage != "complete":
                raise LogicError("incomplete_input", ())
        desc, members, evidence = transform.apply(
            op,
            rows,
            params,
            scalars,
            budget,
            split_columns=_needs_column_offsets(step, op),
        )
        if isinstance(step.port, Projection):
            if source.descriptor.coverage != "complete" and desc.coverage == "complete":
                desc = desc.model_copy(update={"coverage": source.descriptor.coverage})
            prior = source.evidence["changes"]
            changes = _change(
                step.port,
                desc,
                source.descriptor,
                prior["appendOnly"],
                bool(prior["key"]),
                any(isinstance(p, PortRef) and p in scalars for p in step.parents),
            )
            evidence["changes"] = changes
        return desc, members, evidence

    inputs = tuple(frames[d.source] for d in op.demands)
    # 实际覆盖可因上游明确的截取而收窄。重新绑定的只是受影响的一步。
    actual = tuple(
        planned
        if part.descriptor.coverage == "complete" and planned.coverage != "complete"
        else part.descriptor
        for planned, part in zip(op.inputs, inputs, strict=True)
    )
    if actual != op.inputs:
        op = relational.bind(step.node, actual, mapping=op.mapping)
    if "identity_scope" in options:
        options = options.copy()
        scope = options.pop("identity_scope")
        options["identities"] = scope(
            *(_positions(route, frames, d.source) for d in op.demands)
        )
    if "member_codes" in options:
        options = options.copy()
        left, codes, bases = options.pop("member_codes")
        indices = _positions(route, frames, left)
        padded = set()
        if left != step.node.source:
            joined = relations[step.node.source]
            indices = [indices[uses[0].row] for uses in joined.origins]
            padded = set(joined.evidence["matching"]["padded"])
        options["member_ids"] = {
            basis: {
                i: codes[pos]
                for i, pos in enumerate(indices)
                if basis != "entity" or i not in padded
            }
            for basis in bases
        }
    result = relational.evaluate(
        op,
        tuple(p.members for p in inputs),
        upstream=relations.get(op.demands[0].source),
        budget=budget,
        **options,
    )
    relations[step.ref] = result
    evidence = result.explain()
    if isinstance(step.node, Window):
        # 窗口已有分区序、同位组、帧边界和逐行函数依据，不展开重叠帧的所有成员。
        return result.descriptor, result.rows, evidence
    evidence["origins"] = [
        [
            {
                "input": o.input,
                "row": o.row,
                "values": sorted(o.values),
                "controls": sorted(o.controls),
            }
            for o in occurrences
        ]
        for occurrences in result.origins
    ]
    return result.descriptor, result.rows, evidence


def execute(
    bound: Bound,
    inputs: dict[InputRef, list[dict]],
    parameters: dict,
    *,
    options=None,
    max_rows=10000,
    max_work=1_000_000,
    independent=False,
    budget=None,
) -> Execution:
    route = bound.route
    params = bind_parameters(route, parameters)
    budget = budget or Budget(max_rows, max_work)
    started = budget.work
    frames: dict[Source, Output] = {}
    steps, failures, interrupted, relations, scalars = {}, {}, {}, {}, {}
    for ref in route.inputs:
        layout = bound.inputs[ref]
        budget.check_rows(len(inputs[ref]))
        budget.spend(len(inputs[ref]))
        frames[ref] = Output(
            layout.descriptor,
            layout.remap(inputs[ref]),
            "collection",
            {
                "changes": {
                    "appendOnly": layout.append_only,
                    "key": layout.descriptor.key if layout.stable_key else (),
                }
            },
        )
    for ref, step in route.steps.items():
        failed = next((p for p in step.parents if p in interrupted), None)
        if failed:
            interrupted[ref] = interrupted[failed]
            continue
        before = budget.work
        try:
            desc, rows, evidence = _compute(
                route,
                step,
                bound.steps[ref],
                budget,
                frames,
                params,
                scalars,
                relations,
                (options or {}).get(ref, {}),
            )
        except LogicError as exc:
            error = LogicError(exc.code, (ref.node, ref.port, *exc.location))
            if not independent or exc.code in (
                "intermediate_limit",
                "work_limit",
                "calculation_byte_limit",
                "calculation_timeout",
            ):
                raise error from None
            interrupted[ref] = error
            continue
        if any(
            frames[p].descriptor.coverage != "complete"
            for p in step.parents
            if p in scalars
        ):
            desc = desc.model_copy(update={"coverage": "partial"})
            evidence["changes"] = {"form": "snapshot", "key": (), "appendOnly": False}
        evidence.update(
            {
                "work": budget.work - before,
                "coverage": desc.coverage,
                "members": len(rows),
            }
        )
        value = Output(desc, rows, step.shape, evidence)
        frames[ref] = steps[ref] = value
        if ref in bound.scalars:
            scalars[ref] = value.value
    outputs = {}
    for key, export in route.exports.items():
        error = next(
            (
                interrupted[r]
                for r in (export.source, *export.requires)
                if r in interrupted
            ),
            None,
        )
        if not error and any(
            scalars[r] is not True or frames[r].descriptor.coverage != "complete"
            for r in export.requires
        ):
            error = LogicError("condition_not_proved", (key, "requires"))
        if error:
            if not independent:
                raise error
            failures[key] = error
        else:
            outputs[key] = frames[export.source]
    budget.spend(0)
    return Execution(outputs, steps, budget.work - started, failures)
