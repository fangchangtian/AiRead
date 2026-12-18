# AI_read2 后端目录与运行机制设计

本方案面向哲学阅读产品的多 Agent 协作、文档导入与复杂 RAG。后端分成两个 Python 包，依赖方向为 **`app → ai_read_harness`**。阅读应用决定谁可以读哪本书、何时可以回答、引用是否有效。Harness 接受已授权的上下文，执行 Agent、工具和检索流程。两个包可以运行在同一进程，API 和导入 Worker 继续作为两个独立入口。

DeerFlow 将 Agent Harness 与应用入口分包，通过中间件扩展 Agent 执行，并按线程管理工作空间。它也提供模型与工具调用的追踪集成。本项目借用这些边界，把阅读权限、索引版本、引用和导入任务纳入自己的设计。下文目录均为目标布局。标注“后续”的部分随相应功能落地。[DeerFlow 架构](https://github.com/bytedance/deer-flow/blob/main/docs/ARCHITECTURE.md) · [DeerFlow 配置示例](https://github.com/bytedance/deer-flow/blob/main/config.example.yaml) · [DeerFlow 后端与追踪](https://github.com/bytedance/deer-flow/blob/main/backend/README.md)

## 1. 目录总览与职责

### 1.1 后端根目录

```text
AI_read2/
└── backend/
    ├── docs/
    │   └── project_management/   # 规划、任务、技术设计与进度
    ├── app/                      # 阅读应用、进程入口及外部系统适配
    ├── packages/
    │   └── harness/              # 仓库内可安装的执行能力包，有独立的 pyproject.toml
    ├── config/                   # 纳入版本管理的声明式策略，配置示例见第 2 节
    │   ├── runtime.yaml          # 默认模型、执行预算、中间件配置及观测选项
    │   ├── retrieval.yaml        # 召回路数、候选数、融合和重排策略
    │   └── agents.yaml           # 后续的角色、工具集合和可委派关系
    ├── tests/                    # 自动化回归
    │   ├── architecture/         # 检查包依赖方向和独立导入
    │   ├── harness/              # 内存替身验证中间件、线程、Agent 及 RAG 算法
    │   └── app/                  # API、权限、历史兼容、存储适配与 Worker 行为
    ├── evals/
    │   └── retrieval/            # 带标注的检索样例和排序质量评测
    ├── migrations/                  # 沿用现有编号 SQL 目录，保存业务表与索引变更
    └── requirements.txt          # API 与 Worker 的环境依赖，安装本地 Harness 包
```

### 1.2 App 层

```text
backend/app/
├── main.py                       # 暴露 app.main:app，挂载路由与应用生命周期
├── gateway/                      # HTTP 边界，处理身份、请求和错误响应
│   ├── routers/                  # books.py 与 reading.py 将请求交给应用服务
│   ├── schemas/                  # 对外请求、响应及引用展示模型
│   └── middleware/               # HTTP 请求 ID、耗时及请求日志上下文
├── bootstrap/                    # API 和 Worker 的依赖组装与资源关闭
│   ├── settings.py               # 读取 YAML 与环境配置，生成已校验的有效配置
│   ├── registry.py               # 把受支持的组件名称映射到工厂
│   ├── api.py                    # 组装阅读服务、工具、执行链与检索器
│   └── worker.py                 # 组装队列消费者、解析器和索引写入器
├── core/                         # 跨业务复用的应用错误、标识及基础类型
├── modules/                      # 产品用例与一致性规则
│   ├── books/                    # 书籍归属、上传、ready 状态、索引版本和导入任务
│   │   ├── worker.py             # 按书加锁，检查重放，调度导入阶段并处理失败
│   │   ├── indexing.py           # 解析、切分、索引写入与进度恢复
│   │   └── repository.py         # 读写书籍、任务、正文、片段和就绪快照
│   └── reading/                  # 阅读会话、轮次幂等、历史与引用规则
│       ├── service.py            # 会话授权、并发锁、查重与最终提交
│       ├── state.py              # 阅读 checkpoint 的版本、编码与兼容读取
│       ├── citations.py          # 证据编号、出处定位、旧引用有效性
│       ├── retrieval.py          # 为当前用户解析可读书籍并复核索引版本
│       ├── retrieval_policy.py   # 根据书籍与问题意图选取已注册的检索策略
│       ├── workflows/            # 有序业务步骤，如 grounded_qa.py 原文问答
│       ├── agents/               # 后续的导读、细读、跨书对照角色和角色提示词
│       └── tools/                # 后续供角色调用的原文检索、上下文展开等阅读工具
├── infra/                        # 接入真实存储、模型及运维系统
│   ├── database/                 # SQLAlchemy engine、session 工厂、ORM 公共基类
│   ├── checkpointer/             # PostgreSQL saver 及专用连接池
│   ├── retrieval/                # 受范围约束的关键词查询、向量召回及片段回表
│   ├── vector/                   # Milvus 集合管理、索引写入和底层搜索
│   ├── llm/                      # DeepSeek 等模型的调用适配
│   ├── embedding/                # DashScope 等向量化服务的调用适配
│   ├── rerank/                   # DashScope 等重排服务的调用适配
│   ├── parsing/                  # MinerU 等外部解析服务的调用适配
│   ├── queue/                    # Redis Streams 与内存队列的收发、认领和确认
│   ├── storage/                  # S3 兼容、内存、本地文件及作用域内的产物读写
│   └── observability/            # structlog 输出及后续 trace、metric 导出
└── worker/                       # 独立导入进程
    ├── loop.py                   # 认领消息、调用处理器、退避与 ACK
    └── __main__.py               # 暴露 python -m app.worker
```

### 1.3 Harness 层

```text
backend/packages/harness/
├── pyproject.toml                # 声明本包的安装方式和运行依赖
└── ai_read_harness/
    ├── config/                   # 强类型执行参数与约束，接收宿主传入的值
    ├── run/                      # Run 模型、上下文、状态转换、领取协议和协作取消
    ├── scheduler/                # 按队列轮询并派发已领取的 Run
    ├── runtime/                  # 运行器管理截止时间和中间件生命周期
    ├── events/                   # 类型化运行事件
    ├── tracing/                  # Run 遥测和链路标识
    ├── checkpoints/              # 版本化步骤状态和工具结果
    ├── storage/                  # 通用存储实现预留
    ├── middleware/               # 调用钩子、组合顺序、异常及取消的退出语义
    ├── threads/                  # 逻辑线程标识、checkpoint 命名空间和产物键规则
    ├── subagents/                # 后续的子任务委派、限并发、取消传播与结果汇总
    ├── tools/                    # 后续的工具协议、参数校验和统一调用入口
    └── rag/                      # 可独立执行的文档处理与检索
        ├── types.py              # 候选片段、来源、页码、排名及证据元数据
        ├── ports.py              # Embedder、召回器、Reranker 等能力契约
        ├── parsing/              # 文档结构、文本提取、质量判断和解析回退
        ├── chunking/             # 统一切分入口、配置与片段模型
        │   └── structural_semantic/  # legacy 和 paragraph-v2 共用的切分方案
        └── retrieval/            # 并行召回、RRF 融合、重排、超时与降级
```

通用执行流程只导入 Harness 内的类型和协议。App 的 `bootstrap` 负责注入适配器，例如向 Harness 传入已经限定书籍范围的召回器。阅读工作流可以直接调用检索管线，离线评测也可调用同一管线。接入多 Agent 后，阅读工具继续复用这条执行路径。

## 2. 配置驱动如何落地

**配置归属取决于谁有权决定这个值。** 运维在环境变量中提供连接地址、密钥及部署覆盖值。仓库中的 YAML 声明可复现的执行策略。App 根据当前问题、书籍特征和允许的书籍级偏好选择策略。用户身份、授权范围与索引版本由服务端读取并校验。

下面是拟议的 `config/retrieval.yaml` 节选。数值只用于说明结构，迁移时从现有配置提取基线。

```yaml
default_profile: balanced
profiles:
  balanced:
    vector_k: 20
    keyword_k: 20
    fusion: rrf
    rrf_k: 60
    rerank_candidates: 12
    final_k: 5
```

启动时，`core/settings.py` 按“类型默认值 → 仓库配置 → 已声明的环境覆盖项”合并。随后校验候选数关系、组件名称、工具集合及中间件顺序，`registry.py` 将名称解析成对象。API 与 Worker 共用这套装配规则，仅初始化各自需要的资源。密钥仅在适配器初始化时解析。

一次执行固定使用一个有效配置快照，记录去除密钥后的配置版本及策略名。导入任务如支持跨部署重投，将影响切分、Embedding 和索引兼容性的配置版本随任务持久化，Worker 按该版本恢复。首次落地在进程启动时加载配置；策略变更经检索评测后随部署生效。书籍特征和意图选择沿用仓库已有的方案。[自适应混合检索架构设计](./自适应混合检索架构设计.md)

## 3. 中间件链负责哪些操作

| 执行位置 | 归属 | 调用顺序与边界 |
| --- | --- | --- |
| HTTP 请求 | `app/gateway/middleware` | 建立请求上下文，调用路由，写响应耗时，最后清理日志上下文。身份和会话归属由 Gateway 与阅读服务验证。 |
| 一次 Agent 运行 | `ai_read_harness/runtime`、`middleware` | App 授权并取得会话锁后创建 RunContext。外层记录运行结果，中层施加超时与预算，内层调用阅读工作流。各层按逆序退出，异常和取消都触发清理。 |
| 模型、工具和子 Agent 调用 | Harness 的调用入口 | 钩子记录阶段耗时、用量和父子关系。工具只接收本次运行授予的能力，子调用继承剩余预算和截止时间。 |
| 原文问答 | `app/modules/reading/workflows` | 改写问题、检索、生成、校验引用有显式的数据依赖，保留为可单测的工作流步骤。最终写回由阅读服务负责。 |

配置可选择可选中间件及参数。线程绑定、授权范围和写回前的索引版本校验属于执行前提，不能通过配置移除。并行召回的单路失败、重排超时及 RRF 回退由 RAG 管线判定，观测中间件只记录判定结果。这样可以区分“回答成功但检索降级”和“整轮执行失败”。

## 4. 线程如何隔离状态和数据

这里的线程指一次可跨请求恢复的阅读会话。应用持有用户与会话的归属关系，Harness 只接收本次运行可使用的上下文。

| 标识或资源 | 所有者 | 规则 |
| --- | --- | --- |
| `session_id` / `thread_id` | App 会话、Harness 执行上下文 | 服务端确认会话归属后映射为现有的 `reading:{session_id}`，历史 checkpoint 按原键和状态版本读取。 |
| `turn_id` / `run_id` | App 阅读轮次、Harness 单次执行 | 同会话按 `turn_id` 查重。同题重复提交返回已有结果，复用该 ID 提交不同问题返回冲突。实际重新执行的尝试生成新的 `run_id`。 |
| 检索范围 | App 阅读服务与召回适配器 | 只传入已授权书籍和索引版本。关键词查询、Milvus 过滤及回表均使用相同范围，保留召回、重排和提交时的版本复核。 |
| 子 Agent 工作区 | Harness 委派器 | 子任务继承父线程和可见范围，以子运行 ID 分隔草稿、临时状态及产物。父工作流验证结果后统一提交阅读轮次。 |
| 共享图书索引 / 导入任务 | App 图书模块与 Worker | 索引按书籍和索引生命周期管理，可供多个已授权会话复用。Worker 按 `job_id` 恢复导入进度，提交业务状态后确认消息。 |

同一会话沿用 PostgreSQL 会话级业务键对应的事务 advisory lock，让并发请求在多个 API 进程之间也能互斥。不同会话各自读取历史，各自提交。运行上下文显式传递给并行任务。日志上下文只做关联，权限判断使用服务端已验证的数据。

后续产生文件时，由存储适配器将逻辑线程映射为路径安全的键，例如 `threads/<session_uuid>/runs/<run_uuid>/artifacts/`。原始图书、共享索引和线程临时产物各有生命周期。跨书对照由 App 对每本来源书逐一授权，并分别记录其索引版本。[现有阅读状态](../../../../app/modules/reading/state.py) · [现有会话并发与提交逻辑](../../../../app/modules/reading/service.py)

## 5. 可观测性如何贯穿 API、Agent、RAG 与 Worker

Harness 定义事件与观测接口，在执行位置产生数据。App 的适配器负责格式化、采样与导出。首版复用现有结构化日志和 request ID，后续可接 OpenTelemetry 或模型追踪平台，阅读用例通过同一接口发出事件。

| 需要回答的问题 | 记录位置 | 关键数据 |
| --- | --- | --- |
| 一次问答慢在哪里 | Gateway 建根 span，运行、改写、分路召回、融合、重排和模型调用建子 span | `request_id`、`trace_id`、`thread_id`、`run_id`、阶段耗时、配置版本 |
| 一次子任务由谁发起 | 委派器与工具调用入口 | `parent_run_id`、角色、工具名、耗时、token 用量（供应商提供时）、完成或取消状态 |
| 本轮为何只使用关键词结果 | RAG 管线及阅读服务 | 各路返回数和失败原因、RRF 参数、重排状态、证据数量、引用校验结果 |
| 导入为何重跑、是否完成 | 入队端与 Worker | 传播 trace 上下文并关联 `job_id`，每次消费记录投递次数（可用时）、阶段、耗时、失败原因与 ACK 结果 |

日志和 trace 可通过运行标识定位个例。聚合指标使用角色、阶段、后端和结果等低基数字段，避免将会话 ID 作为标签。默认采集耗时、数量和错误类别，省略书籍原文、问题正文和密钥。观测导出故障单独计数，阅读会话与任务状态以各自的持久化提交为准。检索排序质量由 `evals/retrieval` 的标注样本验证，可用相同配置版本对照线上降级率与时延。[现有 HTTP 请求关联](../../../../app/gateway/http.py) · [现有混合检索观测字段](../../../../packages/harness/ai_read_harness/rag/retrieval/pipeline.py)

## 6. 一次带原文引用的回答如何穿过这些目录

1. Gateway 收到请求并绑定 request ID。阅读服务验证用户、会话与图书关系，获取会话锁，先检查该轮是否已完成。
2. 对新轮次，阅读服务取得就绪索引版本并选择检索策略。运行器在不可变上下文中绑定线程、运行 ID、可用工具、授权范围和配置快照。
3. 运行器进入中间件链。`grounded_qa` 改写问题，调用 RAG 管线。PostgreSQL 和 Milvus 适配器按已授权范围召回，管线融合候选并执行配置的重排，同时记录每个分支的结果。
4. 工作流依据证据生成回答，阅读模块校验引用与索引版本。成功后按现有 checkpoint 格式提交轮次，再向调用方返回。超时或取消时中止子任务、释放锁，并记录本次运行的终态。

## 7. 从现有代码迁入及验收

| 次序 | 现有代码与迁入点 | 验收条件 |
| --- | --- | --- |
| 1. 建立包边界 | 将 `app/rag/ports.py`、切分及融合逻辑提到 Harness。拆出 `hybrid.py` 内的书籍权限和索引快照校验，留在 App。 | Harness 可独立安装导入。用内存召回器和重排器执行后得到相同排序与降级状态。架构测试阻止 Harness 导入 `app`。 |
| 2. 配置和装配 | 从 `app/core/config.py` 提取运行参数。将 `app/main.py`、`app/worker/__main__.py` 和 `rag/retrieval/dependencies.py` 中的资源组装归入 bootstrap。 | 现有环境变量有效，API 和 Worker 均可从原入口启动，错误配置在启动阶段指出具体字段。 |
| 3. 接入执行链和线程上下文 | 从 `modules/reading/qa.py` 提取原文问答工作流，复用 `service.py` 的锁和提交协议、`state.py` 的历史格式。 | 两个会话并行互不串读，同会话重复提交行为一致，旧 checkpoint 可读，检索期间重建索引不会提交失效的新答案。 |
| 4. 接通观测与索引任务 | 用已有 structlog 实现观测接口，将 `worker/pipeline.py` 内的图书索引编排迁至 `books/indexing.py`。 | 能用一次请求定位慢召回和降级原因，能按 job ID 追溯重投，重复投递后图书索引一致。 |
| 5. 引入首组协作角色 | 跨书对照上线时创建阅读 agents、tools 和 Harness subagents，由配置声明委派关系。 | 子任务只检索获准书籍，父任务取消会传递给子任务，回答能按各自索引版本定位到对应书籍与页码。 |

首次实施以现有的单书问答和导入链路为回归基线。多 Agent 的首个落地场景选用跨书对照，因为它能同时检验委派、书籍授权范围、分来源引用及父子运行追踪。
