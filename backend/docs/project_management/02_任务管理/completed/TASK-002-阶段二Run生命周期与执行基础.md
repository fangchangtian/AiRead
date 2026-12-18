# TASK-002：补齐阶段二 Run 生命周期与执行基础

## 1. 任务基本信息

- 任务编号：TASK-002
- 所属模块：Run Lifecycle
- 所属阶段：阶段二
- 优先级：High
- 当前状态：阶段二实现与隔离 PostgreSQL 验收完成
- 前置依赖：现有 `RunContext`、`RunRunner`、阅读会话与 checkpoint 实现，以及 PostgreSQL 测试环境
- 下游任务：阶段三的 Model Adapter、Prompt Builder、Tool Registry、Tool Executor、Agent Loop 和 Middleware Engine

## 2. 任务目标

让一次 Agent 执行可以通过独立 `run_id` 创建、查询、取消和追踪。持久化 Run 状态、可读取的执行事件和可恢复的步骤状态，为阶段三接入模型及工具提供稳定契约。保留阅读轮次使用 `turn_id` 重试、读取历史和定位引用的行为。

## 3. 任务执行方案

| 子任务 | 当前基础 | 本阶段交付 |
| --- | --- | --- |
| Run 状态机 | `RunRunner` 负责超时和中间件退出，遥测记录执行结果 | 定义 Run 实体、状态、合法转换和持久化接口，以条件更新处理取消与完成等并发竞争。 |
| Agent State | `ReadingState` 保存已完成的阅读轮次 | 定义版本化执行状态，包含当前步骤、待处理工具调用、已提交工具结果和继续执行所需的上下文。 |
| Event System | `RunEvent` 用于运行结束日志 | 为每个 Run 提供可持久化、按序读取的生命周期和步骤事件。定义从游标继续读取的语义。 |
| Checkpoint | 阅读会话通过 PostgreSQL Saver 保存已完成轮次 | 定义 Run 步骤的写入、读取、版本检查和恢复边界。恢复时复用已提交的工具结果，对执行结果未知的调用明确处置规则。 |
| Run API | 阅读接口提供提问与历史查询 | 提供创建、查询、取消及按游标读取事件的接口，定义归属、幂等、终态和错误响应。 |

实施顺序为状态机与持久化 → Agent State 和 checkpoint 契约 → 事件读写 → Run API → 端到端验收。Harness 定义通用执行契约，App 装配认证、HTTP 路由和持久化。阶段三的模型、提示词、工具注册组件可并行开发，阶段二集成使用测试执行器验证。

## 4. 执行清单

### 4.1 Run 状态机

- [x] 确定 `run_id`、`thread_id`、业务请求标识与执行尝试的关系，定义 Run 的归属和持久化字段。
- [x] 定义待执行、运行中、完成、失败、取消和超时状态，列出合法转换及终态规则。
- [x] 实现 Run 存储与原子状态转换，接入执行开始、正常结束、异常、取消与超时的处理路径。
- [x] 验证非法转换、重复提交及并发结束时的结果。

### 4.2 Agent State

- [x] 定义带版本的状态结构，明确步骤标识、工具调用 ID、待执行调用和已提交输出。
- [x] 确定 Run 执行状态与阅读会话历史的存储范围，验证同线程的不同 Run 相互隔离。
- [x] 验证状态序列化、版本校验和旧阅读历史读取。

### 4.3 Event System

- [x] 定义 Run 生命周期和步骤事件结构，包括 `run_id`、序号、类型、时间及所需数据。
- [x] 持久化事件并支持按序及按游标读取。明确状态变化与事件提交的原子性或失败恢复规则。
- [x] 验证并发写入顺序、游标续读、跨用户访问拒绝及状态与终态事件一致。

### 4.4 Checkpoint

- [x] 明确 checkpoint 的线程与 Run 标识、状态版本、步骤边界及恢复入口。
- [x] 实现步骤状态保存与读取，明确写入失败、进程重启及版本不兼容的处理。
- [x] 明确工具调用已发起但结果尚未落盘时的处理。已提交的工具结果可直接复用。能安全重试的调用使用稳定调用 ID，执行结果未知且无法安全重试的调用进入显式失败或待处理状态。
- [x] 从隔离 PostgreSQL 重建执行服务并验证恢复，保留已有阅读轮次恢复测试。

