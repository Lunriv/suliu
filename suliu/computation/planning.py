"""按输出端反推输入。规划只读逻辑描述，访问决定和实际切面由用例提供。"""

from dataclasses import dataclass
from graphlib import TopologicalSorter
from typing import Literal
from uuid import UUID

from ..model.comparison import Operation, compare_contract
from ..model.descriptor import DataDescriptor, FieldSpec, Path, Record, leaf_paths
from ..model.validation import MISSING, Predicate
from .logic import (
    Alias,
    Assignment,
    Call,
    Computation,
    Constant,
    Convert,
    Export,
    Mask,
    ParameterRef,
    Project,
    Projection,
    Requirement,
    Values,
)
from .refs import InputRef, LogicError, PortRef, Source
from .relation_types import Aggregate, Join, Measure, Relation, Window, field, raw
from .relational import requirements


@dataclass(frozen=True)
class Operand:
    source: Source
    path: Path | None
    use: Literal[
        "project", "expression", "condition", "mask", "members", "match", "count"
    ]
    output: str | None = None
    mask: Mask | None = None
    predicate: Predicate | None = None


@dataclass(frozen=True)
class Step:
    ref: PortRef
    node: Project | Values | Relation
    port: Projection | Assignment | None
    operands: tuple[Operand, ...]
    parameters: frozenset[str]

    @property
    def parents(self):
        return tuple(dict.fromkeys(op.source for op in self.operands))

    @property
    def shape(self) -> Literal["scalar", "record", "collection"]:
        if isinstance(self.port, Assignment):
            return "scalar"
        if isinstance(self.node, Aggregate) and not self.node.groups:
            return "scalar" if self.node.scalar else "record"
        return "collection"

    @property
    def fields(self):
        if isinstance(self.port, Assignment):
            return (self.port.key,)
        if isinstance(self.port, Projection):
            return tuple(output.key for output in self.port.outputs)
        return self.node.fields


@dataclass(frozen=True)
class Route:
    exports: dict[str, Export]
    steps: dict[PortRef, Step]
    inputs: dict[InputRef, tuple[Operand, ...]]
    parameters: dict[str, FieldSpec]
    requirements: dict[InputRef, Requirement]

    def sources(self, *refs: Source) -> tuple[InputRef, ...]:
        seen = set(refs)
        for ref, step in reversed(self.steps.items()):
            if ref in seen:
                seen.update(step.parents)
        return tuple(key for key in self.inputs if key in seen)

    def for_output(self, key: str) -> tuple[InputRef, ...]:
        endpoint = self.exports[key]
        return self.sources(endpoint.source, *endpoint.requires)


def simple_condition(expr) -> Predicate | None:
    if not isinstance(expr, Call) or not isinstance(expr.args[0], tuple):
        return None
    path = expr.args[0]
    if expr.op in ("missing", "null"):
        return Predicate(path=path, op=expr.op)
    if expr.op in ("eq", "lt", "le", "gt", "ge"):
        arg = expr.args[1]
        if isinstance(arg, Constant) and arg.literal is not None:
            return Predicate(path=path, op=expr.op, value=arg.literal)
    return None


