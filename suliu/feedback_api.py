"""U08 登记已接收材料，分别查证交付反馈和来源修订。"""

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field, model_validator

from . import feedback
from .api import check_member_count, receipt_check
from .datasets import AdoptResult, Candidate
from .feedback import FeedbackSummary
from .feedback_exchange_api import add_exchange_routes
from .model.descriptor import Name
from .service_api import Context, ServiceError


class Bind(Context):
    terms: feedback.Terms


class BoundContract(BaseModel):
    deliveryRef: UUID
    versions: list[UUID]
    members: int
    level: feedback.Level


class SubmissionMaterials(Context):
    items: tuple[feedback.Item, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def distinct(self):
        if len(set(self.items)) != len(self.items):
            raise ValueError("duplicate_item")
        return self


MaterialKind = Literal["receipt", "use", "outcome", "correction"]


class Staged(BaseModel):
    materialRef: UUID
    position: int
    kind: MaterialKind


class Materials(BaseModel):
    items: list[Staged]


class Review(Context):
    action: Literal["verify", "reject", "adopt"]
    basis: Name
    candidate: Candidate | None = None

    @model_validator(mode="after")
    def adoption(self):
        if (self.action == "adopt") != (self.candidate is not None):
            raise ValueError("candidate_required")
        if self.candidate and not self.candidate.correction:
            raise ValueError("correction_required")
        return self


class AffectedOutput(BaseModel):
    taskRef: UUID
    runRef: UUID
    port: str


class Impact(BaseModel):
    items: list[AffectedOutput]
    truncated: bool


class MaterialDetail(BaseModel):
    materialRef: UUID
    kind: MaterialKind
    deliveryRef: UUID | None = None
    feedback: FeedbackSummary | None = None
    previous: UUID | None = None
    assessment: UUID | None = None
    impact: Impact | None = None


class ReviewResult(MaterialDetail):
    action: Literal["verify", "reject", "adopt"]
    adoption: AdoptResult | None = None


class MaterialStatus(MaterialDetail):
    status: Literal["pending", "rejected", "verified", "adopted"]
    reviewedAt: datetime | None = None
    selectionRef: UUID | None = None
    refreshed: Impact | None = None


def feedback_routes():
    router = APIRouter(responses={"default": {"model": ServiceError}})

    @router.post(
        "/deliveries/{id}/feedback", operation_id="bindFeedback", status_code=201
    )
    def bind(request: Request, id: UUID, body: Bind) -> BoundContract:
        """为已完成交付补登外部回传依据。不能替换交付前已经固定的约定。"""
        return feedback.bind(
            request.state.db,
            body.context(request),
            id,
            body.terms,
            receipt_check(request, BoundContract),
        )

    @router.post(
        "/submissions/{id}/materials", operation_id="attachMaterials", status_code=201
    )
    def attach(request: Request, id: UUID, body: SubmissionMaterials) -> Materials:
        """一次登记一组已接收的成员位置和对象路径，整组均可解释才登记。核实按材料独立进行。"""
        check_member_count(request, body.items)
        return feedback.stage(
            request.state.db,
            body.context(request),
            id,
            body.items,
            receipt_check(request, Materials),
        )

    @router.get(
        "/materials/{id}",
        operation_id="inspectMaterial",
        response_model_exclude_none=True,
    )
    def inspect(
        request: Request, id: UUID, options: Annotated[Context, Query()]
    ) -> MaterialStatus:
        """查证原材料的决定、当前反馈缺口或更正关联的维护进度，不重新评估和采用。"""
        return feedback.inspect(request.state.db, options.context(request), id)

    @router.post(
        "/materials/{id}/reviews",
        operation_id="reviewMaterial",
        response_model_exclude_none=True,
    )
    def review(request: Request, id: UUID, body: Review) -> ReviewResult:
        """核对实际材料、签发方、实发范围与时间。更正先核后用，采用仍需当前修订与质量资格。"""
        return feedback.review(
            request.state.db,
            body.context(request),
            id,
            body,
            receipt_check(request, ReviewResult),
        )

    add_exchange_routes(router)
    return router
