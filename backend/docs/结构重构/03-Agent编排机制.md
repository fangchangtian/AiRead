# 03｜Agent 编排的开发边界与工具并发

[决策清单](00-Agent重构决策清单.md) B1、D2、G2 明确由项目作者主导 LangGraph 构建和 ReAct 流程。本章只约定各模块交接的数据和可验证的执行行为。现有目录是空骨架，不预设节点顺序、边、循环方式、并发调度算法或图的结束条件。

## 1. 打开哪个文件

| 文件 | 设计职责 | 作者可自行决定的内容 |
|---|---|---|
| [strategies/react.py](../../packages/harness/ai_read_harness/agent/strategies/react.py) | 集中表达图结构 | 入口、分支、汇合、终止及中断位置 |
| [nodes/model_node.py](../../packages/harness/ai_read_harness/agent/nodes/model_node.py) | 通过注入的模型能力取得决策，遵守预算 | 何时请求模型、如何表达节点输出 |
| [nodes/tool_node.py](../../packages/harness/ai_read_harness/agent/nodes/tool_node.py) | 将获准调用交给执行层，按调用 ID 关联结果 | 单个或一组调用怎样交给图执行 |
| [nodes/commit_turn.py](../../packages/harness/ai_read_harness/agent/nodes/commit_turn.py) | 预留整轮结果整理位置 | 是否作为独立节点以及提交时机 |
| [edges/routing.py](../../packages/harness/ai_read_harness/agent/edges/routing.py) | 只读状态并返回路由判断 | 条件、名称、目标及数量 |
| [runner.py](../../packages/harness/ai_read_harness/agent/runner.py) | 统一启动和恢复，转发事件与结果 | 图工厂的具体接口 |

旧 [graph.py](../../packages/harness/ai_read_harness/runtime/graph.py) 和 [loop.py](../../packages/harness/ai_read_harness/runtime/loop.py) 用于查阅已有行为。新图无须复制旧图的串行工具循环，也无须保留两份编排。

## 2. 图与执行层交换什么

- **状态**　使用 [AgentState](04-状态管理与断点恢复.md) 表达当前决策、轮次、结果和预算。每个并发分支只提交自己负责的调用结果，禁止用各自读到的旧列表覆盖其他结果。
- **依赖**　通过 [dependencies.py](../../packages/harness/ai_read_harness/agent/dependencies.py) 提供模型、允许的工具视图、上下文和运行接口。数据库连接与回调不进入图快照。
- **限制**　[config.py](../../packages/harness/ai_read_harness/agent/config.py) 表达模型步数、Token、期限和工具并发限制。模型决策轮次与工具个数分别统计。达到预算后保留停止原因，恢复不能重置预算。
- **结果**　最终回答、停止原因、已上报 Token 和用量缺失次数交回调用方。阅读规划阶段只补充证据，最终引用由阅读工作流处理。

## 3. 最多同时执行三个工具

D3 规定并发上限为 3。本文按**单个 Run 同时实际执行的工具调用总数**解释，所有工具类型合计。若需要所有 Worker 共享全局配额，应另行定义范围。一次决策可以请求超过三个工具，多出的调用等待空位。存在依赖或写入冲突的工具可以串行。

下面用四个调用验证上限和顺序。表中为一种允许的执行轨迹，字母表示模型原始调用序号。示例假设调用相互独立，且均已授权。

| 时刻 | 发生的事 | 活动调用 | 已保存结果 |
|---|---|---|---|
| 1 | A、B、C 开始，D 等待 | A、B、C | 无 |
| 2 | B 先完成并保存 | A、C | B |
| 3 | D 获得空位 | A、C、D | B |
| 4 | C 和 D 先后完成 | A | B、C、D |
| 5 | A 最后完成 | 无 | A、B、C、D |

页面时间线可按实际完成顺序显示 B、C、D、A。向模型提交本轮工具消息时按 A、B、C、D 匹配原请求，确保每个请求仅对应一条结果消息。工具名可能重复，不能用名称或完成次序代替调用 ID。

### 并发下的关键约束

1. 使用 Run ID、模型决策轮次和原始调用序号生成稳定的内部 call_id。模型供应商调用 ID 只用于协议消息配对。重试和 Worker 接管不重新编号。
2. 先查已保存结果，再按执行策略处理未完成的调用。等待中的任务在实际启动前重新检查期限、取消状态与执行权。复用结果不产生新的执行事件。
3. 并发合并按 call_id 去重。相同 ID 返回冲突内容时报告不一致。相同工具名、不同调用 ID 的两条结果都要保留。
4. 有明确失败结果的调用可按工具契约返回错误。外部写入结果未知时遵循 [04 的恢复规则](04-状态管理与断点恢复.md)，不能为了补齐一轮消息而重发写入。
5. 不在模型或工具网络请求期间持有数据库更新锁。写入工具记录时才进行短事务合并。失去执行权后停止派发，拒绝旧尝试提交结果。

## 4. 如何验收作者实现的图

建议在 tests/harness/agent/ 为新接口补独立测试。现有 [test_agent_loop.py](../../tests/app/modules/runs/test_agent_loop.py) 提供回归场景，[test_tool_execution.py](../../tests/app/modules/runs/test_tool_execution.py) 与 [test_runs.py](../../tests/app/modules/runs/test_runs.py) 验证执行和接管。

- [ ] 假模型直接给出答案时，工具调用次数为零。
- [ ] 用四个可阻塞的假工具记录实时活动数。前三个未释放时第四个不能启动，释放后能继续，峰值不超过 3。至少验证一种允许并行的场景确实发生并行。
- [ ] 强制乱序完成并重复投递一个结果。模型消息顺序与原始请求相符，整轮只提交一次。
- [ ] 已保存 B 后中断，恢复时 B 不重发。其他调用分别按各自记录处理。
- [ ] 一个工具返回已知错误时不丢失其他结果。等待期间取消后，排队工具不再启动。
- [ ] 模型中间件修改请求后仍重查预算，规划文本不会通过进度事件泄露。

在 backend/ 运行现有回归入口。下列命令本身不能证明新增并发场景已覆盖。

```powershell
python -m pytest -q -rs tests/app/modules/runs tests/harness tests/architecture
```