def _local(node, port):
    parameters = set()
    deps = []
    source = node.source if isinstance(node, Project) else None

    def add(expr, use, output, predicate=None):
        if isinstance(expr, ParameterRef):
            parameters.add(expr.parameter)
        elif isinstance(expr, PortRef):
            deps.append(Operand(expr, None, use, output))
        elif isinstance(expr, tuple):
            path = expr
            if (
                isinstance(port, Projection)
                and (u := port.unnest)
                and path[0] in (u.key, u.position)
            ):
                path = u.path
            deps.append(Operand(source, path, use, output, predicate=predicate))
        elif isinstance(expr, Mask):
            # 受控披露只允许指定路径直接变换，不能嵌进任意表达式后继续探查。
            if use != "project" or (isinstance(port, Projection) and port.unnest):
                raise LogicError(
                    "mask_requires_direct_projection", (node.key, port.key)
                )
            deps.append(Operand(source, expr.path, "mask", output, expr))
        elif isinstance(expr, Convert):
            add(
                expr.operand,
                "condition" if use == "condition" else "expression",
                output,
            )
        elif isinstance(expr, Call):
            for i, arg in enumerate(expr.args):
                control = use == "condition" or (i == 0 and expr.op == "if")
                add(arg, "condition" if control else "expression", output, predicate)

    if isinstance(port, Assignment):
        add(port.expr, "expression", port.key)
    else:
        deps.append(Operand(source, None, "members"))
        if port.unnest:
            deps.append(Operand(source, port.unnest.path, "condition"))
        if port.predicate is not None:
            add(port.predicate, "condition", None, simple_condition(port.predicate))
        for out in port.outputs:
            add(out.expr, "project", out.key)
    return Step(
        PortRef(node=node.key, port=port.key),
        node,
        port,
        tuple(deps),
        frozenset(parameters),
    )


def _relation(node):
    dependencies = []
    counts_members = (
        isinstance(node, Aggregate)
        and any(m.op in ("count", "count_distinct") for m in node.measures)
    ) or (isinstance(node, Window) and any(f.op == "count" for f in node.functions))
    for demand in requirements(node):
        dependencies.append(
            Operand(demand.source, None, "count" if counts_members else "members")
        )
        dependencies.extend(
            Operand(
                demand.source, p, "match" if isinstance(node, Join) else "condition"
            )
            for p in sorted(demand.controls)
        )
        if isinstance(node, Aggregate):
            values = {c.path for c in node.groups}
        elif isinstance(node, Join):
            values = {
                c.path for c in node.outputs if getattr(node, c.side) == demand.source
            }
        else:
            values = {c.path for c in node.outputs}
        for path in sorted(demand.values):
            dependencies.append(
                Operand(
                    demand.source, path, "project" if path in values else "expression"
                )
            )
    return Step(
        PortRef(node=node.key, port=node.port),
        node,
        None,
        tuple(dependencies),
        frozenset(),
    )


def plan(definition: Computation, outputs: tuple[str, ...]) -> Route:
    requested = set(outputs)
    selected = {e.key: e for e in definition.outputs if e.key in requested}
    if not outputs or len(selected) != len(outputs):
        raise LogicError("invalid_output_selection", ("outputs",))
    nodes = {n.key: n for n in definition.nodes}
    todo = [ref for e in selected.values() for ref in (e.source, *e.requires)]
    chosen = {}
    params = set()
    inputs = {}
    edges = {}
    while todo:
        ref = todo.pop()
        if ref in chosen:
            continue
        node = nodes[ref.node]
        if isinstance(node, (Project, Values)):
            port = next(p for p in node.ports if p.key == ref.port)
            step = _local(node, port)
        else:
            step = _relation(node)
        chosen[ref] = step
        params.update(step.parameters)
        parents = edges[ref] = []
        for op in step.operands:
            if isinstance(op.source, InputRef):
                inputs.setdefault(op.source, []).append(op)
            elif op.source not in parents:
                parents.append(op.source)
                todo.append(op.source)
    ordered = {r: chosen[r] for r in TopologicalSorter(edges).static_order()}
    # 对临时端计数同样要追到实际的成员来源，标量值和旁路条件不冒充成员。
    counted = {
        op.source
        for step in ordered.values()
        for op in step.operands
        if op.use == "count"
    }
    for ref, step in reversed(ordered.items()):
        if ref in counted:
            counted.update(op.source for op in step.operands if op.use == "members")
    for slot, uses in inputs.items():
        if slot in counted and not any(op.use == "count" for op in uses):
            uses.append(Operand(slot, None, "count"))
    return Route(
        selected,
        ordered,
        {r: tuple(inputs[r]) for r in definition.inputs if r in inputs},
        {p.key: p.spec for p in definition.parameters if p.key in params},
        {c.source: c for c in definition.requirements if c.source in inputs},
    )


def actual_path(path: Path, aliases: tuple[Alias, ...]) -> Path:
    for a in aliases:
        if path[: len(a.path)] == a.path:
            return (*a.actual, *path[len(a.path) :])
    return path


