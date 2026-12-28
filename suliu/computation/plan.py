"""纯绑定与属性推导。输入身份限定路径，输出键仅在本次结果中有效。"""

from dataclasses import dataclass, replace
from typing import Self
from uuid import UUID

from pydantic import Field, StrictBool, StrictInt, model_validator

from ..model.descriptor import (
    Array,
    DataDescriptor,
    DecimalType,
    FieldSpec,
    Name,
    Path,
    Record,
    Spec,
    leaf_paths,
)
from ..model.validation import Predicate
from ..storage import FixedSlice, ReadResult, SourceSlice, segments

MAX_ADDITION_PRECISION = 1000
MAX_DISTINCT_SCALE = 16383


class CalculationError(Exception):
    pass


class Output(Spec):
    key: Name
    path: Path
    add: Path | None = None


class Selection[Column, Condition](Spec):
    """筛选、投影、消重、截取。简单查询与具名端只在表达式语法上不同。"""

    outputs: tuple[Column, ...] = Field(min_length=1)
    predicate: Condition | None = None
    distinct: StrictBool = False
    limit: StrictInt | None = Field(None, ge=0)
    require_complete: StrictBool = False


class Plan(Selection[Output, Predicate]):
    @model_validator(mode="after")
    def unique_keys(self) -> Self:
        if len({o.key for o in self.outputs}) != len(self.outputs):
            raise ValueError("duplicate_output_key")
        return self

    @property
    def projections(self) -> tuple[Path, ...]:
        return tuple(o.path for o in self.outputs if not o.add)

    @property
    def expressions(self) -> tuple[Path, ...]:
        return tuple(p for o in self.outputs if o.add for p in (o.path, o.add))


@dataclass(frozen=True)
class Input:
    role: str
    ordinal: int
    submission: UUID | None
    revision: UUID
    descriptor: DataDescriptor
    content: UUID | None = None


@dataclass(frozen=True)
class Bound:
    source: Input
    plan: Plan | None
    descriptor: DataDescriptor
    # 每个输出保留独立依赖和操作数次数。筛选只影响成员资格。
    origins: dict[str, tuple[Path, ...]]
    condition_paths: frozenset[Path]
    properties: dict[str, str]
    operands: frozenset[Path] = frozenset()

    @property
    def value_paths(self) -> frozenset[Path]:
        return frozenset(p for paths in self.origins.values() for p in paths)

    @property
    def dependencies(self) -> frozenset[Path]:
        return self.value_paths | self.condition_paths | self.operands


@dataclass(frozen=True)
class Result:
    bound: Bound
    descriptor: DataDescriptor
    read: ReadResult

    @property
    def repeatable_prefix(self) -> bool:
        return self.descriptor.ordered

    def relabel(self, role: str, ordinal: int, keys: tuple[str, ...]) -> "Result":
        """同一固定输入和运算只变角色与输出键。缺席值仍缺席。"""
        plan = self.bound.plan
        outputs = tuple(
            item.model_copy(update={"key": key})
            for item, key in zip(plan.outputs, keys, strict=True)
        )
        renamed = plan.model_copy(update={"outputs": outputs})
        bound = bind_slice(renamed, self.read.slice, role, ordinal)
        labels = {old.key: key for old, key in zip(plan.outputs, keys, strict=True)}
        read = replace(
            self.read,
            fields=tuple((key,) for key in keys),
            members=[
                {labels[k]: v for k, v in row.items()} for row in self.read.members
            ],
        )
        descriptor = bound.descriptor.model_copy(
            update={"coverage": self.descriptor.coverage}
        )
        return Result(bound, descriptor, read)

    def source_dependencies(self):
        """按段保留输入资格依赖。不同来源的隐藏条件不能相互传播。"""
        values = self.bound.value_paths | self.bound.operands
        for logical, part in segments(self.read.slice):
            paths = values | {c.path for c in part.scope.conditions}
            if not part.contributors:
                yield logical, part, paths
            else:
                for src in part.contributors:
                    yield logical, src, frozenset(src.paths(paths))


def _field(model: DataDescriptor, path: Path) -> FieldSpec:
    fields = model.fields
    required = True
    for part in path:
        if fields is None:
            raise CalculationError("unsupported_path")
        if part not in fields:
            raise CalculationError("unknown_field")
        node = fields[part]
        # 父对象缺失或为 null 时，子路径不存在。直接取父项仍保留其 null。
        present = required and node.required
        required = present and not node.nullable
        fields = node.value.fields if isinstance(node.value, Record) else None
    return node.model_copy(update={"required": present})


