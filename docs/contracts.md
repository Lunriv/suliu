# 数据契约与治理

## 受管数据与正式供应

同一份来源可以保持直接读取，也可以贡献给多个数据集。客户端先读取 `getCapabilities`，再按相应目标获准的操作和 OpenAPI 构造请求。下列名称对应公开的 `operationId`。

| 操作 | 状态与约束 |
|---|---|
| `registerDataset`、`changeDataset`、`adoptDataset` | 分开保存目标、要求、来源组成、不可变内容版本和实际采用。多来源按真实字段及成员贡献授权，未变部分可共享物理位置 |
| `readDatasetRevision`、`query`、`verifyDelivery` | 当时所知、当前重述、指定内容版和历史交付查证各有依据。查历史仍需当前资格，重新查询会产生新的交付依据 |
| `compareRevisions`、`retireRevision`、`judgeQuality` | 区分读写方向、退役与旧版解释。按用途、观测范围、覆盖、分母及实际依赖决定继承或局部重核 |
| `resolveIdentity`、`trace` | 来源成员身份与现实实体确认分开。语义可组合、两端可读、获准组合和具备计算能力分别判断。通过具名计算执行获准的关联或跨域条件 |
| `registerAsset`、`registerProduct`、`changeProduct` | 资产维护组成，产品维护契约与公开端口。各端口按自己的角色、字段范围和权限交付 |
| `prepareRelease`、`selectRelease`、`verifyRelease`、`withdrawRelease` | 正式供应选择与数据集采用相互独立。候选、切换、切回及停供保留各自依据，历史交付仍指向当次确定的清单 |
| `withdraw`、`readWithdrawal`、`disposeRepresentation`、`verifyDisposition` | 分别核对新增使用阻断、历史实际披露和待核交接、共享引用、保管责任与处置证据。核销不会自动解禁 |

## 文件交换

文件交换使用启用版本控制的 MinIO。按上方命令安装 `files` 可选依赖并执行同一套迁移。[0023](../migrations/0023_file_exchange.sql) 追加原件定位、文件清单和逐次领取证据。[0024](../migrations/0024_exchange_evidence.sql) 将续领决定关联到各角色，并统一实发与待核的判定。关闭时保留普通 JSON 链路，能力发现和 OpenAPI 不提供上传表单或文件领取操作。

`SULIU_FILES` 为 JSON 对象。必填 `endpoint`（主机名及可选端口）、`bucket`、`access_key` 和 `secret_key`。可选 `secure` 默认为真，`connect_timeout_seconds` 与 `read_timeout_seconds` 默认为 3 和 30 秒。密钥只由环境注入，禁止写入源码、日志和打包产物。

运行账号须能查询目标桶的版本控制状态，启动时会核实已启用。上传需能写入对象并按版本读回核验。清理与处置还需能列举 `originals/` 下的对象版本、删除指定版本并查询其状态以核实删除结果。

建议在首次写入前指定稳定的 `store_id`。逻辑存储标识与桶名共同定位原件，`endpoint` 确定访问地址。省略标识时沿用首次登记的端点字符串。已有实例换址时显式将原来的标识填入 `store_id`，先核实目标仍可提供相同原件版本。沿用标识不会搬迁数据，也不能把不同存储上的同名桶当成原件来源。对账的 `available` 只表达当前配置绑定和本地处置状态，实际核验另读对应版本。

**送达**　来源协议仍为 JSON。来源绑定的同一授权需包含 `submit` 和 `submit_file`。按 `submitBatch` 的 OpenAPI 说明向 `POST /api/v1/sources/{id}/submissions` 发送 multipart 表单。文本字段 `manifest` 包含原上下文、绑定版、必填总数 `expectedCount`、可选送达键与变化声明，另列 `volumes`。每项声明零起连续的 `number`、`mediaType`、字节数 `size`、原始字节小写 `sha256` 和 `members` 数量。文件字段为 `volume-0` 等，内容是 UTF-8 的 `application/json` 数组。成员按卷序拼接，缺键、空值、重复出现和精确数值遵循原接入契约。表单总大小、合计成员数和卷数分别受请求字节上限、成员上限和同一成员上限约束。

先核来源权和卷清单，准备独立键，按对象版本回读原件并校验，再由接入服务复核、受理、保存查询表示并绑定原件。对象操作在用例事务外。受理失败和可信重送只清理本次未绑定的键。原送达身份持有对账权时，`GET /api/v1/submissions/{id}` 额外给出原件引用、范围与校验信息。受理不改变采用选择。

**中断上传的核销**　进程意外退出时，`storage.original` 可能留有未绑定的候选记录。运维方先确认原请求已终止、受理事务未提交且候选未绑定，再按原存储标识和桶调用 [discard_candidates(db, store, refs)](../suliu/storage.py)。`db` 为平台的 `Database`，`store` 为对应的 `Originals`，`refs` 为已查明的候选 UUID 列表。仅清理与 `store.binding` 一致的未绑定对象版本，清理成功后核销相应记录。其他存储的候选须另行处理。只删除对象仍会留下待核记录，离线恢复在权威库发现这类记录时会报告 `pending_original`。