@dataclass(frozen=True)
class Layout:
    """一次实参的两套坐标。只有实际路径参与存储、授权与来源回指。"""

    actual: DataDescriptor
    descriptor: DataDescriptor
    aliases: tuple[Alias, ...]
    paths: dict[Path, Path]
    fields: frozenset[Path]
    append_only: bool = False
    stable_key: bool = False
    restricted: bool = False
    components: dict[Path, Measure] | None = None

    def remap(self, members: list[dict]):
        if not self.aliases:
            return members
        result = []
        for row in members:
            mapped = {}
            for logical, actual in self.paths.items():
                v = raw(row, actual)
                if v is MISSING:
                    continue
                node = mapped
                for key in logical[:-1]:
                    node = node.setdefault(key, {})
                node[logical[-1]] = v
            result.append(mapped)
        return result


def _renamed(model, paths):
    tree = {}
    inverse = {}
    for path, actual in paths.items():
        item = field(model, actual)
        node = tree
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = item
        for p in leaf_paths(item.value, actual):
            inverse.setdefault(p, (*path, *p[len(actual) :]))

    def record(level):
        return {
            k: v
            if isinstance(v, FieldSpec)
            else FieldSpec(value=Record(type="object", fields=record(v)))
            for k, v in level.items()
        }

    key = (
        tuple(inverse[k] for k in model.key)
        if all(k in inverse for k in model.key)
        else ()
    )
    return DataDescriptor(
        fields=record(tree),
        grain=model.grain,
        ordered=model.ordered,
        coverage=model.coverage,
        key=key,
    )


def layout(
    route: Route,
    ref: InputRef,
    model: DataDescriptor,
    aliases: tuple[Alias, ...] = (),
    *,
    revision: UUID | None = None,
    append_only=False,
    stable_key=False,
    restricted=False,
) -> Layout:
    req = route.requirements.get(ref)
    if (
        req
        and req.revision
        and (revision != req.revision or any(a.actual != a.path for a in aliases))
    ):
        raise LogicError("field_identity_mismatch", (ref.role, ref.ordinal))
    seen = set()
    for a in aliases:
        if any(a.path[: len(p)] == p or p[: len(a.path)] == a.path for p in seen):
            raise LogicError("ambiguous_alias", a.path)
        seen.add(a.path)
    used = {op.path for op in route.inputs[ref] if op.path is not None}
    paths = {}
    leaves = set()
    # 整体与子项同时出现时，同一棵树只映射一次，不能以子项覆盖原件。
    for path in sorted(used, key=lambda p: (len(p), p)):
        actual = actual_path(path, aliases)
        spec = field(model, actual)
        leaves.update(leaf_paths(spec.value, actual))
        parent = next((p for p in paths if path[: len(p)] == p), None)
        if parent is None:
            paths[path] = actual
        elif (*paths[parent], *path[len(parent) :]) != actual:
            raise LogicError("ambiguous_alias", path)
    descriptor = _renamed(model, paths) if aliases else model
    if req:
        if req.grain and req.grain != model.grain:
            raise LogicError("grain_mismatch", (ref.role,))
        if req.ordered and not model.ordered:
            raise LogicError("order_required", (ref.role,))
        if req.key and req.key != descriptor.key:
            raise LogicError("key_not_guaranteed", (ref.role,))
        for slot in req.fields:
            if slot.path not in used:
                continue
            actual = field(model, actual_path(slot.path, aliases))
            writer = DataDescriptor(
                fields={"f": actual}, grain=model.grain, ordered=False
            )
            reader = writer.model_copy(update={"fields": {"f": slot.spec}})
            conflicts = compare_contract(writer, reader, (Operation(path=("f",)),))
            if conflicts:
                raise LogicError("incompatible_" + conflicts[0].reason, slot.path)
    return Layout(
        model,
        descriptor,
        aliases,
        paths,
        frozenset(leaves),
        append_only,
        stable_key,
        restricted,
    )
