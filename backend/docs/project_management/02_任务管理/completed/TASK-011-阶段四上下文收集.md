# TASK-011：补齐上下文收集与执行架构

## 1. 任务基本信息

- 任务编号：TASK-011
- 所属模块：上下文收集
- 所属阶段：阶段四
- 优先级：High
- 当前状态：实现完成。Windows 离线模型回归和隔离 PostgreSQL 的双执行后端、阅读入口及接管验证已通过。
- 前置依赖：[TASK-005](TASK-005-阶段三Prompt-Builder.md) 的请求契约、[TASK-008](TASK-008-阶段三Agent-Loop.md) 的模型与工具步骤边界，以及现有阅读授权、单书检索和 Run checkpoint。[TASK-010](../in_progress/TASK-010-LangGraph编排迁移与流式恢复.md) 提供图执行与接管入口。
- 设计依据：[上下文收集与执行架构](../../03_技术设计/architecture/上下文收集与执行架构.md) · [阶段四详细设计](../../03_技术设计/architecture/阶段四上下文工程设计.md)

## 2. 任务目标

交付可以从正常业务入口运行的完整收集链路。Runtime 在每次发起新模型调用前触发 Middleware，Strategy 按工作流阶段选择 Provider，Pipeline 校验并执行计划，将带来源的可用候选与各来源状态交给下游。工具结果提交后，下一轮从已提交状态重新收集。在失败、取消和 Worker 接管场景中保留权限、证据版本、工具配对和现有重放语义。

TASK-011 负责入口、收集计划、来源适配、调用内暂存、按需触发、状态回流和端到端交接。排序与筛选由 [TASK-012](TASK-012-阶段四上下文选择.md) 交付，请求构建由 [TASK-013](TASK-013-阶段四上下文构建.md) 交付，压缩由 [TASK-014](TASK-014-阶段四上下文压缩.md) 交付，计数与结算由 [TASK-015](../blocked/TASK-015-阶段四Token-Budget.md) 交付，摘要持久化由 [TASK-016](TASK-016-阶段四Memory.md) 交付。TASK-011 使用现有策略和替身完成收集链路验收，阶段四联调再接入各任务的实际策略。

## 3. 任务执行方案

### 3.1 触发与状态归属

| 调用阶段 | 触发与来源 | 本阶段输出 |
| --- | --- | --- |
| 通用 Agent 模型步骤 | `AgentLoop._decide` 固定当轮工具视图，通过 `prepare_model_request` 触发收集。原循环和 LangGraph 模型节点共用入口。 | 当前问题、可信 Prompt、已有资料、工具描述、已提交工具组、期限和剩余额度。 |
| 阅读 `rewrite` | 已授权的 `ReadingService` 读取当前会话的已完成轮次。改写阶段收集问题和历史。 | 用于检索的改写查询。历史为空或改写降级时使用规范化原问题。 |
| 阅读 `generate` | `answer_question` 执行一次既有单书检索，App 校验证据版本，生成阶段加入原问题、历史、证据及按需获得的偏好和摘要。 | 已授权候选及其来源。构建完成后把实际送模证据和引用映射固定到本次回答。 |
| 阅读 `correct` | 首次输出校验失败后，沿用该次生成固定的证据、编号与请求正文。 | 同一证据作用域内的纠错请求。可选字段的调整遵循 TASK-013 的构建契约。 |
| 工具提交后的下一步 | 工具执行器写入意图及结果，Runtime 将完整 assistant 调用和对应响应记入已提交交互。 | 下一步的新 Store 从提交后的状态收集工具组。模型决策、工具意图和结果的恢复仍由现有 Run 执行记录负责。 |

Context Store 随一次收集创建，供当前步骤复用并在步骤结束后释放。原始历史由 `ReadingCheckpoints` 保存，原始工具结果由 `RunExecution` 保存，图执行进度由图 checkpoint 保存。SSE 沿用现有 Run 事件输出。收集回流使用已提交的执行状态，重复通知和客户端重连按原事件游标契约处理。

