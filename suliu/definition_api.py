"""U01 定义登记、比较与签发的 HTTP 适配。"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import AwareDatetime, Field, StrictBool

from .api import UseRequest, receipt_check
from .definitions import Definitions, RetirementResult
from .governance.evolution import ImpactPage, ImpactRequest
from .model.comparison import Assessment, Difference, Operation
from .model.descriptor import Draft, Name
from .model.mapping import MappingRequest, MappingResolution
from .model.registry import Definition, Receipt, RetirementAction, UseScope


class RevisionRequest(UseRequest):
    expected_revision: UUID | None = Field(alias="expectedRevision")
    draft: Draft


class Registration(RevisionRequest):
    namespace: Name
    short_key: Name = Field(alias="shortKey")

    def name(self):
        return Definition(self.namespace, self.draft.body.kind, self.short_key)


class Comparison(UseRequest):
    detailed: StrictBool = False
    impact: ImpactRequest | None = None
    reader_revision: UUID = Field(alias="readerRevision")
    operations: Annotated[tuple[Operation, ...], Field(min_length=1)]


class MappedComparison(UseRequest):
    reader_revision: UUID = Field(alias="readerRevision")
    operations: Annotated[tuple[Operation, ...], Field(min_length=1)]
    mapping: MappingRequest


class Retirement(UseRequest):
    action: RetirementAction
    applies_to: UseScope = Field(
        "all",
        alias="appliesTo",
        description="binding 停止签发依赖和来源绑定，adoption 停止目标登记与采用。退役须选 all。",
    )
    reason: Name
    effective_at: AwareDatetime | None = Field(
        None,
        alias="effectiveAt",
        description="省略时立即生效。指定带时区的未来时间，不追溯生效。",
    )


class Issuance(UseRequest):
    expected_revision: UUID | None = Field(alias="expectedRevision")
    review: Name


def definition_routes() -> APIRouter:
    router = APIRouter()

    def use_case(request: Request, body: UseRequest, receipt=Receipt):
        return Definitions(
            request.state.db,
            body.context(request),
            confirm=receipt_check(request, receipt),
        )

    @router.post("/definitions", status_code=201, operation_id="registerDefinition")
    def create(request: Request, body: Registration) -> Receipt:
        return use_case(request, body).register(
            body.name(), body.draft, body.expected_revision
        )

    @router.post(
        "/definitions/{id}/revisions", status_code=201, operation_id="reviseDefinition"
    )
    def revise(request: Request, id: UUID, body: RevisionRequest) -> Receipt:
        return use_case(request, body).register(id, body.draft, body.expected_revision)

    @router.post("/revisions/{rev}/comparisons", operation_id="compareRevisions")
    def compare(
        request: Request, rev: UUID, body: Comparison | MappedComparison
    ) -> list[Difference] | list[Assessment] | ImpactPage | MappingResolution:
        """普通比较限同域同定义。mapping 显式指定两端、有效点、角色与获准候选版，操作路径属于写方。只判断语义，不授予组合权。"""
        if isinstance(body, MappedComparison):
            return use_case(request, body, MappingResolution).compare_mapping(
                rev, body.reader_revision, body.operations, body.mapping
            )
        return use_case(request, body).compare(
            rev,
            body.reader_revision,
            body.operations,
            detailed=body.detailed,
            impact=body.impact,
        )

    @router.post("/revisions/{rev}/issuances", operation_id="issueRevision")
    def issue(request: Request, rev: UUID, body: Issuance) -> Receipt:
        return use_case(request, body).issue(rev, body.expected_revision, body.review)

    @router.post("/revisions/{rev}/retirements", operation_id="retireRevision")
    def retire(request: Request, rev: UUID, body: Retirement) -> RetirementResult:
        """按签发版复核实际依赖。blocked 只返回缺口，未产生决定。停止新增采用后仍可迁出和按权查证。"""
        return use_case(request, body, RetirementResult).retire(
            rev, body.action, body.applies_to, body.reason, body.effective_at
        )

    return router
