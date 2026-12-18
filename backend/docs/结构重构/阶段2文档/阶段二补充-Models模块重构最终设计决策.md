# 阶段二补充 · Models 模块重构最终设计决策

2026-12-15 · 28 项设计决策已确认，M.4–M.9 本地迁移与审查完成，外部集成待验证。本文沿用原决策编号，独立于 2.4.1 的 01–26 项编号。

**核心变化**　将 `models.py` 拆为 `models/`，提取公共契约。模型请求只描述发送给模型的内容与生成限制。调用方通过统一的 `invoke()` 传递执行超时和可选文本回调。

## 一、与已有决策的关系

沿用 [2.1 AgentState](2.1-AgentState最终设计决策.md)、[2.2 工具执行契约](2.2-工具执行状态与持久化契约设计.md) 和 [2.3 配置与恢复一致性](2.3-Agent配置、依赖与恢复一致性最终决策.md)。本次更新 2.3 的两处实现约定。

| 主题 | 迁移前 | 迁移后 |
|---|---|---|
| 流式能力 | 检查适配器是否实现 `StreamingModelAdapter` | 按请求的模型查询 `capabilities(model).supports_streaming`，统一调用 `invoke()` |
| 模型超时 | 通过 `ModelRequest.timeout_seconds` 传递 | 从请求移除，作为执行参数传给适配器。Agent 路径的配置来源仍为 `AgentConfig.model_timeout_seconds` |

上述变化影响 2.4.1 的第 21、24 项。原先已确认的 20 项 AgentExecution 决策继续有效。本文不代替对 2.4.1 剩余六项接口细节的确认，也不改变 LangGraph 由用户主导设计的安排。

## 二、已确认的 28 项决策

| 编号 | 主题 | 最终决策 |
|---|---|---|
| 01 | 时机 | 在阶段二开展 Models 重构 |
| 02 | 模块形式 | 将 `models.py` 升级为 `models/` 包 |
| 03 | 公共契约 | 建立 `contracts/`，只收纳跨模块共享的基础定义 |
| 04 | 基类 | `ModelContract` 改名为 `Contract` |
| 05 | JSON 类型 | `JSONObject` 归入 `contracts/types.py`，解除模型层对旧 checkpoints 的依赖 |
| 06 | 消息类型 | 保留统一的 `ModelMessage`，暂不按角色拆类 |
| 07 | 工具协议 | 保留 `ModelTool` 和 `ModelToolCall` |
| 08 | 多模态 | 暂缓 |
| 09 | 请求超时 | 从 `ModelRequest` 移除 `timeout_seconds` |
| 10 | 生成参数 | 有实际需求时再独立封装 |
| 11 | 结束原因 | 使用 `FinishReason(StrEnum)`，保留 `stop`、`tool_calls`、`length` |
| 12 | 结构化输出 | 暂缓 |
| 13 | 流式能力 | `ModelCapabilities` 增加 `supports_streaming` |
| 14 | 未知能力 | 用 `None` 表示未知，区别于明确不支持的 `False` |
| 15 | 模型调用 | 普通与流式调用统一为 `ModelAdapter.invoke()` |
| 16 | 旧流式协议 | 全部调用方迁移后移除 `StreamingModelAdapter` |
| 17 | 流式降级 | Agent 路径由 `AgentExecution` 协调 |
| 18 | 模型重试 | 适配器不自行管理重试 |
| 19 | 有效超时 | Agent 路径由 `AgentExecution` 计算 |
| 20 | 用量 | 保留 `ModelUsage` 和 `InputTokenCount` |
| 21 | 异常 | 建立独立模型异常体系，优先复用现有异常 |
| 22 | 供应商实现 | 保留在 `app/infra/llm/` |
| 23 | 模型注册表 | 暂不建立 `ModelRegistry` |
| 24 | 模型路由 | 暂缓自动路由与供应商切换 |
| 25 | 导入路径 | 通过 `models/__init__.py` 统一导出模型公共类型，保持 `ai_read_harness.models` 路径 |
| 26 | DeepSeek | 同步迁移现有适配器 |
| 27 | 其他调用方 | 覆盖全部受影响路径，包括非 Agent 模型调用 |
| 28 | 回归范围 | 重新验证 2.1–2.3 契约 |

## 三、模块和依赖边界

以下路径相对于 `backend/packages/harness/ai_read_harness/`。

```text
contracts/
├── __init__.py         公共基础类型导出
├── base.py             Contract
└── types.py            Identifier、NonnegativeInt、JSONObject
models/
├── __init__.py         模型公共类型导出
├── adapter.py          ModelAdapter
├── capabilities.py     ModelCapabilities
├── messages.py         ModelMessage、ModelTool、ModelToolCall
├── requests.py         ModelRequest、消息组合法性校验
├── responses.py        ModelResponse、FinishReason
├── usage.py            ModelUsage、InputTokenCount
└── exceptions.py       模型异常及公共导出
```

