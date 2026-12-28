"""T15 检索复用 POST /queries。只有登记不可变空间需要独立的管理入口。"""

from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Request

from .analytics_io import ObservationRequest, Scope, deliver
from .api import accept_json, receipt_check
from .computation.retrieval import Search, Space
from .governance.records import authorized_transaction
from .model.descriptor import Spec
from .model.validation import Predicate
from .search import register_space, retrieve
from .sources import Sources


class RegisterSpace(Scope):
    inputs: tuple[ObservationRequest]
    space: Space


class RegisteredSpace(Spec):
    space: UUID
    revision: UUID


class SearchRequest(Scope, Search):
    kind: Literal["search"]
    inputs: tuple[ObservationRequest]
    filter: Predicate | None = None
    after: UUID | None = None


class MediaLocation(Spec):
    kind: Literal["image", "video", "audio"]
    asset: str
    unit: Literal["millisecond", "pixel"]
    box: tuple[int, int, int, int] | None = None
    start: int | None = None
    end: int | None = None


class Location(Spec):
    record: int
    start: int | None = None
    end: int | None = None
    unit: Literal["unicode_scalar"] | None = None
    media: MediaLocation | None = None


class Hit(Spec):
    unit: int
    rank: int
    score: float
    text_rank: int | None = None
    vector_rank: int | None = None
    text: str | None = None
    location: Location


class Ranking(Spec):
    method: Literal["full_text", "vector", "hybrid"]
    match: str | None = None
    metric: str | None = None
    order: Literal["asc", "desc"]
    tie_break: Literal["authorized_record_then_offset"]
    rrf_smoothing: int | None = None


class SearchResponse(Spec):
    kind: Literal["search"]
    delivery_ref: UUID
    resolved_inputs: tuple[ObservationRequest]
    build: UUID
    space: UUID | None = None
    ranking: Ranking
    exact: Literal[True]
    result: list[Hit]
    coverage: Literal["complete", "partial", "unknown"]
    counts: dict[str, int]
    truncated: bool
    next_after: UUID | None = None
    affected_units: list[int] | None = None


def search(request: Request, body: SearchRequest):
    accept_json(request)
    db, ctx = request.state.db, body.context(request)
    with authorized_transaction(db, ctx) as tx:
        obs, response, evidence = retrieve(tx, Sources(db, ctx), body)
        ref = uuid4()
        if response["truncated"]:
            response["nextAfter"] = ref
        return deliver(
            request,
            tx,
            ctx,
            [obs],
            kind="search",
            model=SearchResponse,
            body=response,
            evidence=evidence,
            delivery_ref=ref,
        )


def search_routes():
    router = APIRouter()

    @router.post(
        "/search-spaces",
        operation_id="registerSearchSpace",
        response_model=RegisteredSpace,
        status_code=201,
    )
    def register(request: Request, body: RegisterSpace):
        """绑定确定模型版、内容投影和成对编码规则。向量计算仅在检索时使用扩展。"""
        accept_json(request)
        db, ctx = request.state.db, body.context(request)
        with authorized_transaction(db, ctx) as tx:
            value = register_space(tx, Sources(db, ctx), body.inputs[0], body.space)
            return receipt_check(request, RegisteredSpace)(value)

    return router
