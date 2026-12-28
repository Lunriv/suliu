"""M04 具名计算。只解释局部名字和引用，不解析数据实例或执行位置。"""

from graphlib import CycleError, TopologicalSorter
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, StrictBool, StrictInt, model_validator

from ..model.descriptor import FieldSpec, Name, Path, Spec, Value
from ..model.targets import Mask
from ..model.validation import Predicate
from .plan import Plan, Selection
from .refs import InputRef, LogicError, PortRef
from .relation_types import Aggregate, Relation
from .relational import requirements


class Slot(Spec):
    path: Path
    spec: FieldSpec


class Requirement(Spec):
    source: InputRef
    revision: UUID | None = None
    grain: Name | None = None
    fields: tuple[Slot, ...] = ()
    key: tuple[Path, ...] = ()
    ordered: StrictBool = False

    @model_validator(mode="after")
    def unique_slots(self) -> Self:
        if len({f.path for f in self.fields}) != len(self.fields):
            raise ValueError("duplicate_slot")
        return self


class Alias(Spec):
    """显式将端内要求对应到实际路径；两侧均以键段定位。"""

    path: Path
    actual: Path


class Parameter(Spec):
    key: Name
    spec: FieldSpec


class ParameterRef(Spec):
    parameter: Name


class Constant(Spec):
    literal: str | StrictBool | StrictInt | None

    def __eq__(self, other):
        if not isinstance(other, Constant):
            return NotImplemented
        # 布尔值和整数属于不同值域，即使 Python 认为 True == 1。
        return (
            type(self.literal) is type(other.literal) and self.literal == other.literal
        )


class Call(Spec):
    op: Literal[
        "add",
        "eq",
        "lt",
        "le",
        "gt",
        "ge",
        "missing",
        "null",
        "and",
        "or",
        "not",
        "if",
        "trim",
        "normalize",
        "fill_missing",
        "fill_null",
    ]
    args: tuple["Expression", ...]

    @model_validator(mode="after")
    def arity(self) -> Self:
        size = {
            "missing": 1,
            "null": 1,
            "not": 1,
            "trim": 1,
            "normalize": 1,
            "if": 3,
        }.get(self.op, 2)
        if len(self.args) != size:
            raise ValueError("invalid_arity")
        return self


class Convert(Spec):
    operand: "Expression"
    to: Value
    on_error: Literal["fail", "missing", "null", "substitute"] = "fail"
    replacement: Constant | None = None

    @model_validator(mode="after")
    def substitution(self) -> Self:
        if (self.on_error == "substitute") != (self.replacement is not None):
            raise ValueError("conversion_replacement")
        return self


# 路径仅相对于当前成员。标量实参按来源区分，即使值相等也不替换引用。
Expression = Path | Constant | ParameterRef | PortRef | Call | Convert | Mask
Call.model_rebuild()
Convert.model_rebuild()


class Assignment(Spec):
    key: Name
    expr: Expression


class Unnest(Spec):
    path: Path
    key: Name
    position: Name | None = None
    keep_empty: StrictBool = False


class Projection(Selection[Assignment, Expression]):
    key: Name
    unnest: Unnest | None = None
    distinct_by: tuple[Name, ...] = ()
    observe: Predicate | None = None

    @model_validator(mode="after")
    def distinct_fields(self) -> Self:
        if self.distinct_by and (
            not self.distinct
            or not set(self.distinct_by) <= {f.key for f in self.outputs}
        ):
            raise ValueError("invalid_distinct_by")
        return self

    @classmethod
    def from_plan(cls, key: str, plan: Plan) -> Self:
        """只在简单计划参与组合时展开。P1 直接求值无需构造节点。"""
        predicate = None
        if p := plan.predicate:
            args = (p.path,) if p.value is None else (p.path, Constant(literal=p.value))
            predicate = Call(op=p.op, args=args)
        return cls(
            key=key,
            outputs=tuple(
                Assignment(
                    key=o.key,
                    expr=Call(op="add", args=(o.path, o.add)) if o.add else o.path,
                )
                for o in plan.outputs
            ),
            predicate=predicate,
            distinct=plan.distinct,
            limit=plan.limit,
            require_complete=plan.require_complete,
        )


class Project(Spec):
    key: Name
    source: InputRef | PortRef
    ports: tuple[Projection, ...] = Field(min_length=1)


class Values(Spec):
    """标量端不需要虚构成员来源。"""

    key: Name
    ports: tuple[Assignment, ...] = Field(min_length=1)


class Export(Spec):
    key: Name
    source: PortRef
    requires: tuple[PortRef, ...] = ()


class Wire(Spec):
    slot: InputRef
    source: InputRef


class Include(Spec):
    """以一个固定上游端满足本地集合输入。角色、参数均显式连线。"""

    slot: InputRef
    revision: UUID
    output: Name
    inputs: tuple[Wire, ...]
    parameters: dict[Name, Name] = Field(default_factory=dict)


def _names(items, kind, at):
    result = set()
    for i, item in enumerate(items):
        if item.key in result:
            raise LogicError("duplicate_" + kind, (*at, i, "key"))
        result.add(item.key)
    return result


def _port_fields(nodes):
    """先收集局部声明。集合端可见投影键，标量端没有成员字段。"""
    fields: dict[PortRef, set[str] | None] = {}
    for i, node in enumerate(nodes):
        if not isinstance(node, (Project, Values)):
            scalar = isinstance(node, Aggregate) and node.scalar
            fields[PortRef(node=node.key, port=node.port)] = (
                None if scalar else set(node.fields)
            )
            continue
        for j, port in enumerate(node.ports):
            at = ("nodes", i, "ports", j)
            ref = PortRef(node=node.key, port=port.key)
            if ref in fields:
                raise LogicError("duplicate_port", (*at, "key"))
            fields[ref] = (
                _names(port.outputs, "field", (*at, "outputs"))
                if isinstance(port, Projection)
                else None
            )
    return fields


