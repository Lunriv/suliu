"""数据集登记、要求换版、采用与质量决定。受管读取由交付链路负责。"""

from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import AwareDatetime, Field

from .api import UseRequest, check_member_count, receipt_check
from .computation.request import AdoptionTarget, Evaluation
from .dataset_changes import DatasetChanges, inspect_changes
from .datasets import (
    AdoptResult,
    Candidate,
    DatasetReceipt,
    Datasets,
    JudgmentInput,
    JudgmentResult,
    Requirements,
)
from .derived import register_virtual
from .model.descriptor import Name
from .service.products import Commitment, Version
from .service_api import Context
from .storage import Composition
from .targets import AssetReceipt, ProductReceipt, define_asset, define_product


class RegisterDataset(UseRequest):
    namespace: Name
    stable_key: Name = Field(alias="stableKey")
    model_revision: UUID = Field(alias="modelRevision")
    partitions: tuple[Name, ...] = ()
    requirements: Requirements


class ChangeDataset(UseRequest):
    kind: Literal["dataset"]
    action: Literal["replace_requirements"]
    expected_requirement: UUID = Field(alias="expectedRequirement")
    requirements: Requirements


class VirtualDataset(UseRequest):
    kind: Literal["dataset"]
    action: Literal["register_virtual"]
    previous: UUID | None
    requirement: UUID
    scope_key: Name | None = Field(None, alias="scopeKey")
    evaluation: Evaluation


class VirtualReceipt(DatasetReceipt):
    content: UUID
    selection: UUID
    decision: UUID
    adopted_at: AwareDatetime = Field(alias="adoptedAt")


class RegisterAsset(UseRequest):
    asset_key: Name = Field(alias="assetKey")
    composition: Composition


class ReplaceAsset(UseRequest):
    kind: Literal["asset"]
    action: Literal["replace_members"]
    expected: Version = Field(alias="expectedVersion")
    composition: Composition


class StopAsset(UseRequest):
    kind: Literal["asset"]
    action: Literal["stop"]
    expected: Version = Field(alias="expectedVersion")
    basis: Name


class RegisterProduct(UseRequest):
    service_key: Name = Field(alias="serviceKey")
    commitment: Commitment


class ReviseProduct(UseRequest):
    action: Literal["revise"]
    expected: Version = Field(alias="expectedVersion")
    commitment: Commitment


class ExitProduct(UseRequest):
    action: Literal["exit"]
    expected: Version = Field(alias="expectedVersion")
    basis: Name


class Judge(UseRequest):
    judgment: JudgmentInput


class Adopt(UseRequest):
    candidate: Candidate


class ChangeLookup(Context):
    selection: UUID | None = None
    previous: UUID | None = None
    scopeKey: Name | None = None


