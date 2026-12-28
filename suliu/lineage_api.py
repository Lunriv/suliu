"""按权限追溯血缘和历史交付，处理撤回与影响清查。"""

from datetime import datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field, StrictInt, field_validator, model_validator

from . import identities, lifecycle, lineage, lineage_export, lineage_processing
from .api import ResponseTooLarge, receipt_check
from .governance.disposition import ExternalProof, LocalProof, Verification
from .governance.identity import IdentityChange, IdentityResult
from .governance.impact import Instruction, QualityStart, Scope, Selection, Start
from .governance.quality import QualitySummary, Stage
from .model.changes import TimePoint
from .model.descriptor import Name, Path, Spec
from .model.registry import RetirementDecision
from .service_api import Context, ServiceError
from .storage import TimeBasis


class CombinationTarget(Spec):
    kind: Literal["combination_grant", "identity_decision"]
    ref: UUID
    binding: None = None


class CombinationStart(Spec):
    """只读决定引用。不得用许可编号或身份决定代替有权撤回指令。"""

    target: CombinationTarget
    scope: Scope = Scope()

    @model_validator(mode="after")
    def no_member_coordinate(self) -> Self:
        if self.scope.path or self.scope.position is not None:
            raise ValueError("decision_has_no_members")
        return self


class TraceRequest(Context, json_schema_extra={"x-suliu-variant": "lineage"}):
    validAt: TimePoint | None = Field(
        None,
        description="提交及位置定位源对象，另查指定有效点的来源认知，不改变实发清查范围。",
    )
    knownAt: TimePoint | None = Field(
        None, description="来源获知截止，须与 validAt 同用。省略使用当前认知。"
    )
    start: Selection | CombinationStart
    direction: Literal["forward", "backward"]
    granularity: Literal[
        "query", "input", "member", "relation", "supply", "production"
    ] = "input"
    grant: UUID | None = None
    identityDecision: UUID | None = None
    limit: StrictInt | None = Field(None, gt=0)
    after: UUID | None = None

    @model_validator(mode="after")
    def origin_direction(self) -> Self:
        mapping = self.start.target.kind == "mapping"
        if (
            mapping and self.granularity not in ("relation", "supply", "production")
        ) or (
            not mapping
            and (
                self.granularity in ("relation", "supply")
                or self.grant
                or self.identityDecision
            )
        ):
            raise ValueError("mapping_required")
        if self.granularity == "production":
            if self.start.target.kind not in lineage_processing.PRODUCERS:
                raise ValueError("production_target_required")
            if self.direction == "backward" and (
                self.start.target.kind not in ("content", "result")
                or self.start.scope != Scope()
            ):
                raise ValueError("fixed_production_required")
            if self.validAt or self.knownAt:
                raise ValueError("production_time_fixed")
        elif (self.start.target.kind == "delivery") != (self.direction == "backward"):
            raise ValueError("invalid_trace_direction")
        if (
            self.knownAt
            and not self.validAt
            or self.validAt
            and (
                self.start.target.kind != "submission"
                or self.start.scope.position is None
            )
        ):
            raise ValueError("source_occurrence_required")
        return self


class ExitTarget(Spec):
    kind: Literal["release", "supply_selection", "product", "withdrawal"]
    ref: UUID


class ExitStart(Spec):
    target: ExitTarget


class ExitTraceRequest(Context):
    start: ExitStart
    granularity: Literal["exit"]
    direction: Literal["forward"]
    limit: StrictInt | None = Field(None, gt=0)
    after: UUID | None = None


class Pin(BaseModel):
    domain: str
    port: str
    dataset: UUID
    content: UUID
    representation: UUID | None = None
    retainUntil: datetime | None = None
    adoption: UUID | None = None


class ExitReference(BaseModel):
    release: UUID
    selection: UUID | None
    targetKind: str
    targetRef: UUID
    version: int | None
    domain: str
    scopeKey: str
    recipient: str
    purpose: str
    responsible: str
    status: Literal["active", "candidate", "cancelled", "expired", "ended", "stopped"]
    effectiveAt: datetime | None
    effectiveUntil: datetime | None
    stoppedAt: datetime | None
    stopDecision: UUID | None
    withdrawalRef: UUID | None
    allowPrepared: bool | None
    reason: str | None
    provided: int
    notSent: int
    unconfirmed: int
    pins: list[Pin]


