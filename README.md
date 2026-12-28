![溯流 · Suliu](docs/assets/suliu.svg)

<p align="center">
  <a href="README.en.md">English</a> ·
  <a href="docs/setup.md">部署</a> ·
  <a href="docs/ingress.md">数据接入</a> ·
  <a href="docs/connections.md">Python 与 HTTP</a> ·
  <a href="docs/connections.md#接入-mcp-客户端">MCP</a> ·
  <a href="docs/workbench.md">工作台</a> ·
  <a href="CHANGELOG.md">更新日志</a>
</p>

**溯流（Suliu）是一个为应用和 AI 提供可追溯数据的开源数据中台。** 它把文件、数据库和程序提交的数据按版本管理。给定一次交付的编号，有权限的人可以查到它用了哪版数据、哪些字段影响了结果，以及平台实际发出了哪些字段。

假设今天修正了一个字段，昨天的报表还能解释吗？溯流保留当次交付的输入、计算依赖和披露范围。即使数据集已经采用新版本，面向下游的服务也可以继续供应上一版，直到维护者明确切换。

## 数据如何流转

<picture>
  <source media="(max-width: 600px)" srcset="docs/assets/data-flow-portrait.svg">
  <img src="docs/assets/data-flow.svg" width="100%" alt="来源数据按版本接入。直接查询和正式供应分别选择输入，经过授权后交付给应用。计算结果和外部反馈经复核后可用于修订。">
</picture>

- **接入**　可以先查看 PostgreSQL、SQLite 的表结构或 CSV 表头，再确认字段对应关系。连接信息留在来源侧。[接入与增量同步](docs/ingress.md)
- **计算**　筛选和关联用到的字段也会影响结果。来源修订后，可以先看哪些输出受影响，再决定复用或补算。[计算依赖](docs/computation.md) · [维护预览](docs/operations.md#变化维护预览与历史补算)
- **交付**　调用方按身份、用途和接收范围取得数据。可以从交付编号反查来源，或在授权范围内导出 [OpenLineage 事件](docs/contracts.md#单向导出-openlineage)。
- **反馈**　发送完成、对方签收、实际使用和产生效果分别取证。也可以比较两版数据的分布和缺失率，从变化中挑选值得验证的问题。[反馈与更正](docs/operations.md#交付反馈与更正) · [画像与探索](docs/intelligence.md#从变化生成待核问题)

## 快速开始

### 在本地比较两份快照

安装 [uv](https://docs.astral.sh/uv/) 后，运行以下命令进入 Python。这个例子无需启动服务或连接数据库。

```sh
git clone https://github.com/Lunriv/suliu.git
cd suliu
uv run --locked --no-dev --python 3.12 python
```

两份快照使用相同的主键。第二份快照少了一行，能据此判断它已被删除吗？`previous_count` 和 `current_count` 分别取自来源声明的应有行数。

```python
from suliu.ingress import compare_snapshots

before = [{"id": 1, "value": 8}, {"id": 2, "value": 5}]
after = [{"id": 1, "value": 9}]

changes = compare_snapshots(
    before, after, keys=("id",), previous_count=2, current_count=1
)
print(changes["absent"])   # [{'id': 2, 'value': 5}]
print(changes["removed"])  # []
```

`id=2` 只会列为缺席。只有来源有权确认这个范围内的删除，且调用方明确指定 `authoritative=True`，它才会列入候选移除项。比较过程不会修改数据。[快照、变化清单与恢复位置](docs/ingress.md#按分区接收和恢复)

### 在已有服务中查找数据

从源码根目录运行。先让宿主提供[服务地址、令牌、数据域和用途](docs/connections.md#连接已有服务)，并确认当前身份可搜索目录。Python 客户端只用标准库。

```python
from itertools import islice
from suliu import Client

client = Client.from_env()
matches = client.search_catalog(fieldType="decimal")
for item in islice(matches, 5):
    print(item["target"], item["matches"])
```

这段代码列出最多五个包含可见定点数字段的目标及命中原因，不读取数据行。要取值，先查看目标允许投影的字段，再[发起查询](docs/connections.md#按目标构造请求)。

其他语言从 `/openapi.json` 获取接口描述。支持 MCP 的宿主可以启动 `python -m suliu.mcp`，通过标准输入输出调用 `search_catalog`、`list_fields` 和 `query_data` 等[已获准的工具](docs/connections.md#工具与权限)。

## 自行部署

服务端需要 Python 3.12+ 和 PostgreSQL 15+。文件交换可选 MinIO，向量检索可选 pgvector。React 工作台和外部程序使用同一套公开接口。

按[部署指南](docs/setup.md#运行与接入)配置数据库与请求上限，再执行迁移并启动服务。默认入口可用于检查接口描述。开放数据访问前，部署方需要接入身份核验，并为具体数据域和用途授予权限。

[部署与升级](docs/setup.md) · [数据契约与治理](docs/contracts.md) · [构建独立运行包](docs/setup.md#从源码构建和交付)

## 参与开发

[![CI](https://github.com/Lunriv/suliu/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Lunriv/suliu/actions/workflows/ci.yml)

[源码导读](docs/architecture.md)沿着一次查询介绍各模块的职责、事务边界和测试入口。提交改动前请阅读[贡献指南](CONTRIBUTING.md)。

溯流采用 [Apache License 2.0](LICENSE)。前端依赖许可见[第三方声明](workbench/THIRD_PARTY_NOTICES.txt)。
