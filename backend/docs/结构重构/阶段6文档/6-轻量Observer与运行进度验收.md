# 第六阶段 · 轻量 Observer 与运行进度

以 [2.5.3 运行进度与公共标识](../阶段2文档/2.5.3-运行进度与公共标识最终设计决策.md) 和 [5.4 独立运行验收](../阶段5文档/5.4-Agent独立运行与第五阶段综合验收.md) 为基础。按本阶段简化要求，首版只做进程内观察。旧 05 文档中的 Middleware、App 事件表和 SSE 接入不属于本次实现。

## 6.1 事件与观察器

- [ProgressEvent](../../../packages/harness/ai_read_harness/events/progress.py) 是冻结的标量事件。以 `(run_id, attempt, sequence)` 唯一标识。每个 Attempt 从 1 递增，所有并行分支共用序列。发生时间使用 UTC，耗时使用单调时钟。七个 AgentPhase 根据事件类型推导。
- [Observer](../../../packages/harness/ai_read_harness/observability/observer.py) 使用同步 `observe(event)`。Runtime 绑定当前 Attempt 的事件流，嵌套 Run 单独绑定，退出后关闭，遗留子任务无法继续发布。每个回调接收独立副本，使用空的 Context 隔开 Workflow 上下文变量，普通上报异常不影响其他观察器。
- 默认关闭。可传入 `observers=(MemoryObserver(), LoggingObserver())` 或自定义观察器。同步回调属于可信的进程内代码，须快速返回，阻塞回调会消耗期限。没有独立事件总线、超时线程或后台排空任务。
- 不传递输入、回答、工具参数和输出、异常原文、执行权凭据、完整状态或断点。宿主负责给 Run 和工具使用安全的标识。模型回答通过独立的 `on_text` 传递。纯观察配置不进入恢复指纹。

## 6.2 执行链路

| 观察位置 | 事件含义 |
|---|---|
| Runtime | `attempt_started` 和 `attempt_finished` 包围本地执行。当前 Attempt 确认仓储终态后可发 `run_finalized`。管理操作或未进入 Runtime 的请求不会补造 Attempt 事件。 |
| AgentRunner | 区分启动、恢复、终态校验、正常完成、受限停止、故障和中断。复用 AgentUsage，未知用量保留未知步数。 |
| ReAct ModelNode | 观察实际上下文构建和拒绝，将本轮 step 关联到模型调用。 |
| 模型执行 | 记录调用边界、耗时、已报告 Token 或未知，区分失败和控制中断。直接调用没有图轮次时可省略 step。 |
| 工具执行 | 记录等待、派发前检查、确定结算、复用、当前执行路径上的核对与未知结果。按 call_id 关联，attempt_no 指工具尝试。已保存结果复用不会再次发布开始和完成。 |
| CommitTurn 与图保存器 | 合并前发 `turn_committing`，包含新轮次的图断点提交成功后发 `turn_committed`。恢复已提交轮次无需重新报告历史操作。 |

事件只供观察。未收到完成事件时不能自行推断失败、触发重试或恢复。工具结算、执行权和图持久化继续由原有组件保障。未新增数据库表、AgentState 字段或外部依赖。

## 6.3 进度和验收

[project_progress](../../../packages/harness/ai_read_harness/observability/progress.py) 接收最新 RunRecord 和事件序列，只处理当前 Run 最新 Attempt 的事件，按序号去重排序，分开更新每个工具。已知无有效执行者时传 `owner_active=False`。调用方仍需刷新权威 Run 信息，事件无法检测外部失权或进程崩溃。Agent 结束清空当前 Agent 活动，Run 完成以仓储为准。

[MemoryObserver](../../../packages/harness/ai_read_harness/observability/memory.py) 按实例默认保留最近 1024 条事件，所有 Run 共享容量，无法保证历史完整性。日志与示例见 [Harness README](../../../packages/harness/README.md)。进入 `backend/packages/harness`，设置 `$env:PYTHONPATH = "."`，运行 `python examples/direct_agent.py --observe`。默认离线输入实际得到 18 条事件及 `words=3`。

[观察测试](../../../tests/harness/test_observability.py) 覆盖异常与副本隔离、敏感内容过滤、并行工具、乱序重复、接管、终态、模型失败、取消、受限停止、并发与嵌套 Run、容量与迟到子任务。[图恢复测试](../../../tests/harness/storage/test_graph_recovery.py) 验证已结算工具的图写入丢失后，新 Attempt 只上报复用，模型轮次与轮次提交不重复。

### 验收结果

- 首轮 987 通过，1 项新增测试失败。取消时仓储可以先确认终态，随后图清理才报告中断。测试曾要求终态事件恰好是倒数第二条。修正为分别验证唯一终态、Attempt 结束和迟到活动不能重新激活展示。保留实际清理顺序。
- 观察专项 8 项通过。再次执行 `python -B -m pytest -p no:cacheprovider -q --tb=short -W error tests/harness tests/architecture -rs`，使用隔离临时 PostgreSQL 18，988 通过，0 失败，0 跳过，205.15 秒。临时服务已停止。
- Harness 源码、示例、Harness 和架构测试 Ruff 检查通过，本次涉及的 19 个 Python 文件格式检查通过，git diff --check 通过。另实测 `--observe --max-steps 1`，Agent 记录 AGENT_STEP_LIMIT，未派发工具，示例 Workflow 正常返回，Run 完成。
- 本次未改 App，未运行整个 backend 或真实模型集成。事件持久化、分布式追踪、外部监控和前端实时传输保持暂缓。