class ExitPage(BaseModel):
    matched: int
    cutoff: datetime
    items: list[ExitReference]
    truncated: bool
    nextAfter: UUID | None


class IdentityRequest(Context):
    """两端指定首次裁定的来源提交与位置。basis 是候选线索或有权决定的外部依据引用。"""

    pair: identities.IdentityPair
    decision: IdentityChange


class IdentityTraceRequest(Context):
    granularity: Literal["identity"]
    direction: Literal["backward"]
    start: identities.IdentityPair
    validAt: TimePoint
    knownAt: TimePoint | None = None


class QualityTraceRequest(Context):
    start: QualityStart
    direction: Literal["backward"]
    granularity: Literal["quality"]
    limit: StrictInt | None = Field(None, gt=0)
    after: UUID | None = None


class HistoricalQuality(BaseModel):
    judgment: UUID
    kind: Literal["assessment", "approval"]
    stage: Stage
    purpose: str
    assessedAt: datetime
    decision: UUID
    requirement: UUID
    ruleDecision: UUID
    actor: str
    subject: str
    grant: UUID
    selection: UUID | None
    adoptedAt: datetime | None
    assessment: UUID | None
    approval: UUID | None
    prior: UUID | None
    evidence: UUID | None
    verdict: str | None = None
    quality: QualitySummary | None = None
    minimumPercent: int | None = None
    expected: int | None = None
    acceptLowerBound: bool | None = None
    allowEmpty: bool | None = None
    requireApproval: bool | None = None


class QualityPage(BaseModel):
    cutoff: datetime
    dataset: UUID
    content: UUID
    modelRevision: UUID
    scopeKey: str | None
    visibility: Literal["references", "summary"]
    submissions: list[UUID]
    sourcesTruncated: bool
    items: list[HistoricalQuality]
    truncated: bool
    nextAfter: UUID | None


class RelationEnd(BaseModel):
    domain: str
    role: str
    revision: UUID


class SignedEnd(RelationEnd):
    grain: str
    identity: str


class RelationInput(RelationEnd):
    ordinal: int
    target: UUID
    contents: list[UUID]
    read: UUID
    grant: UUID
    closedAt: datetime | None


class HistoricalRelation(BaseModel):
    decision: UUID
    decidedAt: datetime
    subject: str
    purpose: str
    validAt: datetime
    scopeKey: str | None
    targetGrain: str
    inputs: tuple[RelationInput, RelationInput]
    mappingStatus: str
    direction: str | None
    identityDecision: UUID | None
    identityReplaced: bool
    admitted: bool
    requirements: list[str]


class RelationPage(BaseModel):
    """已签端点和有权可见的原准入判断。许可关闭和身份接替只说明原依据变化，重用须重新准入。"""

    mapping: UUID
    bindings: tuple[SignedEnd, SignedEnd]
    direction: str
    scopeKey: str | None
    purposes: list[str]
    validFrom: datetime
    validUntil: datetime | None
    retirements: list[RetirementDecision]
    cutoff: datetime
    matched: int
    admitted: int
    items: list[HistoricalRelation]
    truncated: bool
    nextAfter: UUID | None
    withdrawalRef: UUID | None = None
    decisionRef: UUID | None = None
    effectiveAt: datetime | None = None
    instruction: Instruction | None = None
    blockedScope: Scope | None = None
    unresolved: list[str] | None = None


class ExportRequest(Context):
    """仅原接收方以原用途导出已确认的直接或受管交付。"""

    deliveryRef: UUID
    output: Literal["delivery", "destination"] = Field(
        "delivery",
        description="指定 destination 时只使用原接收方明确登记的去向与版本。",
    )


class DestinationField(Spec):
    path: Path = Field(description="一次实际交付的输出叶路径")
    external_path: Path = Field(description="已登记外部对象的原生字段路径")


class DestinationRequest(Context):
    deliveryRef: UUID
    observationRef: UUID
    datasetVersion: Name = Field(description="接收端明确给出的外部数据版本标识")
    fieldMappings: tuple[DestinationField, ...] = Field(min_length=1)

    @field_validator("datasetVersion")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("missing dataset version")
        return value


class BoundDestination(BaseModel):
    deliveryRef: UUID
    observationRef: UUID
    datasetVersion: str


