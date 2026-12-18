# TASK-003：Run 调度独立化与可靠投递

## 1. 任务基本信息

- 任务编号：TASK-003
- 所属模块：Run Lifecycle、Run Scheduling、Run Event Stream
- 所属阶段：阶段二后续，衔接阶段三 Agent Loop 与工具运行时
- 优先级：High
- 当前状态：已完成本机 PostgreSQL 与 Redis Streams 双向切换、SSE 断线续读及 Nginx 代理验收。目标部署环境和外部模型联调待续，当前项目尚无前端
- 前置依赖：TASK-002 已完成。隔离环境需具备已应用 `008_agent_runs.sql` 的 PostgreSQL、可独立启动的 API 与 Worker，以及可模拟模型、检索和工具结果的执行入口。Broker 联调阶段再准备独立测试队列与消费组。 [TASK-002 验收记录](../completed/TASK-002-阶段二Run生命周期与执行基础.md) · [当前调度设计](../../03_技术设计/architecture/Run生命周期与调度架构.md)

## 2. 任务目标

先将 API 进程内的 `RunWorker` 拆为独立进程并沿用 PostgreSQL 轮询，再引入同事务 Outbox、Dispatcher 和 Broker，支持心跳续租、故障接管、受控重试及回退。PostgreSQL 负责记录 Run 状态、尝试、checkpoint、事件和结果，Broker 负责传递执行通知。

保留 `queued`、`running`、`completed`、`failed`、`timed_out`、`cancelled` 六种对外状态，以及现有创建幂等、查询、取消、事件游标和阅读轮次语义。租约过期后可恢复的 Run 沿用 `run_id`，由新尝试从最近一次已提交 checkpoint 继续。前端可通过 SSE 订阅持久化事件并在断线后补读。

## 3. 任务执行方案

| 阶段 | 交付 | 进入下一阶段的条件 |
| --- | --- | --- |
| A. 拆分运行入口 | 独立 Run Worker，继续按 PostgreSQL 轮询领取 | API 重启时执行可继续，Worker 重启后可恢复，现有 HTTP 和阅读回归通过 |
| B. 完善执行与恢复协议 | 心跳续租、尝试隔离、超时、取消、恢复与重试预算 | 双 Worker 竞争、续租失败和 checkpoint 边界的隔离 PostgreSQL 验收通过 |
| C. 接入可靠投递 | 同事务 Outbox、Dispatcher、Broker 消费、Sweeper 与投递补偿 | 发布与消费故障下，已受理 Run 可继续推进，重复消息不会取得额外的有效尝试或造成重复业务写入 |
| D. 接入 SSE | 复用持久化事件和序号，支持重连续读 | 与现有 `after` 查询读到一致顺序，终态和权限校验通过。可与 B、C 并行实施 |
| E. 迁移与发布 | 旧任务排空或回填、灰度验证、监控与回退 | 在隔离环境完整演练正向切换、故障恢复和回退，记录配置、命令及实际结果 |

App 负责进程装配、数据库、Broker、HTTP 和业务授权，Harness 继续提供通用调度与执行契约。阶段 A 至 E 使用现有阅读工作流验收。图中的通用 Agent Loop、Tool Runtime 和 Trace → Eval 作为独立交接项。 [运行架构](../../03_技术设计/architecture/Harness与App分层及运行机制设计.md) · [开发规范](../../05_项目知识/conventions.md)

## 4. 执行清单

### 4.1 固化现状与迁移契约

