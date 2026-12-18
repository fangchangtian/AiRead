# 01｜Harness 目录与重构顺序

依据 [00 决策清单](00-Agent重构决策清单.md) A、B、D、F、G 组。项目是本地开发中的个人比赛作品。新 Agent 统一使用 LangGraph，不保留 Python Loop 后端、旧导入路径或旧断点兼容层。普通阅读工作流仍可独立运行。

**当前进度**　[agent/](../../packages/harness/ai_read_harness/agent/) 已建立空模块。实际运行仍走 [RunExecution.run_agent](../../app/modules/runs/execution.py) 的旧分支。以下是目标设计，建好目录不代表已切换执行引擎。项目作者负责 LangGraph 构建与 ReAct 流程。

## 1. 从阅读请求定位代码

以“结合上一章解释这段文字”为例。阅读工作流决定是否需要补充检索、允许访问哪本书以及如何生成引用。Agent 负责在授权范围和预算内取得补充材料。Run 负责执行权、超时与任务终态。即使 Agent 已经结束，读者仍可能在等待最终答案。

| 想改什么 | 优先查看 | 边界 |
|---|---|---|
| 规划预算、书籍范围、证据合并 | [agent_qa.py](../../app/modules/reading/workflows/agent_qa.py) | 阅读业务规则留在 app |
| 启动、恢复、执行依赖 | [02 解耦](02-Agent与Runtime解耦.md) | AgentRunner 驱动图，RunRunner 管理通用执行环境 |
| 图、节点、工具并发 | [03 编排](03-Agent编排机制.md) | 作者决定拓扑，执行层落实并发上限 |
| 重启后继续执行 | [04 状态](04-状态管理与断点恢复.md) | 区分图快照与工具持久化记录 |
| 页面进度、日志和追踪 | [05 可观测性](05-运行时可观测性.md) | 展示进度与恢复数据分开 |
| 上下文、阅读摘要及检索证据 | [06 协作](06-Context、Memory与RAG协作.md) | 本轮沿用现有行为 |

## 2. 第一阶段现状与目标目录

第一阶段完成了目录和导入整理。当前 `runtime/` 保留 runner.py、lifecycle.py、loop.py、graph.py 和包初始化文件。RunContext 直接从 `run/context.py` 导入，现有 AgentState、ToolCall、ToolResult 从 `checkpoints/state.py` 导入。下面的 RunCheckpoint 和新图状态将在第二阶段定义。

遥测已迁到 [observability/telemetry.py](../../packages/harness/ai_read_harness/observability/telemetry.py)。应用通过 [infra/observability](../../app/infra/observability/__init__.py) 装配，RunEvent 由 `events/models.py` 定义。通用 RunRunner 只管理中间件、资源与期限，不导入具体策略。

相对 [ai_read_harness/](../../packages/harness/ai_read_harness/)。省略包初始化文件和未调整的内部文件。

```text
ai_read_harness/
├── agent/
│   ├── runner.py                启动、恢复、驱动图
│   ├── state.py                 AgentState
│   ├── config.py                预算、执行限制
│   ├── dependencies.py          运行时依赖与回调
│   ├── strategies/react.py      作者定义图拓扑
│   ├── nodes/
│   │   ├── model_node.py
│   │   ├── tool_node.py
│   │   └── commit_turn.py
│   └── edges/routing.py          只读条件判断
├── runtime/
│   ├── runner.py                RunRunner
│   ├── lifecycle.py             通用生命周期
│   └── execution.py             通用执行协议
├── run/                         RunStatus、RunContext、仓储接口
├── checkpoints/state.py         RunCheckpoint、工具记录
├── events/
│   ├── models.py                Run 结束摘要
│   └── progress.py              进度事件与发布接口
├── observability/telemetry.py    日志上下文、耗时、追踪
├── middleware/
├── context/
├── rag/
├── tools/
├── prompts/
├── scheduler/
├── storage/
├── threads/
├── models.py
└── exceptions.py
```

不新增顶层 state/ 或通用 memory/，暂不拆 models.py。保留阅读业务已有的 [memory/](../../app/modules/reading/memory/) 和工具接口。规划中的 Memory 写入工具属于后续工作。

## 3. 旧编排调用方与移除条件