**领取**　只有在当前可查询目标另获 `export` 时，目标查询能力才增加 `downloadFile` 绑定。向 `POST /api/v1/deliveries` 提交原查询 `query`、`mediaType=application/json`。省略 `volumeMembers` 时整份单卷领取。指定每卷成员数或续领还需 `verify_delivery`，能力描述中的 `resume=unavailable` 表示只能整份领取。首次交接前核对整份响应、各卷和续领请求的大小上限。首卷编号为 0，下载响应沿用查询的解释与结果，增加 `volume`。按请求中端口的顺序切分成员，重组时分别拼接各角色的结果。校验响应头 `X-Volume-SHA256` 后再使用。仅支持按卷领取，无外部链接、任意偏移或异步大文件承诺。

**中断与核查**　用有权身份请求 `GET /api/v1/deliveries/{id}`。分卷时，顶层 `evidence="L0"` 只证明已有整卷越过平台发送边界。已发出部分卷且仍有缺卷时，`observation="partial"`。确认整批发齐须同时核对 `observation="complete"` 和 `file.missing=[]`。

`file.confirmed` 列已证卷号，`file.pending` 列待核卷号，`file.continuousMembers` 给出连续前缀成员数。某卷先中断后续领成功时，同一个卷号可以同时列入已证和待核。实发按卷去重，早先尝试是否到达外部仍需独立核实。

能力描述给出 `resumeView=resume` 时，可在同一查证请求中指定 `view=resume`，只取 `deliveryRef` 和已证卷号 `confirmed`。完整详情超限时也可使用此视图。将所需卷号 `number` 加入查证结果，作为原请求的 `resume` 提交。每次重核当前资格，用同一内容、选择、来源位置与编码重新生成，原切面或摘要不符时停止。无已证卷时需重新领取。省略 `resume` 总是创建新交付。原始字节只保存在入站版本桶，出站不长期复制结果。

**清查**　交付查证显示整笔进度。按来源、内容、成员或字段清查时，先确定实际影响的输出，再与实发卷和待核卷分别求交。命中输入依赖仍可阻断后续使用，未发范围不计外部处置责任。具备成员级追溯权限时可查 `file.decisions`，核对每次传输的读取、授权和披露依据。旧记录无法证明的附属端口决定保留为空。重传的成员数按卷取并集，不累加每次发送的数量。

**撤回与核销**　原件按整卷处置，局部禁令不能扩大为删除整卷。正常释放要求共享引用和留存责任均已解除。删除需有相应范围的禁令及隔离依据。移除前校验指定版本的内容，移除后验证不可取。未取得证明时保留未决，沿用原范围复核。外部持有方和备份分别核销。

**离线恢复**　在隔离的同版副本上调用 [reconcile_restored](../suliu/recovery.py)。`restored` 和 `authority` 分别为恢复库与独立可信的当前权威库的 [Database](../suliu/database.py) 实例。`through` 是权威快照至少应覆盖到的带时区时刻，实际核对截止以返回的 `RecoveryCheck.cutoff` 为准。核对使用当前快照，传入较早的时刻仍会纳入其后已生效的缩权和停供。可用 `authority_ref` 标记来源，仅供追溯。调用方负责确认权威来源、保持隔离，并在恢复窗口内控制写入。

在线实例按当前配置接收新原件。跨越多次存储切换的离线恢复可向 `store` 传入按 `(store_id, bucket)` 寻址的映射，每个值为对应的 [Originals](../suliu/objects.py) 实例。单个存储可直接传实例。必须覆盖历史绑定，包括需核实已经移除的版本。

核对范围涵盖生效的来源绑定、已签发的解释、要求、版本、发布、交接与原件，以及计算、运行、预算、分析和订阅等控制事实。核对只重施已证的禁令、缩权、停供和处置，保留旧库业务数据。备份后新增的运行或交接等差异可能返回 `different_scope`，不会自动补齐。权威材料不足、范围不同、原件未证或核对报错时维持隔离。只有 `pending` 为空才表示本次核对完成，恢复服务前仍须由部署方确认备份完整性和核对截止后的变更。

使用独立的 `SULIU_TEST_FILES` 版本桶和 `SULIU_TEST_ADMIN_DSN` 运行 `uv run --no-sync python -m pytest -q tests/test_files.py`。跳过文件测试时不能判定文件交换通过。

## 定义与来源契约

登记、修订、签发、对照与依赖绑定直接使用 统一的授权判断。签发另留评审引用。契约依赖的模型修订需单独核准绑定。比较时同一域的同一修订只核一次，两个角色各自保留契约与变化声明。新的请求重新核权。

所有请求共享 `domain`、`purpose`、`scope`。下表省略 `/api/v1` 前缀。

