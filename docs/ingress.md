# 从文件、程序或数据库发现结构并接入数据

`python -m suliu.ingress` 在部署方的机器上执行。可以先独立登记外部结构，准备好来源绑定后再提交数据，也可直接使用现有绑定。服务端沿用 [来源接入与同版重读](contracts.md#来源接入与同版重读) 的授权、核对和重送规则。命令不登记来源、不替换已有版本，也不保存输入文件原件。需要增量接入时可以提供来源区间和逐成员变化声明。

## 准备入口

从源码根目录或完整运行包执行。轻量接入环境使用 Python 3.12+ 和 `pydantic>=2.10,<3`，仅在使用 PostgreSQL 来源时额外需要 `psycopg[binary]>=3.2,<4`。使用已有平台开发环境时依赖已齐备。

需要访问平台时，把部署方提供的 `SULIU_API_URL`、`SULIU_API_TOKEN`、`SULIU_DOMAIN`、`SULIU_PURPOSE` 注入本地进程。地址使用应用前缀，保留挂载子路径，省去 `/api/v1`。远端使用 HTTPS。来源库使用单独的只读连接，凭据、表名、文件路径和查询语句均留在部署端。

## 发现并登记结构

按下文[数据库配置](#读取数据库)指定本地只读来源。以下两个 `discover` 命令在本地分别列出对应范围内可见的表和视图，不连接平台。

```powershell
python -m suliu.ingress discover postgres --schema public
python -m suliu.ingress discover sqlite
```

接入维护者须拥有当前域和用途下的 `manage_source_metadata`。每次选择一个对象，指定供维护者识别的命名空间和对象键。它们由提供方分配，避免把连接信息写入标识或字段说明。数据库模式或来源不同的同名对象应分开命名。

```powershell
python -m suliu.ingress observe postgres --schema public --table $table --namespace $ns --object-key $key
python -m suliu.ingress observe sqlite --table $table --namespace $ns --object-key $key
python -m suliu.ingress observe csv --file rows.csv --namespace $ns --object-key $key
python -m suliu.ingress observe json --file structure.json
```

数据库只读系统目录。PostgreSQL 仅读取具备列选择权的结构，只有部分列权限时标记部分覆盖。SQLite 的声明类型、CSV 表头都不足以证明实际值类型，未知通用类型留空。CSV 只解释表头，JSON 入口要求一份显式结构清单，不能把内容文件当作清单。

独立 Python 适配器可把同样的清单传给 `record_observation`。每个字段以路径数组定位，键名中的点不拆分。清单不含样本、连接地址或认证材料。

```python
from suliu import Client
from suliu.ingress import record_observation

def record(namespace, key, observed_at, native_fields):
    return record_observation(Client.from_env(), {
        "namespace": namespace,
        "objectKey": key,
        "kind": "collection",
        "observedAt": observed_at.isoformat(),
        "coverage": "unknown",
        "fields": [
            {"path": list(path), "nativeType": kind}
            for path, kind in native_fields
        ],
    })["observationRef"]
```

`observedAt` 为带时区的来源观察时间，`recordedAt` 由平台生成。这里的 `coverage` 只描述约定范围的结构覆盖，取 `complete`、`partial` 或 `unknown`。已知时可按字段提供 `type`、`label`、`meaning`、`unit`、`dimension`、`nullable`、`precision` 和 `scale`，在观察中提供 `limitations` 字符串列表。原生类型无法对应通用类型时，仅保留 `nativeType`。若来源能保证对象或字段具有稳定身份，可在各自级别声明 `nativeId`。未声明时仅按域、命名空间、对象种类、对象键和字段路径定位，不推定不同名称属于同一实体。

## 比较和确认观察

通过 [公开协议](connections.md) 的操作名调用。只有授权维护者可以读取这些观察，通用 MCP 工具和正式数据目录均不列举它们。

| 操作 | 参数与结果 |
|---|---|
| `recordSchemaObservation` | 在请求上下文的 `observation` 内提供上述清单。回执含 `observationRef`。每次观察独立保留 |
| `listSchemaObservations` | 可按 `namespace`、`objectKey` 筛选。默认每个对象列来源时点最新的一份，`history=true` 展开旧记录。按 `limit` 和 `nextCursor` 原样续页，保持首次查询的记录截止及过滤条件 |
| `getSchemaObservation` | 按观察引用查证。加 `includeBindings=true` 查看关联的来源和绑定版本。有权说明模型修订时可见该版字段对应 |
| `compareSchemaObservations` | 路径指定待核观察，提交同一对象的 `previous` 或具有说明权的 `modelRevision`，也可同时提交。结果含 `changes`、`correspondence` 及未覆盖的 `missingModelFields` |

局部观察缺少某字段只表示 `unobserved`。同一稳定字段换名时保留新旧定位。结构完整时消失的路径也不会自动移除任何正式数据。与模型相比，`compatible` 仅表示已声明的同路径属性可以对应，`review` 提示人工复核，`unmapped` 表示未找到目标。正式修订、定向兼容性和消费者影响继续通过 `registerDefinition`、`reviseDefinition`、`compareRevisions` 和 `issueRevision` 处理。

## 确认绑定和提交数据

签发模型和来源契约后，通过 `registerSource` 登记 `protocol=json` 的来源，后续使用 `rebindSource` 换绑。两种请求均可加 `observationRefs` 引用同域的观察。可在 `fieldMappings` 中逐项指定观察引用 `observationRef`，并用两个路径数组 `path` 和 `target` 分别定位原始字段和模型字段。每个观察内的同一路径只能指定一次。关联观察须有结构维护权，关联字段还须有该模型的 `describe_revision`。绑定和关联在同一事务中确认，换绑时明确提供新一版的依据。

关联只保存确认依据，部署方通过下文列映射执行具体转换。取得 `source` 和 `bindingRevision` 后，另行授予发送方在该来源绑定、域和用途下的 `submit` 许可。绑定版须与这次材料对应，不能用模型版号替代。

下面是 PowerShell 中五种独立的读取方式。`$source`、`$revision` 分别取登记回执的来源引用与绑定版。每次只选一条执行。

```powershell
python -m suliu.ingress json --file rows.json --source $source --binding-revision $revision
python -m suliu.ingress jsonl --file rows.jsonl --source $source --binding-revision $revision
python -m suliu.ingress csv --file rows.csv --mapping columns.json --source $source --binding-revision $revision
python -m suliu.ingress sqlite --table rows_view --source $source --binding-revision $revision
python -m suliu.ingress postgres --schema public --table rows_view --source $source --binding-revision $revision
```

文件和标准输入均接收 UTF-8，允许文件开头带 UTF-8 签名。`--file -` 从标准输入读到结束。上游须能交付一份有界材料，且能区分正常结束与截断。管道中断可能恰好落在合法行尾，不能据此确认上游完整。下面给出支持输入重定向的 shell 写法。接外部程序时，可把相同命令放在管道的接收端。

```sh
python -m suliu.ingress jsonl --file - --source "$source" --binding-revision "$revision" < rows.jsonl
```

## 原样读取与列映射

- JSON 顶层是对象数组，JSONL 每行一个对象，拒绝空行。各层对象内的键必须唯一。缺键、显式空、空串和重复成员分别保留。精确小数使用普通十进制字符串。浮点字面量、指数形式的数值和非有限数会中止本批。
- CSV 首记录是唯一且非空的列名，按逗号分隔。双引号包围的字段可含换行和逗号，内部双引号写两次。各行列数必须相同。默认全部按文本，保留前导零、空串、空白和引号内的换行。列名里的点是原名的一部分。
- 未提供 `--mapping` 时读取全部列，沿用原键。提供时，映射文件是非空 JSON 对象，键是原列名。数据库只查询列出的列，CSV 表头须与原列名集合一致。JSON 和程序输入允许个别成员缺键，遇到未声明列则整批拒绝。

下面的 `columns.json` 同时声明路径、类型与保留标记。`path` 每段是一个完整字段键，省略时使用原列名。各路径不能相同或互为前缀。

```json
{
  "raw.id": {"path": ["id"], "type": "text"},
  "value": {"path": ["details", "value"], "type": "decimal", "null": "\\N", "missing": "\\M"},
  "at": {"type": "instant"},
  "items": {"type": "array"}
}
```

`null` 与 `missing` 必须是不同的非空字符串。声明后，在该列按解码后的完整文本匹配，分别写入显式空或省略目标键。CSV 引号无法转义这些保留标记。若原文可能取到标记本身，请改用 JSON 的原生空值和缺键，取消标记。嵌套路径下所有字段都缺席时，不额外创建空的父对象。

| `type` | 接收的表示 |
|---|---|
| `text`、`enum` | 原始字符串，枚举词表由平台核对 |
| `integer` | 整数或规范十进制整数字符串。带前导零的标识应按文本保留 |
| `decimal` | 无指数的十进制字符串、整数或 Python `Decimal`。保留原小数位 |
| `boolean` | 布尔值或严格小写的 `true`、`false` |
| `date`、`instant` | 日期为 `YYYY-MM-DD`。时刻用 `T` 分隔，须有 `Z` 或 `±HH:MM`，最多六位小数，原文本偏移保留 |
| `object`、`array` | 对应的原生对象、数组或一格完整的 JSON 文本，沿用相同的重名和精度检查 |

未声明类型时不猜测字符串含义。整数超出 ±(2⁵³−1) 时用十进制字符串传送。缺失类型信息的二进制、浮点数和无时区的日期时间对象均拒绝。服务端仍按签发模型核对必填、空值、类型、范围和唯一性。

## 读取数据库

| 来源 | 部署端配置与范围 |
|---|---|
| SQLite | `SULIU_SOURCE_SQLITE` 取已有文件路径。只读打开 `main` 内的一张表或视图，按实际返回值解码。精确小数和带前导零的编号应在来源保留为文本，已转成浮点数的内容无法据此恢复 |
| PostgreSQL | `SULIU_SOURCE_POSTGRES_DSN` 取只读账号的连接串。`--schema` 默认 `public`。只读事务内用一个服务端游标读取。支持文本、布尔、整数、`numeric`、`date`、`timestamptz`、`json` 和 `jsonb`。`timestamptz` 按来源连接时区呈现同一瞬间，数据库没有保留写入时的原偏移。需要原偏移时另取保留该信息的源字段 |

一次查询覆盖该连接可见的表或视图结果。需要筛选范围、转换特殊类型时，由来源方先提供获准视图。数据库入口不承诺行序、可重现快照或变更捕获。有顺序要求时，请从来源提供按约定稳定排列的文件或查询结果。数据库账号只授予预定范围的读取权。

## 其他驱动或 Python 程序

已有程序可以把映射迭代器直接传给 `submit_rows`。对已执行查询的同步 DB-API 2.0 游标，`cursor_rows` 按 `description` 的列名逐次调用 `fetchone()`，不要求游标本身可迭代。驱动、只读查询、快照、事务和资源释放由调用程序管理。

```python
from suliu import Client
from suliu.ingress import cursor_rows, submit_rows


def send_result(cursor, source, revision):
    return submit_rows(Client.from_env(), source, revision, cursor_rows(cursor))
```

`submit_rows` 另接收关键字参数 `mapping`、`expected_count`、`submission_key`、`segment` 和 `change`。`mapping` 直接传上述格式的字典。Python 日期、带时区的 `datetime` 和有限 `Decimal` 会转成平台约定的字符串。调用方应确保驱动解码前没有丢失精度、覆盖重名键或丢弃时区。

## 按分区接收和恢复

普通批次保持原有约定。需要从已确认位置恢复时，为已有 `submitBatch` 增加 `segment`。要求来源启用可信编号并提供 `submissionKey`。命令行用 `--segment` 读取 UTF-8 JSON 对象。来源、绑定版、代次和分区共同确定一条序列，首段从 0 开始，后续沿用同一 `mode`。逻辑区间左闭右开，宽度由来源协议决定，应送成员数仍单独提供。

```json
{"generation":"g1","partition":"p1","mode":"manifest","start":5,"end":8}
```

| 模式 | 部署端提供的证据 |
|---|---|
| `manifest` | 外部变化清单及该段对应的成员。来源负责确定序号、代次和应送数 |
| `cursor` | 可靠全序上的原生游标 `after`，非首段还须提供 `before`。每个游标包含 1 至 8 个原文字符串，每项最多 256 字符。平台只核对相邻边界是否相等，排序由来源解释 |
| `snapshot` | 同一作用范围的完整快照。局部查询、读取失败和缺失计数都不能用来声明完整替换 |

序列标识和游标仅放可披露的位置数据。不要填入连接串、路径、认证材料或样例正文。来源回退、排序规则改变或编号重新使用时须由来源声明新代次，旧代次仍可独立核查。来源换绑后从新绑定重新确认，旧绑定的既有许可只在其原有范围和有效期内生效。

分区定位不改变源成员身份。采用 `source_key` 的契约仍按来源、代次和源键识别成员，分区内才唯一的编号应先转换成稳定的来源键。送达编号单独按已签发契约的 `intentScope` 确定范围。换分区、换绑或调整应送数都不能用同一编号冒充原件重送。

以具有该来源绑定 `inspect_source_progress` 权限的身份查询进度。公开客户端会带入域、用途和范围。

```python
progress = client.call(
    "inspectSourceProgress",
    path={"id": source},
    params={"bindingRevision": revision, "generation": "g1", "partition": "p1", "limit": 10},
)
```

`confirmedThrough` 是尚未确认的首个逻辑位置，`resumeCursor` 是该边界处的原生游标。只使用这两个值恢复，不能使用最近送达或最大序号。没有已知区间时位置为 0。乱序实收可暂记为 `waiting`，缺段补齐后连同边界相接的后续区间一起确认。未声明应送数、成员不完整、结构不合格或变化依据不足的区间记为 `incomplete`，不推进位置。提前送到的原生游标与后来已证边界不合时标为 `conflict`。修正内容或区间须用新的可信送达编号。相同编号重送只核对原收据，重叠的独立送达不能覆盖有效区间。

`items` 按登记顺序列出提交引用、接收时间、覆盖和区间状态。`gaps` 显示截至已报最大边界仍须确认的缺口，最多返回前 `limit` 项，`gapsTruncated` 表示还有缺口。默认每页 20 项，可选 1 至 100 项。需要继续查看历史时把 `nextCursor` 作为下一次的 `cursor`。若期间进度发生变化，重新读取首页。分区进度不授予正文、回执明细、处理或采用权。

### 选择部署端读取方式

在有稳定复合顺序的来源上，`submit_cursor_page` 每次查询已证分区位置，调用部署方的 `read_page(after, limit)`，再提交一页。调用身份需同时有该绑定的进度查询和提交权限。`keys` 按来源排序指定 2 至 8 个列名，支持整数、短文本和带时区时刻。相同时间下仍须有唯一的次级定位。回调接收原生值元组或首次读取的 `None`，使用严格大于该边界的排序条件，返回同一稳定快照中的行迭代器和独立核实的页内应送数。函数拒绝缺列、重复键、乱序、类型变化和数量不符的页。空页返回 `None`。没有可靠全序或存在迟到回写时，应改用变化清单或快照核对。

```python
from suliu.ingress import submit_cursor_page

receipt = submit_cursor_page(
    client, source, revision, read_page,
    generation=generation, partition=partition, keys=order_columns,
    submission_key=delivery_id,
)
```

对可在部署端内存中完整核对的两份同范围快照，调用 `compare_snapshots(previous, current, keys=key_columns, previous_count=n, current_count=m)`。成员以不重复的文本或整数列组合定位。返回新增 `added`、前后值对 `changed` 以及本期缺席的 `absent`。只有来源对该范围有明确权威性并指定 `authoritative=True` 时，缺席成员才列为 `removed` 候选。差异计算不提交数据，也不改变平台内容。

### 显式变化与采用

`--change` 接收与已签发输入契约一致的 UTF-8 JSON 变化声明。若同步提供 `--segment`，两者须使用同一 `generation`。来源分区与数据集的目标 `scopeKey` 分别声明。附带变化的提交仍需在契约允许的动作、成员标识、基版和可写范围内核对。追加和替换传完整成员，局部修改逐成员传操作数组，移除逐成员传空对象。后两类直接使用模型路径与成员引用。完整替换还需契约允许、`complete: true`、有效起点和独立数量依据。

```powershell
python -m suliu.ingress json --file rows.json --source $source --binding-revision $revision --submission-key $key --expected-count $count --segment segment.json --change change.json
```

提交和分区位置在同一事务内生效。结构变化仍须先核对观察、模型与签发契约，必要时显式换绑。接收后使用已有的 `inspectSubmission` 及目标修订流程核对基版、字段来源、授权和质量。采用选择、正式供应切换由各自操作决定，来源位置不会自动改变它们。

## 限量、回执与重送

命令按当前身份发现 `v1` 的 `submitBatch`，读取 `maxMembers` 和 `maxRequestBytes`。输入文件、标准输入和映射文件分别受同一字节上限约束。CSV 单个字段依照本次有界文件长度解析。转换后的请求连同域、用途、范围和批次字段再次按实际 UTF-8 字节数核对。数据库和迭代器至多多取一条检查超量。解析失败或超限时，本次不会提交前缀或自动分批。

只在有独立清单时提供 `--expected-count`。未提供时，即使全部成员通过结构检查，覆盖范围仍为 `unknown`。实收数与声明不符或存在不合格成员时，平台保存实收事实并返回 `partial`。`--submission-key` 只用于已约定可信送达编号的来源。重送原件须沿用相同编号、绑定版、应送数、成员及顺序，并具备原提交的回执查证权。省略编号的每次请求独立受理，遇到通信中断先核实实收情况。

标准输出为平台 JSON 回执，核对 `submission`、`received`、`validCount` 和 `coverage`。退出码 `0` 表示已收且覆盖为 `complete` 或 `unknown`，`3` 表示已收但存在差额，`1` 表示本地读取或平台请求失败，`2` 表示命令参数有误。接收回执不授予读取权，也不表示已采用或发布。

[接入回归测试](../tests/test_ingress.py) 包含标准输入、列映射、只读来源、重送与重读。[结构适配测试](../tests/test_schema_connectors.py) 和[观察及绑定测试](../tests/test_schema_observations.py) 覆盖来源发现、历史比较、权限收窄和事务回滚。[增量适配测试](../tests/test_incremental_ingress.py) 和[分区进度测试](../tests/test_source_progress.py) 覆盖复合游标、快照差异、并发重叠、乱序补段和显式修订。
