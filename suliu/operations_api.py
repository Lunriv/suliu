"""跨请求计算、预算与独立查证，不在工作查询中提供数据。"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    Field,
    StrictInt,
    model_validator,
)

from .api import problem, receipt_check
from .model.descriptor import Name
from .operations import Operations
from .service_api import Context, ServiceError


async def runtime_error(request: Request, exc):
    reason = str(exc)
    status = {
        "not_found": 404,
        "concurrency_required_for_exploration": 422,
        "invalid_usage": 422,
        "budget_missing": 429,
        "budget_exhausted": 429,
        "load_high": 503,
        "output_limit": 422,
        "maintenance_request_required": 422,
        "independent_targets_required": 422,
        "cyclic_maintenance": 422,
        "invalid_material": 422,
        "invalid_work_output": 422,
        "fixed_replay_required": 422,
    }.get(reason, 409)
    return problem(request.state.request_ref, status, reason)


def _exact(value):
    if type(value) not in (str, int):
        raise ValueError("exact_string_required")
    return value


Amount = Annotated[
    Decimal,
    Field(ge=0, allow_inf_nan=False),
    BeforeValidator(_exact, json_schema_input_type=str | int),
]


class Limits(Context):
    ceiling: Amount
    max_concurrency: StrictInt | None = Field(
        None, alias="maxConcurrency", gt=0, le=2**31 - 1
    )
    basis: Name


class Budget(Limits):
    kind: Literal["evaluation", "exploration"]
    unit: Name
    subject: Name | None = None
    starts_at: AwareDatetime = Field(alias="startsAt")
    ends_at: AwareDatetime = Field(alias="endsAt")

    @model_validator(mode="after")
    def period(self):
        if self.starts_at >= self.ends_at:
            raise ValueError("invalid_period")
        if self.kind == "evaluation" and self.unit != "evaluations":
            raise ValueError("unsupported_meter")
        return self


class Adjust(Limits):
    expected_revision: StrictInt = Field(alias="expectedRevision", ge=1)


class Balance(BaseModel):
    budgetRef: UUID
    kind: Literal["evaluation", "exploration"]
    unit: str
    subject: str | None
    startsAt: datetime
    endsAt: datetime
    revision: int
    ceiling: Decimal
    maxConcurrency: int | None
    settled: Decimal
    pending: Decimal
    available: Decimal


class UsageLookup(Context):
    requestRef: Name


class Settlement(Context):
    actual: dict[Name, Amount] = Field(min_length=1)
    basis: Name


class UnitUsage(BaseModel):
    unit: str
    reserved: Decimal
    actual: Decimal | None
    settledAt: datetime | None
    basis: str | None


class Usage(BaseModel):
    workRef: UUID
    requestRef: str
    kind: Literal["evaluation", "exploration"]
    reservedAt: datetime
    units: list[UnitUsage]


class Usages(BaseModel):
    items: list[Usage]


def operations_routes():
    router = APIRouter(responses={"default": {"model": ServiceError}})

    @router.post("/budgets", operation_id="setBudget", status_code=201)
    def create_budget(request: Request, body: Budget) -> Balance:
        """同一单位的所有适用周期和责任范围同时生效。探索须给出本库的并发上限。"""
        return Operations(request.state.db).budget(
            body.context(request), receipt_check(request, Balance), terms=body
        )

    @router.post("/budgets/{id}/changes", operation_id="adjustBudget")
    def adjust_budget(request: Request, id: UUID, body: Adjust) -> Balance:
        """调额不清空实耗或预留。负余额阻止后续新增占用。"""
        return Operations(request.state.db).budget(
            body.context(request), receipt_check(request, Balance), terms=body, ref=id
        )

    @router.get("/budgets/{id}", operation_id="inspectBudget")
    def budget(
        request: Request, id: UUID, options: Annotated[Context, Query()]
    ) -> Balance:
        return Operations(request.state.db).budget(
            options.context(request), receipt_check(request, Balance), ref=id
        )

    @router.get("/usage", operation_id="findUsage")
    def find_usage(
        request: Request, options: Annotated[UsageLookup, Query()]
    ) -> Usages:
        """按原请求号查本次委托的实际计量，同一请求可以有多个计量工作。"""
        return Operations(request.state.db).usage(
            options.context(request),
            receipt_check(request, Usages),
            request=options.requestRef,
        )

    @router.get("/usage/{id}", operation_id="inspectUsage")
    def inspect_usage(
        request: Request, id: UUID, options: Annotated[Context, Query()]
    ) -> Usage:
        """按工作号查证各单位原预留、实耗和依据。未结算的实耗为空。"""
        return Operations(request.state.db).usage(
            options.context(request), receipt_check(request, Usage), work=id
        )

    @router.post("/usage/{id}/settlements", operation_id="settleUsage")
    def settle_usage(request: Request, id: UUID, body: Settlement) -> Usage:
        """只核销已有依据的单位。实际零释放预留，其他未知部分维持原占用。"""
        return Operations(request.state.db).usage(
            body.context(request),
            receipt_check(request, Usage),
            work=id,
            settlement=body,
        )

    from .operations_change_api import add_change_routes
    from .operations_task_api import add_task_routes

    add_task_routes(router)
    add_change_routes(router)
    return router
