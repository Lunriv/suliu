# 源码导读

溯流把接入、计算、治理和交付放在同一个 Python 应用中。HTTP、Python 客户端、MCP 和工作台复用同一组服务端操作。要看清各层的职责，可以从一次只读取一个字段的查询开始。

## 从请求到交付

假设调用方只要字段 `x`，但要求按字段 `y` 筛选。返回值里没有 `y`，结果却取决于它。平台要分别判断字段是否可见、能否参与计算，以及结果能否发给这位接收方。

| 顺序 | 入口 | 在这里能查到什么 |
| --- | --- | --- |
| 1. 识别调用方 | [api.create_app](../suliu/api.py) · [RequestContext](../suliu/context.py) | 部署方核实身份、委托与接收端。请求提供域、用途和操作范围。 |
| 2. 找到数据 | [catalog.entries](../suliu/catalog.py) · [目录投影](../suliu/service/catalog.py) | 先裁剪可见描述，再搜索和分页。查看目录不会读取成员正文。已知目标可直接查询其能力。 |
| 3. 确定输入 | [service_api](../suliu/service_api.py) · [queries.deliver](../suliu/queries.py) · [Sources.evaluate_in](../suliu/sources.py) | 将请求解析成具体输入、版本和授权范围。正式供应从 [supply](../suliu/supply.py) 按端口解析当次发布清单。 |
| 4. 执行查询 | [计算计划](../suliu/computation/plan.py) · [存储读取](../suliu/storage.py) | 投影读取 `x`，筛选使用 `y`。两个字段的作用都要保留，只有 `x` 进入输出结构。 |
| 5. 核准交付 | [access.approve_result](../suliu/access.py) · [delivery.prepare](../suliu/service/delivery.py) | 确认允许披露的结果和描述，记录当次输入、接收方与交付依据。 |
| 6. 发送并记录 | [响应写入](../suliu/api.py) · [queries.check_send 与 observe](../suliu/queries.py) | 发头与放行正文前复核原决定，发送后核对实际字节。中断时保留已知进度。 |

这解释了为何按 `y` 查影响范围时，可能查到一笔只返回 `x` 的交付。反过来，允许使用 `y` 筛选也不自动允许把它返回给接收方。可从[字段血缘测试](../tests/test_lineage.py)和[撤回测试](../tests/test_withdrawal.py)验证这两条路径。

## 什么决定读取结果

[DataDescriptor](../suliu/model/descriptor.py) 描述字段、类型与粒度。[FixedSlice](../suliu/storage.py) 确定本次读取的逻辑范围，涵盖来源提交、组合内容和计算产物。计算计划通过 [bind_slice](../suliu/computation/plan.py) 绑定输入。物理存储位置由存储层解释，客户端无需知道一行数据位于哪个副本。

同一来源的几类进度独立推进。

| 问题 | 维护者 | 不会连带改变的事实 |
| --- | --- | --- |
| 连续收到哪里了 | [分区接收](../suliu/source_progress.py) | 后到的区间不能填补更早的缺段。 |
| 当前采用了哪个版本 | [数据集](../suliu/datasets.py) · [存储](../suliu/storage.py) | 采用新内容不会切换面向下游的发布清单。 |
| 下游正在使用哪份清单 | [发布](../suliu/publication.py) · [供应选择](../suliu/service/releases.py) | 切换或切回不会改写历史交付。 |
| 哪些输出需要重算 | [维护计划](../suliu/operations_maintenance.py) | 补算产生的结果不会自动对外供应。 |
| 上次实际发送了什么 | [交付记录](../suliu/service/delivery.py) · [血缘](../suliu/lineage.py) | 查证保留原输入依据。重新读取仍按当前权限判断。 |
| 对方是否使用了数据 | [反馈核实](../suliu/feedback.py) | 平台发送完成不能证明下游已经签收或使用。 |

## 事务边界

应用层通过 [Database.transaction](../suliu/database.py) 取得会话，在同一事务内把它传给参与操作的模块。一次普通查询的求值、结果编码与交付准备共同提交。请求被拒绝时，[authorized_transaction](../suliu/governance/records.py) 回滚业务写入，再单独记录拒绝依据。

准备交付后，平台归还连接，再通过短事务完成发送前复核与发送后的事实记录。网络写入期间不占用业务事务。若正文已发送但确认写入失败，旧记录保留待核状态。此时应按交付编号查证，直接重新查询会产生新的交付。

## 按改动定位代码

| 想改动的能力 | 从哪里开始 | 重点验证 |
| --- | --- | --- |
| 适配新的来源格式 | [部署侧连接器](../suliu/ingress.py) → [结构观察](../suliu/model/observations.py) → [来源绑定](../suliu/ingestion.py) | [结构发现](../tests/test_schema_connectors.py)、[接入授权](../tests/test_schema_observations.py) |
| 增加一种计算 | [表达与绑定](../suliu/computation/logic.py) → [关系运算](../suliu/computation/relational.py) → [结果留存](../suliu/materializations.py) | [执行语义](../tests/test_evaluation_engine.py)、[多输出](../tests/test_multi_output.py) |
| 调整分析方法 | [统计方法](../suliu/analysis/methods.py) · [数据画像](../suliu/analysis/profiles.py) · [探索预算](../suliu/analytics_exploration.py) | [画像复用](../tests/test_profiles.py)、[发现的使用与效果](../tests/test_finding_value.py) |
| 对接其他血缘系统 | [内部追溯](../suliu/lineage.py) → [导出映射](../suliu/lineage_export.py) | [去向、字段与授权](../tests/test_lineage_export.py) |
| 暴露新的客户端操作 | [公开能力](../suliu/service_api.py) · [Python](../suliu/client.py) · [MCP](../suliu/mcp_tools.py) · [工作台](../workbench/src) | [能力发现](../tests/test_target_capabilities.py)、[MCP](../tests/test_mcp.py)、[浏览器](../tests/test_catalog_workbench.py) |

仓库提供通用模型和处理机制。企业身份源、连接凭据、备份与运行配置由部署方管理。具体数据域、模型、授权与留存要求由各实例维护。参见[部署与交付](setup.md)和[本地验收](../CONTRIBUTING.md#本地验收)。
