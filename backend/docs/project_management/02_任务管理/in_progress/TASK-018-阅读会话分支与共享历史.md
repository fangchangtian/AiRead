# TASK-018 阅读会话分支与共享历史

## 1. 任务基本信息

| 项目 | 内容 |
| --- | --- |
| 所属模块 | 阅读会话、问答上下文、阅读工作台 |
| 状态 | 已实现，本地分支验收通过，待目标环境部署验证 |
| 前置依赖 | 已完成轮次 checkpoint、阅读会话授权、Run 与会话绑定、历史摘要校验 |
| 交付范围 | 从已完成轮次创建分支，查看并切换分支，在分支继续问答 |

## 2. 任务目标

从当前会话任意一条已完成轮次创建分支。新分支继承截至该轮次的有序历史，包含分叉轮次本身。之后各会话追加自己的轮次。用户刷新和重启服务后仍能打开同一分支，看到相同的继承历史和已提交的本分支轮次。

例如主会话为 `A → B → C`，从 `B` 创建分支。随后主会话新增 `D`，分支新增 `X`。主会话历史为 `A → B → C → D`，分支历史为 `A → B → X`。从该分支继承来的 `A` 再分叉，新会话初始历史为 `A`，它的界面来源仍显示为用户当时操作的分支。

当前 [ReadingState](../../../../app/modules/reading/state.py) 使用 `version` 和 `turns` 保存轮次，[阅读服务](../../../../app/modules/reading/service.py) 在每轮结束后写回读到的历史加新轮次。分支接入后，读取时合成可见历史，提交时只向当前会话的 checkpoint 写入本地轮次。模型输入继续由 [上下文策略](../../../../app/modules/reading/context/strategy.py) 按每次调用重建。

## 3. 数据与行为约定

| 数据 | 存储位置与语义 |
| --- | --- |
| `parent_session_id` | 记录用户从哪个会话发起分叉，用于会话列表和返回来源。根会话为空。 |
| `fork_turn_id` | 记录最后一个继承的已完成轮次。服务端从当前会话的可见历史查找。 |
| `fork_source_session_id` | 记录实际写入该轮次的会话。如果从分支继承的轮次再分叉，该字段定位到写入轮次的祖先会话。 |
| `fork_checkpoint_id` | 记录来源会话中包含分叉轮次的已提交 checkpoint。读取时按来源 `thread_id` 和固定 checkpoint ID 定位，并截取到 `fork_turn_id`。 |
| `ReadingState.turns` | 根会话保留自己的全部已完成轮次，分支只保存自己提交的轮次。刚创建的分支可以没有本地 checkpoint。 |
| 可见历史 | 由来源会话的继承前缀、固定 checkpoint 中截至分叉点的本地轮次，以及当前分支的本地轮次按顺序组成。 |
| Run 和模型请求 | Run 使用当前会话自己的 `thread_id`。问题改写、回答生成和可选 Agent 补充检索使用当前会话的可见历史。 |

分支元数据由服务端在创建时确定，随后保持固定。父会话、轮次来源与当前分支属于同一用户和同一本书。父会话与来源会话的标识用于不同操作，创建之后可以直接按来源定位轮次，同时保留用户点击分叉时的会话关系。

## 4. 执行清单

### A. 验证 checkpoint 能力与数据库迁移

- [x] 用项目锁定的 LangGraph 和 PostgreSQL saver 验证按 `thread_id` 与 `checkpoint_id` 读取指定历史状态。至少覆盖连续保存两次后读取旧 checkpoint、进程重启后读取、使用错配的 `thread_id` 读取，以及缺失 checkpoint 的错误映射。验证结果记录在第 6 节。[Checkpoint 装配](../../../../app/infra/checkpointer/postgres.py)
- [x] 新增下一号 SQL 迁移，增加四个可空分支字段及所需外键、查询索引和字段成组约束。同步更新 SQLAlchemy 模型与空库初始化脚本。根会话沿用原记录，旧 checkpoint 沿用现有结构。分别验证升级既有数据库和从空库初始化。[现有会话迁移](../../../../migrations/007_reading_sessions.sql) · [空库初始化](../../../../migrations/init_empty_database.sql)
- [x] 核对 checkpoint 清理与会话、书籍的现有删除路径，将仍被分支引用的 checkpoint 纳入保留范围。验证同一本书整组删除时的外键与清理行为。通过的保留方案应覆盖引用仍有效时的备份和恢复。