| POST 路径 | 提交与结果 |
|---|---|
| `/definitions` | 提交 `namespace`、`shortKey`、`draft` 和显式为空的 `expectedRevision`。返回定义和草稿引用、版号、签发标志 |
| `/definitions/{id}/revisions` | 提交新草稿和预期已签前版。归属、命名空间、种类与短键由父定义固定 |
| `/revisions/{rev}/comparisons` | 路径为写方，`readerRevision` 为读方。`operations` 指定 read、equality 或 range 和所需的字段键路径。返回每一处冲突或未证项。空列表仅表示指定方向、操作和声明范围内无差异 |
| `/revisions/{rev}/issuances` | 提交 `expectedRevision` 和评审引用 `review`。首版前版显式为空。签发依据和直接依赖在同一事务生效 |

`draft` 含 `label`、`structureVersion`、`semanticVersion` 和 `body`。模型正文用 `kind=model` 和 `descriptor`，来源契约用 `kind=source_contract`、`format=json` 和固定的 `modelRevision`。样本见 [两组公开定义](../tests/test_registry.py)。调用 `resolve_model` 传入组织、域和确定修订，或定义及明确版号。多个已签修订同时满足时返回冲突。契约解析同时保留契约版与模型版。获准读取和字段投影由授权与查询服务衔接。

描述以 `fields` 的局部键定位字段。`grain`、`ordered` 由登记方声明，有限批保留每次出现，`key` 是可选的组合键路径列表，`coverage` 默认未知。字段默认必填且不可空。整数上下界和大整数可用十进制字符串，精确小数按字符串传输。时刻要求 ISO 日期时间、秒及明确偏移或 Z，小数秒精度为 0 至 6 位。校验保留原值，比较按同一瞬间。校验结果按从零开始的成员位置、字段键与数组位置定位，未知分支单列。

## 来源接入与同版重读

执行上面的迁移命令即可升级已有定义库。`0002_source.sql` 新增 ingestion 下的 source、binding、submission、reconciliation 和 storage 下的 representation、member。来源在域内唯一。绑定版在来源内递增，成员位置只在当前表示内有效。

登记、换绑、提交、查证和读取分别核准。登记与换绑另核契约版的绑定资格。查证沿原绑定取上游标识，按当前许可返回可见差额。回执与能力发现共用对覆盖、位置、输入量和表示的检查，均不读取成员正文。见[接入测试](../tests/test_sources.py)。

| 方法与路径 | 请求与结果 |
|---|---|
| POST `/sources` | 声明 `sourceKey`、`protocol=json`、`contractRevision` 和 `expectedRevision=null`。契约必须属于当前域且已签发。需要可信送达编号时声明 `trustedKeys=true` 并由判定方核准 |
| POST `/sources/{id}/bindings` | 提交旧绑定版 `expectedRevision` 和新契约版 `contractRevision`。新绑定对后续新批生效，返回来源、绑定版和生效时间 |
| POST `/sources/{id}/submissions` | 提交 `bindingRevision`、`members`，按需给出 `expectedCount` 和 `submissionKey`。首次受理返回 201 和提交引用。可信重送核实当前查证权后返回 200 和原回执 |
| GET `/submissions/{id}` | 通过查询参数传递 `domain`、`purpose` 和 `scope`。查实收数量、缺额、超额、冲突和未知路径。读取权有效、批次完整性和输入量符合许可与平台限制、存储表示可用时才给出 `target`，不返回成员正文 |

**传输与重送。** 每次提交一个有界 JSON 数组，单项也保留原位置。`expectedCount` 支持非负整数和规范十进制字符串，最大为 2⁶³−1。对账返回的预期数、缺额或超额超过 2⁵³−1 时使用十进制字符串。工作台对版本和位置的数字输入限于安全整数。大整数建议使用十进制字符串，精确小数必须按字符串发送小数位。重复对象键、浮点字面量和 JSONB 无法保存的字符明确拒绝。同一来源、提交主体和可信编号仅受理一次，绑定版、应送数、成员内容或顺序变化返回 409。对象键排列不影响重送识别。未约定可信编号时不能提交该键。省略键的请求独立受理。

**完整性。** 实收与结构核对在同一事务完成。已声明数量相符且所有成员通过检查才确认整批可用，声明零且实收零是合法空批。未声明应送数时没有总体比例，缺额不会被猜成特定位置。只有明确准许部分使用时才能使用有差额批次的已核成员。无可用成员的异常批次不能充当成功空集。

**后继交接。** `Sources.read` 使用受控目标、稳定字段路径和可选上限，每次按当前用途重新判定。`ReadScope` 明列获准的叶路径。未限制位置时涵盖全部有效成员，仍受部分使用许可和最大输入量约束。在数据库内裁剪对象分支，未申请的同级值不进入应用进程。透传整对象或数组须覆盖全部后代。读取结果中 `slice` 固定提交、来源、绑定、契约与模型修订、获准位置及缺口。`positions` 只对应本次实际读出的 `members`，`truncated` 表示上限截断。位置从零开始，重复值不合并。该内部结果交给后续计算和追溯，公开投影与交付由查询服务承接。

