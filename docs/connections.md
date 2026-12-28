# 从外部程序和 AI 客户端接入

已有平台服务时，任何能发 HTTP 请求的程序都可以按公开协议接入。程序和工作台使用同一份接口描述。AI 客户端通过本地 MCP 进程调用其中一组工具。平台负责核验每次操作的身份、用途、真实依赖和披露范围。

| 接入方 | 入口 | 前提 |
|---|---|---|
| 其他语言的服务 | 应用前缀下的 `openapi.json` 与 `api/v1/` | 获得身份凭据、域和用途 |
| Python 程序 | [Client](../suliu/client.py) | Python 3.12，客户端仅用标准库 |
| 文件、数据库或现有程序的数据 | [来源接入命令与通用游标](ingress.md) | 来源已登记，使用已签发的绑定版和批次提交许可。依赖范围见接入说明 |
| AI 客户端 | [接入 MCP 客户端](#接入-mcp-客户端) | 支持标准输入输出的宿主和 Python 3.12 |

## 连接已有服务

尚未部署时先完成[平台启动与身份接入](setup.md#运行与接入)。部署方配置 `authenticate`，按需要注入 `grant_authority`，通过正式授权接口给调用者分配最小使用范围。不要把测试身份适配器用于部署。

Python 客户端、命令行和 MCP 进程读取同一组宿主环境变量。

| 变量 | 值 |
|---|---|
| `SULIU_API_URL` | 应用根地址，含反向代理或挂载前缀，省去 `/api/v1` 和 `/openapi.json`。远端使用 HTTPS，本地回环也可用 HTTP |
| `SULIU_API_TOKEN` | 部署方核验的令牌本身，省去 `Bearer ` 前缀。通过宿主的凭据管理注入 |
| `SULIU_DOMAIN` | 当前域 |
| `SULIU_PURPOSE` | 此身份获准的使用目的 |

其他语言先请求 `GET /openapi.json`，通过 `operationId` 查方法、路径和请求模型。从 `getCapabilities` 开始，业务请求用 `Authorization: Bearer <token>`。域、用途和 `scope=["batch"]` 在 GET 中按查询参数编码（`scope=batch`），POST 中按 JSON 发送。分卷文件的上下文跟随原始 `query`。凭据、客户端标识、数据集名和来源标识各有独立含义。

Python 可用 `Client.from_env()`，或显式传入 `Client(url, token, domain, purpose)`。每个实例绑定一组上下文。`contract` 缓存该服务的静态接口描述。更换部署版本后重新建客户端。授权、目标描述和结果不会缓存。

## 按目标构造请求

以下函数只使用公开的目录项、操作绑定和可投影字段，适用于有查询权的来源、数据集或内容版本。传入某个目录项的 `description` 即可，不要求调用者拥有整份目录。

```python
from suliu import Client


def read_visible_field(client, description):
    options = dict(description)
    operation = options.pop("operationId")
    spec = client.call(operation, params={**options, "operation": "query"})
    query = next((op for op in spec["operations"] if op["operation"] == "query"), None)
    if not query or not query.get("fields", {}).get("project"):
        return None
    body = {
        "inputs": query["inputs"],
        "projection": [{"key": "value", "path": query["fields"]["project"][0]}],
        "limit": 1,
    }
    return client.call("query", body=body)
```

有目录权限时，可用 `client.catalog(kind="source_slice", limit=20)` 逐项迭代，客户端按 `nextCursor` 翻页。已知目标可直接用 `client.capabilities(target=ref)`。已知正式供应取根说明的 `supplies[].description`，以 `supply=true` 查询端口。确定结果用 `client.capabilities(resultRef=ref)`。只有说明权、没有投影权时，上述函数不会申请交付。

| 目标操作 | 从公开说明复制的请求依据 |
|---|---|
| `query` | 普通切面复制 `inputs`，投影从 `fields.project` 选取。正式供应从 `ports` 取输入和可用路径，每项投影指定角色、序号和输出键。结果领取则取固定的 `resultRef` |
| `search` | 绑定 `query`，使用 `constraints.kind`。按 `methods` 与 `required[method]` 选择全文、向量或混合检索，限定到 `textPaths` 和 `vectorSpaces`。后续页按返回的 `nextAfter` 和构建依据请求 |
| `analyze` | 复制 `inputs`，从 `constraints.parameters[method]` 中选取该方法的度量与分组路径。固定结果沿原产出分析 |
| `profile` | 用 `profileData` 查看统计摘要。按 `constraints.paths` 选择可见字段，用 `reference` 指定同一来源或数据集的对照输入。详见[从变化生成待核问题](intelligence.md#从变化生成待核问题) |
| `explore` | 同时需要分析和探索许可。`paths` 标示可探索字段，`explicitPaths` 中的长度测量需显式选择。额度单位见 `budgetUnits` |
| `evaluate` 和 `call` | 前者传即席 `definition`，后者传已获准的 `revision`。复制到 `evaluation.inputs`，与定义的 `source.role` 和 `source.ordinal` 对齐。可调用 `evaluate`，或将 `kind` 设为 `constraints.queryKind` 经 `query` 取内联输出 |

根说明只列候选。目标说明不读取正文、不扣探索额度，执行时仍要检查条件、实际组合和输出披露。调用者要核对 `coverage`、`truncated`、`limitations`、`descriptor` 和 `encoding`，保留十进制字符串精度，并区分缺键、空值和空串。参见[计算](computation.md)、[检索与分析](intelligence.md)和[受控发现测试](../tests/test_target_capabilities.py)。

`client.call(operation_id, path={...}, params={...}, body={...})` 的 `path` 只填路径参数。GET 使用 `params`，POST 使用 `body`。`inspectWork` 查询任务进度，`readResult` 读取结果说明，`query` 领取获准内容。`verifyDelivery` 使用 `path={"id": delivery_ref}` 核对交付。`downloadFile` 按[文件交换](contracts.md#文件交换)提交原查询和分卷参数。上传原件使用该节的 multipart 接口。

平台拒绝或传输失败会抛出 `SuliuError`，可读取 `status`、`reason` 与 `request_ref`。客户端按响应头 `X-Volume-SHA256` 核对分卷原始字节。收到交付头后传输中断或校验失败时，可用错误中的 `delivery_ref` 查证。客户端不会代替调用者自动重送写请求。

## 搜索目录与字段

先核对根能力是否提供 `searchCatalog` 和 `listCatalogFields`。只想了解结构时无需读取样本。可以将目录条目的 `description` 传给能力发现，实际读取仍由目标、用途和本次输入决定。

```python
from suliu import Client

client = Client.from_env()
for hit in client.search_catalog(fieldType="decimal", limit=20):
    options = {k: v for k, v in hit["description"].items() if k != "operationId"}
    if hit["fieldsAvailable"]:
        if options.get("supply"):
            options.update(port=hit["port"], selection=hit["selection"])
        for column in client.list_fields(**options, fieldType="decimal", limit=10):
            print(column["path"], column["field"]["value"])
```

两个方法都返回逐页迭代器。使用 HTTP 或 MCP 时，按同一条件传回 `nextCursor` 至空值。响应可能受字节上限影响，不应按条数判断结束。范围、可见结果或所选版本改变会使续页失效，收到 `cursor_expired` 后重新搜索。

关键词 `q` 在公开字段名、标签和含义中匹配，优先展示完全一致的结果。用 `path` 数组精确指定路径，HTTP 将路径的每一段按顺序写成重复的查询参数。类型、单位、维度和已确认的映射可用 `fieldType`、`unit`、`dimension`、`mapping` 组合筛选。映射声明只解释关系，组合使用须另行核准。

已知引用时可直接查询获准说明的字段。正式供应指定公开端口，数据集分区带上 `scopeKey`。尚未登记为正式目标的外部结构仅由接入维护者管理，普通目录和 MCP 不提供该入口。

## 接入 MCP 客户端

在部署平台之外的机器上，使用 `python -I /absolute/path/suliu-mcp.pyz` 即可。使用源码时也可在源码根目录执行 `python -m suliu.mcp`。两种方式都通过标准输入输出通信，不开启监听端口。首次启动前将上表四个环境变量交给客户端宿主，确认它会向子进程传递这四项。无需把数据库、对象存储或来源系统的凭据交给模型。

以下是支持 `mcpServers` 的宿主配置形状。将程序名与包路径换成宿主上可执行的 Python 及实际绝对路径。如果宿主默认清空环境，使用该宿主的受控变量传递机制。

```json
{
  "mcpServers": {
    "suliu": {
      "command": "python",
      "args": ["-I", "/absolute/path/suliu-mcp.pyz"]
    }
  }
}
```

## 工具与权限

连接后先列举工具，按需调用 `get_capabilities`。各工具只接收公开目标及请求参数。身份、域、用途和请求范围由进程绑定。多人共用宿主时，按授权上下文分别启动进程。委托和接收端在部署方的身份核验环节确认。

| 目的 | 工具 |
|---|---|
| 发现目标、模型和条件 | `get_capabilities`、`list_catalog_entries`、`search_catalog`、`list_fields`、`get_model_revision` |
| 查询、正式供应、检索 | `query_data`、`query_published_data`、`search_data` |
| 分析、画像、有限探索和查证发现 | `analyze_data`、`profile_data`、`explore_data`、`get_finding`、`get_finding_value` |
| 任务进度、结果说明和领取 | `get_task`、`describe_result`、`fetch_result` |
| 交付依据和血缘 | `verify_delivery`、`trace_lineage`、[`export_lineage`](contracts.md#单向导出-openlineage) |
| 反馈材料登记 | `submit_feedback`，默认关闭 |

工具清单按当前权限筛选。先查具体目标的 `operations`，将对应 `inputs` 和字段约束带到工具参数中。检索和结果领取的 `kind` 由适配器固定。已撤销的许可即使留在旧清单中也无法通过平台核权。工具不接受自选服务地址、任意 SQL、授权签发、采纳、发布或撤回操作。

`export_lineage` 默认按平台交付输出。原接收方已[登记目的对象及版本](contracts.md#对应到外部目的对象)且当前有权核查时，可传 `output="destination"`。登记由获授权的应用或工作台完成，通用 MCP 工具只提供查证和导出。

查询和领取会产生真实交付记录，分析和探索可能登记证据、消耗预算。反馈登记须由宿主在启动参数末尾加 `--feedback`，并具备 `submit_feedback` 和相应材料读取资格。先通过来源入口受理，再传提交 `id` 和 `items` 中的位置与路径。核准和后续使用仍各自受控。

在共享查询端口上，通过公开的 `kind` 常量识别检索和结果领取。普通查询与正式供应使用 OpenAPI 请求模型的 `x-suliu-variant`，分别为 `data` 和 `supply`。血缘查询使用 `lineage` 分支。组件名可以变化，客户端应跟随分支的引用解析属性。部署只挂载一部分端口时，发现结果会剔除未挂载的绑定。可用工具是候选集合，单个目标能否使用还取决于当前权限、字段和实际数据。

新版 `server/discover` 和 `tools/list` 返回 `cacheScope="private"` 与 `ttlMs=0`，按当前调用上下文重新发现。

协议支持[标准输入输出](https://modelcontextprotocol.io/specification/2026-07-28/basic/transports/stdio)。`2026-07-28` 使用[逐请求元数据与服务发现](https://modelcontextprotocol.io/specification/2026-07-28/server/discover)，`2025-11-25` 和 `2025-06-18` 使用[初始化握手](https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle)。每行一个 UTF-8 JSON-RPC 消息。成功内容见 `structuredContent` 和文本块，业务拒绝返回 `isError=true`。取消会停止发送该请求的结果，不撤销已经在平台成立的事实。交付证据 L0 仅说明响应越过平台发送边界，不能证明模型已读或已采纳。详情见[独立进程联调](../tests/test_mcp.py)。