def _references(expr, at):
    if isinstance(expr, Call):
        for i, arg in enumerate(expr.args):
            yield from _references(arg, (*at, "args", i))
    elif isinstance(expr, Convert):
        yield from _references(expr.operand, (*at, "operand"))
    elif isinstance(expr, Mask):
        yield expr.path, (*at, "path")
    elif not isinstance(expr, Constant):
        yield expr, at


def _port_references(port, at):
    if isinstance(port, Assignment):
        yield from _references(port.expr, (*at, "expr"))
    else:
        if port.unnest:
            yield port.unnest.path, (*at, "unnest", "path")
        if port.predicate is not None:
            yield from _references(port.predicate, (*at, "predicate"))
        for j, field in enumerate(port.outputs):
            yield from _references(field.expr, (*at, "outputs", j, "expr"))


class Computation(Spec):
    inputs: tuple[InputRef, ...] = ()
    includes: tuple[Include, ...] = ()
    requirements: tuple[Requirement, ...] = ()
    parameters: tuple[Parameter, ...] = ()
    nodes: tuple[Project | Values | Relation, ...] = Field(min_length=1)
    outputs: tuple[Export, ...] = Field(min_length=1)

    @classmethod
    def from_plan(cls, plan: Plan, source: InputRef, target: PortRef) -> Self:
        port = Projection.from_plan(target.port, plan)
        return cls(
            inputs=(source,),
            nodes=(Project(key=target.node, source=source, ports=(port,)),),
            outputs=(Export(key=target.port, source=target),),
        )

    @model_validator(mode="after")
    def check_references(self) -> Self:
        """声明可前向引用。检查整个定义，实际绑定时再按所需端取实参。"""
        inputs = set()
        for i, ref in enumerate(self.inputs):
            if ref in inputs:
                raise LogicError("duplicate_input", ("inputs", i))
            inputs.add(ref)
        declared = set()
        for i, req in enumerate(self.requirements):
            if req.source not in inputs or req.source in declared:
                raise LogicError("invalid_requirement", ("requirements", i, "source"))
            declared.add(req.source)
        params = _names(self.parameters, "parameter", ("parameters",))
        internal = {edge.slot for edge in self.includes}
        if (
            len(internal) != len(self.includes)
            or not internal <= inputs
            or internal & declared
        ):
            raise LogicError("invalid_derived_input", ("includes",))
        for i, edge in enumerate(self.includes):
            if any(w.source not in inputs - internal for w in edge.inputs):
                raise LogicError("unknown_input", ("includes", i, "inputs"))
            if not set(edge.parameters.values()) <= params:
                raise LogicError("unknown_parameter", ("includes", i, "parameters"))
        _names(self.outputs, "output", ("outputs",))
        nodes = _names(self.nodes, "node", ("nodes",))
        fields = _port_fields(self.nodes)

        def resolve(ref, at):
            if ref.node not in nodes:
                raise LogicError("unknown_node", (*at, "node"))
            if ref not in fields:
                raise LogicError("unknown_port", (*at, "port"))
            return fields[ref]

        for i, target in enumerate(self.outputs):
            resolve(target.source, ("outputs", i, "source"))
            for j, guard in enumerate(target.requires):
                at = ("outputs", i, "requires", j)
                if resolve(guard, at) is not None:
                    raise LogicError("scalar_required", at)

        edges = {}
        for i, node in enumerate(self.nodes):
            at = ("nodes", i)
            shared = {}
            local = None
            if not isinstance(node, (Project, Values)):
                deps = edges[PortRef(node=node.key, port=node.port)] = {}
                for d in requirements(node):
                    if isinstance(d.source, InputRef):
                        if d.source not in inputs:
                            raise LogicError("unknown_input", at)
                        continue
                    exposed = resolve(d.source, at)
                    if exposed is None:
                        raise LogicError("members_required", at)
                    if any(p[0] not in exposed for p in d.values | d.controls):
                        raise LogicError("unknown_local_field", at)
                    deps[d.source] = at
                continue
            if isinstance(node, Project):
                src = node.source
                if isinstance(src, InputRef):
                    if src not in inputs:
                        raise LogicError("unknown_input", (*at, "source"))
                else:
                    local = resolve(src, (*at, "source"))
                    if local is None:
                        raise LogicError("members_required", (*at, "source"))
                    shared[src] = (*at, "source")
            for j, port in enumerate(node.ports):
                known = local
                if isinstance(port, Projection) and port.unnest and local is not None:
                    if port.unnest.path[0] not in local:
                        raise LogicError(
                            "unknown_local_field", (*at, "ports", j, "unnest")
                        )
                    known = local | {port.unnest.key, port.unnest.position}
                # 同一节点各端可以引用不同的上游值。只在判环时合并重复边。
                deps = edges[PortRef(node=node.key, port=port.key)] = shared.copy()
                for ref, where in _port_references(port, (*at, "ports", j)):
                    if isinstance(ref, PortRef):
                        if resolve(ref, where) is not None:
                            raise LogicError("scalar_required", where)
                        deps.setdefault(ref, where)
                    elif isinstance(ref, ParameterRef):
                        if ref.parameter not in params:
                            raise LogicError("unknown_parameter", (*where, "parameter"))
                    elif isinstance(node, Values):
                        raise LogicError("field_without_member", where)
                    elif known is not None and ref[0] not in known:
                        raise LogicError("unknown_local_field", (*where, 0))
        try:
            TopologicalSorter(edges).prepare()
        except CycleError as err:
            parent, child = err.args[1][:2]
            raise LogicError("cycle", edges[child][parent]) from None
        return self
