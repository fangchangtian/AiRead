# TASK-015：实现统一 Token Budget

## 1. 任务基本信息

- 任务编号：TASK-015
- 所属模块：Token Budget
- 所属阶段：阶段四
- 优先级：High
- 当前状态：开发与隔离 PostgreSQL 验收已完成。真实 DeepSeek 用量校准因缺少独立测试凭据阻塞。
- 前置依赖：[TASK-004](../blocked/TASK-004-阶段三Model-Adapter.md) 的模型能力、输入计数和实际用量契约，以及 [TASK-008](../completed/TASK-008-阶段三Agent-Loop.md) 的运行预算。计数和预检接口可先行开发，独立 DeepSeek 测试凭据用于真实用量校准。[阶段四设计 §3.5](../../03_技术设计/architecture/阶段四上下文工程设计.md#35-token-budget)

## 2. 任务目标

统一上下文窗口预检、发送前检查和运行用量结算。覆盖通用 Agent 与阅读改写、生成、纠错等模型调用。对固定窗口、限额耗尽、实际用量缺失和故障恢复给出明确行为，将计数精度和真实用量分别记录。

## 3. 任务执行方案

Harness 提供预算与计数接口，复用 `ModelCapabilities`、`InputTokenCount`、`ModelUsage` 和现有 Loop 限额语义。App 的阅读模型入口为实际发送载荷提供计数和用量，现有 `ReadingChat.complete` 的签名和业务异常映射继续可用。设计采用与已记录用量相关的 Run 预算，跨崩溃的严格供应商计费上限需另有持久化预留和对账。[模型契约](../../../../packages/harness/ai_read_harness/models.py) · [Agent Loop](../../../../packages/harness/ai_read_harness/runtime/loop.py) · [阅读模型契约](../../../../app/modules/reading/contracts.py)

## 4. 执行清单

### 4.1 预算计算与计数

- [x] 盘点通用模型请求和阅读改写、生成、纠错的实际发送字段，记录各阶段输出预留。阅读沿用改写 512、生成和纠错 2048，使用模型窗口、输出能力与标注精度的请求计数。
- [x] 定义预检返回值。取模型窗口扣除必要安全余量后的值与 Run 剩余额度中的较小值，再扣输出预留与必需请求计数，提供可选内容额度。无总额度时单次窗口、期限和最大步数继续有效。
- [x] 为阅读内部模型调用提供文本与 `ModelUsage` 返回。使用与发送相同的载荷编码器计数，包括通用 Agent 的工具 Schema，以及模型消息、中文文本、阅读 JSON 模式和供应商封装开销。
- [x] 硬额度要求模型有可计量入口和已知窗口。预检识别窗口或输出上限不足、累计额度不足和历史用量未知。阅读继续沿用现有业务错误，改写被拒绝时回退到原问题。

### 4.2 发送、结算与恢复

- [x] 完成候选增量预检与发送前最终重计，保留通用 Agent 中间件后的校验。离线测试验证正好等于上限时发送，超出一个计数单位时拒绝相应的模型调用。
- [x] 发送前检查输入与输出预留，回复后按实际用量结算。缺少 `total_tokens` 但输入和输出均已报告时取二者之和。截断或引用校验失败的回复仍计入已报告用量。
- [x] 通用 Agent 保留硬额度模式下 `AGENT_USAGE_UNKNOWN` 的终止行为。无硬额度时记录未报用量；估算值保持明确标注。进入模型适配器后遇到超时、流中断或取消时记录用量未知，预检拒绝发生在该记录边界之前。
- [x] 阅读轮次内改写、生成及纠错共享 `READING_TURN_MAX_TOKENS`；改写额度不足时回退，纠错额度不足时跳过本次模型调用。当前摘要策略为提取式，可选模型摘要后续启用时沿用同一结算入口。
- [x] 复用 Loop 与图 checkpoint 的已记录用量。从已经保存的模型决策恢复时验证用量不重复结算，并记录供应商接受请求但用量尚未保存时的重试边界。

### 4.3 测试与校准

- [x] 用 Fake Adapter 和 HTTP Mock 覆盖精确值、估算值、未知窗口、缺失用量、中文、长工具 Schema、前置钩子扩充载荷、JSON 纠错以及输出截断。
- [x] 复跑 `test_model_adapter.py`、`test_agent_loop.py`、`test_reading_qa.py` 的离线用量、恢复与模型请求边界测试。记录测试命令、实际通过和排除项。
- [ ] 有独立 DeepSeek 凭据后，用固定中文问答及工具调用对照请求计数和实际 `prompt_tokens`、`completion_tokens`。记录模型配置、误差、最终安全余量和校准结果。

## 5. 验收标准

- 完整请求按发送格式计数，包含工具 Schema 与输出预留。任何确认超窗或超额的请求都在网络调用之前被拦截。
- 有真实用量时准确结算，缺失或估算状态明确可查。阅读轮次的多个模型调用共享额度，恢复场景以已提交用量为准。
- 离线测试可独立通过。真实模型校准的实际证据、凭据阻塞及未校准参数单独记录，供灰度验收核对。

## 6. 实际修改文件

- [预算策略](../../../../packages/harness/ai_read_harness/context/budget/policy.py) 承接原 `context/budget.py` 的请求检查，新增 `preflight_budget`，返回计数精度、输入上限、可选内容额度和拒绝原因。Agent Loop 的原入口已调用该预检。
- [包入口](../../../../packages/harness/ai_read_harness/context/budget/__init__.py) 保留 `ai_read_harness.context.budget` 的原有导入。已报告用量及剩余额度计算集中于 [usage.py](../../../../packages/harness/ai_read_harness/context/budget/usage.py)。
- [预算单元测试](../../../../tests/harness/context/test_budget.py) 覆盖窗口与累计额度边界、估算安全余量、输出限制、未知窗口和未报用量。
- [阅读预算接入](../../../../app/modules/reading/context/budget.py)、[阅读问答](../../../../app/modules/reading/workflows/grounded_qa.py) 与 [DeepSeek 适配器](../../../../app/infra/llm/deepseek.py) 共享实际上送的载荷计数与同一轮次用量。现有 `ReadingChat.complete` 仍返回文本，新计量入口在非法或截断回复上保留可解析的供应商用量。
- [共用装配](../../../../app/bootstrap/reading.py)、[配置版本](../../../../app/bootstrap/registry.py)、[模型设置](../../../../app/core/settings.py) 和 [环境示例](../../../../config/local.env.example) 接入可选上限 `READING_TURN_MAX_TOKENS`。默认关闭累计上限，配置启用后加入 Run 配置版本。
- [阅读预算回归](../../../../tests/app/modules/reading/test_reading_budget.py) 覆盖同轮额度、跨轮隔离、改写回退、纠错额度不足、未知用量、截断结算、已超额回复和共用回调装配。
- [Agent Loop](../../../../packages/harness/ai_read_harness/runtime/loop.py) 增加 `agent_model_usage_unknown` 日志。仅在已进入模型适配器且调用失败的路径记录相关错误、步骤和尝试编号，并保留原错误及取消语义。
- [Worker 接管测试](../../../../tests/app/modules/runs/test_runs.py)、[Loop 测试](../../../../tests/app/modules/runs/test_agent_loop.py) 和 [模型适配器测试](../../../../tests/app/infra/test_model_adapter.py) 补齐接管预算边界、预检拒绝与中断的区分、长 Schema 估算和真实模型校准入口。

## 7. 测试结果

2026-12-09 从 `backend` 执行。同步预算、上下文、组装和分层测试 32 项通过，Ruff 通过，包发现包含 `ai_read_harness.context.budget`。离线异步回归 89 项通过，明确排除一项真实 DeepSeek 测试。沙箱中的 Windows 事件循环初始化超时，允许本地回环后复跑通过，另有一条既有 Starlette 弃用提示。

```powershell
python -B -m pytest -q -p no:cacheprovider tests/harness/context/test_budget.py tests/harness/context/test_selection.py tests/harness/context/test_compression.py tests/harness/test_prompt_builder.py tests/architecture/test_harness_boundary.py
ruff check packages/harness/ai_read_harness/context/budget tests/harness/context/test_budget.py
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
python -B -c 'import asyncio,pytest; asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); raise SystemExit(pytest.main())' -p pytest_asyncio.plugin -q -p no:cacheprovider -o faulthandler_timeout=15 tests/app/modules/runs/test_agent_loop.py tests/app/modules/reading/test_reading_qa.py tests/app/infra/test_model_adapter.py -k 'not live_deepseek'
```

阅读累计预算接入后复跑为 **119 项通过、1 项真实 DeepSeek 测试排除**，变更文件 Ruff 检查通过。用 HTTP Mock 确认读模型输出截断仍回传用量，且剩余额度不足时没有纠错请求。Windows 离线复跑命令如下。

```powershell
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
python -B -c 'import asyncio,pytest; asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); raise SystemExit(pytest.main())' -p pytest_asyncio.plugin -q -p no:cacheprovider -o faulthandler_timeout=15 tests/app/modules/reading/test_reading_budget.py tests/app/modules/reading/test_reading_qa.py tests/app/infra/test_model_adapter.py tests/app/modules/runs/test_agent_loop.py tests/harness/context/test_budget.py tests/architecture/test_harness_boundary.py -k 'not live_deepseek'
```

2026-12-09 收尾验收使用 Windows、Python 3.13.5 与临时 PostgreSQL 18.3。全量后端回归 **412 项通过、8 项跳过**，Ruff 通过。跳过项为真实 DeepSeek、Redis、Milvus 或依赖它们的导入集成，另有一条既有 Starlette 弃用提示。

旧 Loop 和 LangGraph 各验证两种接管结果。首轮决策已提交并报告 10 token，旧 Worker 在工具执行前失去租约。接管后工具仅执行一次，首轮模型没有重调。总上限 39 时第二轮预留只差 1 token，模型调用次数保持为 1，已报告用量保持 10。总上限 40 时第二轮请求恰好通过，模型调用总次数为 2，最终已报告 18 token。预检拒绝不会记录为已进入模型适配器后的未知用量。

从 `backend` 复跑，先将 `TEST_RUN_POSTGRES_URL`、`TEST_READING_POSTGRES_URL`、`TEST_KEYWORD_POSTGRES_URL` 指向隔离 PostgreSQL。

```powershell
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
python -B -c 'import asyncio,pytest; asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); raise SystemExit(pytest.main())' -p pytest_asyncio.plugin -q -rs -p no:cacheprovider -o faulthandler_timeout=25 tests
```

## 8. 遗留问题

- 真实用量校准需要 `TEST_DEEPSEEK_API_KEY`。测试已准备固定中文文本、工具请求、工具回传与阅读 JSON 样本，输出模型配置指纹、估算值、实测用量和样本中的最大低估值。取得独立凭据后运行下列命令，记录结果并核对安全余量，再归档本任务。额外估算安全余量目前为零。
- 预算恢复以已提交 checkpoint 为准。调用已进入供应商、用量尚未返回或写入时，接管仍可能重新调用。阅读轮次的累计用量在单次执行尝试内有效。跨故障的供应商计费硬上限需要持久化预留及对账。

```powershell
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
python -B -c 'import asyncio,pytest; asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); raise SystemExit(pytest.main())' -p pytest_asyncio.plugin -q -s -rs -p no:cacheprovider tests/app/infra/test_model_adapter.py -k live_deepseek
```

## 9. 任务完成总结

通用 Agent 的预算检查与接管语义、阅读轮次内累计额度及未知用量诊断均已通过离线验收。真实供应商校准待独立 DeepSeek 凭据。
