"""MCP 的公开能力子集。只翻译协议，不读取平台数据库或接管授权。"""

from dataclasses import dataclass

from .client import Client, SuliuError


@dataclass(frozen=True)
class Tool:
    action: str
    operation: str
    description: str
    variant: str | None = None


_TOOLS = {
    "get_capabilities": Tool(
        "",
        "getCapabilities",
        "不传参数查看可用操作和供应。指定目录项的 target、kind 或 resultRef 查看输入、字段、模型和限制。按需指定 operation。",
    ),
    "list_catalog_entries": Tool(
        "catalog", "listCatalog", "逐页列举可见目标。用 nextCursor 作为下次 cursor。"
    ),
    "search_catalog": Tool(
        "catalog_search",
        "searchCatalog",
        "按名称、语义、类型、单位或映射搜索可见元数据。用 description 打开目标，供应按端口区分。",
    ),
    "list_fields": Tool(
        "catalog_fields",
        "listCatalogFields",
        "查看已知目标的可见字段。复制 description 中除 operationId 外的参数，供应另带 port 和 selection。",
    ),
    "get_model_revision": Tool(
        "describe",
        "readRevision",
        "查询来源模型修订。按目标查看时带上 target，完整修订需独立权限。",
    ),
    "query_data": Tool(
        "query",
        "query",
        "读取来源或受管数据。复制目标 query 的 inputs，从 fields.project 选择 path 和唯一输出 key。核对 coverage 和 truncated。",
        "data",
    ),
    "query_published_data": Tool(
        "query",
        "query",
        "正式供应。先按 supply=true 获取 ports，复制端口 input，投影指定 role、ordinal、path 和 key。",
        "supply",
    ),
    "fetch_result": Tool(
        "query", "query", "凭 resultRef 领取已有结果，可按字段和数量收窄。", "result"
    ),
    "describe_result": Tool(
        "verify_result", "readResult", "查结果说明和期限，不领取内容。"
    ),
    "search_data": Tool(
        "search",
        "query",
        "复制目标 search 的 inputs，按公开文本路径或向量空间检索，保留命中依据。",
        "search",
    ),
    "analyze_data": Tool(
        "analyze",
        "analyze",
        "复制目标 analyze 的 inputs，按公开方法和路径计算，核对覆盖、证据和限制。",
    ),
    "profile_data": Tool(
        "profile",
        "profileData",
        "按目标 profile 的 inputs 和 paths 获取画像。可用 reference 比较变化。新画像消耗探索额度，问题仍待验证。",
    ),
    "explore_data": Tool(
        "explore",
        "explore",
        "按目标 explore 约束发起有预算的主动探索。可能消耗额度并登记证据，不采纳结论。",
    ),
    "get_finding": Tool("analyze", "describeFinding", "读取指定发现修订、证据和限制。"),
    "get_finding_value": Tool(
        "analyze",
        "inspectFindingValue",
        "按发现编号和修订查采纳决定。另带 deliveryRef 可核对一次交付、签收、使用和效果凭据。缺证保持未知。",
    ),
    "verify_delivery": Tool(
        "verify_delivery", "verifyDelivery", "按 deliveryRef 查交付依据，不重新取数。"
    ),
    "trace_lineage": Tool(
        "trace", "trace", "按起点正查影响或反查历史依赖。", "lineage"
    ),
    "export_lineage": Tool(
        "export_lineage",
        "exportLineage",
        "按 deliveryRef 获取授权血缘。默认输出为本次交付。output=destination 用已登记的目的对象和版本，不证明签收或使用。不会向外发送。",
    ),
    "get_task": Tool("inspect_work", "inspectWork", "查看任务进度及输出引用。"),
    "submit_feedback": Tool(
        "submit_feedback",
        "attachMaterials",
        "将已受理提交 id 内指定位置与路径的材料登记为反馈。仅提交，不核准。",
    ),
}

_CONTEXT = {"domain", "purpose", "scope"}


