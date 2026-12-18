# TASK-023 图书切分目录按方案重构

**状态**　已完成，切片一致性与本地回归验收通过（2026-12-14）

**所属模块**　Harness / RAG / Chunking

## 目标与范围

将现有结构切分与语义处理代码集中到 `structural_semantic/`，让每种切分方案拥有独立目录和流程入口。保留 [chunk_document](../../../../packages/harness/ai_read_harness/rag/chunking/chunker.py) 作为统一入口，[图书导入](../../../../app/modules/books/indexing.py) 和评测代码继续按原路径调用。

本次只调整代码组织。保留 `legacy` 和 `paragraph-v2` 两个配置值及其行为，不改文档解析、索引写入、数据库或历史切片。第二种算法尚未确定，`llm_based/` 仅示意未来的同级目录，本次不创建占位包或开放新配置。

## 目标目录

以 [rag/chunking](../../../../packages/harness/ai_read_harness/rag/chunking) 为根目录。

```text
chunking/
├── __init__.py
├── chunker.py                 # 统一入口，按方案分发
├── models.py                  # Chunk、PageSpan
├── options.py                 # ChunkingOptions
├── structural_semantic/
│   ├── __init__.py
│   ├── pipeline.py            # run() 编排现有两条切分路径
│   ├── structure.py           # 章节识别、句子单元、位置映射
│   ├── paragraphs.py          # 段落候选与合并
│   └── semantic.py            # 语义断点、向量与相似度
└── llm_based/                 # 后续方案示例，本次不创建
    ├── __init__.py
    ├── pipeline.py
    ├── prompts.py
    └── splitter.py
```

## 执行清单

### 1. 记录重构前的行为

- [x] 在 `backend` 下运行下方专项测试，记录 Python 版本、通过数、失败数和跳过原因。
- [x] 复用 [切分测试](../../../../tests/harness/rag/test_chunking.py) 的固定文本和模拟向量服务，记录两种策略在开启语义、关闭语义及缺少 Embedder 时的完整 `Chunk` 列表，作为迁移后的对照。
- [x] 核对 [应用配置](../../../../app/core/settings.py) 与 [切分配置](../../../../packages/harness/ai_read_harness/rag/chunking/options.py) 的策略取值、默认值和参数传递方式。

### 2. 迁移现有实现

- [x] 新建 `structural_semantic/__init__.py` 和 `structural_semantic/pipeline.py`。
- [x] 将 `structure.py`、`paragraphs.py`、`semantic.py` 移入新包，更新内部导入，删除根目录下的重复实现。
- [x] 在 `pipeline.py` 中实现异步 `run(document, settings, *, embedder=None)`，迁入原有主循环和 `_chunk_paragraphs`，保留两条路径各自的切分规则。
- [x] 将依赖 `Unit` 的 `_choose_end`、`_make_chunk`、`_page_spans` 一并迁入 `pipeline.py`，使公共入口无需了解句子单元和页内偏移。
- [x] 精简 `chunker.py`，将两个已有策略转发至同一个 `structural_semantic.pipeline.run`。保持 `chunk_document` 的导入路径、异步签名、关键字参数和返回类型不变。
- [x] 保留根目录的 `models.py`、`options.py` 和现有导入路径。确认 Harness 未引入对 App 的依赖。

### 3. 验证并同步文档

- [x] 补齐下表中缺少的回归用例，逐项对照重构前后的切片结果。
- [x] 复跑专项测试，检查 [切片入库](../../../../tests/app/worker/test_slice_pipeline.py) 和 [引用定位](../../../../tests/evals/test_reading_evaluate.py) 仍能通过原入口工作。
- [x] 搜索旧模块路径，修正残留导入、[图书导入与混合检索](../../../harness讲解/03-图书导入与混合检索.md) 中的源码链接及配置说明中的旧目录。
- [x] 记录实际变更文件、测试结果和遗留问题，验收后更新任务索引并归档。

## 验收标准