class ExternalName(BaseModel):
    namespace: str
    name: str


class FieldLink(BaseModel):
    field: str
    path: tuple[str, ...]


class Correspondence(ExternalName):
    kind: Literal["submission", "content", "delivery"]
    ref: UUID
    observationRef: UUID | None = None
    datasetVersion: str | None = None
    source: UUID | None = None
    bindingRevision: int | None = None
    fields: list[FieldLink]


class Transformation(BaseModel):
    type: Literal["DIRECT", "INDIRECT"]
    subtype: str


class InputField(ExternalName):
    field: str
    transformations: list[Transformation]


class ColumnDependencies(BaseModel):
    inputFields: list[InputField]


class ColumnLineage(BaseModel):
    producer: str = Field(alias="_producer")
    schemaURL: str = Field(alias="_schemaURL")
    fields: dict[str, ColumnDependencies]
    dataset: list[InputField]


class DatasetVersion(BaseModel):
    producer: str = Field(alias="_producer")
    schemaURL: str = Field(alias="_schemaURL")
    datasetVersion: str


class OutputFacets(BaseModel):
    columnLineage: ColumnLineage
    version: DatasetVersion | None = None


class LineageOutput(ExternalName):
    facets: OutputFacets


class Run(BaseModel):
    runId: UUID


class RunEvent(BaseModel):
    eventType: Literal["START", "COMPLETE"]
    eventTime: datetime
    schemaURL: str
    producer: str
    run: Run
    job: ExternalName
    inputs: list[ExternalName]
    outputs: list[LineageOutput]


class LineageExport(BaseModel):
    deliveryRef: UUID
    coverage: Literal["complete", "partial"]
    events: tuple[RunEvent, RunEvent]
    correspondence: list[Correspondence]


class WithdrawalRequest(Context):
    instruction: Instruction


class InventoryRequest(Context):
    view: Literal["deliveries", "copies"] | None = Field(
        None,
        description="默认按映射查看组合准入，其余目标查看交付。指定 deliveries 可从映射追到实际交付。",
    )
    limit: int | None = Field(None, gt=0)
    after: UUID | None = None


class Evidence(BaseModel):
    """分卷时按端求交。missing 含 member_correspondence 表示部分已发卷与所查上游成员的对应待核。

    file.confirmed 说明卷已发。providedPositions 是输出坐标，不能仅凭卷号或同序号推定上游成员对应。
    """

    file: dict | None = None
    stoppedAt: datetime | None = None
    stopDecision: UUID | None = None
    allowPrepared: bool | None = None
    withdrawalRef: UUID | None = None
    supplySelection: UUID | None = None
    release: UUID | None = None
    targetKind: str | None = None
    targetRef: UUID | None = None
    version: int | None = None
    selectionDecision: UUID | None = None
    scopeKey: str | None = None
    effectiveAt: datetime | None = None
    deliveryRef: UUID
    submission: UUID | None
    dataset: UUID | None = None
    contents: list[UUID] | None = None
    recipient: str
    subject: str
    purpose: str
    authorizedAt: datetime
    sendingAt: datetime | None
    confirmedAt: datetime | None
    observation: Literal[
        "partial",
        "complete",
        "not_started",
        "headers_only",
        "body_unknown",
        "unconfirmed",
        "in_flight_or_unconfirmed",
    ]
    evidence: Literal["L0"] | None
    observedBytes: int | None
    authorizedMembers: int | None
    providedMembers: int | None
    missing: list[str]


class Dependency(BaseModel):
    path: list[str]
    reasons: list[dict[str, str]]


class Contribution(BaseModel):
    membership: Literal["remove", "replace"] | None = None
    contentModelRevision: UUID | None = None
    previousModelRevision: UUID | None = None
    previousContent: UUID | None = None
    correction: UUID | None = None
    timeBasis: TimeBasis | None = None
    content: UUID
    selection: UUID | None
    inputRole: str | None = None
    receivedAt: datetime | None = None
    inputOrdinal: int
    role: str
    ordinal: int
    grant: UUID | None
    source: UUID
    binding: int
    submission: UUID
    contractRevision: UUID
    dependencies: list[Dependency]
    logical: list[int] | None = None
    slicePositions: list[int] | None = None
    positions: list[int] | None = None
    offset: int


