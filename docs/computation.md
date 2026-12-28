# 计算与结果契约

**先确定要取的输出端，再绑定输入和决定交付方式。** 计算定义描述可重复使用的规则。一次求值固定输入、参数、用途和实际运行范围。计算出的值可以直接交付、限时留存，或成为某个数据集的新内容版本。这三种决定可以出现在同一次请求的不同端。

## 从公开描述构造一次请求

以下业务路径相对部署挂载点下的 `/api/v1`。带上当前凭据。先读挂载点下的 `/openapi.json`，用 `operationId` 找到请求方法和地址。路径上有多个参数时分别替换并编码。能力发现给出当前授权范围，完整参数结构、互斥条件和枚举以该服务的公开契约为准。

1. 用 `GET /capabilities` 了解开放的动作、交换方式和限额。已知引用可直接查描述，无需可列目录。来源提交传 `target`。受管对象同时给出目标种类及相应定位。产物传 `resultRef`。
2. 读目标的 `descriptor` 和 `calculationInput`。投影、运算、脱敏、筛选和计数各用自己的范围。只能显示字段说明时，不据此提交取值请求。普通查询的投影列表不代表允许对同一列执行任意转换。仅统计行数时可直接对输入计数。显式投影原值到临时端仍核投影和披露许可，不能靠后续只返回总数取得原值处理权。
3. [按目标发现操作](connections.md#按目标构造请求)时，`evaluate` 对应本次提交的 `definition`，`call` 对应获准的 `revision`。两者的 `inputs` 均按 `evaluation.inputs` 组织。已有计算修订时，用 `GET /calculations/{rev}/outputs` 获取可调用的端、形态、局部字段、原料路径和参数。将每个输入的 `source.role` 与 `source.ordinal` 对齐定义。只有获准阅读完整规则时才使用 `GET /calculations/{rev}`。
4. 执行 `POST /evaluations`。以下请求使用一个允许文本转换的来源。域、用途、字段路径和来源引用需替换成发现结果与实际委托。端名和局部输出名由定义者指定。

```json
{
  "domain": "A",
  "purpose": "use",
  "evaluation": {
    "definition": {
      "inputs": [{"role": "src"}],
      "nodes": [{
        "key": "project",
        "source": {"role": "src"},
        "ports": [{
          "key": "clean",
          "outputs": [{"key": "value", "expr": {"op": "trim", "args": [["v"]]}}]
        }]
      }],
      "outputs": [{"key": "out", "source": {"node": "project", "port": "clean"}}]
    },
    "inputs": [{
      "source": {"role": "src"},
      "target": {"kind": "source_slice", "ref": "00000000-0000-4000-8000-000000000001"}
    }],
    "outputs": [{"key": "out"}]
  }
}
```

按 `outputs[].key` 定位本次结果。先读取该端的 `shape`、`descriptor`、`changes`、`coverage` 和 `truncated`，再解码 `rows`。整数与定点数按十进制字符串传输。保留大整数、标度和时区，嵌套对象逐层按实际键解释，数组保留顺序。缺键、显式空、空字符串与空集合含义不同。无序集合应按重数核对，不能去重后比较。原始输入角色和获准说明的字段可从 `resolvedInputs` 查证。

[纯 HTTP 客户端](../tests/public_client.py)只依赖服务公开的定义与响应。[端到端测试](../tests/test_public_journey.py)展示从绑定、领取、采用到正式供应和历史查证的全过程。客户端的 `exchange` 接受完整请求，适用于独立记录请求和原始响应。`call` 只适用于域和用途位于外层的请求。记录里不写入凭据，但仍含本次获准读取的数据，应由接收方按原范围保存。

## 可复用规则与一次调用

| 决定 | 契约 |
|---|---|
| 保存规则 | `POST /computations` 传 `namespace`、`shortKey` 和 `definition`，保存回执中的稳定定义号与确定修订号 |
| 改规则 | `POST /computations/{id}/revisions` 带 `expectedRevision` 和新定义。前版已变化时先核对差异，不覆盖他人决定 |
| 调用 | `evaluation` 内用 `revision` 替代整段 `definition`。两者只取其一。换实参、来源或目的地无需另存定义 |
| 停止新用 | `POST /computations/{id}/stops` 指明 `expectedRevision` 与 `basis`。旧修订和历史交付保留原解释，后续使用按当前资格核对 |

输入用 `role` 和 `ordinal` 区分。同一个来源可以承担不同角色。字段路径是键段数组，带点的单个键仍是一个键。需要显式适配时，`requirements` 声明形态、粒度、键和类型要求，绑定时用 `aliases` 将要求路径 `path` 映射到实际路径 `actual`。同名字段不证明同义。参数的类型与可空性在定义声明，值随调用提供。省略参数、显式空、常量和上游算出的标量分别留据。

| 输入种类 | 应固定的依据 |
|---|---|
| `source_slice` | 提交回执的引用。通过原模型和契约解释 |
| `dataset` | 数据集引用，可附分区、选择、有效时点和获知时点。当前重述与当时所知分开表达 |
| `content` | 版本引用 `ref` 和所属 `dataset`。沿原来源、质量与当前限制重新判定 |
| `result` | 保留产物的 `ref`。复核原生产、期限、当前持有及读取范围 |
| 局部端 | 节点内用 `node` 和 `port` 连接下一步，保持原依赖。一次求值结束后不能单凭局部名称再次取得正文 |

`consistency` 默认 `snapshot`。还可要求 `latest`、带 `since`、`until` 和 `knownAt` 的共同区间 `common`，或明确两项秒数约束 `maxAgeSeconds` 和 `maxSkewSeconds` 的 `bounded`。不能证明约束时停止本次求值。实际交付的历史以该次证据为准。

## 固定上游、局部标量与跨域关联

单独取一个端时，其他端已声明的外部参数和输入可省略，也可随整份请求提交。未用的来源不会因此被读取。内部角色即使未被选中也不能作为外部输入。

| 要连接的对象 | 在 `definition` 中怎样写 |
|---|---|
| 固定上游的集合或记录端 | `includes[].slot` 在本级 `inputs` 声明。每条 `includes[].inputs[]` 连线的 `slot` 是上游所需角色，`source` 只能是本级外部输入（`InputRef`），不能填局部端或另一条引入的输入。调用时只绑定外部输入 |
| 固定上游的参数 | `includes[].parameters` 按上游参数名映射到本级同规格参数名。按所选端的描述接齐角色和参数，不能回填局部计算值 |
| 同次求值的临时端 | 用 `{"node":"size","port":"total"}` 这类 `PortRef` 连接。集合或记录可作成员来源。标量放入表达式或筛选条件，不能通过 `includes` 引入。无分组、单度量的聚合设 `scalar: true` 才返回标量，默认返回记录 |

下例用 `POST /evaluations` 判断是否存在匹配对。上游端 `rows` 接收 `src`，原样投影 `k`。本级把 `a` 接到 `src`，用 `base` 接收结果。关联后只将临时计数 `size.total` 与零比较，交付 `found` 端的布尔字段 `any`。

替换引用、用途和时点时，核对两端覆盖完整，粒度均为 `item`，身份为 `occurrence`，`k` 和 `x` 是同量纲的定点数。已签发的正向映射从 A 的 `a` 到 B 的 `b`，字段对应为 `{"source":["k"],"target":["x"],"relation":"conversion","conversion":{"rule":"scale","rounding":"exact"}}`。

```json
{
  "domain": "A", "purpose": "use",
  "evaluation": {
    "definition": {
      "inputs": [{"role":"a"}, {"role":"b"}, {"role":"base"}],
      "includes": [{
        "slot":{"role":"base"}, "revision":"00000000-0000-4000-8000-000000000031", "output":"rows",
        "inputs":[{"slot":{"role":"src"}, "source":{"role":"a"}}]
      }],
      "nodes": [
        {"key":"match", "port":"pairs", "left":{"role":"base"}, "right":{"role":"b"},
         "how":"inner", "mapping":"00000000-0000-4000-8000-000000000041",
         "on":[{"left":["k"], "right":["x"]}],
         "outputs":[{"key":"raw", "side":"left", "path":["k"]}]},
        {"key":"size", "port":"total", "source":{"node":"match","port":"pairs"},
         "scalar":true, "measures":[{"key":"n","op":"count","basis":"pair"}]},
        {"key":"check", "ports":[{"key":"any", "expr":{
          "op":"gt", "args":[{"node":"size","port":"total"}, {"literal":0}]
        }}]}
      ],
      "outputs": [{"key":"found","source":{"node":"check","port":"any"}}]
    },
    "inputs": [
      {"source":{"role":"a"}, "domain":"A", "target":{"kind":"source_slice","ref":"00000000-0000-4000-8000-000000000011"}},
      {"source":{"role":"b"}, "domain":"B", "target":{"kind":"source_slice","ref":"00000000-0000-4000-8000-000000000012"}}
    ],
    "combinations": [{
      "validAt":"2026-06-01T00:00:00Z",
      "combination":{
        "operation":"join", "how":"inner", "targetGrain":"item", "scopeKey":"shared",
        "mapping":"00000000-0000-4000-8000-000000000041",
        "conversions":[{"rule":"scale","operation":"0.01"}],
        "inputs":[
          {"domain":"A","role":"a","ordinal":0,"revision":"00000000-0000-4000-8000-000000000021",
           "target":{"kind":"source_slice","ref":"00000000-0000-4000-8000-000000000011"},
           "keys":[["k"]],"projection":[["k"]]},
          {"domain":"B","role":"b","ordinal":0,"revision":"00000000-0000-4000-8000-000000000022",
           "target":{"kind":"source_slice","ref":"00000000-0000-4000-8000-000000000012"},
           "keys":[["x"]]}
        ]
      }
    }],
    "outputs": [{"key":"found"}]
  }
}
```

**两端授权共用同一份有向约定。** `evaluation.combinations[]` 传 `combination` 和 `validAt`。`grant.permissions.combinations[]` 传同一 `combination`、接收端和有效期。登记方分别在两域将 [`grant.target`](contracts.md#授权与受控读取) 指向本端已签发的模型或契约修订（`kind="revision"`）。以下 Python 从上例请求体 `body` 组装 `grant.permissions`。

```python
term = body["evaluation"]["combinations"][0]["combination"]
permissions = {
    "actions": ["combine"],
    "combinations": [
        {
            "combination": term,
            "recipient": "reader",
            "validFrom": "2026-01-01T00:00:00Z",
            "validUntil": "2027-01-01T00:00:00Z",
        }
    ],
}
```

* **权限与时间。** 另核即席求值权、上游端调用权和两端数据权限。本例两端都需读键和计数，左端还需投影和披露 `k`。`recipient` 须匹配凭据核定的接收端。许可本身当前有效，`validAt` 落在两端组合范围和映射的有效期内，含起点、不含终点。登记具名计算时，登记人还须持有已签映射修订的 `use_mapping`。执行域在两端之外时，调用人另需该域内映射修订的 `compare`。
* **端点。** 按左右顺序填外部角色、序号、域、目标和修订。组合端点的 `ordinal` 必填。`keys` 和 `projection` 用原始路径，合起来覆盖本端实际依赖。`targetGrain` 取右端输入粒度。数据集目标须固定 `selections`，已给的 `validAt` 须一致。产物引用不能直接作组合端点。
* **方向与精度。** `conversions[].rule` 对应映射在本方向要求的规则。`operation` 只变换左键再与右键比较，`raw` 仍是原值。文本可在 `exact` 下用 `strip` 去首尾空白或 `casefold` 折叠大小写。时间用 `utc` 须已约定 UTC 基准，目标精度不足时拒绝截断。数值用字符串写非零十进制倍率，`exact` 在右端标度下无法精确表示时拒绝，`half_even` 舍入到最近值，中点取偶。反向使用同一映射须有 `direction="both"`、`inverseRule` 和反向授权。普通 `operand` / `to` 转型不能替数值换单位。
* **操作。** 每次关联都需一条匹配的 `join` 约定，`how`、`mapping` 和 `identity` 与节点一致。跨域标量作条件或取值分别用 `condition`、`value`，按提供方、使用方排列，不带匹配键或映射。`equality` 不能用于求值。
* **身份。** 按来源对象或现实实体匹配时，在节点和约定同时设 `identity: true`，约定指定 `scopeKey`。`source_object` 需有效的成员依据。`entity` 另需直接判断，两端的提交许可都要有 `verify_identity`，在 `identityScopes[]` 中填对端提交号 `peer` 和同一 `scopeKey`。同键不证明同一实体。

## 计算怎样改变含义

* **投影与清洗。** 纯改名保留可证明的类型和单位。裁去完整键的一部分后不能再按原键更新。展开、筛选和去重都会改变成员对应。数组位置只定位当前输入，重新排列后不把相同下标当成跨版身份。`fill_missing` 和 `fill_null` 分别处理缺席和显式空。类型转换以 `onError` 明确失败、缺席、空值或指定替代。清洗不会覆盖原件，输出仍应按目标规则核质。
* **受控脱敏。** 只选取 `masks` 内已批准的路径、方法和精度。`redact` 仅将文本整值替换为 `***`，不填 `scale`，不支持保留部分原文。`round` 仅用于定点数，`scale` 必填且小于原标度，舍入到最近值，中点取偶。两种操作都保留缺席和显式空。允许领取遮盖值不自动开放原值、转换、筛选或更细精度。多来源逐一核权，受托处理与最终接收方的披露权分别核实。
* **关联与跨域。** 来源成员、现实实体与匹配对有不同粒度。核对两端关系基数，区分内关联、左关联、半关联和反关联各自保留的重复贡献、未匹配及空补依据。
* **聚合和窗口。** 先确定分组及贡献口径。不可加的量不直接求和，重复匹配需要能证明贡献次数或分配方式。跨组均值由同源可合并的总和 `path` 与有效计数 `denominator` 还原。单独的均值不足以合并。区分样本数、有效分母、缺席和未测。按 `rows` 或 `range` 指定窗口，分别考虑同分、缺席、空值和输出顺序。
* **选择与共享。** 校验整个定义的引用，执行只展开被选输出需要的分支。公共步骤可共享实际读取和计算，仍按端核对所需权限、贡献及披露。隐藏条件、排序键、窗口边界、标量输入和未匹配判定都可能影响结果。依赖判定不能只看最终列名。

## 领取、采用与复用

| `outputs[]` 的选择 | 调用后的行为 |
|---|---|
| `inline`（默认） | 直接交付。可指定 `fields` 和 `limit`。只请求行内结果时也可用 `POST /queries` 并加 `kind="calculation"` |
| `reference` | 新留存时给出带时区的 `expiresAt`。取得 `resultRef`，无正文。可用 `GET /results/{ref}` 查状态，以 `POST /deliveries` 传 `kind="result"` 和 `resultRef` 领取 |
| `adopt` | 在 `adopt` 内给出 `dataset`、`requirement` 和 `previous`，分区使用 `scopeKey`。首次选择明确传 `null`，其后带上次选择号。回执给出内容和新选择。正式发布另作决定 |

只给引用或只采用时不登记实发。行内 `members` 只计交给该接收方的行，完整计数及额外统计另核资格。留存不会给原主体追加统计能力。其他接收方须有产物自身的授权。多端默认共同完成，`independent=true` 时需同时核对 `outputs` 和 `failures`。通用请求、权限或共同输入不成立仍可能整单拒绝。互斥披露约束跨次有效。

* **响应中断。** 有采用意图时按原目标和要求号访问 `GET /datasets/{id}/adoptions`，结合原前版、端、修订或产物号定位。已有交付号用 `GET /deliveries/{id}` 查实发。查证不重算、不重发。多卷续领见[文件交换](contracts.md#文件交换)。
* **指定复用。** `outputs[].reuse` 指定已有的完整产物。需能证明输入、逻辑、精度、形态、有效范围和授权依据适用。返回原引用不延长寿命。指定失败后要重新求值时明确移除 `reuse`。若目的在于筛选、投影或继续汇总，直接把产物绑定为新的 `result` 输入，保留本次新增计算与原生产的分界。
* **退出。** `POST /results/{ref}/closures` 带上处置依据。停止领取与释放实际副本分别核对，仍被数据集或交接引用的片段不能直接删除。虚拟规则按实际求值记录固定输入、质量与交接依据。重算不能取代历史证据。

执行受部署设置的输入、步骤、工作量、内存计量、时间和响应大小约束。简单单切面查询可由 PostgreSQL 计算，组合与临时端在受限执行器内求值。超出同步范围时参阅[任务、续接与预算](operations.md)。检索、分析、发现采纳及对后续计算的影响见[检索与分析](intelligence.md)。
