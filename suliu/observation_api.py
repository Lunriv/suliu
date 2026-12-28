"""获授权维护者的外部结构观察。只处理声明，不执行来源操作。"""

import json
from base64 import urlsafe_b64decode, urlsafe_b64encode
from dataclasses import asdict
from datetime import datetime
from hashlib import sha256
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from pydantic import Field, model_validator

from . import ingestion
from .api import UseRequest, receipt_check
from .governance.policy import Target, Use
from .governance.records import authorized_transaction, require, visible_revisions
from .model.descriptor import Name, Path, Spec
from .model.observations import (
    Correspondence,
    Coverage,
    ObservationChange,
    SchemaObservation,
    changes,
    suggest,
)
from .model.registry import get_revision, model_view


class RecordObservation(UseRequest):
    observation: SchemaObservation


class ObservationContext(UseRequest):
    scope: tuple[str, ...] = ("batch",)


class ObservationFilter(ObservationContext):
    namespace: Name | None = None
    objectKey: Name | None = None
    history: bool = False
    limit: int | None = Field(None, gt=0)
    cursor: str | None = None


class ObservationLookup(ObservationContext):
    includeBindings: bool = False


class Comparison(UseRequest):
    previous: UUID | None = None
    modelRevision: UUID | None = None

    @model_validator(mode="after")
    def basis(self):
        if not self.previous and not self.modelRevision:
            raise ValueError("previous or modelRevision needed")
        return self


class MappingPair(Spec):
    path: Path
    target: Path


class BindingLink(Spec):
    source: UUID
    binding_revision: int
    model_revision: UUID | None = None
    field_mappings: list[MappingPair] | None = None


class ObservationReceipt(Spec):
    observation_ref: UUID
    recorded_at: datetime
    observation: SchemaObservation
    bindings: list[BindingLink] | None = None


class Summary(Spec):
    observation_ref: UUID
    recorded_at: datetime
    namespace: Name
    object_key: Name
    kind: Name
    observed_at: datetime
    coverage: Coverage


class Page(Spec):
    items: list[Summary]
    next_cursor: str | None


class Compared(Spec):
    observation_ref: UUID
    previous: UUID | None
    model_revision: UUID | None
    changes: list[ObservationChange]
    correspondence: list[Correspondence]
    missing_model_fields: list[Path]


_METADATA = Use("manage_source_metadata", Target(kind="domain"))


def _cursor(ctx, options, cutoff, after):
    # 游标固定查询上下文和记录截止，每次读取仍然按当前许可核准。
    mark = f"{cutoff.isoformat()}|{after}"
    filters = options.model_dump(exclude={"limit", "cursor"})
    payload = json.dumps([asdict(ctx.identity), filters, mark], sort_keys=True)
    return urlsafe_b64encode(
        (mark + "|" + sha256(payload.encode()).hexdigest()).encode()
    ).decode()


def _boundary(ctx, options):
    if not options.cursor:
        return None, None
    try:
        raw = urlsafe_b64decode(options.cursor).decode("ascii")
        stamp, ref, _ = raw.split("|")
        cutoff, after = datetime.fromisoformat(stamp), UUID(ref)
        if cutoff.tzinfo and _cursor(ctx, options, cutoff, after) == options.cursor:
            return cutoff, after
    except ValueError:
        pass
    raise ingestion.IntakeError("cursor_expired")


def _bindings(tx, ctx, ref):
    rows = ingestion.observation_bindings(tx, ref)
    permitted = visible_revisions(tx, ctx, {model for _, _, model, _ in rows})
    return [
        BindingLink(
            source=source,
            binding_revision=revision,
            model_revision=model if model in permitted else None,
            field_mappings=links if model in permitted else None,
        )
        for source, revision, model, links in rows
    ]