## 授权与受控读取

迁移 `0003_governance.sql` 新增 governance 下的 grant_record、restriction 和 audit。接入时使用 `create_app(settings, authenticate=authenticate, grant_authority=authority)`。前者从凭据核实组织、主体、实际执行者、委托及本次有效角色。后者在同一事务内接收会话、请求上下文、原许可与拟议许可，核对管理者可授予的域和具体范围，返回受信依据引用或拒绝。不得自授。未传入该函数时不开放授权管理接口。外部身份源和管理依据由部署方提供。

| POST 路径 | 变更约定 |
|---|---|
| `/grants` | 管理用途放在外层。提交 `expectedRevision=null` 和 `grant`。许可含 `subject`、`actor`、`delegation`、`role`、`purpose`、`target`、`permissions` 与带时区的 `validFrom`、`validUntil`，期限含起点、不含终点 |
| `/grants/{id}/changes` | `expectedRevision` 为当前许可引用。提交收窄后的完整 `permissions` 和可选的更早截止时间，或用 `permissions=null` 终止。原引用保留用于追溯。扩大范围需终止后另授 |

组织、域、主体、执行者、委托、角色、用途和目标共同确定一份许可。相同上下文不合并多份许可。启用管理接口后，从 `/openapi.json` 的 `components.schemas.Permissions.properties.actions.x-actions-by-target` 按 `target.kind` 查允许登记的操作。域本身不填 `ref`，其他目标都填自身的引用，只有来源还要填 `binding`。登记时外层 `purpose` 是管理用途，`grant.purpose` 是获准执行的用途。实际可用的端口与字段以本次能力发现为准。

| 目标 | 许可范围 |
|---|---|
| domain | 登记模型、来源、数据集、资产、产品或计算，求值、保留、任务与预算、检索分析、反馈与订阅、追溯及撤回等分别授予。可信送达编号另需 trustedKeys |
| definition | revise |
| revision | issue、compare、bind、retire、combine、use_mapping。读取完整定义另需 describe_revision |
| source | 指定 binding 版本的 submit、submit_file、rebind |
| submission | list、receipt、process、assess、resolve_identity、verify_identity、verify_delivery、export 及字段和成员范围。接入回执仅显示可说明的差错路径 |
| dataset | 维护、采用、虚拟规则、质量判断和批准、资产绑定、直接读取、正式发布及供应按操作区分 |
| content | 按确定的内容版本限定字段、成员与列举、交付查证和导出 |
| asset | 维护资产、绑定资产、正式发布、供应、交付查证和导出 |
| product | 维护产品、正式发布、供应、交付查证和导出 |
| computation | revise_computation 用于修订指定计算定义 |
| calculation | call、describe_calculation、stop_calculation 分别控制调用、读取完整规则、停止新用 |
| result | verify_result、manage_result、verify_delivery、export 和产物本身的字段及成员范围 |

**从登记到使用。** 按操作人和用途分别核对以下条件。同一份许可可同时覆盖多项动作。授权登记只校验许可自身的范围，实际使用仍核每个参与目标。

| 公开操作 | 实际需要的目标与范围 |
|---|---|
| 登记、签发来源契约或映射 | 登记方持有本域 `register`，签发方持有该修订的 `issue`。两个环节分别核对当事人对引用的模型修订的 `bind`，跨域映射逐端在各自域核对 |
| registerDataset | 所在域 `register_dataset` 与所用模型修订的 `bind`。要求含质量规则还须本域 `issue_quality`，变更或取消已有质量规则时同样核对 |
| inspectSubmission | 提交的 `receipt`。可见的差错路径取决于 `describe`。对变化提交指定 `dataset` 还要有该目标的采用资格和各来源的处理许可 |
| adoptDataset | 目标数据集的 `adopt`。对每份参与提交，在同一份许可中授予 `process`、非空 `read` 和包含目标数据集的 `includeIn`。若同时使用多份提交，每份的 `combineIn` 也要包含该目标，修订时包括基版依赖。它须为 `includeIn` 的子集 |
| 采用变化或核查质量 | 新变化以 `corrections` 明确允许的动作登记。采用阶段需要质量观测时，来源处理许可加 `assess`。显式随采用批准还须目标的 `approve_quality`。固定版独立判断使用目标的 `assess_quality` |
| 受管查询 | 数据集或内容的许可给读取方。默认以读取者处理来源，代处理时在读取许可或供应许可上绑定 `processor`。实际处理者在原用途下持有各提交的处理许可。返回字段还须来源 `disclose` 覆盖真实输出依赖，`recipient` 对应最终接收端 |
| resolveIdentity | 在其中一端的域调用。两个来源的提交分别授予 `resolve_identity` 和 `identityScopes`，每端的 `peer` 填对端提交，`scopeKey` 一致。查证用双方 `verify_identity`，追溯再加两域 `trace`。跨域组合另核[组合许可](computation.md) |

