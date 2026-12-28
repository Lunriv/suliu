"""T15 分析、正式复核、发现采纳与有界主动探索。"""

from dataclasses import replace
from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi import Path as RoutePath
from pydantic import Field, StrictBool, StrictInt, model_validator

from . import analytics
from .analysis.exploration import Adviser
from .analysis.methods import Method
from .analysis.profiles import ProfileField, Question
from .analytics_io import ObservationRequest, Scope, deliver
from .analytics_results import AnalysisInput
from .api import accept_json, receipt_check
from .governance.records import authorized_transaction
from .model.changes import TimePoint
from .model.descriptor import Name, Path, Spec
from .model.validation import Predicate
from .sources import Sources


class AnalysisRequest(Scope, Method):
    inputs: tuple[AnalysisInput]
    filter: Predicate | None = None
    confirmation: ObservationRequest | None = None

    @model_validator(mode="after")
    def reserved_input(self) -> Self:
        if bool(self.confirmation) != bool(
            self.criterion and self.criterion.independent_by
        ):
            raise ValueError("confirmation_and_unit_required")
        if self.confirmation and self.filter:
            raise ValueError("unselected_input_required")
        return self


class Reassessment(Scope):
    previous: UUID
    inputs: tuple[ObservationRequest] | None = None


class AnalysisResponse(Spec):
    kind: Literal["analysis", "assessment"]
    delivery_ref: UUID
    resolved_inputs: list[AnalysisInput]
    method: str
    method_version: str
    definition: Method
    measure: Path
    grain: str
    unit: str | None = None
    population: Literal["authorized_slice"]
    counts: dict[str, int]
    result: dict[str, Any]
    coverage: Literal["complete", "partial", "unknown"]
    limitations: list[str]
    question_ref: UUID | None = None
    claim_ref: UUID | None = None
    assessment_ref: UUID | None = None
    verdict: Literal["supported", "inconclusive", "refuted"] | None = None
    independence: str | None = None
    evidence_role: str | None = None
    independent_windows: int | None = None
    observed_groups: int | None = None
    missing_evidence: list[str] | None = None


class Chosen(Spec):
    claim_ref: UUID
    assessment_ref: UUID
    required: StrictBool


class Adoption(Scope, Spec):
    claims: tuple[Chosen, ...] = Field(min_length=1)
    decision: Literal["adopt"] = "adopt"
    basis: Name
    valid_until: TimePoint | None = None

    @model_validator(mode="after")
    def core(self) -> Self:
        if not any(c.required for c in self.claims) or len(
            {c.claim_ref for c in self.claims}
        ) != len(self.claims):
            raise ValueError("invalid_core")
        return self


class Revision(Adoption):
    previous: StrictInt = Field(gt=0, le=2**63 - 1)


class Withdrawal(Scope, Spec):
    decision: Literal["withdraw"]
    previous: StrictInt = Field(gt=0, le=2**63 - 1)
    basis: Name
    valid_until: None = None


class FindingReceipt(Spec):
    finding_ref: UUID
    revision: int
    decision: Literal["adopt", "withdraw"]
    issued_at: datetime


class FindingVersion(Spec):
    finding_ref: UUID
    revision: int
    current_revision: int
    status: Literal[
        "pending", "active", "historical", "expired", "review_required", "withdrawn"
    ]


class FindingResponse(FindingVersion):
    delivery_ref: UUID
    issued_at: datetime
    valid_until: datetime | None = None
    claims: list[dict[str, Any]]


class ValueQuery(Scope):
    deliveryRef: UUID | None = None


type Proof = Literal["verified", "unknown"]


class FindingValue(FindingVersion):
    adopted: bool
    delivery_ref: UUID | None = None
    delivered: Proof
    received: Proof
    used: Proof
    outcome: Proof
    limitations: list[str]


