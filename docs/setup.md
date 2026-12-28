# 部署与交付

## 运行与接入

需要 Python 3.12、uv、可连接的 PostgreSQL 15 或更高版本。迁移依赖 `NULLS NOT DISTINCT`。先按下表设置环境变量，再从源码根目录或解压后的运行包根目录执行下列命令。需要文件交换时将第一条改为 `uv sync --locked --no-dev --python 3.12 --extra files`。依赖需可从锁定的源或本地缓存取得。

```sh
uv sync --locked --no-dev --python 3.12
uv run --no-sync python -m suliu.migrate
uv run --no-sync python -m uvicorn suliu.api:create_app --factory --lifespan on --no-access-log
```

最后一行启动默认工厂，供核对服务启动和 `/openapi.json`。业务接入时，将命令中的 `suliu.api:create_app` 换成部署方可导入的 `模块名:工厂名`，保留 `--factory`。该无参工厂按下文约定接入身份和授权。

迁移命令只读取 `SULIU_DATABASE_URL`。启动服务时，部署方须提供下表前五项，应用不会自动执行迁移。显式构造 [Settings](../suliu/config.py) 时使用去掉 `SULIU_` 前缀的小写字段名。

| 变量 | 约束与含义 |
|---|---|
| `SULIU_DATABASE_URL` | 必填，非空 PostgreSQL 连接串。明确提供目标库和连接位置。凭据由运行环境提供 |
| `SULIU_MAX_REQUEST_BYTES` | 必填，正整数，单次请求字节数，包含文件表单开销 |
| `SULIU_MAX_MEMBERS` | 必填，正整数，输入和结果的成员数上限 |
| `SULIU_MAX_RESPONSE_BYTES` | 必填，正整数，业务响应编码后的字节数上限 |
| `SULIU_STATEMENT_TIMEOUT_MS` | 必填，正整数，每条用例 SQL 的超时毫秒数 |
| `SULIU_MAX_CALCULATION_STEPS` | 展开后一次计算允许的步骤数，默认 256 |
| `SULIU_MAX_CALCULATION_WORK` | 单次计算的工作量上限，默认 1,000,000。包含实际输入、中间处理、匹配和展开 |
| `SULIU_MAX_CALCULATION_BYTES` | 输入和中间值的累计计量上限，默认 67,108,864 字节。进程内存由部署环境另行限制 |
| `SULIU_CALCULATION_TIMEOUT_MS` | 有界求值按单调时钟检查的时间预算，默认 30,000 毫秒。与数据库语句超时分别生效 |
| `SULIU_POOL_MIN_SIZE`、`SULIU_POOL_MAX_SIZE` | 每进程的最小、最大连接数，默认 1 和 4。均为正整数，最小值不得超过最大值 |
| `SULIU_POOL_TIMEOUT_SECONDS` | 借用连接的最长等待秒数，默认 30，可为正小数 |
| `SULIU_FILES` | 可选，见下方文件交换配置。关闭文件交换时移除此变量 |

**迁移与重启**　首次迁移需有建表和创建模式的权限。平台在目标库创建 `model`、`ingestion`、`storage`、`governance`、`service`、`computation`、`runtime`、`analytics` 八个模式，首次安装前确认这些名称未被占用。迁移登记表 `platform_migration` 使用迁移连接的默认模式。升级前保留可恢复备份，确认迁移账号可修改既有对象，且 `search_path` 仍定位到原登记表。

脚本按前缀顺序运行，已登记的版本必须与发布目录的前缀一致。每个脚本和它的登记记录在同一事务提交。缺失、断号、空白脚本及与运行包清单不符的脚本会在连接前被拒绝。已经完成迁移的实例重启时只运行服务命令。

**可选向量检索**　需要向量或混合检索时，由部署方在 PostgreSQL 实例安装 pgvector，并在实际应用数据库由有权账号执行 `CREATE EXTENSION IF NOT EXISTS vector`。可用 `SELECT extversion FROM pg_extension WHERE extname = 'vector'` 确认。迁移不会替部署方安装扩展。未启用时仍可运行全文检索。向量由获准提供方生成，按[空间、编码器和版本](intelligence.md)登记。当前使用获准集合上的精确距离计算。

**身份和授权**　默认工厂公开 `/openapi.json`，业务接口未接入身份核验时返回 401。接入方在自己的入口调用 [create_app](../suliu/api.py)，保留默认路由即可。两个回调的边界如下。

- `authenticate(token)` 核验 Bearer 凭据，返回 [Identity](../suliu/context.py) 或 `None`。组织、主体、执行者、委托、角色和接收端取自可信身份源。受益人的组织、主体、执行者、委托和角色须与许可一致。省略 `Identity.role` 时，即使认证通过也匹配不到许可。
- `grant_authority(tx, ctx, old, new)` 根据部署方提供的授权依据返回可审计的引用，拒绝时返回 `None`。仅注入此回调时才挂载授权管理接口。管理方的主体和执行者均不得与受益方的主体或执行者重合。[测试适配器](../tests/test_governance.py) 只在隔离测试中使用。