[模型步骤](../../../../packages/harness/ai_read_harness/runtime/loop.py) · [图执行](../../../../packages/harness/ai_read_harness/runtime/graph.py) · [阅读服务](../../../../app/modules/reading/service.py) · [问答工作流](../../../../app/modules/reading/workflows/grounded_qa.py) · [RunExecution](../../../../app/modules/runs/execution.py)

### 3.2 来源、身份与权限

| Provider | 读取与候选标识 | 约束 |
| --- | --- | --- |
| Prompt | 运行输入中的工作流指令与用户问题，显式资料按 `source_id` 关联。 | 可信指令、用户输入和参考资料分开传递。 |
| State | `RunContext`、模型步骤、模型和运行预算视图。 | 读取当前执行尝试的快照。运行元数据由构建策略决定是否需要进入模型。 |
| Tools | Registry 的当轮授权定义、已提交工具组。保留 Run 内稳定调用 ID、供应商调用 ID 或对应关系、组顺序。 | 工具可见定义与实际可调用视图一致。交互按完整组收集。 |
| History | `ReadingCheckpoints` 中已完成的 `CompletedTurn`，使用 `turn_id`。 | 当前授权会话。问答成对供下游选择，保留时间顺序。 |
| RAG | 当前 `BookHybridRetriever` 的结果和 `EvidenceTable`。证据用 `book_id`、`index_version`、`ord` 识别，保留排名、章节、页码和字符区间。 | App 校验书籍授权及版本，保留召回状态。本轮 `C1` 等编号只在已发送的证据映射里有效。 |
| Memory | `ReadingMemoryRepository` 的会话摘要，关联摘要策略版本及已提交轮次前缀。 | 由 App 绑定已授权会话、书籍与索引版本，可用时提供参考数据。 |

首批在 `context/contracts.py` 和现有 `ContextKey` 上补齐候选与来源状态。计划声明 Provider 的顺序、必需输入、产出与失败策略，沿现有顺序执行。统一报告 `available`、`empty`、`skipped`、`unavailable` 等状态和原因。业务授权失败、索引不一致、取消和租约失效沿已有运行错误传播，读不到可选偏好或摘要时按阶段降级。

[Harness 上下文入口](../../../../packages/harness/ai_read_harness/context) · [阅读 Provider](../../../../app/modules/reading/context/providers.py) · [混合检索](../../../../app/modules/reading/retrieval.py) · [证据模型](../../../../app/modules/reading/citations.py)

## 4. 执行清单

### 4.1 已落地基础与兼容基线

- [x] 建立 Harness 与阅读 `context/` 包。基础 Strategy、顺序 Pipeline、`ContextStore`、Provider 与请求前入口已接通。
- [x] 将收集入口接入原循环和 LangGraph 共用的模型决策步骤，保留原 `SelectContext` 与请求级中间件调用方式。
- [x] 将同步 API 和异步 Run 共用的阅读回调接入历史及证据投影。纠错复用相同请求正文，Memory 已有可注入的读取端口。
- [x] 用 Fake Adapter 或 HTTP Mock 记录改动前的模型请求、阶段顺序、Provider 调用次数和引用校验结果，作为重构前后对照。

### 4.2 调用契约与计划执行

- [x] 扩充 `ContextCall` 及阅读调用输入。确定工作流及阶段、`run_id` 或阅读轮次、步骤、当前问题、模型能力、绝对期限、输出预留和剩余额度的来源。App 在进入 Provider 前绑定已经校验的阅读作用域。
- [x] 定义候选项和来源状态，包含候选 ID、类型、组 ID、来源、顺序、版本与定位元数据。让相同片段号的不同索引版本可区分，来源缺失或版本失配时给出可诊断结果。
- [x] 扩充现有 Strategy 的计划契约。为每项声明输入键、输出键、执行顺序、是否必需及期限。运行前校验重复输出、缺少前序依赖和顺序冲突。计划校验覆盖缺依赖或循环依赖，错误请求应在外部 I/O 前被拒绝。
- [x] 明确 Store 只供当前调用使用。校验每组候选的身份和数据结构，向下游提供隔离的快照。对跨 Run、父子 Run、不同尝试及多次调用验证没有候选串用或原状态被修改。
- [x] 完成 Provider 期限和失败策略。用 Provider 局部上限与 Run 或阅读轮次剩余时限中的较小值；区分跳过、空结果、超时及依赖不可用。必需读取失败时停止，取消和失租直接传播。模型发送前继续使用现有有效性检查。

