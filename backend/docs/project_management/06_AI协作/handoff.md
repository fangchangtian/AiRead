# 开发交接记录

## TASK-023 图书切分目录按方案重构

图书导入和评测继续调用 `ai_read_harness.rag.chunking.chunker.chunk_document`。`legacy` 与 `paragraph-v2` 共用 `structural_semantic/pipeline.py`，第二种独立算法尚未选定。[目录与验收记录](../02_任务管理/completed/TASK-023-图书切分目录按方案重构.md)

## 任务 08 单书端到端验收

- 在隔离 PostgreSQL、Redis、MinIO 和 Milvus 上使用真实模型与向量服务复跑。Memory 关闭和开启均命中全部六个目标引文，越权、无证据和重导行为符合标注。[验收与复跑](../02_任务管理/completed/08-端到端验收.md)

## TASK-016 阅读会话 Memory

- PostgreSQL 010 迁移增加单会话滚动摘要。同步 API 和异步 Run 共用 `READING_MEMORY_ENABLED`，默认关闭。隔离 PostgreSQL 定向回归 109 项通过、1 项跳过。[TASK-016 验收及复跑命令](../02_任务管理/completed/TASK-016-阶段四Memory.md)

## TASK-015 Token Budget

- 阅读问答的改写、生成和纠错在同一执行尝试内共享 `READING_TURN_MAX_TOKENS`，未设置时沿用窗口约束。真实用量缺失和发送前拒绝可分别定位。
- 旧 Loop 与 LangGraph 的隔离 PostgreSQL 接管验收通过，首轮用量未重复结算。全量回归 412 项通过、8 项跳过。取得独立 DeepSeek 凭据后运行真实校准用例。[TASK-015 验收与复跑命令](../02_任务管理/blocked/TASK-015-阶段四Token-Budget.md)

## TASK-014 上下文压缩

- 阅读 token 路径预算不足时尝试 `ExtractiveSummary`，摘要由已提交旧轮次提取，关联 `turn_id` 和覆盖边界。同步入口和 Run Worker 均通过长历史、引用校验与纠错测试。[压缩架构](../03_技术设计/architecture/上下文压缩架构.md)
- 两个 Agent 执行后端通过工具绑定的 `context_output_fields` 控制可选字段投影。最新工具组及原始工具结果可继续完整读取。隔离 PostgreSQL 回归 374 项通过、6 项跳过、2 项排除。[TASK-014 验收及命令](../02_任务管理/completed/TASK-014-阶段四上下文压缩.md)

## TASK-013 逐轮上下文构建

- 通用 Agent 的候选写入由 `AgentLoop.context_writers` 显式装配。新策略在请求组装后保护定稿内容，旧钩子继续支持追加内容及调整输出预留。两个执行后端复用发送前校验。[混合写入设计](../03_技术设计/architecture/上下文混合写入模式设计.md)
- 同步阅读和 Run Worker 使用 `bind_reading_callbacks`，由 `READING_CONTEXT_TOKEN_SELECTION_ENABLED` 切换选择策略。已知模型窗口仍执行最终检查。隔离 PostgreSQL 全量回归 368 项通过、6 项跳过、2 项排除。[TASK-013 验收和复跑命令](../02_任务管理/completed/TASK-013-阶段四上下文构建.md)

## TASK-012 上下文选择

- 两个 Agent 执行后端复用确定性选择，发送投影保留最新完整工具组，已提交工具结果保持完整。阅读 token 路径使用已授权的完整候选，并保持首次生成和纠错的证据集合一致。
- 同步与异步阅读共享 `READING_CONTEXT_SHARES` 配置。兼容供应商可设置 `READING_CONTEXT_WINDOW_TOKENS`。阅读累计额度结算由 TASK-015 跟进。[TASK-012 实现、验收及命令](../02_任务管理/completed/TASK-012-阶段四上下文选择.md)

## TASK-011 上下文收集与执行

- `ContextStrategy` 返回包含输入、输出及可选失败策略的 `ProviderStep`。`ContextStore` 向下游提供调用内候选、来源状态及已提交工具组。旧 `SelectContext` 继续可用。 [架构与目录](../03_技术设计/architecture/上下文收集与执行架构.md)
- 通用 Agent 两个执行后端与阅读同步、异步入口均已通过隔离验收。阶段四下游可以复用当前候选契约继续交付。 [TASK-011 验收及命令](../02_任务管理/completed/TASK-011-阶段四上下文收集.md)

## 2026-12-08 Middleware Engine

