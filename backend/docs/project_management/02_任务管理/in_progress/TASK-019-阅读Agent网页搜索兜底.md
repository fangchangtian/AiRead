# TASK-019 阅读 Agent 网页搜索兜底

## 1. 任务基本信息

| 项目 | 内容 |
| --- | --- |
| 所属模块 | 阅读问答、Run 执行、阅读工作台 |
| 状态 | 首版已实现，本地验收通过，待真实 Tavily 联调 |
| 前置依赖 | 单书混合检索、阅读 Agent 工具调用、Run checkpoint、逐段引用校验 |
| 首版入口 | 阅读页使用的 `POST /api/v1/runs`，覆盖 `loop` 和 `langgraph` |

## 2. 任务目标

让阅读 Agent 优先使用当前书籍回答。书内检索和补查成功但无命中，或书内问答明确判定证据不足时，按需搜索公开网页。网页资料进入同一轮证据表，由回答模型逐段引用。读者可以打开网页来源，也可以继续通过书籍引用定位原文。

现有评测中的两条无证据探针仍被向量检索召回了候选。首版同时覆盖零命中和候选无法支持回答，避免单凭候选数量或重排分数决定是否联网。 [混合召回与重排评测](../completed/04-混合召回与重排.md)

## 3. 触发规则

| 书内处理结果 | 本轮行为 |
| --- | --- |
| 书内证据支持回答 | 提交带书籍引用的回答，网页调用为零。 |
| 书内检索与补查成功，证据为空 | 本轮具备网页搜索条件。 |
| 有书内候选，书内回答明确返回 `insufficient_evidence` | 本轮具备网页搜索条件。网页结果可与已有书内证据一起用于生成。 |
| 上下文预算耗尽，或没有片段能装入预算 | 走现有预算处理，网页调用为零。 |
| 书内检索故障、索引版本变化或 Run 已取消 | 沿用对应错误或取消处理，网页调用为零。 |
| 问题依赖选中文段、页码或书内相邻段落定位 | 使用书内证据及定位规则，网页调用为零。 |
| 网页无有效结果、超时、限流或服务暂不可用 | 本轮按证据不足提交，并记录网页搜索结果类别。 |

功能默认关闭。启用后，每轮最多安排一次逻辑网页搜索。首版使用搜索服务返回的标题、链接和摘要，由 Run 剩余时间和 token 预算约束整个流程。

## 4. 执行清单

### A. 搜索适配与工具

- [ ] 用一组中文阅读问题比较候选搜索服务的命中质量、链接可用性、延迟、配额和成本，选定首个服务商并记录结论。
- [x] 在 `app/infra/web_search/` 实现异步客户端和统一结果结构，包含标题、URL 和有长度上限的摘要。校验响应，接受有效的 HTTP(S) 链接，按 URL 去重并限制返回条数。明确区分空结果、超时、限流与无效响应。
- [x] 在 `app/modules/reading/tools/search_web.py` 通过现有 `ToolBinding` 注册 `reading__search_web`，在阅读工作流校验调用条件。发给第三方的请求只包含从本轮公开主题提取的有限长度搜索词，书籍片段、会话历史和内部标识留在应用内。覆盖当前问题粘贴原文或夹带私人信息时的查询构造。 [现有书内搜索工具](../../../../app/modules/reading/tools/search_book.py)
- [x] 在配置和本地环境模板中增加开关、服务商、凭据、超时与结果上限。通过阅读运行时管理 HTTP 客户端生命周期，为内嵌和独立 Run Worker 提供相同的装配。将影响行为的非密钥配置纳入 Run 配置版本。 [运行时装配](../../../../app/bootstrap/reading.py) · [配置版本](../../../../app/bootstrap/registry.py)

### B. 工作流与恢复

- [x] 复用初次书内检索和现有最多两次 Agent 书内补查。让工作流获取明确的书内判定，区分真实零命中、语义证据不足、预算舍弃和检索故障。以生成器的有效证据不足结果作为有候选时的触发信号。 [书内补查](../../../../app/modules/reading/workflows/agent_qa.py) · [问答生成](../../../../app/modules/reading/workflows/grounded_qa.py)
- [x] 在满足触发规则且余量允许时，通过现有 Run 工具执行接口调用网页搜索。复用本轮时间、token、取消和租约边界，为最终生成预留预算。分别接通 `loop` 和 `langgraph`。 [Run 工具执行](../../../../app/modules/runs/execution.py) · [阅读 Run 图](../../../../app/modules/reading/workflows/reading_graph.py)
- [x] 为每轮网页搜索使用稳定的调用 ID，保存触发原因、工具意图和结果。恢复时复用已提交结果。验证请求已发出、结果尚未提交时的恢复行为，并记录所选服务支持的幂等能力及可能的重复请求边界。
- [x] 复用现有日志和 tracing，记录触发原因、调用结果、耗时和有效结果数量。查询原文、网页正文与凭据留在遥测之外。

### C. 引用、API 和工作台