**成员身份。** 需跨版识别时，在来源契约中声明 `changes.identity=source_key`。提交的 `change` 固定 `generation`、`validFrom` 和按成员排列的 `references`，每项给出 `sourceKey` 与 `revision`。模型候选键、普通完整批次或尚未采用的修订均不能代替已确认的来源身份。两端须为不同来源，按实际确认修订的提交与原始位置指认。缺少这对修订时返回 `source_pair_required`。

**完整替换。** 允许 `replace` 的契约必须声明 `authoritative=true`。完整替换提交带 `complete=true`、有效起点和准确的 `expectedCount`。采用时把提交引用放入 `candidate.correction`，首版也如此。首次 `expectedSelection=null`，后续填当前选择。若声明 `baseContent`，填对应内容版本。同一来源代次内沿用源键，变化提升修订号，保留不变成员时沿用真实原修订。处理许可不能靠位置子集或内部筛选来代表整批。

**引用与独存。** `referenceUntil` 限制可承诺的引用留存期，还受授权期限约束。没有固定留存要求时按每次重读资格判断。引用不足以覆盖要求或要求独立保存时，对应片段须有足期的 `copyUntil` 或已有合规副本。独存不授予读取权。

**字段与成员。** 在提交、数据集、内容版本或确定结果的模型下按稳定叶路径分别授予 describe、read、project、expression、disclose。读取、列举与说明相互独立。投影和表达式依赖须有输入读取权，披露还需对应输出依赖和接收端 recipient。单独投影嵌套叶时，任一级缺席均使该叶缺席，不能据此判断是哪一级缺席。positions 限定确定提交、内容或结果内的位置，maxMembers 限定输入量，allowPartial 明确允许部分使用。受管切面可由多个来源组成。分别有权读取不产生组合权。

**仅作筛选。** 受管读取允许调用者指定的一条条件，须同时在目标和实际参与该条件的来源处理许可中声明 `read`、`describe` 与匹配的 `filters`。仅凭筛选不能取得原值。由服务端固定执行且不对外说明的条件用 `internal`，字段在 `read` 内，与可说明、投影、表达式和披露范围互斥。

**条件与结果。** `access.describe` 只提供获准字段和可选条件。调用者至多选取 filters 中一个已核路径、操作和参数组合，internal 中的条件由服务端同时应用。默认操作为 eq。lt、le、gt、ge 限整数、定点数、日期及时刻。missing 和 null 分别判断缺键与显式空，均不带值。内部条件和仅筛选字段不能经别名、父对象、整数组或表达式带出。条件参数不写入审计。受控读取返回 decision_ref。独立发放用 `access.approve_disclosure` 回查读取证据。同步查询由 `access.approve_result` 核对本次投影决定、实际依赖和接收端。同次交接复用稳定的授权内容，在发放及发送边界复核原许可有效性、上游禁令与可见范围。权限改变后重新读取。拒绝记录在业务回滚后单独提交。

受信初始依据和完整调用样本见 [授权测试](../tests/test_governance.py)。[留存结果](../tests/test_materializations.py)与[多端交付](../tests/test_multi_output.py)分别演示权限换版、各端独立约束及当前许可的复核。

## 单切面即席计算

`Sources.evaluate(target, plan)` 由查询服务在一次事务内解析确定提交、契约和模型，核准直接投影、表达式输入和筛选条件，固定成员范围，再在 PostgreSQL 内求值。需要沿用外层事务时调用 `evaluate_in`，返回结果及本次交接所需的投影依据。纯内部求值的投影依据为空。内部结果不登记为新模型、运行、资产或交付。生产环境的查询接口由查询服务承接。

| 计划内容 | 结果语义 |
|---|---|
| outputs | 每项用独立的局部 key 对应稳定 path。同一路径可重复输出。仅改名时沿用原类型和语义。完整保留候选键才沿用唯一性。展开对象子路径时，父级缺席或为空会使子路径缺席 |
| add | 给出第二条稳定路径。两个定点数字段都须显式声明 additive 为真，量纲和单位须已知且相同。历史模型未声明时不推断可加。整数位取较大值加一，小数位取较大值，结果精度超过 1000 位拒绝。缺键优先于显式空 |
| predicate | 与已核的内部条件共同筛选。比较按模型解释精确数值、日期、同一瞬间和原始字符。普通比较不选中缺键和空值 |
| distinct | 默认逐次保留。显式消重限标量元组，保留首个代表值，分别判断缺键、显式空与空串。丢失原键时，只有全体输出必填且不可空才把完整元组声明为新键 |
| limit、requireComplete | 最后执行限量，多取一项验证截断。完整返回是硬条件时拒绝不完整输入或截断结果。无序集合不承诺前缀可复现 |

