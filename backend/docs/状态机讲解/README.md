# AI_read2 状态机讲解

项目用不同粒度的状态回答四个问题。图书能不能读，用户已经聊过什么，这次后台执行到了哪一步，以及界面当前应该显示什么。沿着数据的所有者和持久化位置查找，就能定位对应的状态。

| 对象 | 状态或记录 | 职责 | 保存位置 |
| --- | --- | --- | --- |
| 一本书 | `BookStatus` | 控制上传、导入和阅读入口，表示书籍当前是否可读 | PostgreSQL `books.status` |
| 一次图书导入 | `JobStage`、`progress`、`started_at`、`finished_at`、`error` | 跟踪处理阶段、进度和执行结果 | PostgreSQL `book_jobs` |
| 一段阅读会话 | `ReadingSession`、`ReadingState` | 绑定用户与图书，保存已提交的问答历史 | PostgreSQL `reading_sessions` 与 LangGraph checkpoint |
| 一轮阅读问答 | `CompletedTurn`、`TurnResponse.status`、`LocationStatus` | 分别表示轮次已提交、答案是否有引用支撑、引用能否定位 | 已提交轮次随历史保存，接口状态和引用定位在返回时计算 |
| 一次后台执行 | `RunStatus`、`attempt`、`lease_until`、`cancel_requested_at` | 跟踪排队、领取、取消、接管和最终结果 | PostgreSQL `agent_runs` |
| Run 内的恢复进度 | `AgentState` | 保存工作流步骤、恢复所需上下文、待结算工具和已提交的工具结果 | PostgreSQL `agent_runs.checkpoint` |
| Agent 循环 | `_Progress`、`GraphState`、`AgentStep` | 保存模型与工具循环进度，报告一次 Agent 步进的结果 | Python 路径把 `_Progress` 写入 `AgentState.context`，图路径按 Run 保存 LangGraph checkpoint |
| 浏览器中的一次提问 | `PendingQuestion`、Run 快照、本地连接与取消标志 | 恢复跟踪、显示进度、接收结果并刷新历史 | 当前标签页的 `sessionStorage` 和 React 状态 |

## 分章阅读

1. [图书与导入任务状态](01-图书与导入任务状态.md) 讲解书籍何时变为可读，任务如何推进、失败和恢复。
2. [阅读会话与问答结果状态](02-阅读会话与问答结果状态.md) 讲解历史何时提交，以及答案、引用、检索和前端状态的职责。
3. [Run 与 Agent 执行状态](03-Run与Agent执行状态.md) 讲解 Run 生命周期、工具调用 checkpoint、Agent 循环和事件。

## 一轮问答里的四个 ID

| 标识 | 指向什么 | 重试或追问时如何使用 |
| --- | --- | --- |
| `session_id` | 用户在一本书上的一段阅读会话 | 后续追问复用同一个会话 |
| `thread_id` | Harness 关联执行与历史的线程键，阅读路径使用 `reading:{session_id}` | 同一会话的多个阅读 Run 共享这个键 |
| `turn_id` | 一次逻辑提问 | 已提交的同一轮可按原问题和原文位置复用结果 |
| `run_id` | 一次后台 Run | 网络重连继续读取同一 Run，失败后主动重试可为同一轮创建新 Run。Worker 接管时，同一 Run 会增加 `attempt` |

一次典型提问从 `ready` 图书进入阅读会话。前端为本轮生成 `turn_id` 并提交 Run，Worker 读取会话历史并生成带引用的答案。服务先提交 `ReadingState`，执行器随后将 Run 结算为 `completed`。如果历史已提交而 Run 尚未结算，恢复执行时可以按 `turn_id` 从历史取回结果。 [线程键](../../packages/harness/ai_read_harness/threads/__init__.py) · [轮次提交与去重](../../app/modules/reading/service.py#L271) · [Run 结算](../../app/modules/runs/execution.py#L162)

## 项目管理工作台

`sites/reading-workbench` 中的实验、阶段和任务共享「待开始、进行中、阻塞、已完成」四个可手动编辑的状态，用于项目跟踪和筛选。工作台按用户保存整份数据，通过 `rev` 校验并发更新，版本不一致返回 HTTP 409。 [工作台表单定义](../../../sites/reading-workbench/public/schema.js) · [工作台存储](../../../sites/reading-workbench/worker/index.js)