### 4.5 Run API

- [x] 确定创建、查询、取消和事件读取的路径、请求响应及错误码。
- [x] 实现 Run 归属校验和创建幂等。验收同一幂等标识下的相同请求和冲突输入。
- [x] 定义取消请求的确认、实际执行停止和终态之间的关系，覆盖完成与取消同时发生的情况。
- [x] 验证 Run API、持久化状态、事件和 checkpoint 的集成路径。

## 5. 验收标准

- 调用方可创建 Run，按 `run_id` 查询状态、取消可取消的执行，并从最后读取的事件游标继续读取。跨用户请求无法获取 Run、事件或 checkpoint 数据。
- 合法状态转换可持久化。非法转换被拒绝，取消与完成竞争后只保留一个终态，重新读取时状态与终态事件一致。
- 用测试执行器模拟「模型请求工具 → 工具结果提交 → 模型继续」。中断并重启后从已保存步骤恢复，同一调用的已提交结果不会被重复执行。
- 对失败、取消、超时和 checkpoint 写入异常有可复跑用例。既有阅读 API、轮次重放和引用定位用例通过。
- 对阶段三交接 Run、状态、事件及 checkpoint 的接口和错误语义，附测试命令与结果。

## 6. 实际修改文件

- 在 Harness 增加 [Run 状态机](../../../../packages/harness/ai_read_harness/run/lifecycle.py) 和 [Agent State](../../../../packages/harness/ai_read_harness/checkpoints/state.py)。
- 在 App 接入 [Run 存储与事件](../../../../app/modules/runs/repository.py)、[执行器与 checkpoint](../../../../app/modules/runs/execution.py)、[Run API](../../../../app/gateway/routers/runs.py) 及 [阅读执行装配](../../../../app/bootstrap/api.py)。
- 增加 [008 迁移](../../../../migrations/008_agent_runs.sql) 与 [验收测试](../../../../tests/app/modules/runs/test_runs.py)，同步 [接口文档](../../03_技术设计/interfaces/README.md) 和 [迁移与一致性](../../03_技术设计/database/迁移与一致性.md)。

## 7. 测试结果

2026-12-07 在临时回环 PostgreSQL 18 成功应用 000–008 并复跑 008。后端全量测试 199 通过，6 项跳过。跳过项需要真实 Milvus，其中 1 项还需要 Redis。新增测试覆盖重复提交、幂等冲突、越权、事件续读、取消竞争、超时、记录工具结果后的中断恢复、旧尝试写入拒绝、状态版本检查、checkpoint 写入失败和 API 生命周期调度。Ruff 通过，接口文档与 OpenAPI 的 16 个操作一致。

在 `backend` 中，用隔离测试库的 asyncpg URL 设置 `TEST_RUN_POSTGRES_URL`、`TEST_READING_POSTGRES_URL` 和 `TEST_KEYWORD_POSTGRES_URL`，然后在 Windows 上运行以下命令。

```powershell
python -B -c 'import asyncio, pytest; asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); raise SystemExit(pytest.main())' -q -rs -p no:cacheprovider tests
```

## 8. 遗留问题

- 持久化事件当前随 Run 保留，部署环境尚无定期清理或保留期限策略。
- 阶段二使用测试执行器验证工具恢复。阶段三接入真实工具时需要分别定义能否安全重试，并为有副作用的调用处理跨 Run 的业务幂等。
- 已有部署在启用新 Run API 前需应用 008。开发验证使用临时数据库。

## 9. 任务完成总结

Run API 已接通现有阅读工作流，并保持原同步提问路径和阅读历史。状态机、步骤状态、事件和 checkpoint 已在隔离 PostgreSQL 完成验收。

阶段三可以通过 `RunWorker` 注入工作流，通过 `RunExecution.state` 读取步骤状态。执行工具前调用 `prepare_tool` 保存调用意图或取得已有结果，执行后用 `commit_tool` 一次提交结果与下一步。租约到期后由新尝试恢复，旧尝试的写入会被拒绝。结果未知且无法安全重试的调用结束为 `TOOL_OUTCOME_UNKNOWN`。 [调度入口](../../../../app/modules/runs/worker.py) · [执行契约](../../../../app/modules/runs/execution.py)