class SupplyTrace(BaseModel):
    role: str
    ordinal: int
    port: str
    modelRevision: UUID
    readDecision: UUID
    disclosureDecision: UUID
    mapping: UUID | None
    mappingGrant: UUID | None
    dataset: UUID
    content: UUID
    carriers: list[UUID]
    query: dict
    coverage: str
    providedPositions: list[int] | None = None


class MemberUse(BaseModel):
    members: list[int]
    values: list[int]
    controls: list[int]
    excludedControls: list[int]
    supporting: list[int]
    prerequisites: list[int]
    otherCandidates: list[int]


class OutputLink(BaseModel):
    key: str
    disclosureDecision: UUID
    memberUse: MemberUse | None = None


class CombinationUse(BaseModel):
    decision: UUID | None = None
    operation: Literal["join", "condition", "value"]
    mapping: UUID | None = None
    grants: tuple[UUID, UUID]
    identityKind: Literal["source_object", "entity"] | None = None
    identityDecisions: list[UUID]


class EvaluationTrace(BaseModel):
    output: str
    revisions: list[UUID]
    count: int
    coverage: str
    inputs: list["ProductionInput"]
    combinationUses: list[CombinationUse] | None = None


class ProcessedInput(BaseModel):
    role: str
    ordinal: int
    domain: str
    subject: str
    readDecision: UUID
    grant: UUID
    modelRevision: UUID | None = None
    processor: str | None = None
    source: UUID | None = None
    binding: int | None = None
    contractRevision: UUID | None = None
    submission: UUID | None = None
    dataset: UUID | None = None
    content: UUID | None = None
    selection: UUID | None = None
    result: UUID | None = None
    producer: UUID | None = None
    inherited: bool
    evaluation: EvaluationTrace | None = None
    segment: int | None = None
    inputOrdinal: int | None = None
    readPositions: list[int] | None = None
    coverage: str | None = None
    positions: list[int] | None = None
    predicateIndex: int | None = None
    dependencies: list[Dependency]
    outputs: list[OutputLink]


class ProcessedOutput(OutputLink):
    members: int
    coverage: str
    truncated: bool
    mode: str | None = None
    combinations: list[UUID]
    combinationUses: list[CombinationUse] | None = None


class ProductionOrigin(BaseModel):
    source: UUID
    submission: UUID
    binding: int
    contractRevision: UUID
    grant: UUID | None = None
    membership: Literal["remove", "replace"] | None = None
    positions: list[int]
    logical: list[int] | None = None
    slicePositions: list[int] | None = None
    offset: int | None = None
    dependencyPaths: list[list[str]]


class ProductionInput(BaseModel):
    role: str
    ordinal: int
    domain: str
    readDecision: UUID
    grant: UUID | None = None
    producer: UUID | None = None
    inherited: bool | None = None
    dependencyPaths: list[list[str]]
    submission: UUID | None = None
    dataset: UUID | None = None
    content: UUID | None = None
    result: UUID | None = None
    selection: UUID | None = None
    inputOrdinal: int | None = None
    segment: int | None = None
    readPositions: list[int] | None = None
    memberUse: MemberUse | None = None
    origins: list[ProductionOrigin] | None = None
    evaluation: EvaluationTrace | None = None


class ProductionItem(BaseModel):
    productionRef: UUID
    domain: str
    subject: str
    purpose: str
    decisionRef: UUID
    producedAt: datetime
    output: str
    result: UUID | None
    content: UUID | None
    adoptedResult: UUID | None
    selection: UUID | None
    calculation: UUID | None
    revisions: list[UUID]
    combinations: list[UUID]
    combinationUses: list[CombinationUse] | None = None
    inputs: list[ProductionInput]


class ProductionPage(BaseModel):
    direction: Literal["forward", "backward"]
    matched: int
    cutoff: datetime
    items: list[ProductionItem]
    truncated: bool
    nextAfter: UUID | None


class SearchOrigin(BaseModel):
    submission: UUID | None = None
    content: UUID | None = None
    producer: UUID | None = None
    position: int
    paths: list[list[str]]
    representation: UUID | None = None
    volume: int | None = None
    member: int | None = None


class SearchHit(BaseModel):
    rank: int
    unit: int
    record: int
    start: int | None = None
    end: int | None = None
    origins: list[SearchOrigin]