- `contracts` 不依赖模型、工具、图或应用层。保留严格类型、冻结字段、禁止额外字段和非有限浮点数的约束。冻结字段不会递归冻结 JSON，跨调用或持久化边界需隔离可变数据。
- `models` 依赖公共基础类型，不导入 Agent、旧断点、应用层或供应商 SDK。模型异常可复用 Harness 通用异常基类，避免循环导入。
- Context 构造请求。AgentExecution 协调取消、执行权、有效超时和降级。适配器完成协议转换、网络调用、流式解析和错误映射。节点负责更新 AgentState。
- 公共导入路径稳定不等于保留所有旧符号。基础类型改从 `ai_read_harness.contracts` 导入，旧调用方法和流式协议在迁移后退出。

## 四、数据契约与不变量

| 契约 | 保留或调整的语义 |
|---|---|
| `ModelMessage` | 保留四种角色。仅 assistant 可请求工具，同条消息内调用 ID 唯一。仅 tool 消息携带且必须携带对应的 `tool_call_id`。没有工具调用时必须有内容 |
| `ModelToolCall` | `provider_call_id` 用于供应商消息配对。内部 `call_id` 仍用于工具执行、并发合并与恢复 |
| `ModelRequest` | 保留 `model`、非空 `messages`、`tools` 和正数 `max_output_tokens`。工具名唯一，工具请求后必须紧接完整、无重复的匹配结果 |
| `ModelResponse` | 保留 `message`、`finish_reason`、可选 `usage`。消息角色必须是 assistant |
| `ModelCapabilities` | 保留上下文窗口、工具能力和输出上限。新增可空布尔值 `supports_streaming`，按模型名称查询 |
| `InputTokenCount` | 调用前计数，区分 `exact` 与 `estimated` |
| `ModelUsage` | 单次调用的供应商报告值。缺失字段保持未知，不能以估算值或零替代。Agent 累计规则沿用 2.1 和 2.3 |

| FinishReason | 响应约束 | Agent 处理 |
|---|---|---|
| `STOP = "stop"` | 非空白文本，无可执行工具调用 | 可作为正常答案，仍需应用预算规则 |
| `TOOL_CALLS = "tool_calls"` | 至少一个工具请求 | 通过预算和步数检查后才能调度，最后一步禁止启动工具 |
| `LENGTH = "length"` | 不携带可执行工具调用 | 按 2.3 的截断规则处理，禁止执行残缺参数 |

严格校验下，适配器应在供应商边界把字符串转换为枚举，未知值映射为模型输出错误。JSON 序列化仍使用原字符串值。

## 五、模型调用接口

下列 [ModelAdapter](../../../packages/harness/ai_read_harness/models/adapter.py) 签名已实现。上层 AgentExecution 签名留给 2.4.1 定稿。

```python
class ModelAdapter(Protocol):
    def capabilities(self, model: str) -> ModelCapabilities: ...

    def count_input_tokens(self, request: ModelRequest) -> InputTokenCount: ...

    async def invoke(
        self,
        request: ModelRequest,
        *,
        timeout_seconds: float,
        on_text: Callable[[str], None] | None = None,
    ) -> ModelResponse: ...
```

### 流式调用

| 调用方提供 on_text | 当前模型 supports_streaming | AgentExecution 的行为 |
|---|---|---|
| 否 | 任意 | 普通调用 |
| 是 | True | 传入回调，按增量输出文本 |
| 是 | False 或 None | 发起请求前移除回调，执行一次普通调用 |

两种模式均返回完整的 `ModelResponse`。文本片段不写入 AgentState，也不单独计步。流式请求开始后失败，不自动改发普通请求。内部规划阶段可不传回调。非 Agent 路径由对应调用方在发起请求前处理能力判断。

### 超时与恢复

Agent 路径从 `AgentConfig.model_timeout_seconds` 读取配置。建议由调用方显式传入 `invoke_model(..., timeout_seconds=...)`，再由 AgentExecution 计算有效值并交给适配器。这一参数传递方式待 2.4.1 第 24 项定稿。

- 无 Run 期限时使用配置值。有期限时取配置值与 Run 剩余时间中的较小值。期限已过则禁止发起请求。
- 例如配置为 60 秒，Run 只剩 12 秒，适配器最多获得 12 秒。配置快照和恢复指纹仍使用 60 秒，不能写入动态剩余时间。
- 2.3 过渡期的 `PromptInput.timeout_seconds` 不得覆盖 AgentConfig。此次决策只移除 ModelRequest 的同名字段。非 Agent 调用方需显式保留各自原有的超时来源。

### 异常与重试

