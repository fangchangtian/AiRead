# 后端模块

| 模块 | 职责与入口 |
| --- | --- |
| Gateway 与 Bootstrap | HTTP DTO、路由、开发认证、错误映射和资源装配。[Gateway](../../../../app/gateway) · [Bootstrap](../../../../app/bootstrap) |
| 书籍与导入 | 管理上传、导入状态与任务。Worker 消费队列，调用书籍索引用例处理解析、切分和入库。[书籍服务](../../../../app/modules/books/service.py) · [索引流程](../../../../app/modules/books/indexing.py) · [Worker](../../../../app/worker/loop.py) |
| 阅读与问答 | 校验书籍和会话归属，编排追问、检索、生成和引用核对，提交可重放轮次。[阅读服务](../../../../app/modules/reading/service.py) · [问答工作流](../../../../app/modules/reading/workflows/grounded_qa.py) |
| Harness | 通用解析、切分、召回融合、运行器和中间件。App 注入外部依赖。[Harness 源码](../../../../packages/harness/ai_read_harness) |

[后端架构](../architecture/Harness与App分层及运行机制设计.md) · [数据模型](../database/数据模型总结.md)

## 业务流程

- [书籍与导入](书籍与导入.md)记录书目上传、导入状态、索引发布与重试。
- [阅读会话与问答](阅读会话与问答.md)记录会话授权、轮次去重、检索证据与引用定位。
- [Run 数据模型与 Context](Run数据模型与Context.md)记录运行标识、持久化模型、步骤状态和运行上下文。

## Model Adapter

