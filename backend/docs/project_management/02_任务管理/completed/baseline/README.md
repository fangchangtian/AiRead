# 任务 0 固定基线

记录日期为 2026-12-04（北京时间）。基线从本地工作区的源码、测试、配置、迁移和评测标注生成。源码基线位于 `codex/task-0-baseline`，父提交为 `feda78c`。该分支的提交号可用 `git rev-parse codex/task-0-baseline` 查询。

## 复现入口

从 `backend` 运行。基线测试使用 Python 3.13.5 和 pytest 9.2.0。依赖版本见 [requirements.txt](../../../../../requirements.txt)，本次本机安装的 PyYAML 为 6.0.2，依赖文件锁定 6.0.3。

```powershell
python -m pip install -r requirements.txt
python -B -m pytest -q -p no:cacheprovider -rs
python -m uvicorn app.main:app
python -m app.worker
python -m app.infra.vector.init_collection
```

API 从 `.env` 读取连接配置。Windows 上，运行真实 PostgreSQL 相关测试时需使用 Selector 事件循环，启动 API 可用 `python -m app.main` 选择该循环。独立 Worker 需要和 API 共用的 S3 兼容对象存储、Redis 队列、Milvus 及 Embedding 配置。

## 接口与兼容样例

- [OpenAPI 快照](openapi.json)含 11 条路径。 [接口与历史会话样例](reading-contract.json)含七个实际路由响应，以及 `reading:{session_id}` 下版本为 1 的合成 checkpoint。
- `RETRIEVAL_QA_ENABLED=false` 时，创建会话和读取历史仍可用，提交问答返回 503 `READING_QA_DISABLED`。打开后，样例验证问答响应、页码引用、400 系列校验错误和书籍重导后 `stale` 引用。
- 多轮改写、无证据和引用校验见 [问答回归](../../../../../tests/app/modules/reading/test_reading_qa.py)。同词跨书、历史恢复及重导隔离使用 [关键词集成测试](../../../../../tests/app/infra/retrieval/test_keyword_retrieval.py)和 [会话集成测试](../../../../../tests/app/modules/reading/test_reading.py)。

## 数据库与测试

- 在临时 PostgreSQL 16.16 上先执行 [旧 books 表样例](legacy-books.sql)，再逐文件应用 [001 至 007](../../../../../migrations)。首份迁移要求 `public.books` 已存在。006 需要自动提交和 `pg_trgm` 权限。演练验证了扩展、有效的 GIN 索引及六张业务表。
- 配置库只读核对发现 001、002、004、005、006、007 对应对象存在，`book_id_seq`（003）未发现。当前书号分配使用 004 建立的 `book_id_counters`。
- 使用临时 PostgreSQL 16.16 和 Milvus 2.5.0 随机命名测试集合执行全量回归，**191 通过，0 失败，0 跳过**，耗时 29.02 秒。Starlette 的测试客户端有一条弃用提示。

## 检索基线

固定 [评测标注](../../../../../evals/retrieval/hybrid_eval_cases.json)的两本书及 20 条查询。两次评测使用相同的书籍索引版本和标注文件 SHA-256。在本机 PostgreSQL 18.3、Milvus 和 DashScope `text-embedding-v3` 上预热后串行重复三次，60 次查询中 54 次含正例标注。重排关闭。从 `backend` 执行 `python -B -m evals.retrieval.evaluate_hybrid --repeat 3` 可复测。 [独立关键词结果](keyword-evaluation.json) · [同场检索对比](hybrid-evaluation.json)

| 召回路径 | Recall@20 | Hit@5 | MRR@5 | P50 | P95 |
| --- | --- | --- | --- | --- | --- |
| 关键词 | 66.7% | 61.1% | 0.546 | 11.7 ms | 26.8 ms |
| 向量 | 97.2% | 83.3% | 0.620 | 782.9 ms | 813.9 ms |
| RRF 混合 | 100% | 100% | 0.812 | 768.7 ms | 998.6 ms |

混合 Recall@20 按融合后的前 20 个候选计算，Hit@5 和 MRR@5 按最终证据计算。混合召回 60 次均无分支降级，语义改写组 Hit@5 为 100%。两条无证据样例在三轮中均返回了向量和混合候选，保留用于后续验收问答层的无证据响应。

同一环境复测时，三轮检索指标应达到表中基线，混合召回降级次数应保持为 0。P95 暂用三轮单轮最大值加 20% 余量并向上取整至 10 ms，关键词为 40 ms，向量为 980 ms，混合为 1,210 ms。混合单轮 P95 实测范围为 992.8–1,005.3 ms。阈值适用于同条件的首轮回归比较。部署级延迟和真实问答验收见重构计划阶段 5。
