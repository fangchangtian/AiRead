# Harness 整体架构审查报告

> 后续进展见 [6.4 架构修正与联合验收](阶段6文档/6.4-Harness架构修正与联合验收.md)。A1–A3、B1–B2 已修复并通过回归。C1 已复测，保留同步保存和规模回归测试。下文保留修复前的审查基线。

审查基线为第六阶段完成后的本地工作树，包含未提交的第五、六阶段实现。范围为独立 Harness、示例、Harness 和架构测试。仅新增本报告，未修改实现、测试或 App。

**建议保留现有分层，在第七阶段接入前先完成 A1–A3。** 三项分别影响接管后的模型调用检查、实际发送的模型请求、异常退出后的执行权。B1–B2 涉及可信宿主使用低层 API 和恢复数据异常，建议在开放自定义图和上线持久化恢复前解决。C1 是规模风险，可先用实际工作负载确定上限。

## 一、架构判断

| 领域 | 审查结论 |
| --- | --- |
| Run、Workflow、Runtime | 保留 [RunService](../../packages/harness/ai_read_harness/run/service.py) 统一准入、Workflow 选择续行位置、Runtime 管理单次 Attempt、仓储原子裁决的职责。首次执行和接管共用执行路径。运行期限与租期继续分开。 |
| Agent 与图 | 保留 [AgentRunner](../../packages/harness/ai_read_harness/agent/runner.py)、每次进图独立编译、[ReAct 三节点](../../packages/harness/ai_read_harness/agent/strategies/react/graph.py) 和 AgentState v3。当前状态与保存器包含工具轮次语义，第二种策略出现后再验证复用边界。 |
| 模型与 Context | 保留模型统一调用、临时请求、候选选择与压缩分离、材料授权和恢复模式。重点收紧检查策略与请求交付。工具输出字段投影仅用于压缩，宿主应在返回工具结果前完成脱敏。 |
| 工具与存储 | 保留独立逻辑调用及执行尝试、仓储领取与结算、每 Run 最多 3 个实际并发工具、UNKNOWN 占位和核对。内存与 PostgreSQL 共用领域转换规则。继续禁止写入型与未知效果工具派发。 |
| 恢复与进度 | 保留 Workflow 和 Agent 两个独立断点作用域、同步保存、最新位置与严格版本校验。模型结果未知时默认禁止重发。Observer 只提供进度，Run 终态由仓储确认。回调同步执行，慢回调会消耗期限。 |
| 独立性 | 176 个 Python 源文件的静态导入扫描和架构测试未发现 Harness 导入 App。基础 Workflow 和 Runtime 可独立导入，Agent 不直接依赖具体存储或调度。RAG 通过宿主装配，当前核心链路无需引入调度服务、Middleware 或新的策略抽象。 |

## 二、接入前优先修复

### A1　恢复身份未绑定实际模型调用检查

