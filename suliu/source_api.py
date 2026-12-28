"""有界 JSON 接入与实收查证。此处没有取数或原件下载入口。"""

import json
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    PlainSerializer,
    StrictBool,
    StrictInt,
    ValidationError,
    model_validator,
)
from starlette.datastructures import UploadFile

from .api import UseRequest, accept_json, check_member_count, receipt_check
from .governance.quality import Observation
from .ingestion import IntakeError, Submission
from .model.changes import Change
from .model.descriptor import ChangeAction, Name, integer_value
from .model.observations import FieldMapping
from .model.segments import NativeCursor, PositionName, Segment, SegmentMode
from .model.validation import Issue
from .objects import Volume
from .observation_api import add_observation_routes
from .sources import Sources, SourceTarget

Count = Annotated[
    StrictInt,
    Field(ge=0, le=2**63 - 1),
    BeforeValidator(integer_value, json_schema_input_type=int | str),
    PlainSerializer(
        lambda value: str(value) if value > 2**53 - 1 else value,
        return_type=int | str,
        when_used="json",
    ),
]
Revision = Annotated[StrictInt, Field(gt=0, le=2**63 - 1)]


class BindingRequest(UseRequest):
    contract_revision: UUID = Field(alias="contractRevision")
    observation_refs: tuple[UUID, ...] = Field((), alias="observationRefs")
    field_mappings: tuple[FieldMapping, ...] = Field((), alias="fieldMappings")

    @model_validator(mode="after")
    def observations(self):
        refs = set(self.observation_refs)
        if len(refs) != len(self.observation_refs) or any(
            mapping.observation_ref not in refs for mapping in self.field_mappings
        ):
            raise ValueError("invalid observation references")
        return self


class Registration(BindingRequest):
    source_key: Name = Field(alias="sourceKey")
    protocol: Literal["json"]
    trusted_keys: StrictBool = Field(False, alias="trustedKeys")
    expected_revision: None = Field(alias="expectedRevision")


class Rebinding(BindingRequest):
    expected_revision: Revision = Field(alias="expectedRevision")


class SubmissionHeader(UseRequest):
    binding_revision: Revision = Field(alias="bindingRevision")
    submission_key: Name | None = Field(None, alias="submissionKey")
    change: Change | None = None
    segment: Segment | None = None

    @model_validator(mode="after")
    def identified_segment(self):
        if self.segment and (
            not self.submission_key
            or (self.change and self.segment.generation != self.change.generation)
        ):
            raise ValueError("segment requires a matching generation and trusted key")
        return self


class Delivery(SubmissionHeader):
    expected_count: Count | None = Field(None, alias="expectedCount")
    members: list[Any] = Field(
        description="追加、替换使用完整成员。局部修改每项为操作数组，操作指定 path 与 value 或 remove=true。显式移除每项为空对象。"
    )


class Part(BaseModel, extra="forbid"):
    number: StrictInt = Field(ge=0)
    mediaType: Literal["application/json"]
    size: StrictInt = Field(gt=0)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    members: StrictInt = Field(ge=0)


class Manifest(SubmissionHeader):
    expected_count: Count = Field(alias="expectedCount")
    volumes: list[Part] = Field(min_length=1)


def _delivery_schema(model=Delivery):
    # 自定义精确解码，嵌入请求描述时展开局部引用，避免指向 OpenAPI 根下不存在的 $defs。
    schema = model.model_json_schema()
    definitions = schema.pop("$defs", {})

    def inline(node):
        if isinstance(node, list):
            return [inline(item) for item in node]
        if isinstance(node, dict):
            if "$ref" in node:
                return inline(definitions[node["$ref"].split("/")[-1]])
            return {k: inline(v) for k, v in node.items()}
        return node

    return inline(schema)


def _object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise IntakeError("duplicate_field")
    return result


def _unsupported_number(_):
    raise IntakeError("exact_string_required")


def _decode(data):
    return json.loads(
        data.decode("utf-8"),
        object_pairs_hook=_object,
        parse_float=_unsupported_number,
        parse_constant=_unsupported_number,
    )