### B. 历史解析与分支创建服务

依赖 A 中读取固定 checkpoint 的验证结果和迁移。

- [x] 扩展 `ReadingCheckpoints`，支持读取本地最新状态和指定 checkpoint 状态，并暴露服务端定位来源所需的 checkpoint ID。继续校验版本及 `CompletedTurn` 内容。
- [x] 在阅读模块实现统一的可见历史解析逻辑，区分本地轮次和继承轮次。祖先读取全程按固定 checkpoint 解析，保留轮次顺序和实际来源。覆盖刚创建且没有本地 checkpoint 的分支，以及从其继承轮次继续分叉。元数据出现循环或引用缺失时，返回明确的历史不可用错误。
- [x] 创建分支时先授权用户访问源会话，再校验 `fork_turn_id` 属于其可见历史且已经提交。服务端定位实际来源和 checkpoint，再写入分支记录。若父会话正在生成下一轮，已经提交的轮次仍可作为分叉点。
- [x] 为创建请求提供幂等处理。同一用户、来源会话和幂等键重试时返回原分支，同一键改用另一轮次时返回冲突。并发重试由数据库唯一性约束或现有等效机制收敛。模拟读取 checkpoint 失败、插入失败和响应丢失，验证不会产生只含部分分支元数据的会话。

### C. 接入阅读历史、问答和摘要

依赖 B 的可见历史解析。

- [x] 让历史接口、同步问答和后台 Run 共用可见历史。保留现有引用快照与索引版本校验。提交新轮次时只追加本地轮次，继续使用当前会话粒度的锁和轮次幂等语义。验证子分支的追加操作复用自己的 `session_id`、`thread_id` 和 Run 事件流。[阅读服务](../../../../app/modules/reading/service.py) · [Run 路由](../../../../app/gateway/routers/runs.py)
- [x] 保留成功重试返回已提交本地轮次的行为。校验新提交的轮次 ID 与继承轮次冲突时，返回明确冲突，防止把继承轮次误判为本分支提交成功。
- [x] 将拼接后的历史接入 LLM 请求生成前的收集、筛选、压缩和构建。用假的模型适配器捕获实际模型输入，确认分叉点之后的父会话消息和兄弟分支消息都不会进入当前分支的请求。
- [x] 将记忆维护的历史读取与提交轮次计数都切换为可见历史。已有的 `reading_memory` 按当前 `session_id` 写入，并对当前分支的历史前缀校验摘要。分别测试记忆启用、关闭及已有摘要失效时的行为。[记忆装配与维护](../../../../app/modules/reading/service.py:137) · [摘要仓储](../../../../app/modules/reading/memory/repository.py)

### D. API 与工作台交互

依赖 B 的分支创建能力。前端对接可在契约确认后先行，联调依赖 C。

- [x] 在阅读会话路由新增建议端点 `POST /reading-sessions/{session_id}/branches`。请求接受 `fork_turn_id` 并使用 `Idempotency-Key`，响应复用会话结构并增加 `parent_session_id` 和 `fork_turn_id`。在列表和详情中提供相同的可选分支字段。沿用现有未授权会话的对外行为，补充无效轮次、幂等冲突和历史不可用的接口用例。[阅读路由](../../../../app/gateway/routers/reading.py) · [响应结构](../../../../app/gateway/schemas/reading.py)
- [x] 在已完成轮次上添加「从此轮创建分支」入口。点击后显示提交状态，成功后切换至返回的 `session_id` 并刷新会话列表。会话列表能识别分支，分支详情可以返回直接来源会话。[会话 API 客户端](../../../../../frontend/src/features/reading/readingApi.ts) · [对话面板](../../../../../frontend/src/features/reading/components/DialoguePane.tsx)
- [x] 复用现有会话切换和问答提交流程，核对刷新、浏览器返回和深链接。切换到分支时按新会话加载历史，父会话未完成的 Run 仍归父会话，页面只显示当前会话的生成进度和引用定位。[阅读页](../../../../../frontend/src/features/reading/ReadingPage.tsx) · [Run 订阅](../../../../../frontend/src/features/reading/hooks/useQuestionRun.ts)

