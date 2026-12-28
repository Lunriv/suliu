"""T15 同步 JSON 入口。绑定引用实际 OpenAPI 操作，动态内容由当前资格决定。"""

from datetime import datetime
from hashlib import sha256
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    model_validator,
)

from . import calculation_api, managed, queries, supply
from .analytics_results import ResultRequest
from .api import UseRequest, bind_delivery
from .api import accept_json as _accept
from .computation.plan import MAX_ADDITION_PRECISION, CalculationError, Output, Plan
from .computation.request import Binding
from .feedback import FeedbackSummary, Terms, journal
from .governance.policy import Combination
from .model.changes import TimePoint
from .model.descriptor import DataDescriptor, Draft, Path
from .model.registry import RetirementDecision
from .model.targets import Mask, Reference
from .model.validation import Predicate
from .search_api import SearchRequest, SearchResponse, search
from .service.description import ENCODING, encode_members
from .service.exchange import Exchange
from .sources import SourceTarget
from .storage import TimeBasis


class Context(UseRequest):
    scope: tuple[Literal["batch"]] = ("batch",)


Operation = Literal[
    "register_work",
    "inspect_work",
    "cancel_work",
    "manage_budget",
    "submit_feedback",
    "review_feedback",
    "subscribe",
    "review_change",
    "register_search_space",
    "search",
    "analyze",
    "explore",
    "profile",
    "adopt_finding",
    "register_computation",
    "revise_computation",
    "describe_calculation",
    "call",
    "stop_calculation",
    "evaluate",
    "retain",
    "manage_result",
    "verify_result",
    "take_result",
    "register_virtual",
    "prepare_release",
    "select_release",
    "verify_release",
    "withdraw_release",
    "register_dataset",
    "register_asset",
    "manage_asset",
    "register_product",
    "manage_product",
    "manage_dataset",
    "adopt",
    "assess_quality",
    "approve_quality",
    "resolve_identity",
    "register",
    "revise",
    "compare",
    "issue",
    "retire",
    "register_source",
    "manage_source_metadata",
    "inspect_source_progress",
    "inspect_changes",
    "rebind",
    "submit",
    "receipt",
    "catalog",
    "catalog_search",
    "catalog_fields",
    "query",
    "describe",
    "describe_revision",
    "verify_delivery",
    "trace",
    "export_lineage",
    "bind_delivery_destination",
    "withdraw",
    "read_withdrawal",
    "dispose_representation",
    "verify_disposition",
]


Kind = Literal["source_slice", "dataset", "content"]
PublicTarget = SourceTarget | managed.Current | managed.Content


class Discovery(Context):
    resultRef: UUID | None = None
    kind: Literal["source_slice", "dataset", "content", "product", "asset"] = (
        "source_slice"
    )
    supply: bool = Field(
        False, description="按正式供应选择解析目标，独立于数据集当前采用。"
    )
    dataset: UUID | None = None
    scopeKey: str | None = Field(None, min_length=1)
    validAt: TimePoint | None = Field(
        None, description="仅数据集。带时区的有效时点，默认按当前采用重述。"
    )
    knownAt: TimePoint | None = Field(
        None, description="仅数据集。按采用截止还原，含该时刻。"
    )
    target: UUID | None = None
    revision: UUID | None = None
    operation: Operation | None = None


class Catalog(Context):
    kind: Kind = "source_slice"
    cursor: UUID | None = None
    limit: int | None = Field(None, gt=0)


class Explanation(Context):
    target: UUID | None = None


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["source", "dataset"]
    ordinal: StrictInt = Field(ge=0, le=0)
    target: Reference | managed.Current | managed.Content
    revision: UUID | None = None


class QueryRequest(Context, json_schema_extra={"x-suliu-variant": "data"}):
    feedback: Terms | None = None
    inputs: tuple[Input]
    projection: tuple[Output, ...] = Field(
        min_length=1,
        description="key 在本次结果内唯一。直接投影用 fields.project 路径，加法的 path 和 add 均取自 fields.add。",
    )
    filter: Predicate | None = Field(
        None, description="直接选用 fields.filters 中的一项，固定路径、操作和参数。"
    )
    distinct: StrictBool = False
    limit: StrictInt | None = Field(None, ge=0)
    require_complete: StrictBool = Field(False, alias="requireComplete")


