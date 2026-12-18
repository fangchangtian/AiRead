# Agent 重构决策清单

本表用于收集你的项目情况和设计选择。所有建议均待确认，空白表示未决定。原有 01–06 章仍保留，本文记录可能改变原方案的决定。

## A · 请先补充项目情况

| 编号 | 需要你提供的信息 | 你的回答 |
|---|---|---|
| A1 | 当前是个人实验、团队开发、试运行还是正式上线？有哪些环境和实际用户？ | 个人开发，属于比赛作品 |
| A2 | 已完成的会话、答案和引用要保留哪些？旧的排队中、运行中、已中断任务分别要继续、重新发起还是结束？ | 不需要保留 |
| A3 | 开发和部署环境能否使用数据库保存图断点？数据库不可用时，可否接受进程重启后丢失进度？ | 使用数据库保存，可接受 |
| A4 | 除阅读问答外，还有哪些工作流或外部项目调用旧接口？是否需要兼容旧导入路径、单步执行或暂停恢复？ | 没有其它项目调用旧接口，不需要兼容旧路径 |
| A5 | 当前和近期计划有哪些工具？哪些会写数据库、发消息或产生其他外部影响？能否按调用 ID 查询结果或去重？ | web查询工具，RAG检索工具（会写数据库），近期计划有memory工具（会写数据库） |
| A6 | 切换时能否暂停接收新任务，等旧任务结束？是否需要无停机发布或快速回退？ | 目前项目属于本地开发的未完成作品 |

## B · 执行引擎与职责

| 编号 | 建议 | 你的决定或补充 |
|---|---|---|
| B1 | 新 Agent 统一由 LangGraph 驱动，退出 Python Loop 和按 graph_saver 选择执行后端的分支。普通工作流仍可直接使用 Runtime。 | 赞成， LangGraph的构建我来主导，你只需建好目录 |
| B2 | AgentRunner 统一启动、恢复和驱动图。应用层 RunExecution 提供执行权检查、工具记录和事件写入，业务工作流选择策略和允许的工具。 | 赞成 |
| B3 | RunRunner 继续负责通用中间件、整体超时和资源清理。Harness 不反向导入 app。 | 赞成 |
| B4 | 开发和测试按需使用内存或无持久化模式。需要跨进程恢复的环境使用持久化存储，存储缺失时明确报错，禁止静默降级。 | 赞成 |
| B5 | 重建编排，复用已有模型请求构建、上下文选择、流式输出、预算、工具校验、结果复用、中间件和版本校验能力。 | 赞成 |

## C · 状态与断点恢复

| 编号 | 建议 | 你的决定或补充 |
|---|---|---|
| C1 | 合并 GraphState 与 _Progress，直接用 agent/state.py 中的 AgentState 建图，去掉嵌套的 progress JSON 字符串。 | 赞成 |
| C2 | AgentState 包含 input_version、history、decision、current_results、steps、reported_tokens、unreported_steps、answer、stop_reason。明确每个字段如何更新、校验、序列化和清空。 | 赞成 |
| C3 | 将现有 checkpoints/AgentState 的通用部分改名为 RunCheckpoint，保存业务恢复数据、pending_tool 和已完成工具记录。图中只保留当轮模型所需结果，不重复保存完整决策进度。 | 赞成 |
| C4 | RunStatus 独立管理任务生命周期。RunContext、attempt、revision、追踪信息和运行依赖不放入 AgentState。不新增根目录 state/。 | 赞成 |
| C5 | 调用前保存待执行记录，成功或已知失败后保存结果，再更新图。按稳定调用 ID 复用结果。结果未知时先核对或按工具安全策略处理，禁止盲目重试。 | 赞成 |
| C6 | 根据 A2、A8 选旧任务方案：等旧任务完成 / 临时保留旧版本处理存量 / 迁移并验证断点 / 经确认结束旧任务后重新发起。保留历史会话与删除数据分别决策。 | 项目处于未完成状体，可直接修改 |

## D · 图、节点与目录

