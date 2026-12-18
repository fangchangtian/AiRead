# TASK-017 阅读问答接入 Langfuse

## 1. 任务目标

为单书阅读问答接入 Langfuse。通过同一条 trace 查看问题改写、检索、答案生成、引用校验和轮次提交的耗时与结果，并用 `run_id` 对照现有日志。首轮覆盖同步问答、API 内嵌 Run Worker 和独立 Run Worker。

当前状态为已实现，待目标 Langfuse 项目联调。联调使用隔离项目、测试书籍和测试模型配置。

## 2. 执行清单

### A. 配置与启停

- [x] 在后端 Python 3.13 环境验证 Langfuse SDK v5 的依赖兼容性，将验证通过的版本固定到 [requirements.txt](../../../../requirements.txt)。自托管时确认 Langfuse 服务端版本至少为 4.59.0。 [SDK 版本要求](https://langfuse.com/docs/observability/sdk/upgrade-path/python-v4-to-v5)
- [x] 在 [settings.py](../../../../app/core/settings.py) 接入 Langfuse 配置，在 [local.env.example](../../../../config/local.env.example) 加入 `LANGFUSE_TRACING_ENABLED`、`LANGFUSE_BASE_URL`、`LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY` 和 `LANGFUSE_TRACING_ENVIRONMENT`。默认关闭，示例密钥留空，实际密钥从部署环境或 `backend/.env` 读取。
- [x] 在 [open_reading_runtime](../../../../app/bootstrap/reading.py) 显式传入配置，按进程初始化客户端。等待 Run Worker 按现有宽限期停止后关闭客户端，并用内存导出器验证退出时发送待处理的观测数据。 [Python SDK 参考](https://python.reference.langfuse.com/langfuse)

### B. Run 和问答阶段埋点

- [x] 在 [Langfuse 观测模块](../../../../app/infra/observability/langfuse.py) 实现中间件，通过 [build_reading_runner](../../../../app/bootstrap/registry.py) 装配到现有 `telemetry` 旁边。每次执行创建一条 `reading.run` trace，附带 `run_id`、`config_version` 和可用的 `attempt`。以 `thread_id` 聚合同一阅读会话，同一 Run 接管或重试时按 `attempt` 区分。 [手动埋点](https://langfuse.com/docs/observability/sdk/instrumentation) · [会话聚合](https://langfuse.com/docs/observability/features/sessions)
- [x] 在 [DeepSeekReadingChat.complete_with_usage](../../../../app/infra/llm/deepseek.py) 为每次实际模型调用创建一个 `generation`，记录 `rewrite`、`generate` 或 `correct` 阶段、模型名、耗时、结果和规范化错误码。用供应商已返回的字段填充 `usage_details`，保留缺失值的未知语义。 [Token 用量](https://langfuse.com/docs/observability/features/token-and-cost-tracking)
- [x] 在 [阅读问答工作流](../../../../app/modules/reading/workflows/grounded_qa.py) 为检索和引用校验增加子 span，记录候选数、有效引用数和已有的降级原因。用 [阅读服务](../../../../app/modules/reading/service.py) 的 checkpoint 保存结果记录轮次是否提交。
- [x] 为 trace 和子 span 定义字段白名单，只上报业务标识、运行配置版本、模型名、计数、耗时、状态与规范化错误码。用带测试标记的输入验证导出数据，检查自动采集的参数、返回值和异常详情，确保阅读问题、书籍原文、历史、模型原文及密钥留在应用内。 [数据脱敏](https://langfuse.com/docs/observability/features/masking)
- [x] 用本机 OTLP 接收端验证 HTTP 401 和端点不可达，用内存导出器模拟导出失败。三种情况下业务执行仍返回原结果。用真实 SDK 与模拟模型验证模型限流、超时、取消和检索计数。
- [ ] 在目标联调环境复验 Langfuse 故障时的 Run 状态和 checkpoint 提交，并用实际阅读问答核对无证据降级 trace。

### C. 联调与回退

- [ ] 使用同一测试会话分别提交同步问答和 `/api/v1/runs` 后台问答。分别在内嵌和独立 Run Worker 模式验证后台问答，记录测试 Run ID 与 Langfuse trace ID。
- [x] 复跑启动装配、阅读问答、Run 生命周期和 Harness 分层测试。 [启动装配测试](../../../../tests/app/test_bootstrap.py) · [阅读问答测试](../../../../tests/app/modules/reading/test_reading_qa.py) · [Run 测试](../../../../tests/app/modules/runs/test_runs.py) · [分层测试](../../../../tests/architecture/test_harness_boundary.py)
- [x] 在 [后端 README](../../../../README.md) 补充配置、启动、查 trace 和关闭步骤。本地测试验证 `LANGFUSE_TRACING_ENABLED=false` 时问答正常且无 trace 导出。
- [ ] 在联调环境关闭 tracing 并重启 API 与独立 Run Worker，确认实际项目停止收到新 trace。

## 3. 验收标准

| 用例 | 通过条件 |
| --- | --- |
| 正常问答 | 同步问答、内嵌 Worker 和独立 Worker 都能产生 trace。同一阅读会话可聚合，实际执行的阶段有对应子 span，模型 token 数与供应商响应一致。 |
| 后台 Run 重试 | 同一 `run_id` 可定位到各次尝试，每条 trace 的 `attempt` 与 Worker 日志一致。 |
| 失败与降级 | 模拟模型 429、超时和取消，trace 与对应日志的结果一致。无证据问答可定位检索结果。 |
| 隐私与可用性 | 导出载荷通过字段白名单检查。Langfuse 故障或关闭时，问答仍按现有契约返回，Run 与 checkpoint 状态可正常查询。 |
| 进程退出 | 执行完测试问答后正常停止进程，最后一条 trace 可在 Langfuse 项目中查到。 |

## 4. 验证记录

2026-12-10 使用 Python 3.13.5、Langfuse SDK 5.2.0、临时 PostgreSQL 18 和 Windows Selector 事件循环执行后端全套测试。`pytest --import-mode=importlib` 共 421 项通过，9 项跳过。跳过项依赖真实 DeepSeek、Milvus、隔离 Redis 或其他集成端点。

内嵌和独立 Worker 的回归测试都通过 Run API 提交任务，并用内存导出器核对 `reading.run` 和 `run_id`。SDK 测试核对了父子 span、会话标识、尝试编号、模型 token 数及导出字段。本机 HTTP 接收端确认正常退出会发送 OTLP 数据，并验证 HTTP 401 与端点不可达时的业务结果。 [SDK 导出测试](../../../../tests/app/infra/test_reading_tracing.py) · [Worker 回归](../../../../tests/app/modules/runs/test_runs.py)

本机 Langfuse 4.75.0 已通过项目认证。开启后端 tracing 后，通过项目运行器发送了一条合成 `reading.run`，并从目标项目的 Observations API 查询到同一条 trace。实际阅读问答与关闭验证仍待执行。