class SupplyQuery(Context, json_schema_extra={"x-suliu-variant": "supply"}):
    """固定一个供应选择。角色与序号在请求内唯一，可重复绑定端口。各投影按角色与序号定位，输出键全局唯一。"""

    feedback: Terms | None = None
    inputs: tuple[supply.SupplyInput, ...] = Field(min_length=1)
    projection: tuple[supply.Projection, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def assignments(self):
        supply.validate_slots(self.inputs, self.projection)
        return self


class Verification(Context):
    view: Literal["detail", "resume"] = Field(
        "detail",
        description="文件交付可选 resume，仅返回续领所需的原交付引用和已证卷号。",
    )


class ResumeBasis(BaseModel, extra="forbid"):
    deliveryRef: UUID
    confirmed: list[StrictInt]


class Resume(BaseModel, extra="forbid"):
    deliveryRef: UUID
    number: StrictInt = Field(
        ge=0, description="从零起算，按原卷续领或重传，不接受字节偏移。"
    )
    confirmed: list[StrictInt] = Field(
        min_length=1,
        description="复制查证结果 file.confirmed 或 view=resume 的 confirmed，保留缺口。",
    )


class Download(BaseModel, extra="forbid"):
    query: QueryRequest | SupplyQuery
    mediaType: Literal["application/json"]
    volumeMembers: StrictInt | None = Field(
        None,
        gt=0,
        le=2**63 - 1,
        description="按请求端口顺序分卷，须有交付查证资格。省略则单卷。整份查询结果和各卷均受响应上限约束。",
    )
    resume: Resume | None = None

    @model_validator(mode="after")
    def original_agreement(self):
        if self.resume and self.query.feedback:
            raise ValueError("feedback_not_allowed_on_resume")
        return self


class PortResult(BaseModel):
    role: str
    ordinal: int
    port: str
    descriptor: DataDescriptor
    result: list[dict[str, Any]]
    coverage: str


class SupplyResponse(BaseModel):
    deliveryRef: UUID
    resolvedInputs: list[supply.SupplyInput]
    outputs: list[PortResult]
    encoding: dict[str, str]
    consistency: Literal["fixed_selection"]


class PortDescription(BaseModel):
    input: supply.SupplyInput
    descriptor: DataDescriptor
    project: list[Path]


class RelationQuery(Context):
    """兼容既有等值准入检查。实际求值通过 calculation 的 Join 声明输出。"""

    combination: Combination
    validAt: TimePoint

    @model_validator(mode="after")
    def inspection_only(self):
        if self.combination.operation != "equality":
            raise ValueError("equality_required")
        return self


class ActualContent(BaseModel):
    content: UUID
    selection: UUID | None
    scopeKey: str | None
    timeBasis: TimeBasis | None = None


class QueryResponse(BaseModel):
    contents: list[ActualContent] | None = None
    deliveryRef: UUID
    resolvedInputs: list[Input]
    descriptor: DataDescriptor
    encoding: dict[str, str]
    result: list[dict[str, Any]]
    coverage: Literal["complete", "partial", "unknown"]
    truncated: bool
    multiplicity: Literal["distinct", "bag"]
    limitations: list[str]


class FileManifest(BaseModel):
    mediaType: Literal["application/json"]
    membersPerVolume: int
    volumeCount: int
    members: int
    documentSha256: str = Field(
        description="分卷前整份查询响应的 UTF-8 摘要。每卷实际字节按 X-Volume-SHA256 校验。"
    )


class VolumeDescription(FileManifest):
    number: int
    start: int
    length: int


class DownloadedRecords(QueryResponse):
    volume: VolumeDescription


class DownloadedPorts(SupplyResponse):
    volume: VolumeDescription


class Attempt(BaseModel):
    number: int
    observedBytes: int | None
    observation: Literal[
        "complete", "not_started", "headers_only", "body_unknown", "unconfirmed"
    ]


class FileProgress(FileManifest):
    lastAttempt: Attempt
    confirmed: list[int]
    pending: list[int]
    missing: list[int]
    continuousMembers: int
    providedMembers: int
    attempts: int


class CatalogEntry(BaseModel):
    target: PublicTarget
    revision: UUID
    description: dict[str, str | UUID]


class CatalogPage(BaseModel):
    items: list[CatalogEntry]
    nextCursor: UUID | None


class FieldUses(BaseModel):
    project: list[Path]
    add: list[Path]
    distinct: list[Path]
    filters: list[Predicate]


class CalculationInput(BaseModel):
    """输入侧当前允许的字段和处理方式。调用和组合另需获准。"""

    project: list[Path]
    expression: list[Path]
    masks: list[Mask]
    filters: list[Predicate]
    count: bool


class Capability(BaseModel):
    ports: list[PortDescription] | None = None
    operation: Operation
    bindings: list[dict[Literal["operationId"], str]]
    inputs: (
        list[
            Input | ResultRequest | Binding | supply.SupplyInput | dict[str, str | int]
        ]
        | None
    ) = None
    outputs: dict[str, str | dict[str, str]] | None = None
    fields: FieldUses | None = None
    constraints: dict[str, Any] | None = None
    conditions: list[str] | None = None


class SupplyEntry(supply.SupplyTarget):
    description: dict[str, str | bool | UUID]


class Capabilities(BaseModel):
    calculationInput: CalculationInput | None = None
    supplies: list[SupplyEntry] | None = None
    version: Literal["v1"]
    operations: list[Capability]
    constraints: dict[str, int | datetime]
    conditions: list[str] | None = None
    target: PublicTarget | supply.SupplyTarget | calculation_api.ResultRef | None = None
    revision: UUID | None = None
    descriptor: DataDescriptor | None = None


class RevisionInfo(BaseModel):
    revision: UUID
    definitionRef: UUID | None = None
    number: int | None = None
    historical: bool | None = None
    retirements: list[RetirementDecision] | None = None
    issued: bool | None = None
    definition: Draft | None = None
    structureVersion: str | None = None
    semanticVersion: str | None = None
    descriptor: DataDescriptor | None = None


class PortReceipt(BaseModel):
    role: str
    ordinal: int
    port: str
    members: int
    coverage: str


class ProcessedTarget(BaseModel):
    kind: Literal["evaluation"]
    ref: UUID


class Provided(BaseModel):
    key: str
    members: int
    coverage: Literal["complete", "partial", "unknown"]
    truncated: bool
    mode: Literal["inline", "reference", "adopt"] | None = None
    fields: list[Path] | None = None


class DeliveryDetail(BaseModel):
    feedback: FeedbackSummary | None = None
    processing: str | None = None
    provided: list[Provided] | None = None
    file: FileProgress | None = None
    supplySelection: UUID | None = None
    release: UUID | None = None
    ports: list[PortReceipt] | None = None
    contents: list[ActualContent] | None = None
    deliveryRef: UUID
    target: PublicTarget | supply.SupplyTarget | ProcessedTarget
    revision: UUID | None = None
    purpose: str
    recipient: str
    boundary: Literal["asgi.response.body"]
    evidence: Literal["L0"] | None
    observation: Literal[
        "complete",
        "partial",
        "not_started",
        "headers_only",
        "body_unknown",
        "unconfirmed",
    ]
    confirmedAt: datetime | None
    observedBytes: int | None
    providedMembers: int | None
    authorizedMembers: int
    coverage: Literal["complete", "partial", "unknown"]
    truncated: bool
    missing: list[str]


class ServiceError(BaseModel):
    reason: str
    requestRef: str
    location: str | None = None


def _target(options):
    if options.kind != "dataset" and (options.validAt or options.knownAt):
        raise HTTPException(422, "invalid_request")
    if options.kind == "content" and options.dataset and not options.scopeKey:
        return managed.Content(
            kind="content", ref=options.target, dataset=options.dataset
        )
    if options.kind == "dataset" and not options.dataset:
        return managed.Current(
            kind="dataset",
            ref=options.target,
            scope_key=options.scopeKey,
            valid_at=options.validAt,
            known_at=options.knownAt,
        )
    if options.kind == "source_slice" and not options.dataset and not options.scopeKey:
        return SourceTarget(options.target)
    raise HTTPException(422, "invalid_request")


def _input(target, rev):
    if not isinstance(target, SourceTarget):
        return Input(role="dataset", ordinal=0, target=target, revision=rev)
    return Input(
        role="source",
        ordinal=0,
        target=Reference(kind="source_slice", ref=target.ref),
        revision=rev,
    )


_ADDITIONAL_OPERATIONS = {
    "catalog_search": ["searchCatalog"],
    "catalog_fields": ["listCatalogFields"],
    "export_lineage": ["exportLineage"],
    "bind_delivery_destination": ["bindDeliveryDestination"],
    "inspect_source_progress": ["inspectSourceProgress"],
    "inspect_changes": ["inspectDatasetChanges"],
    "manage_source_metadata": [
        "recordSchemaObservation",
        "listSchemaObservations",
        "getSchemaObservation",
        "compareSchemaObservations",
    ],
    "adopt": ["adoptDataset", "inspectAdoption"],
    "register_work": ["registerWork", "resumeWork", "repeatWork"],
    "inspect_work": ["inspectWork", "findWork", "inspectRun", "listWorkRuns"],
    "cancel_work": ["cancelWork"],
    "manage_budget": [
        "setBudget",
        "adjustBudget",
        "inspectBudget",
        "inspectUsage",
        "findUsage",
        "settleUsage",
    ],
    "submit_feedback": ["attachMaterials"],
    "review_feedback": [
        "bindFeedback",
        "reviewMaterial",
        "acknowledgeSubscription",
        "inspectMaterial",
    ],
    "subscribe": [
        "subscribe",
        "inspectSubscription",
        "pullSubscription",
        "changeSubscription",
        "inspectNotification",
        "acknowledgeNotification",
    ],
    "review_change": ["createChange", "reviewChange", "inspectChange"],
    "register_search_space": ["registerSearchSpace"],
    "search": ["query"],
    "analyze": ["analyze", "assessClaim", "describeFinding", "inspectFindingValue"],
    "explore": ["explore"],
    "profile": ["profileData"],
    "adopt_finding": ["createFinding", "reviseFinding"],
    "register_computation": ["registerComputation"],
    "revise_computation": ["reviseComputation"],
    "describe_calculation": ["readCalculation"],
    "call": ["describeCalculation", "query", "evaluate"],
    "stop_calculation": ["stopCalculation"],
    "evaluate": ["query", "evaluate"],
    "retain": ["evaluate"],
    "manage_result": ["closeResult"],
    "verify_result": ["readResult"],
    "register_virtual": ["changeDataset"],
}


def _binding(operation):
    if operation in _ADDITIONAL_OPERATIONS:
        return {
            "operation": operation,
            "bindings": [
                {"operationId": key} for key in _ADDITIONAL_OPERATIONS[operation]
            ],
        }
    return {
        "operation": operation,
        "bindings": [
            {
                "operationId": {
                    "catalog": "listCatalog",
                    "register": "registerDefinition",
                    "register_dataset": "registerDataset",
                    "register_asset": "registerAsset",
                    "manage_asset": "changeDataset",
                    "register_product": "registerProduct",
                    "prepare_release": "prepareRelease",
                    "select_release": "selectRelease",
                    "verify_release": "verifyRelease",
                    "withdraw_release": "withdrawRelease",
                    "manage_product": "changeProduct",
                    "manage_dataset": "changeDataset",
                    "assess_quality": "judgeQuality",
                    "approve_quality": "judgeQuality",
                    "resolve_identity": "resolveIdentity",
                    "revise": "reviseDefinition",
                    "compare": "compareRevisions",
                    "issue": "issueRevision",
                    "retire": "retireRevision",
                    "register_source": "registerSource",
                    "rebind": "rebindSource",
                    "submit": "submitBatch",
                    "receipt": "inspectSubmission",
                    "query": "query",
                    "describe": "readRevision",
                    "describe_revision": "readRevision",
                    "verify_delivery": "verifyDelivery",
                    "trace": "trace",
                    "withdraw": "withdraw",
                    "read_withdrawal": "readWithdrawal",
                    "dispose_representation": "disposeRepresentation",
                    "verify_disposition": "verifyDisposition",
                }[operation]
            }
        ],
    }


def _render(result, ref, model, visible, cap, target, file=None):
    read = result.read
    response = QueryResponse(
        deliveryRef=ref,
        resolvedInputs=[
            _input(
                target,
                read.slice.model.revision if visible else None,
            )
        ],
        **(
            {
                "contents": [
                    ActualContent(
                        content=g.content,
                        selection=g.adoption,
                        scopeKey=g.scope or None,
                        **({"timeBasis": g.basis} if g.basis else {}),
                    )
                    for g in read.slice.selections
                ]
            }
            if not isinstance(target, SourceTarget)
            else {}
        ),
        descriptor=model,
        encoding=ENCODING,
        result=encode_members(result),
        coverage=model.coverage,
        truncated=read.truncated,
        multiplicity="distinct" if result.bound.plan.distinct else "bag",
        limitations=(["truncated"] if read.truncated else [])
        + (
            ["input_" + read.slice.coverage]
            if read.slice.coverage != "complete"
            else []
        )
        + (["unstable_prefix"] if read.truncated and not model.ordered else []),
    )
    excluded = {}
    if not response.contents:
        excluded["contents"] = True
    elif not response.contents[0].timeBasis:
        excluded["contents"] = {"__all__": {"timeBasis"}}
        if isinstance(target, managed.Current):
            excluded["resolvedInputs"] = {
                "__all__": {"target": {"valid_at", "known_at"}}
            }
    return _json_delivery(response, ref, cap, excluded, file)


def _json_delivery(response, ref, cap, excluded=None, file=None):
    document = response.model_dump(mode="json", by_alias=True, exclude=excluded)
    rendered = JSONResponse(document, headers={"X-Delivery-Ref": str(ref)})
    if len(rendered.body) > cap:
        raise HTTPException(422, "response_limit")
    if not file:
        return rendered
    payload = file.partition(document, rendered.body, rendered.render, cap)
    file.digest = sha256(payload).digest()
    rendered.body = payload
    rendered.headers["Content-Length"] = str(len(payload))
    rendered.headers["Content-Disposition"] = (
        f'attachment; filename="{ref}-{file.number}.json"'
    )
    rendered.headers["X-Volume-SHA256"] = file.digest.hex()
    return rendered


def _file_binding(operations, allowed, mounted):
    if "downloadFile" not in mounted:
        return
    resume = "verify_delivery" in allowed and "verifyDelivery" in mounted
    for entry in operations:
        if entry["operation"] == "query":
            entry["bindings"].append({"operationId": "downloadFile"})
            entry["constraints"].update(
                fileFormat="application/json",
                resume="confirmed_volumes" if resume else "unavailable",
                volumeUnit="members" if resume else "single",
            )
            if resume:
                entry["constraints"]["resumeView"] = "resume"


def _processing_entries(target, revision, options: queries.ProcessingOptions | None):
    """观察沿用查询输入。求值须把角色放在 evaluation.inputs 的 source 内。"""
    if not options or not options.offers:
        return
    fields = options.fields
    retained = isinstance(target, calculation_api.ResultRef)
    item = (
        ResultRequest(role="result", ordinal=0, target=target)
        if retained
        else _input(target, revision)
    )
    for action, constraints in sorted(options.offers.items()):
        entry = _binding(action)
        conditions = [
            "current_authorization",
            "coverage",
            "execution_budget",
            "response_size",
        ]
        if retained:
            conditions.append("result_available")
        inputs = [item]
        shown = fields
        if action in ("evaluate", "call"):
            inputs = [
                Binding(
                    source={"role": item.role, "ordinal": item.ordinal},
                    target=item.target,
                    **({} if retained else {"revision": revision}),
                )
            ]
            conditions.extend(
                [
                    "input_compatibility",
                    "combination_authorization",
                    "output_disclosure",
                ]
            )
            if action == "call":
                conditions.append("active_calculation_revision")
        else:
            if action == "analyze":
                # 已知数据目标只绑定测量。复核和读取发现另需各自的确定引用。
                entry["bindings"] = [{"operationId": "analyze"}]
                project = constraints["parameters"]["frequency"]["measure"]
                conditions.append("method_parameters")
            elif action in ("profile", "explore"):
                project = constraints["paths"]
                if action == "explore":
                    conditions.append("new_evidence")
                conditions.append("exploration_budget")
                if not retained:
                    conditions.append("compatible_reference")
            else:
                project = list(constraints["textPaths"])
                if constraints["vectorSpaces"]:
                    conditions.append("vector_compatibility")
                    for space in constraints["vectorSpaces"]:
                        project.extend((space["vectorPath"], space["spacePath"]))
                    project = list(dict.fromkeys(project))
            shown = {
                "project": project,
                "filters": []
                if action in ("profile", "explore") or retained
                else fields["filters"],
                "add": [],
                "distinct": [],
            }
        yield entry | {
            "inputs": inputs,
            "fields": shown,
            "constraints": constraints,
            "conditions": conditions,
            "outputs": {
                "shape": {
                    "search": "ranked_hits",
                    "analyze": "analysis",
                    "explore": "exploration",
                    "profile": "profile",
                    "evaluate": "independent_ports",
                    "call": "independent_ports",
                }[action],
                "mediaType": "application/json",
                "mode": "inline",
                **({"next": "nextAfter"} if action == "search" else {}),
            },
        }


def _mounted(request: Request, spec: dict):
    """候选来自授权和目标描述，实际入口以当前应用的 OpenAPI 为准。"""
    available = request.app.state.operation_ids
    for item in spec["operations"]:
        item["bindings"] = [
            b for b in item["bindings"] if b["operationId"] in available
        ]
    spec["operations"] = [item for item in spec["operations"] if item["bindings"]]
    # 输入域只描述可用字段，发起求值的权限可能属于另一个域。
    if available.isdisjoint(_ADDITIONAL_OPERATIONS["evaluate"]):
        spec.pop("calculationInput", None)
    if "query" not in available:
        spec.pop("supplies", None)
    return spec


def service_routes(*, files=False):
    from .catalog_api import add_catalog_routes
    from .feedback_exchange_api import Batch, SnapshotClaim, take_snapshot

    router = APIRouter(
        responses={
            403: {"model": ServiceError, "description": "目标可见，操作未获准"},
            404: {"model": ServiceError, "description": "目标不可见或不存在"},
            409: {"model": ServiceError, "description": "修订、游标或输入范围冲突"},
            422: {"model": ServiceError, "description": "请求、计算能力或结果限制"},
            "default": {
                "model": ServiceError,
                "description": "按 reason 处理失败，requestRef 用于核查",
            },
        }
    )

    add_catalog_routes(router)

    @router.get("/catalog", operation_id="listCatalog", response_model=CatalogPage)
    def catalog(request: Request, options: Annotated[Catalog, Query()]):
        _accept(request)
        db = request.state.db
        limit = min(options.limit or db.settings.max_members, db.settings.max_members)
        items, cursor = queries.catalog(
            db, options.context(request), options.cursor, limit, options.kind
        )
        return {
            "items": [
                {
                    "target": target,
                    "revision": rev,
                    "description": {
                        "operationId": "getCapabilities",
                        "target": target.ref,
                        **(
                            {}
                            if isinstance(target, SourceTarget)
                            else {"kind": target.kind}
                        ),
                        **(
                            {"dataset": target.dataset}
                            if isinstance(target, managed.Content)
                            else {}
                        ),
                    },
                }
                for target, rev in items
            ],
            "nextCursor": cursor,
        }

    @router.get(
        "/capabilities",
        operation_id="getCapabilities",
        response_model=Capabilities,
        response_model_exclude_unset=True,
    )
    def capabilities(request: Request, options: Annotated[Discovery, Query()]):
        """不指定目标时给出候选操作。指定 target 或 resultRef 后，按当前权限给出可用输入和待核条件。

        - 普通查询、检索、分析和探索复制对应操作的 inputs。结果领取和结果查询把 inputs[0] 的字段直接放入请求。
        - 检索使用 constraints.kind，按 required 中的一种方式提交参数。文本路径选自 textPaths，向量空间选自 vectorSpaces。
        - 分析按 constraints.parameters[method] 选字段。点号表示嵌套参数，例如 comparison.path。探索选用 constraints.paths，explicitPaths 中的路径必须显式指定。
        - 求值复制到 evaluation.inputs，角色按定义匹配。evaluate 提供 definition，call 提供获准的 revision。经 query 调用时另带 constraints.queryKind 作为 kind。
        - 正式供应沿 supplies.description 获取 ports，按需复制 input，用角色与序号限定每项投影。
        """
        _accept(request)
        db = request.state.db
        ctx = options.context(request)
        spec = {
            "version": "v1",
            "operations": [],
            "constraints": {
                "maxRequestBytes": db.settings.max_request_bytes,
                "maxResponseBytes": db.settings.max_response_bytes,
                "maxMembers": db.settings.max_members,
                "maxCalculationSteps": db.settings.max_calculation_steps,
                "maxCalculationWork": db.settings.max_calculation_work,
                "maxCalculationBytes": db.settings.max_calculation_bytes,
                "calculationTimeoutMs": db.settings.calculation_timeout_ms,
                "statementTimeoutMs": db.settings.statement_timeout_ms,
            },
        }
        if options.resultRef:
            if options.kind != "source_slice" or any(
                (
                    options.target,
                    options.dataset,
                    options.validAt,
                    options.knownAt,
                    options.supply,
                    options.scopeKey,
                    options.revision,
                )
            ):
                raise HTTPException(422, "invalid_request")
            result, processing = calculation_api.result_capabilities(
                db, ctx, options.resultRef, files, options.operation
            )
            spec.update(result)
            spec["operations"].extend(
                _processing_entries(result["target"], None, processing)
            )
            if options.operation:
                spec["operations"] = [
                    op
                    for op in spec["operations"]
                    if op["operation"] == options.operation
                ]
            return _mounted(request, spec)
        if options.supply:
            if (
                not options.target
                or options.kind == "source_slice"
                or any(
                    (
                        options.dataset,
                        options.scopeKey,
                        options.revision,
                        options.validAt,
                        options.knownAt,
                    )
                )
            ):
                raise HTTPException(422, "invalid_request")
            target = supply.SupplyTarget(kind=options.kind, ref=options.target)
            ports, allowed = supply.describe(db, ctx, target)
            spec.update(target=target)
            if options.operation in (None, "query"):
                spec["operations"].append(
                    _binding("query")
                    | {
                        "ports": ports,
                        "inputs": [p["input"] for p in ports],
                        "outputs": {
                            "shape": "independent_ports",
                            "mediaType": "application/json",
                            "mode": "inline",
                            "encoding": ENCODING,
                            "evidence": "L0",
                        },
                        "constraints": {
                            "inputKey": "role,ordinal",
                            "outputKeys": "unique",
                            "projection": "role,ordinal,path,key",
                            "repeatPort": "allowed",
                            "maxTotalInputMembers": db.settings.max_members,
                            "consistency": "fixed_selection",
                        },
                        "conditions": [
                            "current_authorization",
                            "current_selection",
                            "response_size",
                            "execution_budget",
                        ],
                    }
                )
            if "verify_delivery" in allowed and options.operation in (
                None,
                "verify_delivery",
            ):
                spec["operations"].append(_binding("verify_delivery"))
            if files and "export" in allowed:
                _file_binding(
                    spec["operations"], allowed, request.app.state.operation_ids
                )
            return _mounted(request, spec)
        if options.target is None:
            if (
                options.revision
                or options.dataset
                or options.scopeKey
                or options.validAt
                or options.knownAt
            ):
                raise HTTPException(422, "target_required")
            actions, targets = queries.root_operations(db, ctx)
            if targets or "catalog" in actions:
                actions.add("catalog_search")
            if targets or "describe" in actions:
                actions.add("catalog_fields")
            if targets and options.operation in (None, "query"):
                spec["supplies"] = [
                    t
                    | {
                        "description": {
                            "operationId": "getCapabilities",
                            "target": t["ref"],
                            "kind": t["kind"],
                            "supply": True,
                        }
                    }
                    for t in targets
                ]
            spec["conditions"] = ["target_authorization"]
        else:
            target, revision, descriptor, allowed, limits, processing = (
                queries.capabilities(
                    db, ctx, _target(options), options.revision, options.operation
                )
            )
            if processing and options.operation in (None, "evaluate", "call"):
                spec["calculationInput"] = processing.operands
            spec.update(target=target, revision=revision)
            actions = set()
            if "list" in allowed:
                actions.add("catalog")
            if "verify_delivery" in allowed:
                actions.add("verify_delivery")
            if descriptor:
                actions.add("describe")
                spec["descriptor"] = descriptor.model_dump(mode="json", by_alias=True)
                spec["constraints"].update(limits)
            if processing and (
                processing.fields["project"] or processing.fields["add"]
            ):
                actions.add("query")
        for action in sorted(actions - {"submit_file"}):
            if options.operation and options.operation != action:
                continue
            entry = _binding(action)
            if action == "register_work" and "inspect_work" in actions:
                entry["bindings"].extend(
                    [
                        {"operationId": "previewMaintenance"},
                        {"operationId": "recomputeRun"},
                    ]
                )
            if action == "subscribe":
                entry["bindings"].append(
                    {"operationId": "downloadFile" if files else "takeResult"}
                )
                entry["constraints"] = {
                    "snapshotKind": "subscription",
                    "firstChange": 1,
                }
            if (
                action == "describe"
                and options.target
                and not isinstance(target, SourceTarget)
            ):
                entry["bindings"] = [
                    {
                        "operationId": "readDatasetRevision"
                        if isinstance(target, managed.Content)
                        else "getCapabilities"
                    }
                ]
            if action == "query":
                entry.update(
                    inputs=[_input(target, revision)]
                    if options.target
                    else [
                        {
                            "role": "source" if k == "source_slice" else "dataset",
                            "ordinal": 0,
                            "kind": k,
                        }
                        for k in ("source_slice", "dataset", "content")
                    ],
                    outputs={
                        "shape": "records",
                        "mediaType": "application/json",
                        "encoding": ENCODING,
                        "mode": "inline",
                        "evidence": "L0",
                    },
                    constraints={
                        "maxFilters": 1,
                        "maxAdditionPrecision": MAX_ADDITION_PRECISION,
                        "additionPrecisionRule": "max(p1-s1,p2-s2)+max(s1,s2)+1",
                        "outputKeys": "unique",
                    },
                    conditions=[
                        "current_authorization",
                        "response_size",
                        "execution_budget",
                    ],
                )
                if options.target:
                    entry["fields"] = processing.fields
                    if processing.fields["add"]:
                        entry["conditions"].append("same_dimension_and_unit")
            if files and action == "submit" and "submit_file" in actions:
                entry["constraints"] = {
                    "upload": "multipart/form-data",
                    "volume": "application/json",
                    "digest": "sha256",
                }
            spec["operations"].append(entry)
        if options.target:
            if files and "export" in allowed:
                _file_binding(
                    spec["operations"], allowed, request.app.state.operation_ids
                )
            spec["operations"].extend(_processing_entries(target, revision, processing))
        return _mounted(request, spec)

    @router.get(
        "/revisions/{rev}",
        operation_id="readRevision",
        response_model=RevisionInfo,
        response_model_exclude_unset=True,
    )
    def revision(request: Request, rev: UUID, options: Annotated[Explanation, Query()]):
        _accept(request)
        return queries.revision_info(
            request.state.db, options.context(request), rev, options.target
        )

    @router.get(
        "/datasets/{id}/revisions/{rev}",
        operation_id="readDatasetRevision",
        response_model_exclude_unset=True,
    )
    def dataset_revision(
        request: Request, id: UUID, rev: UUID, options: Annotated[Context, Query()]
    ):
        _accept(request)
        target = managed.Content(kind="content", ref=rev, dataset=id)
        _, revision, descriptor, *_ = queries.capabilities(
            request.state.db, options.context(request), target, None, "describe"
        )
        if not descriptor:
            raise HTTPException(403, "forbidden")
        return {
            "target": target,
            "revision": revision,
            "descriptor": descriptor.model_dump(mode="json", by_alias=True),
        }

    @router.post(
        "/queries",
        operation_id="query",
        response_model=QueryResponse
        | SupplyResponse
        | SearchResponse
        | calculation_api.EvaluationResponse,
        responses={
            200: {
                "headers": {
                    "X-Delivery-Ref": {
                        "schema": {"type": "string", "format": "uuid"},
                        "description": "交付查证引用。仅收到响应头不能证明完整交付。",
                    }
                }
            }
        },
    )
    def query(
        request: Request,
        body: QueryRequest
        | RelationQuery
        | SupplyQuery
        | SearchRequest
        | calculation_api.ComputationQuery
        | calculation_api.Claim,
    ):
        """按 descriptor.fields 中的局部键和 encoding 递归解码，结合 coverage 和 truncated 判断完整性。"""
        if isinstance(body, SearchRequest):
            return search(request, body)
        if isinstance(body, calculation_api.Claim):
            return calculation_api.take_result(request, body)
        if isinstance(body, calculation_api.ComputationQuery):
            return calculation_api.execute(request, body)
        return execute(request, body)

    if not files:

        @router.post(
            "/deliveries",
            operation_id="takeResult",
            response_model=calculation_api.EvaluationResponse | Batch,
        )
        def claim(request: Request, body: calculation_api.Claim | SnapshotClaim):
            """按当前权限领取独立保留的输出端或给定基准与代次的订阅快照。"""
            if isinstance(body, SnapshotClaim):
                return take_snapshot(request, body)
            return calculation_api.take_result(request, body)
    else:

        @router.post(
            "/deliveries",
            operation_id="downloadFile",
            response_model=DownloadedRecords
            | DownloadedPorts
            | calculation_api.EvaluationResponse
            | Batch,
            responses={
                200: {
                    "headers": {
                        "X-Delivery-Ref": {
                            "schema": {"type": "string", "format": "uuid"}
                        },
                        "X-Volume-SHA256": {
                            "schema": {"type": "string"},
                            "description": "本卷原始 UTF-8 字节的小写 SHA-256。",
                        },
                    }
                }
            },
        )
        def download(
            request: Request, body: Download | calculation_api.Claim | SnapshotClaim
        ):
            """领取独立保留的结果、订阅快照或文件。文件首领返回第零卷。查询响应增加 volume，描述卷号、卷数、成员起点和长度。按原查询与分卷要求续领，先查证已证卷号。各端口顺序拼接 result 数组，禁止以单卷推定整批完整。"""
            if isinstance(body, SnapshotClaim):
                return take_snapshot(request, body)
            if isinstance(body, calculation_api.Claim):
                return calculation_api.take_result(request, body)
            resume = body.resume
            file = Exchange(
                sha256(
                    body.model_dump_json(
                        exclude={"resume": True, "query": {"feedback"}}
                    ).encode()
                ).hexdigest(),
                body.volumeMembers,
            )
            if resume:
                file.original = resume.deliveryRef
                file.number = resume.number
                file.confirmed = tuple(resume.confirmed)
            if not resume and body.volumeMembers:
                file.resume_budget = request.state.db.settings.max_request_bytes - len(
                    body.model_dump_json(
                        exclude_unset=True, exclude={"resume"}
                    ).encode()
                )
            return execute(request, body.query, file)

    def execute(request, body, file=None):
        _accept(request)
        if isinstance(body, SupplyQuery):
            db = request.state.db
            ctx = body.context(request)
            if max(len(body.inputs), len(body.projection)) > db.settings.max_members:
                raise HTTPException(422, "input_limit")

            def render(ref, parts):
                response = SupplyResponse(
                    deliveryRef=ref,
                    resolvedInputs=body.inputs,
                    encoding=ENCODING,
                    consistency="fixed_selection",
                    outputs=[
                        PortResult(
                            role=i.role,
                            ordinal=i.ordinal,
                            port=i.port,
                            descriptor=desc,
                            result=encode_members(result),
                            coverage=desc.coverage,
                        )
                        for i, result, _, desc, _ in parts
                    ],
                )
                return _json_delivery(
                    response, ref, db.settings.max_response_bytes, file=file
                )

            response, ref, approval = supply.deliver(
                db,
                ctx,
                body.inputs,
                body.projection,
                render,
                file,
                journal=journal(ctx, body.feedback),
            )
            bind_delivery(
                request, ctx, ref, approval, feedback=body.feedback, file=file
            )
            return response
        if isinstance(body, RelationQuery):
            queries.admit_combination(
                request.state.db, body.context(request), body.combination, body.validAt
            )
            # 单独的准入检查未声明计算与输出，沿用原协议，不提升为关联交付。
            raise CalculationError("operator_unavailable")
        item = body.inputs[0]
        target = (
            SourceTarget(item.target.ref)
            if isinstance(item.target, Reference)
            else item.target
        )
        if (item.role == "source") != isinstance(target, SourceTarget):
            raise HTTPException(422, "invalid_request")
        try:
            plan = Plan(
                outputs=body.projection,
                predicate=body.filter,
                distinct=body.distinct,
                limit=body.limit,
                require_complete=body.require_complete,
            )
        except ValidationError as exc:
            raise HTTPException(422, "invalid_query") from exc
        db = request.state.db
        ctx = body.context(request)
        response, ref, approval = queries.deliver(
            db,
            ctx,
            target,
            item.revision,
            plan,
            lambda result, ref, descriptor, visible: _render(
                result,
                ref,
                descriptor,
                visible,
                db.settings.max_response_bytes,
                target,
                file,
            ),
            file,
            journal=journal(ctx, body.feedback),
        )
        bind_delivery(request, ctx, ref, approval, feedback=body.feedback, file=file)
        return response

    @router.get(
        "/deliveries/{id}",
        operation_id="verifyDelivery",
        response_model=DeliveryDetail | ResumeBasis if files else DeliveryDetail,
        response_model_exclude_unset=True,
    )
    def verify(
        request: Request,
        id: UUID,
        options: Annotated[Verification if files else Context, Query()],
    ):
        _accept(request)
        detail = queries.verify(request.state.db, options.context(request), id)
        if files and options.view == "resume":
            if "file" not in detail:
                raise HTTPException(422, "invalid_request")
            return ResumeBasis(deliveryRef=id, confirmed=detail["file"]["confirmed"])
        return detail

    return router