[AgentDependencies.checks](../../packages/harness/ai_read_harness/agent/dependencies.py#L17) 决定实际执行的检查。[Runner 生成身份](../../packages/harness/ai_read_harness/agent/runner.py#L105) 使用另外传入的可选 policies。两者没有校验关系。[2.5.1 第十节](阶段2文档/2.5.1-Agent输入与上下文构建体系最终设计决策.md) 要求影响行为的调用检查进入恢复身份。

**复现**　在内存 Run 上装配一个会拒绝请求的检查，未单独传 policies。在图第 0 步保存后、请求发出前中断。后继 Attempt 遗漏 checks，恢复成功，模型被调用 1 次，Run 完成。保留检查的正常执行对照组抛 PermissionError，模型调用 0 次。该问题要求宿主装配发生变化。

**修复与验收**　让检查实例和稳定的策略名称、版本、行为配置一起装配，由 Runner 按实际顺序派生身份。禁止同一检查在两份列表独立维护。保持宿主实时重新授权，凭据与观察器不进指纹。覆盖检查新增、删除、换序、版本和配置变化，拒绝不兼容恢复时模型及工具调用均为零。无检查的历史身份应保持兼容，无法证明旧检查配置时明确拒绝或由宿主提供可信版本依据。

### A2　预检与发送使用不同的请求对象

[check_prepared_request](../../packages/harness/ai_read_harness/agent/context.py#L103) 验证深拷贝，但只返回停止原因。[ModelNode](../../packages/harness/ai_read_harness/agent/strategies/react/nodes/model_node.py#L47) 等待 begin_model 落库后把原始 prepared.request 交给模型。冻结模型仍包含可变 JSON。

**复现**　模拟可替换的 Builder 保留请求引用。预检时工具 Schema 要求 key 字段，在随后一次事件循环调度中清空原始 Schema。脚本模型收到空对象，Run 完成。该复现需要共享可变引用，未发现内置 Builder 会自行修改请求，工具执行仍受独立 ToolView 校验。

**修复与验收**　节点先取得独占的请求快照，预检和发送使用同一份快照。检查器、计数器仅接收隔离副本。保留先确认模型调用标记再发包的顺序。分别在检查等待、断点提交期间修改外部引用，验证发送的工具定义、历史参数及计数与预检一致。

### A3　默认无租约内存执行在仓储异常后可能一直占有执行权

[Attempt 异常分支](../../packages/harness/ai_read_harness/runtime/attempt.py#L288) 遇到 RunRepositoryUnavailable 直接传播并关闭本地任务。[无租约授权](../../packages/harness/ai_read_harness/storage/_runs.py#L56) 不会自行过期。[取消](../../packages/harness/ai_read_harness/storage/_runs.py#L247) 和 [无主裁决](../../packages/harness/ai_read_harness/storage/_runs.py#L295) 仍尊重该授权。

**复现**　使用默认无租约的 InMemoryRunRepository 子类，在 load_workflow_input 首次调用时注入一次 RunRepositoryUnavailable，之后仓储正常。原 Runtime 已退出。resume 返回 already_owned，cancel 后仍为 running。超过 0.3 秒的 Run 期限后再次领取仍为 already_owned，管理裁决也提示仍有执行者。PostgreSQL 默认有有限租期，本复现的永久占用结论仅适用于无租约模式。

**修复与验收**　区分尚未提交终态、终态写入结果待核实两条路径。前者在停止本地派发后，用原执行权限时尝试释放，保留原始异常。后者先查权威事实，避免与在途提交竞争。为持续不可用且释放失败的无租约实例提供可验证的回收路径。禁止仅凭本地错误抢占仍在运行的 Attempt。回归恢复后可重新领取或取消、旧授权失效、迟到提交、已成功提交但响应丢失、持续故障和有限租约接管。不要推断业务可以从头重跑。

## 三、低层入口与恢复数据异常

### B1　公共 ToolExecutor 可直接调用受限处理器

[Runtime](../../packages/harness/ai_read_harness/runtime/tool_execution.py#L82) 在登记前拒绝 MUTATING 和 UNKNOWN。[ToolExecutor.execute](../../packages/harness/ai_read_harness/tools/executor.py#L99) 允许省略 before_dispatch，调用处理器前没有相同的效果检查。该类由 tools 包公开导出，图上下文也可访问。

直接用公开执行器和本地计数处理器测试，两种效果均进入处理器 1 次。未执行真实写入。内置 ReAct 经过 AgentExecution，受限调用仍会被拒绝。风险来自宿主或自定义节点误用低层接口。

建议复用一份允许效果规则，在最终调用边界再次拒绝，明确 Agent 工具统一走 AgentExecution。低层执行测试显式声明 PURE 或 READ_ONLY，加入两种受限效果的零调用断言。无需重新引入 Middleware，也不要把进程内 Python 接口当作隔离不可信代码的沙箱。

### B2　终态恢复缺少部分跨数据校验

[ReAct 位置校验](../../packages/harness/ai_read_harness/agent/strategies/react/routing.py#L48) 对终态直接返回。[结果交付](../../packages/harness/ai_read_harness/agent/runner.py#L275) 验证状态结构、身份和最大步数，尚未核对已执行工具事实及[严格预算下的答案条件](../../packages/harness/ai_read_harness/agent/stopping.py#L91)。

以下为两项独立的内存故障注入，均使用隔离测试数据。

- 保存合法终态后中断，在测试仓储中移除已执行工具的记录。后继 Attempt 仍交付 AgentCompleted。
- 在保存前注入一个有答案、累计用量 201、预算 200 的状态，经过正常提交生成匹配的存储摘要。恢复后交付 AgentCompleted。相同用量在正常模型路径会得到 AGENT_TOKEN_BUDGET。

以上说明合法格式和一致摘要仍可能承载矛盾事实。普通字节损坏已有摘要保护。建议在可信宿主边界批量只读核对已实际执行的调用身份、参数、确定结果及模型可见投影，区分派发前被拒绝、没有工具记录的分支。不要为核对补做调用。对有答案的终态复用严格预算规则，覆盖用量未知、恰好等于上限和超过上限。两种断点格式都应校验，异常状态拒绝交付，禁止回退或自动重发。

## 四、性能与目录维护

### C1　同一轮的分支越多，累计断点写入量增长越快

[路由](../../packages/harness/ai_read_harness/agent/strategies/react/routing.py#L28) 为本轮每个调用生成 Send。[分支写入](../../packages/harness/ai_read_harness/agent/checkpoint.py#L369) 每次合并 pending，再经 [_save](../../packages/harness/ai_read_harness/agent/checkpoint.py#L257) 校验和序列化整个位置。每 Run 最多 3 个实际工具并发，仍可排队更多分支。

内存测试使用同一脚本模型、两次模型响应、同一轮 N 个短只读调用。统计 ScopedCheckpoints.commit 接收的 payload.data 字节总和。各组均完成，结果只反映此样本的序列化量，不代表数据库实际占用或生产吞吐。

| 单轮调用数 | 提交次数 | 累计字节 |
| ---: | ---: | ---: |
| 8 | 18 | 62,476 |
| 16 | 26 | 163,713 |
| 32 | 42 | 518,985 |
| 64 | 74 | 1,840,089 |

建议先采集真实单轮调用数和结果尺寸，加入大分支回归。优先评估单轮调用量和结果大小限制。保留同步确认和部分分支恢复保证，有实际压力后再考虑增量存储。

### 目录与生命周期

- [MemoryStore](../../packages/harness/ai_read_harness/storage/memory/state.py) 持有 Run、工具、断点回执和材料，没有淘汰接口。MemoryObserver 的容量仅约束事件。长驻宿主应明确数据保留时间，清理前排除活跃、可恢复或有未核对工具的 Run。
- [旧调度入口](../../packages/harness/ai_read_harness/scheduler/worker.py)、MiddlewareEngine、run_telemetry、ReadingSelection 和三个空的 prompts 文件未参与当前核心链路。先标注归属与使用状态，核对外部调用方后再决定迁移或删除。暂缓分布式调度。
- [包元数据](../../packages/harness/pyproject.toml#L10) 将 PyMuPDF 设为必装依赖。纯执行用户也会安装 PDF 解析依赖。后续可以评估独立的 PDF 扩展安装选项，先补最小环境安装测试。当前 LangGraph 固定版本与保存器实现相互关联，升级前重跑恢复矩阵。

## 五、验证与修复顺序

1. 先将 A1–A3 的复现场景固化为失败测试。A1 涉及公共装配契约和旧身份兼容，优先确定。A2、A3 可独立修复。
2. 将 B1、B2 的回归覆盖至内存和 PostgreSQL。保持用户已确认的图结构、执行权、权限、工具副作用限制以及 Observer 边界。
3. 再运行完整 Harness 与架构测试。C1 和目录整理按实际接入规模安排。

本次在 backend 下使用隔离的临时 PostgreSQL 18 实例，执行完毕已停止。下列命令运行时已配置临时测试连接。

```powershell
python -B -m pytest -p no:cacheprovider -q --tb=short -W error tests/harness tests/architecture -rs
python -B -m ruff check --no-cache packages/harness/ai_read_harness packages/harness/examples tests/harness tests/architecture
```

既有测试 988 通过，0 失败，0 跳过，164.06 秒。Ruff 通过。附加实验复用了 [ReAct 测试](../../tests/harness/agent/test_react.py)、[恢复测试](../../tests/harness/storage/test_graph_recovery.py) 和 [执行器测试](../../tests/harness/test_tool_executor.py) 的本地对象，仅在独立进程内注入故障，未纳入 988 项。本次未审查 App、未跑整个 backend、真实供应商或外部写入集成。RAG 仅检查模块边界及安装依赖，未评估检索质量。
