"""具名计算的可发现契约。计算定义、调用描述、读值和交付查证分开。"""

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import Field, StrictInt

from . import analytics_calculation, computations, evaluations, materializations
from .api import ResponseTooLarge, UseRequest, accept_json, bind_delivery, receipt_check
from .computation.logic import Computation, Parameter, Requirement
from .computation.refs import InputRef
from .computation.request import BoundTarget, Evaluation, ResultRef
from .feedback import Terms, journal
from .governance.records import authorized_transaction
from .model.changes import TimePoint
from .model.descriptor import DataDescriptor, Name, Path, Spec
from .service.description import ENCODING


class Context(UseRequest):
    scope: tuple[Literal["batch"]] = ("batch",)


class Register(Context):
    namespace: Name
    short_key: Name = Field(alias="shortKey")
    definition: Computation


class Revision(Context):
    expected_revision: UUID = Field(alias="expectedRevision")
    definition: Computation


class Stop(Context):
    expected_revision: UUID = Field(alias="expectedRevision")
    basis: Name


class Receipt(Spec):
    definition: UUID
    revision: UUID
    previous: UUID | None
    number: int
    stopped: bool


class Body(Receipt):
    body: Computation


class SlotDescription(Spec):
    source: InputRef
    paths: list[Path]
    requirement: Requirement | None = None


class OutputDescription(Spec):
    key: Name
    shape: Literal["scalar", "record", "collection"]
    fields: tuple[Name, ...]
    inputs: list[SlotDescription]
    parameters: list[Parameter]


class Description(Spec):
    revision: UUID
    outputs: list[OutputDescription]


class Describe(Context):
    outputs: list[Name] = Field(default_factory=list)


class Evaluate(Context):
    evaluation: Evaluation | analytics_calculation.FindingEvaluation
    feedback: Terms | None = None


class ComputationQuery(Evaluate):
    kind: Literal["calculation"]


class Changes(Spec):
    form: Literal[
        "snapshot", "append", "keyed", "multiset", "replace_range", "replace_value"
    ]
    append_only: bool
    key: tuple[Path, ...] = ()
    parent_key: tuple[Path, ...] = ()


class ResolvedInput(Spec):
    source: InputRef
    target: BoundTarget | analytics_calculation.FindingRef
    domain: Name
    paths: tuple[Path, ...]


class Included(Spec):
    key: Name
    mode: Literal["inline", "reference", "adopt"]
    shape: Literal["scalar", "record", "collection"]
    descriptor: DataDescriptor
    changes: Changes
    coverage: Literal["complete", "partial", "unknown"]
    truncated: bool
    members: int | None = Field(
        None,
        description="直接交付的实发数。仅保留、采用或查证时没有完整计数权限则省略。",
    )
    rows: list[dict[str, Any]] | None = None
    result_ref: UUID | None = None
    expires_at: TimePoint | None = None
    content: UUID | None = None
    selection: UUID | None = None
    adopted_at: TimePoint | None = None
    decision: UUID | None = None
    judgment: UUID | None = None
    approval: UUID | None = None
    reused: bool = False
    resolved_inputs: tuple[ResolvedInput, ...] = ()
    evidence: dict[str, Any] = Field(default_factory=dict)


class Unavailable(Spec):
    key: Name
    reason: str


class EvaluationResponse(Spec):
    kind: Literal["calculation"] = "calculation"
    revision: UUID | None = None
    delivery_ref: UUID | None = None
    outputs: list[Included]
    failures: list[Unavailable]
    encoding: dict[str, str] = ENCODING


class ResultDescription(Included):
    state: Literal["available", "closed", "expired"]


class AdoptionQuery(Context):
    requirement: UUID
    previous: UUID | None = Field(
        None, description="原采用请求预期的前次选择。首次采用省略。"
    )
    scopeKey: Name | None = None
    output: Name | None = None
    revision: UUID | None = None
    resultRef: UUID | None = None
    requestRef: str | None = None


class AdoptionReceipt(Spec):
    dataset: UUID
    requirement: UUID
    scope_key: Name | None = None
    previous: UUID | None = None
    output: Name
    selection: UUID
    content: UUID
    decision: UUID
    adopted_at: TimePoint
    request_ref: str
    revision: UUID | None = None
    result_ref: UUID | None = None


