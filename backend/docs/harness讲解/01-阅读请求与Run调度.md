# 阅读请求与 Run 调度

## 固定原文问答如何执行

以读者问「作者为什么这样说？」为例。同步请求提交到 `POST /api/v1/reading-sessions/{session_id}/turns`。异步请求提交到 `POST /api/v1/runs`，Worker 稍后执行同一个阅读用例。

1. Gateway 取得用户身份。阅读服务确认会话归属和书籍可读性。会话由 `POST /api/v1/books/{book_id}/reading-sessions` 创建。 [阅读路由](../../app/gateway/routers/reading.py) · [阅读服务](../../app/modules/reading/service.py)
2. `ReadingService.run_turn` 为该会话申请 PostgreSQL 事务级 advisory lock，并读取已有轮次。同一 `turn_id` 和问题返回已有结果，同一 ID 配不同问题报冲突。新轮次读取当前就绪的索引版本。 [阅读服务](../../app/modules/reading/service.py)
3. `answer_question` 按改写、检索、构建证据表、生成回答和校验引用的顺序执行。改写帮助把「这样」补全成可查询的对象。生成器使用结构化段落和该次证据表里的引用编号。缺少可用证据时可以返回证据不足。 [问答工作流](../../app/modules/reading/workflows/grounded_qa.py) · [引用规则](../../app/modules/reading/citations.py)
4. 保存历史前再次检查索引版本。提交后会话历史保存在 `reading:<session_id>` 下，读取历史时按当前版本处理旧引用。同步路径自行建立 `RunContext` 调用 `RunRunner`。异步路径由 `RunAttemptExecutor` 建立运行边界，并向阅读服务传入 `managed_run=True`。 [阅读状态](../../app/modules/reading/state.py) · [Run 执行器](../../app/modules/runs/execution.py)

## 异步 Run 的生命周期

```text
queued ─────► running ─────► completed | failed | cancelled | timed_out
   └────────► cancelled
running ────► running         租约过期并获准接管，attempt 递增（resumed）
```

提交异步请求时带 `Idempotency-Key`。同一用户用相同键和输入重提会得到已有 Run，输入变化会报冲突。首次响应是 HTTP 202，幂等命中是 200。这个键约束的是 Run 创建。会话内的 `turn_id` 约束的是最终问答轮次，因此两个不同的 Run 也可能读到同一个已完成轮次。 [Run 路由](../../app/gateway/routers/runs.py) · [Run 仓库](../../app/modules/runs/repository.py)

| 标识 | 含义 |
| --- | --- |
| `session_id` | App 的阅读会话 ID，用于授权和会话级互斥。 |
| `thread_id` | 逻辑线程。有序阅读历史使用 `reading:<session_id>`，通用 Agent 图使用 `agent:<run_id>`。 |
| `turn_id` | 会话内的问答幂等键。 |
| `run_id` | 异步任务 ID，接管时保持稳定。同步阅读也有用于执行上下文的临时 Run ID。 |
| `attempt` | 同一个异步 Run 的领取次数，用于验证当前写入者。 |
| `sequence` | 单个 Run 内的事件序号，用作查询与重连游标。 |

Worker 用数据库行锁和 `SKIP LOCKED` 领取任务。每次领取更新 `attempt` 和租约，独立模式按心跳续租。接管以后，旧 attempt 无法保存 checkpoint、追加答案事件或写终态。配置版本不匹配时，领取逻辑以 `RUN_CONFIG_CHANGED` 结束 Run。接管上限耗尽时写 `RUN_ATTEMPTS_EXHAUSTED`。这些是领取和恢复规则，业务异常由执行器映射为终态。 [领取与写入检查](../../app/modules/runs/repository.py) · [尝试执行](../../app/modules/runs/execution.py)

调用 `POST /api/v1/runs/{run_id}/cancel` 会记录取消请求。排队中的任务以及租约已过期的运行中任务可以立即结束。正在执行的任务由取消轮询和执行活性检查协作退出。取消和正常提交同时发生时，仓库写终态前会再检查取消标记。主动停进程时，独立 Worker 先停止继续领取，并给当前尝试一个退出宽限期。 [取消逻辑](../../packages/harness/ai_read_harness/run/cancellation.py) · [Worker 入口](../../app/bootstrap/run_worker.py)

## PostgreSQL 与 Redis 调度

- **PostgreSQL 轮询**是默认调度方式。API 可以内嵌 Run Worker，也可以在 `external` 模式下单独启动 `python -m app.bootstrap.run_worker`。Harness 的 `RunScheduler` 驱动领取协议，App 的 `RunWorker` 提供仓库和业务执行器。 [调度器](../../packages/harness/ai_read_harness/scheduler/worker.py) · [App Worker](../../app/modules/runs/worker.py)
- **Redis Streams** 用于独立模式的派发。Run、首条事件和 Outbox 在 PostgreSQL 同一事务写入。Dispatcher 发布，消费者凭派发 ID 和 Run ID 回库领取，恢复扫描补投遗漏通知。Redis 可能重复投递，数据库根据当前派发代次、Run 状态和有效租约控制实际领取。 [Outbox](../../app/modules/runs/outbox.py) · [派发循环](../../app/bootstrap/run_dispatch.py) · [009 迁移](../../migrations/009_agent_run_outbox.sql)

## 事件订阅

`GET /api/v1/runs/{run_id}` 返回任务快照。事件接口 `/events?after=<sequence>` 分页读取。SSE 接口 `/events/stream` 轮询同一持久化事件序列。重连时 `Last-Event-ID` 优先于 `after`，可以补读中途遗漏事件。终态且无未读事件时新连接返回 204。当前阅读工作流提供调度、checkpoint 和终态事件。接入通用流式 Agent 图时，同一事件表还可以输送 `answer_delta` 与 `answer_end`。 [事件路由](../../app/gateway/routers/runs.py) · [Run SQL](../../migrations/008_agent_runs.sql) · [流式图](../../packages/harness/ai_read_harness/runtime/graph.py)
