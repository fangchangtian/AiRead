# Run 数据模型与 Context

Run 是一次可持久化的工作流执行。当前 Run API 接入阅读问答。同一个 Run 可以在进程中断后由新的执行尝试继续处理。 [Run API](../interfaces/README.md#run-api) · [运行与恢复](../architecture/Run生命周期与调度架构.md)

## 标识与归属

| 标识 | 粒度与用途 |
| --- | --- |
| `user_id` | Run 的提交者。查询、取消和事件读取均校验归属。 |
| `thread_id` | 工作流线程。阅读线程使用 `reading:{session_id}`，一条线程可跨多轮问答。 |
| `turn_id` | 阅读业务轮次。保留原 ID 和问题可重放已提交的回答。 |
| `run_id` | 一条独立 Run 的 UUID，对应 `agent_runs.id`。中断恢复沿用该 ID。 |
| `attempt` | 同一 Run 内递增的执行尝试编号。持久化写入同时检查尝试编号和租约。 |

创建请求以 `(user_id, idempotency_key)` 去重。同一键重复提交相同请求时返回原 Run，输入不同时返回 409。用新键可为同一阅读轮次创建另一条 Run。 [Run 存储](../../../../app/modules/runs/repository.py)

## 持久化模型

| 存储 | 主要内容 |
| --- | --- |
| `agent_runs` | 用户、线程、工作流、输入、幂等键、配置版本、状态、尝试编号、租约、取消时间、执行时间、结果及错误码。 |
| `agent_runs.checkpoint` | 版本化 `AgentState`，配有单独的 `checkpoint_revision`。包含当前步骤 `step`、恢复数据 `context`、待完成工具调用 `pending_tool` 与已提交结果 `tool_results`。 |
| `agent_run_events` | 主键为 `(run_id, sequence)`。保存生命周期变更与 checkpoint 保存事件，支持按序号续读。 |
| 阅读会话的 LangGraph checkpoint | 按会话线程保存已完成的阅读轮次、回答和引用，供后续问答和历史查询使用。 |

工具意图包含稳定的 `call_id`、工具名称、参数及 `retry_safe`。提交工具结果时同时写入输出和下一步骤，恢复时可按调用 ID 复用已保存的结果。 [数据库迁移](../../../../migrations/008_agent_runs.sql) · [AgentState](../../../../packages/harness/ai_read_harness/checkpoints/state.py) · [阅读状态](../../../../app/modules/reading/state.py)

## RunContext

`RunContext` 是每次执行尝试进入 `RunRunner` 时构造的不可变对象，供运行器和中间件使用。

| 字段 | 含义 |
| --- | --- |
| `run_id` | 跨执行尝试保持稳定的 Run 标识，用于关联本次运行的日志。 |
| `thread_id` | 所属工作流线程，用于关联同一阅读会话的运行。 |
| `deadline` | 本次执行尝试的截止点，使用事件循环的单调时钟，允许为空。恢复时为新尝试计算。 |
| `config_version` | Run 绑定的配置版本。领取任务时检查待执行 Run 与当前执行器的版本是否一致。 |

`AgentState.context` 保存工作流恢复所需的 JSON 数据，随步骤 checkpoint 持久化。`RunContext` 则在每次尝试开始时由执行器构造。 [RunContext](../../../../packages/harness/ai_read_harness/run/context.py) · [执行上下文装配](../../../../app/modules/runs/execution.py)
