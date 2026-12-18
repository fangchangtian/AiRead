# 开发环境

历史基线使用 Python 3.13.5。命令从 backend 运行。新建虚拟环境后根据 requirements.txt 安装，使用本地样例配置 PostgreSQL、Redis Streams、S3 兼容对象存储、Milvus 和模型服务。保留个人环境配置在本地。 [后端启动说明](../../../README.md) · [本地配置样例](../../../config/local.env.example) · [依赖清单](../../../requirements.txt)

空库运行编号迁移入口，随后初始化 Milvus 集合，再分别运行 API 和 Worker。

~~~powershell
python -m app.infra.vector.init_collection
python -m app.main
python -m app.worker
python -B -m pytest -q -rs -p no:cacheprovider
~~~

API 通过 /health 检查，Worker 通过 stream_consumer_ready 确认消费组就绪。问答默认关闭，启用时配置 RETRIEVAL_QA_ENABLED 与 DeepSeek。开启真实数据库和向量集成时使用隔离资源及测试开关。 [空库 SQL](../../../migrations/init_empty_database.sql) · [集成测试和基线](../02_任务管理/completed/baseline/README.md)
