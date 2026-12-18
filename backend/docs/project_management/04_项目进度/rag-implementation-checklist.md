# RAG + Worker 功能实现清单

> 基线：2026-11-23 的目录快照。
> 状态：✅ 已完成 / 🟡 有文件但未实现 / ⬜ 未开始。
> 目标链路：上传 → 队列 → worker 解析 → 切分 → CCH → embedding → Milvus + 关键词索引 → 混合检索 → rerank → 改写/意图 → 回答 + 引用。

## 一、现状盘点（先看清已有什么）

| 能力 | 文件 | 状态 | 说明 |
|---|---|---|---|
| 解析统一 IR | `app/rag/parsers/types.py` | ✅ | `Block` / `ParsedDocument` / `ParseInput` / `ParseOptions` |
| 质量门 | `app/rag/parsers/quality.py` | ✅ | 空页比例、乱码比例、无文字 |
| 轻量 PDF | `app/rag/parsers/pdf_light.py` | ✅ | PyMuPDF 抽取、去页眉页脚、页码 |
| 纯文本 / Markdown | `app/rag/parsers/txt.py`、`markdown.py` | ✅ | GBK 兜底、按空行/标题结构化 |
| MinerU | `app/rag/parsers/mineru.py` | ✅ | 提交、轮询、取 Markdown、错误分类 |
| 解析分派 + 兜底 | `app/rag/parsers/registry.py` | ✅ | 轻量优先，质量不过才走 MinerU |
| 错误码 | `app/rag/parsers/errors.py` | ✅ | 可重试 / 永久失败两类 |
| 解析测试 | `tests/rag/test_parsers.py`、`test_mineru.py` | ✅ | 16 + 6 个用例 |
| 队列生产 | `app/infra/queue/redis_stream.py` | ✅ | XADD + maxlen + ping |
| 队列消费 | `app/infra/queue/stream_consumer.py` | ✅ | 建组、读新、ack、关闭 |
| worker 循环 | `app/worker/loop.py` | ✅ | 读 → handler → ack，失败不 ack |
| worker 入口 | `app/worker/__main__.py` | 🟡 | 只打日志的 handler，未接业务 |
| 存储读取 | `app/infra/storage/{s3,memory}.py` + `ports.py` | ✅ | 新增 `get(key)` 给 worker |
| 重排客户端 | `app/infra/rerank/{dashscope,factory}.py` + `app/rag/ports.py` | ✅ | qwen3-rerank，兼容两种接口形态，16 个单测 |
| 任务上下文 | `app/modules/books/service.py` | ✅ | `JobContext` + `get_job_context()` |
| 状态机回调 | `app/modules/books/service.py` | ✅ | `begin_job` / `update_job_progress` / `finish_job` / `fail_job` |
| 配置 | `app/core/config.py` | ✅ | RAG/Queue/Worker + chunk/embedding/vector/retrieval/rerank |
| 切分 | `app/rag/chunking/models.py` | 🟡 | 空文件，其余切分代码都没有 |
| 向量 / 检索 / 对话 / 评测 | `app/rag/{enrich,retrieval,query,eval}` | ⬜ | 目录都还没建 |

**当前一句话**：解析链路已经可用，消费闭环能跑，但 worker 拿到任务只打日志；切分、索引、检索、问答全是空白。

## 二、阶段 0：基建收敛（0.5–1 天）— ✅ 已完成 2026-11-23

| 状态 | 文件 | 功能 | 验收 |
|---|---|---|---|
| ✅ | `requirements.txt` | 固定运行时与开发依赖（与验证过的环境版本一致） | 新环境 `pip install -r requirements.txt` 后 `pytest` 全绿 |
| ✅ | `.env`、`.env.example` | 修正 `MILVUSE_*` → `MILVUS_URI`；新增 `EMBEDDING_*`、`CHUNK_*`、`RETRIEVAL_*`、`RERANK_*`、`WORKER_MAX_ATTEMPTS`、`WORKER_CLAIM_IDLE_MS`；示例文件用占位符 | `python -c "from app.core.config import settings"` 无报错；`import app.main` 正常；示例文件不含真实密钥 |
| ✅ | `app/core/config.py` | 新增 `ChunkSettings`、`EmbeddingSettings`、`VectorSettings`、`RetrievalSettings`、`RerankSettings`；`LLMSettings` 补 `base_url`；`WorkerSettings` 补并发/重试/收尸参数 | `ruff check` 通过；`CHUNK_*` 尺寸顺序有 `model_validator` 校验，配错启动即失败；全量测试 94 个通过 |
| ✅ | 决策 | 迁移方式：继续 `migrations/*.sql`（可重复执行），暂不引入 Alembic | 已写入本清单；M1 的 `002_book_chunks.sql` 按同一风格新增 |