### 4.3 通用 Agent 与阅读来源落地

- [x] 在模型请求构建前调用收集 Middleware。校验原循环和图节点对同一输入采用同一计划、工具视图及候选次序。保留请求级 Middleware、最终预算检查和旧 `SelectContext` 的相对顺序。
- [x] 补齐 Prompt、State、Tools 的采集映射。使用 Runtime 已建立的工作流输入、授权工具快照和已提交进度。验证附带的外部资料按来源进入候选，工具意图和部分完成的调用组留在执行状态。
- [x] 通过 `ReadingService` 读取授权后的历史、当前索引版本及白名单偏好。首版沿用现有历史读取方式，记录读取量与耗时，并约束传给选择器的候选规模。
- [x] 在既有 `BookHybridRetriever` 与 `EvidenceTable` 边界保留检索顺序、索引版本和召回降级信息。改写失败回退原查询。检索后、复用版本快照或提交回答时，沿用相应索引检查。
- [x] 固定首次生成实际送模的证据映射并传给纠错和校验。用包含未送模候选的例子断言其编号被拒绝。同一个阅读轮次的首次生成和纠错合计检索一次，并在同步 API 与异步 Run 上检查。

### 4.4 Lazy Loading 与 Event-Driven 回流

- [x] 实现两类按需触发。阅读偏好和可选 Memory 在确有可用证据时读取；模型主动补资料时仅调用当轮 Registry 已授权的工具。给进入计划但未满足触发条件的 Provider 记录跳过原因。
- [x] 在当前调用内复用同一 Provider 的结果和降级状态，避免消费者重复读取。使用绑定到当前会话的 Memory 替身验证缺失、超时、版本失配和可用摘要的行为，保留 TASK-016 的真实仓储接入点。
- [x] 以提交边界驱动回流。收到多工具决策时先完成对应结果提交，再把完整工具组交给下一模型步骤。用稳定调用 ID 对账，重复投递、重连或工具节点重入时复用已有结果。
- [x] 验证三个接管位置。模型决策尚未持久化时按有效输入重新收集；决策已提交且工具部分完成时续跑待处理调用；完整组已提交时进入下一次收集。分别断言模型、Provider 与工具的调用次数，并保留 `TOOL_OUTCOME_UNKNOWN` 的既有处置。
- [x] 在收集阶段注入取消、期限耗尽和租约失效，验证后续 Provider 与模型调用不再发起。用旧尝试与新尝试的同步屏障验证迟到结果无法成为新尝试候选或覆盖有效提交。

### 4.5 下游交接、可观测性与回归

- [x] 固化下游交接。向 TASK-012 至 TASK-015 提供来源快照、完整原子组、可见证据映射、待选候选及预算输入；向 TASK-016 提供已授权会话及历史前缀。用现有策略或替身跑通 `收集 → 选择 → 构建 → 最终预算 → 模型`，验证被拦截的请求没有发往模型。
- [x] 记录阶段、步骤、策略版本、Provider 耗时、来源状态、候选数及降级原因。使用 `run_id` 或阅读 `turn_id` 关联观测，日志及 SSE 仅输出允许的元数据。
- [x] 完成下表各场景，覆盖 Harness 单元测试、Fake Adapter 双执行后端、阅读同步与异步入口及隔离 PostgreSQL 接管。把实际通过、跳过条件、复现命令和配置版本登记到本卡。

## 5. 验收标准

