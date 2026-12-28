"""连续交换按公开端口拉取，位置零表示本代基准。"""

from datetime import datetime
from typing import Annotated, Literal, NotRequired, TypedDict
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, Field, StrictInt, model_validator

from . import feedback, supply
from . import feedback_exchange as exchange
from .api import (
    ResponseTooLarge,
    accept_json,
    bind_delivery,
    check_member_count,
    receipt_check,
)
from .model.descriptor import Name
from .runtime import RuntimeConflict
from .service.description import ENCODING, encode_members
from .service_api import Context, PortResult

Generation = Annotated[StrictInt, Field(gt=0, le=2**63 - 1)]


class Subscribe(Context):
    plan: exchange.Feed
    endsAt: AwareDatetime
    terms: feedback.Terms | None = None
    mode: Literal["replace"]


class Inspect(Context):
    generation: int | None = Field(None, gt=0, le=2**63 - 1)
    partition: Name | None = None
    gapFrom: int = Field(
        0, ge=0, le=2**63 - 1, description="本页缺口的起始位置，包含该位置。"
    )
    gapLimit: int = Field(exchange.GAP_LIMIT, ge=1, le=exchange.GAP_LIMIT)

    @model_validator(mode="after")
    def continuation(self):
        if self.gapFrom and (self.generation is None or self.partition is None):
            raise ValueError("generation_and_partition_required")
        return self


class Change(Context):
    generation: Generation
    action: Literal["pause", "resume", "end", "rebase"]
    plan: exchange.Feed | None = None
    basis: Name

    @model_validator(mode="after")
    def rebase(self):
        if (self.action == "rebase") != (self.plan is not None):
            raise ValueError("rebase_requires_plan")
        return self


class Position(TypedDict):
    partition: str
    firstChange: int
    nextRead: int
    nextReceipt: int
    nextUse: int
    receiptGaps: list[int]
    useGaps: list[int]
    nextGap: NotRequired[
        Annotated[
            int,
            Field(
                description="尚未列出的首个缺口位置。续查时带回原代次、分区及 gapFrom。"
            ),
        ]
    ]


class Subscription(BaseModel):
    subscriptionRef: UUID
    generation: int
    baselineRef: UUID
    status: Literal["active", "paused", "ended", "expired"]
    partitions: list[Position]


class Partition(Context):
    generation: Generation
    partition: Name


class Pull(Partition):
    position: StrictInt = Field(gt=0, le=2**63 - 1)


class SnapshotClaim(Partition):
    kind: Literal["subscription"]
    subscriptionRef: UUID
    baselineRef: UUID


class Batch(BaseModel):
    subscriptionRef: UUID
    recipient: str
    baselineRef: UUID
    generation: int
    partition: str
    position: int
    nextPosition: int
    change: Literal["snapshot", "replace"]
    selection: UUID
    deliveryRef: UUID
    output: PortResult
    encoding: dict[str, str]


class Receipt(Context):
    materialRef: UUID
    basis: Name


class EventQuery(Context):
    kind: Literal["dataset", "product", "asset"]
    target: UUID


class Acknowledge(Context):
    target: supply.SupplyTarget
    basis: Name


class Event(BaseModel):
    eventId: UUID
    occurredAt: datetime
    eventType: Literal["selection_changed"]
    target: supply.SupplyTarget
    action: Literal["inspect_supply"]
    acknowledgedAt: datetime | None


def _check_size(request, plan):
    check_member_count(request, plan.inputs)
    check_member_count(request, plan.projection)


def _confirm_change(request):
    confirm = receipt_check(request, Subscription)

    def accept(report):
        try:
            return confirm(report)
        except ResponseTooLarge:
            # 修改已经核准。若连本页明细也放不下，回传决定，明细按代次与分区另查。
            return confirm(report | {"partitions": []})

    return accept


def take_snapshot(request: Request, body: SnapshotClaim):
    return _batch(request, body, body.subscriptionRef, 0, body.baselineRef)


