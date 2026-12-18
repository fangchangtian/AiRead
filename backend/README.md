# AI_read2 后端本地启动

[项目管理文档](docs/project_management/README.md)

这份说明从干净检出和空 PostgreSQL 数据库开始。API 和独立 Worker 在同一台开发机上运行，共用 Redis Streams、S3 兼容桶和 Milvus 集合。

## 目录结构

| 路径 | 职责 |
| --- | --- |
| `app/core/` | 应用配置、日志、通用异常与标识 |
| `app/bootstrap/` | API、Worker 和依赖的运行时装配 |
| `app/gateway/` | HTTP 路由、请求与响应、认证和中间件 |
| `app/modules/` | 图书、阅读和 Run 业务 |
| [app/modules/books/worker.py](app/modules/books/worker.py) | 图书导入的并发锁、重放检查、切片与索引调度、失败处理 |
| `app/infra/` | 数据库、存储、队列、模型与检索适配 |
| `app/worker/` | 图书导入 Worker 入口与消费循环 |
| `packages/harness/` | 可独立安装的 Harness，提供 Agent、上下文和 RAG 组件 |
| `config/`、`migrations/` | 本地配置模板、运行参数和 PostgreSQL 迁移 |
| `tests/`、`evals/`、`docs/` | 自动化测试、评估工具和开发文档 |

安装依赖后，在 `backend` 执行 `python -m pytest`。应用测试按业务模块和适配器归档，Harness 与架构测试分别位于 `tests/harness/` 和 `tests/architecture/`。

## 1. 安装依赖并配置环境

从 `backend` 目录执行。基线使用 Python 3.13.5。

```powershell
python -m venv .venv
& ./.venv/Scripts/python.exe -m pip install -r requirements.txt
if (-not (Test-Path -LiteralPath .env)) {
    Copy-Item -LiteralPath config/local.env.example -Destination .env
}
```

在 `.env` 中填入本地连接配置。

| 依赖 | 配置 |
| --- | --- |
| PostgreSQL | 准备独立空数据库和拥有该库的应用用户，填写 `DB_*`。初次启动 API 时，该用户会在库中初始化 LangGraph checkpoint 表。 |
| Redis | 启动可访问的 Redis 服务并填写 `QUEUE_REDIS_URL`。API 和 Worker 使用相同的 `QUEUE_STREAM` 与 `QUEUE_GROUP`，由 Worker 创建消费组。 |
| S3 兼容存储 | 预先创建 `STORAGE_BUCKET`，填写端点和具有对象读写权限的凭据。本地 HTTP 使用 `STORAGE_SECURE=false`。 |
| Milvus | 启动 Milvus 并确认目标数据库已存在。填写 `MILVUS_URI`、`MILVUS_DB`、`MILVUS_CHUNK_COLLECTION` 和服务需要的令牌。 |
| Embedding | 填写 `EMBEDDING_API_KEY`。默认模型为 DashScope `text-embedding-v3`，默认维数为 1024。API 和 Worker 共用索引配置。 |

首次启动可保持 `RETRIEVAL_QA_ENABLED=false`。验收问答时开启开关并配置 `DEEPSEEK_API_KEY`。只有使用 MinerU 回退时才需要填入 `MINERU_TOKEN`。

## 2. 从空库初始化 PostgreSQL

先用管理员连接 PostgreSQL 维护库，创建应用角色及独立库。角色或库已存在时直接使用其连接配置。

```sql
CREATE ROLE ai_read LOGIN;
\password ai_read
CREATE DATABASE ai_read OWNER ai_read;
```

从 `backend` 以应用用户运行以下命令。示例中的地址、角色和库名对应 `local.env.example`，`psql` 按服务器认证配置提示输入密码。

```powershell
psql -X -h 127.0.0.1 -p 5432 -U ai_read -d ai_read -f migrations/init_empty_database.sql
```

[空库入口](migrations/init_empty_database.sql)依次运行 000–013。006 使用 `CREATE INDEX CONCURRENTLY`，入口按自动提交执行。数据库用户需有安装 `pg_trgm` 的权限，或由数据库管理员预装扩展。

### 单书 QA 笔记

若由 postgres 代应用角色运行 013，在同一数据库用表所有者执行一次[笔记授权脚本](migrations/grant_reading_notes.sql)。脚本中的应用角色为 `"AI_read"`，其他部署按实际 DB_USER 调整。使用应用角色自行建表时可跳过此步。

已有库执行 [013_reading_notes.sql](migrations/013_reading_notes.sql)。在阅读页点击「保存为笔记」，通过「本书笔记」编辑批注、检索、勾选问题和填写章节名。每本书保留一份最新草稿。修改其中的批注或删除对应笔记会清除该草稿。