- [ ] 复跑 TASK-002 的 Run 集成测试，记录 PostgreSQL 版本、迁移版本、测试命令与用例结果。采集现有轮询间隔、排队到领取延迟、执行时长和过期接管耗时，作为切换对照。
- [x] 核对创建、查询、取消及事件 API 的请求、响应和错误码。保留创建幂等、Run 归属、`turn_id` 重放、阅读历史和引用定位语义。
- [x] 定义执行尝试与投递消息的标识关系。Outbox 代次对应领取前的 `attempt`，发布重试沿用原 `dispatch_id`，只有 PostgreSQL 领取成功时递增 `attempt`。
- [ ] 明确运行中恢复的外部表现。保留 `running`，新尝试领取时记录 `resumed`。区分业务超时、租约失效、可重试错误、重试耗尽和结果未知的终态及错误码。
- [ ] 确认模式切换、配置回滚及版本兼容策略。为不同 `config_version` 和 checkpoint 版本明确兼容接管、由原版本排空或结束任务的条件，避免发布期间领取到不匹配的任务。

### 4.2 独立 Run Worker 与 PostgreSQL 轮询

- [x] 从 FastAPI 生命周期抽出阅读 Run 执行装配，复用现有 `RunAttemptExecutor`、`RunRunner`、阅读服务和工作流回调。
- [x] 提供独立 Run Worker 启动入口与配置。核对数据库、阅读 checkpoint、对象存储、模型与检索等共享依赖，以及与 API 一致的工作流配置版本。
- [x] 在独立模式下停止 API 生命周期启动 Run Worker，明确 API、独立 Run Worker 与图书导入 Worker 的进程职责和启动命令。
- [x] 沿用 PostgreSQL 的行锁领取、排序和租约到期接管。验证多 Worker 竞争时，同一 Run 只有一个有效执行尝试。
- [x] 实现有界停机流程。收到停止信号后停止领取新任务，在宽限期内完成已有尝试或让它进入可恢复状态，并关闭连接和客户端。
- [x] 用独立进程验证 API 重启和 Worker 中断后恢复，以真实 PostgreSQL 并发测试验证多 Worker 竞争。回归同步阅读问答、异步 Run 与图书导入的原有入口。

### 4.3 心跳、超时、取消和 checkpoint 恢复

- [ ] 定义租约时长、心跳间隔、扫描间隔、单次执行超时和全 Run 截止策略，记录取值依据及失败分类。
- [x] 用数据库时间续租。只有 `run_id`、当前 `attempt`、`running` 状态及原租约仍有效时才能更新 `lease_until`。验证续租与接管竞争时只有一方成功。
- [x] 将续租失败或租约失效传播到执行循环，停止继续执行步骤和发起新工具调用。保留 checkpoint、终态与新尝试的数据库校验，并验证迟到写入被拒绝。
- [ ] 统一取消与结束语义。`queued` 可直接取消，`running` 通过持久化取消意图协作退出。接管前检查取消和截止时间，终态与对应事件同事务提交。
- [ ] 定义可重试原因、每个 Run 的尝试上限、退避和超限结果。测试预算跨进程重启有效，同一次接管的重复通知不会消耗额外预算。
- [x] 验证 checkpoint 边界。覆盖首次执行、已保存步骤、仅有工具调用意图、已保存工具结果且终态尚未提交、checkpoint 不兼容和写入失败。
- [ ] 为后续有副作用的真实工具记录安全恢复条件。复用稳定调用 ID 和外部幂等键，或在重试前查询外部结果。结果未知且无法安全重试时沿用 `TOOL_OUTCOME_UNKNOWN`。 [现有执行契约](../../../../app/modules/runs/execution.py)

### 4.4 Outbox、Dispatcher 与 Broker 消费

- [x] 复用 Redis Streams 消费组件，为 Run 配置独立 Stream 和消费组。消息只包含 `run_id` 和 `dispatch_id`，Redis 流可裁剪，恢复扫描会重发仍可领取的任务。
- [x] 新增 009 迁移和空库入口，按 `(run_id, generation)` 去重。Outbox 随关联 Run 保留并级联清理。验证 008 环境升级 009、重复执行 009 和 000–009 空库初始化。
- [x] 将 Run、首条 `queued` 事件、首条 Outbox 同事务写入。相同幂等键和请求返回原 Run，冲突请求保留原有错误。验证事务回滚时三类记录均不会部分提交。
- [x] 实现 Dispatcher 单记录有界领取、发布确认、重试退避和失败诊断。覆盖发布后尚未标记已投递时的中断和重发。
- [x] 实现消费者按 `run_id` 和 `dispatch_id` 定向原子领取。由 PostgreSQL 检查当前代次、状态、取消意图、有效租约和配置版本。验证重复消息和旧代次不会再次领取。
- [x] 数据库处理返回后 ACK，后续接管依据保存在 PostgreSQL。数据库异常时保留 pending，格式错误的消息记日志并确认。
- [x] 验证 Dispatcher 重启后的积压补发，以及已发布但长时间仍可领取的 Outbox 可重新安排投递。真实 Broker 停机和回退演练纳入发布验证。