class ExploreRequest(Scope, Spec):
    inputs: tuple[ObservationRequest]
    paths: tuple[Path, ...] | None = Field(default=None, min_length=1)
    reference: ObservationRequest | None = None
    confirmation: ObservationRequest | None = None
    minimum_support: StrictInt = Field(default=2, ge=1)
    max_candidates: StrictInt = Field(default=3, ge=1)
    claim_ref: UUID | None = None

    @model_validator(mode="after")
    def validation_or_screening(self) -> Self:
        if self.claim_ref and (
            self.paths
            or self.reference
            or self.confirmation
            or "minimum_support" in self.model_fields_set
            or "max_candidates" in self.model_fields_set
        ):
            raise ValueError("fixed_claim_required")
        return self


class ExplorationResponse(Spec):
    exploration_ref: UUID | None = None
    work_ref: UUID | None = None
    delivery_ref: UUID | None = None
    state: Literal["observed", "deferred", "stopped"]
    reason: str
    reopen: str
    cost: dict[str, int]
    result: list[dict[str, Any]]
    validation: dict[str, Any] | None = None
    limitations: list[str] = Field(default_factory=list)


class ProfileRequest(Scope, Spec):
    inputs: tuple[AnalysisInput]
    paths: tuple[Path, ...] | None = Field(default=None, min_length=1)
    reference: ObservationRequest | None = None
    minimum_support: StrictInt = Field(default=2, ge=1)
    max_candidates: StrictInt = Field(default=3, ge=1)


class ProfileView(Spec):
    profile_ref: UUID
    work_ref: UUID
    method_version: str
    reused: bool
    input: AnalysisInput
    members: int
    coverage: Literal["complete", "partial", "unknown"]
    truncated: bool
    fields: list[ProfileField]


class ProfileResponse(Spec):
    delivery_ref: UUID | None = None
    exploration_ref: UUID | None = None
    state: Literal["observed", "deferred", "stopped"]
    reason: str
    reopen: str
    cost: dict[str, int]
    work_refs: list[UUID] = Field(default_factory=list)
    current: ProfileView | None = None
    reference: ProfileView | None = None
    questions: list[Question] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


def _execute(request, body, operation, *args):
    accept_json(request)
    db, ctx = request.state.db, body.context(request)
    with authorized_transaction(db, ctx) as tx:
        observed = analytics.Observations(tx, Sources(db, ctx))
        response, evidence = operation(observed, *args, body)
        return deliver(
            request,
            tx,
            ctx,
            observed.inputs,
            kind=response["kind"],
            model=AnalysisResponse,
            body=response,
            evidence=evidence,
        )


def _issue(request, body, finding=None):
    accept_json(request)
    db, ctx = request.state.db, body.context(request)
    with authorized_transaction(db, ctx) as tx:
        observed = analytics.Observations(tx, Sources(db, ctx))
        receipt = analytics.revise_finding(observed, body, finding)
        return receipt_check(request, FindingReceipt)(receipt)