def add_observation_routes(router: APIRouter):
    @router.post(
        "/schema-observations",
        status_code=201,
        operation_id="recordSchemaObservation",
        response_model=ObservationReceipt,
        response_model_exclude_none=True,
    )
    def record(request: Request, body: RecordObservation):
        """记录一次声明的外部结构，不自动建立模型、绑定或实际提交。"""
        ctx = body.context(request)
        with authorized_transaction(request.state.db, ctx) as tx:
            basis = require(tx, ctx, _METADATA)
            ref, recorded = ingestion.observe_schema(tx, ctx, basis, body.observation)
            return receipt_check(request, ObservationReceipt, exclude_none=True)(
                ObservationReceipt(
                    observation_ref=ref,
                    recorded_at=recorded,
                    observation=body.observation,
                )
            )

    @router.get(
        "/schema-observations",
        operation_id="listSchemaObservations",
        response_model=Page,
    )
    def listing(request: Request, options: Annotated[ObservationFilter, Query()]):
        """按来源观察时间倒序。默认每个外部对象只列最新一份，history 展开历史。"""
        db = request.state.db
        ctx = options.context(request)
        limit = min(options.limit or db.settings.max_members, db.settings.max_members)
        with authorized_transaction(db, ctx) as tx:
            require(tx, ctx, _METADATA)
            cutoff, after = _boundary(ctx, options)
            rows = ingestion.list_observations(
                tx,
                ingestion.domain_of(ctx),
                options.namespace,
                options.objectKey,
                options.history,
                cutoff,
                after,
                limit,
            )
        if after and not rows:
            raise ingestion.IntakeError("cursor_expired")
        return Page(
            items=[
                Summary(
                    observation_ref=ref,
                    recorded_at=received,
                    namespace=namespace,
                    object_key=key,
                    kind=kind,
                    observed_at=observed,
                    coverage=coverage,
                )
                for ref, received, namespace, key, kind, observed, coverage, _ in rows[
                    :limit
                ]
            ],
            next_cursor=_cursor(ctx, options, rows[0][-1], rows[limit - 1][0])
            if len(rows) > limit
            else None,
        )

    @router.get(
        "/schema-observations/{id}",
        operation_id="getSchemaObservation",
        response_model=ObservationReceipt,
        response_model_exclude_none=True,
    )
    def inspect(
        request: Request, id: UUID, options: Annotated[ObservationLookup, Query()]
    ):
        ctx = options.context(request)
        with authorized_transaction(request.state.db, ctx) as tx:
            require(tx, ctx, _METADATA)
            recorded, observation = ingestion.get_observations(
                tx, ingestion.domain_of(ctx), [id]
            )[id]
            return ObservationReceipt(
                observation_ref=id,
                recorded_at=recorded,
                observation=observation,
                bindings=_bindings(tx, ctx, id) if options.includeBindings else None,
            )

    @router.post(
        "/schema-observations/{id}/comparisons",
        operation_id="compareSchemaObservations",
        response_model=Compared,
        response_model_exclude_none=True,
    )
    def compare(request: Request, id: UUID, body: Comparison):
        """同路径仅供试配。正式兼容性和消费者影响仍按模型修订比较。"""
        ctx = body.context(request)
        domain = ingestion.domain_of(ctx)
        with authorized_transaction(request.state.db, ctx) as tx:
            require(tx, ctx, _METADATA)
            refs = [id, body.previous] if body.previous else [id]
            observations = ingestion.get_observations(tx, domain, refs)
            current = observations[id][1]
            diff, pairs, missing = [], [], []
            if body.previous:
                old = observations[body.previous][1]
                if (
                    old.identity != current.identity
                    or old.observed_at > current.observed_at
                ):
                    raise ingestion.IntakeError("observation_conflict")
                diff = list(changes(old, current))
            if body.modelRevision:
                require(
                    tx,
                    ctx,
                    Use(
                        "describe_revision",
                        Target(kind="revision", ref=body.modelRevision),
                    ),
                )
                revision = get_revision(tx, domain, body.modelRevision)
                pairs, missing = suggest(
                    current, model_view(domain, revision).descriptor
                )
            return Compared(
                observation_ref=id,
                previous=body.previous,
                model_revision=body.modelRevision,
                changes=diff,
                correspondence=pairs,
                missing_model_fields=missing,
            )
