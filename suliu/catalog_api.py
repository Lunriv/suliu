"""目录与字段分页。游标只在授权上下文和可见结果都不变时有效。"""

import json
from dataclasses import asdict
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from .api import UseRequest, accept_json
from .catalog import entries
from .governance.records import GrantError, authorized_transaction
from .model.descriptor import Name, Path
from .service.catalog import Column, Hit, fields, search

Kind = Literal["source_slice", "dataset", "content", "asset", "product"]


class Filters(UseRequest):
    scope: tuple[Literal["batch"]] = ("batch",)
    q: Name | None = Field(None, description="在可见名称、字段标签和含义中查找。")
    path: list[Name] | None = Field(
        None, min_length=1, description="按层重复 path 参数，精确匹配。"
    )
    meaning: Name | None = None
    fieldType: (
        Literal[
            "text",
            "integer",
            "decimal",
            "date",
            "instant",
            "boolean",
            "enum",
            "array",
            "object",
        ]
        | None
    ) = None
    unit: Name | None = None
    dimension: Name | None = None
    mapping: UUID | None = None
    limit: int | None = Field(None, gt=0)
    cursor: Name | None = None


class CatalogSearch(Filters):
    kind: Kind | None = None
    supply: bool | None = Field(None, description="省略时同时搜索直接目标和有效供应。")


class FieldSearch(Filters):
    kind: Kind = "source_slice"
    target: UUID
    revision: UUID | None = None
    dataset: UUID | None = None
    scopeKey: Name | None = None
    supply: bool = False
    selection: UUID | None = None
    port: Name | None = None
    role: Name | None = None
    ordinal: int | None = Field(None, ge=0)

    @model_validator(mode="after")
    def location(self) -> Self:
        if self.supply:
            if self.kind not in ("asset", "product", "dataset") or (
                self.scopeKey or self.revision or self.dataset
            ):
                raise ValueError("supply_target")
        elif (
            self.kind in ("asset", "product")
            or (self.kind == "content") != bool(self.dataset)
            or self.scopeKey
            and self.kind != "dataset"
            or self.selection
            or self.port
            or self.role
            or self.ordinal is not None
        ):
            raise ValueError("direct_target")
        return self


class Matches(BaseModel):
    items: list[Hit]
    nextCursor: str | None


class Columns(BaseModel):
    grain: str
    key: tuple[Path, ...]
    ordered: bool
    items: list[Column]
    nextCursor: str | None


def _page(model, ctx, options, anchors, items, settings, **description):
    # 只将调用方可见的内容及其确定依据纳入游标，隐藏字段变化不影响页边界。
    binding = (
        asdict(ctx.identity),
        options.model_dump(mode="json", exclude={"cursor", "limit"}),
        anchors,
        description,
    )
    digest = sha256(json.dumps(binding, default=str, sort_keys=True).encode())
    for item in items:
        digest.update(item.model_dump_json(by_alias=True, exclude_none=True).encode())

    def token_for(index):
        bound = digest.copy()
        bound.update(str(index).encode())
        return f"{bound.hexdigest()}.{index}"

    start = 0
    if options.cursor:
        head, _, value = options.cursor.partition(".")
        if not head or not value.isascii() or not value.isdigit() or len(value) > 18:
            raise GrantError("cursor_expired")
        start = int(value)
        if not 0 < start < len(items) or token_for(start) != options.cursor:
            raise GrantError("cursor_expired")
    stop = min(
        start + min(options.limit or settings.max_members, settings.max_members),
        len(items),
    )
    while True:
        token = token_for(stop) if stop < len(items) else None
        result = model(items=items[start:stop], nextCursor=token, **description)
        document = result.model_dump(
            mode="json", by_alias=True, exclude_none=model is Matches
        )
        document["nextCursor"] = token
        response = JSONResponse(document)
        if len(response.body) <= settings.max_response_bytes:
            return response
        if stop <= start + 1:
            raise HTTPException(422, "response_limit")
        stop = (start + stop) // 2


def add_catalog_routes(router):
    @router.get(
        "/catalog/search",
        operation_id="searchCatalog",
        response_model=Matches,
        response_model_exclude_none=True,
    )
    def find(request: Request, options: Annotated[CatalogSearch, Query()]):
        """搜索当前用途可见的元数据，匹配说明不提供读取、组合或交付权限。"""
        accept_json(request)
        db = request.state.db
        ctx = options.context(request)
        with authorized_transaction(db, ctx) as tx:
            items, anchors = search(entries(tx, ctx, options), options)
        return _page(Matches, ctx, options, anchors, items, db.settings)

    @router.get(
        "/catalog/fields",
        operation_id="listCatalogFields",
        response_model=Columns,
        response_model_exclude_none=True,
    )
    def describe(request: Request, options: Annotated[FieldSearch, Query()]):
        """按目录定位或已知引用查看字段。多个供应端口须明确指定 port。"""
        accept_json(request)
        db = request.state.db
        ctx = options.context(request)
        with authorized_transaction(db, ctx) as tx:
            found = list(entries(tx, ctx, options, options.target))
        if not found:
            raise GrantError("cursor_expired" if options.cursor else "not_found")
        if len(found) != 1:
            raise HTTPException(422, "port_required")
        entry = found[0]
        model = entry.descriptor
        return _page(
            Columns,
            ctx,
            options,
            entry.anchors,
            fields(entry, options),
            db.settings,
            grain=model.grain,
            key=model.key,
            ordered=model.ordered,
        )
