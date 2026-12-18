# TASK-008：实现 Agent Loop

## 1. 任务基本信息

- 任务编号：TASK-008
- 所属模块：Agent Loop
- 所属阶段：阶段三
- 优先级：High
- 当前状态：2026-12-08 实现与隔离 PostgreSQL 验收完成。
- 前置依赖：[TASK-002](TASK-002-阶段二Run生命周期与执行基础.md) 的生命周期与 checkpoint，[TASK-003](../todo/TASK-003-Run调度独立化与可靠投递.md) 的执行尝试和租约边界，TASK-004 至 TASK-007 的组件接口。模型与工具前置钩子供 [TASK-009](TASK-009-阶段三Middleware-Engine.md) 接入。

## 2. 任务目标

实现可单步驱动、有资源上限的 Agent 执行闭环。每一步构建一次模型请求，持久化模型决策并按序处理该轮工具，再进入后续步骤或终态。阶段四可替换逐轮上下文策略，阶段五可通过单步或完整运行入口驱动任务和子 Agent。

## 3. 任务执行方案

在 Harness 实现通用循环，复用 [RunRunner](../../../../packages/harness/ai_read_harness/runtime/runner.py) 作为运行级外层。App 通过 [RunAttemptExecutor 和 RunExecution](../../../../app/modules/runs/execution.py) 装配持久化、取消与租约检查。用独立测试工作流接入真实执行入口，现有阅读工作流继续验证原有历史和引用行为。

单步开始时读取持久化状态或本次运行初始状态。每次发模型请求前依次生成当轮工具视图、选取上下文、组装请求并执行调用前策略，最后对将要发送的请求进行预算校验。模型返回多个工具调用时保存完整决策，并按当前单一 `pending_tool` 的约束逐个提交工具意图和结果。

## 4. 执行清单

### 4.1 循环与资源边界

- [x] 定义单步和完整运行入口，以及继续、正常结束和异常终止的返回契约。使外部驱动可以检查结果后再决定是否推进。
- [x] 定义每个 Run 独立的步骤、历史、用量、待处理调用和终止原因。以 `context.agent_loop` 的独立版本保存状态，原有 checkpoint 外层格式保持兼容。
- [x] 串联工具视图、上下文策略、Prompt Builder、调用前钩子和 Model Adapter。工具和模型调用的最终校验位于钩子之后。
- [x] 区分请求上下文窗口与 Run 总预算。每轮校验输入及输出预留，按实际用量结算总预算。启用总预算且实际用量不可计算时，以 `AGENT_USAGE_UNKNOWN` 停止。
- [x] 检查最大步数、运行截止、取消和租约丢失。运行上限进入 `failed` 并保留错误码，超时进入 `timed_out`，取消进入 `cancelled`，旧尝试失去租约后退出，由接管流程重试。

### 4.2 步骤持久化与集成

- [x] 先保存模型决策及调用顺序，以运行 ID、步骤和顺序重建稳定的内部调用 ID。逐条保存工具意图、执行、提交结果，再推进下一调用或下一轮。
- [x] 从已保存的模型决策和工具结果恢复。验证多工具步骤在首个结果已提交后中断时，从下一条未完成调用继续。
- [x] 覆盖结果未知、checkpoint 写失败以及旧尝试失去租约。拒绝旧尝试的迟到提交，并阻止无有效租约的执行发起新步骤。
- [x] 用 Fake Adapter 验证纯文本、多轮工具、第二轮替换上下文、两层预算和取消。用测试调度器逐步驱动运行，并创建独立子运行验证历史、工具范围和预算隔离。
- [x] 经既有 Run Worker 执行测试工作流，在隔离 PostgreSQL 上验证恢复与事件顺序。通过 Run 模块、阅读问答和 Harness 架构回归。

## 5. 验收标准

- 同一 Loop 支持直接答复、工具调用后回答和同轮多个工具顺序执行，第二轮请求可采用替换后的上下文策略。
- 发起模型调用前能阻止超窗请求。预算或步数耗尽、超时、取消和租约丢失后停止推进，并得到约定的结果或状态。
- 在模型决策已保存、部分工具结果已提交的边界重启后可继续推进，已提交调用保持原执行次数。既有 Run API 与阅读问答回归通过。
- 外部测试调度器能单步推进和调用独立子运行，两个运行的历史、工具范围与用量互相隔离。

## 6. 实际修改文件

- [Agent Loop](../../../../packages/harness/ai_read_harness/runtime/loop.py) 和 [前置钩子定义](../../../../packages/harness/ai_read_harness/middleware/__init__.py)。
- [RunExecution 装配入口](../../../../app/modules/runs/execution.py)。
- [Agent Loop 测试](../../../../tests/app/modules/runs/test_agent_loop.py) 和 [PostgreSQL Worker 恢复测试](../../../../tests/app/modules/runs/test_runs.py)。
- [模块契约及使用说明](../../03_技术设计/modules/README.md#agent-loop)。

## 7. 测试结果

2026-12-08 使用 Python 3.13.5、pytest 9.2.0 和隔离 PostgreSQL 18.3。全量后端回归 307 通过、10 跳过，含新增的 15 个 Loop 用例及 1 个真实数据库 Worker 接管用例。接管前只执行首个工具，接管后只执行第二个工具，模型决策保持一次，旧尝试的迟到写入被拒绝，事件序号连续。Ruff 检查通过。

在 `backend` 目录将 `TEST_RUN_POSTGRES_URL` 指向隔离的 PostgreSQL 数据库后复测。跳过项依赖真实 DeepSeek、Milvus、Redis 或其他业务 PostgreSQL 测试配置。Starlette 报告既有弃用提示。

```powershell
python -m pytest -q -rs -p no:cacheprovider -o faulthandler_timeout=20
```

## 8. 遗留问题

- [TASK-009](TASK-009-阶段三Middleware-Engine.md) 已接入钩子组合、调用后观察和运行结束语义。阶段四替换 `SelectContext`，阶段五在独立 Run 中装配模型、工具名单和预算。

## 9. 任务完成总结

通用 Loop 已能通过现有 Worker 单步推进并在多工具步骤中恢复。阅读问答继续走原有工作流。验收工作流通过 `RunExecution.run_agent(...)` 接入新循环，保持现有 Run API 契约。