| 位置 | 当前依赖与保留能力 | 迁移目标与移除条件 |
|---|---|---|
| [runtime/graph.py](../../packages/harness/ai_read_harness/runtime/graph.py) → [runtime/loop.py](../../packages/harness/ai_read_harness/runtime/loop.py) | 图直接使用 _Progress、_decide 和 _resolve_call。循环还负责上下文、预算、中间件、工具校验与复用 | 提取共享能力到 Agent 状态、模型与工具执行接口。新图覆盖输入指纹、流式恢复、轮次提交和预算停止后，才移除旧驱动 |
| [execution.py](../../app/modules/runs/execution.py) | run_agent 选择 loop.run 或 drive_graph，agent_usage 另有 AgentLoop.checkpoint_usage 回退 | AgentRunner 接管驱动，用量读取切到新状态。RunExecution 继续校验执行权、记录工具和写入事件 |
| [agent_qa.py](../../app/modules/reading/workflows/agent_qa.py) | 构造 AgentLoop，设置允许工具和预算，处理 AgentLimitReached | 改用配置和依赖注入。确认规划输出仍不外发，检索证据可供最终答案引用 |
| [run_worker.py](../../app/bootstrap/run_worker.py) → [service.py](../../app/modules/reading/service.py) → [grounded_qa.py](../../app/modules/reading/workflows/grounded_qa.py) | Worker 绑定 supplement 和 RunGraphSaver。阅读工作流也用 graph_saver 驱动自己的图 | 调整 Agent 装配时保留阅读图。分别验证普通阅读与补充检索，再退出旧 Agent 分支 |
| [test_agent_loop.py](../../tests/app/modules/runs/test_agent_loop.py) | ScriptedModel、MemoryRepository 和 InMemorySaver 驱动循环及图，直接调用 drive_graph | 复用测试替身验证新入口的中断、恢复、工具顺序和流式草稿替换后，移除旧入口测试 |
| [test_runs.py](../../tests/app/modules/runs/test_runs.py) | legacy / graph 参数化测试及 Worker 接管场景 | 改为单引擎用例，在隔离库验证接管、结果未知、事件顺序及过期写入后移除双后端参数 |

### 开发顺序

| 顺序 | 工作 | 验收条件 |
|---|---|---|
| 0 | 第一阶段整理导入、迁移遥测、核对依赖 | [归档清单](任务清单/已完成/01-目录结构重构与旧架构清理.md) 记录基线与回归范围 |
| 1 | 从 runtime/graph.py 与 runtime/loop.py 提取状态语义，分开 AgentState 与 RunCheckpoint | 图中可直接读取决策进度，工具记录可按调用 ID 查询 |
| 2 | 定义配置、依赖与执行协议，复用上下文、工具校验、中间件、预算和流式输出 | 假模型和假工具可独立测试，Harness 不导入 app |
| 3 | 先完成工具记录与恢复，再由作者构建 LangGraph，接入 AgentRunner | 每个 Agent 最多同时执行 3 个工具，乱序完成后按调用顺序汇总，恢复时复用已保存结果 |
| 4 | 接入工具进度、SSE 和前端 | 可区分并发工具，关闭上报不改变结果 |
| 5 | 同步切换业务调用与测试，移除 runtime/graph.py 和 loop.py | 单一 LangGraph 引擎通过预算、中断和接管测试，旧入口无引用 |

旧任务无需迁移。切换前停掉本地旧 Worker，确保新 Worker 不接管旧格式任务，用新 Run 验收。可以隔离旧队列或使用独立测试库。无需为此清空书籍、索引或数据库。

## 4. 验证

在 backend/ 的项目 Python 环境执行。下列命令对应现有测试，后续新增的测试应由目录级命令一并收集。

```powershell
python -m pytest -q -rs tests/architecture tests/harness tests/app/modules/runs
python -m pytest -q -rs tests/app/modules/reading tests/app/infra/test_reading_tracing.py
rg -n 'runtime\.(graph|loop|state|context)|ai_read_harness\.tracing|AgentLoop|drive_graph' app packages/harness tests
```

迁移前用搜索结果列出调用方，切换后逐项核销。保留 [架构边界测试](../../tests/architecture/test_harness_boundary.py)。数据库集成用例被跳过时应记录原因，不能据此认定恢复验证已通过。