### E. 回归、部署与交付

- [x] 用隔离的 PostgreSQL 和真实 saver 执行分支创建、过期引用错误、重启恢复和并发回归。运行阅读服务、阅读问答、记忆、Run 生命周期和 Harness 分层相关测试，并记录结果。[阅读测试](../../../../tests/app/modules/reading/test_reading.py) · [Run 测试](../../../../tests/app/modules/runs/test_runs.py)
- [x] 运行前端 `npm test` 和 `npm run build`。在阅读工作台完成「打开父会话 → 从旧轮次分叉 → 父会话与分支各追加一轮 → 刷新并来回切换」的验收。记录测试环境、复现步骤和结果。
- [x] 更新阅读会话技术说明和接口文档，写清分叉点、响应中的分支字段、引用保留和部署顺序。记录本地验收结果和目标环境待验证项。

- [ ] 在目标环境应用迁移后更新 API 和独立 Run Worker，验证既有会话、分支和备份恢复。当前验证使用隔离 PostgreSQL 和模拟模型。

## 5. 验收标准

| 用例 | 通过条件 |
| --- | --- |
| 从旧轮次分叉 | 父会话为 `A → B → C` 时，从 `B` 创建的分支返回 `A → B`。父会话新增 `D`，分支新增 `X` 后，两份历史分别为 `A → B → C → D` 和 `A → B → X`。 |
| 嵌套与兄弟分支 | 分别从继承轮次和本地轮次创建子分支，均按选定分叉点截取。每条分支可以独立追加，同一父会话下的兄弟分支互相隔离。 |
| 持久化与引用 | 重启后可从固定 checkpoint 重建历史，查询不到引用时返回历史不可用。旧会话的历史、模型调用和引用展示继续通过回归。 |
| 并发与重试 | 同一次创建请求并发重试只得到一个分支。父会话和子分支可以各自提交，同一分支重试问答只提交一次。 |
| 授权 | 其他用户的会话、当前会话不可见的轮次及跨书籍引用均无法用于创建分支。 |
| 模型输入与摘要 | 捕获改写、回答生成及启用时的 Agent 请求，确认只包含该次调用筛选出的本分支可见历史。启用摘要后，摘要的覆盖边界和前缀校验均以当前分支为准。 |
| 工作台体验 | 用户可以在已完成轮次创建分支、继续提问、从列表切换并返回来源。刷新后历史顺序、引用和当前会话的生成状态正确。 |

## 6. 实施与验收记录

| 记录项 | 当前状态 |
| --- | --- |
| 实际修改文件 | [数据库迁移](../../../../migrations/011_reading_session_branches.sql) · [会话服务](../../../../app/modules/reading/service.py) · [Checkpoint 读取](../../../../app/modules/reading/state.py) · [API 路由](../../../../app/gateway/routers/reading.py) · [工作台交互](../../../../../frontend/src/features/reading/components/DialoguePane.tsx) |
| PostgreSQL checkpoint 验证 | PostgreSQL 18 隔离实例通过了空库初始化、迁移重复执行、旧会话升级、固定 checkpoint 重连读取、引用缺失、来源会话外键保护与整书删除验证。 |
| 后端回归 | 阅读问答、分支、记忆、Run 和架构专项共 97 项通过，1 项缺隔离 Redis 跳过。最终全套共 439 项通过、8 项跳过、1 项失败。失败来自已有评估测试的 HTTP 模拟，评估脚本请求 `/document`，模拟只处理 `/turns`。跳过项依赖 Milvus、真实 DeepSeek、隔离 Redis 或组合集成环境。[分支回归](../../../../tests/app/modules/reading/test_reading.py) · [评估测试](../../../../tests/evals/test_reading_evaluate.py) |
| 工作台验收 | `npm test` 通过 3 项，`npm run test:browser` 通过 3 项，`npm run build` 通过。浏览器测试覆盖分叉请求丢失响应后的重试、父分支各自追加、刷新、切换和返回来源会话。[浏览器测试](../../../../../frontend/tests/browser/reading.spec.ts) |

验证使用本机隔离 PostgreSQL，后端执行 `pytest --import-mode=importlib -q --tb=short --show-capture=no -ra`。在 Windows 上使用 Selector 事件循环运行 pytest。部署顺序见 [后端 README](../../../../README.md)。
