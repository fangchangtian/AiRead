# 02｜Agent 与 Runtime 解耦

依据 [决策清单](00-Agent重构决策清单.md) B1–B5。目标是让阅读业务只选策略和允许的能力，所有 Agent 请求都由 AgentRunner 驱动 LangGraph。RunRunner 仍可执行无需 Agent 的普通任务。

## 1. 当前调用与目标调用

当前 [run_worker.py](../../app/bootstrap/run_worker.py) 根据连接池构造 RunGraphSaver 或传入 None。[RunExecution.run_agent](../../app/modules/runs/execution.py) 依据 graph_saver 选择 loop.run 或 drive_graph。[旧图](../../packages/harness/ai_read_harness/runtime/graph.py) 还调用 [AgentLoop](../../packages/harness/ai_read_harness/runtime/loop.py) 的私有方法。只移动文件会留下这三处耦合。

下面是目标调用关系。RunExecution 是当前尝试持有的执行对象，作为依赖传给工作流。图的内部顺序由项目作者决定。

```text
Worker 获取 Run 和 attempt
  ├─ 创建 RunExecution，绑定仓储与执行权
  └─ RunRunner.run(context, operation)
       └─ 阅读工作流
            ├─ 准备初始证据
            ├─ 需要补充检索时调用 AgentRunner
            │    └─ 驱动作者提供的 LangGraph，按需使用执行接口
            └─ 合并可用证据，生成带引用的答案
```

## 2. 谁依赖谁

| 位置 | 输入与职责 | 不应承担 |
|---|---|---|
| [app/bootstrap](../../app/bootstrap/run_worker.py) | 装配模型、工具、数据库连接和本次尝试的 saver | 根据连接池是否存在改变 Agent 算法 |
| [阅读工作流](../../app/modules/reading/workflows/agent_qa.py) | 选择策略、索引版本、工具白名单、规划预算和是否公开回答流 | 导入 AgentLoop 或 drive_graph |
| [RunExecution](../../app/modules/runs/execution.py) | 实现执行协议，校验执行权，保存工具意图与结果，发布事件 | 构建图或选择执行后端 |
| [RunRunner](../../packages/harness/ai_read_harness/runtime/runner.py) | 进入与退出中间件，处理整体期限和资源清理 | 了解 ReAct 节点和模型消息 |
| [AgentRunner](../../packages/harness/ai_read_harness/agent/runner.py) | 校验输入与恢复条件，驱动同一张图，转交输出、用量和停止原因 | 直接访问应用 ORM、书籍或 HTTP 接口 |
| [依赖对象](../../packages/harness/ai_read_harness/agent/dependencies.py) | 提供模型、工具视图、上下文策略、执行接口和可选回调 | 被序列化进 AgentState |

通用协议放入 runtime/execution.py。只有 Agent 使用的类型留在 agent/。app 依赖 Harness 的协议并提供实现。通用 runtime 不导入具体策略。运行期连接、回调和当前 attempt 在重启后重新注入。

## 3. 同一执行引擎的三种运行配置

| 配置 | 用途 | 重启后的保证 |
|---|---|---|
| 显式无持久化 | 节点测试、一次性实验 | 只接受新执行，不承诺恢复 |
| 显式内存 | 本地调试，同进程恢复测试 | 同一存储实例存活期间可读，不跨进程 |
| 数据库 | 比赛演示及需要 Worker 接管的运行 | 使用 [RunGraphSaver](../../app/infra/checkpointer/run_saver.py) 读取同一 Run 的快照，写入时检查 attempt |

默认按项目需求使用数据库。A3 允许本地丢失进度，B4 要求显式选择模式。数据库配置缺失或不可用时报告错误。开发者可另起一次明确配置的临时运行，禁止将恢复请求当新任务重跑。图存储配置也不自动替代应用的 Run 仓储。

## 4. 迁移时保护哪些行为

1. **先固定输入。** 对同一阅读问题保存脱敏的模型请求、工具白名单、预算和最终证据。保留上下文收集、工具输出投影及中间件处理后的最终预算检查。
2. **提取能力。** 将旧 _decide、_invoke_model 中的请求与用量处理，以及 _resolve_call、_invoke_tool 中的参数校验、策略和结果复用移到公开接口。新代码不依赖旧类的私有方法。
3. **接入作者提供的图。** AgentRunner 统一处理新执行与恢复。每次外部调用前检查执行权和剩余期限，工具超时受整体期限约束。取消和执行权失效继续向上传递。
4. **切换阅读入口。** 内部规划继续关闭回答流，进度回调独立传递。部分预算停止可交由阅读工作流利用已有证据继续回答。工具结果未知、取消和超时不得伪装成正常完成。
5. **清理旧引用。** 检查 bootstrap、reading/service、workflows、runs、测试和包导出。去掉旧后端开关与旧导入，不为历史 Run 添加兼容逻辑。

## 5. 验收与故障定位

在 backend/ 执行。现有文件名代表切换前的回归入口。

```powershell
python -m pytest -q -rs tests/architecture/test_harness_boundary.py tests/harness/test_runtime.py
python -m pytest -q -rs tests/app/modules/runs tests/app/modules/reading
```

- [ ] 普通任务不创建 Agent 图，中间件在正常、异常和取消退出时均完成清理。
- [ ] 数据库和内存配置走同一 AgentRunner。缺失数据库时没有模型或工具请求。
- [ ] 配置相同的固定样本保留原模型请求、用量统计、工具权限和最终引用。原双路径一致性测试改为对照固定预期。
- [ ] 规划流关闭时读者看不到规划文本，仍可收到工具进度。已开始的公开回答流中断后，新 generation 能替换旧草稿。
- [ ] 若发现重复调用，按 [04 恢复规则](04-状态管理与断点恢复.md) 检查快照与调用记录。若仅进度异常，按 [05 事件协议](05-运行时可观测性.md) 排查，避免重新执行工具。
