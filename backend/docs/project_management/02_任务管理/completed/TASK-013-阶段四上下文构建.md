# TASK-013：接入逐轮上下文构建

## 1. 任务基本信息

- 任务编号：TASK-013
- 所属模块：上下文构建
- 所属阶段：阶段四
- 优先级：High
- 当前状态：2026-12-09 实现与隔离 PostgreSQL 回归完成。
- 前置依赖：TASK-005 的 `build_prompt`、TASK-008 的模型步骤及 TASK-010 的共用模型节点。与 [TASK-012](TASK-012-阶段四上下文选择.md)、[TASK-015](../blocked/TASK-015-阶段四Token-Budget.md) 对齐投影、载荷渲染和计数接口。[阶段四设计 §3.3](../../03_技术设计/architecture/阶段四上下文工程设计.md#33-上下文构建) · [混合写入方案](../../03_技术设计/architecture/上下文混合写入模式设计.md)

## 2. 任务目标

将选中内容构建为模型实际收到的结构化请求，保留来源映射、权限边界及工具配对。通用 Agent 的原循环与图模型节点使用共同入口；单书阅读同步接口和异步 Run 共用上下文装配，并保留现有回答 JSON 与引用语义。

## 3. 任务执行方案

Harness 继续使用 `PromptInput`、`PromptContext` 与 `build_prompt`。App 负责把阅读投影渲染为现有 `question`、`history`、`policy`、`evidence` 结构及可选摘要，并保存本轮可见 `EvidenceTable` 子集。选择器使用同一实际请求编码器评估候选，最终校验在中间件之后完成。[Prompt Builder](../../../../packages/harness/ai_read_harness/prompts/builder.py) · [阅读工作流](../../../../app/modules/reading/workflows/grounded_qa.py) · [DeepSeek 适配器](../../../../app/infra/llm/deepseek.py)

## 4. 执行清单

### 4.1 构建通用请求

- [x] 审查 `AgentLoop._decide` 与图模型节点的现有调用链。定义投影到 `PromptInput` 的映射，使旧策略继续按其原有上下文产生请求。
- [x] 用 `build_prompt` 渲染可信指令、历史、当前问题、参考资料、当轮工具定义和工具消息投影。原文、摘要、工具结果及外部内容作为数据编码，保留来源 ID 和角色边界。
- [x] 构建时保留供应商调用 ID 与 Runtime 执行 ID 的既有映射。校验调用顺序、结果完整性和当轮工具视图。对有工具和无工具两条路径验证 `ModelRequest`。
- [x] 与 TASK-015 明确校验职责。中间件执行后复核模型、工具视图、必需内容与配对关系，使用实际发送的载荷检查预算。用中间件扩充资料、改变必需字段等用例覆盖拒绝路径。

### 4.2 阅读生成与纠错装配

- [x] 在 `grounded_qa` 分别实现改写、生成、纠错的渲染入口，保留当前 JSON 模式、读取偏好白名单、查询改写回退及每段引文字段解析。
- [x] 按实际选中证据构造 `EvidenceTable` 可见子集，保留原编号、原文及定位元数据。纠错复用生成阶段映射，可舍弃可选历史以腾出预算。
- [x] 将模型输出交给既有引用验证。覆盖模型引用已裁剪证据、引用其他版本和自行生成未知编号。持久化仍使用合规的原文快照，`evidence_count` 保持原始候选语义，实际送模数另行观测。
- [x] 配合 TASK-015 共享载荷编码，在 HTTP Mock 校验改写纯文本模式和生成、纠错 JSON 模式的完整载荷，验证读取的输入计数与发送路径一致。
- [x] 经 `app/bootstrap/reading.py` 及现有回调入口，使同步阅读和 `Run Worker` 装配同一策略与配置版本。为新请求提供阶段四策略开关，在途 Run 沿既有版本规则恢复或排空。

### 4.3 端到端用例

- [x] 用脚本模型跑包含旧历史、带来源的资料与两轮工具交互的工作流。断言实际请求内容、调用配对和原始记录，比较图与原循环的构建行为。
- [x] 用长阅读追问覆盖改写、首答无效、纠错、提交与历史重放。检查当前索引换版、生成证据不足及旧引用定位的回归。运行 `test_prompt_builder.py`、`test_agent_loop.py`、`test_reading_qa.py` 及相关 Run 回归。

## 5. 验收标准

- 两个 Agent 执行后端产生相同的可见上下文和有效的工具配对结构。中间件后的最终请求仍符合模型、工具、引用及预算约束。
- 同一阅读轮次的生成、纠错和最终校验引用同一份可见证据。未知和未送模编号被拒绝，`turn_id` 幂等、旧引用定位与现有 HTTP 契约通过回归。
- 同步阅读与异步 Run 可用同一阶段四策略，对旧策略的切换保留配置版本及既有历史兼容。

## 6. 实际修改文件

- `packages/harness/ai_read_harness/context/{writes,selection}.py` 和 `middleware/context.py` 提供候选 `prefer`、`omit` 和请求定稿校验。候选调整由工作流经 `AgentLoop.context_writers` 显式装配。未知和必需候选无法被改动，排除优先于偏好。
- `packages/harness/ai_read_harness/runtime/{loop,graph}.py` 共用定稿与预算校验。默认图指纹保持兼容。启用候选调整的图 Run 在指纹中记录上下文策略版本和启用状态。旧模型钩子仍可追加内容或调整输出预留，同时保护系统消息、当前问题和工具交互。
- `app/bootstrap/{settings,registry,reading,run_worker}.py`、`app/gateway/routers/reading.py` 与 `config/local.env.example` 统一阅读策略装配和配置版本。`READING_CONTEXT_TOKEN_SELECTION_ENABLED` 默认启用。关闭后恢复字符选择，模型窗口已知时仍在发送前检查。切换策略前按既有配置版本规则排空旧 Run。
- `app/modules/reading/workflows/grounded_qa.py` 从共用发送入口对改写、生成和纠错进行最终窗口检查。生成和纠错复用相同的 `EvidenceTable` 可见映射，计数与发送复用现有适配器载荷。
- `tests/app/modules/{test_agent_loop,test_reading_qa,test_runs}.py` 覆盖两个执行后端的请求一致性、受保护字段、候选冲突、阅读策略切换、发送格式及纠错引用。

## 7. 测试结果

2026-12-09 使用 Windows、Python 3.13.5、pytest 9.2.0 和临时隔离 PostgreSQL 18.3，后端全量回归 **368 通过、6 跳过、2 排除**，Ruff 检查通过。跳过项为 Milvus 和完整导入依赖，排除项为实时 DeepSeek 和真实 Redis。保留一条既有 Starlette 弃用提示。临时数据库已清理。

从 `backend` 目录执行。将 `TEST_RUN_POSTGRES_URL`、`TEST_READING_POSTGRES_URL` 和 `TEST_KEYWORD_POSTGRES_URL` 指向各自的隔离库。

```powershell
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
python -B -u -c 'import asyncio, pytest; asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); raise SystemExit(pytest.main())' -p pytest_asyncio.plugin -q -rs -p no:cacheprovider -o faulthandler_timeout=25 tests -k 'not live_deepseek and not real_redis'
```

## 8. 遗留问题

阅读轮次累计用量结算和供应商实际用量校准由 [TASK-015](../blocked/TASK-015-阶段四Token-Budget.md) 跟进。真实模型验收使用 [TASK-004](../blocked/TASK-004-阶段三Model-Adapter.md) 的独立配置。

## 9. 任务完成总结

通用 Agent 两个执行后端产生一致的逐轮请求，获准的候选调整在组装前生效，发送前拦截必需内容变更和超限请求。同步阅读和 Run Worker 共用策略开关，纠错和历史重放继续使用本轮可见证据及已保存引用快照。