### 4.5 Sweeper / Watchdog

- [x] 按数据库时间扫描旧排队项和租约已过期的 `running` Run，以当前 `attempt` 安排回投。领取时检查取消意图、版本和剩余尝试预算，并加载 checkpoint。
- [x] 用行锁与持久化唯一约束保证多个 Sweeper 对同一过期尝试只安排一次逻辑恢复。恢复投递记录在锁定 Run 的事务内写入，相应终态由消费者依现有原子状态转换写入。
- [x] 由正常消费者领取恢复消息，递增 `attempt` 并从最近一次成功提交的 checkpoint 恢复。验证重复消息、旧 Worker 迟到与新尝试并发时，已完成步骤和业务结果保持一致。
- [ ] 定义过期扫描批量和索引，避免长事务。纳入 Outbox 逾期、长时间 `queued`、租约过期和重试耗尽的运行指标。

### 4.6 SSE 事件订阅

- [x] 以 `agent_run_events` 为事件源提供 SSE 接口，沿用 Run 归属校验并保留 JSON 事件查询及 `after` 游标。
- [x] 使用每个 Run 的 `sequence` 作为 SSE 事件 `id`，支持首连游标和 `Last-Event-ID` 续读，补齐历史后继续推送已提交事件。沿用现有事件保留周期，拒绝无效游标，终态事件收齐后结束订阅。
- [x] 实现流空闲保活、客户端断开清理、按批读取和并发连接上限。使用真实 HTTP 客户端验证 Nginx 代理首帧、空闲保活和断线续读。
- [ ] 在目标测试环境复验其代理链路的首帧、保活与断线续读。目标代理地址或配置待提供。
- [ ] 前端页面建立后接入 SSE。按序号去重，区分传输断线、执行失败和取消，恢复进度与终态结果。当前以流式 HTTP 客户端验收接口。

### 4.7 数据迁移、灰度和回退

- [ ] 准备升级步骤与运行开关，明确每个阶段由哪种调度路径领取任务。切换顺序应覆盖 API、独立 Worker、Dispatcher 和 Sweeper，避免出现任务已受理却没有调度入口的窗口。
- [x] 验证已有 `queued` 的回填与已有 `running` 的租约接管。保留原 `run_id`、事件序号、checkpoint 和终态数据，双向切换均完成排队任务和接管运行中任务。
- [ ] 对目标环境迁移期间新建、取消及完成的 Run 执行一致性核对。记录哪些积压项已投递、待恢复或已终止，以及发现孤立任务后的处理方式。
- [ ] 建立关联 `run_id`、`attempt`、Outbox ID 和消息 ID 的日志。记录最老排队时长、待发布 Outbox、Broker 积压、续租失败、过期接管、重复消费及 SSE 连接状态，并根据基线设置告警阈值。
- [ ] 在隔离 PostgreSQL 和真实测试 Broker 上注入故障，覆盖事务提交后发布前宕机、发布后标记前宕机、领取后宕机、结果提交后 ACK 前宕机、重复消息、Broker 不可用以及数据库短时不可用。
- [x] 在本机演练 Broker 调度回退到独立 Worker 的 PostgreSQL 轮询。未终止任务可重新发现，过期租约可从原 checkpoint 接管，阅读历史每轮只提交一次。迟到消息的重复领取由集成测试验证。记录停启顺序和核对方法。
- [x] 补齐启动说明、运行配置、迁移与回退说明、Run 架构文档和 SSE 接口契约。记录 PostgreSQL、Broker 和应用版本，以及复验命令。