| 编号 | 建议 | 你的决定或补充 |
|---|---|---|
| D1 | agent/ 下放 runner.py、state.py、config.py、dependencies.py。模型、工具、上下文和回调通过依赖注入提供。 | 赞成 |
| D2 | agent/strategies/react.py 只定义拓扑。START → model → tool 或 END，tool → 下一个 tool 或 commit_turn，commit_turn → model。达到限制时记录停止原因。 | 具体的react流程由我来主导，现阶段你只需要建立好目录 |
| D3 | agent/nodes/model_node.py 构建请求并调用模型。tool_node.py 每次处理一个工具。commit_turn.py 在当轮工具全部完成后按原顺序一次性提交消息。 | 最多同时执行三个工具 |
| D4 | agent/edges/routing.py 集中定义 after_model 和 after_tool。路由只读取状态并选择下一节点，不执行工具或写入存储。 | 赞成 |

## E · 进度与前端展示

| 编号 | 建议 | 你的决定或补充 |
|---|---|---|
| E1 | RunStatus 表达任务生命周期，AgentState 表达决策进度，ProgressEvent 记录实际发生的操作，Checkpoint 负责恢复。AgentPhase 从事件推导，不单独维护一份可写进度。 | 赞成 |
| E2 | 第一期在 events/progress.py 定义 tool_started、tool_completed、tool_failed。通过已保存结果检查后、实际调用前发布开始事件，结果保存后发布结束事件。复用结果不重复上报。 | 赞成 |
| E3 | 后续增加 agent_started、context_started/completed、model_started/completed、turn_committed、agent_stopped、agent_completed。区分预算停止、正常结束及整个 Run 的终态。 | 赞成 |
| E4 | 沿用现有事件表和 SSE。仓储分配 run_id、sequence、created_at、attempt。按需带 step、node、call_id、tool_name。进度与回答流独立，默认不暴露内部规划文本、原始参数或工具结果。 | 赞成 |
| E5 | 读者看到简明阶段。开发者可看策略、执行尝试、轮次、Token、耗时、工具和时间线。Agent 结束后仍可展示「正在生成带引用的回答」。 | 赞成 |
| E6 | SSE 和历史补读共用按序去重逻辑。接管时清除旧尝试的活动状态，按 call_id 匹配工具起止，终态覆盖旧进度。记录不完整时显示「最近确认的进度」。 | 赞成 |
| E7 | 关闭进度或普通上报失败不改变决策、工具调用次数和恢复结果。失去执行权、取消、超时仍按原规则处理。 | 赞成 |

## F · 可观测性与暂缓事项

| 编号 | 建议 | 你的决定或补充 |
|---|---|---|
| F1 | 将 tracing/telemetry.py 迁入 observability/，核对导入后清理旧目录。RunEvent 由 events 定义，日志和追踪关联 run_id、attempt、step、call_id、trace_id。 | 赞成 |
| F2 | 保留 events、observability、checkpoints 各自职责。统一或显式映射 timeout 与 timed_out。新增 tracing.py、metrics.py 等到确有需求时再拆。 | 赞成 |
| F3 | 本轮保留 models.py、现有 Context、RAG、阅读侧 memory 和工具接口。暂缓通用 memory/、模型拆包及其他 Agent 策略。 | 赞成 |

## G · 原六份文档如何处理

| 编号 | 建议 | 你的决定或补充 |
|---|---|---|
| G1 | 修改 [01 目录](01-Harness目录架构设计.md) 和 [02 解耦](02-Agent与Runtime解耦.md)，写明单引擎目标、职责和存量任务过渡方式。 | 赞成 |
| G2 | 重写 [03 编排](03-Agent编排机制.md) 和 [04 状态](04-状态管理与断点恢复.md) 的目标设计，保留原有中断恢复用例及验收要求。 | 关于03编排，具体的ReAct流程由我来主导 |
| G3 | 沿用 [05 可观测性](05-运行时可观测性.md) 的工具事件方案，更新入口及测试位置。[06 协作](06-Context、Memory与RAG协作.md) 暂不调整。 | 赞成 |