class TraceItem(Evidence):
    searchHits: list[SearchHit] | None = None
    supplyInputs: list[SupplyTrace] | None = None
    processingInputs: list[ProcessedInput] | None = None
    processedOutputs: list[ProcessedOutput] | None = None
    source: UUID | None = None
    binding: int | None = None
    contractRevision: UUID | None = None
    processor: str | None = None
    contributions: list[Contribution] | None = None
    duplicateGroups: dict[str, list[int]] | None = None
    modelRevision: UUID | None = None
    role: str | None = None
    ordinal: int | None = None
    readDecision: UUID | None = None
    disclosureDecision: UUID | None = None
    grant: UUID | None = None
    predicateIndex: int | None = None
    query: dict
    dependencies: list[Dependency] | None = None
    truncated: bool
    coverage: str
    inputScope: dict | None = None
    providedPositions: list[int] | None = None


class Responsibility(Evidence):
    verification: UUID | None = None
    outcome: str | None = None
    outstanding: str | None = None
    material: str | None = None
    observedAt: datetime | None = None
    pending: Literal["external_disposition", "verify_transmission"] | None


class Totals(BaseModel):
    cutoff: datetime
    recipients: int
    inputs: int
    contributions: int
    matched: int
    provided: int
    notSent: int
    unconfirmed: int
    truncated: bool
    nextAfter: UUID | None


class SourceFact(BaseModel):
    revision: str
    submission: UUID
    position: int
    validFrom: datetime
    validUntil: datetime | None
    knownFrom: datetime
    knownUntil: datetime | None


class TracePage(Totals):
    sourceFact: SourceFact | None = None
    items: list[TraceItem]


class StopReceipt(BaseModel):
    withdrawalRef: UUID
    decisionRef: UUID
    target: Start
    blockedScope: Scope
    effectiveAt: datetime
    unresolved: list[str]
    pending: list[str]


class CopyReceipt(BaseModel):
    withdrawalRef: UUID | None
    positions: list[int]
    receipt: UUID
    action: str
    performedAt: datetime
    verification: UUID | None


class CopyItem(BaseModel):
    original: dict | None = None
    nextAction: Literal["release", "isolate", "erase"] | None
    representation: UUID
    holder: str
    submission: UUID | None
    content: UUID | None
    result: UUID | None = None
    selected: bool
    validUntil: datetime | None
    positions: list[int]
    present: list[int]
    isolated: list[int]
    contents: list[UUID]
    shared: list[UUID]
    adoptions: list[UUID]
    retainUntil: datetime | None
    supplyUntil: datetime | None
    activeSupplies: list[UUID]
    candidates: list[UUID]
    pendingHandoffs: list[UUID]
    holds: list[str]
    receipts: list[CopyReceipt]


class Copies(BaseModel):
    withdrawalRef: UUID | None
    matched: int
    cutoff: datetime
    unresolved: bool
    items: list[CopyItem]
    truncated: bool
    nextAfter: UUID | None


class CopyQuery(Context):
    start: Selection
    direction: Literal["forward"]
    granularity: Literal["copies"]
    limit: StrictInt | None = Field(None, gt=0)
    after: UUID | None = None


class Dispose(Context):
    instruction: lifecycle.Disposal


class Verify(Context):
    proof: LocalProof | ExternalProof = Field(discriminator="kind")


class Inventory(Totals):
    items: list[Responsibility]
    withdrawalRef: UUID
    decisionRef: UUID
    effectiveAt: datetime
    instruction: Instruction | None
    blockedScope: Scope | None
    unresolved: list[str]
    pendingExternal: int
    pendingTransmission: int