在 backend 目录另开终端运行 `python -m app.modules.notes.worker`。它使用 API 相同的数据库、Embedding 和 Milvus 配置，自动初始化 `MILVUS_QA_COLLECTION`（默认 `book_qa_questions`）。为笔记指定独立集合。索引未就绪时可以保存和浏览。更换同维度模型后点击「重建本书索引」，更换维度时先指定新集合。

通过 `GET /api/v1/books/{book_id}/notes` 获取 `notes[].units[].id`。将同义提问、回答术语、多问、相反观点和无关问题写入 UTF-8 JSON 数组，每项形如 `{"query":"为何记录水位？","expected":["片段 UUID"]}`，无关问题使用空数组。在索引就绪后执行 `python -m evals.reading.evaluate_notes http://127.0.0.1:8000 用户ID 书籍ID cases.json --limit 10`，比较三种模式的召回率、首个正确排名、无关问题命中率与接口 P95 耗时。

已有数据库按顺序补齐迁移。启用阅读会话 Memory 前应用 [010 阅读摘要迁移](migrations/010_reading_memory.sql)，并为 API 和独立 Run Worker 同时设置 `READING_MEMORY_ENABLED=true`。默认关闭。关闭开关后沿用既有阅读上下文压缩策略。

部署阅读会话分支时，先应用 [011 阅读会话分支迁移](migrations/011_reading_session_branches.sql)，再更新 API 和独立 Run Worker。空库初始化脚本已包含该迁移。备份和恢复数据库时同时保留会话表与 LangGraph checkpoint 数据，以便重新读取分支继承的历史。

部署会话重命名与归档时，已有数据库需先应用 [012 阅读会话管理迁移](migrations/012_reading_session_management.sql)。空库初始化脚本会自动应用该迁移。

启用后，模型调用前读取通过校验的会话摘要，轮次提交后更新摘要。更新失败时，后续成功提交或同轮重放会依据已提交历史和摘要覆盖范围补齐。现有摘要继续使用原表结构。启用或关闭 Memory 会更新 Run 配置版本，请先处理完旧配置下的在途任务。

阅读页通过 `POST /api/v1/runs` 提交问答。本地模板已选择 LangGraph。已有环境可在 API 和独立 Run Worker 中同时设置以下参数。启用 Agent 需要已声明工具调用能力的模型。

```dotenv
RETRIEVAL_QA_ENABLED=true
READING_AGENT_ENABLED=true
READING_AGENT_BACKEND=langgraph
```

每个 Run 由一个阅读 Agent 准备证据、按需补查当前书籍并生成带引用的答案。Worker 每轮最多执行两次补查。LangGraph 在 PostgreSQL 保存证据和完成引用校验的答案，Worker 接管后可从已保存的步骤继续，再将轮次写入阅读会话。前端通过原有 Run 事件流显示进度和已提交结果。调用 Agent 判断是否需要补查时，Run 事件会记录 `checkpoint_saved`，其 `data.step` 为 `agent_graph_started`。

独立 Worker 须与 API 使用相同配置并连接同一 PostgreSQL。`READING_AGENT_BACKEND=loop` 可选择原有的书内补查循环。切换 Agent 开关或执行后端会更新 Run 配置版本，请在切换前处理完旧配置下的在途任务。

已有数据的数据库按当前迁移状态补跑缺失的编号脚本。空库入口遇到失败会停止，已成功的脚本可能已经提交。若 006 执行中断并提示索引无效，先查询 `pg_index.indisvalid`。只有确认 `public.book_chunks_text_trgm_idx` 无效后，才在独立的自动提交会话中移除该无效索引并重跑入口。