结果的 `descriptor` 说明本次授权范围内的实际覆盖与字段性质。`read.slice` 保留原始输入范围、缺口及解释版本，`read.positions` 对应实际结果成员。`bound.origins` 记录各输出使用的真实路径，`bound.condition_paths` 保存影响成员资格的条件路径。两者合并才是本次依赖。内部对象含隐藏依据，禁止直接作为公开响应。交接前用 `access.approve_result` 根据实际计划复核接收端。

输入成员数在筛选和限量前核对，数据库语句沿用环境超时。结果内容按 PostgreSQL 生成的 JSONB 数组文本字节数限制，完整 HTTP 响应另按实际编码检查。测试专用 HTTP 探针只在隔离服务进程挂载。

### 具名计算的逻辑表达

直接查询继续使用 `Plan`。需要参与组合时，[Computation.from_plan](../suliu/computation/logic.py) 将它解释成一个具名输出端。输入由角色和序号定位，临时输出由局部节点和端名定位。字段路径保留原始键段，同一个端内重复投影使用不同的键，不同端可复用键名。

构造计算时检查所有声明和引用，包括未选分支。引用错误通过 `LogicError.code` 和 `location` 定位。实际调用时沿请求输出展开必要步骤，绑定模型字段和实参，在读取前核对权限，按端区分结果与实际交付。[计算与结果契约](computation.md) 列出登记、调用、保留、重用和采用的公开入口。[逻辑测试](../tests/test_logic.py) 比较两种入口与多来源切面。

## 外部发现、查询与直接交付

沿用部署方核验的 Bearer 身份。以下路径相对于 `/api/v1`。每次提交 `domain`、`purpose`，范围默认为单批 `["batch"]`。GET 使用查询参数，POST 使用 JSON。每次按实际输入重新授权，能力说明不授予权限。