- [x] 为证据表、已完成轮次和 API 响应增加网页引用类型，保存标题、URL 和所用摘录。书籍引用保留索引版本、页码和定位坐标。已有历史与 checkpoint 中缺少来源类型的引用按书籍引用读取。 [证据表](../../../../app/modules/reading/citations.py) · [会话状态](../../../../app/modules/reading/state.py) · [API 响应](../../../../app/gateway/schemas/reading.py)
- [x] 将两类证据接入上下文构建、去重和预算筛选，分配同一轮内唯一的 `C` 编号。逐段校验引用是否来自模型实际可见的当前证据。生成提示标明网页资料用于外部背景，并将网页标题、摘要和正文片段视作参考数据。 [上下文策略](../../../../app/modules/reading/context/strategy.py)
- [x] 在对话中显示网页来源标识、标题和链接，书籍引用继续打开书内定位。Run 结果与历史接口使用同一引用契约。验证刷新和断线恢复后网页链接仍可打开，原文证据不足时的提示符合实际检索结果。 [前端类型](../../../../../frontend/src/features/reading/types.ts) · [对话面板](../../../../../frontend/src/features/reading/components/DialoguePane.tsx)

### D. 测试与交付

- [x] 使用模拟搜索服务覆盖触发矩阵、查询边界、结果去重和截断、无效链接、超时和限流。记录每种情形的实际网页调用次数。 [阅读问答测试](../../../../tests/app/modules/reading/test_reading_qa.py)
- [x] 在 `loop` 和 `langgraph` 中覆盖 Worker 接管、取消、已有结果重放与工具执行前后的 checkpoint 边界。验证书籍换版、旧 checkpoint、旧引用、API 与 Worker 配置版本，以及内嵌和独立 Worker 的正常入口。 [Run 测试](../../../../tests/app/modules/runs/test_runs.py) · [装配测试](../../../../tests/app/test_bootstrap.py)
- [x] 运行前端 `npm test`、`npm run test:browser` 和 `npm run build`。浏览器验收覆盖网页链接、书内跳转、刷新后的历史引用和网页搜索失败时的提示。 [阅读页浏览器测试](../../../../../frontend/tests/browser/reading.spec.ts)
- [ ] 在配置 Tavily 凭据的隔离环境，使用少量真实中文问题完成端到端验证，记录网页误触发、应触发而未触发、引用支持度及新增耗时。 [阅读评估语料](../../../../evals/reading/cases.json)
- [x] 更新启动和接口文档，补充启用、关闭及在途 Run 的部署处理。 [后端启动说明](../../../../README.md) · [阅读轮次契约](../../03_技术设计/interfaces/README.md#阅读轮次契约)

## 5. 验收标准

| 用例 | 通过条件 |
| --- | --- |
| 书内证据充分 | 已提交答案引用书内片段，网页调用为零。 |
| 书内零命中或候选无关 | 开关启用时执行一次逻辑搜索。网页摘要足以支撑答案时，相关段落含可打开的网页引用。 |
| 书内与网页共同支撑 | 各段引用指向实际支撑来源，整轮引用编号唯一，两种引用各自能打开正确目标。 |
| 开关关闭、定位题、书库故障或预算不足 | 网页调用为零，并返回对应的现有结果。 |
| 网页空结果、超时或限流 | 本轮返回证据不足，用户刷新后仍能看到已提交结果并继续追问。 |
| Worker 接管 | 两种执行后端均复用已提交的网页搜索结果，并只提交一个完成轮次。 |
| 历史和引用兼容 | 已有书籍引用仍能读取与定位，新增网页引用可从 Run 结果和会话历史打开。 |

## 6. 实施与验收记录

| 记录项 | 当前状态 |
| --- | --- |
| 服务商与选型结果 | 首版选定 Tavily 基础搜索，复用服务端提供的标题、链接及摘要。Tavily 与 Brave 的中文命中质量、配额和实测延迟对比待真实凭据。 [Tavily 搜索接口](https://docs.tavily.com/documentation/api-reference/endpoint/search) · [Brave 搜索接口](https://api-dashboard.search.brave.com/api-reference/web/search/get) |
| 实际修改文件 | [Tavily 适配器](../../../../app/infra/web_search/tavily.py) · [网页工具](../../../../app/modules/reading/tools/search_web.py) · [阅读兜底流程](../../../../app/modules/reading/workflows/web_fallback.py) · [Run 装配](../../../../app/bootstrap/run_worker.py) · [API 响应](../../../../app/gateway/schemas/reading.py) · [前端引用](../../../../../frontend/src/features/reading/components/CitationLink.tsx) |
| 后端验证 | 隔离 PostgreSQL 18 中，阅读、Run、架构、装配和阅读评估专项共 211 项通过，1 项因未配置隔离 Redis 跳过。网页服务使用模拟响应。真实 PostgreSQL Run 用例覆盖 `loop` 和 `langgraph` 的 `/api/v1/runs` 入口。 |
| 前端验证 | `npm test` 通过 3 项，`npm run build` 通过。Playwright 使用 Chrome 与独立启动的本地 Vite，通过 5 项，包括刷新后恢复网页引用、打开外部链接及书内定位。 |
| 真实环境验收及遗留问题 | 当前环境缺少 `TAVILY_API_KEY`。待配置后验证中文网页召回、引用支持度及延迟。 |
| 任务完成总结 | 实现书内证据不足时的网页兜底与混合引用，功能默认关闭。已保存的网页结果在接管时复用。结果尚未保存的中断调用按暂不可用处理，避免重复外部请求。 |

后端执行 `pytest -q --tb=short --show-capture=no -ra tests/app/modules/reading tests/app/modules/runs tests/architecture tests/app/test_bootstrap.py tests/evals/test_reading_evaluate.py`。Windows 环境使用 Selector 事件循环。网页专项用例位于 [test_web_fallback.py](../../../../tests/app/modules/reading/test_web_fallback.py)，浏览器用例位于 [reading.spec.ts](../../../../../frontend/tests/browser/reading.spec.ts)。
