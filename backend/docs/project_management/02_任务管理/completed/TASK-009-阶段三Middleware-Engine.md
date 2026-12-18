# TASK-009：实现 Middleware Engine

## 1. 任务基本信息

- 任务编号：TASK-009
- 所属模块：Middleware Engine
- 所属阶段：阶段三
- 优先级：High
- 当前状态：2026-12-08 实现与隔离 PostgreSQL 回归完成。
- 前置依赖：现有 `RunMiddleware` 和 `RunRunner`。[TASK-008](../completed/TASK-008-阶段三Agent-Loop.md) 已接入 `BeforeModel` 和 `BeforeTool` 前置钩子，分别位于最终预算校验和工具意图落盘之前。单元实现可用测试回调验证。

## 2. 任务目标

提供可组合的运行、模型和工具钩子。阶段四可在发送模型请求前选择或压缩上下文，并检查预算。阶段五可在工具调用边界施加策略，按 `run_id`、步骤或调用 ID 观察父子运行与工具结果。

## 3. 任务执行方案

保留 [RunMiddleware](../../../../packages/harness/ai_read_harness/middleware/__init__.py) 的异步上下文管理器契约和 [RunRunner](../../../../packages/harness/ai_read_harness/runtime/runner.py) 的资源退出行为。扩展模型调用前后、工具调用前后和运行结束钩子，明确输入、返回结果、错误、调用 ID 和用量的可见范围。

前置策略通过显式返回值更新本轮输入或停止调用。工具调用前钩子在最终参数校验及意图落盘之前生效，模型调用前钩子在最终请求预算校验之前生效。后置观察钩子读取不可变结果视图。主流程错误优先保留，观察钩子失败通过既有日志或 Trace 入口记录。

## 4. 执行清单

### 4.1 钩子契约与生命周期

- [x] 定义模型、工具和 Run 结束的结构化上下文与观察结果，保留步骤、尝试编号、父 Run 和两种工具调用 ID。
- [x] 前置钩子按注册顺序执行，后置观察和运行资源清理按反序执行。调用短路仍会发送对应的失败观察。
- [x] 约定策略修改、拒绝、调用失败、超时和取消。观察者使用独立快照，观察异常记入日志，保持原有结果和错误分类。
- [x] 在执行尝试边界触发一次结束观察。同一 Run 的租约接管分别记录旧尝试退出和新尝试完成，观察发生在持久化终态前。

### 4.2 模型与工具链路接入

- [x] 接入 Agent Loop 和工具调用边界。模型请求在策略之后重新计数，工具参数在策略之后校验，拒绝发生在工具意图落盘前。
- [x] 在第二轮注入带来源的资料，用模拟模型适配器验证收到的请求、输出预留和调用次数，并验证预算不足时第二轮未发送。
- [x] 验证工具拒绝、Schema 校验失败和策略抛错都未进入处理函数，工具调用过程中断后仍能按调用 ID 关联观察。
- [x] 通过现有运行时逆序退出、内部超时和新增加的异常、取消、租约接管及父子运行观察回归。

## 5. 验收标准

- 开发者可通过注册钩子改变下一轮模型请求，并在预算校验或工具策略拒绝时阻止相应操作。
- 顺序、短路、清理和错误传播符合契约。工具或模型失败时保留原始失败类别，异步取消可继续向外层传播。
- 运行结束时可读取结果、用量和终止原因，包含可定位到运行尝试的关联信息。现有 `RunMiddleware` 使用方和逆序退出测试通过。

## 6. 实际修改文件

- [Middleware Engine](../../../../packages/harness/ai_read_harness/middleware/engine.py) 与 [导出入口](../../../../packages/harness/ai_read_harness/middleware/__init__.py)。
- [Agent Loop](../../../../packages/harness/ai_read_harness/runtime/loop.py)、[RunRunner](../../../../packages/harness/ai_read_harness/runtime/runner.py)、[RunContext](../../../../packages/harness/ai_read_harness/run/context.py) 和 [App 执行尝试](../../../../app/modules/runs/execution.py)。
- [Agent Loop 与钩子回归](../../../../tests/app/modules/runs/test_agent_loop.py)、[持久化 Worker 接管回归](../../../../tests/app/modules/runs/test_runs.py) 和 [模块契约](../../03_技术设计/modules/README.md#middleware-engine)。

## 7. 测试结果

2026-12-08 使用 Python 3.13.5、pytest 9.2.0 和本机隔离 PostgreSQL 18.3。后端全量回归 317 通过、10 跳过，包含 10 个新增测试用例及扩展后的真实 Worker 接管用例。Ruff 检查通过。Starlette 报告一条既有弃用提示。

在 `backend` 目录将 `TEST_RUN_POSTGRES_URL` 指向隔离 PostgreSQL 后执行以下命令。跳过项依赖真实 DeepSeek、Milvus、Redis 或其他业务集成配置。

```powershell
python -m pytest -q -rs -p no:cacheprovider -o faulthandler_timeout=25
```

## 8. 遗留问题

- 阶段四装配实际上下文策略。阶段五由调度方传递父 Run ID，并按运行配置注册工具策略与观察回调。

## 9. 任务完成总结

Worker 通过 `RunRunner(engine=MiddlewareEngine(...))` 装配策略及观察回调，现有阅读工作流可以继续沿用 `RunMiddleware`。测试确认了最终请求预算、工具意图写入边界、取消传播和按执行尝试的结果关联。