## 三、阶段 1：切分与落库（2–3 天）

| 状态 | 文件 | 功能 | 验收 |
|---|---|---|---|
| 🟡 | `app/rag/chunking/models.py` | `Chunk`：text、ord、章节路径、起始/结束页、字符偏移、token 数 | 字段能被 JSON 序列化；相等性可比较 |
| ⬜ | `app/rag/chunking/structure.py` | `ParsedDocument` → 章节树 → 句子单元（中文标点、引号不拆、“他说”绑定） | 单测：章节识别、引号、空行、超长段 |
| ⬜ | `app/rag/chunking/semantic.py` | 相邻句向量相似度断点：3 句平滑、分位数阈值、最小间距 | 注入假 embedder 可测；同一输入结果稳定 |
| ⬜ | `app/rag/chunking/chunker.py` | 编排：章硬边界 → 语义断点 → 尺寸兜底（300–800，目标 500）→ 整句 overlap → 元数据 | 单测：不跨章、尺寸在范围内、两次切分哈希一致 |
| ⬜ | `app/rag/ports.py` | 先放 `Embedder` 协议（`embed(texts) -> list[list[float]]`） | 无第三方 import；供 semantic/chunker 注入 |
| ⬜ | `app/modules/books/models.py` | `BookChunk`：id、book_id、ord、text、heading_path、page_start/end、char_start/end、token_count | 建表成功；`(book_id, ord)` 唯一 |
| ⬜ | `app/modules/books/repository.py` | `BookChunkRepository`：replace、list_by_book、delete_by_book | 单测：重复 replace 不产生重复行 |
| ⬜ | `app/modules/books/service.py` | `replace_chunks(book_id, chunks)`、`delete_chunks(book_id)`（自带事务） | 全量模式先删后插；失败整体回滚 |
| ⬜ | `migrations/002_book_chunks.sql` | 建表 + 索引，可重复执行 | 在临时 schema 跑两遍不报错 |
| ⬜ | `tests/rag/chunking/` | 结构、语义、尺寸、overlap、可复现 | `pytest tests/rag/chunking -q` 全绿 |
| ⬜ | `app/worker/pipeline.py` | 第一段：`begin_job` → 读文件 → 解析 → 切分 → 落库 → 进度 0–55 | 假 service + 假存储可测 |
| ⬜ | `app/worker/bootstrap.py` | 不依赖 FastAPI 的装配：session、storage、service、embedder、索引客户端 | worker 里 `import fastapi` 为零 |
| ⬜ | `app/worker/handlers.py` | 按 `job_type` 分发；未知类型记日志并 ack | 单测：三种类型路由正确 |
| ⬜ | `tests/worker/test_pipeline.py` | 解析失败、切分为空、落库异常 | 失败必调 `fail_job`，不 ack |

**Gate 1**：一本 txt 小书（3 万字）从上传跑到 `parsing` 后停在切分完成：DB 里 chunks 40–80 条、最大块 ≤ 800 字、无跨章、进度 55。

## 四、阶段 2：索引（3–5 天）

| 状态 | 文件 | 功能 | 验收 |
|---|---|---|---|
| ⬜ | `app/infra/embedding/aliyun.py` | DashScope text-embedding 批量调用、429/5xx 重试、维度可配 | 假 httpx 单测；真实 key 跑 1 条冒烟 |
| ⬜ | `app/infra/embedding/__init__.py` | 工厂：按配置建 embedder | 未配置 key 时明确报错 |
| ⬜ | `app/rag/enrich/summary.py` | 章节主旨（DeepSeek，每节一次），失败降级为空 | 单测：LLM 超时不影响入库 |
| ⬜ | `app/rag/enrich/context_header.py` | CCH：书名/章/节/主旨拼成 header；`embed_text = header + "\n" + chunk` | 单测：header 稳定、可缓存 |
| ⬜ | `app/infra/vector/milvus.py` | collection 建表、HNSW/IVF 索引、COSINE、批量 upsert、按书删除、带过滤检索 | 本地 Milvus 集成测试（不可用则 skip） |
| ⬜ | `app/infra/keyword/pg_trgm.py` | `pg_trgm` 模糊/子串检索，GIN 索引 | 精确短语能命中对应块 |
| ⬜ | `migrations/003_chunks_trgm.sql` | `pg_trgm` 扩展 + GIN 索引 | 可重复执行 |
| ⬜ | `app/worker/pipeline.py` | 第二段：embedding（分批）→ Milvus upsert → 进度 55–99 | 重跑同一任务不产生重复向量 |
| ⬜ | `app/rag/ports.py` | `VectorIndex`、`KeywordIndex` 协议 | worker 只依赖协议 |
| ⬜ | `tests/infra/test_embedding.py`、`test_vector.py` | 假客户端覆盖批量、重试、删除 | 全绿 |

