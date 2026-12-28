"""仅依赖公开 HTTP 描述的验证客户端。调用、留取实测与对照预期可分开执行。"""

import json
from collections import Counter
from copy import deepcopy
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from urllib.parse import quote


def decode_rows(port):
    """每个端按自己的描述解释。对象只遍历实际键，缺席、空值、空数组保持不同。"""

    def decode(spec, raw):
        if raw is None:
            return None
        kind = spec["type"]
        if kind in ("decimal", "integer", "instant", "date"):
            if not isinstance(raw, str):
                raise ValueError(f"{kind} must be a string on the wire")
            return {
                "integer": int,
                "decimal": Decimal,
                "instant": datetime.fromisoformat,
                "date": date.fromisoformat,
            }[kind](raw)
        if kind == "array":
            return [decode(spec["items"], v) for v in raw]
        if kind == "object":
            fields = spec["fields"]
            return {k: decode(fields[k]["value"], v) for k, v in raw.items()}
        if kind == "boolean" and type(raw) is bool:
            return raw
        if kind in ("text", "enum") and isinstance(raw, str):
            return raw
        raise ValueError(f"Unexpected value for {kind}")

    model = {"type": "object", "fields": port["descriptor"]["fields"]}
    return [
        decode(model, row)
        for row in (port["rows"] if "rows" in port else port["result"])
    ]


def equivalent(rows, expected, *, ordered):
    """精确比较已解码的结果。只在没有顺序承诺的最外层按重数比较。"""

    def key(value):
        if isinstance(value, dict):
            return ("object", tuple((k, key(v)) for k, v in sorted(value.items())))
        if isinstance(value, list):
            return ("array", tuple(key(v) for v in value))
        if isinstance(value, Decimal):
            return ("decimal", value.as_tuple())
        return (type(value), value)

    return (
        key(rows) == key(expected)
        if ordered
        else Counter(map(key, rows)) == Counter(map(key, expected))
    )


class PublicClient:
    def __init__(self, api, *, domain, credentials, prefix="", scope=()):
        self.api = api
        self.domain = domain
        self.credentials = credentials
        self.scope = list(scope)
        self.prefix = prefix.rstrip("/")
        reply = api.get(self.prefix + "/openapi.json")
        reply.raise_for_status()
        self.description = reply.json()
        self.operations = {
            op["operationId"]: (verb, path, op)
            for path, verbs in self.description["paths"].items()
            for verb, op in verbs.items()
            if isinstance(op, dict) and "operationId" in op
        }
        self.observations = []
        self.symbols = {}

    def schemas(self, operation):
        _, _, op = self.operations[operation]
        media = op.get("requestBody", {}).get("content", {}).get("application/json")
        if media is None:
            return
        schema = media["schema"]
        for variant in schema.get("anyOf", schema.get("oneOf", [schema])):
            if "$ref" in variant:
                variant = self.description["components"]["schemas"][
                    variant["$ref"].rsplit("/", 1)[1]
                ]
            yield variant

    def binding(self, spec, action, operation=None, *, kind=None):
        """只选当前允许、协议可调用且请求分支相符的唯一入口。"""
        ids = {
            entry["operationId"]
            for item in spec["operations"]
            if item["operation"] == action
            for entry in item["bindings"]
        } & self.operations.keys()
        if operation is not None:
            ids &= {operation}
        if kind is not None:
            ids = {
                op
                for op in ids
                if any(
                    v["properties"].get("kind", {}).get("const") == kind
                    for v in self.schemas(op)
                )
            }
        if len(ids) != 1:
            raise ValueError(f"No unique binding for {action}")
        return ids.pop()

    def remember(self, symbol, body, *path):
        """用键段和下标直接定位回执，不重写载荷内恰好同名的字段。"""
        for part in path:
            body = body[part]
        if symbol in self.symbols:
            raise ValueError(f"Duplicate symbol: {symbol}")
        self.symbols[symbol] = deepcopy(body)
        return body

    def exchange(self, operation, /, *, identity, route=None, files=None, **data):
        verb, path, _ = self.operations[operation]
        values = {k: quote(str(v), safe="") for k, v in (route or {}).items()}
        url = self.prefix + path.format(**values)
        if files is not None:
            params = {
                "files": files,
                "data": {"manifest": json.dumps(data, ensure_ascii=False)},
            }
        elif verb == "get":
            params = {"params": data}
        else:
            variants = list(self.schemas(operation))
            if variants and all(
                "scope" in schema.get("required", ()) for schema in variants
            ):
                data.setdefault("scope", self.scope)
            params = {"json": data}
        reply = self.api.request(
            verb,
            url,
            headers={"Authorization": "Bearer " + self.credentials[identity]},
            **params,
        )
        self.observations.append(
            {
                "operation": operation,
                "identity": identity,
                "path": url,
                "input": deepcopy(data),
                "at": datetime.now(UTC).isoformat(),
                "status": reply.status_code,
                "headers": {
                    key: reply.headers[key]
                    for key in (
                        "x-volume-sha256",
                        "x-delivery-ref",
                        "x-request-ref",
                        "content-type",
                    )
                    if key in reply.headers
                },
                "sha256": sha256(reply.content).hexdigest(),
                "response": reply.content.decode("utf8"),
            }
        )
        return reply

    def call(
        self, operation, /, *, identity="user", purpose="use", status=200, **payload
    ):
        payload.setdefault("domain", self.domain)
        reply = self.exchange(operation, identity=identity, purpose=purpose, **payload)
        assert reply.status_code == status, (operation, reply.text)
        return reply.json()

    def snapshot(self):
        return json.dumps(
            {"observations": self.observations, "symbols": self.symbols},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf8")
