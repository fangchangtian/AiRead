# 当前系统架构

AI_read2 后端支持书籍上传、异步构建索引，以及按当前书检索证据的多轮问答。API 与 Worker 分进程运行，通过 PostgreSQL、对象存储、Redis Streams 和 Milvus 共享数据与任务。Harness 提供通用解析、切分、召回编排及运行组件，App 负责鉴权、业务状态和外部服务接入。 [分层与运行设计](Harness与App分层及运行机制设计.md) · [依赖边界测试](../../../../tests/architecture/test_harness_boundary.py)

| 入口 | 装配与运行职责 |
| --- | --- |
| `python -m app.main` | FastAPI 装配路由、请求上下文和异常映射。生命周期初始化 PostgreSQL、checkpoint、存储及队列，按问答开关装配 DeepSeek 与混合检索。 [API 入口](../../../../app/main.py) · [装配代码](../../../../app/bootstrap/api.py) |
| `python -m app.worker` | 初始化 PostgreSQL、Redis 消费组、共享对象存储和 Milvus 集合，使用 DashScope Embedding 处理索引任务。 [Worker 入口](../../../../app/worker/__main__.py) · [装配代码](../../../../app/bootstrap/worker.py) |
| `ai_read_harness` | 通用解析与切分、等权 RRF 与重排编排、提示词和运行器。App 传入业务回调及适配器。 [包配置](../../../../packages/harness/pyproject.toml) · [源码](../../../../packages/harness/ai_read_harness) |

## 跨进程数据流

1. **上传与投递**。API 将原始文件写入对象存储，或发放预签名 PUT 链接供客户端上传。发起导入时，先在 PostgreSQL 提交书籍和任务状态，再向 Redis Streams 投递任务。 [书籍与导入](../modules/书籍与导入.md)
2. **解析与索引**。Worker 领取任务，按书互斥处理，从对象存储读取原文。解析后的片段写入 PostgreSQL，向量写入 Milvus。Worker 对账成功后发布 `ready` 状态。 [迁移与一致性](../database/迁移与一致性.md)
3. **单书问答**。API 校验会话与书籍归属，按当前书执行向量与关键词召回。模型根据本轮证据生成回答，引用经服务端核验后，已完成轮次保存至 PostgreSQL checkpoint。 [阅读会话与问答](../modules/阅读会话与问答.md)
4. **阅读 Run 调度**。API 通过 PostgreSQL 受理运行，进程内的执行器领取任务并记录状态、步骤 checkpoint 和事件。 [Run 生命周期与调度架构](Run生命周期与调度架构.md)

## 配置与演进

部署连接和开关从环境读取，检索默认策略和运行配置由仓库 YAML 声明。当前检索使用 `balanced` 配置，向量和关键词各取 20 个候选，按等权 RRF 融合，可选重排，最终取 5 个候选。书籍特征分析、查询意图路由、动态权重和上下文扩展属于后续设计。 [装配与配置](../../../../app/bootstrap/retrieval.py) · [检索参数](../../../../config/retrieval.yaml) · [运行参数](../../../../config/runtime.yaml) · [自适应设计](自适应混合检索架构设计.md)

API 的 `request_id` 会进入导入消息，Worker 通过 `job_id` 关联消费及索引日志。问答运行通过 `thread_id` 与 `run_id` 区分会话和执行尝试。 [请求上下文](../../../../app/gateway/middleware/request_context.py) · [队列消息](../../../../app/infra/queue/redis_stream.py) · [运行上下文](../../../../packages/harness/ai_read_harness/run/context.py)
