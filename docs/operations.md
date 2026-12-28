# 任务、反馈与连续交换接入

下文路径均以 `/api/v1` 为前缀。正文或查询参数都带原调用的 `domain`、`purpose` 和 `scope`，本组接口使用 `["batch"]`。组织、责任主体、执行者、委托和接收端取自认证上下文。续接、查证和领取均按当时的权限判断，持有编号本身不授予读取资格。

## 提交、续接与领取

`POST /tasks` 接收一个计算请求。下例使用无来源标量，替换域、用途和有效期后即可用于检查受理链路。实际输入、参数和输出端沿用计算接口的 `Evaluation`。

```json
{
  "domain": "A",
  "purpose": "use",
  "scope": ["batch"],
  "workKey": "first-run",
  "action": "evaluate",
  "expiresAt": "2030-01-01T00:00:00Z",
  "evaluation": {
    "definition": {
      "nodes": [{"key": "constant", "ports": [{"key": "value", "expr": {"literal": 7}}]}],
      "outputs": [{"key": "value", "source": {"node": "constant", "port": "value"}}]
    },
    "outputs": [{"key": "value"}]
  }
}
```

首次受理返回 202、`Location`、`taskRef` 和本次 `runRef`。受理只代表已固定请求。可给出早于或等于结果有效期的 `deadline`。单端不接受已有结果复用、局部字段或截断要求，领取时再选择所需范围。单端自带的有效期须与外层一致。

默认遇到端内失败即停止。若各端允许独立完成，设置 `evaluation.independent=true`。某端输入失效或采用冲突时，保存其失败尝试，继续检查其余端。任一端未成功，整次运行不能标为完成。撤去工作资格、超时和程序错误仍会停止本次运行。

| 情形 | 操作 |
| --- | --- |
| 未收到受理应答 | 原委托用 `GET /tasks?action=evaluate&workKey=first-run` 附原域、用途和范围查找。同一键和动作原样重交返回 200，改动意图返回 409。未设置键时每次都是新委托 |
| 查看进度 | `GET /tasks/{taskRef}` 看最近运行，`GET /runs/{runRef}` 看指定运行。`remaining` 列出尚未成功产出的端，包含本次运行已失败且不会自动重试的端。结合尝试、费用和已确认结果查证。轮询不会产生交付 |
| 按端定位 | 在上述任一查证路径加 `?port=端名` 和原查询上下文。`status` 仍指整次运行，`remaining` 和 `outputs` 只指该端，省略尝试和费用明细。多端详情超过响应上限时可直接按委托端名查证 |
| 领取 | 对 `outputs` 中 `available=true` 的引用，向 `POST /deliveries` 提交 `kind="result"` 和 `resultRef`。另行检查当前可用性，交付后取得 `deliveryRef` |
| 进程中断或调额后续接 | 用 `POST /tasks/{taskRef}/attempts` 提交原 `runRef`，接续已排队、运行中或延期的运行。跳过已完成端。只认领、未开始的端沿用该次认领。已交给计量执行但没有完成凭据的端另行预留 |
| 停止 | 用 `POST /tasks/{taskRef}/cancellations` 提交 `runRef` 和 `basis`。收到 `requestedAt` 后再看 `stopped` 或运行状态。已经开始的端可能完成，已确认结果保留各自原有效期 |
| 独立复算 | 上次结束后向 `POST /tasks/{taskRef}/runs` 提交 `expectedRun` 与 `expiresAt`。普通复算沿用固定请求，带采用目标的普通计算需重新委托，避免重放旧的前版条件 |

普通任务需要域动作 `register_work`，查证要 `inspect_work`，停止要 `cancel_work`。还需相应的计算、留存、输入和目标权限。HTTP 受理提交后在本进程安排执行。重启后可通过续接接口或由工作进程调用 `Operations(db).perform(task_ref, run_ref)`，仅传两个服务端标识。当前不包含常驻调度、定时触发或独立消息代理。

已完成的运行保留当时的尝试和费用。端的 `available=false` 时不返回领取或采用引用。`unavailableReason` 中，`expired` 表示结果已到期，`closed` 表示已关闭，`unavailable` 表示当前不能确认领取资格或载体可用性。需要新结果时按当前权限独立复算。