def _page_budget(db, default_model):
    def fit(page):
        model = RelationPage if "mapping" in page else default_model
        # 审计引用为固定宽度。先计算空页和每个条目的真实编码大小。
        budget = db.settings.max_response_bytes
        items = page["items"]
        more = page["truncated"]

        def size():
            return len(
                model.model_validate(page)
                .model_dump_json(by_alias=True, exclude_unset=model is not Inventory)
                .encode()
            )

        if size() <= budget and not page["truncated"]:
            return
        page["items"] = []
        page["truncated"] = bool(items)
        page["nextAfter"] = UUID(int=0) if items else None

        def available():
            return budget - size()

        room = available()
        if model is QualityPage:
            # 给判断本身留出交接空间。过多的组成引用只作有界展示。
            first = (
                len(
                    HistoricalQuality.model_validate(items[0])
                    .model_dump_json(by_alias=True, exclude_unset=True)
                    .encode()
                )
                if items
                else 0
            )
            while room < first and page["submissions"]:
                page["submissions"] = page["submissions"][
                    : len(page["submissions"]) // 2
                ]
                page["sourcesTruncated"] = True
                room = available()
        if model is Inventory:
            # 原指令仍随决定保存，避免重复回显挤占责任条目。
            first = (
                len(Responsibility.model_validate(items[0]).model_dump_json().encode())
                if items
                else 0
            )
            for key in ("instruction", "blockedScope"):
                if room >= first:
                    break
                page[key] = None
                room = available()
        item_type = {
            Inventory: Responsibility,
            ExitPage: ExitReference,
            Copies: CopyItem,
            TracePage: TraceItem,
            ProductionPage: ProductionItem,
            QualityPage: HistoricalQuality,
            RelationPage: HistoricalRelation,
        }[model]
        for item in items:
            room -= len(
                item_type.model_validate(item)
                .model_dump_json(by_alias=True, exclude_unset=True)
                .encode()
            ) + bool(page["items"])
            if room < 0:
                break
            page["items"].append(item)
        page["truncated"] = more or len(page["items"]) < len(items)
        if not page["items"] and (items or room < 0):
            raise ResponseTooLarge

    return fit


def _limit(db, limit):
    return min(limit or db.settings.max_members, db.settings.max_members)


