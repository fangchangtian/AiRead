# TASK-001：完善日志与异常治理

## 1. 任务基本信息

- 任务编号：TASK-001
- 所属模块：Gateway、Worker、Harness、日志与可观测性
- 所属阶段：项目重构阶段 4A（运行观测）、4B（导入与索引）及阶段 5（联调与发布验收）
- 优先级：High
- 状态：执行中
- 前置依赖：现有 HTTP 错误契约、Redis Stream 消费及回收机制、PostgreSQL 任务与检查点存储。完整验收依赖隔离的 PostgreSQL、Redis、Milvus 和目标部署的日志采集环境。
- 实施依据：[日志与异常治理实施方案](../todo/日志与异常治理实施方案.md)

## 2. 任务目标

统一 API、Worker 与 Harness 的日志和异常语义。请求异常可通过请求 ID 定位，临时导入故障可安全重投，永久失败能先提交任务终态再确认消息。日志应保留必要的诊断上下文并保护敏感数据。任务完成需同时满足代码回归、真实依赖集成和目标部署验收。

## 3. 任务执行方案

1. **Gateway**统一业务错误、422、框架 404/405 和意外 500 的响应。校验外部请求 ID，使用路由模板记录方法、状态、耗时和结果，并保留 405 的 `Allow`。
2. **日志输出与脱敏**让业务日志、标准库和纳入采集的 Uvicorn 日志共享字段和渲染规则。补齐标准库自由文本脱敏，覆盖问题、书籍正文、上游载荷、凭证、连接串、SQL 参数、签名 URL 和异常输出。任务错误与 HTTP 响应使用安全文案。
3. **链路观测**验证 `request_id` 和 `trace_id` 从 API 入队传到 Worker，覆盖历史消息和连续任务的上下文隔离。按阶段记录失败、延期、跳过、重试耗尽、ACK、检索降级及阅读轮次提交。
4. **Worker**区分永久解析故障与临时故障，让临时故障走有界重投。核对 Embedding、对象存储及向量库的重试分类，在真实依赖环境验证终态提交与 ACK 顺序，以及异常中断后的重放。
5. **Harness**保留 App 的 HTTP 映射和现有检索降级行为。验证模型超时、上游限流、轮次截止时间、取消及检查点读写错误。上下文预算和统一工具入口具备后，接入对应异常的真实抛出与处理。
6. **部署验收**启用单行 JSON，验证集中采集、关联查询、留存和访问权限。用可控的 500、上游 429 和重试耗尽验证告警，并演练切回控制台输出。

## 4. 执行清单

- [x] 统一 Gateway 错误响应和请求日志，验证正常响应及常见错误状态。
- [x] 接入共享日志格式、单行 JSON、结构化字段脱敏和安全堆栈。
- [x] 传播 Redis 请求关联字段，兼容缺少字段的历史消息。
- [x] 实现 Worker 临时解析重投、永久失败落库及投递次数上限。
- [x] 建立 Harness 异常基类，接入模型、运行截止时间及检查点分类。
- [x] 补齐自由文本中的问题、正文和上游载荷脱敏，覆盖结构化消息、标准日志和异常输出。
- [x] 将模型返回的输出长度超限接入 `TokenLimitExceeded`，验证阅读 API 继续使用原有错误映射。
- [x] 用真实 Redis、PostgreSQL 和 Milvus 验证链路关联、重试耗尽、ACK 失败及索引中断恢复。
- [x] 验证阅读检查点写入失败、提交后丢失响应和同一轮次重放的最终状态。
- [ ] 在输入上下文预算和统一工具入口具备后，接入输入超限及 `ToolExecutionError`。
- [ ] 完成生产采集、留存、访问控制、告警与回退演练。

## 5. 验收标准