### 重启后核对

先按[运行与接入](setup.md#运行与接入)核对迁移和身份接入，确认已有禁令已经恢复。只需查证与续作时，应用可仅接入 `authenticate`，授权管理入口可独立部署。用原委托查运行和账目，检查已完成端对应的结果、未结束尝试和预留，再按原运行号续作。重复提交相同委托键只返回已有任务，不能据此判断工作已恢复执行。

恢复订阅时，按原代次和分区分别核对读取、签收和使用位置。未核材料仍按原编号查证。若来源或授权已撤回，先验证无法继续领取，不能用旧位置推断仍可发送。

### 按端维护

`action="maintain"` 要求每个端的 `mode="adopt"`，并在 `adopt` 给出独立的 `dataset`、可选 `scopeKey`、明确的 `previous`、当前质量要求号 `requirement` 和适用的批准依据。首次无前版时 `previous` 明确传 `null`。同一任务后续的 `runs` 还要提交完整新 `evaluation`，保持端名与目标分区一致，前版填当时的采用选择 `selectionRef`。

每端检查依赖的输入切面和字段、计算定义、参数、当前前版及原结果资格。可证一致时列为 `reused` 并保留原结果的到期时刻。无法证明等价时重建整个受影响端。保留结果、采用、依赖依据及进度在同一事务内确认。上游已变或目标冲突时可重新核对现状后开启下一次运行。维护粒度是输出端及其目标分区，不承诺任意行级差分更新。

维护端的 `resultRef` 指向与采用并行留存的结果，供独立领取。查采用内容时，由仍有 `adopt` 权限的原采用方按原域和用途请求 `GET /datasets/{id}/adoptions`。

1. 路径用目标数据集编号，查询参数带原采用请求的 `requirement`、前版 `previous`（首次省略）、分区 `scopeKey`（未分区时省略）和 `output`（该端的 `port`）。省略 `resultRef`。
2. 核对回执的 `selection` 与该端的 `selectionRef` 一致，再取 `content` 作为当次采用的内容版本。`reused=true` 时沿用原选择，查证要用产生该选择时的前版。

正式供应须另行签发。通过 `prepareRelease` 准备候选，再用 `selectRelease` 选择供应版本。维护任务完成不会切换正式供应。

| 输入 | 受理后的行为 |
| --- | --- |
| 当前数据集 | 普通复算固定受理时的选择。持续维护在采用前复核上游当前选择。排队期间上游已变，返回 `input_boundary_changed`，由调用方按新切面重新委托 |
| 虚拟输入 | 受理时沿规则固定内层实际输入，不读取正文。持续维护同时核对内层动态选择，单独比较规则号不足以判断可否复用 |
| 确定内容、显式 `knownAt` 或 `kind="result"` | 仅沿原输入取值。上游推出新版本时不自动换版。关闭或撤销必要的输入资格后，依赖该输入的结果不能继续领取 |

对照全量求值时，使用同一输入切面、计算定义和参数，将要核对的端改为行内输出后提交 `POST /evaluations`。应一起核对覆盖性、重复成员和完整结果。删除最后一个成员后，已证的完整空集仍有输出定位。

### 变化、维护预览与历史补算

先从[来源进度](ingress.md#按分区接收和恢复)核对哪些区间已收到。再用下列操作查证哪些内容已被采用，哪些计算实际需要更新。来源进度、数据集采用、任务进度和正式供应各有独立依据。

1. 请求 `GET /datasets/{id}/changes`（`inspectDatasetChanges`）。带上分区 `scopeKey` 或具体选择 `selection`，默认对照该选择的直接前版。可用 `previous` 指定同一分区更早的选择。需要域的 `trace` 和目标的 `verify_quality`。有 `inspect_work` 时，`impact` 和 `refreshed` 分别列出仍跟随旧选择和已经跟随新选择的本方维护端。结果带 `truncated` 时只覆盖所列范围。
2. 需要核实结构或语义变化时，根据两版 `modelRevision` 按模型授权使用 `compareRevisions`。数据集的 `modelChanged` 只表示引用变更。接入端的结构观察、正式修订和消费者兼容性需要分别核对。
3. 向 `POST /tasks/maintenance-preview`（`previewMaintenance`）提交与首次维护相同的请求。继续原任务时同时带上 `taskRef` 和最近的 `expectedRun`。预览需要 `register_work`、`inspect_work` 和对应输入及目标权限。逐端查看 `action`、`reason`、跟随的分区数和可说明的依赖路径。横跨多个分区的端会按全部依赖判定。此时不执行成员计算，不预留费用，也不创建任务、结果或交付。正式提交仍会核对当前条件。
4. 用 `GET /tasks/{id}/runs`（`listWorkRuns`）按运行序号从新到旧查证。把 `nextBefore` 原样传入下一页的 `before`。每次运行分别返回确认端数、复用端数、尝试次数和各计量单位下的预留与实结数。空 `usage` 表示没有计量记录，`pending` 非零表示仍有用量未决。按 `runRef` 查明细及当前可领取的输出。
5. 如需核对某个已确认维护端，向 `POST /runs/{id}/recomputations`（`recomputeRun`）提交原 `port`、新的 `expiresAt` 和可选的 `deadline`。平台按原运行固定的输入、虚拟依赖和计算定义另行执行，重新核权和计量，只保留独立结果。按新旧运行分别领取，核对两份交付凭据、输出结构和完整成员。有序结果须保持顺序，无序结果须保留重复次数。截断或不可领取时不能证明完整相等。

`asOf` 是观察时点，`adoptedAt` 是该版采用时间，`oldestReceipt` 和 `newestReceipt` 来自实际来源接收记录。没有依据时保留空值。接收时间不能代替来源事件时间。质量使用采用时留下的判断。仅在两版模型、质量要求和用途一致，覆盖完整且已知分母相同并非空时，才可能给出 `qualityComparable=true`。判断本身不代表当前用途已获放行。

## 额度和实际用量

具备 `manage_budget` 时可用 `POST /budgets` 创建周期额度，`GET /budgets/{budgetRef}` 查余额。给出 `kind`、`unit`、`startsAt`、`endsAt`、`ceiling` 和 `basis`。限制到责任主体时补 `subject`。小数用十进制字符串，超出 PostgreSQL `numeric` 表示范围时返回 422 `invalid_usage`，原账目保持不变。所有正在生效的组织、域、用途及责任主体限制同时适用。调整时向 `POST /budgets/{budgetRef}/changes` 发送 `expectedRevision`、新上限、依据及适用的并发上限。预算修订保留实耗与预留，余额可为负。

* `evaluation` 限制工作任务的 `evaluations`。已开通时按请求顺序逐端预留，进入求值后计一次。准备阶段未通过、未开始的取消和直接复用都释放占用。额度耗尽时，先核实当前维护端能否直接复用。碰到首个需计算且额度不足的端时，该端及后续端一起延期。未开通计量的普通任务不建账。
* `exploration` 用于[数据画像](intelligence.md#从变化生成待核问题)与主动探索。每种计量单位都需有效额度和 `maxConcurrency`。观察本数据库其他客户端的活跃数，达到上限或无法可靠观察时返回 `load_high`。画像的 `workRefs` 只列本次新计量的工作，复用时从各画像的 `workRef` 查原费用。

平台内已核权的执行用例用 `reserve(tx, ctx, work_ref, upper_bound)` 一次预留全部单位。传入单位到非负 `Decimal` 的映射。若抛出 `BudgetError`，可在同一事务记录延期，未获全额预留时不会部分扣费。已知用量调用 `settle(tx, ctx, work_ref, actual, evidence)`，显式零表示释放，暂时未知的单位保持 `pending`，取得依据后单独结算。结算时沿用预留时的身份、域、用途和范围。重交使用相同依据，不能覆盖已结算的金额。

### 追查未决用量

计量工作在进入求值前单独记录交接时间。进程随后中断时，没有结果提交也不能推断实际用量为零。续作会把这次尝试标为 `interrupted`，按原端重新核权和申请额度。取消、到期或权限收回只结束后续执行，原记录仍需按证据结算。升级至 0036 时，旧库无法证明是否开始的未结计量尝试同样保留预留。按原运行号查每次 `attemptRef`，逐笔核实。

调用者需有 `manage_budget`，并与原工作保持相同的委托身份、域、用途和范围。查证同一委托形成的账目时，使用以下入口。

1. 只收到错误响应时，带回其中的 `requestRef` 查 `GET /usage?requestRef=…`。从 `items` 选择对应的 `workRef`。未建立计量或当前不可见时返回 404。
2. 已知工作号时查 `GET /usage/{workRef}`。已计费的任务尝试可用 `attemptRef` 定位。逐项对照 `units` 中的原预留 `reserved`、已证实耗 `actual`、结算时间 `settledAt` 和依据 `basis`。实耗为 `null` 时仍有占用。
3. 补得实际账单后，向 `POST /usage/{workRef}/settlements` 发送原请求上下文、`actual` 和 `basis`。例如 `{"actual":{"observations":"12"},"basis":"record-17"}` 只确认观测量。其他单位维持原状。金额使用非负整数或十进制字符串，明确核实未消耗时可填零。真实用量高于预留时照实登记，余额不足将阻止新的占用。

执行尚在进行时返回 409 `work_in_progress`。运行任务的未结束尝试只能按原任务续接或取消。已结算的单位仅可按原金额和原依据重交，混入冲突项会整组拒绝。对已提交预留再开始取数的执行方，应在执行事务中先锁定该工作对应的 `runtime.meter` 行，再单独读取 `runtime.usage`。已有任一单位获得结算时，不能再次执行原工作。

## 交付反馈与更正

交付完成默认只确认 L0，即平台向响应边界发出了完整内容。需要对方签收、提供实际使用或效果材料时，在交付前声明回传约定。请求方须有域动作 `review_feedback` 和原交付查证资格。回传约定随交接在同一事务中登记，发头和放行正文前再次核验。已登记约定不证明内容已发出。

| 入口 | 约定放在哪里 |
| --- | --- |
| `POST /queries` 普通查询、正式供应、计算或结果领取 | 请求外层的 `feedback`，与 `inputs`、`evaluation` 或 `resultRef` 同级 |
| `POST /evaluations` | 请求外层的 `feedback`。至少有一个实际交付的 `inline` 端。仅保留或采用时不产生交付 |
| `POST /deliveries` 领取结果 | 与 `kind="result"`、`resultRef` 同级的 `feedback`。任务与计算定义本身不携带约定 |
| `POST /deliveries` 分卷文件 | 首卷写入 `query.feedback`。续领时省略该字段，发送其余原查询与 `resume`，由平台沿原交接核验。重传同一卷不改变首次发齐的时间依据 |
| `POST /subscriptions` | 订阅创建时的 `terms`。该订阅发出的各次基准和完整替换分别核实 |

以上字段使用同一条款对象。`source`、`binding`、`issuer` 和 `path` 固定回传来源、绑定修订、签发主体及对象字段路径。`level` 和 `basis` 说明所需层级与依据。路径须定位到单个可承载所需材料字段的对象。回传来源换绑后要重新确定约定，旧交付仍按原绑定查证。

L3 已约定观测期限时，在条款中同时填写带时区的 `windowStart` 和 `windowEnd`，开始须早于结束。回传的观测窗口须完整落在约定范围内，越界返回 409 `outside_agreed_window`。材料可以晚到，提交时间不能代替观测时间。未约定期限时省略这两个字段，核实效果材料时仍需实际观测窗口和使用依据。

使用 `GET /deliveries/{deliveryRef}` 对照实际交接。[分卷查证](contracts.md#文件交换)时，顶层 `evidence="L0"` 只说明已有整卷实发。缺卷时，整批回传约定的 `feedback.missing` 仍含 `L0`。核对 `observation="complete"` 且 `file.missing=[]` 后，才能确认整批发齐。

回传材料的 `versions` 是有序数组。直接来源填提交编号，受管内容按 `contents` 次序填各个 `content`，正式供应填 `supplySelection`，现场计算和已留存结果的领取填本次 `deliveryRef`。签收全部内容时，`start` 为零，`end` 取完整实发的 `providedMembers`。即使结果为空也要有签收材料才能确认 L1。

已完成且未登记的交付，可用 `POST /deliveries/{deliveryRef}/feedback` 提交 `terms` 补登外部既有依据。返回 `versions` 和 `members`。补登不能替换已有约定，也不能充当平台在交付前核验过契约的证明。

1. 先经原有提交接口接收材料。向 `POST /submissions/{submissionRef}/materials` 提交 `items`，每项给出零基成员位置 `position` 和对象路径 `path`，例如 `{"position":0,"path":["proof"]}`。提交方须有域动作 `submit_feedback` 及材料投影权。该操作只登记材料。
2. 复核方持 `review_feedback`、原材料读取资格和对应交付查证权，向 `POST /materials/{materialRef}/reviews` 发送 `action="verify"` 或 `"reject"` 及 `basis`。平台按登记的位置和字段从原件重读。撤回某个位置不会阻止同批其他获准材料的复核。L1 的 `kind` 是 `receipt`，L2 是 `use`，L3 是 `outcome`。共同字段为 `deliveryRef`、`recipient`、`versions`、`start`、`end`、`observedAt`、`basis`。范围从零开始，包含起点，不含终点。L3 还要给出可核实的 `useRef`、`windowStart`、`windowEnd` 和观测结果 `result`。结果值按原模型解释，允许 `false`、零或空集合。效果为负也可核实，核实不代表平台应采用改进。
3. 用 `GET /deliveries/{deliveryRef}` 查看 `feedback` 的承诺、已证层级和缺口。签收、实际使用和效果各自核证。只合并同一次交付内的已证区间。先到的材料可待依据齐全后按原编号复核。材料不可再查时不沿用原先的可见结论。
4. 用 `GET /materials/{materialRef}` 查材料状态。返回 `pending` 待核、`rejected` 已拒、`verified` 已核或 `adopted` 更正已采用。已核交付附当前可查的 `feedback`，不返回原件正文。原材料或对应交付失权后，不能沿用旧编号查证。已核更正按当时的前版、原始来源和处理权限复核，查证不再次评估或采用。

更正可独立于交付。原件对象给出 `kind="correction"`、`dataset`、`previous`、实际更正提交号 `correction`、`observedAt` 和 `basis`。核实成功只生成评估。再向同一复核入口发送 `action="adopt"` 和完整 `candidate`，其中 `expectedSelection` 与 `correction` 必须对应原件。采用前先核对原材料读取、原始来源和数据集授权，再按当前质量要求、权限和并发前版决定采用。若原授权已替换，旧核实编号不能继续使用，有权方可提交新材料重新核实。

复核方兼有 `inspect_work` 时，采用响应的 `impact.items` 列出原委托下实际读取了被更正选择、输出仍在采用中的直接维护端。每项给出 `taskRef`、`runRef`、`port`。`runRef` 指向任务最近一次运行，供下次委托核对前置条件。后续运行失败或取消时，先前已被采用的输出仍会列入。查阅 `truncated` 确认是否只返回部分定位。按新输入显式提交维护运行，不自动复算或发布。历史定点读取和其他委托的任务不会列入。

更正采用后，再查材料可见 `selectionRef` 及有权查看的 `impact`、`refreshed`。`refreshed` 仅列同任务、同端、同目标分区先前读过旧选择，后来实际用这次新选择且输出仍在采用中的运行。它的 `runRef` 指向确认该输出的运行。影响清单为空也可能是目标已停用或换成了其他版本，不能据此推断已重算。

## 连续交换和通知

持 `subscribe` 及目标供应、字段、交付查证资格，从当前获准的供应能力取得端口和选择。向 `POST /subscriptions` 提交 `mode="replace"`、`endsAt`、由 `inputs` 和 `projection` 组成的 `plan`。每个公开端口只绑定一个分区。可在此附带经批准的 `terms`。每次领取重核交付查证资格，约定回传材料时还需当前 `review_feedback` 资格。

订阅位置随正式选择推进。同一选择下，虚拟版可能因上游变化而返回不同内容，因此只有固定内容可订阅。创建或重建基准时，所选端口中含虚拟版会返回 409 `fixed_content_required`。已订阅端口切到虚拟版时，该分区领取返回 409 `rebase_required`，读取位置保持不变。其他固定端口仍可独立订阅和领取。要恢复连续交换，先将计算结果采用为固定内容并正式发布，再重建基准。虚拟版的普通查询和选择通知不受此限制。

* 快照用 `POST /deliveries` 领取。提交 `kind="subscription"`、`subscriptionRef`、`generation`、`baselineRef` 和 `partition`，其中代次和基准须对应同一次订阅或重建。返回的位置 0 是该代基准快照。
* 变化用 `POST /subscriptions/{id}/batches` 领取。提交 `generation`、`partition` 和正数 `position`，从 `firstChange` 开始，每次完整替换该分区，核对响应的接收端和基准后沿 `nextPosition` 续取。只沿已实发的连续选择链向前。当前无新选择返回 `no_change`。发生缺段、重置、停供或旧位置已不可重放时，按 `rebase_required` 重新取当前计划并建立新基准。
* 用 `GET /subscriptions/{id}` 查进度，可用 `generation` 指定旧代，或用 `partition` 限定一个分区。`nextRead`、`nextReceipt`、`nextUse` 分别是从本代位置零起，实发、签收和实际使用首个未连续证实的位置。缺少材料不代表交付失败。未约定回传就没有补交义务。
* `receiptGaps` 和 `useGaps` 分别列出连续实发范围内尚未证实签收和使用的位置。每个分区每页最多列出 32 个不同位置，`gapLimit` 可取 1 至 32。若有 `nextGap`，带回该页的 `generation` 和对应的 `partition`，把 `gapFrom` 设为 `nextGap` 的值，包含这个位置继续查。续查只改变缺口明细的起点，三个连续位置仍从零核算。每次查询重核当前权限和材料，发生撤回或补证后可从头复查。
* 将已接收的 `materialRef` 和 `basis` 送至 `POST /subscriptions/{id}/receipts`，按真实交付反查并返回对应代次和分区的进度。旧代迟到回执不会推进新一代。若响应上限放不下该页明细，仍返回订阅状态，另按该代次查询进度。
* `POST /subscriptions/{id}/changes` 需要当前 `generation`、`action` 和 `basis`，动作可为 `pause`、`resume`、`end` 或带新 `plan` 的 `rebase`。基准重建限同一目标。暂停或终止后不能再领取。两项操作直接返回状态，`partitions` 为空表示未附进度，原有交付和缺口仍可按权限查询。
* `GET /notifications` 加 `kind` 和 `target` 拉取当前供应选择提示。用 `POST /notifications/{eventId}/acknowledgements` 带回目标对象和 `basis` 确认提示，既不产生交付也不推进订阅。此接口只查询当前事件，没有外部推送或历史事件流。

## 独立改进评审

使用 `review_change` 和原交付查证权，向 `POST /changes` 提交基线与候选两组独立实发编号 `baseline`、`candidate`，以及 `objective`、`ceiling`、`observationMs`、`limitations`、`basis`。组内使用同一正式选择，两组按顺序一一配对，要求同目标、输入、授权口径和完整输出。直接查询、订阅快照和订阅替换的响应格式不同，须分别对照。目标可选交接至响应完成的微秒数 `handoff_us` 或实际响应字节数 `response_bytes`。比较实测离散 95 分位，结果相等只说明样本中未观察到退化。

用 `GET /changes/{changeRef}` 查证。向 `POST /changes/{changeRef}/reviews` 提交 `action` 和 `basis`。采用 `adopt` 和退出 `exit` 要对应正式供应的实际 `selection`。再次选用同一清单后，以停供证明退出时须给出本次采用的选择号。采用后用 `observe` 给出新实发样本 `observations`，满足观察时间并重新比较。超限或退化时由发起主体落实回退或停供，评审本身不改变供应选择。