class Close(Context):
    basis: Name


class Closed(Spec):
    result_ref: UUID
    state: Literal["closed"]


class Claim(Context):
    kind: Literal["result"]
    result_ref: UUID = Field(alias="resultRef")
    feedback: Terms | None = None
    fields: tuple[Path, ...] = ()
    limit: StrictInt | None = Field(None, ge=0)


def take_result(request, body):
    accept_json(request)
    ctx = body.context(request)
    response, ref, approval = materializations.collect(
        request.state.db,
        ctx,
        body.result_ref,
        body.fields,
        body.limit,
        lambda data: render(request, data),
        journal=journal(ctx, body.feedback),
    )
    bind_delivery(request, ctx, ref, approval, feedback=body.feedback)
    return response


def result_capabilities(db, ctx, ref, files, operation=None):
    from .governance.records import discovery_actions
    from .queries import processing_options

    with authorized_transaction(db, ctx) as tx:
        descriptor, p, shape, complete, model = materializations.discover(
            tx, db, ctx, ref
        )
        actions, _ = discovery_actions(tx, ctx)
        options = None
        if p.recipient == ctx.identity.response_recipient:
            options = processing_options(
                tx, ctx, model, "result", None, p, operation, actions=actions
            )
    operations = [
        {"operation": op, "bindings": [{"operationId": name}]}
        for op, name in (
            ("verify_result", "readResult"),
            ("manage_result", "closeResult"),
            ("verify_delivery", "verifyDelivery"),
        )
        if op in p.actions
    ]
    if options and p.project:
        if "adopt" in actions and complete:
            operations.append(
                {
                    "operation": "adopt",
                    "bindings": [{"operationId": "adoptDataset"}],
                    "conditions": [
                        "current_authorization",
                        "result_available",
                        "destination_required",
                    ],
                }
            )
        for op, name in (
            ("query", "query"),
            ("take_result", "downloadFile" if files else "takeResult"),
        ):
            operations.append(
                {
                    "operation": op,
                    "bindings": [{"operationId": name}],
                    "inputs": [{"kind": "result", "resultRef": str(ref)}],
                    "fields": {
                        "project": sorted(p.project),
                        "add": [],
                        "distinct": [],
                        "filters": [],
                    },
                    "outputs": {
                        "shape": shape,
                        "mediaType": "application/json",
                        "mode": "inline",
                        "encoding": ENCODING,
                    },
                    "conditions": [
                        "current_authorization",
                        "result_available",
                        "response_size",
                    ],
                }
            )
    return {
        "target": ResultRef(kind="result", ref=ref),
        "descriptor": descriptor,
        **(
            {"calculationInput": options.operands}
            if options and operation in (None, "evaluate", "call")
            else {}
        ),
        "operations": operations,
    }, options


def render(request, data):
    result = EvaluationResponse.model_validate(data)
    receipt = result.delivery_ref
    response = JSONResponse(
        result.model_dump(by_alias=True, mode="json", exclude_none=True),
        headers={"X-Delivery-Ref": str(receipt)} if receipt else {},
    )
    if len(response.body) > request.state.db.settings.max_response_bytes:
        raise ResponseTooLarge
    return response


def execute(request, body):
    accept_json(request)
    if body.feedback and not any(
        take.mode == "inline" for take in body.evaluation.outputs
    ):
        raise HTTPException(422, "invalid_query")
    if isinstance(body, ComputationQuery) and any(
        take.mode != "inline" or take.expires_at or take.adopt
        for take in body.evaluation.outputs
    ):
        raise HTTPException(422, "invalid_query")
    ctx = body.context(request)
    deliver = (
        analytics_calculation.deliver
        if isinstance(body.evaluation, analytics_calculation.FindingEvaluation)
        else evaluations.deliver
    )
    response, ref, approval = deliver(
        request.state.db,
        ctx,
        body.evaluation,
        lambda data: render(request, data),
        journal=journal(ctx, body.feedback),
    )
    if approval:
        bind_delivery(request, ctx, ref, approval, feedback=body.feedback)
    return response


def _receipt(saved):
    return Receipt(
        definition=saved.definition,
        revision=saved.revision,
        previous=saved.previous,
        number=saved.number,
        stopped=saved.stopped,
    )


