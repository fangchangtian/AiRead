# 项目整体进度

2026-12-14，图书切分实现已迁入 `structural_semantic/`。两种已有策略的 63 组输出对照一致。[TASK-023](../02_任务管理/completed/TASK-023-图书切分目录按方案重构.md)

截至 2026-12-07，后端已具备图书导入、按书混合检索、原文引用和多轮问答的实现，当前处于真实链路与发布准备阶段。桌面阅读、学习产出和跨书协作仍在规划范围。

| 模块 | 已具备 | 待验收或交付 |
| --- | --- | --- |
| 上传、导入与索引 | API、Redis Worker、切片入库与 Milvus 索引 | 同一隔离环境实测上传至 ready、重复投递和中途失败恢复 |
| 检索 | PostgreSQL 关键词、Milvus 向量、等权 RRF、可选重排 | 同书同版本语料的质量和延迟对照，目标容量复测 |
| 阅读问答 | 两本合成 TXT 已通过真实依赖的上传、索引、追问、引用、隔离和重导验收。[任务 08](../02_任务管理/completed/08-端到端验收.md) | 目标部署环境复跑 |
| Model Adapter | 通用模型端口、DeepSeek 工具调用和 token 用量映射，2026-12-08 离线回归通过 | 真实调用验收缺少独立 DeepSeek 测试凭据。[TASK-004](../02_任务管理/blocked/TASK-004-阶段三Model-Adapter.md) |
| Prompt Builder | 逐轮结构化组装、来源与引用字段和工具配对。Agent Loop 已验证单步重组、最终预算检查与 checkpoint 恢复 | 阶段四接入实际上下文策略。[TASK-005](../02_任务管理/completed/TASK-005-阶段三Prompt-Builder.md) |
| Tool Registry | 工具注册、显式授权视图。Agent Loop 已验证每轮共用同一工具视图进行模型展示与工具解析 | 阶段五接入真实 MCP。[TASK-006](../02_任务管理/completed/TASK-006-阶段三Tool-Registry.md) |
| Tool Executor | 本地和模拟远端工具验证通过。隔离 PostgreSQL 验证 Worker 接管后复用已提交工具结果 | 阶段五接入实际远端工具。[TASK-007](../02_任务管理/completed/TASK-007-阶段三Tool-Executor.md) |
| Agent Loop | 单步驱动、两层预算、逐轮上下文和多工具 checkpoint 恢复。[TASK-008](../02_任务管理/completed/TASK-008-阶段三Agent-Loop.md) | 阶段四接入实际上下文策略，阶段五由调度器驱动 |
| Middleware Engine | 模型与工具前置策略、调用后观察、按尝试记录结果。2026-12-08 全量回归 317 通过、10 跳过。[TASK-009](../02_任务管理/completed/TASK-009-阶段三Middleware-Engine.md) | 阶段四、五按工作流装配实际策略与观察回调 |
| 上下文收集 | 通用 Agent 与阅读链路已接入有序采集、来源状态、按需加载和接管隔离。离线模型与隔离 PostgreSQL 定向回归 168 项通过、2 项排除。[TASK-011](../02_任务管理/completed/TASK-011-阶段四上下文收集.md) | 压缩与 Memory 接入同一候选契约 |
| 上下文选择 | 通用 Agent 按完整工具组选择。阅读按实际载荷估算、证据底线和软配额选择，纠错保留原证据。隔离 PostgreSQL 全量回归 357 项通过、6 项跳过、2 项排除。[TASK-012](../02_任务管理/completed/TASK-012-阶段四上下文选择.md) | 阅读累计额度结算、真实供应商用量校准和灰度 |
| 上下文构建 | 通用 Agent 共用逐轮构建与写入保护，阅读 API 和 Worker 共用配置及发送前窗口校验。隔离 PostgreSQL 全量回归 368 项通过、6 项跳过、2 项排除。[TASK-013](../02_任务管理/completed/TASK-013-阶段四上下文构建.md) | 压缩、阅读累计用量与 Memory |
| 上下文压缩 | 阅读长历史按预算使用可追溯的抽取式摘要，两个 Agent 后端支持较早工具结果字段投影。隔离 PostgreSQL 回归 374 项通过、6 项跳过、2 项排除。[TASK-014](../02_任务管理/completed/TASK-014-阶段四上下文压缩.md) | 会话摘要持久化与真实模型质量验证 |
| Token Budget | 阅读轮次共享累计预算。旧 Loop 与 LangGraph 均通过预算到达边界和已报告用量的接管验收。隔离 PostgreSQL 全量回归 412 项通过、8 项跳过。[TASK-015](../02_任务管理/blocked/TASK-015-阶段四Token-Budget.md) | 独立 DeepSeek 凭据及真实用量校准 |
| 阅读会话 Memory | 同会话滚动摘要、来源溯查、并发刷新保护和存储故障降级。隔离 PostgreSQL 定向回归 109 项通过、1 项跳过。[TASK-016](../02_任务管理/completed/TASK-016-阶段四Memory.md) | 目标环境应用 010 后按需启用 |
| 基础架构与部署 | Harness 分层、独立安装验证、空库启动记录 | 认证、配置切换、生产采集与发布回退 |

2026-12-04 常规回归为 184 通过、7 跳过，加入隔离 PostgreSQL 和 Milvus 的基线回归为 191 通过。混合检索基线使用两本书、20 条查询，关闭重排时 Recall@20 和 Hit@5 均为 100%，P95 为 998.6 ms。这些数值用于相同条件复测。 [历史快照](2026-12-02-项目状态.md) · [基线结果](../02_任务管理/completed/baseline/README.md)

[当前开发重点](current_focus.md) · [里程碑](../01_项目规划/milestones.md)
