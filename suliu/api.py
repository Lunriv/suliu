import logging
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager
from time import perf_counter
from typing import Annotated
from uuid import uuid4

import psycopg
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ConfigDict, TypeAdapter
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as HTTPError
from starlette.routing import get_route_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .computation.plan import CalculationError
from .config import Settings
from .context import Identity, RequestContext
from .database import Database, connection_pool
from .governance.records import Denied, GrantError
from .grants import Authority
from .ingestion import IntakeError
from .model.registry import DefinitionError
from .objects import ObjectUnavailable, Originals
from .resources import workbench_directory
from .storage import ReadError, RepresentationError

logger = logging.getLogger("uvicorn.error")
Authenticate = Callable[[str], Identity | None]


class UseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_min_length=1)

    domain: str
    purpose: str
    scope: tuple[str, ...]

    def context(self, request: Request) -> RequestContext:
        return RequestContext(
            request.state.identity,
            request.state.request_ref,
            self.domain,
            self.purpose,
            self.scope,
        )


def bind_delivery(request: Request, ctx, ref, approval, *, feedback=None, file=None):
    """传输复核只携带本次确实存在的约定，续领沿用原交接。"""
    check = (ctx, ref, approval)
    if file:
        request.state.file_attempt = file.attempt
    if feedback or file and file.agreed:
        check += (True,)
    request.state.delivery_check = check


def accept_json(request: Request):
    # 更具体的媒体类型优先于通配符。
    matches = {}
    for item in request.headers.get("accept", "*/*").lower().split(","):
        media, *params = item.strip().split(";")
        q = next((p.strip()[2:] for p in params if p.strip().startswith("q=")), "1")
        try:
            matches[media.strip()] = float(q)
        except ValueError:
            raise HTTPException(400) from None
    if not next(
        (
            matches[k] > 0
            for k in ("application/json", "application/*", "*/*")
            if k in matches
        ),
        False,
    ):
        raise HTTPException(406)


def check_member_count(request: Request, members: Sequence) -> None:
    if len(members) > request.app.state.settings.max_members:
        raise HTTPException(413, "member_limit")


def problem(ref: str, status: int, reason: str, headers=None) -> JSONResponse:
    return JSONResponse(
        {"reason": reason, "requestRef": ref}, status_code=status, headers=headers
    )


class DeliveryStopped(Exception):
    pass


