# TASK-006：实现 Tool Registry

## 1. 任务基本信息

- 任务编号：TASK-006
- 所属模块：Tool Registry
- 所属阶段：阶段三
- 优先级：High
- 前置依赖：TASK-002 的 `RunContext` 与 [Harness/App 分层约定](../../03_技术设计/architecture/Harness与App分层及运行机制设计.md)。与 [TASK-004](../blocked/TASK-004-阶段三Model-Adapter.md) 和 [TASK-007](TASK-007-阶段三Tool-Executor.md) 对齐工具描述和解析接口。
- 当前状态：2026-12-08 实现与离线验收完成。

## 2. 任务目标

提供通用的工具注册、查找和可见范围管理。每轮展示给模型的工具与该轮执行时可解析的工具使用同一份视图。后续 MCP 发现、检索工具和子 Agent 工具范围均可沿用注册契约。

## 3. 任务执行方案

在 Harness 定义工具描述、绑定和调用端口。模型侧描述包含稳定工具名、说明和输入 Schema，可保留可选输出 Schema。运行时绑定记录来源、异步调用实现和安全重试能力。App 负责装配工具来源并确定业务授权范围，Registry 按运行配置构造工具视图。

用同一份视图列出该轮的模型可见描述并解析其调用。约定本地及外部工具的命名与冲突策略，避免注册顺序改变同名调用的目标。阶段三用本地实现和模拟远端来源验证注册协议，阶段五接入真实 MCP 发现与更新。

## 4. 执行清单

### 4.1 注册与模型描述

- [x] 定义稳定工具标识、说明、输入 JSON Schema 及可选输出 Schema。明确阶段三支持的 Schema 校验方式，与 Executor 共用同一约定。
- [x] 定义工具绑定，包含来源、异步调用目标和重试能力。默认将工具视为无法安全重试，声明由可信运行时配置提供。
- [x] 实现注册、列出和按标识解析。拒绝非法标识、非法 Schema 和重复绑定，确保工具清单的顺序确定。
- [x] 为不同工具来源约定命名空间。需要供应商名称映射时，明确转换后冲突的检测以及反向解析规则。

### 4.2 运行视图与扩展接入

- [x] 实现基于运行授权范围的工具视图，统一模型描述和执行解析。给进行中的调用保留一致的绑定，新的视图按明确定义的边界生效。
- [x] 提供通过注入接收外部来源定义和绑定的入口。用模拟远端验证描述和调用目标可通过现有注册流程绑定。
- [x] 验证两个 Run 或父子 Run 能看到不同的工具集合。缺失或不可见工具的解析失败应具有明确行为。
- [x] 覆盖重复注册、命名冲突、非法 Schema、视图隔离及注册更新对已有视图的影响。

## 5. 验收标准

- 本地工具与模拟远端工具均可注册、列出、转换成模型描述并解析到正确的调用目标。
- 同轮模型可见范围与执行解析一致。跨 Run 的工具范围独立，未授权工具不可解析，配置更新遵循约定的视图边界。
- 冲突和非法描述在注册或构建视图时得到可诊断的错误，Harness 架构边界测试通过。

## 6. 实际修改文件

- 新增 [Registry 实现](../../../../packages/harness/ai_read_harness/tools/registry.py) 和 [公开接口](../../../../packages/harness/ai_read_harness/tools/__init__.py)。在 [Harness 依赖](../../../../packages/harness/pyproject.toml) 中声明 JSON Schema 校验库。
- 新增 [注册与视图回归](../../../../tests/harness/test_tool_registry.py)，覆盖本地和模拟远端环节、授权与配置隔离、工具名称及 Schema 校验。
- 更新 [Tool Registry 设计](../../03_技术设计/modules/README.md#tool-registry)、[项目进度](../../04_项目进度/progress.md) 及 [交接记录](../../06_AI协作/handoff.md)，同步上游和下游任务对本卡的链接。

## 7. 测试结果

在 `backend` 目录以 Windows PowerShell 运行，Python 3.13.5、pytest 9.2.0、jsonschema 4.24.0。

```powershell
python -B -u -c 'import asyncio, pytest; asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); raise SystemExit(pytest.main())' -q -rs -p no:cacheprovider tests
```

全套回归 241 通过、28 跳过，包含 17 个 Tool Registry 用例和 Harness 架构边界检查。跳过项需要隔离的 PostgreSQL、Redis、Milvus 或 DeepSeek 配置。Starlette 的测试客户端产生一项既有弃用提示。Windows 沙箱内的异步测试遇到回环 socket 初始化阻塞，最终结果来自允许本地回环的测试运行。

Ruff 默认及导入规则检查通过，Setuptools 包发现包含 `ai_read_harness.tools`。

## 8. 遗留问题

TASK-007 从同一份 `ToolView` 解析绑定并复用参数与输出校验。TASK-008 在每轮装配视图并保留到该轮工具调用完成。真实 MCP 工具发现与绑定在阶段五接入。

## 9. 任务完成总结

本地和模拟远端绑定可经同一注册入口发布为既有 `ModelTool`，并从模型使用的名称解析到对应异步 handler。显式运行名单控制工具可见范围，已发布视图保留当轮绑定。工具命名、Schema 方言、调用端口和重试语义已记录在模块设计中。
