"""仅在部署方提供授权依据时挂载的许可管理接口。"""

from uuid import UUID

from fastapi import APIRouter, Request
from pydantic import AwareDatetime, Field, model_validator

from .api import UseRequest, receipt_check
from .governance.policy import Grant, Permissions
from .grants import Authority, GrantReceipt, Grants


class Registration(UseRequest):
    expected_revision: None = Field(alias="expectedRevision")
    grant: Grant


class Change(UseRequest):
    expected_revision: UUID = Field(alias="expectedRevision")
    permissions: Permissions | None
    valid_until: AwareDatetime | None = Field(None, alias="validUntil")

    @model_validator(mode="after")
    def consistent_term(self):
        if self.permissions is None and self.valid_until is not None:
            raise ValueError("termination takes effect immediately")
        return self


def grant_routes(authority: Authority) -> APIRouter:
    router = APIRouter()

    @router.post("/grants", status_code=201)
    def create(request: Request, body: Registration) -> GrantReceipt:
        """外层 purpose 是管理用途，grant.purpose 是获准执行的用途。expectedRevision 为 null。
        授权目标决定可用的 actions，见 Permissions.actions 的 x-actions-by-target。
        """
        return Grants(
            request.state.db,
            body.context(request),
            authority,
            receipt_check(request, GrantReceipt),
        ).create(body.grant)

    @router.post("/grants/{id}/changes")
    def change(request: Request, id: UUID, body: Change) -> GrantReceipt:
        """按原目标和 expectedRevision 收窄许可。permissions 为 null 表示立即终止。"""
        return Grants(
            request.state.db,
            body.context(request),
            authority,
            receipt_check(request, GrantReceipt),
        ).change(id, body.expected_revision, body.permissions, body.valid_until)

    return router