### 4.8 Agent Loop 与评测交接

- [ ] 整理通用 Agent Loop 的执行入口，明确模型决策、工具意图、工具结果与下一步对应的 checkpoint 边界，以及失去租约或取消后如何停止推进。
- [ ] 为 Trace → Eval 整理关联字段与交接条件，包括 `run_id`、`attempt`、模型与工具版本、可采样事件、敏感字段脱敏和评测样本来源。评测门禁、变更审批、训练或模型发布按独立任务定义和验收。

## 5. 验收标准

| 验收项 | 通过条件 |
| --- | --- |
| 独立进程 | API 重启期间 Worker 可继续执行已领取的 Run。Worker 中断后可接管。原同步阅读、异步创建、取消、查询和图书导入回归通过 |
| 租约与终态 | 同一时刻同一 Run 最多有一个有效尝试。旧尝试无法续租或提交。连续故障下，Run 在设定的恢复和重试预算内继续或进入明确终态。取消与完成竞争只提交一个终态及对应事件 |
| 恢复与副作用 | 同一 `run_id` 从最近成功提交的步骤恢复。已提交的工具结果直接复用。模拟外部成功、本地未提交时，具备幂等或可查询条件的操作按同一业务标识恢复，结果未知且无法安全重试的操作进入明确失败 |
| 可靠投递 | Run、首条事件与 Outbox 原子提交。发布确认丢失、重复投递、消费中断及 Broker 短时不可用恢复后，已受理任务可推进，无重复业务写入。并发 Sweeper 只安排一次逻辑恢复 |
| SSE | 断线重连按事件序号补读，在保留窗口内无遗漏。并行使用 JSON `after` 和 SSE 得到相同的持久化顺序。越权请求拿不到事件，终态结果可读取 |
| 迁移与回退 | 含旧 `queued`、`running` 与终态数据的隔离环境完成升级、切换和回退。积压任务可追踪，历史与结果可读取，回退后任务可继续执行或按既有状态收敛 |
| 测试证据 | 保留分层回归、真实 PostgreSQL 与 Broker 集成、故障注入、SSE 联调和回退演练的环境版本、复现命令、通过项及跳过原因 |

## 6. 实际修改文件

