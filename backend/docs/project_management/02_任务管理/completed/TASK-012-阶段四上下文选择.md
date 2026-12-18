# TASK-012：实现上下文选择策略

## 1. 任务基本信息

- 任务编号：TASK-012
- 所属模块：上下文选择
- 所属阶段：阶段四
- 优先级：High
- 当前状态：2026-12-09 实现与隔离 PostgreSQL 回归完成。
- 前置依赖：[TASK-011](TASK-011-阶段四上下文收集.md) 的调用上下文及候选契约。已提供逐次装入所需的窗口计数与投影接口，后续由 [TASK-013](TASK-013-阶段四上下文构建.md) 和 [TASK-015](../blocked/TASK-015-阶段四Token-Budget.md) 衔接完整构建与用量结算。[阶段四设计 §3.2](../../03_技术设计/architecture/阶段四上下文工程设计.md#32-上下文选择)

## 2. 任务目标

按工作流阶段和可用 token 空间，确定性地选择历史、原文证据、摘要和工具交互。输出选中内容、来源及舍弃原因，保证用户问题、可信指令、当轮工具定义和必需工具组得到优先保留。

## 3. 任务执行方案

首版采用确定性混合选择。按调用阶段和规则确定必需项，用固定优先级表达重要性，用时间及相关性对可选项排序，再按 token 预算决定实际装入的内容。选择过程只读取候选、配置和计数器。已有的模型改写、上游重排和可选模型摘要继续由各自的步骤负责。

在 Harness 的 `context/selection.py` 扩展现有选择入口，使其消费 TASK-011 已收集的 `ContextStore` 候选和调用参数，并返回 `ContextProjection`。用 `encode_and_count` 对实际载荷试装，保留旧 `SelectContext` 的兼容路径。读取策略只处理已授权数据，运行时继续检查中间件修改后的最终请求。[现有选择入口](../../../../packages/harness/ai_read_harness/context/selection.py) · [候选与投影契约](../../../../packages/harness/ai_read_harness/context/contracts.py) · [Prompt Builder](../../../../packages/harness/ai_read_harness/prompts/builder.py)

## 4. 执行清单

### 4.1 基线与排序策略

- [x] 定义选择结果。返回 `PromptContext`、工具消息投影、可见来源映射及选中和舍弃的候选 ID 与原因。建立固定候选、确定性计数器与预期结果样本。
- [x] 构造必需请求，计入可信系统指令、当前问题、当轮工具 Schema 和最近必须保留的完整工具组。输出预留由预算层扣除。基线超限时按调用阶段返回可识别的失败或可选步骤跳过结果。
- [x] 实现追问改写规则。先尝试配置范围内最近的完整问答，再从更早候选中按与当前问题的词面重合度降序补选，平局依次按时间从新到旧、稳定 ID 排序。若已有摘要候选，最后考虑摘要。发送时恢复对话时间顺序。
- [x] 实现单书证据规则。去掉相同书籍、索引版本和片段标识的重复项，保留检索或重排顺序。遇到装不下的片段继续检查后续项，记录召回为空与证据因预算舍弃两种原因。
- [x] 实现生成阶段证据底线与软配额。加入可选历史前，按上游排名选入首个能装入总空间的合格原文块。以扣除必需请求后的全部可选额度为基数，按证据 60%、近期完整问答 30%、摘要 10% 配置软配额。首个原文块计入证据份额，超出证据份额的部分占用其他可选空间。合并未用空间后，按既定优先级复试受软配额限制的候选，始终受总预算约束。
- [x] 实现纠错固定证据规则。保持题目、本轮证据内容和编号映射，必要时移除可选历史和摘要。保持完整证据集时仍超限，返回预算失败。
- [x] 实现通用 Agent 选择顺序。最近必需工具组整体保留，较早工具组和业务资料按工作流策略选择。任何 tool 消息随对应调用组保留或舍弃。

### 4.2 计数与运行集成

- [x] 在阅读 token 路径直接使用 `READING_EVIDENCE` 与收集到的完整问答候选。替换 `provide_visible_evidence` 的 8000 字符预筛和 `_history_payload` 的字符裁剪，保留证据候选为空时跳过可选来源的行为。必需请求符合预算、但授权片段均无法装入时，记录预算舍弃原因并走现有证据不足响应。[阅读候选来源](../../../../app/modules/reading/context/providers.py) · [阅读策略入口](../../../../app/modules/reading/context/strategy.py)
- [x] 增量候选试装用阶段对应的编码器计数。给候选数量和重计次数设置显式边界，记录命中软配额、重复、超预算及缺少有效来源等原因。
- [x] 覆盖不同输入顺序下稳定的去重键、平局排序和最终投影。用改变工具 Schema 或输出预留的样本验证可选空间随实际开销变化。
- [x] 增加两组边界测试。第一组中高排名证据超预算、后续证据超过软配额但能装入总空间，证据必须在历史之前入选。第二组用可控计数器让旧字符阈值之外的证据或完整问答符合 token 预算，断言 token 路径可选入该候选。
- [x] 通过现有 Prompt Builder、预算接口和 Fake Adapter 验证多轮上下文替换，作为 [TASK-013](TASK-013-阶段四上下文构建.md) 和 [TASK-015](../blocked/TASK-015-阶段四Token-Budget.md) 的联调基线。覆盖证据优先、后续较小片段装入、软配额借用、纠错固定证据和必需组超窗。

## 5. 验收标准

- 固定输入、策略版本和计数器时，输出内容、顺序和舍弃原因一致。历史和工具调用配对完整，原始记录保持完整。
- 软配额不能导致所有可装入的合格证据被历史挤占；相同版本重复片段只出现一次。纠错证据映射与首次生成一致。
- Fake Adapter 能观测第二轮的不同投影。必需请求超限时，模型调用次数保持不变，且错误或降级原因可诊断。

## 6. 实际修改文件

- Harness 的 `context/selection.py`、`context/contracts.py` 和 `context/budget.py` 实现阶段化排序、绝对输入上限、整组投影、软配额、可见来源和舍弃原因。每类最多试装 64 个候选，软配额候选最多复试一次。旧 `SelectContext` 仍可提供投影输入。
- `middleware/context.py` 和 `runtime/loop.py` 接入旧循环与 LangGraph 共用的模型步骤。最近工具组保留完整，历史与工具结果仅在发送投影中裁剪。中间件前后均执行预算校验。
- App 的 `modules/reading/context/`、`grounded_qa.py`、`contracts.py` 及 `infra/llm/deepseek.py` 实现阅读候选排序、实际载荷估算、可见原文选择和纠错重选。纠错仅能裁掉可选历史和摘要，保留已发送的证据文本、编号和定位。
- `core/settings.py`、`bootstrap/registry.py`、`bootstrap/run_worker.py` 和 `gateway/routers/reading.py` 共享阅读配置。设置 `READING_CONTEXT_SHARES` 可调整证据、历史和摘要的比例，默认 `[60,30,10]`。已知模型使用适配器配置的窗口，兼容服务可用 `READING_CONTEXT_WINDOW_TOKENS` 显式指定。阅读策略和额度参数参与已有 Run 配置版本计算。
- 测试入口为 `tests/harness/context/test_selection.py`、`tests/app/modules/runs/test_agent_loop.py` 与 `tests/app/modules/reading/test_reading_qa.py`。

## 7. 测试结果

- 2026-12-09，Windows、Python 3.13.5，独立回环 PostgreSQL 18。全量后端回归 **357 通过，6 跳过，2 排除**。跳过涉及 Milvus 和完整图书导入外部依赖，排除实时 DeepSeek 和真实 Redis。保留一条既有 Starlette 弃用提示。Ruff 检查通过。临时数据库已停止并清理。
- 验证了证据底线、超出旧字符阈值而符合 token 额度的证据和完整问答、同源证据去重、纠错固定引用集合和中间件扩容超窗。两个 Agent 执行后端都验证了最新多工具组保留、原始结果完整和必需组超窗不发模型。

从 `backend` 目录运行。将 `TEST_RUN_POSTGRES_URL`、`TEST_READING_POSTGRES_URL` 和 `TEST_KEYWORD_POSTGRES_URL` 指向各自的独立可写库。

~~~powershell
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
python -B -c 'import asyncio, pytest; asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); raise SystemExit(pytest.main())' -p pytest_asyncio.plugin -q -rs -p no:cacheprovider -o faulthandler_timeout=25 tests -k 'not live_deepseek and not real_redis'
~~~

## 8. 遗留问题

- 阅读当前已在支持计数且窗口已知的路径执行单次 token 选择。旧 `ReadingChat` 或未知窗口的兼容模型保留原字符策略。供应商实际用量校准、阅读改写和纠错共享累计额度、摘要压缩与持久化分别由后续任务交付。
- 阅读配置版本已变更。发布前按现有 Run 版本兼容或旧版本排空策略处理在途任务。真实 DeepSeek 验收沿用 [TASK-004](../blocked/TASK-004-阶段三Model-Adapter.md) 的凭据条件。

## 9. 任务完成总结

通用 Agent 与单书阅读问答已接入确定性的上下文选择。选择在实际请求编码上进行，保留来源与工具调用配对。阅读校验只接受生成阶段实际发送的引用，纠错保持证据集合一致。