| 用例 | 必须观察到的结果 |
| --- | --- |
| 入口与顺序 | 原循环与 LangGraph 对照同一脚本模型及同一输入。确认收集先于构建，构建先于请求钩子，最终校验先于模型调用。 |
| 计划和 Store | 有效计划依次读取所需来源，缺依赖、重复输出和顺序冲突在 I/O 前得到明确错误。并行 Run 和父子 Run 使用隔离的候选快照。 |
| 授权与证据 | 跨用户、跨会话、跨书、旧索引证据均被拒绝或排除。部分召回失败和空候选可区分。纠错复用已实际发送的编号和原文，检索调用数为 1。 |
| 按需加载与降级 | 无触发条件时可选 Provider 调用数为 0。触发后同一调用内读取一次。可选依赖失败或超时可诊断并按策略继续，必需来源失败时模型调用数为 0。 |
| 工具事件与恢复 | 用两条工具调用模拟在第一条结果落盘后失租。接管只执行尚未完成的工具并复用已保存决策。下一模型调用收集到一组完整配对的交互，旧尝试迟到结果无效。 |
| 取消与预算边界 | 收集或调用遇到取消、失租或期限耗尽时停止后续步骤。中间件扩充请求使最终请求超窗时，模型调用数为 0。 |
| 阅读兼容 | 同步 API 与异步 Run 产生一致的引用与错误行为。重复 `turn_id` 返回原结果，旧历史和引用定位可读。 |

## 6. 实际修改文件

- `packages/harness/ai_read_harness/context/` 下的 `contracts.py`、`providers.py`、`strategy.py`、`pipeline.py` 和 `store.py` 增加候选和来源状态、计划校验、Provider 局部超时、暂存发布及快照隔离。
- `packages/harness/ai_read_harness/middleware/context.py` 和 `runtime/loop.py` 将授权工具视图、模型能力、步骤与执行有效性检查传给管线。两个执行后端继续共用模型步骤。
- `app/modules/reading/context/`、`citations.py`、`service.py`、`workflows/grounded_qa.py` 和 `app/bootstrap/run_worker.py` 完成授权作用域、来源状态、偏好及摘要按需加载、同步和异步入口装配及纠错证据复用。
- `tests/harness/context/test_pipeline.py`、`tests/app/modules/runs/test_agent_loop.py`、`test_reading_qa.py` 和 `test_runs.py` 增加失败注入、数据隔离、阅读正常入口和接管用例。

## 7. 测试结果

- 改动前基线 78 项离线回归通过。对照保留模型请求字段、选中证据编号、纠错次数及工具调用次数。
- 最终在 Windows、Python 3.13.5、独立回环 PostgreSQL 18.3 上复跑，**168 项通过，2 项排除**。排除项是实时 DeepSeek 和真实 Redis。Ruff 检查通过，Starlette 提示一条既有弃用警告。
- 数据库验收覆盖模型决策持久化前、部分工具结果已保存、完整工具组已提交三种接管位置。原循环、LangGraph 和迟到 Provider 均通过。同步阅读 API 和异步 Run Worker 复用原证据编号，每个轮次含纠错只检索一次。隔离临时数据库已停机并清理。
- 日志中的收集策略版本为 `agent-context-v1` 与 `reading-context-v1`。接管测试使用固定 Run 配置版本 `v1`。

从 `backend` 目录运行，将 `TEST_RUN_POSTGRES_URL` 和 `TEST_READING_POSTGRES_URL` 指向独立可写测试库。

```powershell
$env:PYTEST_DISABLE_PLUGIN_AUTOLOAD='1'
python -B -c 'import asyncio,pytest;asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy());raise SystemExit(pytest.main())' -p pytest_asyncio.plugin -q -rs -p no:cacheprovider -o faulthandler_timeout=25 tests/harness/context tests/harness/test_runtime.py tests/harness/test_prompt_builder.py tests/harness/test_tool_registry.py tests/harness/test_tool_executor.py tests/app/modules/runs/test_agent_loop.py tests/app/modules/runs/test_tool_execution.py tests/app/modules/reading/test_reading_qa.py tests/app/modules/reading/test_reading.py tests/app/modules/runs/test_runs.py tests/app/infra/test_model_adapter.py tests/architecture/test_harness_boundary.py -k 'not live_deepseek and not real_redis'
```

## 8. 遗留问题

真实摘要仓储、阅读侧 token 预算和新筛选压缩策略随对应任务接入。TASK-010 继续跟踪通用图执行入口的生产灰度。真实模型与 Redis 在各自的集成验收中验证。

## 9. 任务完成总结

通用 Agent 与阅读问答已经通过受校验的收集计划获取模型上下文。新模型步骤从有效尝试的已提交状态重新取数。后续任务可消费同一 Store 中的候选、来源状态和预算输入。
