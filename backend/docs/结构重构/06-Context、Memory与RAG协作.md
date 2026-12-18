# 06｜Context、Memory 与 RAG 协作及目录迁移指南

> **本轮范围**　按 [决策清单](00-Agent重构决策清单.md) F3、G3 保留现有 Context、阅读摘要、RAG 与工具接口。本章的拆分步骤供后续独立改造时参考。切换 Agent 时只验证现有行为，直接使用第 5 节的回归命令。

**后续若启动本章改造，第一步只拆 [reading/context/strategy.py](../../app/modules/reading/context/strategy.py) 里的收集计划。** 把“从哪里收集材料”移到同级的 `collection.py`，让“预算内保留哪些材料”继续留在原处。先验证模型收到的内容和最终可引用的证据都没有变化，再决定是否继续拆。

项目已经有 [reading/memory/](../../app/modules/reading/memory/)，负责持久化阅读会话的历史摘要。[第 01 章](01-Harness目录架构设计.md) 中暂缓创建的 `memory/` 指 Harness 顶层的通用记忆包。本轮保留应用层的记忆服务、数据库和索引结构。

下文用 `reading/` 表示 [app/modules/reading/](../../app/modules/reading/)，用 `harness/` 表示 [packages/harness/ai_read_harness/](../../packages/harness/ai_read_harness/)。源码链接均指向重构前的位置。

## 1. 用一次追问确定三个模块的边界

假设读者在《韩愈文集》中先问“《师说》怎么解释老师的职责？”，随后追问“他在《进学解》里也这么说吗？”

| 需要解决的问题 | 负责模块 | 这次提问中的具体结果 |
| --- | --- | --- |
| “他”和“这么说”指什么？ | 阅读上下文的改写阶段 | 从对话历史中补全人物、篇名和比较对象，形成检索问题 |
| 原文有哪些段落支持比较？ | RAG 与阅读检索服务 | 返回候选片段，阅读工作流核对索引版本并构造证据表 |
| 早先的对话太长，哪些内容可以复用？ | 阅读 Memory | 提供与当前会话、书籍、索引及历史前缀相符的摘要 |
| 这一次调用能放入多少材料？ | Context | 按预算选择证据、对话和摘要，生成请求内容及可见证据表 |
| 回答引用的段落真的提供给模型了吗？ | 阅读问答工作流 | 用本次可见证据表校验引用 |

**判断重构是否成功，先看引用。** 假设召回了 A、B、C 三段，预算只容纳 A、C，摘要中又提到 B。最终回答只能引用 A、C。即使模型在纠错时要求引用 B，也不能从原始召回结果里把 B 补回去。摘要能帮助理解对话，不能充当原文出处。

## 2. 沿现有代码追踪数据

### 2.1 从问题到证据

