# TASK-007：实现 Tool Executor

## 1. 任务基本信息

- 任务编号：TASK-007
- 所属模块：Tool Executor
- 所属阶段：阶段三
- 优先级：High
- 当前状态：已完成，2026-12-08 通过通用 Agent Loop 联调及隔离 PostgreSQL 恢复回归。
- 前置依赖：[TASK-006](TASK-006-阶段三Tool-Registry.md) 的工具视图与调用端口，以及 TASK-002 的 `ToolCall`、`ToolResult` 和 checkpoint 契约。持久化顺序与 [TASK-008](TASK-008-阶段三Agent-Loop.md) 对齐。

## 2. 任务目标

将一条模型生成的工具调用转换为受控的异步执行，统一参数校验、期限、取消及结果分类。通过同一端口运行本地和远端工具。上层可按调用 ID 持久化、复用结果并回传模型。

## 3. 任务执行方案

Executor 使用本轮 Registry 视图准备调用，检查工具、参数及运行约束，生成经过验证的执行意图。Loop 通过阶段二的 Run 执行端口记录意图，取得许可后才调用工具。Executor 返回可序列化的文本或结构化结果，由 Loop 提交 checkpoint 并衔接下一步。优先复用 [现有状态模型](../../../../packages/harness/ai_read_harness/checkpoints/state.py) 和 [RunExecution](../../../../app/modules/runs/execution.py) 的调用关联与恢复语义。

区分调用前拒绝、工具明确失败与调用已发起但结果未知。使用工具级和 Run 剩余时间中较短的期限。仅在可信绑定声明安全重试且符合恢复规则时使用稳定调用 ID 重试，未知结果且不具备安全重试条件时沿用 `TOOL_OUTCOME_UNKNOWN`。

## 4. 执行清单

### 4.1 校验与调用

- [x] 按本轮工具视图解析名称，校验调用 ID 和 JSON 参数。覆盖未知或不可见工具、缺少必填字段和字段类型错误。
- [x] 从可信工具绑定取得安全重试属性。准备调用时生成独立的 JSON 参数快照，供上层记录意图和做恢复比对。
- [x] 提供接受已准备调用的异步执行入口，传播调用 ID、剩余时间及取消。持久化入口每次执行一条工具调用。
- [x] 将文本、结构化输出和明确失败归一化为可序列化结果。工具声明输出 Schema 时按约定校验，并区分 JSON `null` 与无效结果。
- [x] 区分工具超时、Run 超时、父 Run 取消和远端结果未知。取消向外传播，未决结果保留工具意图。

### 4.2 恢复与集成测试

- [x] 用本地异步工具和模拟远端工具验证成功、参数错误、超时、取消及返回不可序列化的结果。
- [x] 通过 `RunExecution` 和现有 Run Worker 验证 checkpoint 顺序。意图写入失败时处理函数未进入，隔离 PostgreSQL 中 Worker 接管后复用已提交结果。
- [x] 模拟有副作用调用在返回前连接中断，验证结果未知且无法安全重试时保留明确的失败原因。对可安全重试调用验证重试沿用原 ID 和参数。
- [x] 验证工具结果能由 Prompt Builder 配对、由 Model Adapter 回填到下一轮，并回归 Run checkpoint 恢复测试。
- [x] 在 TASK-008 接入通用 Agent Loop 后，复验逐轮工具执行和恢复顺序。

## 5. 验收标准

- 本地工具和模拟远端工具走同一执行入口，所有结果及错误都可关联到原调用 ID。
- 未知工具、非法参数、预算截止或预执行拒绝均发生在工具被调用前。工具执行期间的取消能传播给正在等待的调用。
- 已提交结果在恢复后可复用。模拟结果未知时，非安全重试的调用只发起一次并产生 `TOOL_OUTCOME_UNKNOWN`，安全重试使用同一调用身份。

## 6. 实际修改文件

- [Tool Executor](../../../../packages/harness/ai_read_harness/tools/executor.py)、[Tool Registry](../../../../packages/harness/ai_read_harness/tools/registry.py) 和 [工具包入口](../../../../packages/harness/ai_read_harness/tools/__init__.py) 提供执行、期限配置和公开接口。
- [Checkpoint 状态](../../../../packages/harness/ai_read_harness/checkpoints/state.py) 区分工具成功和明确失败，并按 JSON 类型比对恢复意图。[RunExecution](../../../../app/modules/runs/execution.py) 负责意图持久化、结果复用和提交。
- [Executor 单元测试](../../../../tests/harness/test_tool_executor.py)、[Run 执行测试](../../../../tests/app/modules/runs/test_tool_execution.py)、[Worker 恢复回归](../../../../tests/app/modules/runs/test_runs.py) 及 [模型适配端到端模拟](../../../../tests/app/infra/test_model_adapter.py) 覆盖执行和回传链路。

## 7. 测试结果

2026-12-08 使用 Python 3.13.5、pytest 9.2.0。定向回归 53 通过、1 跳过。使用仅监听回环地址的隔离 PostgreSQL 18.3 并设置 `TEST_RUN_POSTGRES_URL` 后跑完整后端测试，291 通过、10 跳过。Run Worker 的 checkpoint 接管和结果复用通过。跳过项需要真实 DeepSeek、Redis、Milvus 或其他业务 PostgreSQL 测试开关。另有一条 Starlette 的既有弃用提示。修改的 Python 文件通过 Ruff。

归档前以同样的隔离 PostgreSQL 条件复跑当前全量后端用例，317 通过、10 跳过。覆盖多工具步骤接管、提交结果复用、未决调用处理和事件顺序。测试结束后已停止临时数据库。

在 `backend` 使用连接到独立 Run 测试数据库的 `TEST_RUN_POSTGRES_URL`，执行以下命令可复跑。

```powershell
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD = '1'
python -B -u -c 'import asyncio, pytest; asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); raise SystemExit(pytest.main())' -p pytest_asyncio.plugin -q -rs -p no:cacheprovider tests
```

## 8. 遗留问题

- 阶段五通过现有工具端口接入真实远端工具。阶段三的远端执行使用模拟实现验收。

## 9. 任务完成总结

`ToolExecutor` 支持基于本轮工具视图的校验与执行。Agent Loop 已通过 `RunExecution.execute_tool(...)` 在现有 Run Worker 内完成意图落盘、执行、结果提交及接管复用。 [模块设计](../../03_技术设计/modules/README.md#tool-executor)
