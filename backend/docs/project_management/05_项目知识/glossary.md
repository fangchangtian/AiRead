# 专业术语

| 术语 | 本项目中的含义 |
| --- | --- |
| Harness | 可独立安装的运行与检索包，提供解析、切分、融合、运行器与中间件 |
| Gateway / Bootstrap | Gateway 处理 HTTP，Bootstrap 校验配置并装配 API 和 Worker 依赖 |
| Embedding | 将查询或片段转换为向量，索引和查询使用兼容的模型与维数 |
| RRF 与重排 | RRF 根据多路候选名次融合，重排模型可对融合后的候选再排序 |
| pg_trgm | PostgreSQL 三元组扩展，项目用 GIN 索引加速适合的文本匹配 |
| ready / 索引版本 | ready 表示书籍索引可供检索，索引版本用于区分重导前后的定位 |
| Checkpoint | LangGraph 会话状态快照，用于恢复已提交轮次和引用 |
| session_id / thread_id / turn_id / run_id | 分别标识阅读会话、执行线程、用户轮次与一次运行尝试 |
| ACK | Redis Streams 消费确认，任务业务结果以数据库为准 |
| ADR | 架构决策记录，汇总已采用的设计、理由和对应资料 |

[数据模型](../03_技术设计/database/数据模型总结.md) · [架构决策](../03_技术设计/adr/README.md)