1. 打开 [grounded_qa.py 的 load_evidence](../../app/modules/reading/workflows/grounded_qa.py#L239)。普通检索可以先改写问题。已有定位结果 `positioned_result` 时直接使用该结果，跳过改写和再次检索。两条路径都校验 `expected_version`。
2. [reading/retrieval.py](../../app/modules/reading/retrieval.py) 连接书籍服务和检索后端。[Harness 的 HybridPipeline](../../packages/harness/ai_read_harness/rag/retrieval/pipeline.py) 承担可复用的混合检索流程。[fusion.py](../../packages/harness/ai_read_harness/rag/retrieval/fusion.py) 负责融合排序。
3. 工作流通过 [EvidenceTable.from_result](../../app/modules/reading/citations.py) 将结果转换为阅读证据。若启用 [Agent 补充检索](../../app/modules/reading/workflows/agent_qa.py)，规划器可以调用书内搜索，工作流合并可用证据后再生成最终答案。

这里最容易误改的是 [provide_reading_evidence](../../app/modules/reading/context/providers.py#L83)。收集计划把它命名为 `rag`，但到这一步证据已经传入。它负责检查、登记证据和构建候选项。**不要在这个 Provider 中再次调用检索服务**，否则一次提问可能发生重复检索，两次结果也可能来自不同索引版本。

### 2.2 从证据到模型输入

阅读 [reading_collection_plan](../../app/modules/reading/context/strategy.py) 时，把三个调用阶段分开看。

| 阶段 | 当前入口 | 必须保留的行为 |
| --- | --- | --- |
| 改写问题 | `prepare_rewrite_context` | 收集计划只运行 history。预算选择可用已有历史做临时压缩，无需读取持久化摘要 |
| 生成回答 | `prepare_answer_context` | 收集历史和证据，再按条件加载上一章信息、策略和摘要。保留有 Token 预算和无预算两条路径 |
| 纠正回答 | `prepare_correction_context` | 沿用生成阶段选中的证据，必要时压缩对话和摘要。必需内容超预算时沿用现有错误处理 |

[ContextStore](../../packages/harness/ai_read_harness/context/store.py) 只在一次模型调用内共享数据。[collect_context](../../packages/harness/ai_read_harness/context/pipeline.py) 按 Provider 声明的输入、输出、跳过规则和超时收集材料。跨轮次复用交给阅读记忆服务，进程中断后的继续执行见 [第 04 章](04-状态管理与断点恢复.md)。

已接入的阅读摘要服务与计划中的 Memory 工具分开考虑。对会写库的 RAG 调用和后续 Memory 工具，先明确可查询或去重的调用标识。若同轮工具乱序完成，按 [第 03 章](03-Agent编排机制.md) 恢复请求与结果的对应关系，继续沿用本章的证据排序、来源校验和引用规则。

在 Token 预算路径中，`_token_answer` 先按 `(source_id, version)` 去重，再调用 `_select_reading_context`。生成阶段默认证据、对话、摘要的预算份额为 `60/30/10`。实际选择还会检查证据是否能放下、渲染后的总成本和摘要是否节省空间。上一章信息只使用剩余空间。迁移时不要把这些份额改成三段独立的字符截断。

### 2.3 记忆什么时候读，什么时候写

| 入口 | 当前行为 | 迁移时要保护的条件 |
| --- | --- | --- |
| [skip_memory](../../app/modules/reading/context/providers.py#L145) | 未启用记忆、无可用证据或缺少带索引版本的书内证据时跳过 | 只有网络证据时也不能据此加载书内摘要 |
| [provide_reading_memory](../../app/modules/reading/context/providers.py#L170) | 取书内证据快照，调用 `ReadingMemoryReader.read_summary` | 保留可选 Provider、2 秒超时与指定的可恢复异常。不要吞掉取消或无关错误 |
| [ReadingService.bind_memory](../../app/modules/reading/service.py#L230) | 按用户和会话绑定仓储，按维护开关设置 `refresh_on_read` | 保留用户、会话隔离。不要把 Reader 缓存在全局 ContextStore 中 |
| [ReadingMemoryService](../../app/modules/reading/memory/service.py) | 校验摘要版本和覆盖范围，允许刷新时复核已提交历史并按 revision 写入 | 历史长度相同也可能内容已变。保留摘要指纹、写前复查和并发冲突处理 |

注意两种刷新时机。关闭主动维护时，读取摘要可能触发刷新。开启主动维护时，读取走只读路径，由 [ReadingService._maintain_memory](../../app/modules/reading/service.py#L240) 按条件对已提交历史执行同步。拆 Provider 时保留这两种模式，避免把摘要更新挂到每个模型节点或工具节点上。

## 3. 后续可选的目录与文件归属

以下只列相关文件。标记“新增”的文件是建议，其他路径沿用现状。

```text
backend/
├── app/modules/reading/
│   ├── workflows/                  # 问题改写、检索、补充证据、回答和纠错
│   ├── retrieval.py                # 书籍检索、索引和后端适配
│   ├── citations.py                # 阅读证据与引用
│   ├── context/
│   │   ├── strategy.py             # 保留三个 prepare_* 入口
│   │   ├── collection.py           # 新增，阅读 Provider 的执行计划
│   │   ├── selection.py            # 按需新增，阅读候选选择和预算分配
│   │   ├── providers.py            # 读取各来源并转换成候选项
│   │   ├── budget.py               # 阅读任务预算计算
│   │   └── construction/builder.py # 渲染模型实际收到的内容
│   └── memory/
│       ├── policy.py               # 保留近期对话、计算摘要覆盖范围
│       ├── service.py              # 摘要读取、校验、刷新
│       └── repository.py           # PostgreSQL 持久化
└── packages/harness/ai_read_harness/
    ├── context/                    # 通用收集、选择、压缩、构建机制
    └── rag/                        # 通用解析、切分、检索接口与算法
```

**以后新增代码时，先看它需要知道哪些业务信息。**

| 变更需求 | 首选位置 | 原因 |
| --- | --- | --- |
| 让上次引用的章节更优先 | `reading/context/` | 需要理解阅读位置和章节 |
| 摘要保留更多近期轮次 | `reading/memory/policy.py` | 影响历史覆盖范围，需检查摘要策略版本 |
| 调整通用候选装箱算法 | `harness/context/selector/` | 只依赖候选项和成本函数，可供多个任务使用 |
| 调整通用混合检索融合算法 | `harness/rag/retrieval/fusion.py` | 只需要排名和候选标识 |
| 更换向量数据库实现 | [app/infra/retrieval/](../../app/infra/retrieval/) | 具体客户端、连接和异常适配留在基础设施层 |

当另一个业务也需要相同的摘要读写能力时，再比较两者的作用域、失效规则和持久化接口。能脱离书籍、章节和阅读会话独立测试的部分才适合提取到 Harness。即使以后提取，阅读权限和索引校验仍由 App 负责。

## 4. 后续改造的拆分与验证顺序

### 提交一 · 提取收集计划

1. 在 `reading/context/` 新建 `collection.py`，先只移动 `reading_collection_plan` 和它用到的 Provider、Key、`ProviderStep` 导入。保留函数签名。
2. 在 `strategy.py` 用 `from .collection import reading_collection_plan as reading_collection_plan` 保留旧导入。让 `_collect_reading` 继续负责日志字段、版本、deadline 和取消检查。新文件不要反向导入 `strategy.py`。
3. 对照迁移前后的计划，检查每个步骤的名称、顺序、输入输出、可选性、超时和跳过条件。特别检查无 Token 预算时才出现的 `visible_evidence` 步骤。只对比最终回答文本很容易漏掉这类差异。

**到这里可以停。** 如果当前主要问题是收集来源难以辨认，这个改动已经能解决。后续拆分取决于选择规则是否仍然难以独立测试。

### 提交二 · 按需提取选择逻辑

| 从 `strategy.py` 移出 | 建议去向 | 注意事项 |
| --- | --- | --- |
| `ReadingSelectionBudget`、`_select_reading_context`、`_token_answer` | `selection.py` | 一起移动选择相关的渲染、计数与日志依赖。跨文件调用的函数可改成模块公开名称 |
| `_log_selection`、`READING_SELECTION_VERSION` | 随选择逻辑移动 | 纠错入口仍需日志函数。原模块继续导出版本和预算类型，避免破坏调用方 |
| 三个 `prepare_*`、`_collect_reading`、兼容路径 | 留在 `strategy.py` | 保持工作流入口、无预算行为及配置版本一致 |

先检查 [budget.py](../../app/modules/reading/context/budget.py) 对预算类型的导入，以及 [registry.py](../../app/bootstrap/registry.py) 对策略版本的导入。让 `strategy.py` 依赖 `collection.py` 和 `selection.py`，两个新文件都不回引它。单纯移动代码时保持版本值不变。若要调整筛选规则或摘要格式，另开一次变更，单独评估版本及旧数据兼容性。

### 提交三 · 只在确有替换需求时抽象记忆仓储

当前读取方已经有 `ReadingMemoryReader` 协议，服务构造函数仍标注具体的 `PostgresReadingMemoryRepository`。如果需要替换存储实现，可以先在 `reading/memory/` 内为 `read` 和 `replace` 提取最小协议，保留 `expected_revision` 语义。数据库实例继续由 `ReadingService.bind_memory` 组装。没有第二种实现需求时可跳过这一步。

## 5. 回归验证与停止条件

在 `backend/` 下执行。迁移前先保存一份结果，每个提交后重复执行，比较失败和跳过的用例。

```powershell
# 阅读业务、摘要与证据选择
.\.venv\Scripts\python.exe -m pytest -q -rs tests/app/modules/reading/test_reading_qa.py tests/app/modules/reading/test_reading_budget.py tests/app/modules/reading/memory

# 混合检索、通用组件与依赖方向
.\.venv\Scripts\python.exe -m pytest -q -rs tests/app/modules/reading/test_hybrid_retrieval.py tests/harness/context tests/harness/rag tests/architecture/test_harness_boundary.py
```

| 验收场景 | 应观察到的结果 | 优先查看 |
| --- | --- | --- |
| 追问、预算不足、纠错重试 | 纠错沿用可见证据，摘要不会进入引用列表 | [test_reading_qa.py](../../tests/app/modules/reading/test_reading_qa.py) |
| 记忆服务不可用 | 已有证据仍能支持回答，不因摘要读取失败扩大引用范围 | [test_reading_qa.py](../../tests/app/modules/reading/test_reading_qa.py) |
| 历史等长替换、策略升级、写前历史变化 | 旧摘要失效，更新时不发布已过期的摘要 | [memory/test_service.py](../../tests/app/modules/reading/memory/test_service.py) |
| 调整检索适配后 | 对相同固定输入，融合顺序和降级信息与基线一致 | [test_hybrid_retrieval.py](../../tests/app/modules/reading/test_hybrid_retrieval.py) |
| 业务与通用模块拆分后 | Harness 不导入 App | [test_harness_boundary.py](../../tests/architecture/test_harness_boundary.py) |

建议补一个小型参数化测试，直接检查收集计划。改写阶段只有 `history`。生成阶段开启 Token 选择时依次为 `history → rag → previous_chapter → policy → memory`，关闭时在 `rag` 后插入 `visible_evidence`。再用伪造的 Reader 验证仅有网络证据时读取次数为零。

**完成标准**是固定输入下的检索次数、模型请求内容、可见引用、摘要读写时机和失败行为均与迁移前一致。若其中一项变化，先定位到最近一次移动的函数，暂停后续拆分。目录整理与行为调整分开验收。
