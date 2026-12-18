# Run 与 Agent 执行状态

## RunStatus 管理一次后台运行

Run 从提交到结算的生命周期保存在 PostgreSQL 的 `agent_runs.status`。Harness 定义转换规则，App 的仓库负责落库、领取、取消和追加事件。 [状态枚举](../../packages/harness/ai_read_harness/run/models.py) · [转换校验](../../packages/harness/ai_read_harness/run/lifecycle.py) · [Run 仓库](../../app/modules/runs/repository.py)

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running
    queued --> cancelled
    running --> completed
    running --> failed
    running --> timed_out
    running --> cancelled
```

| 状态 | 职责 |
| --- | --- |
| `queued` | 已接受提交，等待 Worker 领取。排队时可以直接取消。 |
| `running` | 已被调度。当前尝试由 `attempt` 和 `lease_until` 标识。租约到期后，新的 Worker 可以接管。状态仍为 `running`，正常接管增加尝试次数并记录 `resumed` 事件。 |
| `completed` | 工作流成功结束，保存业务结果 `result`。 |
| `failed` | 工作流失败，使用 `error_code` 区分错误，如配置变更或执行尝试耗尽。 |
| `timed_out` | 工作流达到执行时限。 |
| `cancelled` | 取消已结算。运行中的取消会先写入 `cancel_requested_at`，由 Worker 协作停止或在租约已过期时结算。 |

`completed`、`failed`、`timed_out` 和 `cancelled` 是终态。结算时写入 `finished_at` 并清除租约。取消请求、租约和尝试编号共同控制谁可以继续写入。同一个 `run_id` 可以经过多个尝试，只有当前持有有效租约的尝试能更新 checkpoint 或结算 Run。 [领取与取消](../../app/modules/runs/repository.py#L137) · [租约检查与结算](../../app/modules/runs/repository.py#L291)

Redis 调度模式还会使用 `agent_run_outbox`。其中 `generation` 关联当前尝试，`available_at` 表示投递时间，`published_at` 表示已发出调度通知。已发通知仍需 Worker 成功领取，实际执行状态继续看 `agent_runs.status`。 [Outbox 修复规则](../../app/modules/runs/repository.py#L165) · [投递实现](../../app/modules/runs/outbox.py)

## AgentState 保存 Run 从哪里恢复

`AgentState` 是版本化的持久快照。Run 创建时写入初始值，`RunExecution` 领取后校验并加载它。仓库用独立的 `checkpoint_revision` 检查写入版本，成功写入后增加 revision 并追加 checkpoint 事件。 [AgentState 定义](../../packages/harness/ai_read_harness/checkpoints/state.py#L72) · [状态加载](../../app/modules/runs/execution.py#L33) · [Checkpoint 写入](../../app/modules/runs/repository.py#L244)

| 字段 | 职责 |
| --- | --- |
| `version` | 快照结构版本，当前为 `1`，用于恢复时校验兼容性。 |
| `step` | 工作流保存的步骤名，初始为 `start`。普通阅读 Run 可标记为 `reading_turn`，Python Agent 循环会记录模型决策和工具结算等步骤。 |
| `context` | 工作流自己的 JSON 恢复数据。Python Agent 将循环进度保存在 `agent_loop`，图路径在这里记录 `graph_backend`。 |
| `pending_tool` | 一条已记录意图、结果待结算的工具调用，包含稳定调用 ID、参数和安全重试标记。 |
| `tool_results` | 已结算的工具结果，恢复时可按调用 ID 重放，复用成功输出或已记录的工具错误。 |

工具调用先写入 `pending_tool`，再实际执行。结算时将工具结果和下一步骤一起保存，并清空 `pending_tool`。如果恢复时发现调用意图已保存，但结果仍未知，只有标记为 `retry_safe` 的同一调用可以再次执行。其他情况报告 `ToolOutcomeUnknown`，避免重复触发副作用。 [工具结果重放与结算](../../app/modules/runs/execution.py#L92) · [工具调用合同](../../packages/harness/ai_read_harness/checkpoints/state.py#L41)

## Python 循环与 LangGraph 的进度

| 模型 | 保存内容 | 职责 |
| --- | --- | --- |
| `_Progress` | 版本、模型调用步数、Token 用量、模型消息历史、待结算决策、答案、停止原因 | 描述 Agent 循环积累的进度。Python 路径序列化到 `AgentState.context.agent_loop`，图路径序列化到 `GraphState.progress`。 |
| `GraphState` | `input_version`、`progress`、当前批次的 `results` | 在 LangGraph 节点间传递并保存进度。恢复时校验输入和配置指纹，当前批次结果用于提交模型消息。 |
| `AgentStep` | `continue` 或 `completed`，以及答案和用量 | 向调用方报告一次 Agent 步进后是否已有最终答案。外层 Run 仍由工作流执行器结算。 |
| `RunContext` | 线程、Run ID、截止时间、配置版本、可选尝试编号和父 Run ID | 在当前执行中传递标识与时间预算。跨重启的快照由 `AgentState` 或图 checkpoint 负责。 |

[Python 循环](../../packages/harness/ai_read_harness/runtime/loop.py) · [图状态](../../packages/harness/ai_read_harness/runtime/graph.py) · [RunContext](../../packages/harness/ai_read_harness/run/context.py)

LangGraph 路径从 `model` 进入 `tool`，当前批次的调用全部结算后，通过 `commit_turn` 追加模型与工具消息，再回到 `model`。工具调用继续复用 `AgentState` 的意图和结果记录。图快照按 `agent:{run_id}` 保存，恢复沿用原执行后端。这里的消息历史用于同一次 Agent 执行，阅读会话历史仍按 `reading:{session_id}` 保存。当前阅读 Worker 可以按配置启用补充检索 Agent，调用时使用 Python 路径。宿主传入 `graph_saver` 时才使用图执行。 [图节点与保存](../../packages/harness/ai_read_harness/runtime/graph.py#L108) · [执行后端选择](../../app/modules/runs/execution.py#L67) · [图 Saver](../../app/infra/checkpointer/run_saver.py) · [阅读 Agent 调用](../../app/modules/reading/workflows/agent_qa.py#L96)

## 事件、观测结果和接口状态

- `agent_run_events` 记录 `queued`、`running`、`resumed`、`cancel_requested`、`checkpoint_saved` 和终态等事件。按 Run 内的 `sequence` 递增，HTTP 分页和 SSE 可以从该序号恢复读取。看当前状态用 Run 快照，追查何时发生用事件。
- 图路径在模型适配器支持流式输出时可以产生 `answer_delta` 和 `answer_end`。目前阅读前端消费事件用于跟踪运行，显示的最终答复来自完成的 Run 快照。
- Harness 的 `RunEvent.outcome` 用于结构化日志，使用 `completed`、`failed`、`cancelled` 和 `timeout`。`RunObservation.outcome` 提供给 Run 级观测钩子，可以表达 `rejected` 和 `lease_lost` 等尝试结果。模型与工具调用的观测通过 `CallObservation` 携带该次调用的结果或错误。接口中的持久化 Run 超时状态是 `timed_out`。

[事件持久化](../../app/modules/runs/repository.py#L258) · [SSE 续读](../../app/gateway/routers/runs.py#L159) · [前端消费](../../../frontend/src/features/reading/hooks/useQuestionRun.ts#L41) · [运行事件模型](../../packages/harness/ai_read_harness/events/models.py) · [中间件观测模型](../../packages/harness/ai_read_harness/middleware/engine.py#L72)
