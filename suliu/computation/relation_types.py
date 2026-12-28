"""M04 有界关系算子的局部契约。成员位置只在本次输入中有效。"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from json import dumps
from time import monotonic
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, StrictBool, StrictInt, model_validator

from ..model.descriptor import (
    Array,
    DataDescriptor,
    FieldSpec,
    Name,
    Path,
    Record,
    Spec,
    leaf_paths,
)
from ..model.mapping import MappingResolution
from ..model.relations import Allocation
from ..model.validation import MISSING, Predicate, scalar_value
from .plan import MAX_ADDITION_PRECISION, CalculationError, _field
from .refs import LogicError, Source

Rows = Sequence[dict]
Side = Literal["left", "right"]
Rounding = Literal["exact", "half_even"]
MAX_COUNT = 2**63 - 1


class Column(Spec):
    key: Name
    path: Path


class JoinField(Column):
    side: Side


class JoinKey(Spec):
    left: Path
    right: Path


class _Node(Spec):
    key: Name
    port: Name
    require_complete: StrictBool = True

    @model_validator(mode="after")
    def unique_fields(self) -> Self:
        if len(set(self.fields)) != len(self.fields):
            raise ValueError("duplicate_output_key")
        return self


class Join(_Node):
    left: Source
    right: Source
    how: Literal["inner", "left", "semi", "anti"]
    on: tuple[JoinKey, ...] = ()
    identity: StrictBool = False
    mapping: UUID | None = None
    outputs: tuple[JoinField, ...] = Field(min_length=1)

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(o.key for o in self.outputs)

    @model_validator(mode="after")
    def join_shape(self) -> Self:
        if self.left == self.right:
            raise ValueError("distinct_roles_required")
        if not self.on and not self.identity:
            raise ValueError("match_condition_required")
        if len(set(self.on)) != len(self.on):
            raise ValueError("duplicate_match_condition")
        if self.how in ("semi", "anti") and any(
            o.side == "right" for o in self.outputs
        ):
            raise ValueError("existence_has_no_right_projection")
        return self


class Measure(Spec):
    key: Name
    op: Literal[
        "count", "count_distinct", "sum", "min", "max", "avg", "weighted_avg", "ratio"
    ]
    path: Path | None = None
    where: Predicate | None = None
    required_groups: tuple[Path, ...] = ()
    basis: Literal["row", "pair", "base", "source_object", "entity"] | None = Field(
        None,
        description="source_object 按来源稳定成员，关联后以左侧为基准。entity 还须有直接确认的实体对应，空补不能参与。",
    )
    allocation: Allocation | None = None
    weight: Path | None = None
    denominator: Path | None = Field(
        None,
        description="ratio 的同量纲分母，或 avg 使用的同一上游分组端的有效计数。后者以 path 指向配对总和。",
    )
    denominator_where: Predicate | None = None
    scale: StrictInt | None = Field(None, ge=0, le=MAX_ADDITION_PRECISION)
    rounding: Rounding = "exact"

    @model_validator(mode="after")
    def measure_shape(self) -> Self:
        if self.op != "count" and not self.path:
            raise ValueError("measure_value_required")
        if (self.op == "weighted_avg") != bool(self.weight):
            raise ValueError("weight_required_only_for_weighted_avg")
        if (
            self.op == "ratio"
            and not self.denominator
            or self.denominator
            and self.op not in ("ratio", "avg")
            or self.denominator_where
            and self.op != "ratio"
        ):
            raise ValueError("invalid_denominator")
        if self.allocation and (
            self.op != "sum"
            or self.basis != "pair"
            or self.path != self.allocation.value
        ):
            raise ValueError("invalid_allocation")
        if self.op not in ("avg", "weighted_avg", "ratio") and (
            self.scale is not None or self.rounding != "exact"
        ):
            raise ValueError("unexpected_rounding")
        if self.rounding != "exact" and self.scale is None:
            raise ValueError("rounding_scale_required")
        return self


class Aggregate(_Node):
    source: Source
    groups: tuple[Column, ...] = ()
    measures: tuple[Measure, ...] = Field(min_length=1)
    scalar: StrictBool = False

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(o.key for o in (*self.groups, *self.measures))

    @model_validator(mode="after")
    def scalar_shape(self) -> Self:
        if self.scalar and (self.groups or len(self.measures) != 1):
            raise ValueError("scalar_requires_one_global_measure")
        return self


class Order(Spec):
    path: Path
    descending: StrictBool = False
    missing: Literal["first", "last"] = "last"
    nulls: Literal["first", "last"] = "last"
    collation: Literal["codepoint"] = "codepoint"


class Frame(Spec):
    """相对于当前项，负数为之前。时间轴按 UTC 秒，日期按日，数值按原单位。"""

    mode: Literal["rows", "range"]
    start: StrictInt | str | None = None
    end: StrictInt | str | None = 0
    start_inclusive: StrictBool = True
    end_inclusive: StrictBool = True


class WindowFunction(Spec):
    key: Name
    op: Literal[
        "row_number",
        "rank",
        "dense_rank",
        "lag",
        "lead",
        "count",
        "sum",
        "min",
        "max",
        "avg",
    ]
    path: Path | None = None
    offset: StrictInt | None = Field(None, ge=1, le=MAX_COUNT)
    frame: Frame | None = None
    scale: StrictInt | None = Field(None, ge=0, le=MAX_ADDITION_PRECISION)
    rounding: Rounding = "exact"

    @model_validator(mode="after")
    def function_shape(self) -> Self:
        rank = self.op in ("row_number", "rank", "dense_rank")
        shift = self.op in ("lag", "lead")
        if self.op != "count" and rank == bool(self.path):
            raise ValueError("invalid_window_operand")
        if not shift and self.offset is not None:
            raise ValueError("unexpected_offset")
        if (rank or shift) == bool(self.frame):
            raise ValueError("invalid_window_frame")
        if self.op != "avg" and (self.scale is not None or self.rounding != "exact"):
            raise ValueError("unexpected_rounding")
        if self.rounding != "exact" and self.scale is None:
            raise ValueError("rounding_scale_required")
        return self


class Window(_Node):
    source: Source
    outputs: tuple[Column, ...] = ()
    partition_by: tuple[Path, ...] = ()
    order_by: tuple[Order, ...] = Field(min_length=1)
    tie_break: tuple[Order, ...] = ()
    functions: tuple[WindowFunction, ...] = ()
    top_k: StrictInt | None = Field(None, ge=0, le=MAX_COUNT)
    with_ties: StrictBool = False
    return_order: Literal["window", "input"] = "window"

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(o.key for o in (*self.outputs, *self.functions))

    @model_validator(mode="after")
    def window_shape(self) -> Self:
        if not self.fields:
            raise ValueError("output_required")
        if self.with_ties and self.top_k is None:
            raise ValueError("top_k_required")
        keys = [o.path for o in (*self.order_by, *self.tie_break)]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate_order_key")
        return self


Relation = Join | Aggregate | Window


@dataclass(frozen=True)
class Demand:
    source: Source
    values: frozenset[Path]
    controls: frozenset[Path]


@dataclass(frozen=True)
class Bound:
    node: Relation
    inputs: tuple[DataDescriptor, ...]
    descriptor: DataDescriptor
    demands: tuple[Demand, ...]
    mapping: MappingResolution | None = None


@dataclass(frozen=True, slots=True)
class Origin:
    input: int
    row: int
    values: frozenset[Path] = frozenset()
    controls: frozenset[Path] = frozenset()


@dataclass(frozen=True)
class Result:
    bound: Bound
    descriptor: DataDescriptor
    rows: list[dict]
    origins: tuple[tuple[Origin, ...], ...]
    work: int
    evidence: dict

    @property
    def demands(self):
        return self.bound.demands

    def explain(self) -> dict:
        """内部核验依据。分母、身份、未入选范围与排序均需另核披露。"""
        node = self.bound.node
        complete = self.descriptor.coverage == "complete"
        form = "replace_range" if complete else "snapshot"
        if isinstance(node, Aggregate) and complete:
            if not node.groups:
                form = "replace_value"
            elif self.descriptor.key:
                form = "keyed"
        return {
            "coverage": self.descriptor.coverage,
            "inputs": [d.coverage for d in self.bound.inputs],
            "changes": {
                "form": form,
                "key": self.descriptor.key if form == "keyed" else (),
                "appendOnly": False,
            },
            "impact": [
                {"input": i, "values": sorted(d.values), "controls": sorted(d.controls)}
                for i, d in enumerate(self.demands)
            ],
            "work": self.work,
            **self.evidence,
        }

    def affected(
        self,
        input_index: int,
        positions: Iterable[int],
        paths: Iterable[Path] | None = None,
    ) -> dict:
        """返回本批需复核的结果位置和输入范围。改键分别查前后两批，不跨批拼接行号。"""
        if not 0 <= input_index < len(self.demands):
            raise LogicError("invalid_input", (input_index,))
        changed = set(positions)
        if isinstance(self.bound.node, Join):
            size = len(self.evidence["matching"]["keyClasses"][input_index])
        elif isinstance(self.bound.node, Window):
            size = sum(
                len(p["candidates"]) for p in self.evidence["windows"]["partitions"]
            )
        else:
            size = self.evidence["population"]
        if any(i < 0 or i >= size for i in changed):
            raise LogicError("invalid_member_position", (input_index,))
        fields = None if paths is None else tuple(tuple(p) for p in paths)

        def touches(used):
            return fields is None or any(
                p[: len(q)] == q or q[: len(p)] == p for p in fields for q in used
            )

        scope = [set() for _ in self.demands]
        rows = {
            j
            for j, uses in enumerate(self.origins)
            if any(
                o.input == input_index
                and o.row in changed
                and touches(o.values | o.controls)
                for o in uses
            )
        }
        # 影响可能来自此前未被选中的候选。此时只看实际贡献不足以判断。
        if touches(self.demands[input_index].controls):
            scope[input_index].update(changed)
            if isinstance(self.bound.node, Join):
                classes = self.evidence["matching"]["keyClasses"]
                keys = {
                    c
                    for i, c in enumerate(classes[input_index])
                    if i in changed and c is not None
                }
                other = 1 - input_index
                scope[other].update(
                    i for i, key in enumerate(classes[other]) if key in keys
                )
                rows.update(
                    j for j, uses in enumerate(self.origins) if uses[0].row in scope[0]
                )
            elif isinstance(self.bound.node, Window):
                windows = self.evidence["windows"]
                parts = set()
                for i, part in enumerate(windows["partitions"]):
                    if not changed.isdisjoint(part["candidates"]):
                        parts.add(i)
                        scope[0].update(part["candidates"])
                rows.update(
                    i
                    for i, row in enumerate(windows["rows"])
                    if row["partition"] in parts
                )
        for j in rows:
            for use in self.origins[j]:
                scope[use.input].add(use.row)
        return {"rows": sorted(rows), "inputs": [sorted(ids) for ids in scope]}


@dataclass
class Budget:
    max_rows: int
    max_work: int
    work: int = 0
    remaining_bytes: int | None = None
    deadline: float | None = None

    @classmethod
    def start(cls, settings):
        return cls(
            settings.max_members,
            settings.max_calculation_work,
            remaining_bytes=settings.max_calculation_bytes,
            deadline=monotonic() + settings.calculation_timeout_ms / 1000,
        )

    def consume_bytes(self, amount):
        if self.remaining_bytes is not None:
            if amount > self.remaining_bytes:
                raise LogicError("calculation_byte_limit", ())
            self.remaining_bytes -= amount

    def emit(self, row):
        # 计入实际形成的中间行，后续聚合或响应截取不能抵销已经发生的展开。
        if self.remaining_bytes is not None:
            self.consume_bytes(
                len(
                    dumps(
                        row, ensure_ascii=False, default=str, separators=(",", ":")
                    ).encode()
                )
            )

    def check_rows(self, size: int):
        if size > self.max_rows:
            raise LogicError("intermediate_limit", ())

    def spend(self, amount: int = 1):
        if self.deadline is not None and monotonic() >= self.deadline:
            raise LogicError("calculation_timeout", ())
        if self.work + amount > self.max_work:
            raise LogicError("work_limit", ())
        self.work += amount


def field(model: DataDescriptor, path: Path, *, scalar=False) -> FieldSpec:
    try:
        spec = _field(model, path)
    except CalculationError as exc:
        raise LogicError(str(exc), path) from None
    if scalar and isinstance(spec.value, (Array, Record)):
        raise LogicError("scalar_required", path)
    return spec


def raw(row: dict, path: Path):
    value = row
    for name in path:
        if not isinstance(value, dict) or name not in value:
            return MISSING
        value = value[name]
    return value


def value(model: DataDescriptor, row: dict, path: Path):
    operand = raw(row, path)
    if operand is MISSING and field(model, path).required:
        raise LogicError("required", path)
    if operand is None and not model.field(path).nullable:
        raise LogicError("null", path)
    try:
        return scalar_value(model.field(path).value, operand)
    except (TypeError, ValueError) as exc:
        raise LogicError(str(exc), path) from None


def project(output: dict, key: str, data):
    if data is not MISSING:
        output[key] = data


def projected_key(model: DataDescriptor, outputs: Sequence[Column]):
    names = {}
    for col in outputs:
        for path in leaf_paths(model.field(col.path).value, col.path):
            names.setdefault(path, (col.key, *path[len(col.path) :]))
    if all(path in names for path in model.key):
        return tuple(names[path] for path in model.key)
    return ()


def decimal_text(number: Fraction, scale: int, rounding: Rounding) -> str:
    """只在输出边界舍入。计算不受进程 Decimal 上下文的精度或舍入方式影响。"""
    units, remainder = divmod(abs(number.numerator) * 10**scale, number.denominator)
    if remainder:
        if rounding == "exact":
            raise LogicError("inexact_result", ())
        twice = remainder * 2
        units += twice > number.denominator or (
            twice == number.denominator and units % 2 == 1
        )
    digits = str(units).zfill(scale + 1)
    if scale:
        digits = digits[:-scale] + "." + digits[-scale:]
    return "-" + digits if number < 0 and units else digits
