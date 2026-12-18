# TASK-005：实现 Prompt Builder

## 1. 任务基本信息

- 任务编号：TASK-005
- 所属模块：Prompt Builder
- 所属阶段：阶段三
- 优先级：High
- 当前状态：已完成，2026-12-08 通过 Agent Loop 联调及隔离 PostgreSQL 回归。
- 前置依赖：[TASK-004](../blocked/TASK-004-阶段三Model-Adapter.md) 的模型请求契约和 [TASK-006](TASK-006-阶段三Tool-Registry.md) 的模型可见工具描述。

## 2. 任务目标

每次模型调用前，根据该轮选定的指令、用户输入、历史、工具结果、外部资料和工具定义生成结构化模型请求。为阶段四的收集、选择、压缩、预算与 Memory，以及阶段五的检索和重排结果，提供统一的组装输入。

## 3. 任务执行方案

从 Harness 的 [Prompt Builder](../../../../packages/harness/ai_read_harness/prompts/builder.py) 实现确定性的请求组装。默认策略提供原始历史的本轮视图。替换策略可选择历史、加入摘要或新增资料，原始会话记录保持独立。Builder 负责校验与组装，编排层负责调用策略并检查最终请求预算。

按角色、来源和调用关联区分各类内容。外部资料保留来源标识及可选引用元数据，以数据段进入模型请求。阅读业务的引用渲染及其对外结构继续沿用 [Grounded QA](../../../../app/modules/reading/workflows/grounded_qa.py) 的约定。

## 4. 执行清单

### 4.1 结构化组装

- [x] 定义组装输入，包含系统指令、当前用户输入、已选历史、工具交互、外部资料、当轮工具描述和预留输出。
- [x] 定义稳定的组装顺序。维持历史时间顺序、工具调用与结果的消息边界和 ID 配对，适配器按供应商格式编码。
- [x] 校验缺失当前用户输入、悬空工具结果、缺少结果的调用组和组内重复 ID。历史裁剪以完整的工具交互组为单位。
- [x] 定义外部资料的来源、引用标识和文本字段。验证文档、工具结果及历史摘要中的指令样式文本仍以数据角色进入请求。
- [x] 使 Builder 使用本轮输入生成独立请求，同一输入得到稳定结果。工具描述随请求传入，调用方可对最终请求进行完整计数。

### 4.2 策略接入与验证

- [x] 提供默认上下文输入及一个可替换策略的测试实现。第二次模型调用前由测试策略裁剪旧历史、加入一条带来源的资料。
- [x] 覆盖无历史、纯文本、多条资料、同轮多个工具结果、裁剪边界和工具结果配对错误。
- [x] 与 Agent Loop 联调并断言第二轮模型收到的结构化消息。比对原始历史和 checkpoint，确认本轮组装保持原始记录完整。
- [x] 验证组装后的消息和工具定义可以传给 Model Adapter 计数，保留输出预留供运行层判断请求是否能发送。

## 5. 验收标准

- 无工具与有工具的请求均能通过 Model Adapter 编码。相同组装输入得到相同请求，系统指令和当前问题始终处于规定位置。
- 外部资料可按来源追踪，裁剪后的历史保持工具调用与结果完整配对，拼装过程保持原始历史不变。
- 替换上下文策略后，第二轮请求按预期变化，能对完整请求计数。配对错误在模型调用前被发现。

## 6. 实际修改文件

- [Prompt Builder](../../../../packages/harness/ai_read_harness/prompts/builder.py) 提供 `PromptInput`、`PromptContext`、`PromptReference` 与 `build_prompt`。
- [Harness 单测](../../../../tests/harness/test_prompt_builder.py) 覆盖顺序、资料来源、工具配对和输入隔离。
- [DeepSeek 适配器测试](../../../../tests/app/infra/test_model_adapter.py) 增加两轮请求测试，核对出站消息、工具调用 ID、用量估算和 checkpoint 快照。
- [Agent Loop 测试](../../../../tests/app/modules/runs/test_agent_loop.py) 核对第二轮上下文变更前后，原始输入历史、已持久化的工具消息和工具结果均保持完整。
- 同步 [模块设计](../../03_技术设计/modules/README.md#prompt-builder)、[项目进度](../../04_项目进度/progress.md) 和 [交接记录](../../06_AI协作/handoff.md)。

## 7. 测试结果

2026-12-08 在 Windows、Python 3.13.5、pytest 9.2.0、Pydantic 2.14.3 和 HTTPX 0.28.1 下验证。从 `backend` 运行以下命令。Windows 异步回归需要允许 asyncio 创建本机回环套接字。

```powershell
python -B -m pytest -q -ra -o faulthandler_timeout=15 tests/harness/test_prompt_builder.py tests/harness/test_runtime.py tests/app/infra/test_model_adapter.py tests/app/modules/reading/test_reading_qa.py tests/architecture/test_harness_boundary.py
python -B -m pytest -q -ra -o faulthandler_timeout=20
ruff check --no-cache packages/harness/ai_read_harness/prompts/builder.py tests/harness/test_prompt_builder.py tests/app/infra/test_model_adapter.py
```

- 定向回归 45 通过、1 跳过。跳过用例是未配置隔离凭据的真实 DeepSeek 测试。
- 全量回归 224 通过、28 跳过。跳过用例依赖 DeepSeek 凭据、隔离 PostgreSQL 或 Redis 及 Milvus 配置。测试报告含一条 Starlette 的 AnyIO 弃用提醒。
- Ruff 检查通过。
- 2026-12-08 使用 Python 3.13.5、pytest 9.2.0 和临时隔离 PostgreSQL 复跑全量后端用例，317 通过、10 跳过。第二轮请求重组、checkpoint 消息和结果保留，以及 Worker 接管后的工具结果配对通过。跳过项依赖真实 DeepSeek、Redis、Milvus 或其他业务 PostgreSQL 测试配置。变更的 Agent Loop 测试文件通过 Ruff。 [复跑命令](TASK-007-阶段三Tool-Executor.md#7-测试结果)

## 8. 遗留问题

- 阶段四继续接入实际的上下文选择、压缩和 Memory 策略。

## 9. 任务完成总结

Prompt Builder 已作为 [Agent Loop](TASK-008-阶段三Agent-Loop.md) 的逐轮请求组装入口。替换策略可裁剪旧历史并注入带来源的资料。工具交互保持完整配对，原始历史与已提交结果保持完整。
