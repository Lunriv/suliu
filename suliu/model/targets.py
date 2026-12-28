"""U03 与授权范围共用的逻辑目标。实际内容和采用由应用用例在本次事务内固定。"""

from typing import Literal, Self
from uuid import UUID

from pydantic import Field, StrictInt, model_validator

from .changes import TimePoint
from .descriptor import Name, Path, Spec


class Mask(Spec):
    """redact 只将完整文本替换为 ***，省略 scale。round 只降低定点数精度，必填比原标度小的 scale，中点取偶。两者保留缺席和显式空。"""

    path: Path
    method: Literal["redact", "round"]
    scale: StrictInt | None = Field(None, ge=0, le=1000)

    @model_validator(mode="after")
    def check_scale(self) -> Self:
        if (self.method == "round") != (self.scale is not None):
            raise ValueError("mask_scale")
        return self


class Reference(Spec):
    kind: Literal["source_slice"]
    ref: UUID


class Current(Spec):
    kind: Literal["dataset"]
    ref: UUID
    scope_key: Name | None = None
    selections: tuple[UUID, ...] | None = None
    valid_at: TimePoint | None = Field(
        None,
        description="有效时点，带时区，最多六位小数。单独给出时按目标当前采用范围重述。",
    )
    known_at: TimePoint | None = Field(
        None,
        description="目标获知截止，取此时或此前最后采用。省略有效时点时读取当时整个选定版。",
    )


class Content(Spec):
    kind: Literal["content"]
    ref: UUID
    dataset: UUID
