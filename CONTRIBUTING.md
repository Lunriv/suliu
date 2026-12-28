# 参与溯流

建议先阅读[架构与接入入口](README.md)和相关模块的契约。复现问题时请提供版本、最小的合成输入、期望结果和实际结果。请移除账号、真实地址、令牌、私有数据及授权材料。

## 提交改动

- 同一能力的 HTTP、Python、MCP 和工作台入口应共用服务端判断。公开参数、工具名或配置发生改变时，同步更新示例、测试及变更记录。
- 模型、语义和授权由数据域声明。部署适配、企业连接配置及实例数据保留在平台仓库以外。
- 修复缺陷时提供覆盖原问题的回归测试。数据库结构的变化使用新迁移，保留已发布脚本及其顺序。
- 合并请求说明动机、行为变化、验证环境和未覆盖项。贡献的代码需有权按本仓库的 Apache-2.0 许可提供。

自动检查会构建工作台并运行无需外部实例的基础测试。数据库、对象存储、浏览器及真实交付链路需在隔离环境中另行复验。

## 本地验收

仅在源码目录运行。完整复验需要隔离 PostgreSQL、独立的 MinIO 测试版本桶和 Playwright 匹配的 Chromium。测试实际创建并删除数据库和对象。不要使用运行实例的账号、库或桶。

1. 设置 `SULIU_TEST_ADMIN_DSN` 指向具有建库权限的隔离管理库。每个测试新建空库，恢复用例另建副本，完成后清理。完整向量复验还需要该实例已安装 pgvector，测试账号可在自己的临时库中启用扩展。
2. 设置 `SULIU_TEST_FILES`，格式同 `SULIU_FILES`。测试专用桶应独立开启版本控制，具备写入、读取、列举版本和删除指定版本权限。
3. 用以下命令准备锁定依赖和前端。若已有对应的 Playwright 浏览器缓存，可省略浏览器安装步骤。

```sh
uv sync --locked --python 3.12 --extra files
npm --prefix workbench ci --ignore-scripts
npm --prefix workbench run build
npm --prefix workbench exec -- playwright install chromium
uv run --no-sync python -m pytest -q -rs
```

只检查无需数据库的部分时可运行 `uv run --no-sync python -m pytest -q tests/test_api.py tests/test_model.py tests/test_computation.py`。完整验收应核对收集清单、通过数和跳过原因，缺少依赖或跳过任何必要项不能算全量通过。

**复验入口**

- [逐轮迁移](tests/test_computation_upgrade.py)、[多端依赖和披露](tests/test_multi_output.py)、[受控再汇总](tests/test_components.py)、[虚拟读取与原卷续领](tests/test_virtual_files.py)、[结果与共享副本](tests/test_reference_adoption.py) 分别验证登记历史、计算、实发与留存的边界。

- [交付包](tests/test_release.py) 在独立目录核对迁移、清单和静态资源。[PostgreSQL](tests/test_postgres.py) 覆盖事务回滚、超时、连接池和真实服务重启。
- [工作台](tests/test_joint.py) 对已公开样本做跨域、精度、权限、发送与重启复验。构建指纹覆盖后端、迁移、前后端依赖声明与锁、前端构建结果。测试数据一经公开仅用于回归，无法补作开发前独立封存证据。
- [内容修订](tests/test_revision_adoption.py)、[历史读取](tests/test_history.py)、[质量](tests/test_judgments.py) 和 [关系判定](tests/test_combination.py) 按不同域、主体和用途检验依据与可见范围。
- [正式供应](tests/test_supply_joint.py)、[撤回](tests/test_withdrawal.py)、[文件](tests/test_files.py) 和 [生命周期](tests/test_lifecycle.py) 核对在途交接、实发与未决、停止供应、物理退出和离线恢复。
