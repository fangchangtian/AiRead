# Agent 循环与执行恢复

## 一步 Agent 如何运行

`RunExecution.run_agent` 接收 `AgentLoop`、`PromptInput`、`AgentLimits` 和工具允许名单。传入 `graph_saver` 会启用 LangGraph。默认由 Python 循环重复运行 `step`，直到得到最终答复或因预算等异常停止。每个 Agent step 从一次模型调用开始。模型可在这一步返回多条工具调用，Harness 按顺序结算，再把同批调用和结果写进下一次模型调用的历史。 [AgentLoop](../../packages/harness/ai_read_harness/runtime/loop.py) · [App 执行入口](../../app/modules/runs/execution.py)

```mermaid
flowchart TD
    C["选择历史和参考资料"] --> R["构造请求并应用模型策略"]
    R --> B["检查模型能力 上下文 预算和截止时间"]
    B --> M["调用模型并统计用量"]
    M -->|最终答复| F["返回 AgentStep"]
    M -->|工具调用| P["保存决策并校验工具参数"]
    P --> I["保存调用意图"]
    I --> T["调用 handler 并保存结果"]
    T --> H["结算当前批次并追加消息"]
    H --> C
```

`build_prompt` 依次放入系统指令、选中的历史、当前用户问题、本轮工具消息。存在历史摘要或参考资料时，当前用户消息使用 JSON 装载问题和参考数据。调用宿主可提供 `select_context` 动态选取上下文。`ModelRequest` 校验工具调用与 tool 消息的次序及 ID 配对。App 的 DeepSeek 适配器负责将模型协议转换为供应商请求。 [Prompt 构造](../../packages/harness/ai_read_harness/prompts/builder.py) · [模型契约](../../packages/harness/ai_read_harness/models.py) · [DeepSeek 适配器](../../app/infra/llm/deepseek.py)

模型中间件运行后，`AgentLoop` 校验最终请求、检查模型能力，然后把估算输入和请求预留的输出相加，核对上下文窗口与剩余总 token 预算。响应返回后再统计上游实际用量。启用总 token 预算时，模型缺少可用用量会触发 `AGENT_USAGE_UNKNOWN`。达到步数限制、用量超预算或返回长度截断分别触发对应的停止原因。单次模型调用也受自身超时和 Run 剩余时间约束。 [预算检查](../../packages/harness/ai_read_harness/runtime/loop.py)

## 工具从注册到提交

`ToolBinding` 描述公开名称、JSON Schema、handler、超时和 `retry_safe`。宿主注册工具后，以当前 `RunContext` 和允许名单创建 `ToolView`。候选工具的声明随模型请求发送，执行时仍须经同一视图解析和验证。调用前保存的是策略处理并经过校验的有效参数，重放沿用已保存的参数。 [工具注册](../../packages/harness/ai_read_harness/tools/registry.py) · [工具执行](../../packages/harness/ai_read_harness/tools/executor.py)

| 中断时持久状态 | 接管行为 |
| --- | --- |
| 模型决策已保存，工具尚未准备 | 从同一决策开始准备后续调用。 |
| 工具结果已经保存 | 使用稳定调用 ID 取回结果，避免再次执行 handler。 |
| 只保存了 `pending_tool`，绑定声明可安全重试 | 复用已记录的意图和有效参数再次尝试。 |
| 只保存了 `pending_tool`，实际副作用无法确认且绑定未声明可安全重试 | 抛出 `ToolOutcomeUnknown`。 |

工具调用 ID 由 Run ID、步骤号和批次内序号派生，模型提供的 ID 则用于配对供应商消息。工具超时及未知异常可能使外部调用结果不确定。重试能力取决于 handler 与下游系统的副作用设计。 [调用解析](../../packages/harness/ai_read_harness/runtime/loop.py) · [意图和结果提交](../../app/modules/runs/execution.py)

## 三种持久状态

| 状态 | 位置 | 保存的数据 |
| --- | --- | --- |
| 阅读历史 | `ReadingCheckpoints`，键为 `reading:<session_id>` | 版本化的已完成阅读轮次，包含回答和引用信息。 |
| Run checkpoint | PostgreSQL `agent_runs.checkpoint` 与 `checkpoint_revision` | `AgentState` 的工作流步骤、上下文、待结算工具和已保存结果。Python Agent 路径还把循环进度保存在上下文中。 |
| LangGraph checkpoint | 传入的 saver，键为 `agent:<run_id>` | 图节点进度、输入指纹、当前决策和该批工具的汇总结果。工具意图和结果仍经过 App 的 Run checkpoint。 |

LangGraph 路径复用 AgentLoop 的模型决策与工具调用能力。图从 `model` 进入 `tool`，同批调用结算后由 `commit_turn` 写入消息历史再回到 `model`。它以同步持久化模式存储图状态，结合输入指纹检验 Prompt、允许工具名单、预算和配置版本是否相同。生产适配器 `RunGraphSaver` 写图前检查绑定的 Run、attempt、租约和取消标记。已有图状态要求继续用原执行后端。 [图驱动](../../packages/harness/ai_read_harness/runtime/graph.py) · [图 Saver](../../app/infra/checkpointer/run_saver.py) · [阅读历史](../../app/modules/reading/state.py) · [AgentState](../../packages/harness/ai_read_harness/checkpoints/state.py)

图流式事件带有 `generation` 与 `step`，片段还带 `part`、`offset` 和文本。中断后重新生成会有新的 generation。客户端可按 generation 管理草稿，并以 Run 完成后的结果为准。 [流式事件产生位置](../../packages/harness/ai_read_harness/runtime/graph.py) · [草稿恢复测试](../../tests/app/modules/runs/test_agent_loop.py)

## 中间件和可观测性

Run 级上下文由 `RunRunner` 按注册顺序进入，退出时由 `AsyncExitStack` 逆序清理。通用 Agent 的 `MiddlewareEngine` 对模型和工具先运行策略、再调用目标、最后逆序通知观察者。观察者收到独立副本，观察失败会记录日志。Attempt 执行器还可报告最终结果、失败类别及 Agent 用量。阅读运行默认通过 App 注册的 `telemetry` 中间件关联运行日志。 [RunRunner](../../packages/harness/ai_read_harness/runtime/runner.py) · [调用钩子](../../packages/harness/ai_read_harness/middleware/engine.py) · [中间件装配](../../app/bootstrap/registry.py)