使用过 000–007 的环境需应用 [008 Agent Run 迁移](migrations/008_agent_runs.sql)。阅读 Run 通过 PostgreSQL 调度，启用 `RETRIEVAL_QA_ENABLED` 后默认由 API 进程领取。图书导入 Worker 处理 Redis 中的图书任务。 [Run 接口与恢复行为](docs/project_management/03_技术设计/interfaces/README.md#run-api)

### 阅读问答网页搜索

网页兜底默认关闭。要启用，先开启检索问答与阅读 Agent，再在 API 和独立 Run Worker 的环境中设置 `READING_WEB_SEARCH_ENABLED=true` 和 `TAVILY_API_KEY`。首版使用 Tavily 基础搜索，默认最多保留 3 条摘要，搜索超时为 4 秒。可通过 `READING_WEB_SEARCH_MAX_RESULTS` 和 `READING_WEB_SEARCH_TIMEOUT_SECONDS` 调整。 [Tavily 搜索接口](https://docs.tavily.com/documentation/api-reference/endpoint/search)

当书内检索和补查无命中，或书内模型明确判断证据不足时，Run 才尝试从本轮问题提取公开关键词，每轮最多发出一次搜索请求。书内定位题、检索故障和预算不足沿用原流程。Tavily 搜索请求只包含提取出的关键词和搜索参数。网页引用随轮次保存，在阅读页可打开来源。 [阅读轮次契约](docs/project_management/03_技术设计/interfaces/README.md#阅读轮次契约)

已提交的搜索结果会在 Worker 接管时复用。如果请求意图已保存但缺少结果，系统按网页暂不可用处理。调整开关或搜索参数会更新 Run 配置版本，先处理完旧配置下的在途 Run，再同步更新 API 和 Worker。将 `READING_WEB_SEARCH_ENABLED` 设为 `false` 可恢复书内问答流程。

## 3. 初始化向量集合并启动

在 `backend` 初始化 Milvus，然后在两个终端分别启动 API 和 Worker。

```powershell
& ./.venv/Scripts/python.exe -m app.infra.vector.init_collection
& ./.venv/Scripts/python.exe -m app.main
```

```powershell
& ./.venv/Scripts/python.exe -m app.worker
```

API 启动后，`Invoke-RestMethod http://127.0.0.1:8000/health` 应返回 `status=ok`。Worker 日志出现 `stream_consumer_ready` 后会等待导入任务。前端或调试客户端访问业务 API 时使用开发用 `X-User-Id`。

启动检查覆盖数据库、checkpoint、队列消费组和 Milvus 集合。验证对象存储可写时可准备一个 TXT 文件并直传到 `POST /api/v1/books`，带上 `X-User-Id`，确认返回 `201` 及 `uploaded` 状态。后续端到端测试可再调用导入接口验证索引和问答。 [端到端验收清单](docs/project_management/02_任务管理/completed/08-端到端验收.md)

### 独立 Run Worker

在 API 和 Run Worker 共用的配置中设置 `RETRIEVAL_QA_ENABLED=true` 与 `RUN_WORKER_MODE=external`。两者使用同一 PostgreSQL、阅读 checkpoint、对象存储和一致的模型、检索与运行时配置。从 `backend` 在另一个终端启动 Run Worker。

```powershell
& ./.venv/Scripts/python.exe -m app.bootstrap.run_worker
```

看到 `reading_run_worker_started` 后，提交一个 Run 并查询状态即可验证独立领取。API 重启期间，独立 Worker 可继续处理 PostgreSQL 中的 Run。收到 Ctrl+C 或 SIGTERM 后，Worker 停止继续轮询，等待当前尝试完成，默认等待最多 `RUN_WORKER_SHUTDOWN_GRACE_SECONDS=10` 秒。超出宽限期时中断该尝试，由有效 Worker 在租约到期后接管。切回内嵌模式时停止独立 Run Worker，将 API 的 `RUN_WORKER_MODE` 设为 `embedded` 并重启 API。

独立模式的默认租约为 15 秒，每 5 秒续租。最多领取 3 次，包含首次执行。接管前等待时间为 `RUN_WORKER_RECOVERY_DELAY_SECONDS × 当前 attempt`，默认第一次接管额外等待 1 秒。续租与接管以数据库时间为准。所有独立 Run Worker 应使用一致的租约、心跳和重试配置。

### Redis Streams 调度

默认 `RUN_QUEUE_BACKEND=postgres`。启用 Redis 调度前，先对已运行 008 的环境应用 [009 Outbox 迁移](migrations/009_agent_run_outbox.sql)。API 与独立 Run Worker 统一设置 `RUN_WORKER_MODE=external` 和 `RUN_QUEUE_BACKEND=redis`，并使用相同的 `RUN_QUEUE_STREAM` 和 `RUN_QUEUE_GROUP`。Run Stream 要与图书导入 Stream 不同。`RUN_QUEUE_REDIS_URL` 可指定独立 Redis 地址，默认复用 `QUEUE_REDIS_URL` 的连接地址。

Redis 模式下，API 在同一事务保存 Run、首条事件和 Outbox。Run Worker 进程同时运行 Dispatcher、消费者和恢复扫描。已有 `queued` 任务会补投，已有 `running` 任务按原租约到期后接管。Redis 发布失败时，Outbox 保留待投记录并退避重试。在 `run_dispatch_published` 中用 `run_id`、`dispatch_id` 和 `message_id` 关联投递日志。

回退时先停止使用 Redis 调度的独立 Run Worker，再将 API 和 Worker 的 `RUN_QUEUE_BACKEND` 改回 `postgres` 并重启。PostgreSQL 轮询会继续发现现有排队项和过期租约。之后再次启用 Redis 时，恢复扫描会修复仍可领取的任务。保留 009 及已有 Outbox 记录。

### 通过反向代理验证 Run 事件流

在目标测试环境原有的 API 上游和认证配置下，对 `GET /api/v1/runs/{run_id}/events/stream` 使用流式代理。Nginx 的 SSE 路由可使用以下设置，并让所有代理层的上游空闲读取超时长于 API 的 15 秒保活间隔。 [Nginx 代理缓冲](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_buffering) · [Nginx 上游读取超时](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_read_timeout)

```nginx
proxy_http_version 1.1;
proxy_set_header Connection "";
proxy_buffering off;
proxy_cache off;
proxy_read_timeout 60s;
```

验收时从代理入口订阅一个仍有待执行步骤的 Run，确认收到终态前能先看到进度。让流空闲超过一轮保活周期，核对客户端可以收到注释行。记录最后一条事件的 `id` 后断开，在 Run 推进后使用 `Last-Event-ID` 重连。将重连事件与 `GET /api/v1/runs/{run_id}/events?after=<id>` 的结果逐条比对。收齐终态后再次连接应返回 204。没有前端页面时可用 `curl.exe --no-buffer` 或其他流式 HTTP 客户端完成这一轮验收。 [事件流请求与响应](docs/project_management/03_技术设计/interfaces/README.md#run-事件流)

## 日志、错误响应与导入恢复

### 阅读问答 Langfuse tracing

在隔离的 Langfuse 项目生成密钥，在 API 和独立 Run Worker 的环境中设置 `LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY` 和 `LANGFUSE_BASE_URL`，再开启 `LANGFUSE_TRACING_ENABLED=true`。本地可将这些值填入 `backend/.env`。`LANGFUSE_TRACING_ENVIRONMENT` 默认是 `development`。自托管使用 Langfuse 4.59.0 或更新版本。 [Python SDK 版本要求](https://langfuse.com/docs/observability/sdk/upgrade-path/python-v4-to-v5)

重启服务后提交一条测试问答，在 Langfuse 的 Traces 中查找 `reading.run`。后台问答可用 `run_id` 与 API 返回值或应用日志对照。同一阅读会话用 Sessions 聚合。每次后台执行尝试产生独立 trace，并标记 `attempt`。展开 trace 可查看检索、实际模型调用、引用校验和阅读 checkpoint 保存。

遥测默认关闭。启用后只上报运行标识、模型、耗时、计数、阶段结果及标准错误码。正常停止进程会发送待导出的观测数据。回退时设为 `LANGFUSE_TRACING_ENABLED=false`，随后重启 API 和独立 Run Worker。

### 应用日志

API 和 Worker 默认向标准输出写可读日志。部署时可以设置 `LOGGING_FORMAT=json` 启用一行一条事件，日志级别通过 `LOGGING_LEVEL` 控制。部署平台负责标准输出采集、留存和访问权限。采集有问题时可改回 `LOGGING_FORMAT=console` 并重启进程。API 自己记录访问事件，推荐按以上命令启动，以同时采用共享日志配置和关闭 Uvicorn 的重复访问日志。

HTTP 错误响应中的 `request_id` 与 `X-Request-Id` 一致。通过它查找 `http_request_completed`、`http_request_failed` 和同一请求触发的 Redis 导入记录。通过 `service_role=worker` 与 `job_id` 追踪导入。临时故障会保留待确认消息，超过 `WORKER_MAX_ATTEMPTS` 后以 `INGEST_RETRIES_EXHAUSTED` 结束任务。上限使用 Redis 投递次数，锁冲突导致的重新领取也可增加该计数。任务日志中的 `worker_message_acked` 表示消息确认完成，书籍和任务的最终状态以数据库为准。

上线前在目标环境确认采集端能逐行解析 JSON，并核对三个可控故障。API 500 应可通过请求 ID 查到应用异常。模型上游 429 应记录 `reading_chat_call` 与 `LLM_RATE_LIMITED`。导入重试耗尽应可根据 `worker_ingest_failed` 与 `INGEST_RETRIES_EXHAUSTED` 查到阶段和任务。告警聚合使用服务、事件、阶段和错误码，请求与任务标识用于定位个例。 [实施与验收方案](docs/project_management/02_任务管理/todo/日志与异常治理实施方案.md)

## 验证记录

2026-12-04 从任务 0 的干净基线验证本流程。临时 PostgreSQL 16 的普通库所有者成功应用并重跑 000–007，建成六张业务表及有效的 GIN 索引。API 启动时初始化 checkpoint 表，健康检查返回 200。Worker 创建 Redis 消费组并确认一条合成消息。Milvus 集合初始化成功，TXT 直传返回 `201` 和 `uploaded`，MinIO 中可查到上传对象。启动验收使用隔离资源和本地占位 Embedding 配置。