**Gate 2**：一本书全量跑完 `ready`；Milvus 能按 book_id 过滤检索；关键词能查到原句。

## 五、阶段 3：检索编排（2–3 天）

| 状态 | 文件 | 功能 | 验收 |
|---|---|---|---|
| ⬜ | `app/rag/retrieval/hybrid.py` | 向量 + 关键词双路，RRF（k=60）融合、按 chunk_id 去重 | 单测：两路各 10 条，融合顺序符合预期 |
| ✅ | `app/infra/rerank/dashscope.py` + `factory.py` | qwen3-rerank：原生/OpenAI 兼容两种接口自动识别，429/5xx 退避重试，失败抛 `RerankError` 供上层降级 | 16 个单测；`RERANK_PROVIDER=dashscope` 时工厂产出客户端 |
| ⬜ | `app/rag/retrieval/rerank.py` | 召回 20–30 → 重排取 4–6；超时降级为 RRF 顺序 | 单测：超时回退 |
| ⬜ | `app/rag/retrieval/expand.py` | 按 ord 取前后邻块，受 token 预算限制 | 单测：不越章、不重复 |
| ⬜ | `app/rag/retrieval/pipeline.py` | 总编排：检索 → 融合 → 重排 → 扩展 → 返回候选 + 引用 | 返回结构含 chunk_id/book_id/页码 |
| ⬜ | `app/rag/retrieval/filters.py` | 按 book_id、章、来源（原文/讲义）过滤 | 过滤表达式单测 |
| ⬜ | 调试入口 | `migrations/search_demo.py` 或临时 CLI | 输一条 query 打印 top-k 和页码 |

**Gate 3**：完成 40 题评测集的第一版基线（Recall@10），记录在 `docs/eval-baseline.md`。

## 六、阶段 4：对话层（2–3 天）

| 状态 | 文件 | 功能 | 验收 |
|---|---|---|---|
| ⬜ | `app/rag/query/rewrite.py` | 最近 2–3 轮 + 当前问题 → 独立问题；只输出查询 | 单测：指代、省略、跨章追问 |
| ⬜ | `app/rag/query/intent.py` | 4 类意图（查原句/解释/综述/闲聊）+ 是否检索 + k | 规则 + few-shot；离线标注集准确率 ≥ 85% |
| ⬜ | `app/modules/ask/service.py` | 编排：改写 → 意图 → 检索 → 组装上下文 → LLM 回答 | 回答必须带引用块 |
| ⬜ | `app/modules/ask/router.py` | `POST /books/{book_id}/ask`，流式可选 | 200 返回 answer + citations |
| ⬜ | `app/modules/ask/schemas.py` | 请求/响应模型（含 citations） | OpenAPI 可见 |
| ⬜ | `app/main.py` | 挂载 ask 路由 | `/docs` 出现新接口 |
| ⬜ | `tests/modules/ask/` | 假检索 + 假 LLM 的端到端 | 引用与检索结果一致 |

## 七、阶段 5：富化（3–5 天）

| 状态 | 文件 | 功能 | 验收 |
|---|---|---|---|
| ⬜ | `app/rag/enrich/qa.py` | 抽“讲者自问自答 + 训诂问答”，每段 2–4 条；只嵌问题 | 单测：问题回链 chunk_id |
| ⬜ | `app/infra/vector/milvus_qa.py` | 独立 collection 存问题向量 + 来源标记 | 可按 book_id 过滤 |
| ⬜ | `app/worker/pipeline.py` | 索引后生成 QA（开关控制），进度 90–95 | 关闭开关不生成 |
| ⬜ | `app/rag/retrieval/pipeline.py` | QA 作为第三路召回，命中回原块 | 评测中训诂类问题召回提升 |

## 八、阶段 6：评测（1–2 天，可与阶段 3 并行）