class RequestBoundary:
    """仅处理首期有界 HTTP 请求和普通响应。发送完成只表示传输观测。"""

    def __init__(self, app: ASGIApp, settings: Settings):
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        db = Database(self.settings, pool=scope["app"].state.pool)
        ref = uuid4().hex
        scope.setdefault("state", {}).update(request_ref=ref, db=db)
        started = perf_counter()
        received = sent = status = 0
        complete = False
        expected = None
        observation = "not_started"
        path = get_route_path(scope)
        api = path.startswith("/api/v1/")

        async def check_delivery(body: bool):
            from .queries import check_send

            try:
                await run_in_threadpool(
                    check_send, db, *scope["state"]["delivery_check"], body=body
                )
            except Denied as exc:
                if body:
                    # 已发头后不能把错误页拼进数据正文。让传输端关闭未完成响应。
                    raise ConnectionError("delivery stopped") from None
                raise DeliveryStopped from exc

        async def read() -> Message:
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > self.settings.max_request_bytes:
                raise HTTPException(413, "request_limit")
            return message

        async def write(message: Message):
            nonlocal status, sent, complete, observation, expected
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Request-Ref"] = ref
                delivery = scope["state"].get("delivery_check")
                if api or delivery:
                    headers["Cache-Control"] = "no-store"
                if (api or delivery) and message["status"] < 400:
                    size = headers.get("content-length")
                    if size is None or int(size) > self.settings.max_response_bytes:
                        raise ResponseTooLarge
                    if delivery:
                        await check_delivery(False)
                        expected = int(size)
                status = message["status"]
            if (
                expected is not None
                and message["type"] == "http.response.body"
                and message.get("body")
            ):
                await check_delivery(True)
                observation = "body_unknown"
            await send(message)
            if expected is not None and message["type"] == "http.response.start":
                observation = "headers_only"
            if message["type"] == "http.response.body":
                sent += len(message.get("body", b""))
                complete = not message.get("more_body", False)

        try:
            if (
                path in ("/api/v1/queries", "/api/v1/evaluations", "/api/v1/deliveries")
                and scope["method"] == "POST"
                and Headers(scope=scope)
                .get("content-type", "")
                .split(";")[0]
                .strip()
                .lower()
                != "application/json"
            ):
                await problem(ref, 415, "unsupported_media_type")(scope, receive, write)
                return
            length = Headers(scope=scope).get("content-length")
            if length and int(length) > self.settings.max_request_bytes:
                await problem(ref, 413, "request_limit")(scope, receive, write)
            else:
                await self.app(scope, read, write)
        except DeliveryStopped as stop:
            visible = stop.__cause__.visible
            await problem(
                ref, 403 if visible else 404, "forbidden" if visible else "not_found"
            )(scope, receive, write)
        except PoolTimeout:
            if status:
                raise
            await problem(ref, 503, "database_busy")(scope, receive, write)
        except ResponseTooLarge:
            await problem(ref, 422, "response_limit")(scope, receive, write)
        except Exception as exc:
            logger.error("request_ref=%s failure=%s", ref, type(exc).__name__)
            if status:
                raise
            await problem(ref, 500, "internal_error")(scope, receive, write)
        finally:
            if delivery := scope["state"].get("delivery_check"):
                from .queries import observe

                delivery_ref = delivery[1]
                try:
                    await run_in_threadpool(
                        observe,
                        db,
                        delivery_ref,
                        None if complete and sent == expected else observation,
                        sent if expected is not None else 0,
                        *(
                            [scope["state"]["file_attempt"]]
                            if scope["state"].get("file_attempt")
                            else []
                        ),
                    )
                except psycopg.Error as exc:
                    # 已过传输边界，不能重发或以另一个 HTTP 状态覆盖。交接记录保留待核。
                    logger.error(
                        "request_ref=%s confirmation_failure=%s",
                        ref,
                        type(exc).__name__,
                    )
            logger.info(
                "request_ref=%s status=%d elapsed_ms=%.2f statements=%d sent_bytes=%d complete=%s",
                ref,
                status,
                (perf_counter() - started) * 1000,
                db.statements,
                sent,
                complete,
            )


class ResponseTooLarge(Exception):
    pass


def receipt_check(request: Request, model, *, exclude_none=False):
    """在写入事务内按公开编码核对回执，避免提交成功后再返回超限。"""
    adapter = TypeAdapter(model)

    def confirm(value):
        receipt = adapter.validate_python(value, from_attributes=True)
        if (
            len(adapter.dump_json(receipt, by_alias=True, exclude_none=exclude_none))
            > request.app.state.settings.max_response_bytes
        ):
            raise ResponseTooLarge
        return receipt

    return confirm


