# TASK-004：实现 Model Adapter

## 1. 任务基本信息

- 任务编号：TASK-004
- 所属模块：Model Adapter
- 所属阶段：阶段三
- 优先级：High
- 当前状态：实现与离线回归通过。真实供应商验收因缺少独立 DeepSeek 测试凭据而阻塞。
- 前置依赖：TASK-002 的 `RunContext` 和 Harness 异常类型。与 [TASK-006](../completed/TASK-006-阶段三Tool-Registry.md) 约定模型可见工具描述，与 [TASK-007](../completed/TASK-007-阶段三Tool-Executor.md) 约定调用 ID 与参数映射。

## 2. 任务目标

为 Agent Loop 提供统一的异步模型端口，支持文本答复和工具调用。返回模型能力、结束原因及用量，供阶段四检查上下文窗口、跟踪 Run 预算，供阶段五按任务配置回答、规划或子 Agent 使用的模型。

## 3. 任务执行方案

在 Harness 定义消息、请求、响应和模型能力契约。在 App 实现一个真实供应商适配，优先复用现有 [DeepSeek HTTP 调用](../../../../app/infra/llm/deepseek.py) 的客户端、配置和错误映射。保留 [ReadingChat](../../../../app/modules/reading/contracts.py) 的调用签名与阅读业务错误语义。通过可注入的 Fake Adapter 编排离线响应，真实调用使用独立测试配置。

按最终发送的消息和工具描述计算输入 token。模型声明上下文窗口、工具调用能力与可选的输出上限。计数结果标明精确或估算，响应使用供应商实际用量并保留缺失状态。需要依据总预算继续运行但用量缺失时，由运行策略显式使用标注的估算或停止。

## 4. 执行清单

### 4.1 模型契约

- [x] 定义异步调用和能力查询接口，支持由调用方传入模型配置、结构化消息、当轮工具描述、输出上限和剩余时间。
- [x] 定义消息角色、工具调用 ID、参数对象、工具结果映射、结束原因及输入和输出用量。记录供应商调用 ID 与运行内部 ID 的对应方式。
- [x] 区分文本结束、工具调用、输出截断和无效响应。对供应商返回的非法 JSON 参数给出可识别的错误，避免把它当作空参数发起工具调用。
- [x] 提供针对最终请求的 token 计数或保守估算，包含工具 Schema 和供应商消息封装开销，并公开计数精度及未知能力的行为。

### 4.2 供应商接入与验证

- [x] 将统一请求映射为供应商请求。向 Loop 返回文本、一个或多个调用和用量，允许工具调用响应缺少正文。
- [x] 复用 Harness 错误类型区分超时、限流、连接失败、非法响应和输出截断。保留限流等待提示并传播取消。
- [x] 用 Fake Adapter 编排文本结束、工具调用后继续回答、缺失用量和错误。用 HTTP Mock 验证供应商请求和返回映射。
- [x] 回归 `tests/app/modules/reading/test_reading_qa.py` 和 `tests/architecture/test_harness_boundary.py`。
- [ ] 使用实际启用工具调用的隔离模型验证一轮文本和一轮工具交互，记录模型、配置版本及用量。

## 5. 验收标准

- 真模型与 Fake Adapter 能通过同一个模型入口完成文本回复，以及工具调用、回传对应结果和生成后续回复。
- 工具 Schema 参与输入计数。估算值或缺失用量有明确标识，输出截断与成功结束能被运行层区分。
- 模拟限流、超时、无效参数和取消均得到预期结果，现有阅读问答接口、异常映射及架构边界测试通过。

## 6. 实际修改文件

- [Harness 模型契约](../../../../packages/harness/ai_read_harness/models.py)和[模型异常](../../../../packages/harness/ai_read_harness/exceptions.py)。
- [DeepSeek 适配器与 ReadingChat](../../../../app/infra/llm/deepseek.py)。两条调用路径共用 HTTP 传输，通用适配采用非思考模式，阅读调用继续遵循现有上游设置。
- [模型端口测试](../../../../tests/app/infra/test_model_adapter.py)和[模块设计入口](../../03_技术设计/modules/README.md#model-adapter)。

## 7. 测试结果

2026-12-08 在 `backend` 下运行。Windows，Python 3.13.5，pytest 9.2.0。

```powershell
python -B -c 'import asyncio, pytest; asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); raise SystemExit(pytest.main())' -q -rs -p no:cacheprovider tests
python -m ruff check app/infra/llm/deepseek.py packages/harness/ai_read_harness/models.py packages/harness/ai_read_harness/exceptions.py tests/app/infra/test_model_adapter.py
```

- 后端回归 212 通过、28 跳过，Ruff 检查通过。
- 跳过项需要隔离的 DeepSeek、PostgreSQL 或 Milvus 验收环境，或依赖包含 Redis 的导入集成环境。DeepSeek 跳过原因为未配置 `TEST_DEEPSEEK_API_KEY`。
- 2026-12-08 隔离 PostgreSQL 全量复跑，317 通过、10 跳过。Model Adapter 的 HTTP Mock 和 Fake Adapter 用例通过。实时 DeepSeek 用例仍因未设置 `TEST_DEEPSEEK_API_KEY` 跳过。 [复跑命令](../completed/TASK-007-阶段三Tool-Executor.md#7-测试结果)

## 8. 遗留问题

剩余验收需要启用工具调用的独立 DeepSeek 测试账号。用例仅提交合成文本及本地模拟工具结果。在测试进程设置 `TEST_DEEPSEEK_API_KEY` 后，从 `backend` 运行下列命令，记录模型、测试配置指纹和供应商用量。文本答复及工具交互均通过后归档。

```powershell
python -B -c 'import asyncio, pytest; asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); raise SystemExit(pytest.main())' -q -s -rs -p no:cacheprovider tests/app/infra/test_model_adapter.py -k live_deepseek
```

## 9. 任务完成总结

通用模型契约和 DeepSeek 适配已完成离线验证，Prompt Builder、工具运行时和 Agent Loop 已完成接入。真实供应商验收待取得独立测试凭据后继续。
