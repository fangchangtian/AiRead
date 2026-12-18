# 常见问题与解决方案

| 现象 | 排查路径 |
| --- | --- |
| 空库迁移在 006 中断 | 检查 pg_trgm 权限、自动提交和 pg_index.indisvalid。确认具体索引无效后按启动说明恢复。[数据库启动说明](../../../README.md) |
| Worker 没有消费或导入卡住 | 核对 API 和 Worker 的队列配置、消费组及对象存储。用 job_id 关联处理尝试、重投和 ACK，再检查数据库业务状态。[后端运行说明](../../../README.md) |
| 问答返回 READING_QA_DISABLED | 核对 RETRIEVAL_QA_ENABLED 和模型凭据配置，确认书籍已 ready 且归属匹配。[接口样例](../02_任务管理/completed/baseline/reading-contract.json) |
| Windows 上真实 PostgreSQL 集成用例失败 | 检查测试库可写及 Selector 事件循环配置。按任务 05 的命令复现并记录实际跳过项。[会话集成说明](../02_任务管理/completed/05-原文引用与阅读会话.md) |
| 重导后引用无法定位 | 核对当前书籍索引版本及引用快照状态。旧引用仍可展示保存的原文。[引用与版本](../03_技术设计/adr/原文引用与阅读会话.md) |
| 请求失败或日志缺少关联 | 用响应中的 request_id 查 HTTP 事件，Worker 按 job_id 查重投与终态。[日志验收方案](../02_任务管理/todo/日志与异常治理实施方案.md) |