| 检查项 | 预期结果 |
| --- | --- |
| 目录与调用方 | 根目录仅保留公共入口、模型、配置和包初始化文件。App 与评测无需导入方案内部模块 |
| 默认策略 | 未指定策略时仍使用 `legacy`，`CHUNK_STRATEGY` 的可选值保持不变 |
| `legacy` | 开启语义且提供 Embedder 时版本为 `semantic-v1`，关闭语义或缺少 Embedder 时为 `structure-v1` |
| `paragraph-v2` | 开启语义且提供 Embedder 时版本为 `paragraph-v2`，关闭语义或缺少 Embedder 时为 `paragraph-structure-v2` |
| 切片一致性 | 相同输入、参数与模拟向量下，切片数量、顺序、正文、标题路径、页码范围、页内跨度、字符起止位置和版本逐项一致 |
| 回归结果 | 跨页、章节边界、长文本、问答相邻、段落合并、原文引用和架构边界测试均无新增失败，跳过项有说明 |

## 验证命令

在 `backend` 目录下，迁移前后分别执行同一组测试。

```powershell
python -B -m pytest -q -rs -p no:cacheprovider tests/harness/rag/test_chunking.py tests/app/worker/test_slice_pipeline.py tests/evals/test_reading_evaluate.py tests/architecture/test_harness_boundary.py
```

迁移后检查旧导入，预期无匹配。

```powershell
rg -n 'rag\.chunking\.(structure|paragraphs|semantic)\b|from ai_read_harness\.rag\.chunking import (structure|paragraphs|semantic)\b' packages/harness app tests evals -g '*.py'
```

## 执行记录

| 项目 | 记录 |
| --- | --- |
| 环境 | Windows，Python 3.13.5，pytest 9.2.0 |
| 重构前专项测试 | 14 项通过，0 项失败，0 项跳过 |
| 重构后专项测试 | 16 项通过，0 项失败，0 项跳过。新增两种策略在缺少 Embedder 和显式关闭语义时的结果对比 |
| 输出对照 | 63 组结果、194 个切片逐字段一致，包含正文、标题路径、位置、页内跨度和策略版本 |
| 后端全量回归 | 448 项通过，0 项失败，66 项跳过。跳过项依赖隔离的 PostgreSQL、Redis、Milvus 或真实模型。Starlette 测试客户端触发 1 条 AnyIO 弃用警告 |
| 静态检查 | 切分包、切分测试和应用配置的 Ruff 检查通过，切分包和切分测试格式检查通过，旧模块导入无匹配 |

### 对照方法

迁移前后均使用原有 7 个切分测试的 9 次调用。每次保留原始结果，再用同一文档与尺寸参数分别运行两个策略，每种策略覆盖开启语义、关闭语义和缺少 Embedder 三种情况。有向量服务的对照组统一使用 `_TopicEmbedder`。将完整结果按测试名与调用顺序序列化为 JSON，前后内容相同，SHA-256 均为 `7a2804f49288fa7a1facab3b31b0a71d6a686111fe38002defbf1c895ac31e96`。

### 修改文件与交接

- `rag/chunking/` 更新 `__init__.py` 和 `chunker.py`，保留 `models.py` 与 `options.py`。新包 [structural_semantic](../../../../packages/harness/ai_read_harness/rag/chunking/structural_semantic) 包含包初始化文件、[流程入口](../../../../packages/harness/ai_read_harness/rag/chunking/structural_semantic/pipeline.py)及迁入的三个算法模块。
- 更新 `app/core/settings.py` 的配置说明与 `tests/harness/rag/test_chunking.py` 的版本、默认策略及回退断言，同步图书导入讲解、Harness 架构图、任务索引、进度和交接记录。
- 现有两个策略共用一套流程，统一入口直接转发。后续确定新算法后，在 `chunking/` 下新增同级方案目录，并在 `chunker.py` 按配置选择流程。本次无需重建索引。

### 补充验证命令

```powershell
python -B -m pytest -q -rs -p no:cacheprovider --tb=short
ruff check --no-cache packages/harness/ai_read_harness/rag/chunking tests/harness/rag/test_chunking.py app/core/settings.py
ruff format --check --no-cache packages/harness/ai_read_harness/rag/chunking tests/harness/rag/test_chunking.py
```