async def _multipart(request):
    accept_json(request)
    settings = request.app.state.settings
    async with request.form(
        max_files=settings.max_members,
        max_fields=1,
        max_part_size=settings.max_request_bytes,
    ) as form:
        if len(form) != len(form.multi_items()):
            raise IntakeError("duplicate_volume")
        raw = form.get("manifest")
        if not isinstance(raw, str):
            raise HTTPException(422)
        manifest = Manifest.model_validate(_decode(raw.encode("utf-8")))
        if [part.number for part in manifest.volumes] != list(
            range(len(manifest.volumes))
        ):
            raise IntakeError("invalid_volume_order")
        if set(form) != {"manifest", *(f"volume-{p.number}" for p in manifest.volumes)}:
            raise IntakeError("incomplete_volumes")
        volumes = []
        members = []
        for p in manifest.volumes:
            upload = form[f"volume-{p.number}"]
            if not isinstance(upload, UploadFile) or (
                upload.content_type or ""
            ).lower() not in (p.mediaType, "application/json; charset=utf-8"):
                raise HTTPException(415)
            data = await upload.read()
            if len(data) != p.size or sha256(data).hexdigest() != p.sha256:
                raise IntakeError("volume_integrity")
            values = _decode(data)
            if not isinstance(values, list) or len(values) != p.members:
                raise IntakeError("volume_members")
            members.extend(values)
            check_member_count(request, members)
            volumes.append(Volume(data, p.sha256, p.members))
        if len(members) != manifest.expected_count:
            raise IntakeError("incomplete_volumes")
        request.state.volumes = volumes
        return Delivery.model_construct(
            **{key: getattr(manifest, key) for key in SubmissionHeader.model_fields},
            expected_count=manifest.expected_count,
            members=members,
        )


async def decode_delivery(request: Request) -> Delivery:
    """在通用 JSON 解析丢失重名键或把小数转成浮点数之前确定传输语义。"""
    media = request.headers.get("content-type", "").split(";")[0].strip().lower()
    try:
        if media == "multipart/form-data" and request.app.state.settings.files:
            return await _multipart(request)
        if media != "application/json":
            raise HTTPException(415)
        value = _decode(await request.body())
        body = Delivery.model_validate(value)
    except ValidationError:
        raise HTTPException(422) from None
    except (ValueError, RecursionError):
        raise HTTPException(400) from None
    check_member_count(request, body.members)
    return body


class BindingReply(BaseModel):
    source: UUID
    revision: int = Field(serialization_alias="bindingRevision")
    contract: UUID = Field(serialization_alias="contractRevision")
    effective_at: datetime = Field(serialization_alias="effectiveAt")


class ReceiptReply(BaseModel):
    submission: UUID
    accepted: Literal[True]
    received: int
    valid_count: int = Field(alias="validCount")
    coverage: Literal["complete", "partial", "unknown"]


class Inspection(UseRequest):
    dataset: UUID | None = None
    quality: bool = Field(
        False,
        description="与 dataset 同用，按目标当前规则预检候选，须具备各来源取证资格。",
    )


class ProgressQuery(UseRequest):
    scope: tuple[str, ...] = ("batch",)
    bindingRevision: int = Field(gt=0, le=2**63 - 1)
    generation: PositionName
    partition: PositionName
    limit: int = Field(20, ge=1, le=100)
    cursor: str | None = Field(None, max_length=100)


class Interval(BaseModel):
    start: Count
    end: Count


class SegmentReceipt(Interval):
    submission: UUID
    receivedAt: datetime
    coverage: Literal["complete", "partial", "unknown"]
    state: Literal["confirmed", "waiting", "incomplete", "conflict"]


class ProgressReply(BaseModel):
    source: UUID
    bindingRevision: int
    generation: PositionName
    partition: PositionName
    mode: SegmentMode | None = None
    confirmedThrough: Count
    resumeCursor: NativeCursor | None = None
    gaps: list[Interval]
    gapsTruncated: bool
    items: list[SegmentReceipt]
    nextCursor: str | None


class QualityPreview(BaseModel):
    requirement: UUID
    verdict: str
    observation: Observation | None = None
    rates: dict[str, float] | None = None
    inherited: int = 0
    rechecked: int = 0


class Review(BaseModel):
    effect: Literal["add", "modify", "exit", "retain", "pending"]
    incoming: int | None
    prior: int | None
    reason: str


class Changes(BaseModel):
    action: ChangeAction
    pending: dict[str, tuple[int, ...]]
    baseContent: UUID | None = None
    selection: UUID | None = None
    differences: list[Review] | None = None
    quality: QualityPreview | None = None


class Original(Part):
    representation: UUID
    start: int
    available: bool


class ReconciliationReply(ReceiptReply):
    originals: list[Original] | None = None
    change: Changes | None = None
    expected: Count | None
    missing: Count | None
    excess: Count | None
    conflicts: tuple[Issue, ...]
    unknown: tuple[Issue, ...]
    target: SourceTarget | None


def receipt_reply(result: Submission):
    batch = result.batch
    return {
        "submission": result.id,
        "accepted": True,
        "received": batch.received,
        "validCount": len(batch.valid),
        "coverage": batch.coverage,
    }


