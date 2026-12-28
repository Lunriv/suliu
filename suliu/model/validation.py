"""按已声明的描述核对一批成员，不改写输入或推断集合性质。"""

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Self

from pydantic import StrictBool, StrictInt, model_validator

from .descriptor import (
    Array,
    DataDescriptor,
    DecimalType,
    Enumeration,
    Instant,
    Integer,
    Path,
    Record,
    Spec,
    Value,
    integer_value,
)

MISSING = object()


class Predicate(Spec):
    path: Path
    op: Literal["eq", "lt", "le", "gt", "ge", "missing", "null"] = "eq"
    value: str | StrictBool | StrictInt | None = None

    @model_validator(mode="after")
    def check_argument(self) -> Self:
        if (self.op in ("missing", "null")) != (self.value is None):
            raise ValueError("predicate_argument")
        return self

    @property
    def key(self):
        return self.path, self.op, type(self.value), self.value

    def accepts(self, requested: "Predicate") -> bool:
        # 已核的整数允许通过公开的十进制字符串无损提交，文本条件不接受反向转换。
        if type(self.value) is int and isinstance(requested.value, str):
            return (
                self.path == requested.path
                and self.op == requested.op
                and str(self.value) == requested.value
            )
        return self.key == requested.key

    def bind(self, model: DataDescriptor):
        fields = model.fields
        for key in self.path:
            node = fields[key]
            fields = node.value.fields if isinstance(node.value, Record) else {}
        if isinstance(node.value, (Record, Array)):
            raise TypeError("unsupported_comparison")
        if self.op in ("lt", "le", "gt", "ge") and node.value.type not in (
            "integer",
            "decimal",
            "date",
            "instant",
        ):
            raise ValueError("unsupported_range")
        return scalar_value(node.value, self.value)


def scalar_value(spec: Value, raw: object):
    """同一声明下的精确比较值。原始小数位与时区偏移仍留在原值中。"""
    if raw is MISSING or raw is None:
        return raw
    if isinstance(spec, Integer):
        raw = integer_value(raw)
        if not spec.minimum <= raw <= spec.maximum:
            raise ValueError("integer_range")
        return raw
    if isinstance(spec, DecimalType):
        if not isinstance(raw, (Decimal, int, str)) or isinstance(raw, bool):
            raise TypeError("decimal")
        if isinstance(raw, str) and not re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", raw):
            raise ValueError("decimal")
        try:
            number = Decimal(raw)
        except InvalidOperation:
            raise ValueError("decimal") from None
        if not number.is_finite() or number.as_tuple().exponent < -spec.scale:
            raise ValueError("decimal_scale")
        if number and number.adjusted() >= spec.precision - spec.scale:
            raise ValueError("decimal_precision")
        return number
    if isinstance(spec, Instant):
        if not isinstance(raw, str) or not (
            match := re.fullmatch(
                r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.([0-9]+))?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
                raw,
            )
        ):
            raise ValueError("instant")
        if len(match[1] or "") > spec.precision:
            raise ValueError("instant_precision")
        try:
            return datetime.fromisoformat(raw).astimezone(UTC)
        except (ValueError, OverflowError):
            raise ValueError("instant") from None
    if isinstance(spec, Enumeration):
        if raw not in spec.values:
            raise ValueError("enum")
        return raw
    if spec.type == "boolean" and type(raw) is bool:
        return raw
    if spec.type == "text" and isinstance(raw, str):
        return raw
    if spec.type == "date" and isinstance(raw, str):
        try:
            day = date.fromisoformat(raw)
            if day.isoformat() == raw:
                return day
        except ValueError:
            pass
    raise ValueError(spec.type)


@dataclass(frozen=True)
class Issue:
    member: int
    path: tuple[str | int, ...]
    reason: str


@dataclass
class ShapeResult:
    valid: list[int] = field(default_factory=list)
    conflicts: list[Issue] = field(default_factory=list)
    unknown: list[Issue] = field(default_factory=list)


def validate_shape(descriptor: DataDescriptor, members: list[Any]) -> ShapeResult:
    result = ShapeResult()
    seen = {}
    rejected = set()
    keys = set(descriptor.key)

    def conflict(index, path, reason):
        result.conflicts.append(Issue(index, path, reason))
        rejected.add(index)

    def record(fields, row, path):
        if not isinstance(row, dict):
            conflict(i, path, "object")
            return
        for name in row:
            if name not in fields:
                result.unknown.append(Issue(i, (*path, name), "unknown_field"))
                rejected.add(i)
        for name, spec in fields.items():
            child = (*path, name)
            if name not in row:
                if spec.required:
                    conflict(i, child, "required")
            else:
                check(spec.value, row[name], child, spec.nullable)

    def check(spec, raw, path, nullable):
        if raw is None:
            if not nullable:
                conflict(i, path, "null")
        elif isinstance(spec, Record):
            record(spec.fields, raw, path)
        elif isinstance(spec, Array):
            if not isinstance(raw, list):
                conflict(i, path, "array")
                return
            for pos, item in enumerate(raw):
                check(spec.items, item, (*path, pos), spec.item_nullable)
        else:
            try:
                value = scalar_value(spec, raw)
            except (ValueError, TypeError) as error:
                conflict(i, path, str(error))
            else:
                if path in keys:
                    parts[path] = value

    for i, row in enumerate(members):
        parts = {}
        record(descriptor.fields, row, ())
        if keys and len(parts) == len(keys):
            key = tuple(parts[path] for path in descriptor.key)
            seen.setdefault(key, []).append(i)
    for indices in seen.values():
        if len(indices) > 1:
            for index in indices:
                for path in descriptor.key:
                    conflict(index, path, "duplicate_key")
    result.valid = [index for index in range(len(members)) if index not in rejected]
    return result