- API 与独立 Worker 共用 [阅读运行时装配](../../../../app/bootstrap/reading.py)。新增 [独立 Run Worker 入口](../../../../app/bootstrap/run_worker.py)，并在 [API 生命周期](../../../../app/bootstrap/api.py) 中按运行模式装配 Worker。
- 在 [调度循环](../../../../packages/harness/ai_read_harness/scheduler/worker.py) 增加受控停机，在 [Run 仓储](../../../../app/modules/runs/repository.py) 与 [单次执行](../../../../app/modules/runs/execution.py) 增加续租和接管预算，补充 [部署配置](../../../../config/local.env.example) 和 [启动说明](../../../../README.md#独立-run-worker)。
- 更新 [启动回归](../../../../tests/app/test_bootstrap.py) 和 [Run 集成测试](../../../../tests/app/modules/runs/test_runs.py)。
- 新增 [009 Outbox 迁移](../../../../migrations/009_agent_run_outbox.sql)、[Dispatcher](../../../../app/modules/runs/outbox.py)、[Redis Streams 发布器](../../../../app/infra/queue/run_stream.py) 和 [消费与恢复扫描](../../../../app/bootstrap/run_dispatch.py)，补充 Redis 模式启动与回退说明。
- 在 [Run 路由](../../../../app/gateway/routers/runs.py) 增加 SSE 订阅，在 [Run 仓储](../../../../app/modules/runs/repository.py) 复用事件窗口。补充 [SSE 接口契约](../../03_技术设计/interfaces/README.md#run-事件流)、并发配置和 HTTP 回归测试。

## 7. 测试结果

2026-12-07 使用 Windows、隔离 PostgreSQL 18.3、本机 Redis 7 和 Milvus 2.5.0 完成全量和进程级验收。使用合成 TXT、独立 Stream 与向量集合，聊天和嵌入由回环 HTTP 模型替身提供。外部模型调用未获自动审批。

- PostgreSQL 轮询和 Redis Streams 两种模式均完成真实导入及带引用问答。重启 API 后在第 1 次尝试完成。强制中断 Worker 后，同一 `run_id` 在第 2 次尝试完成，事件中只有一次 `resumed`，阅读历史每轮只写入一次。
- 从 008 升级并复跑 009，另在空库通过 000–009 初始化并核对 Outbox 表和待发布索引。集成测试覆盖 Outbox 插入失败时三类记录一同回滚、已受理但未发布、真实 Redis 发布后未标记时重发、重复消息只领取一次，以及并发扫描和旧代次隔离。
- 启用 PostgreSQL、Redis 和 Milvus 集成用例后，全量 **216 项通过**，Ruff 通过。测试临时队列、集合和对象已清理。
- SSE 改造后全量 **219 项通过**，Ruff 通过。覆盖事件回放、`Last-Event-ID` 续读、终态 204、越权、非法游标、保活和连接释放。此前的 216 项为 SSE 改造前的记录。
- 本机用独立 API 和 Worker 进程完成 `postgres → redis → postgres`。每次切换前，保持一个 Run 正在调用本地模型替身，再提交一个仍排队的 Run。中断旧进程后启动目标模式，排队项在第 1 次尝试完成，运行中项沿用原 ID 在第 2 次尝试完成。HTTP 客户端在切换前读取 checkpoint 事件，切换后按该 `id` 续读，事件与分页接口逐条一致，阅读历史每个 Run 只有一条轮次记录。
- 通过独立的本机 Nginx 1.29.2 容器和临时 PostgreSQL 18.3 验收真实代理链路。代理关闭 SSE 缓冲并设置 20 秒上游读取超时。首条 `queued` 事件在 12.5 毫秒收到，Run 当时仍在排队。空闲到 15.35 秒和 30.63 秒均收到保活，连接保持开启。收到序号 2 后主动断开，携带 `Last-Event-ID: 2` 重连只收到序号 3、4，与分页查询一致。终态读完后再次订阅返回 204，越权订阅返回 404。仅使用合成 Run 和事件。 [代理设置与复验方法](../../../../README.md#通过反向代理验证-run-事件流)

从 `backend` 执行，将 `TEST_RUN_POSTGRES_URL`、`TEST_READING_POSTGRES_URL` 和 `TEST_KEYWORD_POSTGRES_URL` 指向隔离 PostgreSQL，`TEST_INGEST_REDIS_URL` 指向测试 Redis，`RUN_MILVUS_INTEGRATION=1` 启用试验集合。完整进程联调按 [启动与切换说明](../../../../README.md#redis-streams-调度) 切换两种调度模式。

```powershell
python -B -c 'import asyncio, pytest; asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); raise SystemExit(pytest.main())' -q -rs -p no:cacheprovider tests
python -B -m ruff check app tests packages/harness/ai_read_harness
```

## 8. 遗留问题

- 目标环境的 Broker 选型、消息保留期限、资源配额及告警阈值，待结合部署条件和积压基线确认。
- 独立模式当前默认 15 秒租约、5 秒心跳及 3 次领取。单次执行继续沿用 `READING_TURN_TIMEOUT_SECONDS`。跨尝试的总时限及生产环境取值待结合工作流预算和故障演练确定。
- 真实外部工具的幂等或结果查询能力，待阶段三逐工具核对。
- Trace 到评测样本的准入、门禁、审批和模型发布流程，由下游任务承接。

## 9. 任务完成总结

待验收后记录，附实际部署方式、完成的故障场景、回退演练结果和阶段三交接项。