def calculation_routes():
    router = APIRouter()

    def register(request, body, ref=None):
        accept_json(request)
        db, ctx = request.state.db, body.context(request)
        with authorized_transaction(db, ctx) as tx:
            result = computations.register(tx, ctx, body, ref)
            return receipt_check(request, Receipt)(_receipt(result))

    @router.post("/computations", operation_id="registerComputation", status_code=201)
    def create(request: Request, body: Register) -> Receipt:
        """登记固定计算关系和形式要求，不绑定调用参数，不读取成员。"""
        return register(request, body)

    @router.post(
        "/computations/{id}/revisions",
        operation_id="reviseComputation",
        status_code=201,
    )
    def revise(request: Request, id: UUID, body: Revision) -> Receipt:
        """需要该定义的最新前版，旧调用依据保持原解释。"""
        return register(request, body, id)

    @router.post("/computations/{id}/stops", operation_id="stopCalculation")
    def stop(request: Request, id: UUID, body: Stop) -> Receipt:
        """停止指定修订的新调用。历史交接和修订正文仍可依权查证。"""
        db, ctx = request.state.db, body.context(request)
        with authorized_transaction(db, ctx) as tx:
            result = computations.stop(tx, ctx, body.expected_revision, id, body.basis)
            return receipt_check(request, Receipt)(
                _receipt(result).model_copy(update={"stopped": True})
            )

    @router.get("/calculations/{rev}", operation_id="readCalculation")
    def revision(
        request: Request, rev: UUID, options: Annotated[Context, Query()]
    ) -> Body:
        """完整正文需要独立的查看资格。"""
        db, ctx = request.state.db, options.context(request)
        with db.transaction() as tx:
            saved = computations.describe(tx, ctx, rev, full=True)
            return Body(**_receipt(saved).model_dump(), body=saved.body)

    @router.get(
        "/calculations/{rev}/outputs",
        operation_id="describeCalculation",
        response_model_exclude_none=True,
    )
    def describe(
        request: Request, rev: UUID, options: Annotated[Describe, Query()]
    ) -> Description:
        """按实际允许调用的输出端返回所需角色及参数。无需取得定义正文。"""
        db, ctx = request.state.db, options.context(request)
        with db.transaction() as tx:
            return computations.describe(tx, ctx, rev, selected=tuple(options.outputs))

    @router.post(
        "/evaluations", operation_id="evaluate", response_model=EvaluationResponse
    )
    def evaluate(request: Request, body: Evaluate):
        """显式指定端。inline 在当前请求交付，reference 独立保留，adopt 采用到目标。"""
        return execute(request, body)

    @router.get(
        "/datasets/{id}/adoptions",
        operation_id="inspectAdoption",
        response_model_exclude_none=True,
    )
    def original_adoption(
        request: Request, id: UUID, options: Annotated[AdoptionQuery, Query()]
    ) -> AdoptionReceipt:
        """原采用方按当次前态及要求确定唯一决定。只查计算端采用，不重算，不证明已交付。"""
        from .derived import inspect_adoption

        accept_json(request)
        ctx = options.context(request)
        with authorized_transaction(request.state.db, ctx) as tx:
            return inspect_adoption(
                tx,
                ctx,
                id,
                options.requirement,
                scope=options.scopeKey,
                previous=options.previous,
                output=options.output,
                revision=options.revision,
                result_ref=options.resultRef,
                request_ref=options.requestRef,
            )

    @router.get(
        "/results/{ref}", operation_id="readResult", response_model_exclude_none=True
    )
    def read_result(
        request: Request, ref: UUID, options: Annotated[Context, Query()]
    ) -> ResultDescription:
        """查可见描述与现有期限。该接口不发送数据正文。"""
        db, ctx = request.state.db, options.context(request)
        with authorized_transaction(db, ctx) as tx:
            return materializations.describe(tx, db, ctx, ref)

    @router.post("/results/{ref}/closures", operation_id="closeResult")
    def close_result(request: Request, ref: UUID, body: Close) -> Closed:
        """停止通过这份引用继续使用。历史交接和已独立采用的内容另据原依据核查。"""
        db, ctx = request.state.db, body.context(request)
        with authorized_transaction(db, ctx) as tx:
            return materializations.close(tx, db, ctx, ref, body.basis)

    return router