**首次授权**　管理方可先通过 `POST /api/v1/grants` [登记域级许可](contracts.md#授权与受控读取)，为受益人授予 `register`。受益人的主体与执行者不同时须提供委托。受益人按获准的域和用途通过 `POST /api/v1/definitions` 登记首个模型，平台在同一事务内创建该域。

**挂载与连接**　支持根路径或子路径挂载。工作台、`openapi.json` 与 `api/v1/` 应位于同源、同一应用前缀下。代理和宿主须正确传递 ASGI 路径与 `root_path`，宿主挂载子应用时显式进入子应用生命周期，参见 [mounted](../tests/test_postgres.py)。连接池随进程开启和关闭。直接连接与池连接保留连接串中的其他选项，统一按零时区生成控制记录，并应用语句超时。

求值及准备交接、发头前复核、正文放行和实发观测分别提交。网络发送期间归还数据库连接。借用超时且尚未发头时返回 503 和 `database_busy`。写操作在提交前检查回执大小。响应已开始后无法改写，缺少实发证据时保留待核。按进程数与单池上限估算连接预算，另计独立任务和迁移。每个并发的计量任务在进入求值前会短暂使用一个池外连接，独立提交执行起点，详见[未决用量](operations.md#追查未决用量)。

## 从源码构建和交付

在源码根目录按需执行。前三条各自独立，只需 Python 3.12。含工作台的运行包先按[前端锁](../workbench/package-lock.json)安装依赖并构建。可使用 Node.js 24 和 npm 11.4.2。脚本只新建指定的文件，目标路径已存在时拒绝覆盖。

```sh
python release.py suliu-source.zip --source
python release.py suliu-mcp.pyz --mcp
python release.py suliu-api.zip
npm --prefix workbench ci --ignore-scripts
npm --prefix workbench run build
python release.py suliu-workbench.zip --workbench
```

**GitHub 源码**　把 `--source` 的解压根目录作为仓库根目录，保留隐藏的 `.gitignore` 与 `.gitattributes`，使用 Git 一次纳入文件。源码包包含平台、测试、公开回归样本、文档和工作台源码，不带已安装依赖、构建输出或 Git 历史。打包前检查新增的源码和文档，特别是 `suliu/` 下的全部 Python 文件。部署工厂、身份适配器、凭据和实例数据放在源码树外。

**MCP 入口**　把 `.pyz` 放在调用方，按[接入说明](connections.md#接入-mcp-客户端)启动。只含标准库客户端和工具适配，连接已有平台服务。单独交付运行包时，向接入方提供同版本的接入说明或源码链接，运行包内不含本文和测试适配器。

两种运行包都可以独立选择文件交换。部署时解压整个目录，保留 Python 包、迁移目录、锁文件与 `release.json` 的相对位置。前端构建包含类型检查，运行时无需 Node.js。纯后端包不提供 `/workbench/`。工作台包按入口引用收集资源，启动前核对入口与静态资源。清单记录包内文件的 SHA-256，可对照独立交付的包摘要复核完整性。清单本身不证明来源。

工作台包附带 [第三方组件声明](../workbench/THIRD_PARTY_NOTICES.txt)，覆盖随前端产物分发的运行依赖和构建工具注入的预加载代码。升级相关依赖时按锁定版本核对声明。

## 接入约定

- 在 `create_app` 传入已启用的路由和凭据核验函数。路由统一挂在 `/api/v1`，未配置核验函数时拒绝访问。核验函数只向内交付 `Identity`。适配层按需使用 `UseRequest.context(request)` 把域、用途、请求范围和排查引用传入用例，实际授权由授权服务判断。排查引用不充当数据或提交身份。
- 适配层把 `request.state.db` 交给同步用例。用例用 `with db.transaction() as tx` 界定原子写入，参与模块共用该会话，通过 `tx.execute` 执行参数化 SQL。异常退出回滚。把网络调用、响应发送留在事务外。
- 入口按请求字节限制读取。接收集合的适配器在调用用例前对实际成员调用 `check_member_count`。数据库限制每条语句的执行时间。普通业务响应按序列化后的字节数在发送前检查。写入用例通过适配层提供的回执检查在事务内核对实际编码，直接交付也在提交前检查完整响应字节数。
- 错误返回 `reason` 与 `requestRef`，响应头带 `X-Request-Ref`。日志记录耗时、响应状态、用例 SQL 调用次数、发送字节及是否交完响应体。次数不含建连、事务控制和超时设置。发送完成不代表下游已消费。
