# AI_read2 Harness 系统讲解

Harness 是 AI_read2 后端的可复用执行层。它定义如何运行一次任务、约束模型和工具调用、保存执行进度，以及如何解析、切分和检索文档。App 层把这些能力装配到阅读与图书导入业务中，并负责 HTTP 接口、用户和书籍授权、业务状态及外部服务连接。依赖方向是 `app → ai_read_harness`。

| 章节 | 读完能解释什么 |
| --- | --- |
| [01 阅读请求与 Run 调度](01-阅读请求与Run调度.md) | 一次提问走哪些函数，异步 Run 如何领取、取消、恢复和推送事件 |
| [02 Agent 循环与执行恢复](02-Agent循环与执行恢复.md) | 模型如何调用工具，预算在哪里校验，进程中断后从哪里继续 |
| [03 图书导入与混合检索](03-图书导入与混合检索.md) | 一本书如何变成可查询的证据，召回和重排分别如何降级 |
| [04 启动装配与源码验证](04-启动装配与源码验证.md) | 配置在哪里生效，如何从日志和测试核对行为 |

## 三条执行路径

```mermaid
flowchart LR
    H["阅读 API"] --> S["同步阅读轮次"]
    H --> Q["异步 reading Run"]
    Q --> W["Run Worker"]
    S --> R["ReadingService"]
    W --> R
    R --> A["原文问答工作流"]
    A --> P["Harness 混合检索"]
    A --> M["DeepSeek 阅读适配器"]
    B["图书导入 Worker"] --> C["Harness 解析与切分"]
    C --> I["PostgreSQL 片段与 Milvus 向量"]
    I --> P
    G["接入 run_agent 的宿主工作流"] --> L["Harness Agent Loop 或 LangGraph"]
    L --> T["模型适配器与授权工具"]
```

- **阅读问答**有同步接口和异步 Run 接口，两者最终调用 `ReadingService.run_turn`，执行改写、检索、生成和引用校验。异步路径在外面加上了持久化调度、运行事件与取消。 [同步入口](../../app/gateway/routers/reading.py) · [异步入口](../../app/gateway/routers/runs.py) · [阅读 Worker 装配](../../app/bootstrap/run_worker.py)
- **图书导入**由 `python -m app.worker` 消费图书任务。App 调用 Harness 的解析和切分，再写业务数据与向量索引。问答依赖导入生成的就绪索引。 [导入入口](../../app/worker/__main__.py) · [索引流程](../../app/modules/books/indexing.py)
- **通用 Agent**由宿主显式调用 `RunExecution.run_agent`，按需传入 LangGraph saver。当前阅读 Worker 注册的是固定的阅读工作流。通用工具、图恢复与答案片段事件可在测试中完整看到。 [接入点](../../app/modules/runs/execution.py) · [Agent 测试](../../tests/app/modules/runs/test_agent_loop.py) · [Run 集成测试](../../tests/app/modules/runs/test_runs.py)

## 源码地图

| Harness 位置 | 职责 |
| --- | --- |
| `run/`、`scheduler/` | Run 状态和转换、执行上下文、领取协议、轮询与协作取消。App 实现数据库仓库与业务回调。 |
| `runtime/runner.py` | 进入 Run 级中间件并在截止时间内执行宿主回调。 |
| `runtime/loop.py`、`runtime/graph.py` | 通用模型与工具循环，支持 Python 循环和 LangGraph 两种执行路径。 |
| `models.py`、`prompts/builder.py` | 模型请求、响应、消息、能力与调用协议，以及 Prompt 组装。 |
| `tools/`、`checkpoints/` | 工具绑定、可见工具视图、参数和输出校验，以及可持久化的工具调用状态。 |
| `middleware/`、`tracing/`、`events/` | 调用策略、观测钩子、追踪上下文和运行事件类型。当前 HTTP 事件流由 App 的 Run 仓库持久化。 |
| `threads/`、`rag/` | 线程键构造，以及文档解析、切分、召回融合和重排。 |

独立包的源码在 [ai_read_harness](../../packages/harness/ai_read_harness)，安装元数据在 [pyproject.toml](../../packages/harness/pyproject.toml)。`build/lib` 是构建产物。目录里也保留了少量预留文件，例如 `prompts/loader.py`、`prompts/registry.py`、`prompts/router.py`、`run/manager.py`、`run/service.py` 和 `storage/__init__.py`。App 当前的 Run 编排在 [modules/runs](../../app/modules/runs)，已有的父子运行用法可从 [Agent 测试](../../tests/app/modules/runs/test_agent_loop.py) 阅读。
