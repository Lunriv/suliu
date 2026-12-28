"""M01 变化来件只验证声明和操作。完整记录约束在应用差异后再次生效。"""

from copy import deepcopy
from datetime import datetime
from typing import Annotated, Any, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BeforeValidator,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    model_validator,
)

from .descriptor import (
    ChangeAction,
    ChangePolicy,
    DataDescriptor,
    Instant,
    Name,
    Path,
    Spec,
    integer_value,
)
from .validation import Issue, ShapeResult, scalar_value, validate_shape

TimePoint = Annotated[
    AwareDatetime,
    BeforeValidator(
        lambda v: (
            scalar_value(Instant(type="instant", precision=6), v)
            if not isinstance(v, datetime)
            else v
        )
    ),
]


Index = Annotated[
    StrictInt,
    Field(ge=0, le=2**63 - 1),
    BeforeValidator(integer_value, json_schema_input_type=int | str),
]


class SourceRef(Spec):
    """同来源、代次和源键内按修订号递增。修改或移除须给出前修订。"""

    source_key: Name
    revision: Index
    previous_revision: Index | None = None


class Occurrence(Spec):
    """baseContent 指定版本内从零开始的逻辑位置。"""

    position: Index


class Change(Spec):
    """scopeKey 选择已登记分区。按成员顺序提供引用。完整替换须同时提供 complete、validFrom 和 expectedCount。"""

    action: ChangeAction
    generation: Name
    scope_key: Name | None = None
    base_content: UUID | None = None
    valid_from: Name | None = None
    valid_until: Name | None = None
    complete: StrictBool = False
    references: tuple[SourceRef | Occurrence, ...] = ()

    @model_validator(mode="after")
    def interval(self) -> Self:
        clock = Instant(type="instant", precision=6)
        start = scalar_value(clock, self.valid_from)
        end = scalar_value(clock, self.valid_until)
        if end and (not start or end <= start):
            raise ValueError("invalid valid interval")
        if self.complete and self.action != "replace":
            raise ValueError("completion requires replacement")
        return self

    def matches(self, policy: ChangePolicy, count: int):
        if self.action not in policy.actions:
            return False
        if policy.identity == "source_key":
            return len(self.references) == count and all(
                isinstance(r, SourceRef) for r in self.references
            )
        if self.action in ("patch", "remove"):
            return len(self.references) == count and all(
                isinstance(r, Occurrence) for r in self.references
            )
        return not self.references


class SetField(Spec):
    path: Path
    value: Any


class DropField(Spec):
    path: Path
    remove: StrictBool

    @model_validator(mode="after")
    def explicit(self) -> Self:
        if not self.remove:
            raise ValueError("remove must be true")
        return self


def edits(row):
    return tuple(
        (DropField if "remove" in item else SetField).model_validate(item)
        for item in row
    )


def validate_changes(
    model: DataDescriptor, policy: ChangePolicy, change: Change, members: list
) -> ShapeResult:
    if change.action in ("append", "replace"):
        return validate_shape(model, members)
    result = ShapeResult()
    for i, row in enumerate(members):
        if change.action == "remove":
            if row != {}:
                result.conflicts.append(Issue(i, (), "remove_has_payload"))
            else:
                result.valid.append(i)
            continue
        if (
            not isinstance(row, list)
            or not row
            or not all(isinstance(item, dict) for item in row)
        ):
            result.conflicts.append(Issue(i, (), "invalid_patch"))
            continue
        try:
            operations = edits(row)
        except ValidationError:
            result.conflicts.append(Issue(i, (), "invalid_edit"))
            continue
        paths = set()
        for op in sorted(operations, key=lambda x: len(x.path)):
            path = op.path
            if path not in policy.writable:
                result.conflicts.append(Issue(i, path, "field_not_writable"))
                break
            if any(path[:n] in paths for n in range(1, len(path) + 1)):
                result.conflicts.append(Issue(i, path, "overlapping_edits"))
                break
            paths.add(path)
            field = model.field(path)
            if isinstance(op, DropField):
                if field.required:
                    result.conflicts.append(Issue(i, path, "required"))
                    break
            else:
                # 只校验被赋值的子树，不放宽完整模型上的必填和键约束。
                subtree = DataDescriptor(
                    fields={path[-1]: field}, grain=model.grain, ordered=False
                )
                checked = validate_shape(subtree, [{path[-1]: op.value}])
                if checked.conflicts or checked.unknown:
                    for issues, out in (
                        (checked.conflicts, result.conflicts),
                        (checked.unknown, result.unknown),
                    ):
                        out.extend(
                            Issue(i, (*path[:-1], *issue.path), issue.reason)
                            for issue in issues
                        )
                    break
        else:
            result.valid.append(i)
    return result


def apply_patch(model: DataDescriptor, before: dict, row):
    candidate = deepcopy(before)
    paths = []
    for edit in edits(row):
        parent = candidate
        for key in edit.path[:-1]:
            parent = parent.get(key)
            if not isinstance(parent, dict):
                raise TypeError("missing_parent")
        key = edit.path[-1]
        if isinstance(edit, DropField):
            parent.pop(key, None)
        else:
            parent[key] = edit.value
        paths.append(edit.path)
    if not validate_shape(model, [candidate]).valid:
        raise ValueError("invalid_result")
    return candidate, tuple(paths)
