# TASK-016：实现阅读会话 Memory

## 1. 任务基本信息

- 任务编号：TASK-016
- 所属模块：Memory
- 所属阶段：阶段四
- 优先级：High
- 前置依赖：[TASK-014](../completed/TASK-014-阶段四上下文压缩.md) 的 `ExtractiveSummary` 和覆盖契约，[TASK-011](../completed/TASK-011-阶段四上下文收集.md) 的阅读候选来源，[TASK-012](../completed/TASK-012-阶段四上下文选择.md) 的摘要优先级与去重，现有 `ReadingCheckpoints` 和 PostgreSQL 迁移机制。[阶段四设计 §3.6](../../03_技术设计/architecture/阶段四上下文工程设计.md#36-memory)

## 2. 任务目标

在同一阅读会话内跨轮复用可追溯、可重建的滚动摘要。摘要由已提交历史派生并绑定会话、书籍和索引版本，作为低优先级参考内容参与选择。保持阅读历史、`turn_id` 幂等、运行恢复与原文引用各自的存储边界。

## 3. 任务执行方案

在 App 新增阅读摘要仓储，以 PostgreSQL 存放每会话一条可重建记录，并沿用阅读会话的外键与删除行为。`ReadingCheckpoints` 的 `CompletedTurn` 仍保存原始轮次及引用快照，通用 Run checkpoint 继续保存执行状态。首次接入在下一轮读取已提交历史时检查并按需有界刷新；派生数据不可用时以近期历史继续。[阅读状态](../../../../app/modules/reading/state.py) · [阅读会话设计](../../03_技术设计/modules/阅读会话与问答.md) · [数据库迁移约定](../../03_技术设计/database/迁移与一致性.md)

## 4. 执行清单

### 4.1 表结构与仓储

- [x] 确定唯一键和检索范围。摘要绑定 `session_id`、`book_id`、`index_version`，访问从已授权阅读会话派生；校验书籍与会话绑定，沿用会话删除语义。
- [x] 定义记录字段。包含 `covered_turn_count`、`covered_through_turn_id`、按稳定序列化计算的来源前缀摘要值、`schema_version`、策略版本、结构化摘要和更新时间。每项摘要须保留来源轮次 ID。
- [x] 按实际最高迁移编号创建下一份脚本并更新空库初始化入口。验证既有库升级、重复应用和空库初始化，并检查同会话唯一性、会话删除及升级前历史兼容。
- [x] 实现受作用域约束的读取和条件更新。来源前缀及版本完全匹配时复用；条件写入阻止并发或迟到刷新覆盖较新的有效摘要。为同长度但不同前缀、索引换版和策略升级定义替换条件。

### 4.2 刷新、选择与降级

- [x] 在阅读会话授权、读取已提交轮次之后计算摘要覆盖前缀。最近需要原样保留的完整问答排除在新摘要之外，历史变化后按实际前缀重新校验。
- [x] 在会话锁与期限约束下实现惰性刷新。复核来源和当前索引版本后写入。只纳入覆盖范围内已提交的轮次，排除失败、取消和未提交的草稿。对相同前缀重试保持幂等。
- [x] 将有效摘要作为低优先级候选交给选择器。按覆盖边界处理摘要与历史重叠；摘要中的旧证据号没有当前引用资格，引用继续从当轮实际可见原文表获得。
- [x] 在摘要缺失、前缀不匹配、索引换版、策略不兼容或摘要存储不可用时，按预算使用近期原始轮次。阅读主历史读失败保留现有错误，摘要故障单独计数。
- [x] 给同步 API 与异步阅读 Run 使用同一 Memory 配置开关。记录命中、失效原因、覆盖轮次和刷新耗时。避免将摘要、历史原文和调用内容写入日志或 SSE。

### 4.3 持久化与回归测试

- [x] 在隔离 PostgreSQL 验证同会话跨 Run 复用和应用重启后读取；对照不同用户、不同会话、不同书与换版后的请求，断言摘要不会越界注入。
- [x] 模拟旧刷新迟到、重复投递、提交失败、用户取消、摘要库暂不可用和重导书籍。核对摘要覆盖前缀，断言已完成的 `turn_id` 重试返回原历史结果。
- [x] 用长历史样本比较启用与关闭 Memory 的请求，检查摘要来源、可定位引用、输入用量和读取延迟；演练关闭开关后原始历史、引用与既有 Run 行为。

## 5. 验收标准

- 同一授权会话可以跨轮复用摘要，来源可回溯到已提交轮次。不同用户、会话或书籍的数据不会出现在本轮请求中。
- 并发及重复刷新保持一条有效摘要，较旧写入不能覆盖较新状态。版本、来源前缀或索引变化后旧摘要失效，已保存历史及引用快照可继续读取。
- 摘要错误可降级到近期历史。空库、旧库升级、重启后复用、取消、重复轮次和关闭 Memory 的回归通过。

## 6. 实际修改文件

- [阅读 Memory 模块](../../../../app/modules/reading/memory/) 负责计算覆盖、校验前缀、按需刷新及 PostgreSQL 条件更新。最近三轮排除在覆盖之外。有效覆盖落后少于四个可摘要轮次时复用，达到四轮时刷新。
- [上下文策略](../../../../app/modules/reading/context/strategy.py) 在生成阶段选取摘要并按覆盖边界去重。[阅读装配](../../../../app/bootstrap/reading.py) 为同步 API 与异步 Run 使用同一默认关闭的开关。
- [010 迁移](../../../../migrations/010_reading_memory.sql)、[空库入口](../../../../migrations/init_empty_database.sql)和 [启用说明](../../../../README.md)。
- [Memory 单测](../../../../tests/app/modules/reading/memory/test_service.py)、[阅读持久化](../../../../tests/app/modules/reading/test_reading.py)、[长历史输入](../../../../tests/app/modules/reading/test_reading_qa.py)和 [HTTP／Worker 回归](../../../../tests/app/modules/runs/test_runs.py)。

## 7. 测试结果

- 2026-12-09 使用隔离 PostgreSQL 18 与本地模拟模型执行定向回归，109 项通过，1 项 Redis 集成因缺少隔离 Redis 端点跳过。空库初始化、已有会话数据库重复应用 010、重启复用、作用域隔离、索引换版、并发写入、取消、失败和重复轮次均已验证。临时停止访问摘要表后仍能提交带可定位引用的回答。
- 长历史样本中，持久化摘要和原有按需摘要模式的生成输入估算均为 1,941 token，对应展开比较为 34,006 token。样本的摘要数据库命中约 1.9–2.6 ms，刷新约 12.2–18.2 ms，关闭开关跳过摘要读取。耗时来自本机单次测试。
- 从 `backend` 运行以下命令。将 `TEST_READING_POSTGRES_URL` 和 `TEST_RUN_POSTGRES_URL` 指向隔离可写数据库。Windows 下为 psycopg 使用 Selector 事件循环。

```powershell
python -B -c "import asyncio, sys, pytest; sys.platform == 'win32' and asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy()); sys.exit(pytest.main(['-p', 'no:cacheprovider', '-q', 'tests/app/modules/reading/test_reading.py', 'tests/app/modules/reading/test_reading_qa.py', 'tests/app/modules/reading/test_reading_budget.py', 'tests/app/modules/runs/test_runs.py', 'tests/app/modules/reading/memory', 'tests/harness/context', 'tests/architecture']))"
```

## 8. 遗留问题

- 开关默认关闭。本次变更限于代码与隔离环境验收，模型使用测试替身。

## 9. 任务完成总结

已交付会话级 PostgreSQL 滚动摘要、来源与版本校验、并发刷新保护、故障降级及同步与异步共用配置。摘要仅由已提交历史派生，原文引用继续取自当轮可见证据。