def analytics_routes():
    router = APIRouter()

    @router.post("/analyses", operation_id="analyze", response_model=AnalysisResponse)
    def analyze(request: Request, body: AnalysisRequest):
        """对实际可见切面测量。可选固定阈值，预先指定另一份材料供独立复核。"""
        return _execute(request, body, analytics.analyze)

    @router.post(
        "/claims/{id}/assessments",
        operation_id="assessClaim",
        response_model=AnalysisResponse,
    )
    def assess(request: Request, id: UUID, body: Reassessment):
        """带前次判断。省略 inputs 只复核原材料，不增加独立样本。"""
        return _execute(request, body, analytics.reassess, id)

    @router.post(
        "/findings",
        operation_id="createFinding",
        response_model=FindingReceipt,
        status_code=201,
    )
    def create(request: Request, body: Adoption):
        """签发必要和补充主张的固定组合。待证项不自动升级。"""
        return _issue(request, body)

    @router.post(
        "/findings/{id}/revisions",
        operation_id="reviseFinding",
        response_model=FindingReceipt,
        status_code=201,
    )
    def revise(request: Request, id: UUID, body: Revision | Withdrawal):
        """只以当前版为前版更新确定判断或撤销。"""
        return _issue(request, body, id)

    @router.get(
        "/findings/{id}/revisions/{rev}",
        operation_id="describeFinding",
        response_model=FindingResponse,
    )
    def describe(
        request: Request,
        id: UUID,
        rev: Annotated[int, RoutePath(ge=1, le=2**63 - 1)],
        options: Annotated[Scope, Query()],
    ):
        """按现有权限重核所有依据。反证、过期和撤销会停止供应受影响的判断。"""
        accept_json(request)
        db, ctx = request.state.db, options.context(request)
        with authorized_transaction(db, ctx) as tx:
            observed = analytics.Observations(tx, Sources(db, ctx))
            response, evidence = analytics.describe_finding(observed, id, rev)
            return deliver(
                request,
                tx,
                ctx,
                observed.inputs,
                kind="finding",
                model=FindingResponse,
                body=response,
                evidence=evidence,
            )

    @router.post(
        "/profiles",
        operation_id="profileData",
        response_model=ProfileResponse,
        response_model_exclude_none=True,
    )
    def profile_data(request: Request, body: ProfileRequest):
        """按确定输入获得统计摘要。可与同来源或数据集的同模型切面比较，返回待核问题。"""
        from .analytics_profiles import profile

        accept_json(request)
        db, ctx = request.state.db, body.context(request)

        def issue(tx, observations, response, evidence):
            return deliver(
                request,
                tx,
                ctx,
                observations,
                kind="profile",
                model=ProfileResponse,
                body=response,
                evidence=evidence,
            )

        return profile(db, ctx, body, issue)

    @router.post(
        "/explorations",
        operation_id="explore",
        response_model=ExplorationResponse,
        response_model_exclude_none=True,
    )
    def explore(request: Request, body: ExploreRequest):
        """按授权与真实额度展开有限候选，缺少新材料时不取数。"""
        from .analytics_exploration import Ticket, explore_in, interrupted, reserve_in

        accept_json(request)
        db, ctx = request.state.db, body.context(request)
        with authorized_transaction(db, ctx) as tx:
            observed = analytics.Observations(tx, Sources(db, ctx))
            ticket = reserve_in(observed, body)
            if not isinstance(ticket, Ticket):
                return receipt_check(request, ExplorationResponse)(ticket)
        try:
            adviser = getattr(request.app.state, "exploration_adviser", None)
            if ticket.kinds and isinstance(adviser, Adviser):
                ticket = replace(ticket, suggestion=adviser.select(ticket.kinds))
            with authorized_transaction(db, ctx) as tx:
                observed = analytics.Observations(tx, Sources(db, ctx))
                response, evidence = explore_in(observed, body, ticket)
                return deliver(
                    request,
                    tx,
                    ctx,
                    observed.inputs,
                    kind="exploration",
                    model=ExplorationResponse,
                    body=response,
                    evidence=evidence,
                )
        except Exception:
            with db.transaction() as tx:
                interrupted(tx, observed, ticket)
            raise

    @router.get(
        "/findings/{id}/revisions/{rev}/value",
        operation_id="inspectFindingValue",
        response_model=FindingValue,
        response_model_exclude_none=True,
    )
    def value(
        request: Request,
        id: UUID,
        rev: Annotated[int, RoutePath(ge=1, le=2**63 - 1)],
        options: Annotated[ValueQuery, Query()],
    ):
        """核查本次采纳与可选的一次发现交付。效果凭据只证明有可查证的反馈。"""
        accept_json(request)
        db, ctx = request.state.db, options.context(request)
        with authorized_transaction(db, ctx) as tx:
            observed = analytics.Observations(tx, Sources(db, ctx))
            return analytics.finding_value(observed, id, rev, options.deliveryRef)

    return router
