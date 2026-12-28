# 检索、分析与主动探索对接

所有路径都以 `/api/v1` 为前缀。调用者沿用平台身份凭据。写请求使用 JSON，读请求把 `domain` 和 `purpose` 放进查询参数。`scope` 默认为 `["batch"]`。每次只提交当前域和用途下有权使用的输入，不能把本地数据、命中列表或计算结果塞进请求充当平台观察。

## 先固定可读范围

用 `GET /capabilities` [按目标发现](connections.md#按目标构造请求) `search`、`analyze`、`profile` 或 `explore`。复制该操作的单元素 `inputs` 数组，按对应的 `constraints` 选取方法和参数。直接读取时 `role` 为 `source` 或 `dataset`，`ordinal` 固定为 0，`revision` 可指定解释版本。`target.kind` 支持 `source_slice`、`dataset` 和 `content`。固定内容还需要其所属的 `dataset`。`reference` 和 `confirmation` 分别是单个输入对象，不再套数组。

若要测量已留存的计算结果或生成画像，先核对能力中的结果编号和可读字段。`POST /analyses` 和 `POST /profiles` 都接受以下输入。

```python
inputs = [
    {"role": "result", "ordinal": 0, "target": {"kind": "result", "ref": result_ref}}
]
```

结果保留自己的成员位置。读取会复核结果资格、上游实际依据、失效时间和关闭状态。结果可做测量、阈值判断和原材料重放，不接受额外 `filter`，不能充当独立确认窗口。过期、被关闭或失去原授权时，平台不会用重算值替代它。

测量[维护任务](operations.md#按端维护)的输出时，`resultRef` 指向并行留存的结果。若要测量当次采用的内容，先核对采用回执的 `selection` 与任务端的 `selectionRef`，再用回执的 `content` 和 `dataset` 构造固定内容输入。

字段路径是局部键数组。使用可描述、可投影且可向当前接收方披露的列。公开筛选 `filter` 只能复用已授权的完整条件。平台在读取时先应用成员范围和内部条件，发出响应前再次核对权限。`resolvedInputs` 给出已解析的输入和版本，重放时仍会核对当前资格。

| 操作 | 单独需要的域权限 |
| --- | --- |
| 登记向量空间 | `register_search_space` |
| 检索 | `search` |
| 测量、重新判断、查看发现 | `analyze` |
| 生成或复用画像、发起探索 | `explore` 和 `analyze` |
| 核查发现价值 | `analyze`，核查实发另须原交付查证权，核查外部材料另须 `review_feedback` 和相应材料读取资格 |
| 签发或修订发现 | `adopt_finding` 和 `analyze` |
| 撤销发现 | `adopt_finding` |

这些权限不授予数据读取权。受管输入还要满足各贡献方的处理和披露许可。遇到 `403` 或 `404` 应重新核对授权和用途。不要用其他身份、已缓存的正文或旧交付编号替代现有许可。

## 检索

`POST /queries` 必须带 `kind` 等于 `search`。以下代码使用已经从能力接口取得的 `inputs`，`post` 表示已有的带凭据 JSON 请求函数。

```python
context = {"domain": domain, "purpose": purpose}
request = {
    **context,
    "kind": "search",
    "inputs": inputs,
    "text": field_path,
    "query": phrase,
    "match": "substring",
    "chunks": {"size": 512, "overlap": 32},
    "limit": 10,
}
hits = post("/queries", request)
```

`terms` 和 `phrase` 使用 PostgreSQL 的 `simple` 全文配置，分别匹配全部词项与短语。词项解析不提供中文分词。中文连续片段可选 `substring`，区分大小写，按不重叠出现次数降序排列。

全文模式下查询和每段文本都应不超过 2046 个 UTF-8 字节。每段中同一词项最多出现 255 次，超过这个数量会丢失位置。遇到 `shorter_fragments_required` 时，缩短查询、将长段切小，或明确选用子串搜索。切分只在字段内进行，重叠量要小于段长，跨边界的匹配取决于重叠范围。

`result[].unit` 是 `build` 内的单元序号，`location.record` 是本次获准记录的零基序号。`start` 与 `end` 按 Unicode 码点表示左闭右开区间。`rank` 从 1 开始，跨页连续。相同分数按获准记录顺序和段偏移定序。`counts.candidates` 为全部候选数，`counts.returned` 为本页数量。`coverage` 表示输入覆盖程度，`exact` 只说明在本次可见集合上精确排名。

当 `truncated` 为真时，用 `nextAfter` 作为下次请求的 `after`，可调整 `limit`，其余查询条件保持不变。可将上一页的 `build` 放在 `expectedBuild`。每页都要重新核权和排名，只有已经确认发出的上一页可用于续查。最后一页没有 `nextAfter`。查询、输入范围、构建或排序变化会返回 `409 version_conflict`。失去资格时按当前权限拒绝，不能拿旧页拼接新结果。每次返回都有独立的交付编号。

- `media.kind` 为 `image` 时提供 `asset`、`left`、`top`、`right`、`bottom` 的字段路径。矩形以像素计。`audio` 和 `video` 提供 `asset`、`startMs`、`endMs`，以毫秒计。位置来自已解析的标注或转录。接口不识别图片文字、不转写音视频，也不下载媒体。
- 使用 `expectedBuild` 复核定位。模型、输入、可见集合、身份、用途、分段或空间变化时，旧定位返回 `409 version_conflict`。给出 `change` 的 `record`、`start`、`end` 和 `replacementLength` 可得到 `affectedUnits`。等长替换只影响相交单元，变长还影响其后定位。此操作不改写原数据。
- 更正媒体原件时，`media.asset` 须声明能区分原件版本的标识字段。`change.record` 选中本次获准构建中一条已定位记录，`change.kind` 须与媒体类型相同。图像传 `box` 为左、上、右、下四个像素坐标，按左闭右开矩形检查交集。音视频传 `start`、`end` 和 `replacementLength`，单位均为毫秒。时长变化会影响同一原件版后续片段。返回范围只涵盖本次构建中的可见单元，可能包括未命中关键词的相邻段。
- `POST /search-spaces` 传入上下文、`inputs` 和 `space`。空间声明包括 `key`、`model`、`version`、`contentEncoder`、`queryEncoder`、`preprocessing`、`compatibilityBasis`、`dimensions`、`metric`、`normalization`、`vectorPath` 与 `spacePath`。`dataType` 固定为 `float32`，归一化为 `none` 或 `unit`。源记录的向量是数值数组，同时要有与 `key` 相符的空间标记。编码规则变更必须登记新空间。
- 将登记响应的 `space` 编号和查询向量组成 `vector = {"space": space_ref, "values": components}`。仅传向量可省略 `text`，同时传 `text` 与 `query` 则做混合检索。`cosine` 和 `inner_product` 按相似度或内积降序，`l2` 按距离升序。余弦零查询拒绝，零内容向量不进入向量排名。混合结果对全部候选的词项、向量排名分别取 `1 / (60 + rank)` 再求和，缺席的一侧不加分。
- 向量由获准的提供方生成。数据库未启用 `vector` 扩展时，向量请求报 `vector_unavailable`，全文仍可用。每条向量对应一整条已登记输入。需要逐段向量时先把每段作为独立成员送达。向量请求不能再使用 `chunks`。

## 测量、复核与采纳

`POST /analyses` 传上下文、`inputs`、`method` 和 `measure`。可指定 `window` 的 `path`、`start`、`end`，按日期或带时区的时刻取左闭右开区间。数值测量要求模型声明量纲和单位。键可统计频次，不能当作度量。数值以十进制字符串返回。均值的 `meanFraction` 保留精确分子、分母，循环小数显示 34 位有效数字。

| `method` | 口径与附加参数 |
| --- | --- |
| `describe` | 数量、极值、均值及按 `(n−1)p` 线性插值的四分位数。仅显式可加的小数给出总和。 |
| `frequency` | 标量值的频次，缺键与空值数量单列。 |
| `trend` | `by` 指向日期或时刻。同一时刻合并，变化量为最后与最初观测均值之差。 |
| `anomaly` | 标出四分位距的 1.5 倍范围之外的候选。 |
| `contribution` | `by` 指向分组列，`comparison` 给出 `path`、`reference` 和 `current`。分解可加总量的变化，保留正负方向、未分配数量和核对残差。 |

筛查缺数时先看 `counts`、`coverage` 和 `limitations`。`counts.rows` 只统计本次获准、通过内部条件和公开筛选后实际读到的成员。它等于 `observed`、`missing`、`null`、`outsideWindow` 和 `unknownTime` 之和。先核时间窗口，再数窗口内的缺键和空值。均值的样本数看 `observed`，`meanFraction.denominator` 是约分后的数学分母。缺值不补零。趋势、异常和贡献都不能证明因果。

1. 在 `describe` 中传 `criterion` 固定主张。`statistic` 可选 `mean`、`median`、`minimum`、`maximum` 或可加的 `sum`，`direction` 为 `above` 或 `below`，`threshold` 使用十进制字符串，`minimumSupport` 指定最少有效观察数。响应包含 `questionRef`、`claimRef` 和 `assessmentRef`。
2. 需要独立复验时，在第一次请求中同时给出 `criterion.independentBy` 和 `confirmation`。前者须指向模型的单列键。确认材料须与筛查材料同一来源、同一模型和契约，覆盖完整，无成员限制和内部筛选。登记时不读取确认内容。确认窗口一经指定不能在原主张下替换。
3. `POST /claims/{claimRef}/assessments` 带上下文、`previous` 等于最新 `assessmentRef`，以及 `inputs` 等于 `[confirmation]`。省略 `inputs` 可重放已核材料。复验过的观察单位不会重复增加独立次数。发现已见材料时标为 `unproven`，此前见过的可比反例仍可触发复查。
4. `POST /findings` 带上下文、`basis`、可选的 `validUntil` 和 `claims`。每项包含 `claimRef`、`assessmentRef`、布尔值 `required`。至少一项必要主张。`GET /findings/{findingRef}/revisions/{revision}` 重核已采纳的判断及其原始依据。`pending` 仍缺证据，`active` 为当版支持，`historical` 仅供查阅。`review_required`、`expired` 和 `withdrawn` 会停止提供相应判断。
5. 新的支持证据不会自动改写发现。`POST /findings/{findingRef}/revisions` 明确传入整数 `previous` 和新的采纳组合。必要主张集合改变时另建发现。撤销提交 `decision` 为 `withdraw`、`previous`、`basis` 和上下文。

**怎样判断材料是否已见。** 直接查询、受管内容和加工历史按已记录的提交及实际依赖核对。对有单列键的直连来源，检索首次构建、画像、分析和探索还按同一来源、同一模型修订登记实际读取的投影。检索按获准读取的范围判断，包含当前页没有返回的候选，不为去重补读隐藏字段。

投影单列键时，已有键重叠即不能新增独立确认。未投影该键时，按原路径记录带量纲和单位的数值整列摘要，忽略行序但保留重复次数。整列重排仍能识别。仅有普通查询的历史、登记前的旧构建、拆分后的列或换来源重提，都不能依靠这项机制穷尽副本。独立性只覆盖已声明的单位与已知记录，不证明总体随机性或数据真实。

## 跟踪发现的使用和效果

调用 `GET /findings/{id}/revisions/{rev}/value`（`inspectFindingValue`）查看指定修订的 `adopted` 和 `status`。前者说明是否作出采纳决定，后者说明今天该修订的适用状态。已采纳仍可能待证、过期或被撤销。核查会重核证据输入的当前权限，不重发判断。

如需追踪一次实际使用，附上查看这份发现时返回的 `deliveryRef`。平台核对原收件方、用途、修订和实际提供的必要判断。其他修订、主张测量或只用一条判断进行计算的交付不能代替这次交付。每次重发单独查看。

| 字段 | `verified` 所需的依据 |
|---|---|
| `delivered` | 平台完成响应，提供全部必要判断 |
| `received` | 可核实的外部签收材料覆盖这次交付 |
| `used` | 可核实的外部使用材料覆盖这次交付 |
| `outcome` | 对应使用记录和观测范围的效果材料已核实 |

未指定交付、材料未齐或当前无法核实的项保持 `unknown`。外部凭据沿用[反馈核实流程](operations.md)，只在原交付内按实证覆盖判断。负面结果也可能有已核实的效果材料。平台不从这些标记推断收益方向或因果关系。

## 把已采纳判断用于计算

同时具备 `analyze`、`evaluate` 和原材料资格时，查询当前 `active` 发现。可用主张在 `claims[]` 中给出 `calculationInput.target` 和 `calculationInput.descriptor`。目标包含 `kind` 为 `finding`、发现编号 `ref`、整数版次 `revision` 和主张编号 `claimRef`。取用前按返回的字段描述构造计算。

```python
item = claim["calculationInput"]
slot = {"role": "assessment"}
projection = {
    "key": "read",
    "outputs": [
        {"key": field, "expr": [field]}
        for field in ("value", "numerator", "denominator")
    ],
}
request = {
    "definition": {
        "inputs": [slot],
        "nodes": [{"key": "project", "source": slot, "ports": [projection]}],
        "outputs": [{"key": "read", "source": {"node": "project", "port": "read"}}],
    },
    "inputs": [{"source": slot, "target": item["target"]}],
    "outputs": [{"key": "read"}],
}
answer = post("/evaluations", {**context, "evaluation": request})
```

每次绑定一条判断。数值 `value` 与 `threshold` 保留原量纲和单位。循环均值的 `value` 为显式空，使用精确整数 `numerator` 和 `denominator` 复原比值。`observed` 是这次判断采用的测量数，`independentWindows` 是已核独立确认窗口数。按 `statistic`、`direction`、`minimumSupport`、`verdict`、`evidenceRole`、`independence` 解释适用条件。

支持 `POST /evaluations` 或 `POST /queries` 的 `kind=calculation`。只接受当前域、单输入、单输出、即席定义、`snapshot` 和 `inline`。可以投影、做表达式和单源聚合。不能关联其他材料、调用具名规则、转存、采用或作为异步任务提交。可在请求外层附现有 `feedback` 契约。回传的 `versions` 仅含这次结果的交付编号。

交付结果里的 `evidence.nature` 为 `assessment`，`newObservation` 为假。使用和重领都要核对原观察和最低必要主张。缩小可见范围时不能用剩余记录代替原切面。失效结果、被替代发现、新反证或撤销均阻止继续使用。回传材料的已登记位置与字段若被用作再次核验，不能单凭新编号计作独立观察。

## 从变化生成待核问题

`POST /profiles`（`profileData`）使用目标能力 `profile` 的 `inputs`。省略 `reference` 时生成单份画像。比较时给出同一来源或数据集、同一模型修订的对照输入。为已保留的结果画像时只提供当前端，不重跑生产计算。未物化且行数尚未确定的虚拟输入返回 `materialized_slice_required`，可先在计算端取得固定结果。

1. 查[数据集变化](operations.md#变化维护预览与历史补算)时，选择同一分区的两次采用。将每端的 `adoptedAt` 作为 `knownAt`、`selection` 放进 `selections`，同时固定模型修订。这样可以重新核对历史差异，不会把新采用代入原问题。
2. 只在两端共同允许的 `constraints.paths` 中选择 `paths`。路径为键数组。对照两端的 `members`、`coverage`、`truncated` 和各列的 `present`、`missing`、`nulls`。三类计数分别表示非空、缺键和显式空值，合计为此次实际观察成员数。基数 `distinct` 按非空值计算。
3. `questions` 按覆盖、缺失比例、取值范围、分布和规模变化排序。`minimumSupport` 默认 2，分布和取值范围要求两端都达到最低非空数。`maxCandidates` 默认 3。限制返回数量或改变支持门槛无需重读已经生成的同口径画像。
4. 选定一个问题再请求 `explore`，将 `current.input` 放进单元素 `inputs`，`reference.input` 作为 `reference`，用 `paths: [question.path]` 指定字段。需要独立验证时，另行提供满足探索契约、此前未参与画像或筛选的 `confirmation`。平台不会把问题本身、画像或既有结论计为独立证据。

标识和没有计量语义的数字只统计存在情况及基数。对带单位和量纲的度量，`mean` 供显示，`meanFraction` 保存精确分子分母。时间按同一时基比较，枚举和布尔值按类别比较。文本和可支持的数组只在明确选取时统计长度，分别按字符数和元素数计，画像不返回原文。不同权限范围或观察总体出现的变化需要核实可比性。

每个画像保留 `profileRef` 和原始计量的 `workRef`。复用要求授权上下文、实际输入范围、投影和方法版本一致，仍要检查当前权利与来源限制。重新发放会产生新的 `deliveryRef`。本次 `cost` 和 `workRefs` 只统计新增工作。若只完成一端就遇到额度不足，`deferred` 不交付片面比较，已计量的画像可在补足额度后复用。

## 主动探索与预算

`POST /explorations` 按次执行。启动前由具有 `manage_budget` 的主体通过 `POST /budgets` 分别配置 `kind` 为 `exploration` 的 `observations` 和 `evaluations` 额度。两项都要覆盖本次主体、域和用途，预留时各自仍有效。正数上限 `ceiling` 用十进制字符串，`startsAt`、`endsAt` 带时区，`maxConcurrency` 为正整数，`basis` 说明依据。可用 `subject` 限定预算主体。

- 传上下文、`inputs`，可选 `paths`、`reference`、`confirmation`、`minimumSupport` 和 `maxCandidates`。默认每个切面、每个字段至少两条有效观察，最多三个候选。任一侧不足时只报告该字段的覆盖缺口。按已有授权和模型语义筛查数值中心偏移、分类构成、相互抵消的分组变化和时间覆盖。分组或度量缺失时不推断组间抵消。只有显式选择的文本或数组才考察长度。
- 先提交最坏情况下的读取量预留，真正取数前重新核对资格、切面、主张版本和上限。虚拟版未展开前若没有已证数量，按当前允许的记录上限预留。`cost.observations` 是各实际投影返回的记录总数，`cost.evaluations` 是去重后的投影次数。`workRef` 对应计量工作。
- 交付过大等失败不会抹去已经完成的读取。取数中断导致费用未明时，保留原预算占用，再提相同问题和切面会收到 `stopped`、`work_pending`。先确认原请求是否仍在执行，执行期间人工核销返回 `409 work_in_progress`。
- 持有 `manage_budget` 的原委托可带相同的域、用途和范围，用失败响应的 `requestRef` 请求 `GET /usage?requestRef=…`，或按工作号请求 `GET /usage/{workRef}`。每个单位的 `actual` 为空表示待核。经查证后向 `POST /usage/{workRef}/settlements` 提交已核实的 `actual` 金额字典和 `basis` 依据。未知单位不填，不能用零代替。全部核清后才能重试中断的同一切面，新尝试独立计量。
- `deferred` 表示额度缺失、额度不足或在线负载过高。满足 `reopen` 后可重提。已检查的同一切面返回 `stopped` 和 `no_new_evidence`，不再取数。换编号的等价材料可能需要先读取才能识别，已发生的筛查计费。
- 稳健方向可用预留确认窗口核验，结果见 `validation`。给出 `claimRef` 和新的 `inputs` 可复核同一主张，不同时改口径。遇到反证会停止供应受影响的必要判断。探索只产生候选和核验依据，不自动签发发现，不依赖后台定时器、外部模型或网络。

### 可选的本地建议

部署方已有本地建议时，可在应用启动前设置 `app.state.exploration_adviser`。默认不设置。回调应为同步的本地查询，不在此启动外部推理或产生额外计费。阈值由部署方指定，取值大于 0 且不大于 1。

```python
from suliu.analysis.exploration import Adviser

app.state.exploration_adviser = Adviser(local_lookup, minimum_confidence=threshold)
```

探索获准并成功预留后，`local_lookup` 只收到按纳入顺序排列的类型元组，可能包含 `measure`、`category`、`time`、`length`。不传字段名、实际数值、原文、身份或输入引用。可返回仅含 `index`、`confidence`、`alternative` 的字典。`index` 从 0 起，`alternative` 只接受 `selection_change`、`population_mix`、`time_alignment`、`partial_coverage`。

仅达到阈值且对应的候选确实入选、有效观察数足够时，结果才附 `suggestion.status=unverified`。有额外字段、索引越界、分数不合格或提供方报告不可用时均忽略建议。取数前仍会重核资格与切面。建议无法改变查询、排序、数值、确认、费用或签发。

## 交接与反查

能对外提供结果的响应含 `deliveryRef`，与响应头 `X-Delivery-Ref` 一致。用有权身份请求 `GET /deliveries/{deliveryRef}` 核实实际发送。`L0` 只证明平台已完成发送。未读取内容的停止或延期回执没有交付编号。

有 `trace` 权限时可用 `POST /lineage-queries`。传入 `start.target` 的 `kind` 为 `delivery`、`ref` 为交付编号，`direction` 取 `backward`，`granularity` 取 `member`。跨域查询须在涉及的各域取得追溯权。持有结果读取许可本身不授予原输入的追溯权。

| 查证目标 | 可以核对的记录 |
| --- | --- |
| 哪个输出用过哪些输入 | `processingInputs` 按角色、序号列出实读依据、授权位置、实读位置和关联输出。`processedOutputs` 给出输出的披露决定、授权数量和覆盖情况。受管来源另看 `contributions`，公开供应另看 `supplyInputs`。 |
| 这一条命中来自哪里 | 按交付编号查成员明细时，`query.retrieval` 可查切分、空间、编码器配对、排名、数量和上页依据。`searchHits` 按名次给出单元、获准记录号和码点区间。`origins` 可含原提交、成员位置、字段路径，或计算内容及其生产编号。保存了原件时还可查表示、卷与卷内成员位置。 |
| 虚拟版当时读了什么 | 查看 `processingInputs[].evaluation` 的输出、计算修订及展开的输入。后续切换不改变历史选择。尚未求值的虚拟版没有实际生产记录。 |
| 留存结果或已采用内容由谁生产 | 目标选 `result` 或 `content`，方向选 `backward`，粒度选 `production`。按 `inputs[].producer` 连接上游。存在 `adoptedResult` 时，`selection` 表示目标采用了原结果。两次采用可以共用一次计算。 |
| 从来源查后续影响 | 方向选 `forward`，按 `submission`、`source`、`dataset`、`content`、`result`、`calculation` 或 `computation` 查。用 `production` 查保存或采用，用 `member` 查交付。字段范围放在 `start.scope.path`，具体提交、确定内容或结果可另给 `position`。`inherited` 表示经上游证据到达，不能据此认定每一行都进入了最终正文。 |
| 哪些组合依赖指定依据 | 从 `mapping` 查，选择 `relation` 看准入，`supply` 看交付，`production` 看生产。可附 `grant`、`identityDecision` 限定原决定。也可直接用 `combination_grant` 或 `identity_decision` 查交付与生产，覆盖没有映射的跨输入条件。`combinationUses` 只列使用方式和引用。来源对象匹配与现实实体决定分别表示。 |

按 `nextAfter` 原样续查并保留同一目标、范围和粒度。历史查证不读取正文，不重算原输入。查询身份判定内容还需走现有身份查证入口。

按内容查某位置和某字段时，两项必须命中同一个实际组成段。经过已保存的生产后，`inherited: true` 表示由上游依赖定位到这里。后续 `dependencyPaths` 或 `dependencies` 和 `memberUse` 都按该次输入的局部字段与位置解释。即使两版字段恰好同名，也不要把原来的字段名或位置套在下一版上。

追查分卷文件时，平台先核对每个端。单输入逐行计算可由原生产或虚拟求值依据还原坐标，再用当次交接的输出范围定位卷。只领了部分候选卷且无法确认所查成员在哪一卷时，`missing` 包含 `member_correspondence`，这一部分按传输待核处理。其他端已证的实发仍计入外部责任。待核范围不能整体核销为已删除。已发的输出坐标 `providedPositions` 和卷级证据 `file.confirmed` 都不能单独证明原成员与输出逐条对应。

对保留成员级计算依据的交付，查看 `processingInputs[].outputs[].memberUse`。原生产和虚拟求值在各自的 `inputs[].memberUse` 中使用相同口径。位置与该输入的 `readPositions` 一致，包含当时实读切面的逻辑编号。它们是按输出端汇总的位置集合，重复匹配不会重复计数。各类用途可重叠。关联回原提交时，用同次输入段的逻辑位置对应 `origins` 或 `contributions` 的来源位置。

| 字段 | 对应位置 |
| --- | --- |
| `members` | 进入该输出的成员来源。聚合时指成员总体，其中部分值可能未参与某项度量。 |
| `values`、`controls` | 分别表示为所供列取值、参与条件或决定成员资格的来源。排序、匹配、去重与数组展开都可能决定成员资格。加权统计中，实取但为空的权重只记资格判断。主值为空而跳过权重时，两类均不记该权重。查单个字段时，按当次别名和中间列映射核对。 |
| `excludedControls` | 本次筛选确实执行过、导致记录未入选的条件来源。未执行的短路分支不计。数组展开后，同一父记录的不同子项可以分别入选和被排除。 |
| `supporting` | 为标量或窗口提供辅助观察的记录，如窗口中用于计算下一项的记录。 |
| `prerequisites` | 该输出必须同时满足的其他计算端所用记录。 |
| `otherCandidates` | 实读后没有为入选成员或前置条件提供上述贡献的候选。可能同时出现在 `excludedControls` 中。筛选条件或排序值变更可能使其进入结果，不能据此从禁令或影响范围删除。 |

同一计算端可多次交付。每次查交付时按当次实际提供的列和成员范围解释。只取某项度量或窗口函数时，其他度量的取值、其他函数的邻行不会自动算作本次贡献。历史依据未细分到列时，保留原有的行级范围。按引用复用时，本次只保留使用的结果位置。查原始字段贡献需继续沿 `producer` 查原生产。无成员级依据时省略 `memberUse`，不据此判定无影响。

有 `withdraw` 权限时可向 `POST /withdrawals` 提交现有停用指令，目标可为 `result`、`calculation` 或 `computation`。许可和身份决定这两个查询起点不接受停用指令。映射的撤回清单默认显示组合准入，显式请求 `GET /withdrawals/{id}?view=deliveries` 查看交付和未决外部处置。仍需提供域和用途。各交付独立核销。

## 模型变更前核查

通过修订比较的 `impact` 按写方或读方方向查证。`calculation` 记录已声明的依赖和受影响输出，`virtual` 列出规则选择及其是否动态，`production` 按真实保存或采用列出依据，`delivery` 标明是否发出。退役清单的 `calculations` 和 `virtualSelections` 列出现行固定依赖。`stop_calculation` 和 `replace_virtual` 提示需处理的目标。`productions` 与 `retainedAdoptions` 分别计数新计算与采用既有结果，历史记录不因退役而改写。

尚未取数的虚拟规则也可能引用保留结果、已采用计算版或另一条虚拟规则。用 `via` 查它实际选用的角色与上游目标。投影改名后仍按原生产字段判断兼容性。仅经历史生产间接关联的规则不会额外增加固定绑定的退役阻断数。
