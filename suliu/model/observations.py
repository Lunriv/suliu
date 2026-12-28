"""外部结构声明与试配。只有已签发的模型修订能决定实际数据的解释。"""

from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictBool, StrictInt, model_validator

from .descriptor import DataDescriptor, Name, Path, Spec, leaf_paths

type NativeKind = Literal[
    "text",
    "enum",
    "boolean",
    "integer",
    "decimal",
    "date",
    "instant",
    "object",
    "array",
]
type Coverage = Literal["complete", "partial", "unknown"]


class ObservedField(Spec):
    path: Path
    native_type: Name
    type: NativeKind | None = None
    native_id: Name | None = None
    label: Name | None = None
    meaning: Name | None = None
    unit: Name | None = None
    dimension: Name | None = None
    nullable: StrictBool | None = None
    precision: StrictInt | None = Field(None, ge=0)
    scale: StrictInt | None = None

    @property
    def identity(self):
        return self.native_id if self.native_id is not None else self.path


class SchemaObservation(Spec):
    namespace: Name
    object_key: Name
    kind: Name
    observed_at: AwareDatetime
    coverage: Coverage
    fields: tuple[ObservedField, ...]
    native_id: Name | None = None
    limitations: tuple[Name, ...] = ()

    @model_validator(mode="after")
    def unique_fields(self) -> Self:
        if len({f.path for f in self.fields}) != len(self.fields) or len(
            {f.identity for f in self.fields}
        ) != len(self.fields):
            raise ValueError("ambiguous observed field")
        return self

    @property
    def identity(self):
        return (
            self.namespace,
            self.kind,
            self.native_id,
            (None if self.native_id else self.object_key),
        )


class FieldMapping(Spec):
    observation_ref: UUID
    path: Path
    target: Path


class ObservationChange(Spec):
    path: Path
    change: Literal[
        "added", "removed", "changed", "renamed", "unobserved", "newly_observed"
    ]
    before: ObservedField | None = None
    after: ObservedField | None = None


def changes(previous: SchemaObservation, current: SchemaObservation):
    shared = {f.native_id for f in previous.fields if f.native_id}.intersection(
        f.native_id for f in current.fields
    )

    def key(field):
        # 仅当两端都提供同一稳定身份时才能识别改名。补录身份也要保留原路径。
        return field.native_id if field.native_id in shared else field.path

    old = {key(f): f for f in previous.fields}
    for field in current.fields:
        original = old.pop(key(field), None)
        if original is None:
            kind = "added" if previous.coverage == "complete" else "newly_observed"
        elif original.path != field.path:
            kind = "renamed"
        elif original != field:
            kind = "changed"
        else:
            continue
        yield ObservationChange(
            path=field.path, change=kind, before=original, after=field
        )
    missing = "removed" if current.coverage == "complete" else "unobserved"
    for original in old.values():
        yield ObservationChange(path=original.path, change=missing, before=original)


class Correspondence(Spec):
    path: Path
    target: Path | None = None
    status: Literal["compatible", "review", "unmapped"]


def suggest(observation: SchemaObservation, model: DataDescriptor):
    """同路径仅产生候选。即使已观察属性一致也不能替代定向兼容性检查。"""
    remaining = {
        path
        for name, field in model.fields.items()
        for path in leaf_paths(field.value, (name,))
    }
    proposals = []
    for field in observation.fields:
        path = field.path
        try:
            target = model.field(path)
        except KeyError:
            proposals.append(Correspondence(path=path, status="unmapped"))
            continue
        remaining.discard(path)
        # 不用名义类型猜测整数上下界、枚举字典或复合字段的完整结构。
        known = field.type in {"text", "date", "boolean"} or (
            field.type in {"decimal", "instant"}
            and field.precision == getattr(target.value, "precision", None)
            and field.scale == getattr(target.value, "scale", None)
        )
        match = (
            known
            and field.type == target.value.type
            and field.meaning == target.meaning
            and field.unit == getattr(target.value, "unit", None)
            and field.dimension == getattr(target.value, "dimension", None)
            and (target.nullable or field.nullable is False)
        )
        proposals.append(
            Correspondence(
                path=path, target=path, status="compatible" if match else "review"
            )
        )
    return proposals, sorted(remaining)
