# TASK-022 图书导入 Worker 职责拆分

**状态**　代码与本地回归已完成，待真实依赖验收（2026-12-14）

## 目标与范围

采用方案三。保留 `python -m app.worker` 和 Redis 消费循环，将单条图书导入任务的处理逻辑移入 `books`。保持消息格式、数据库结构、重试上限和 ACK 时机不变。阅读 Run 与笔记 Worker 不在本次改动范围内。

## 执行清单

- [x] 核对现有进程入口、装配代码、消费循环和导入恢复测试。
- [x] 在 [图书处理器](../../../../app/modules/books/worker.py) 中接管并发锁、最新任务校验和重复投递判断。独立锁事务需跨越各阶段的进度提交。
- [x] 编排 [切片和索引](../../../../app/modules/books/indexing.py)，保留阶段日志、永久错误分类、临时错误重投和重试耗尽后的失败落库。
- [x] 精简 [启动装配](../../../../app/bootstrap/worker.py)，负责配置检查、资源生命周期、处理器注入与循环启动。
- [x] 在 [消费循环](../../../../app/worker/loop.py) 中用通用的 `MessageDeferred` 表示暂缓确认，保留超时认领、退避和 ACK 规则。
- [x] 补充处理器及消费循环测试，核对锁冲突、任务重放、阶段衔接和失败处理。
- [x] 同步模块说明与架构文档，执行回归测试并记录结果。
- [ ] 使用隔离的 PostgreSQL、Redis 和 Milvus 复验写入中断与 ACK 失败后的恢复。

## 验收标准

| 场景 | 预期行为 |
| --- | --- |
| 同一本书正在导入 | 暂缓处理，不 ACK，不写入失败终态 |
| 任务缺失、过期、已完成或类型不支持 | 跳过并允许 ACK，不重复写入 |
| 切片成功且需要索引 | 按顺序执行切片和索引，处理成功后 ACK |
| 临时故障且尚可重试 | 保留 pending，等待重新认领 |
| 永久故障或重试耗尽 | 回滚当前事务，提交失败终态后才允许 ACK。写入终态失败时保留 pending |

## 验证记录

2026-12-14 在 `backend` 下使用本机 Miniconda Python 运行。项目的 `.venv` 尚未安装 pytest。

| 验证项 | 结果 |
| --- | --- |
| 改动前的 Worker 与架构测试 | 14 项通过，1 项跳过 |
| 增加 [图书任务处理器测试](../../../../tests/app/modules/books/test_worker.py) 后的专项回归 | 28 项通过，1 项跳过。新增 14 项均通过 |
| 后端全量回归 `python -B -m pytest -q -rs -p no:cacheprovider --tb=short` | 446 项通过，66 项跳过，0 项失败。Starlette 测试客户端触发 1 条 AnyIO 弃用警告 |
| 模拟外部依赖运行 `app.worker` 入口 | 处理器注入、一次空队列轮询、数据库与客户端关闭均通过 |
| Ruff 静态检查 | 本次涉及的 Python 文件均通过 |

### 待验收

本轮未提供隔离测试环境。配置 `TEST_KEYWORD_POSTGRES_URL` 和 `TEST_INGEST_REDIS_URL`，确认 Milvus 指向测试实例并设置 `RUN_MILVUS_INTEGRATION=1` 后，运行以下命令。

```powershell
python -B -m pytest -q -rs -p no:cacheprovider tests/app/worker/test_ingest_recovery_integration.py
```

[导入恢复集成测试](../../../../tests/app/worker/test_ingest_recovery_integration.py) 应验证向量写入中断后重放成功、重试耗尽先提交失败终态、ACK 失败后重投不重复写入终态，以及最终待确认消息清零。