def _batch(request, body, subscription, position, baseline=None):
    accept_json(request)
    ctx = body.context(request)
    confirm = receipt_check(request, Batch)

    def render(ref, prepared, baseline_ref):
        ((slot, result, _, descriptor, _),) = prepared
        if descriptor.coverage != "complete" or result.read.truncated:
            raise RuntimeConflict("incomplete_input")
        batch = confirm(
            {
                "subscriptionRef": subscription,
                "recipient": ctx.identity.response_recipient,
                "baselineRef": baseline_ref,
                "generation": body.generation,
                "partition": slot.port,
                "position": position,
                "nextPosition": position + 1,
                "change": "snapshot" if position == 0 else "replace",
                "selection": slot.selection,
                "deliveryRef": ref,
                "encoding": ENCODING,
                "output": PortResult(
                    role=slot.role,
                    ordinal=slot.ordinal,
                    port=slot.port,
                    descriptor=descriptor,
                    result=encode_members(result),
                    coverage=descriptor.coverage,
                ),
            }
        )
        return JSONResponse(
            batch.model_dump(mode="json", by_alias=True),
            headers={"X-Delivery-Ref": str(ref)},
        )

    response, ref, approval = exchange.pull(
        request.state.db,
        ctx,
        subscription,
        body.generation,
        body.partition,
        position,
        render,
        baseline=baseline,
    )
    bind_delivery(request, ctx, ref, approval)
    return response


def add_exchange_routes(router: APIRouter):
    @router.post("/subscriptions", operation_id="subscribe", status_code=201)
    def subscribe(request: Request, body: Subscribe) -> Subscription:
        """从正式供应的当前选择开始。每个端口一条独立序列，只接收可完整替换的结果。"""
        _check_size(request, body.plan)
        return exchange.subscribe(
            request.state.db,
            body.context(request),
            body.plan,
            body.endsAt,
            body.terms,
            receipt_check(request, Subscription),
        )

    @router.get("/subscriptions/{id}", operation_id="inspectSubscription")
    def inspect(
        request: Request, id: UUID, options: Annotated[Inspect, Query()]
    ) -> Subscription:
        """读取、签收和使用各自从零核对。缺口按位置升序列出，续查须带原代次、分区和 nextGap 所指的 gapFrom。"""
        return exchange.inspect(
            request.state.db,
            options.context(request),
            id,
            options.generation,
            partition=options.partition,
            start=options.gapFrom,
            limit=options.gapLimit,
        )

    @router.post("/subscriptions/{id}/changes", operation_id="changeSubscription")
    def change(request: Request, id: UUID, body: Change) -> Subscription:
        """暂停和终止只回传状态。按代次另查分区进度。"""
        if body.plan:
            _check_size(request, body.plan)
        return exchange.change(
            request.state.db,
            body.context(request),
            id,
            body,
            _confirm_change(request),
        )

    @router.post(
        "/subscriptions/{id}/batches",
        operation_id="pullSubscription",
        response_model=Batch,
    )
    def pull(request: Request, id: UUID, body: Pull):
        """基准领取后，每个正数位置读取一个连续的完整替换。缺段或旧位置失效时要求重建基准。"""
        return _batch(request, body, id, body.position)

    @router.post("/subscriptions/{id}/receipts", operation_id="acknowledgeSubscription")
    def receipt(request: Request, id: UUID, body: Receipt) -> Subscription:
        """按实际交接和实发核实原代次和分区。若该分区进度超过响应上限，另查明细。"""
        return exchange.acknowledge(
            request.state.db,
            body.context(request),
            id,
            body.materialRef,
            body.basis,
            _confirm_change(request),
        )

    @router.get("/notifications", operation_id="inspectNotification")
    def notify(request: Request, options: Annotated[EventQuery, Query()]) -> Event:
        """按当前获准的正式供应读取最近变更提示，无需建立订阅。"""
        target = supply.SupplyTarget(kind=options.kind, ref=options.target)
        return exchange.notification(
            request.state.db,
            options.context(request),
            target,
            receipt_check(request, Event),
        )

    @router.post(
        "/notifications/{id}/acknowledgements", operation_id="acknowledgeNotification"
    )
    def acknowledge(request: Request, id: UUID, body: Acknowledge) -> Event:
        """只确认通知交接，重复确认沿用原事实。"""
        return exchange.notification(
            request.state.db,
            body.context(request),
            body.target,
            receipt_check(request, Event),
            event=id,
            basis=body.basis,
        )