def lineage_routes() -> APIRouter:
    router = APIRouter(responses={"default": {"model": ServiceError}})

    @router.post(
        "/delivery-destinations",
        operation_id="bindDeliveryDestination",
        status_code=201,
        response_model=BoundDestination,
    )
    def bind_destination(request: Request, body: DestinationRequest):
        """原接收方将本次输出逐叶对应到一份外部结构观察与明确版本。此操作不代表签收或使用。"""
        return lineage_export.bind_destination(
            request.state.db,
            body.context(request),
            body,
            receipt_check(request, BoundDestination),
        )

    @router.post(
        "/lineage-exports",
        operation_id="exportLineage",
        response_model=LineageExport,
        response_model_exclude_none=True,
    )
    def export_lineage(request: Request, body: ExportRequest):
        """单向导出已确认交付的 OpenLineage 事件。需 export_lineage、trace、当前查证和字段使用资格。correspondence 仅供本地对应。"""
        return lineage_export.export(
            request.state.db,
            body.context(request),
            body.deliveryRef,
            receipt_check(request, LineageExport, exclude_none=True),
            output=body.output,
        )

    @router.post(
        "/identity-links",
        operation_id="resolveIdentity",
        status_code=201,
        response_model_exclude_unset=True,
    )
    def identity(request: Request, body: IdentityRequest) -> IdentityResult:
        """在一端的域中登记待核、确认或解除。两端须是不同来源已经采用的源修订。

        来源契约 changes.identity 为 source_key，提交带 generation、validFrom 和逐成员的 sourceKey 与 revision。
        位置指向实际确认该修订的提交。普通批次或模型键不能作源修订，缺少两端时返回 source_pair_required。
        两端分别授予 submission 的 resolve_identity 与匹配的 identityScopes。相似线索只能提请待核，确认不授予组合权。
        """
        return identities.evaluate(
            request.state.db,
            body.context(request),
            body.pair,
            receipt_check(request, IdentityResult),
            command=body.decision,
        )

    @router.post(
        "/lineage-queries",
        operation_id="trace",
        response_model=TracePage
        | ProductionPage
        | QualityPage
        | IdentityResult
        | RelationPage
        | ExitPage
        | Copies,
        response_model_exclude_unset=True,
    )
    def trace(
        request: Request,
        body: TraceRequest
        | QualityTraceRequest
        | IdentityTraceRequest
        | ExitTraceRequest
        | CopyQuery,
    ):
        """按当前追溯资格查询原记录，不重新计算或发送。

        copies 按 source、submission、content、dataset 或 result 查实际载体、共享和留存责任。
        production 按输入、computation、calculation、result、mapping、combination_grant 或
        identity_decision 正查生产。反查仅接受无附加范围的确定 content 或 result。
        member 按来源、提交、数据集、内容、计算、结果、发布或供应选择正查交接，按 delivery 反查。
        exit 按 release 或 supply_selection 查退出及同内容的其他引用，按 product 查承诺，
        按 withdrawal 查一同结束的供应选择。supply 按映射查端口，relation 按映射查组合准入。
        identity 按两端、范围和有效点查当时已知的判断，须有两域追溯与身份查证权。
        quality 反查判断、采用或内容。核查历史用途的总体与结果还需数据集 verify_quality 权限。
        """
        db = request.state.db
        if isinstance(body, CopyQuery):
            return lifecycle.locate(
                db,
                body.context(request),
                _limit(db, body.limit),
                body.after,
                _page_budget(db, Copies),
                selection=body.start,
            )
        if isinstance(body, ExitTraceRequest):
            return lineage.exit_references(
                db,
                body.context(request),
                body.start.target,
                _limit(db, body.limit),
                body.after,
                _page_budget(db, ExitPage),
            )
        if isinstance(body, IdentityTraceRequest):
            return identities.evaluate(
                db,
                body.context(request),
                body.start,
                receipt_check(request, IdentityResult),
                valid_at=body.validAt,
                known_at=body.knownAt,
            )
        quality = isinstance(body, QualityTraceRequest)
        production = body.granularity == "production"
        return lineage.trace(
            db,
            body.context(request),
            body.start,
            body.granularity,
            _limit(db, body.limit),
            body.after,
            _page_budget(
                db,
                QualityPage if quality else ProductionPage if production else TracePage,
            ),
            direction=body.direction,
            valid_at=None if quality else body.validAt,
            known_at=None if quality else body.knownAt,
            grant=None if quality else body.grant,
            identity=None if quality else body.identityDecision,
        )

    @router.post(
        "/withdrawals",
        operation_id="withdraw",
        status_code=201,
        response_model=StopReceipt,
    )
    def withdraw(request: Request, body: WithdrawalRequest):
        """按有权指令立即阻断新增使用。mapping 只禁止指定修订的组合使用。历史清查通过原决定引用取得。"""
        return lineage.withdraw(
            request.state.db,
            body.context(request),
            body.instruction,
            receipt_check(request, StopReceipt),
        )

    @router.get(
        "/withdrawals/{id}",
        operation_id="readWithdrawal",
        response_model=Inventory | RelationPage | Copies,
        response_model_exclude_unset=True,
    )
    def inventory(
        request: Request, id: UUID, options: Annotated[InventoryRequest, Query()]
    ):
        """按本次截止视图汇总全部责任。after 仅限定展示起点。"""
        db = request.state.db
        if options.view == "copies":
            return lifecycle.locate(
                db,
                options.context(request),
                _limit(db, options.limit),
                options.after,
                _page_budget(db, Copies),
                order=id,
            )
        return lineage.inventory(
            db,
            options.context(request),
            id,
            _limit(db, options.limit),
            options.after,
            _page_budget(db, Inventory),
            deliveries=options.view == "deliveries",
        )

    @router.post(
        "/representations/{id}/disposals",
        operation_id="disposeRepresentation",
        status_code=201,
    )
    def dispose(request: Request, id: UUID, body: Dispose) -> lifecycle.Receipt:
        """release 仅释放可退出的旧位置、候选或到期载体。isolate 与 erase 绑定已生效的精确禁令。删除仅限已隔离的行或整卷原件的指定版本。"""
        return lifecycle.dispose(
            request.state.db,
            body.context(request),
            id,
            body.instruction,
            receipt_check(request, lifecycle.Receipt),
            request.app.state.originals,
        )

    @router.post(
        "/withdrawals/{id}/verifications",
        operation_id="verifyDisposition",
        status_code=201,
    )
    def verify(request: Request, id: UUID, body: Verify) -> Verification:
        """本地按存储凭证核对实际位置。外部按已证交付、接收方和有权方核实的材料逐笔确认。核销仅覆盖该项，不解除禁令。"""
        return lifecycle.verify(
            request.state.db,
            body.context(request),
            id,
            body.proof,
            receipt_check(request, Verification),
        )

    return router
