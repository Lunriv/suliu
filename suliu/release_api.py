"""正式发布与历史核查。查证时读取原选择，无需重新求值。"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import AwareDatetime, Field

from . import publication
from .api import UseRequest, check_member_count, receipt_check
from .model.descriptor import Name, Spec
from .service.releases import (
    PreparedRelease,
    ReleaseCandidate,
    ReleaseSelection,
    SupplyStop,
)
from .service_api import Context, ServiceError


class Prepare(UseRequest):
    candidate: ReleaseCandidate


class Select(UseRequest):
    expected_selection: UUID | None = Field(alias="expectedSelection")
    approval: Name
    quality: dict[UUID, UUID] = Field(
        default_factory=dict,
        description="需要独立批准时，内容版引用到本次发布质量批准的对应。",
    )


class StopTerms(Spec):
    scope_key: Name
    recipient: Name
    reason: Name
    issued_at: AwareDatetime


class CancelCandidate(StopTerms):
    action: Literal["cancel_candidate"]
    selection: None = None
    allow_prepared: Literal[False] = False


class EndSupply(StopTerms):
    action: Literal["stop_supply"]
    selection: UUID
    allow_prepared: bool = Field(
        strict=True,
        description="只允许停供前已登记的交接继续，发送仍按现行权限和禁令复核。",
    )


class WithdrawRelease(UseRequest):
    instruction: CancelCandidate | EndSupply = Field(discriminator="action")


class Verification(Context):
    scopeKey: Name
    recipient: Name
    expectedSelection: UUID | Literal["first"]
    approval: Name


def release_routes():
    router = APIRouter(responses={"default": {"model": ServiceError}})

    @router.post("/releases", operation_id="prepareRelease", status_code=201)
    def prepare(request: Request, body: Prepare) -> PreparedRelease:
        """单数据集传一份确定内容，不传端口名。组合和产品按已登记端口给全组成。预期首次为 null。候选不可领取。"""
        check_member_count(request, body.candidate.items)
        return publication.publish(
            request.state.db,
            body.context(request),
            receipt_check(request, PreparedRelease),
            candidate=body.candidate,
        )

    @router.post(
        "/releases/{id}/selections", operation_id="selectRelease", status_code=201
    )
    def select(request: Request, id: UUID, body: Select) -> ReleaseSelection:
        """按当前资格、内容与质量依据复核，即时首发、切换或切回。每次选择都需前次选择引用和本次核准依据。"""
        return publication.publish(
            request.state.db,
            body.context(request),
            receipt_check(request, ReleaseSelection),
            ref=id,
            expected=body.expected_selection,
            approval=body.approval,
            quality=body.quality,
        )

    @router.get("/releases/{id}/selections", operation_id="verifyRelease")
    def verify(
        request: Request, id: UUID, options: Annotated[Verification, Query()]
    ) -> ReleaseSelection:
        """以原范围、核准引用和预期前次选择查证。首发明确传 first。未找到不能推定操作未发生。"""
        return publication.verify(
            request.state.db,
            options.context(request),
            id,
            options.scopeKey,
            options.recipient,
            None if options.expectedSelection == "first" else options.expectedSelection,
            options.approval,
            receipt_check(request, ReleaseSelection),
        )

    @router.post(
        "/releases/{id}/withdrawals", operation_id="withdrawRelease", status_code=201
    )
    def withdraw(request: Request, id: UUID, body: WithdrawRelease) -> SupplyStop:
        """即时撤销未选候选或结束指定当前选择。issuedAt 是指令时间，生效时间由服务器记录。历史清查用 trace 的 exit 与 member 粒度。"""
        return publication.stop(
            request.state.db,
            body.context(request),
            id,
            body.instruction,
            receipt_check(request, SupplyStop),
        )

    return router
