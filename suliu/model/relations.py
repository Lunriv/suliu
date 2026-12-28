"""有向组合的共同语言。实际动作由计算式推导，约定不能替代两端的允许决定。"""

from typing import Literal, Self
from uuid import UUID

from pydantic import Field, StrictBool, StrictInt, model_validator

from .changes import TimePoint
from .descriptor import Name, Path, Spec
from .targets import Content, Current, Reference


class RelationInput(Spec):
    domain: Name
    role: Name
    ordinal: StrictInt = Field(ge=0, le=2**63 - 1)
    target: Reference | Current | Content
    revision: UUID
    keys: tuple[Path, ...] = ()
    projection: tuple[Path, ...] = ()

    @model_validator(mode="after")
    def fixed_selection(self) -> Self:
        if isinstance(self.target, Current) and not self.target.selections:
            raise ValueError("selection required")
        if len(set(self.projection)) != len(self.projection):
            raise ValueError("duplicate field")
        return self


class Conversion(Spec):
    rule: Name
    operation: Name = Field(
        description="已批准的 casefold、strip、utc 或有向非零十进制倍率。"
    )


class Allocation(Spec):
    """分摊约定随实际值、权重和方向一并核实。"""

    rule: Name
    value: Path
    weight: Path
    allow_remainder: StrictBool = False


class Combination(Spec):
    """输入按提供者、使用者排列。只有关联或原来的等值准入检查需要匹配条件。"""

    mapping: UUID | None = None
    inputs: tuple[RelationInput, RelationInput]
    operation: Literal["equality", "join", "condition", "value"]
    target_grain: Name
    scope_key: Name | None = None
    how: Literal["inner", "left", "semi", "anti"] | None = None
    identity: StrictBool = False
    conversions: tuple[Conversion, ...] = ()
    allocations: tuple[Allocation, ...] = ()

    @model_validator(mode="after")
    def paired(self) -> Self:
        a, b = self.inputs
        if (a.role, a.ordinal) == (b.role, b.ordinal) or len(a.keys) != len(b.keys):
            raise ValueError("invalid roles or keys")
        if self.operation == "equality" and not (
            self.mapping
            and a.keys
            and a.projection
            and b.projection
            and a.role != b.role
        ):
            raise ValueError("mapping,keys and projection required")
        if self.operation == "join":
            if (
                not self.how
                or (not a.keys and not self.identity)
                or (a.domain != b.domain and not self.mapping)
            ):
                raise ValueError("explicit matching required")
            if self.identity and not self.scope_key:
                raise ValueError("identity scope required")
            if len({c.rule for c in self.conversions}) != len(self.conversions):
                raise ValueError("duplicate conversion")
        elif self.how or self.identity or self.allocations or self.conversions:
            raise ValueError("unexpected matching options")
        if self.operation in ("condition", "value") and (self.mapping or a.keys):
            raise ValueError("unexpected matching keys")
        return self


class UseOfRelation(Spec):
    combination: Combination
    valid_at: TimePoint

    @model_validator(mode="after")
    def executable(self) -> Self:
        if self.combination.operation == "equality":
            raise ValueError("explicit operation required")
        return self