def create_app(
    settings: Settings | None = None,
    *,
    authenticate: Authenticate | None = None,
    routes: Sequence[APIRouter] | None = None,
    grant_authority: Authority | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        pool = connection_pool(settings)
        try:
            await run_in_threadpool(pool.open, wait=True)
            app.state.pool = pool
            if app.state.originals:
                await run_in_threadpool(app.state.originals.verify_bucket)
            yield
        finally:
            await run_in_threadpool(pool.close)

    app = FastAPI(title="溯流 Suliu", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.originals = None

    @app.exception_handler(ObjectUnavailable)
    async def store_unavailable(request: Request, exc):
        return problem(request.state.request_ref, 503, "object_store_unavailable")

    if settings.files:
        app.state.originals = Originals(settings.files)
        for error in app.state.originals.transport_errors:
            app.add_exception_handler(error, store_unavailable)
    app.state.pool = None
    app.add_middleware(RequestBoundary, settings=settings)

    def identify(
        request: Request,
        credentials: Annotated[
            HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))
        ],
    ) -> None:
        identity = (
            authenticate(credentials.credentials)
            if credentials and authenticate
            else None
        )
        if identity is None:
            raise HTTPException(401, headers={"WWW-Authenticate": "Bearer"})
        request.state.identity = identity

    @app.exception_handler(HTTPError)
    async def http_error(request: Request, exc: HTTPError):
        reason = {
            401: "unauthenticated",
            403: "forbidden",
            404: "not_found",
            405: "method_not_allowed",
            406: "not_acceptable",
            415: "unsupported_media_type",
        }.get(exc.status_code, "invalid_request")
        if exc.status_code == 413:
            reason = "member_limit" if exc.detail == "member_limit" else "request_limit"
        if exc.status_code == 422 and exc.detail in (
            "response_limit",
            "target_required",
            "invalid_query",
        ):
            reason = exc.detail
        return problem(request.state.request_ref, exc.status_code, reason, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc: RequestValidationError):
        errors = exc.errors()
        for error in errors:
            path = error["loc"]
            if path[:2] == ("body", "draft"):
                reason = (
                    "unsupported_type"
                    if error["type"] == "union_tag_invalid"
                    else "invalid_definition"
                )
                return JSONResponse(
                    {
                        "reason": reason,
                        "requestRef": request.state.request_ref,
                        "location": path[1:],
                    },
                    status_code=422,
                )
        malformed = any(e["type"] == "json_invalid" for e in errors)
        if get_route_path(request.scope) == "/api/v1/queries" and not malformed:
            path = errors[0]["loc"]
            stage = path[2:3] if path[1:2] == ("QueryRequest",) else path[1:2]
            location = (
                stage[0]
                if stage
                and stage[0] in ("inputs", "projection", "filter", "limit", "scope")
                else "query"
            )
            return JSONResponse(
                {
                    "reason": "invalid_query",
                    "location": location,
                    "requestRef": request.state.request_ref,
                },
                status_code=422,
            )
        return problem(
            request.state.request_ref, 400 if malformed else 422, "invalid_request"
        )

    @app.exception_handler(DefinitionError)
    async def definition_error(request: Request, exc: DefinitionError):
        status = {
            "not_found": 404,
            "missing_authority": 403,
            "model_required": 422,
            "invalid_definition": 422,
            "kind_conflict": 422,
            "invalid_retirement_scope": 422,
            "backdated_retirement": 422,
        }.get(exc.reason, 409)
        return JSONResponse(
            {
                "reason": exc.reason,
                "location": exc.location,
                "requestRef": request.state.request_ref,
            },
            status_code=status,
        )

    @app.exception_handler(IntakeError)
    async def intake_error(request: Request, exc: IntakeError):
        reason = str(exc)
        status = {
            "not_found": 404,
            "duplicate_field": 400,
            "source_contract_required": 422,
            "untrusted_key": 422,
            "invalid_change": 422,
            "change_not_permitted": 422,
            "exact_string_required": 422,
            "duplicate_volume": 422,
            "invalid_volume_order": 422,
            "incomplete_volumes": 422,
            "volume_integrity": 422,
            "volume_members": 422,
        }.get(reason, 409)
        return problem(request.state.request_ref, status, reason)

    @app.exception_handler(RepresentationError)
    async def encoding_error(request: Request, exc: RepresentationError):
        return problem(request.state.request_ref, 422, str(exc))

    @app.exception_handler(ReadError)
    @app.exception_handler(CalculationError)
    async def evaluation_error(request: Request, exc):
        reason = str(exc)
        if reason == "not_found":
            return problem(request.state.request_ref, 404, reason)
        status = (
            409
            if reason
            in (
                "incomplete_input",
                "exchange_boundary",
                "exchange_changed",
                "incomplete_batch",
                "representation_unavailable",
                "representation_incomplete",
                "identity_conflict",
                "selection_conflict",
                "service_inapplicable",
                "release_expired",
                "result_unavailable",
                "calculation_stopped",
                "reuse_mismatch",
                "requirement_conflict",
                "version_conflict",
                "target_stopped",
                "unchanged_version",
                "content_conflict",
                "correction_required",
                "correction_unresolved",
                "revision_dispute",
                "incompatible_input",
                "scope_conflict",
                "duplicate_key",
                "quality_failed",
                "approval_required",
                "judgment_inapplicable",
                "control_count_mismatch",
                "insufficient_evidence",
                "empty_not_allowed",
                "no_applicable_members",
                "rule_inapplicable",
                "independent_copy_required",
                "order_unproven",
                "selection_not_admitted",
                "authority_expired",
            )
            else 422
        )
        return JSONResponse(
            {
                "reason": reason,
                "location": ".".join(
                    map(str, ("evaluation", *getattr(exc, "location", ())))
                ),
                "requestRef": request.state.request_ref,
            },
            status_code=status,
        )

    @app.exception_handler(psycopg.errors.QueryCanceled)
    async def canceled(request: Request, exc: psycopg.errors.QueryCanceled):
        return problem(request.state.request_ref, 503, "query_canceled")

    @app.exception_handler(Denied)
    async def denied(request: Request, exc: Denied):
        if not exc.visible:
            return problem(request.state.request_ref, 404, "not_found")
        return problem(request.state.request_ref, 403, "forbidden")

    @app.exception_handler(GrantError)
    async def grant_error(request: Request, exc: GrantError):
        reason = str(exc)
        status = {
            "invalid_field_scope": 422,
            "invalid_destination_mapping": 422,
            "future_instruction": 422,
            "not_narrower": 422,
            "not_found": 404,
        }.get(reason, 409)
        return problem(request.state.request_ref, status, reason)

    from .operations_api import runtime_error
    from .runtime import RuntimeConflict

    app.add_exception_handler(RuntimeConflict, runtime_error)
    if routes is None:
        if bundle := workbench_directory():
            app.mount(
                "/workbench", StaticFiles(directory=bundle, html=True), name="workbench"
            )

        from .analytics_api import analytics_routes
        from .calculation_api import calculation_routes
        from .dataset_api import dataset_routes
        from .definition_api import definition_routes
        from .feedback_api import feedback_routes
        from .lineage_api import lineage_routes
        from .operations_api import operations_routes
        from .release_api import release_routes
        from .search_api import search_routes
        from .service_api import service_routes
        from .source_api import source_routes

        routes = [
            definition_routes(),
            source_routes(files=bool(settings.files)),
            dataset_routes(),
            service_routes(files=bool(settings.files)),
            release_routes(),
            lineage_routes(),
            operations_routes(),
            feedback_routes(),
            search_routes(),
            analytics_routes(),
            calculation_routes(),
        ]
    if grant_authority:
        from .grant_api import grant_routes

        routes = [*routes, grant_routes(grant_authority)]
    for router in routes:
        app.include_router(router, prefix="/api/v1", dependencies=[Depends(identify)])
    # 直接挂载的路由已携带公开操作名，无需在首次发现时生成整份 OpenAPI。
    endpoints = [route for router in routes for route in router.routes]
    if all(isinstance(route, APIRoute) for route in endpoints):
        app.state.operation_ids = {
            route.operation_id
            for route in endpoints
            if route.include_in_schema and route.operation_id
        }
    else:
        # 宿主可以传入嵌套路由。由 FastAPI 展开前缀和可见性，避免依赖其内部路由类型。
        app.state.operation_ids = {
            operation["operationId"]
            for path, verbs in app.openapi()["paths"].items()
            if path.startswith("/api/v1/")
            for verb, operation in verbs.items()
            if verb in {"get", "post"} and "operationId" in operation
        }
    return app