- Harness 的 `ModelAdapter` 提供 `capabilities(model)`、`count_input_tokens(request)` 和异步 `complete(request)`。`ModelRequest` 由调用方指定模型、完整消息、当轮工具定义、输出上限和剩余时间。App 注入 HTTP 客户端与服务配置。 [Harness 模型契约](../../../../packages/harness/ai_read_harness/models.py) · [DeepSeek 适配器](../../../../app/infra/llm/deepseek.py)
- Tool Registry 提供 `ModelTool` 的公开名称、说明和输入 Schema。Agent Loop 根据 `run_id`、模型步骤及调用在该轮中的位置生成稳定的内部 `ToolCall.call_id`。`ModelMessage.tool_call_id` 仍引用供应商 ID，每组结果紧跟对应的 assistant 消息。 [checkpoint 定义](../../../../packages/harness/ai_read_harness/checkpoints/state.py) · [DeepSeek 工具调用](https://api-docs.deepseek.com/guides/tool_calls/)
- DeepSeek 通用调用采用非思考模式。工具或对话携带工具结果时要求已知工具能力，自定义端点可注入模型能力配置。输入计数是包含工具 Schema 和封装余量的估算，输出预留由运行层单独计入预算。实际用量缺失时保留 `None`，输出截断返回 `length` 和可用用量，截断的调用不会进入执行层。 [模型能力](https://api-docs.deepseek.com/quick_start/pricing/) · [思考模式](https://api-docs.deepseek.com/guides/thinking_mode/)

## Prompt Builder

- 每次调用模型前传入 `PromptInput` 和本轮 `PromptContext`。默认上下文可直接传入完整历史，后续策略可选取新的历史视图、摘要和引用资料。`build_prompt` 返回独立的 `ModelRequest`，编排层用最终请求调用 `count_input_tokens` 并计入 `max_output_tokens`。 [组装入口](../../../../packages/harness/ai_read_harness/prompts/builder.py)
- 消息顺序为系统指令、选中历史、当前用户问题和本轮已完成的工具交互。含摘要或资料时，当前用户消息使用同一个 JSON 对象携带 `question`、`history_summary` 和 `references`，资料条目可携带 `source_id`、`citation_id` 和 `citation_metadata`。工具结果沿用 `tool` 角色，供应商调用 ID 在各自调用组内配对，历史裁剪按完整组处理。 [模型请求契约](../../../../packages/harness/ai_read_harness/models.py)

## Tool Registry

- App 将本地工具或外部来源装配成 `ToolBinding`，通过 `ToolRegistry.register(*bindings)` 批量注册。模型公开名为 `source__name`，两段以字母或数字开头，允许字母、数字、连字符和单下划线，整体最多 64 个字符且区分大小写。外部原名由 App 的异步 handler 保留，模型名称原样用于 `resolve(name)`。冲突拒绝整批注册，重试能力默认关闭，由可信绑定声明。 [注册与绑定](../../../../packages/harness/ai_read_harness/tools/registry.py)
- App 明确传入本轮授权名单，调用 `view(run_context, allowed_names=...)` 捕获工具视图。空名单表示本轮没有工具。Loop 将 `view.model_tools()` 传给 Prompt Builder，并将同一份 `view` 用于解析模型调用。子运行由 App 单独计算授权名单。添加工具或切换到重新装配的 Registry 后，新视图使用新配置，已经发给模型的视图保留原绑定。
- 注册阶段使用 JSON Schema Draft 2020-12 元 Schema 校验定义。输入需显式声明 `type: object`，输出 Schema 可选。Executor 可复用 `binding.validate_arguments(...)` 和 `binding.validate_output(...)`，支持本地引用，引用解析只使用内存中的 Schema 资源，`format` 保留为注解。未能解析的引用在实例校验时报告定义错误。异步 handler 接收 checkpoint `ToolCall` 和 `RunContext`，执行、期限和持久化由后续组件编排。 [调用状态](../../../../packages/harness/ai_read_harness/checkpoints/state.py)

## Tool Executor

- 用 Prompt Builder 当轮使用的 `ToolView` 创建 `ToolExecutor(view, default_timeout_seconds=...)`。在 worker 中通过 `RunExecution.execute_tool(...)` 提交调用。该入口校验参数、落盘意图、调用 handler、提交结果，并在恢复时复用已提交结果。`ToolBinding.timeout_seconds` 可配置单个工具的时限，handler 接收工具与 Run 两个期限中较早的截止时间。 [执行器](../../../../packages/harness/ai_read_harness/tools/executor.py) · [持久化执行入口](../../../../app/modules/runs/execution.py)
- `ToolResult.output` 保存 JSON 值，`error_code` 区分明确工具失败或无效输出。handler 用 `ToolExecutionError` 表示已确认的失败。`ToolTimedOut` 和 `ToolOutcomeUnknown` 保留未决意图，恢复时仅允许可信绑定声明安全重试且调用身份、参数和重试策略保持一致的调用重发。父 Run 取消向外传播，Run 自身截止保留 `EXECUTION_TIMEOUT`。 [结果契约](../../../../packages/harness/ai_read_harness/checkpoints/state.py)
- Agent Loop 以内部调用 ID 持久化结果，使用对应供应商 ID 构造 `tool` 角色消息。文本和结构化结果统一写入 JSON `output`，明确失败写入 `error_code`。

## Agent Loop

- Harness 的 `AgentLoop.step(...)` 推进一个模型步骤，或完成从 checkpoint 恢复的模型决策。返回 `continue` 或 `completed`，另附模型步骤、已知用量和缺失用量步数。`run(...)` 连续推进到终态。App 在工作流回调内调用 `RunExecution.run_agent(...)`，传入独立的输入、工具名单与预算。调用方按 `config_version` 固定此次运行的模型和工具配置，同一执行尝试由一个调用方顺序推进。 [Loop](../../../../packages/harness/ai_read_harness/runtime/loop.py) · [App 执行入口](../../../../app/modules/runs/execution.py)
- 每个模型步骤捕获当轮工具视图，以 `SelectContext` 选取历史、摘要和资料，组装请求并运行 `BeforeModel`，然后校验最终请求的输入与输出预留。单次上下文窗口和累计 Run 预算分别计量。配置 Run 总预算时，缺少实际总量且无法从已报告的输入和输出求和，以 `AGENT_USAGE_UNKNOWN` 停止。达到模型步骤上限或用尽总预算时停止发起工具调用。模型调用超时、Run 截止、取消和租约丢失沿用 App 的尝试边界。
- 既有 checkpoint 的 `context.agent_loop` 保存版本化模型决策、累计用量和已完成的工具对话。模型决策先保存，再逐条验证并提交工具意图与结果。`BeforeTool` 仅更新参数，恢复已保存的意图时复用该参数。恢复时比较当轮工具描述，跳过已提交的结果，并使用原供应商 ID 组装下一轮。旧 checkpoint 的外层格式与阅读工作流兼容；未知 Agent Loop 子版本报告 `INVALID_RUN_CHECKPOINT`。 [Worker 恢复用例](../../../../tests/app/modules/runs/test_runs.py)

## Middleware Engine

- App 通过 `RunRunner(engine=MiddlewareEngine(...))` 为同一执行尝试装配模型、工具和结束钩子。直接驱动 `AgentLoop.step(...)` 的调用方可在执行对象上提供 `middleware`。原有 `RunMiddleware` 继续负责资源生命周期，按进入的反序退出。兼容旧的单个 `BeforeModel` 和 `BeforeTool`，它们先于引擎中同阶段的策略。 [钩子契约](../../../../packages/harness/ai_read_harness/middleware/engine.py)
- 异步前置策略按注册顺序执行，返回更新后的 `ModelRequest` 或工具参数对象，也可抛出 `MiddlewareRejected` 停止调用。模型与当轮工具名单固定，模型调用前重新验证和计量最终请求。工具身份固定，策略之后校验参数并保存意图。恢复时沿用已保存意图的参数，直接复用已提交的结果时跳过工具钩子。 [Loop 调用边界](../../../../packages/harness/ai_read_harness/runtime/loop.py)
- 后置观察按注册反序同步执行。每个观察者拿到独立的结果快照或错误类别和代码，回调应快速返回。拒绝、参数或预算校验失败、运行中取消都可在对应调用边界观察。工具明确失败可从 `ToolResult.error_code` 读取。观察回调自身的异常写入日志，主流程保留原结果或错误。
- `RunAttemptExecutor` 在运行级资源退出后、写入数据库终态前发送一次 `RunObservation`，包含尝试编号、结果、checkpoint 已记录的用量和终止原因。该观察表示本次进程内执行结果。失去租约或外部取消时仍会上报尝试退出，持久化事件由原 Run 流程管理。子运行由装配方传入可选 `parent_run_id`。 [App 尝试边界](../../../../app/modules/runs/execution.py)