def _sum(left: FieldSpec, right: FieldSpec) -> FieldSpec:
    a, b = left.value, right.value
    if not isinstance(a, DecimalType) or not isinstance(b, DecimalType):
        raise CalculationError("decimal_required")
    if not a.dimension or a.dimension != b.dimension or not a.unit or a.unit != b.unit:
        raise CalculationError("incompatible_measure")
    if not (a.additive and b.additive):
        raise CalculationError("additivity_unproven")
    scale = max(a.scale, b.scale)
    precision = max(a.precision - a.scale, b.precision - b.scale) + scale + 1
    if precision > MAX_ADDITION_PRECISION:
        raise CalculationError("unsupported_precision")
    return FieldSpec(
        value=DecimalType(
            type="decimal",
            dimension=a.dimension,
            unit=a.unit,
            additive=True,
            precision=precision,
            scale=scale,
        ),
        required=left.required and right.required,
        nullable=left.nullable or right.nullable,
    )


def can_add(node: FieldSpec) -> bool:
    try:
        _sum(node, node)
    except CalculationError:
        return False
    return True


def supports_distinct(value) -> bool:
    return not isinstance(value, (Record, Array)) and (
        not isinstance(value, DecimalType) or value.scale <= MAX_DISTINCT_SCALE
    )


def operations(model: DataDescriptor, project, expression):
    """从原始模型验证整对象及整数组，不能把裁剪后的结构误当成全量。"""
    projections = []
    operands = []
    scalar = []

    def visit(fields, parent):
        for k, node in fields.items():
            path = (*parent, k)
            value = node.value
            if project.issuperset(leaf_paths(value, path)):
                projections.append(path)
                if supports_distinct(value):
                    scalar.append(path)
            if isinstance(value, Record):
                visit(value.fields, path)
            if path in expression and can_add(node):
                operands.append(path)

    visit(model.fields, ())
    return {
        "project": projections,
        "add": operands,
        "distinct": scalar,
    }


def infer_output(
    source: Input, plan: Plan, internal: tuple[Predicate, ...] = ()
) -> Bound:
    model = source.descriptor
    conditions = (*internal, plan.predicate) if plan.predicate else internal
    for condition in conditions:
        try:
            condition.bind(model)
        except (ValueError, TypeError, KeyError) as exc:
            raise CalculationError("invalid_predicate") from exc
    fields = {}
    origins = {}
    renames = {}
    for out in plan.outputs:
        left = _field(model, out.path)
        if out.add:
            fields[out.key] = _sum(left, _field(model, out.add))
            origins[out.key] = (out.path, out.add)
        else:
            fields[out.key] = left
            origins[out.key] = tuple(leaf_paths(left.value, out.path))
            for path in origins[out.key]:
                renames.setdefault(path, (out.key, *path[len(out.path) :]))
        if plan.distinct and not supports_distinct(fields[out.key].value):
            raise CalculationError(
                "unsupported_precision"
                if isinstance(fields[out.key].value, DecimalType)
                else "compound_distinct"
            )
    key = (
        tuple(renames[p] for p in model.key)
        if all(p in renames for p in model.key)
        else ()
    )
    properties = {
        "key": ("preserved" if key else "lost") if model.key else "unknown",
        "multiplicity": "rederived" if plan.distinct else "preserved",
        "grain": "preserved",
        "order": "preserved" if model.ordered else "unknown",
        "coverage": "unknown",
    }
    if plan.distinct and not key:
        properties["grain"] = "rederived"
        if all(f.required and not f.nullable for f in fields.values()):
            key = tuple((k,) for k in fields)
            properties["key"] = "rederived"
    descriptor = DataDescriptor(
        fields=fields,
        ordered=model.ordered,
        key=key,
        grain="distinct_tuple" if properties["grain"] == "rederived" else model.grain,
    )
    return Bound(
        source,
        plan,
        descriptor,
        origins,
        frozenset(c.path for c in conditions),
        properties,
    )


def bind_inputs(
    plan: Plan, inputs: tuple[Input, ...], internal: tuple[Predicate, ...] = ()
) -> tuple[Bound, ...]:
    """各输入独立绑定。相同提交不等于相同角色，本阶段没有跨输入算子。"""
    if (
        not inputs
        or len({(i.role, i.ordinal) for i in inputs}) != len(inputs)
        or any(not i.role or i.ordinal < 0 for i in inputs)
    ):
        raise CalculationError("invalid_input_role")
    return tuple(infer_output(i, plan, internal) for i in inputs)


def bind_slice(plan: Plan, fixed: FixedSlice, role: str, ordinal: int) -> Bound:
    """一个切面占一个角色位。隐藏条件只汇总依赖，执行时各自限定本段。"""
    if plan.predicate != fixed.predicate:
        raise CalculationError("incompatible_predicate")
    submission = fixed.submission if isinstance(fixed, SourceSlice) else None
    source = Input(
        role,
        ordinal,
        submission,
        fixed.model.revision,
        fixed.descriptor,
        None if isinstance(fixed, SourceSlice) else fixed.content,
    )
    internal = tuple(c for part in fixed.parts for c in part.scope.internal)
    (bound,) = bind_inputs(plan, (source,), internal)
    return bound