def source_routes(*, files=False) -> APIRouter:
    router = APIRouter()
    add_observation_routes(router)
    formats = {"application/json": {"schema": _delivery_schema()}}
    if files:
        formats["multipart/form-data"] = {
            "schema": {
                "type": "object",
                "required": ["manifest", "volume-0"],
                "description": "manifest 为 JSON 文本。按从零连续编号的 volume-N 上传 UTF-8 JSON 成员数组，摘要使用原文件字节的小写 SHA-256，禁止重复卷。整个表单受请求上限约束。",
                "properties": {
                    "manifest": _delivery_schema(Manifest),
                    "volume-0": {"type": "string", "format": "binary"},
                },
                "patternProperties": {
                    "^volume-[0-9]+$": {"type": "string", "format": "binary"}
                },
            },
            "encoding": {
                "manifest": {"contentType": "application/json"},
                "volume-0": {"contentType": "application/json"},
            },
        }

    def use_case(request, body):
        def confirm(result):
            if isinstance(result, Submission):
                receipt_check(request, ReceiptReply)(receipt_reply(result))
            else:
                receipt_check(request, BindingReply)(result)

        return Sources(request.state.db, body.context(request), confirm=confirm)

    @router.post(
        "/sources",
        status_code=201,
        response_model=BindingReply,
        operation_id="registerSource",
    )
    def register(request: Request, body: Registration):
        return use_case(request, body).register(
            body.source_key,
            body.contract_revision,
            body.trusted_keys,
            body.observation_refs,
            body.field_mappings,
        )

    @router.post(
        "/sources/{id}/bindings",
        status_code=201,
        response_model=BindingReply,
        operation_id="rebindSource",
    )
    def rebind(request: Request, id: UUID, body: Rebinding):
        return use_case(request, body).rebind(
            id,
            body.expected_revision,
            body.contract_revision,
            body.observation_refs,
            body.field_mappings,
        )

    @router.post(
        "/sources/{id}/submissions",
        operation_id="submitBatch",
        status_code=201,
        response_model=ReceiptReply,
        responses={200: {"description": "已核实的原提交", "model": ReceiptReply}},
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": formats,
            }
        },
    )
    def submit(
        request: Request,
        response: Response,
        id: UUID,
        body: Annotated[Delivery, Depends(decode_delivery)],
    ):
        result, created = use_case(request, body).submit(
            id,
            body.binding_revision,
            body.members,
            body.expected_count,
            body.submission_key,
            body.change,
            segment=body.segment,
            volumes=getattr(request.state, "volumes", ()),
            store=request.app.state.originals,
        )
        if not created:
            response.status_code = 200
        return receipt_reply(result)

    @router.get(
        "/sources/{id}/progress",
        response_model=ProgressReply,
        operation_id="inspectSourceProgress",
    )
    def inspect_progress(
        request: Request, id: UUID, query: Annotated[ProgressQuery, Query()]
    ):
        """按绑定、代次、分区查连续接收位置和历史区间。先核 inspect_source_progress。接收进度不代表采用或供应。"""
        return Sources(
            request.state.db,
            query.context(request),
            confirm=receipt_check(request, ProgressReply),
        ).progress(
            id,
            query.bindingRevision,
            query.generation,
            query.partition,
            query.limit,
            query.cursor,
        )

    @router.get(
        "/submissions/{id}",
        response_model=ReconciliationReply,
        response_model_exclude_unset=True,
        operation_id="inspectSubmission",
    )
    def receipt(request: Request, id: UUID, query: Annotated[Inspection, Query()]):
        """须有提交的 receipt，差错路径按 describe 限定。对变化提交指定 dataset 时还核采用权限和各份来源的处理许可。"""
        if query.quality and not query.dataset:
            raise HTTPException(422)
        result, target, visible, pending, assessment = use_case(request, query).receipt(
            id, query.dataset, quality=query.quality
        )
        batch = result.batch

        def permitted(issues):
            return tuple(
                i
                for i in issues
                if tuple(k for k in i.path if isinstance(k, str)) in visible
            )

        reply = receipt_reply(result)
        if result.originals:
            reply["originals"] = result.originals
        if result.change:
            report = {"action": result.change.action, "pending": pending}
            if assessment:
                report.update(
                    baseContent=assessment.base.content if assessment.base else None,
                    selection=assessment.selection,
                    pending={k: () for k in assessment.pending},
                    differences=[
                        Review.model_validate(diff, from_attributes=True)
                        for diff in assessment.differences
                    ],
                )
                if query.quality:
                    result_quality = assessment.quality
                    report["quality"] = QualityPreview(
                        requirement=assessment.requirement,
                        verdict=assessment.verdict,
                        observation=result_quality.observation
                        if result_quality
                        else None,
                        rates=result_quality.observation.rates()
                        if result_quality
                        else None,
                        inherited=result_quality.plan.inherited_count
                        if result_quality
                        else 0,
                        rechecked=len(result_quality.plan.inspect)
                        if result_quality
                        else 0,
                    )
            reply["change"] = report
        return reply | {
            "expected": batch.expected,
            "missing": batch.missing,
            "excess": batch.excess,
            "conflicts": permitted(batch.conflicts),
            "unknown": permitted(batch.unknown),
            "target": target,
        }

    return router
