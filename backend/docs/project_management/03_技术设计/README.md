# 技术设计

| 目录 | 记录内容 | 入口 |
| --- | --- | --- |
| [architecture](architecture/README.md) | 系统边界、进程装配、跨模块数据流和架构演进 | [当前系统架构](architecture/README.md) |
| [modules](modules/README.md) | 模块职责、业务状态流转、并发与失败处理 | [书籍与导入](modules/书籍与导入.md) · [阅读会话与问答](modules/阅读会话与问答.md) |
| [interfaces](interfaces/README.md) | 对外 HTTP 路由、请求响应、错误与重试约定 | [HTTP 接口](interfaces/README.md) |
| [database](database/数据模型总结.md) | 表、键、迁移、跨存储关系与数据版本 | [数据模型](database/数据模型总结.md) · [迁移与一致性](database/迁移与一致性.md) |
| [adr](adr/README.md) | 选型背景、采用的方案、影响和后续评估条件 | [架构决策索引](adr/README.md) |

当前仓库提供 API、独立导入 Worker 和可独立安装的 Harness 包。运行配置和启动步骤见[后端启动说明](../../../README.md)。真实依赖联调及发布验证见[项目当前重点](../04_项目进度/current_focus.md)。
