"""同口径实测的变更评审，仅核对责任方既有事实。"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field, StrictInt, model_validator

from . import operations_change
from .api import check_member_count, receipt_check
from .model.descriptor import Name
from .service_api import Context

Measure = Literal["handoff_us", "response_bytes"]
Finding = Literal["unchanged", "improved", "regressed", "above_limit"]


class Proposal(Context):
    objective: Measure
    ceiling: StrictInt = Field(gt=0, le=2**63 - 1)
    observation_ms: StrictInt = Field(alias="observationMs", gt=0, le=2**63 - 1)
    baseline: tuple[UUID, ...] = Field(min_length=1)
    candidate: tuple[UUID, ...] = Field(min_length=1)
    limitations: tuple[Name, ...] = Field(min_length=1)
    basis: Name

    @model_validator(mode="after")
    def distinct_trials(self):
        if len(self.baseline) != len(self.candidate) or len(
            set(self.baseline + self.candidate)
        ) != 2 * len(self.baseline):
            raise ValueError("independent_trials_required")
        return self


class Review(Context):
    action: Literal["adopt", "exit", "observe"]
    selection: UUID | None = None
    observations: tuple[UUID, ...] = ()
    basis: Name

    @model_validator(mode="after")
    def valid_evidence(self):
        if self.action == "observe":
            if (
                self.selection
                or not self.observations
                or len(self.observations) != len(set(self.observations))
            ):
                raise ValueError("observations_required")
        elif not self.selection or self.observations:
            raise ValueError("actual_selection_required")
        return self


class Metrics(BaseModel):
    samples: int
    members: int
    totalBytes: int
    p95HandoffUs: int
    p95ResponseBytes: int


class ChangeDecision(BaseModel):
    action: Literal["adopt", "exit", "observe"]
    selection: UUID
    reviewedAt: datetime


class ChangeResult(BaseModel):
    changeRef: UUID
    createdAt: datetime
    objective: Measure
    ceiling: int
    observationMs: int
    limitations: list[str]
    exitResponsible: str
    status: Literal["reviewed", "observing", "closed", "exit_required", "exited"]
    baseline: Metrics
    candidate: Metrics
    observation: Metrics | None
    finding: Finding
    after: Finding | None
    decisions: list[ChangeDecision]


def add_change_routes(router: APIRouter):
    @router.post("/changes", operation_id="createChange", status_code=201)
    def propose(request: Request, body: Proposal) -> ChangeResult:
        """传入两组真实交付编号。比较等量、同样本请求的交接耗时或响应大小。发起主体承担退出责任。"""
        check_member_count(request, body.baseline)
        return operations_change.propose(
            request.state.db,
            body.context(request),
            body,
            receipt_check(request, ChangeResult),
        )

    @router.post("/changes/{id}/reviews", operation_id="reviewChange")
    def review(request: Request, id: UUID, body: Review) -> ChangeResult:
        """采用与退出给实际选择编号。观察须有采用后另一组同口径实发，达到观察期限才可结案。"""
        check_member_count(request, body.observations)
        return operations_change.review(
            request.state.db,
            body.context(request),
            id,
            receipt_check(request, ChangeResult),
            body,
        )

    @router.get("/changes/{id}", operation_id="inspectChange")
    def inspect(
        request: Request, id: UUID, options: Annotated[Context, Query()]
    ) -> ChangeResult:
        return operations_change.review(
            request.state.db,
            options.context(request),
            id,
            receipt_check(request, ChangeResult),
        )
