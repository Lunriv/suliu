"""只依赖标准库的公开接口客户端。宿主绑定身份和用途，服务端裁决每次使用。"""

import json
import os
import re
from functools import cached_property
from hashlib import sha256
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from urllib.parse import quote, urlencode, urlsplit


class SuliuError(Exception):
    def __init__(
        self,
        reason: str,
        status: int | None = None,
        request_ref: str | None = None,
        delivery_ref: str | None = None,
    ):
        super().__init__(reason)
        self.reason = reason
        self.status = status
        self.request_ref = request_ref
        self.delivery_ref = delivery_ref


class Client:
    """一个客户端对应一个服务前缀和一组固定的调用上下文。只缓存静态协议。"""

    def __init__(self, url: str, token: str, domain: str, purpose: str):
        address = urlsplit(url)
        if (
            not address.hostname
            or address.username is not None
            or address.query
            or address.fragment
            or not (
                address.scheme == "https"
                or (
                    address.scheme == "http"
                    and address.hostname in {"localhost", "127.0.0.1", "::1"}
                )
            )
        ):
            raise ValueError("invalid_service_url")
        if not all(v.strip() for v in (token, domain, purpose)) or not (
            token.isascii() and token.isprintable()
        ):
            raise ValueError("invalid_client_context")
        self._address = address
        self._token = token
        self._context = {"domain": domain, "purpose": purpose, "scope": ["batch"]}

    @classmethod
    def from_env(cls):
        try:
            return cls(
                os.environ["SULIU_API_URL"],
                os.environ["SULIU_API_TOKEN"],
                os.environ["SULIU_DOMAIN"],
                os.environ["SULIU_PURPOSE"],
            )
        except KeyError as exc:
            raise ValueError(f"missing {exc.args[0]}") from None

    def _bind(self, values):
        for name, value in self._context.items():
            if name in values and values[name] != value:
                raise ValueError("context_mismatch")
        return {**values, **self._context}

    @staticmethod
    def _json(body: dict) -> bytes:
        return json.dumps(
            body, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        ).encode("utf-8")

    def encode_body(self, body: dict) -> bytes:
        return self._json(self._bind(body))

    def _request(self, method, path, *, params=None, body=None) -> dict:
        address = self._address
        uri = quote(address.path.rstrip("/"), safe="/%") + path
        if params:
            uri += "?" + urlencode(
                {k: v for k, v in params.items() if v is not None}, doseq=True
            )
        headers = {
            "Accept": "application/json",
            "Authorization": "Bearer " + self._token,
        }
        payload = None
        if body is not None:
            payload = self._json(body)
            headers["Content-Type"] = "application/json"
        transport = HTTPSConnection if address.scheme == "https" else HTTPConnection
        conn = transport(address.hostname, address.port, timeout=60)
        request_ref = delivery_ref = None
        try:
            conn.request(method, uri, body=payload, headers=headers)
            response = conn.getresponse()
            request_ref = response.getheader("X-Request-Ref")
            delivery_ref = response.getheader("X-Delivery-Ref")
            if response.headers.get_content_type() != "application/json":
                raise SuliuError(
                    "unexpected_response", response.status, request_ref, delivery_ref
                )
            raw = response.read()
            expected = response.getheader("X-Volume-SHA256")
            if expected is not None and sha256(raw).hexdigest() != expected:
                raise SuliuError(
                    "volume_mismatch", response.status, request_ref, delivery_ref
                )
            try:
                data = json.loads(raw)
            except (ValueError, RecursionError):
                raise SuliuError(
                    "unexpected_response", response.status, request_ref, delivery_ref
                ) from None
            if not isinstance(data, dict):
                raise SuliuError(
                    "unexpected_response", response.status, request_ref, delivery_ref
                )
            if not 200 <= response.status < 300:
                raise SuliuError(
                    data.get("reason", "request_failed"),
                    response.status,
                    data.get("requestRef", request_ref),
                    delivery_ref,
                )
            return data
        except (OSError, HTTPException):
            raise SuliuError(
                "transport_error", request_ref=request_ref, delivery_ref=delivery_ref
            ) from None
        finally:
            conn.close()

    @cached_property
    def contract(self) -> dict:
        spec = self._request("GET", "/openapi.json")
        if not isinstance(spec.get("paths"), dict):
            raise SuliuError("invalid_contract")
        return spec

    @cached_property
    def _operations(self):
        return {
            op["operationId"]: (verb.upper(), path)
            for path, verbs in self.contract["paths"].items()
            if path.startswith("/api/v1/") and ".." not in path
            for verb, op in verbs.items()
            if verb in ("get", "post") and "operationId" in op
        }

    def supports(self, operation_id: str) -> bool:
        """只表示该实例公开了入口，实际使用权由服务端逐次裁定。"""
        return operation_id in self._operations

    def operation(self, operation_id: str) -> tuple[str, str]:
        if not self.supports(operation_id):
            raise SuliuError("operation_unavailable")
        return self._operations[operation_id]

    def call(self, operation_id, *, path=None, params=None, body=None) -> dict:
        method, template = self.operation(operation_id)
        path = path or {}
        if set(re.findall(r"{(\w+)}", template)) != set(path):
            raise ValueError("invalid_path_parameters")
        segments = {k: str(v) for k, v in path.items()}
        if any(
            v in {"", ".", ".."} or "/" in v or "\\" in v for v in segments.values()
        ):
            raise ValueError("invalid_path_segment")
        uri = template.format(**{k: quote(v, safe="") for k, v in segments.items()})
        if method == "GET":
            if body is not None:
                raise ValueError("unexpected_body")
            return self._request(method, uri, params=self._bind(params or {}))
        if params:
            raise ValueError("unexpected_query")
        if operation_id == "downloadFile" and body and "query" in body:
            # 文件包裹的上下文在原查询内，续领取同一个查询。
            payload = {**body, "query": self._bind(body["query"])}
        else:
            payload = self._bind(body or {})
        return self._request(method, uri, body=payload)

    def capabilities(self, **params) -> dict:
        return self.call("getCapabilities", params=params)

    def catalog(self, **params):
        """逐页展开可见目标；不把目录当作访问许可。"""
        return self._pages("listCatalog", params)

    def search_catalog(self, **params):
        """按已声明的元数据匹配，返回目标定位和命中依据。"""
        return self._pages("searchCatalog", params)

    def list_fields(self, **params):
        """按确定的目标和端口逐页读取可见字段。"""
        return self._pages("listCatalogFields", params)

    def _pages(self, operation, params):
        if "path" in params and not params["path"]:
            raise ValueError("empty_field_path")
        while True:
            page = self.call(operation, params=params)
            yield from page["items"]
            if page["nextCursor"] is None:
                return
            params["cursor"] = page["nextCursor"]