def dataset_routes() -> APIRouter:
    router = APIRouter()

    def use_case(request, body, receipt):
        return Datasets(
            request.state.db, body.context(request), receipt_check(request, receipt)
        )

    @router.post("/datasets", status_code=201, operation_id="registerDataset")
    def register(request: Request, body: RegisterDataset) -> DatasetReceipt:
        """须有域级 register_dataset 与模型修订的 bind。要求含质量规则另需域级 issue_quality。
        固定集合模型和要求。空分区列表表示整版管理。
        """
        return use_case(request, body, DatasetReceipt).register(
            body.namespace,
            body.stable_key,
            body.model_revision,
            body.partitions,
            body.requirements,
        )

    @router.post("/assets", status_code=201, operation_id="registerAsset")
    def register_asset(request: Request, body: RegisterAsset) -> AssetReceipt:
        """仅登记独立维护的组合。单个数据集直接沿用原身份。"""
        check_member_count(request, body.composition.members)
        return define_asset(
            request.state.db,
            body.context(request),
            receipt_check(request, AssetReceipt),
            key=body.asset_key,
            value=body.composition,
        )

    @router.post("/products", status_code=201, operation_id="registerProduct")
    def register_product(request: Request, body: RegisterProduct) -> ProductReceipt:
        """绑定已签服务契约与端口来源。登记不选取内容或提供数据。"""
        check_member_count(request, body.commitment.bindings)
        return define_product(
            request.state.db,
            body.context(request),
            receipt_check(request, ProductReceipt),
            key=body.service_key,
            value=body.commitment,
        )

    @router.post("/products/{id}/changes", operation_id="changeProduct")
    def change_product(
        request: Request, id: UUID, body: ReviseProduct | ExitProduct
    ) -> ProductReceipt:
        """换版按原服务版核对。退出关闭新增承诺，保留旧承诺和独立资产。"""
        value = body.commitment if isinstance(body, ReviseProduct) else None
        if value:
            check_member_count(request, value.bindings)
        return define_product(
            request.state.db,
            body.context(request),
            receipt_check(request, ProductReceipt),
            ref=id,
            expected=body.expected,
            value=value,
            exit_basis=body.basis if isinstance(body, ExitProduct) else None,
        )

    @router.post("/targets/{id}/changes", operation_id="changeDataset")
    def change(
        request: Request,
        id: UUID,
        body: ChangeDataset | VirtualDataset | ReplaceAsset | StopAsset,
    ) -> VirtualReceipt | DatasetReceipt | AssetReceipt:
        """更换目标要求、选择虚拟规则或更换资产组成。虚拟规则只固定一个已登记端。"""
        if isinstance(body, VirtualDataset):
            target = AdoptionTarget(
                dataset=id,
                previous=body.previous,
                requirement=body.requirement,
                scope_key=body.scope_key,
            )
            return register_virtual(
                request.state.db,
                body.context(request),
                target,
                body.evaluation,
                receipt_check(request, VirtualReceipt),
            )
        if not isinstance(body, ChangeDataset):
            value = body.composition if isinstance(body, ReplaceAsset) else None
            if value:
                check_member_count(request, value.members)
            return define_asset(
                request.state.db,
                body.context(request),
                receipt_check(request, AssetReceipt),
                ref=id,
                expected=body.expected,
                value=value,
                stop=body.basis if isinstance(body, StopAsset) else None,
            )
        return use_case(request, body, DatasetReceipt).change(
            id, body.expected_requirement, body.requirements
        )

    @router.post(
        "/datasets/{id}/adoptions", status_code=201, operation_id="adoptDataset"
    )
    def adopt(request: Request, id: UUID, body: Adopt) -> AdoptResult:
        """五选一。parts 按序组成版本，content 切回原版，resultRef 采用完整产物，correction 指定变化提交，migration 按 modelRevision 迁移。expectedSelection 固定前态，首次为 null。

        目标需 adopt。使用来源提交时逐份核 process、read、includeIn，多提交含基版来源还需 combineIn。
        变化提交须在 corrections 中获准，完整替换即使首版也用 correction。采用时核质量另需来源 assess。
        """
        return use_case(request, body, AdoptResult).adopt(id, body.candidate)

    @router.get(
        "/datasets/{id}/changes",
        operation_id="inspectDatasetChanges",
        response_model_exclude_unset=True,
    )
    def changes(
        request: Request, id: UUID, options: Annotated[ChangeLookup, Query()]
    ) -> DatasetChanges:
        """按指定选择或当前分区与前次采用对照。需 trace 和目标 verify_quality，维护影响另核 inspect_work。"""
        return inspect_changes(request.state.db, options.context(request), id, options)

    @router.post("/judgments", status_code=201, operation_id="judgeQuality")
    def judge(request: Request, body: Judge) -> JudgmentResult:
        """assess_quality 重核固定版，含失败与缺证。approve_quality 以 prior 和 basis 批准通过判断。均不改变采用或供应。"""
        return use_case(request, body, JudgmentResult).judge(body.judgment)

    return router