- 工作流通过 `RunRunner(engine=MiddlewareEngine(...))` 注册策略和观察者。模型请求在策略之后检查预算，工具参数在策略之后校验并落盘。直接单步驱动可从执行对象提供引擎。 [模块设计](../03_技术设计/modules/README.md#middleware-engine)
- 每次执行尝试结尾可读取结果、已保存的用量及终止原因。接管时旧尝试和新尝试分别上报。父子关系由装配方传入 `parent_run_id`。隔离 PostgreSQL 全量回归 317 通过、10 跳过。 [TASK-009](../02_任务管理/completed/TASK-009-阶段三Middleware-Engine.md)

## 2026-12-08 Agent Loop

- App 工作流使用 `RunExecution.run_agent(...)` 进入通用循环。外部驱动可用 `AgentLoop.step(...)` 推进单步，单个执行尝试按顺序驱动。新运行传入独立的输入、工具范围和预算。 [模块设计](../03_技术设计/modules/README.md#agent-loop)
- 阶段四通过 `SelectContext` 注入本轮历史、摘要和资料。`BeforeModel` 与 `BeforeTool` 继续可用，`RunMiddleware` 负责运行级资源管理。 [TASK-009](../02_任务管理/completed/TASK-009-阶段三Middleware-Engine.md)
- 隔离 PostgreSQL 验证了多工具决策接管、结果复用和事件顺序。全量回归 307 通过、10 跳过。 [TASK-008](../02_任务管理/completed/TASK-008-阶段三Agent-Loop.md)

## 2026-12-08 Tool Executor

- TASK-008 可用当轮 `ToolView` 创建 `ToolExecutor`，在 App Worker 中调用 `RunExecution.execute_tool(...)`。该入口负责校验、记录意图、复用结果和提交。明确失败通过 `ToolResult.error_code` 返回，超时或未知结果保留未决意图。 [模块设计](../03_技术设计/modules/README.md#tool-executor)
- 通用 Agent Loop 接入后，在独立 Run PostgreSQL 上复跑当前全量后端用例，317 通过、10 跳过。Worker 接管后复用已提交的工具结果，并以原调用 ID 回传模型。 [TASK-007](../02_任务管理/completed/TASK-007-阶段三Tool-Executor.md)

## 2026-12-08 Tool Registry

- `ToolRegistry.view(run_context, allowed_names=...)` 捕获当轮绑定。将 `view.model_tools()` 传给 Prompt Builder，使用同一个 `view.resolve(call.name)` 解析模型返回的名称。App 为父子运行分别确定工具名单。 [模块设计](../03_技术设计/modules/README.md#tool-registry)
- TASK-007 接入时从绑定读取 `retry_safe`，复用 `validate_arguments` 和 `validate_output`，再按 checkpoint 顺序调用异步 handler。全套离线回归 241 通过、28 跳过。 [TASK-006](../02_任务管理/completed/TASK-006-阶段三Tool-Registry.md)

## 2026-12-08 Prompt Builder

- 每次模型调用前使用 `build_prompt(PromptInput(...))` 组装请求。`PromptContext` 接收当轮选中的历史、摘要和资料，`tool_messages` 单独接收当前轮已完成的工具组。适配器离线联调已验证两轮请求和用量估算。 [模块设计](../03_技术设计/modules/README.md#prompt-builder)
- Agent Loop 在单步调用前重新选择 `PromptContext`。第二轮输入的裁剪及资料注入通过验收，原始输入历史以及 checkpoint 中已保存的工具消息和结果保持完整。 [TASK-005](../02_任务管理/completed/TASK-005-阶段三Prompt-Builder.md)

## 2026-12-08 Model Adapter

- 通用模型契约和 DeepSeek 适配通过离线回归。Prompt Builder 可使用 `ModelRequest`，Tool Registry 可提供 `ModelTool`，后续 Run 执行层按步骤映射供应商工具调用 ID 与 checkpoint ID。 [模块设计](../03_技术设计/modules/README.md#model-adapter)
- 复跑时未配置独立测试凭据 `TEST_DEEPSEEK_API_KEY`，真实服务用例跳过。任务卡已列出解除条件、命令和用量采集方式。 [TASK-004](../02_任务管理/blocked/TASK-004-阶段三Model-Adapter.md)

## 2026-12-07 文档交接

- 项目管理导航已建立，既有计划、技术选择、任务及验证材料可通过 [导航](../README.md) 查阅。
- 工作区已具备独立 Harness、Gateway、导入索引及单书问答。已归档历史回归与空库启动证据。 [整体进度](../04_项目进度/progress.md) · [任务 0 基线](../02_任务管理/completed/baseline/README.md)
- 下一项交付是单书真实联调及同语料复测。准备隔离的 PostgreSQL、Redis、对象存储、Milvus 和模型服务，使用可定位的文本与跨用户用例。 [待执行](../02_任务管理/todo/README.md) · [当前重点](../04_项目进度/current_focus.md)
- 核对分支 codex/task-0-baseline 与 codex/empty-db-bootstrap 后再安排主线交付。本次交接记录继承已有运行结果，业务回归日期见对应证据。 [历史进度](../04_项目进度/2026-12-02-项目状态.md)