| 状态 | 文件 | 功能 | 验收 |
|---|---|---|---|
| ⬜ | `tests/fixtures/golden_questions.json` | 40 题：原句 15、术语 10、多轮 10、综述 5 | 每题有 book_id 与期望页码/块 |
| ⬜ | `app/rag/eval/metrics.py` | Recall@k、MRR、引用准确率 | 单测覆盖边界（空结果、重复） |
| ⬜ | `app/rag/eval/run.py` | `python -m app.rag.eval.run --k 10` | 输出 CSV + 汇总 |

## 九、阶段 7：worker 可靠性（2–3 天）

| 状态 | 文件 | 功能 | 验收 |
|---|---|---|---|
| ⬜ | `app/infra/queue/stream_consumer.py` | `claim_stale`（XAUTOCLAIM）、`pending_summary`（XPENDING） | 假客户端的参数断言 |
| ⬜ | `app/worker/loop.py` | 重试计数（delivery count）→ 超 `MAX_ATTEMPTS` 调 `fail_job` 再 ack；毒消息隔离 | 单测：第 3 次失败后 ack 且标 failed |
| ⬜ | `app/worker/loop.py` | 启动时回收 idle 超阈值的 pending | 单测：收尸消息回到 handler |
| ⬜ | `app/worker/__main__.py` | SIGINT/SIGTERM（Windows 用 `signal.signal`）、等在途任务收尾 | Ctrl+C 后日志有序退出 |
| ⬜ | `app/worker/bootstrap.py` | 启动 fail-fast：DB、Redis、Milvus、embedding 各 ping 一次 | 任一不可用立即非 0 退出 |
| ⬜ | `app/worker/handlers.py` | `purge` 类型：删向量、删 chunks、删原文（需 service 补 `purge_book`） | 单测：调用顺序正确 |
| ⬜ | `tests/worker/` | 重试、收尸、并发、退出 | 全绿 |

## 十、阶段 8：交付（1 天）

| 状态 | 文件 | 功能 | 验收 |
|---|---|---|---|
| ⬜ | `README.md` | 本地启动：PostgreSQL、MinIO、Redis、Milvus、embedding key | 新人照做能跑通 |
| ⬜ | 部署说明 | API 与 worker 分开起；worker 多进程不同 consumer 名 | `XINFO GROUPS` 看到多个 consumer |
| ⬜ | 监控 | 队列 lag/pending、任务耗时、失败率日志 | 至少能在日志里查到一个任务的完整时间线 |

## 十一、里程碑与依赖

```
M0 基建（依赖 + 配置）
 └─ M1 切分 + chunks 落库        Gate：txt 书切分正确
     ├─ M2 embedding + Milvus + 关键词   Gate：全书 ready、可检索
     │   └─ M3 检索编排          Gate：40 题基线
     │       ├─ M4 对话层       Gate：问答带引用
     │       └─ M6 评测（贯穿）
     └─ M5 富化（QA 对，可后置）
M7 可靠性（可与 M2 之后并行）
```

## 十二、待拍板的决策

1. **chunk 落库**：建议落（resume 才有意义）；不落就只能支持 `full`。
2. **语义切分是否默认开启**：建议默认开，但允许 `CHUNK_SEMANTIC_ENABLED=false` 退回纯结构切分。
3. **Milvus 部署**：本地 Docker 还是云托管；这决定 `.env` 和集成测试策略。
4. **embedding 供应商**：阿里云 text-embedding 的模型名与维度一次定死，换模型需全量重建。
5. **QA 对是否本期做**：建议 M3 基线出来后再做，避免在检索还没成形时堆索引。
6. **purge 是否本期做**：前端还没有删除入口，可先留 handler 空实现 + TODO。

## 十三、查看 PDF 解析文本

先执行 `backend/migrations/005_book_parsed_texts.sql`，再部署 API 和 Worker。PDF
通过解析质量检查后，Worker 会在切片前把同一份 UTF-8 文本写入
`public.book_parsed_texts` 和 `output/pdf/<job_id>.txt`。数据库保留每本书最近一次
成功保存的正文，文件按任务 ID 保留。可通过 `WORKER_PARSED_TEXT_DIR`
修改 Worker 的文件目录，相对路径以项目根目录为基准。

在 Swagger 的 `/docs` 中调用 `GET /api/v1/books/{book_id}/parsed-text`。
接口通过现有身份依赖校验书籍归属，返回 `text/plain; charset=utf-8`。
本地开发使用 `X-User-Id` 请求头。尚无解析文本时返回
`404 PARSED_TEXT_NOT_FOUND`。旧任务如果只保存了切片，需要重新处理原 PDF
才能生成完整正文。
