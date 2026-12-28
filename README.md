# 溯流 · Suliu

**面向应用与 AI 的可信数据底座。** 把不同来源的数据接入同一套模型、权限和版本体系。调用方可以追溯一次交付用了哪些数据、依据哪个版本、披露了哪些字段，以及后续能否继续使用。

[接入已有服务](docs/connections.md) · [导入数据](docs/ingress.md) · [首次部署](docs/setup.md) · [工作台](docs/workbench.md) · [贡献指南](CONTRIBUTING.md) · [Apache-2.0](LICENSE)

## 先选入口

| 目标 | 从这里开始 |
| --- | --- |
| 让程序读取或提交数据 | [HTTP 与 Python](docs/connections.md#连接已有服务) · [按公开描述构造请求](docs/connections.md#按目标构造请求) |
| 让 AI 使用获准的数据 | [本地 MCP 服务](docs/connections.md#接入-mcp-客户端) · [工具与权限](docs/connections.md#工具与权限) |
| 接入文件、数据库或其他程序 | [JSON、JSONL、CSV、SQLite、PostgreSQL、迭代器与 DB-API 游标](docs/ingress.md) |
| 管理版本、授权、质量和正式供应 | [数据契约与治理](docs/contracts.md) · [文件交换](docs/contracts.md#文件交换) |
| 清洗、关联、汇总或复用计算结果 | [计算与结果](docs/computation.md) |
| 检索、分析、验证发现或主动探索 | [检索与分析](docs/intelligence.md) |
| 运行任务、持续交付和核实反馈 | [任务与连续交换](docs/operations.md) |

## 连接已有服务

从服务提供方获取应用根地址、凭据、数据域和用途。将它们分别注入调用进程的 `SULIU_API_URL`、`SULIU_API_TOKEN`、`SULIU_DOMAIN` 和 `SULIU_PURPOSE`。地址保留挂载前缀，省去 `/api/v1`。凭据由宿主管理。

在源码根目录使用 Python 3.12 或更高版本运行以下代码。客户端只使用标准库。

```python
from suliu import Client

client = Client.from_env()
for operation in client.capabilities()["operations"]:
    print(operation["operation"], [b["operationId"] for b in operation["bindings"]])
```

第一步只发现候选操作。读取数据时，先查询目标的可用字段和输入，再按[最小读取示例](docs/connections.md#按目标构造请求)发起查询。其他语言从同一应用前缀下的 `/openapi.json` 获取路径与请求结构。MCP 客户端可以直接启动 `python -m suliu.mcp`，调用 `get_capabilities`。

## 数据如何流转

```mermaid
flowchart TB
    src["来源文件 · 数据库 · 外部程序"] --> input["来源契约与批次接入"]
    caller["应用 · React 工作台 · MCP"] --> api["公开接口与能力发现"]
    api --> input
    input --> slice["统一数据切面<br/>来源提交 · 数据集 · 内容版本"]
    slice --> compute["清洗 · 关联 · 计算 · 物化"]
    compute -->|采用固定结果| slice
    slice --> release["质量判定与正式发布"]
    slice -->|直接读取| delivery["受控交付与实发证据"]
    release --> delivery
    compute --> analytics["检索 · 分析 · 主动探索"]
    slice --> analytics
    analytics -->|经核准的发现| compute
    api -->|按目标请求| delivery
    delivery --> out["获准接收端"]
    out -.->|签收、使用与反馈材料| review["证据核对与评审"]
    review -.->|获准修订| slice
    review -.->|提出待验证问题| analytics
    policy["身份与用途 · 字段权限 · 血缘 · 撤回"] -.-> slice
    policy -.-> compute
    policy -.-> analytics
    policy -.-> delivery
```

内容采用与正式发布各自选择版本。已交付、已签收和已使用分别记录。反馈材料经过核实和授权才能用于后续修订或分析。外部应用自行负责决策和执行。

## 自行部署

平台使用 FastAPI 与 PostgreSQL 15+，按需启用 MinIO 文件交换、pgvector 向量检索和 React 工作台。准备 Python 3.12 和 uv，按[部署说明](docs/setup.md#运行与接入)配置数据库和处理上限，再在仓库根目录执行。

```sh
uv sync --locked --no-dev --python 3.12
uv run --no-sync python -m suliu.migrate
uv run --no-sync python -m uvicorn suliu.api:create_app --factory --lifespan on --no-access-log
```

默认工厂可以核对服务启动与接口描述。业务访问需要部署方在自己的应用工厂里接入身份核验，并给调用方授予相应权限。启用文件交换时需在同步依赖时加上 `--extra files`。

| 维护方 | 负责的内容 |
| --- | --- |
| 溯流 | 通用数据模型、计算、分析、治理、交付证据、接口和数据库迁移 |
| 部署方 | 应用工厂、身份与授权依据、网络、数据库、对象存储、凭据与备份 |
| 实例管理方 | 组织、数据域、模型与契约、具体来源、数据、用途权限与留存要求 |

仓库仅包含平台源码、公开回归样本和构建所需的文件。部署工厂及实例材料请留在仓库外。详见[构建与交付](docs/setup.md#从源码构建和交付)、[验证方法](CONTRIBUTING.md#本地验收)和[版本变更](CHANGELOG.md)。

## 许可

溯流采用 [Apache License 2.0](LICENSE)。前端依赖的许可与声明见[第三方声明](workbench/THIRD_PARTY_NOTICES.txt)。
