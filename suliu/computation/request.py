"""可跨请求复用的参数契约。实例、时点和接收方式属于调用。"""

from typing import Literal, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, StrictBool, StrictInt, model_validator

from ..model.changes import TimePoint
from ..model.descriptor import Name, Path, Spec
from ..model.relations import UseOfRelation
from ..model.targets import Content, Current, Reference
from .logic import Alias, Computation
from .refs import InputRef


class ResultRef(Spec):
    kind: Literal["result"]
    ref: UUID


BoundTarget = Reference | Current | Content | ResultRef


class Binding(Spec):
    source: InputRef
    target: BoundTarget
    domain: Name | None = None
    revision: UUID | None = None
    aliases: tuple[Alias, ...] = ()


class AdoptionTarget(Spec):
    dataset: UUID
    scope_key: Name | None = None
    previous: UUID | None
    requirement: UUID
    approval: Literal["inline"] | None = None


class Take(Spec):
    key: Name
    mode: Literal["inline", "reference", "adopt"] = "inline"
    expires_at: AwareDatetime | None = None
    adopt: AdoptionTarget | None = None
    reuse: UUID | None = None
    fields: tuple[Path, ...] = ()
    limit: StrictInt | None = Field(None, ge=0)

    @model_validator(mode="after")
    def result_use(self) -> Self:
        if self.mode == "reference" and self.expires_at is None and not self.reuse:
            raise ValueError("expiry_required")
        if self.mode == "adopt" and not self.adopt:
            raise ValueError("target_required")
        if self.mode != "adopt" and self.adopt:
            raise ValueError("unexpected_target")
        if self.expires_at and (self.mode != "reference" or self.reuse):
            raise ValueError("unexpected_expiry")
        if len(set(self.fields)) != len(self.fields):
            raise ValueError("duplicate_field")
        if self.mode != "inline" and (self.limit is not None or self.fields):
            raise ValueError("direct_projection_required")
        return self


class Horizon(Spec):
    mode: Literal["snapshot", "latest", "common", "bounded"] = "snapshot"
    since: TimePoint | None = None
    until: TimePoint | None = None
    known_at: TimePoint | None = None
    max_age_seconds: StrictInt | None = Field(None, ge=0)
    max_skew_seconds: StrictInt | None = Field(None, ge=0)

    @model_validator(mode="after")
    def time_requirements(self) -> Self:
        if self.mode == "common":
            if (
                not self.since
                or not self.until
                or not self.known_at
                or self.since >= self.until
            ):
                raise ValueError("common_interval_required")
        elif self.since or self.until or self.known_at:
            raise ValueError("unexpected_interval")
        if self.mode == "bounded":
            if self.max_age_seconds is None or self.max_skew_seconds is None:
                raise ValueError("age_and_skew_required")
        elif self.max_age_seconds is not None or self.max_skew_seconds is not None:
            raise ValueError("unexpected_time_limit")
        return self


class Evaluation(Spec):
    definition: Computation | None = None
    revision: UUID | None = None
    inputs: tuple[Binding, ...] = ()
    parameters: dict[Name, str | StrictBool | StrictInt | None] = Field(
        default_factory=dict
    )
    outputs: tuple[Take, ...] = Field(min_length=1)
    consistency: Horizon = Horizon()
    combinations: tuple[UseOfRelation, ...] = ()
    independent: StrictBool = False

    @model_validator(mode="after")
    def unique_inputs_and_outputs(self) -> Self:
        if bool(self.definition) == bool(self.revision):
            raise ValueError("one_computation_required")
        if len({b.source for b in self.inputs}) != len(self.inputs):
            raise ValueError("duplicate_input")
        if len({t.key for t in self.outputs}) != len(self.outputs):
            raise ValueError("duplicate_output")
        return self