| 入口 | 客户端如何使用 |
|---|---|
| GET /capabilities | 用 operations 中的 bindings.operationId 在 `/openapi.json` 定位调用方式。根说明列当前身份和用途下的候选动作，最终可用性还需核对目标和组合 |
| GET /catalog | 在 list 权限内按 kind、limit 列举。将 nextCursor 原样作为下次 cursor，空值表示结束。许可变化导致游标失效时从头列举。已知目标可直接使用 |
| GET /catalog/search | 按获准说明筛选目标。可选 supply 区分直接读取与当前正式供应。可分别列出已采用的分区。结构不统一时不返回整版。每项包含定位、命中依据和说明入口 |
| GET /catalog/fields | 用确定目标查看公开字段。供应的 selection 和端口、数据集的 scopeKey 与内容版的 dataset 按目录定位传入。返回可见字段、容器层次、粒度、排序和完整可见的候选键。对声明的关系同时核对映射及两端模型的查看资格 |
| GET /capabilities?target=… | target 取目录项的 target.ref。可指定 revision 和 operation。读取公开 descriptor、实际字段用途、条件和限额 |
| 按目标发现处理操作 | 从 [操作说明](connections.md#按目标构造请求) 取得可执行的检索、分析、探索和计算输入。即席定义看 evaluate，获准修订看 call |
| GET /revisions/{rev} | 携带 target 时只返回该切面获准说明的部分。省略 target 需独立的 describe_revision 权限，返回完整定义、definitionRef、number、issued 与 historical |
| POST /queries | 复制目标 query 动作的 inputs。projection 每项提供唯一 key 和 fields.project 中的 path。定点数加法的 path、add 都选自 fields.add。检查量纲和单位一致，并按 constraints.additionPrecisionRule 核算结果精度不超过 maxAdditionPrecision。filter 可直接复制 fields.filters 中的一项。可指定 distinct、limit 和 requireComplete |
| GET /deliveries/{id} | id 取 deliveryRef 或响应头 X-Delivery-Ref。原身份、用途、域和接收端还须持有当前 verify_delivery 许可。查证不重新取数或交付 |

**解码。** 按 `descriptor.fields[输出键].value` 和 `encoding` 递归解释 result。整数、定点数按十进制字符串无损解析，时刻保留原偏移。数组保序，缺键、JSON null 和空串分别处理。检查 coverage、truncated、multiplicity 和 limitations。已知路径可获准取值而无说明权，此时只保留必要描述，不能据此读取完整模型。对象可选择可见子路径，整对象或整数组要求全体后代可交付。

**查证。** 同步接收端取身份核验方提供的 `Identity.recipient`，未单列时取执行者。迁移 `0004_delivery.sql` 新增三张表。发送前，`service.handoff` 按披露决定保存查询和输出依据，`service.delivery_input` 可按提交反查角色、范围、解释、真实依赖和读取决定。条件参数由原许可版本和条件序号还原，不复制结果正文。事务提交后才发送。

完整正文交给 ASGI 发送边界后才写 `service.delivery` 并报告 L0，包含合法空集。L0 不证明接收或采用。未开始、仅发头、正文中断分别报告 not_started、headers_only、body_unknown。确认未落库时为 unconfirmed。缺证时 providedMembers 为 null，authorizedMembers 仅表示获准范围。不要按响应状态、字节数或授权数量补推实发。

## 单向导出 OpenLineage

`exportLineage` 使用 `POST /api/v1/lineage-exports`。它从已确认的交接记录生成两个标准事件，不重跑查询、不读取成员正文，也不调用外部服务。部署方可以把返回的 `events` 依次交给已有的 OpenLineage 接收器。供平台核查的 `correspondence` 留在本地。此操作不会新建一笔数据交付，也不导入外部血缘。

```python
from suliu import Client

client = Client.from_env()
lineage = client.call("exportLineage", body={"deliveryRef": delivery_ref})
start, complete = lineage["events"]
```

HTTP 调用在请求体中同时提供 `domain`、`purpose`、`scope: ["batch"]` 和 `deliveryRef`。客户端自动带入前三项。当前域和用途须同时授予 `trace` 与 `export_lineage`，原接收方以交付时的身份、用途和执行上下文调用，仍须具备该交付的 `verify_delivery` 资格。导出会核对原投影、表达式、条件、筛选前的位置范围和本次字段说明、披露权限。受管输入按交付当时的选择和内容核对，逐一复核处理者对实际来源的许可。已有回执或域级追溯权都不能单独授权导出。

### 事件与依据

| 返回项 | 对应依据 |
|---|---|
| `events[0]` | `START` 使用原交接实际进入发送边界的时间 |
| `events[1]` | `COMPLETE` 使用平台确认实际发送完成的时间。只证明本平台的发送边界，不推断外部签收 |
| `run.runId` | 复用唯一的 `deliveryRef`。重复导出仍对应同一次实际运行 |
| `inputs`、`outputs` | 输入使用核准的外部对象身份、提交引用或受管内容引用。默认输出为本次交付。明确请求已登记的去向时，输出使用该目的对象和外部字段 |
| `correspondence` | 按 `kind` 区分输入与交付，用 `ref` 查内部依据。字段对应列出事件名 `field` 和内部路径 `path`。输入有外部对应时附结构观察、来源和绑定版本。目的对应另列 `observationRef` 和 `datasetVersion` |
| `coverage` | 描述本次可导出的字段关系。若只能公开部分依赖，返回 `partial`。查询实际成员覆盖和截断仍以交付回执为准 |

域内命名空间使用 `suliu://` 加逐段转义的组织和域。来源的外部对应由实际绑定版上的结构观察及明确字段映射决定，调用者还须有 `manage_source_metadata` 和相应模型的 `describe_revision`。外部命名空间在域内命名空间后追加 `/external/`、观察的命名空间、对象类型与身份种类。存在稳定原生标识时用 `native` 并以该标识为名称，否则用 `key` 和当时的对象键。无权查看来源观察、映射不唯一或仅有同名字段时，保留获准的内部标识。观察声明只说明对应依据，单独登记观察不会生成数据依赖。

字段名是路径段数组的紧凑 JSON 文本。使用 JSON 解析即可区分含分隔符的单段键和嵌套路径，不按点号拆分。`COMPLETE.outputs[].facets.columnLineage.fields` 按输出叶记录直接输入。投影使用 `DIRECT / IDENTITY`，表达式使用 `DIRECT / TRANSFORMATION`。影响行集的列放在 `columnLineage.dataset` 中，筛选使用 `INDIRECT / FILTER`。按整组投影相等性去重时，参与分组的列额外记录 `INDIRECT / GROUP_BY`。不导出条件值、内部限制原文、接收人或授权凭据。

首版涵盖已确认的单切面直接读取与普通受管内容查询，包括所有卷均已确认的文件。未完成的交付返回 `409 delivery_unconfirmed`。多端正式供应、具名计算、加工结果或无法按证据还原的字段关系返回 `409 lineage_not_proven`。权限或真实依赖失效时拒绝披露。平台原有 `trace` 仍用于解释这些交接，端口名不会替代底层字段。

### 对应到外部目的对象

原接收方可以为一次已确认的交付指定去向。先用 `getSchemaObservation` 核对同域内的目的结构观察，再从本次输出逐叶明确对应。送达、签收、实际使用和效果仍各自取证。登记不执行外部写入，也不改变交付证据等级。

1. 请求 `POST /api/v1/delivery-destinations`（`bindDeliveryDestination`）。同时具备 `bind_delivery_destination`、`manage_source_metadata`、`trace`，并可核查本次交付和原披露范围。请求体使用原身份上下文，带上 `deliveryRef`、`observationRef`、`datasetVersion` 和 `fieldMappings`。外部版本由有权接收方明确提供，结构观察编号和来源绑定版本不能代填。
2. 每个对应项的 `path` 是本次实际输出叶路径，见默认导出中 `kind="delivery"` 的 `fields[].path`。`externalPath` 是目的观察中的 `fields[].path`。两者均为路径段数组。覆盖全部实际输出且各自唯一，只使用已观察到的外部字段。对应只表达指定关系，不推定类型兼容或授权外部处理。
3. 成功返回 `201`、交付编号、观察编号和外部版本。一笔交付只记一个确定去向。重复登记返回 `409 destination_already_bound`。对应遗漏、重用字段或指向未观察的字段返回 `422 invalid_destination_mapping`。后续交付可引用不同的结构和版本，旧交付保持原定位。
4. 需要按去向导出时，在 `exportLineage` 请求体中写明 `output="destination"`。除原有导出权限外，仍须有 `manage_source_metadata`。缺少关联返回 `409 destination_not_bound`。当前无权时拒绝请求。输出的 `facets.version.datasetVersion` 采用 [DatasetVersionDatasetFacet 1.0.0](https://openlineage.io/spec/facets/1-0-0/DatasetVersionDatasetFacet.json)，表示接收方指定的外部版本。

省略 `output` 或使用 `output="delivery"` 时保留平台交付视图。两个视图的运行标识和时间相同。向同一外部系统报送时选择一个视图，避免把两种表达计为两次运行。接收端仍须独立核验外部是否实际保存了该版本。

事件按 [RunEvent 2.0.2](https://openlineage.io/spec/2-0-2/OpenLineage.json) 与 [ColumnLineageDatasetFacet 1.2.0](https://openlineage.io/spec/facets/1-2-0/ColumnLineageDatasetFacet.json) 编码。[运行周期](https://openlineage.io/docs/spec/run-cycle/) 和[字段血缘语义](https://openlineage.io/docs/spec/facets/dataset-facets/column_lineage_facet/) 说明了事件顺序与直接、间接依赖的区别。


## 血缘、影响分析与撤回

迁移 `0005_withdrawal.sql` 扩展现有禁令和交接记录，不迁移或重算历史结果。按组织、域、主体、执行者、委托、角色及请求用途授权。域级 `trace` 可查该域完整依赖和持有责任，包含隐藏条件的路径，但不给出条件值或成员正文。域级 `withdraw` 可发出停供指令。两者分别授予。普通接收者仍通过 `verify_delivery` 核对自身交付。

| 入口 | 使用方法 |
|---|---|
| POST /lineage-queries | 指定 direction 和 start。forward 从 source 或 submission 正查，backward 从 delivery 反查。start.target 包含 kind、ref 及可选 binding。granularity 可选 query、input、member |
| POST /withdrawals | instruction 包含 target、scope、action、instructionRef 和带时区的 issuedAt。此操作只接受有权主体立即停供的 stop_use 指令，指令引用用于审计。返回 withdrawalRef、decisionRef、实际 blockedScope、生效时间和定位缺口 |
| GET /withdrawals/{id} | 用 withdrawalRef 按当前截止视图清查原接收端、交接、实发和未决责任。pendingExternal 表示仍缺外部处置证明的已发笔数，pendingTransmission 表示尚不能确定传输范围的笔数 |

**定位。** 请求的 domain、purpose 描述本次操作。start.scope 或 instruction.scope 可用 subject、purpose 限定受影响的主体和使用目的。path 是原始字段键数组，按前缀覆盖后代。跨来源绑定时字段含义可能变化，按来源限定字段必须同时指定 binding。position 从零起，只能用于确定提交。查错位置返回 422。已核准的撤回指令若局部定位不明，先覆盖可确认的最近父路径或批次，保留其余界限，并通过 unresolved 标出缺口。

**读结果。** query 给出查询依据及实际操作依赖，条件值由原许可和位置定位。input 增加筛选前的输入范围。普通同步响应在完整发送且原交接留有定位时，member 才报告 providedPositions。分卷交付按已确认卷与实际命中位置求交，不把未领取的卷计为已发。无序截断的 repeatable_prefix 缺口说明重跑无法保证相同前缀。matched 以交接身份计数，多条命中理由只算一笔。完整清查按同一数据库视图汇总，再按 limit、平台条数和编码字节预算分页。nextAfter 是本次审计的引用，下一页原样传给 after，保持相同身份、域、用途、起点、字段范围、粒度与撤回引用。换授权或失效时从头查阅。超长指令或范围挤占责任条目时，清查允许 instruction、blockedScope 返回 null，原始依据仍保存在 decisionRef 对应的审计中。单条仍超限时明确返回 response_limit。每页提供各自的 cutoff，在途确认发生变化时以最新清查为准。

**阻断。** 已生效的禁令优先于新许可。发放前按来源、绑定与提交协调裁定，缩权关闭原许可，新许可不能接管已准备的交接。发送头及释放正文前复核，传输期间不持有数据库事务。已发头后发现禁令则中止后续正文。发送放行时间只说明已到达发送边界，缺少实发凭证时仍待核。交付后的外部签收、处置和物理删除均无自动确认。待核清单按禁令与原交接推导。具备核销权限时可通过 `verifyDisposition` 逐笔核对持有方、交付范围和处置证据。