def _schema(client, tool, actions):
    """从已挂载的操作取参数，只携带该分支可达的本地 JSON Schema 定义。"""
    method, path = client.operation(tool.operation)
    spec = client.contract["paths"][path][method.lower()]
    models = client.contract["components"]["schemas"]
    properties = {}
    required = []
    for param in spec.get("parameters", []):
        key = param["name"]
        if key in _CONTEXT:
            continue
        properties[key] = param["schema"]
        if param["required"]:
            required.append(key)
    if "operation" in properties:
        if actions:
            properties["operation"] = {"type": "string", "enum": sorted(actions)}
        else:
            del properties["operation"]
    if method == "POST":
        request = spec["requestBody"]["content"]["application/json"]["schema"]
        choices = request.get("anyOf") or request.get("oneOf") or [request]
        matches = []
        for option in choices:
            model = (
                models[option["$ref"].split("/")[-1]] if "$ref" in option else option
            )
            # 公开的 kind 或分支标识与生成 OpenAPI 的类名无关。
            variant = model.get("x-suliu-variant") or model["properties"].get(
                "kind", {}
            ).get("const")
            if variant == tool.variant:
                matches.append(model)
        if len(matches) != 1:
            raise SuliuError("incompatible_tool_contract")
        schema = matches[0]
        for key, item in schema["properties"].items():
            if key not in _CONTEXT and key not in {"kind", "feedback"}:
                properties[key] = item
                if key in schema.get("required", ()):
                    required.append(key)

    definitions = {}

    def local(node):
        if isinstance(node, list):
            return [local(value) for value in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            name = node["$ref"].removeprefix("#/components/schemas/")
            if name not in definitions:
                definitions[name] = {}
                definitions[name] = local(models[name])
            node = {**node, "$ref": "#/$defs/" + name}
        return {k: local(v) for k, v in node.items() if k != "discriminator"}

    result = {
        "type": "object",
        "properties": local(properties),
        "required": required,
        "additionalProperties": False,
    }
    if definitions:
        result["$defs"] = definitions
    return result


def _enabled(root, configured):
    bindings = {
        (op["operation"], binding["operationId"])
        for op in root["operations"]
        for binding in op["bindings"]
    }
    return {
        name: tool
        for name, tool in configured.items()
        if (name != "query_published_data" or root.get("supplies"))
        and (
            not tool.action
            or (tool.action, tool.operation) in bindings
            or (
                name == "get_model_revision"
                and ("describe_revision", "readRevision") in bindings
            )
        )
    }


def _describe(spec, enabled):
    allowed = {(t.action, t.operation) for t in enabled.values()}
    if "get_model_revision" in enabled:
        allowed.add(("describe_revision", "readRevision"))
        allowed.add(("describe", "getCapabilities"))
    operations = []
    for item in spec["operations"]:
        bindings = [
            b
            for b in item["bindings"]
            if (item["operation"], b["operationId"]) in allowed
        ]
        if bindings:
            operations.append({**item, "bindings": bindings})
    return {
        **{k: v for k, v in spec.items() if k != "calculationInput"},
        "operations": operations,
    }


def tools(client: Client, feedback: bool, params: dict | None = None):
    """清单按当前候选动作筛选。直接调用由原用例核权，前次清单不参与授权。"""
    configured = {
        name: tool
        for name, tool in _TOOLS.items()
        if (name != "submit_feedback" or feedback) and client.supports(tool.operation)
    }
    if params is None:
        root = client.capabilities()
        enabled = _enabled(root, configured)
        actions = {op["operation"] for op in _describe(root, enabled)["operations"]}
        return {
            "tools": [
                {
                    "name": name,
                    "description": t.description,
                    "inputSchema": _schema(client, t, actions),
                }
                for name, t in enabled.items()
            ]
        }

    name = params.get("name")
    args = params.get("arguments", {})
    if (
        not isinstance(name, str)
        or name not in configured
        or not isinstance(args, dict)
    ):
        raise ValueError("unknown_tool")
    tool = configured[name]
    actions = {t.action for t in configured.values() if t.action} | {
        "describe_revision"
    }
    schema = _schema(client, tool, actions)
    if (
        args.keys() - schema["properties"].keys()
        or set(schema["required"]) - args.keys()
    ):
        raise SuliuError("invalid_tool_arguments")
    method, template = client.operation(tool.operation)
    values = dict(args)
    path = {key: values.pop(key) for key in args if "{" + key + "}" in template}
    if method == "POST":
        if tool.variant in {"search", "result"}:
            values["kind"] = tool.variant
        return client.call(tool.operation, path=path, body=values)
    for key, value in args.items():
        declared = schema["properties"][key]
        array = any(
            option.get("type") == "array"
            for option in declared.get("anyOf", [declared])
        )
        if array:
            # 空数组会被 urlencode 丢弃，导致有条件的查询退化为全范围查询。
            if (
                not isinstance(value, list)
                or not value
                or not all(isinstance(part, str) and part for part in value)
            ):
                raise SuliuError("invalid_tool_arguments")
        elif isinstance(value, (list, dict)):
            raise SuliuError("invalid_tool_arguments")
    if tool.operation == "getCapabilities":
        if "operation" in args and args["operation"] not in actions:
            raise SuliuError("invalid_tool_arguments")
        return _describe(client.capabilities(**args), configured)
    return client.call(tool.operation, path=path, params=values)