- 成功响应、业务 4xx、422、框架 404/405 和意外 500 均有一致的响应头和访问日志请求 ID，错误体携带相同 ID。每个请求只产生一条应用访问事件，意外 500 返回安全文案。
- API 和 Worker 的 JSON 日志可逐行解析。结构化字段、自由文本、异常堆栈和客户端可见错误通过合成敏感数据测试。
- 可按同一关联标识查询 API 入队、Worker 处理和 ACK。历史消息正常消费，连续任务的日志上下文互相隔离。
- 真实依赖下，临时故障可重投并恢复，永久故障和重试耗尽只写一次终态。提交后 ACK 失败或向量索引中断时，重放不会重复提交或回退进度。
- 模型超时、限流、检查点错误、执行取消、上下文预算和工具执行失败均能触发对应分支。检索降级与阅读轮次重放保持既有行为。
- 目标环境完成采集查询、留存、访问控制、告警及回退，保存验收证据。

## 6. 实际修改文件

以下记录已落地的代码和测试。具体分批改动及兼容约定见实施方案。

| 范围 | 已修改的主要文件 |
| --- | --- |
| Gateway | [错误映射](../../../../app/gateway/http.py) · [请求中间件](../../../../app/gateway/middleware/request_context.py) |
| 日志与入口 | [集中日志配置](../../../../app/core/logging.py) · [配置模型](../../../../app/core/settings.py) · [API 入口](../../../../app/main.py) · [Worker 入口](../../../../app/worker/__main__.py) · [数据库日志](../../../../app/infra/database/session.py) |
| 导入与关联 | [Redis 入队](../../../../app/infra/queue/redis_stream.py) · [消费循环](../../../../app/worker/loop.py) · [Worker 编排](../../../../app/bootstrap/worker.py) · [切片与索引](../../../../app/modules/books/indexing.py) |
| Harness 与阅读 | [异常定义](../../../../packages/harness/ai_read_harness/exceptions.py) · [运行器](../../../../packages/harness/ai_read_harness/runtime/runner.py) · [运行观测](../../../../app/infra/observability/__init__.py) · [模型适配](../../../../app/infra/llm/deepseek.py) · [检查点适配](../../../../app/modules/reading/state.py) · [阅读服务](../../../../app/modules/reading/service.py) |
| 验证与运行说明 | [HTTP 和日志测试](../../../../tests/app/test_logging_and_http_errors.py) · [Redis 队列测试](../../../../tests/app/infra/queue/test_queue.py) · [切片重投测试](../../../../tests/app/worker/test_slice_pipeline.py) · [阅读问答测试](../../../../tests/app/modules/reading/test_reading_qa.py) · [运行说明](../../../../README.md) |
| 本轮真实依赖验收 | [Worker 重投与 ACK 集成测试](../../../../tests/app/worker/test_ingest_recovery_integration.py) · [PostgreSQL 阅读生命周期测试](../../../../tests/app/modules/reading/test_reading.py) |

## 7. 测试结果

- 2026-12-07 后端全量回归 **199 项通过，0 项跳过**。使用 Windows Selector 事件循环、独立临时 PostgreSQL 16，以及项目 Redis 7 和 Milvus 2.5 的独立测试 Stream、Schema 和集合。模型与对象存储使用测试替身。
- 合成数据覆盖标准日志的 `question=…`、跨行书籍正文、上游 JSON 载荷、凭证、连接串、签名 URL 和安全堆栈。已复现的自由文本泄露用例通过。
- Worker 使用真实 Redis pending 回收和 PostgreSQL 终态写入。Milvus 写入后注入中断，验证重投成功且进度完成。对重试耗尽的任务注入 Redis ACK 失败，验证下一次重投补 ACK，且任务终态时间未改变。
- PostgreSQL 检查点测试分别在写入前和提交后注入连接错误。写入前历史为空。提交后同一轮次直接回放已保存结果，无需重新生成。

## 8. 遗留问题

1. 模型已能根据上游输出截断信号分类。输入 token 预算与统一工具入口尚未落地，待具备实际调用路径后接入异常与处理。
2. 本地集成通过故障注入验证中断恢复。部署环境中的 Worker 进程终止与重新拉起仍需结合发布流程演练。
3. 目标部署的日志采集平台、留存、访问控制、告警及回退演练尚未验收。

## 9. 任务完成总结

已完成代码层的核心治理、本轮脱敏补齐、模型输出超限分类，以及真实 Redis、PostgreSQL 和 Milvus 条件下的重投与检查点验收。任务保留在 `in_progress/`，等待输入预算、工具入口和目标部署验收。
