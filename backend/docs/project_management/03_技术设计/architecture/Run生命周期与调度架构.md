# Run 生命周期与调度架构

当前 Run API 将阅读问答提交到 PostgreSQL，由 `RunWorker` 负责领取和执行。Worker 支持 API 内嵌及独立进程两种模式。客户端可以按 Run ID 查询状态、提交取消请求和读取事件。 [HTTP 契约](../interfaces/README.md#run-api) · [数据模型与 Context](../modules/Run数据模型与Context.md)

## 生命周期

| 状态变化 | 触发条件 |
| --- | --- |
| 创建 → `queued` | API 验证阅读会话归属，将运行输入和首条事件一同提交。 |
| `queued` → `running` | 执行器首次领取，保存开始时间、尝试编号和租约。 |
| `queued` → `cancelled` | 排队期间收到取消请求。 |
| `running` → `completed` | 工作流成功返回，提交结果。 |
| `running` → `failed` | 发生执行错误、状态不兼容或工具结果未知且无法安全重试。 |
| `running` → `timed_out` | 当前执行尝试达到超时条件。 |
| `running` → `cancelled` | 取消请求生效。运行中先记录取消时间，由执行器协作停止。 |

四种终态均不可再转换。取消与完成争用同一行锁，先提交的取消意图会使后续结束写入落入 `cancelled`，已处于终态的 Run 保留原结果。已经提交的阅读轮次仍可从历史读取。状态变更与对应事件在同一事务提交。 [状态机](../../../../packages/harness/ai_read_harness/run/lifecycle.py) · [Run 状态与事件写入](../../../../app/modules/runs/repository.py)

## 调度

1. **受理任务**。调用 `POST /api/v1/runs` 后，API 以 PostgreSQL 中的 `queued` 状态受理运行。首次提交返回 202，同一幂等请求返回已存在的运行。
2. **领取任务**。启用 `RETRIEVAL_QA_ENABLED` 后，`RUN_WORKER_MODE=embedded` 由每个 API 进程启动执行器，`external` 由 `python -m app.bootstrap.run_worker` 启动独立执行器。执行器轮询待处理工作，每次领取一条排队任务或租约已到期的运行中任务。多个执行器使用 `FOR UPDATE SKIP LOCKED` 竞争领取。
3. **执行工作流**。`RunWorker` 将领到的任务交给 `RunAttemptExecutor`。执行器装配 `RunContext` 和步骤状态，交给 Harness 的 `RunRunner` 应用超时和中间件，执行期间轮询取消意图。
4. **提交与查询**。执行器持有的尝试编号和租约有效时，才能写入 checkpoint 或终态。客户端可查询当前状态，并通过 `after` 游标读取后续事件。

事件追加和 Run 状态变更同事务提交。分页查询与 SSE 读取同一事件序号。SSE 每次获取短批次，以该次读取的 Run 序号限定可发送事件，发送期间释放数据库连接。客户端可跨 API 重启用最后收到的事件序号继续订阅。 [Run 事件流](../interfaces/README.md#run-事件流)

API 与独立 Run Worker 共用阅读工作流装配。独立 Worker 收到停止信号后停止轮询，在停机宽限期内等待已领取的尝试，超出宽限期后由租约到期接管。图书导入由 `python -m app.worker` 启动并消费 Redis Streams。 [API 生命周期装配](../../../../app/bootstrap/api.py) · [独立 Run Worker](../../../../app/bootstrap/run_worker.py) · [Harness 调度循环](../../../../packages/harness/ai_read_harness/scheduler/worker.py) · [单次执行](../../../../app/modules/runs/execution.py) · [图书导入](../modules/书籍与导入.md)

### Redis Streams 调度

`RUN_QUEUE_BACKEND=redis` 时，API 在原创建事务内写入 Outbox。Outbox 每条记录用独立 UUID 标识，`generation` 对应领取前 PostgreSQL 中的 `attempt`。首次投递代次为 0。消费者用 `dispatch_id` 与 `run_id` 定向领取，数据库同时检查代次、状态与租约。领取成功才递增 `attempt`，同一投递确认丢失后可以重复发送。

Dispatcher 领取一条待发布记录，通过 Redis `XADD` 取得确认后标记 `published_at`。每次发布以 3 秒为限。Redis 发布失败时按 1–32 秒退避。消费者在数据库处理返回后 ACK，数据库异常时保留 pending 以便回收。每条消息只携带 Run 与投递标识。

恢复扫描为符合领取条件的旧排队项及过期执行写入对应代次的 Outbox。若发布超过 30 秒仍可领取，则让同一条 Outbox 再次投递，以覆盖 Redis 消息丢失或积压裁剪。Run 的状态、事件和 checkpoint 继续以 PostgreSQL 为准。 [009 Outbox 迁移](../../../../migrations/009_agent_run_outbox.sql) · [Outbox 发布](../../../../app/modules/runs/outbox.py) · [Redis 消费与恢复扫描](../../../../app/bootstrap/run_dispatch.py)

## 代码目录

Harness 的 Run 代码位于 `backend/packages/harness/ai_read_harness/`。`run/` 提供模型、上下文、生命周期、取消和领取协议。调度循环、运行器、事件类型、链路追踪和 checkpoint 状态分别归入 `scheduler/`、`runtime/`、`events/`、`tracing/` 和 `checkpoints/`。目前 `run/manager.py`、`run/service.py` 和 `storage/` 为预留。

App 的 `modules/runs/` 负责装配具体的工作流与尝试执行，并通过 PostgreSQL 实现领取、租约和 checkpoint 与事件的事务写入。 [App 仓储](../../../../app/modules/runs/repository.py)

## 中断与恢复

执行进程退出后，已领取的 Run 保留 `running` 状态。租约到期后，新执行器沿用 `run_id`，递增 `attempt`，记录 `resumed` 事件并加载最近一次成功提交的步骤 checkpoint。旧尝试在写入状态或结果时会被拒绝。配置版本变化时以 `RUN_CONFIG_CHANGED` 结束该 Run。 [领取与租约](../../../../app/modules/runs/repository.py)

独立模式默认使用 15 秒租约和 5 秒心跳，续租以数据库时间确认当前 `attempt`、有效租约及取消意图。接管延迟按已领取次数线性增长，默认每次尝试增加 1 秒。累计领取达到 `RUN_WORKER_MAX_ATTEMPTS` 后，再次过期且达到可接管时间时，以 `RUN_ATTEMPTS_EXHAUSTED` 结束。单次执行仍有超时，排队和跨尝试的截止时间待按业务时限定义。回退到内嵌模式时沿用原固定租约和领取策略。 [独立 Worker 配置](../../../../README.md#独立-run-worker)

恢复时直接复用已提交的工具结果。仅保存了调用意图时，可安全重试的调用沿用原 `call_id`。若工具可能已执行且无法安全重试，以 `TOOL_OUTCOME_UNKNOWN` 结束。 [步骤恢复契约](../../../../app/modules/runs/execution.py)