优先复用 `ModelError`、`InvalidModelRequest`、`InvalidModelOutput`、`LLMConnectionError`、`LLMTimeoutError` 和 `LLMRateLimitError`，检查现有捕获逻辑和错误码。适配器将供应商错误转换为统一异常。取消、租约丢失和 Run 总期限耗尽沿用运行时语义。模型重试由执行协调层决定，不套用工具重试策略。

## 六、建议迁移顺序

1. 盘点请求构造、普通与流式调用、模型能力配置、异常捕获、测试替身以及非 Agent 调用路径，记录现有超时来源。
2. 提取公共契约，迁移基础类型导入。将单文件切换为同名包，保持已保留模型类型的公共导入路径。
3. 迁移请求、响应、能力和适配器契约。同步调整 DeepSeek 的模型能力配置、枚举转换和网络超时传递。
4. 迁移 Context、现有运行路径、业务调用方及测试替身。在新 AgentExecution 接入前，现有调用方仍需执行能力判断和超时约束。此步骤不重建图或删除旧编排。
5. 全部调用方切换后移除旧模型协议和方法，检查遗留引用，执行下列回归验证。将签名影响带回 2.4.1 讨论。

## 七、验收清单

勾选项表示已通过本地代码审查或自动化测试。外部服务的真实调用范围另列于第八节。

- [x] 架构检查确认 `contracts` 无反向依赖，`models` 不再导入旧 checkpoints 或应用层，原公共模型导入路径可用。
- [x] 消息角色、工具名重复、工具结果缺失或重复、三个结束原因和非法供应商响应均有正反例。覆盖严格 Python 构造及 JSON 往返。
- [x] 覆盖流式能力矩阵、流式中断无二次请求、规划阶段无文本外发、普通与流式完整响应一致。
- [x] 覆盖无期限、剩余时间更短、已过期三种情况。DeepSeek 收到有效超时，业务直调路径保留原有超时约束。
- [x] 2.1 验证嵌套消息恢复、乱序工具结果合并、完整响应计步和未知用量统计。
- [x] 2.2 验证 JSON 类型迁移不改变调用意图比较、执行尝试与重试策略，供应商 ID 和内部 ID 仍分离。
- [x] 2.3 验证配置快照往返、超时来源和恢复指纹。动态剩余时间不改变指纹，配置超时发生变化时能检测差异。
- [x] 覆盖应用层异常映射、现有 Agent 与非 Agent 调用方、DeepSeek 适配器及测试替身，确认没有遗留旧协议依赖。

## 八、M.8 与 M.9 验证记录

2026-12-15 在 backend 目录运行 `python -B -m pytest -q -p no:cacheprovider tests --tb=short -rs`，605 项通过、66 项跳过、0 项失败。Starlette 测试客户端触发 1 条 AnyIO 弃用警告。迁移相关文件通过 Ruff 检查。

| 验证范围 | 结果 |
|---|---|
| [依赖边界](../../../tests/architecture/test_harness_boundary.py) | contracts 只引用自身的 Harness 类型，models 的 Harness 依赖限于自身、contracts 和通用异常 |
| [模型契约](../../../tests/harness/models/test_contracts.py) | 角色与调用 ID、工具名唯一性、消息组完整性、结束原因和 JSON 往返通过 |
| [运行路径](../../../tests/app/modules/runs/test_agent_loop.py) | 无期限、剩余期限收紧、期限已过禁止启动、能力降级、关闭流式以及流式中断不自动重发通过 |
| [DeepSeek 模拟传输](../../../tests/app/infra/test_model_adapter.py) | 验证普通与流式的 HTTP 超时、能力拒绝及供应商异常映射 |
| 外部集成 | 待验证。58 项需要独立 PostgreSQL，5 项需要 Milvus，1 项需要真实 DeepSeek，2 项需要组合环境，涉及真实模型、PostgreSQL、Redis 或 Milvus |

旧 `StreamingModelAdapter` 和模型适配器的 `complete`、`complete_stream` 已移除。阅读和笔记业务独立的 `complete` 不属于这组协议。共享 `ModelError` 仍位于通用异常模块，生成式模型专属异常见 [models/exceptions.py](../../../packages/harness/ai_read_harness/models/exceptions.py)。

### 交接给 2.4.1

- 第 21 项建议保留可选文本回调。现有 Graph 传递回调，Loop 在调用前检查模型能力，DeepSeek 拒绝未经支持的直接流式请求。
- 第 24 项建议显式传入模型配置超时。现有 Loop 暂从有效 PromptInput 取值并结合 Run 剩余期限收紧，ModelRequest 已移除该字段。新 AgentExecution 接入后再转交执行保障职责。
- 2.4.1 第 21–26 项仍待用户定稿。此次验证未覆盖未来的 AgentExecution 实现或新图。
