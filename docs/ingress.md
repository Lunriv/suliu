# 从文件、程序或数据库送入一批数据

`python -m suliu.ingress` 在部署方的机器上读取一次数据，按指定的来源绑定版提交一批普通成员。服务端沿用 [来源接入与同版重读](contracts.md#来源接入与同版重读) 的授权、核对和重送规则。命令不登记来源、不替换已有版本，也不保存输入文件原件。要求逐成员变化声明的契约请直接按 `submitBatch` 的 `change` 约定提交。

## 准备入口

从源码根目录或完整运行包执行。轻量接入环境使用 Python 3.12+ 和 `pydantic>=2.10,<3`，仅在使用 PostgreSQL 来源时额外需要 `psycopg[binary]>=3.2,<4`。使用已有平台开发环境时依赖已齐备。

先签发模型和来源契约，登记 `protocol=json` 的来源。取得 `source`、`bindingRevision`，授予发送方在该来源绑定、域和用途下的 `submit` 许可。绑定版须与这次材料对应，不能用模型版号替代。

把部署方提供的 `SULIU_API_URL`、`SULIU_API_TOKEN`、`SULIU_DOMAIN`、`SULIU_PURPOSE` 注入本地进程。地址使用应用前缀，保留挂载子路径，省去 `/api/v1`。远端使用 HTTPS。来源库使用单独的只读连接，凭据、表名、文件路径和查询语句均留在部署端。平台只收成员及约定的批次字段。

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

`submit_rows` 另接收关键字参数 `mapping`、`expected_count` 和 `submission_key`。`mapping` 直接传上述格式的字典。Python 日期、带时区的 `datetime` 和有限 `Decimal` 会转成平台约定的字符串。调用方应确保驱动解码前没有丢失精度、覆盖重名键或丢弃时区。

## 限量、回执与重送

命令按当前身份发现 `v1` 的 `submitBatch`，读取 `maxMembers` 和 `maxRequestBytes`。输入文件、标准输入和映射文件分别受同一字节上限约束。CSV 单个字段依照本次有界文件长度解析。转换后的请求连同域、用途、范围和批次字段再次按实际 UTF-8 字节数核对。数据库和迭代器至多多取一条检查超量。解析失败或超限时，本次不会提交前缀或自动分批。

只在有独立清单时提供 `--expected-count`。未提供时，即使全部成员通过结构检查，覆盖范围仍为 `unknown`。实收数与声明不符或存在不合格成员时，平台保存实收事实并返回 `partial`。`--submission-key` 只用于已约定可信送达编号的来源。重送原件须沿用相同编号、绑定版、应送数、成员及顺序，并具备原提交的回执查证权。省略编号的每次请求独立受理，遇到通信中断先核实实收情况。

标准输出为平台 JSON 回执，核对 `submission`、`received`、`validCount` 和 `coverage`。退出码 `0` 表示已收且覆盖为 `complete` 或 `unknown`，`3` 表示已收但存在差额，`1` 表示本地读取或平台请求失败，`2` 表示命令参数有误。接收回执不授予读取权，也不表示已采用或发布。

[接入回归测试](../tests/test_ingress.py) 包含标准输入、列映射、只读来源、重送与重读。
