"""U10 受理事务结束后交给进程内工作入口。跨进程续接只需两个引用。"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import BackgroundTasks, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, Field, model_validator

from .api import receipt_check
from .database import Database
from .evaluations import Evaluation
from .model.descriptor import Name
from .operations import Operations
from .service_api import Context

Action = Literal["evaluate", "maintain"]
WorkKey = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\x00]+$")]


class Timing(Context):
    expires_at: AwareDatetime = Field(alias="expiresAt")
    deadline: AwareDatetime | None = None

    @model_validator(mode="after")
    def interval(self):
        if self.deadline and self.deadline > self.expires_at:
            raise ValueError("invalid_deadline")
        return self


class WorkRequest(Timing):
    action: Action
    work_key: WorkKey | None = Field(None, alias="workKey")
    evaluation: Evaluation


class RepeatRequest(Timing):
    expected_run: UUID = Field(alias="expectedRun")
    evaluation: Evaluation | None = None


class WorkLookup(Context):
    action: Action
    workKey: WorkKey


class Resume(Context):
    runRef: UUID


class Cancel(Resume):
    basis: Name


class Ticket(BaseModel):
    taskRef: UUID
    action: Action
    acceptedAt: datetime
    runRef: UUID
    runNumber: int
    status: Literal[
        "queued", "running", "deferred", "completed", "cancelled", "failed", "expired"
    ]


class Cancellation(Ticket):
    requestedAt: datetime | None
    stopped: bool


class Locator(BaseModel):
    port: str
    expiresAt: datetime
    available: bool
    unavailableReason: Literal["expired", "closed", "unavailable"] | None = None
    reused: bool
    resultRef: UUID | None = None
    selectionRef: UUID | None = None


class Attempt(BaseModel):
    attemptRef: UUID
    port: str
    claimedAt: datetime
    finishedAt: datetime | None
    outcome: str | None
    unit: str | None
    reserved: Decimal | None
    actual: Decimal | None


class Inspection(Context):
    port: Name | None = Field(
        None,
        description="指定已知端名只返回该端的结果定位和余项，省略尝试、计量与运行明细。",
    )


class OutputStatus(Ticket):
    remaining: list[str]
    outputs: list[Locator]


class Progress(OutputStatus):
    reason: str | None
    registeredAt: datetime
    finishedAt: datetime | None
    expiresAt: datetime
    deadline: datetime | None
    requestedAt: datetime | None
    attempts: list[Attempt]


def _schedule(background, db, ticket):
    worker = Operations(Database(db.settings, pool=db.pool))
    background.add_task(worker.perform, ticket.taskRef, ticket.runRef)


def add_task_routes(router):
    @router.post(
        "/tasks",
        operation_id="registerWork",
        status_code=202,
        responses={
            status: {
                "model": Ticket,
                "headers": {
                    "Location": {
                        "schema": {"type": "string", "format": "uri-reference"},
                        "description": "按原身份、域和用途查询任务进度的路径。",
                    }
                },
            }
            for status in (200, 202)
        },
    )
    def register(
        request: Request,
        response: Response,
        body: WorkRequest,
        background: BackgroundTasks,
    ) -> Ticket:
        """受理固定计算。相同委托重交只查证。需要持续维护时，每端须给出独立采用目标。"""
        db = request.state.db
        ticket, created = Operations(db).register(
            body.context(request), body, receipt_check(request, Ticket)
        )
        response.headers["Location"] = (
            f"{quote(request.scope['path'])}/{ticket.taskRef}"
        )
        if created:
            _schedule(background, db, ticket)
        else:
            response.status_code = 200
        return ticket

    @router.get("/tasks", operation_id="findWork")
    def lookup(request: Request, options: Annotated[WorkLookup, Query()]) -> Ticket:
        """仅按受理时的完整委托范围、原动作和 workKey 精确查证。"""
        return Operations(request.state.db).find(
            options.context(request), options.action, options.workKey
        )

    @router.get("/tasks/{id}", operation_id="inspectWork")
    def inspect(
        request: Request, id: UUID, options: Annotated[Inspection, Query()]
    ) -> Progress | OutputStatus:
        """只返回最近运行的进度和当前可用的结果引用。领取仍须另经交付核权。"""
        return Operations(request.state.db).inspect(
            options.context(request), task=id, port=options.port
        )

    @router.get("/runs/{id}", operation_id="inspectRun")
    def run(
        request: Request, id: UUID, options: Annotated[Inspection, Query()]
    ) -> Progress | OutputStatus:
        return Operations(request.state.db).inspect(
            options.context(request), run=id, port=options.port
        )

    @router.post("/tasks/{id}/cancellations", operation_id="cancelWork")
    def cancel(request: Request, id: UUID, body: Cancel) -> Cancellation:
        """已开始的端可以先完成，尚未执行的端会停止。已确认结果保留原状态。"""
        return Operations(request.state.db).cancel(
            body.context(request),
            id,
            body.runRef,
            body.basis,
            receipt_check(request, Cancellation),
        )

    @router.post("/tasks/{id}/attempts", operation_id="resumeWork", status_code=202)
    def resume(
        request: Request, id: UUID, body: Resume, background: BackgroundTasks
    ) -> Ticket:
        """指定原运行续做未完成端。新一轮独立复算使用 runs。"""
        db = request.state.db
        ticket = Operations(db).resume(
            body.context(request), id, body.runRef, receipt_check(request, Ticket)
        )
        _schedule(background, db, ticket)
        return ticket

    @router.post("/tasks/{id}/runs", operation_id="repeatWork", status_code=202)
    def repeat(
        request: Request, id: UUID, body: RepeatRequest, background: BackgroundTasks
    ) -> Ticket:
        """独立复算沿用原固定请求。持续维护须给出同目标的新输入及各端预期前版。"""
        db = request.state.db
        ticket = Operations(db).repeat(
            body.context(request), id, body, receipt_check(request, Ticket)
        )
        _schedule(background, db, ticket)
        return ticket
