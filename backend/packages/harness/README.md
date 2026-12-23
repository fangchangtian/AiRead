# Harness 直接执行与进程内调度

需要 Python 3.11 或更高版本。进入本目录，在选定的虚拟环境中安装包并运行两个离线示例。首次安装依赖可能需要访问包索引。

```powershell
python -m pip install .
python examples/direct_workflow.py
python examples/direct_agent.py
```

两个示例都输出 `words=3`，输入是 `Hello from Harness`。运行时无需 API 密钥、数据库或消息队列。

### 运行 ReAct Agent

[direct_agent.py](examples/direct_agent.py) 使用本地确定性模型和按空白分词的纯计算工具。修改输入或限制模型步数，可以观察同一张图的两条路径。

```powershell
python examples/direct_agent.py --text "one two three four"
# words=4
python examples/direct_agent.py --max-steps 1
# stopped=AGENT_STEP_LIMIT steps=1
```

默认允许两步。第一次模型响应请求调用 `text__count`，图保存决策并派发工具。`CommitTurn` 提交完整轮次后，第二次模型响应根据工具结果给出答案。限制为一步时，首次响应已用完步数，工具不会执行。

示例 Workflow 将 Agent 的结果直接交给调用方。先检查 Run 是否为 `RunCompleted`，再区分 `AgentCompleted.answer` 和 `AgentStopped.reason`。两者都有 `usage`。本地模型没有报告 Token 数，因此 `usage.total_tokens` 为 `None`。

### 装配模型调用前检查

通过 `AgentDependencies(checks=(check,), ...)` 提供只读检查。每个检查需要声明稳定的 `PolicyIdentity`，并在拒绝请求时抛出异常。示例中由宿主为当前 Attempt 注入异步授权函数。

```python
from ai_read_harness.agent import PolicyIdentity


class AccessCheck:
    identity = PolicyIdentity(name="resource_access", version="1", configuration={})

    def __init__(self, authorize):
        self.authorize = authorize

    async def check(self, context, request):
        if not await self.authorize(context):
            raise PermissionError("Resource access denied")
```

Runner 按实际顺序将检查身份计入恢复指纹。检查行为变化时更新版本，影响行为的非敏感配置填入 configuration。检查对象在 Attempt 内应保持行为稳定。不要在 policies 中重复登记检查或使用保留名称 `harness.before_model_checks`。检查收到独立副本，不能替换请求。宿主每次接管仍须独立重新授权，包括直接恢复终态的情况。

无检查的配置沿用已有指纹。旧版本未记录检查的快照无法证明当时的检查清单。曾经启用检查的宿主须保留当前检查，身份不匹配时拒绝续行，不要移除检查以迁就旧指纹。

## 可选执行观察

默认关闭。已安装本地包时，在本目录执行 `python examples/direct_agent.py --observe`。直接从源码运行时，先在当前 PowerShell 设置 `$env:PYTHONPATH = "."`。去掉 `--observe` 即恢复只打印结果。示例使用 `LoggingObserver`，日志由宿主的 structlog 配置决定。

在自己的异步工作流中，可以把 `MemoryObserver` 传给构造 Agent 宿主和 RunService 的同一个 Runtime。普通 Workflow 也能直接使用。下面用已定义的 `workflow` 和 `value` 演示。

```python
from ai_read_harness.assembly import memory_runtime
from ai_read_harness.observability import MemoryObserver, project_progress
from ai_read_harness.run.service import RunService

memory = MemoryObserver(capacity=1024)
runtime = memory_runtime(observers=(memory,))
service = RunService(runtime=runtime)

async def execute(workflow, value):
    result = await service.run(workflow=workflow, input=value)
    for event in memory.events(result.run_id):
        print(event.sequence, event.event_type, event.elapsed_ms)
    return result

async def progress(run_id):
    run = await service.get(run_id)
    return project_progress(run, memory.events(run_id))
```

运行期间从另一协程调用 `progress(run_id)`。可用 `RunOptions(run_id=...)` 提前指定 Run 标识。快照的 `phase`、`step` 和 `tools` 表达最近观察到的活动。Run 终止后活动清空，保留的事件仍可读取。已知没有有效执行者时传入 `project_progress(..., owner_active=False)`。进度不能证明执行权，不能用于恢复或决定重试。

- `Runtime`、`memory_runtime` 和 `postgres_runtime` 接受相同的 `observers` 元组。内存容量由该观察器上的所有 Run 共享，满后淘汰最旧事件，进程退出后不保留。
- 自定义观察器实现同步方法 `observe(self, event: ProgressEvent) -> None`。回调普通异常会被隔离。请快速返回，慢回调和阻塞日志会占用执行时间。不要在回调内做网络或数据库操作。
- 内置事件只记录标识、阶段、耗时、用量和结果类别。不要在 Run 标识与工具名称中放入机密。回答文本仍使用 `on_text`。模型未报告用量时，结合 `unknown_usage_steps` 理解累计 `reported_tokens`。

## 可选进程内调度

以下示例在 Harness 包目录运行。注册表由 RunService 持有，调度器与提交入口使用同一份注册信息。示例只计算字符串长度，恢复时可安全地使用原输入重新计算。涉及外部操作的 Workflow 必须根据断点与已确认事实选择恢复位置。

```python
import asyncio

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import Contract
from ai_read_harness.run.service import RunService
from ai_read_harness.scheduler import InProcessScheduler, SchedulerConfig, WorkflowRegistry
from ai_read_harness.workflows import PydanticInputCodec, PydanticOutputCodec


class Text(Contract):
    value: str


class Count(Contract):
    size: int


class Measure:
    identity = WorkflowIdentity(name="measure", version="1")
    input_codec = PydanticInputCodec(Text, version="1")
    output_codec = PydanticOutputCodec(Count, version="1")

    async def run(self, input, *, context):
        return Count(size=len(input.value))

    async def resume(self, input, *, context):
        return Count(size=len(input.value))


async def main():
    registry = WorkflowRegistry()
    registry.register(identity=Measure.identity, factory=Measure)
    service = RunService.in_memory(registry=registry)
    scheduler = InProcessScheduler(
        service=service, config=SchedulerConfig(max_concurrency=2)
    )
    await scheduler.start()
    try:
        run = await service.submit(workflow=Measure(), input=Text(value="Hello"))
        async with asyncio.timeout(10):
            while not (await service.get(run.run_id)).status.terminal:
                await asyncio.sleep(0.05)
        print(await service.get_result(run.run_id))
    finally:
        await scheduler.stop()


asyncio.run(main())
```

使用 PostgreSQL 时，将上面的 service 替换为 `RunService(runtime=await postgres_runtime(store=store), registry=registry)`。显式执行迁移至 0008 后再启动，存储生命周期覆盖调度器启停。内存存储随进程退出消失。注册工厂应同步、轻量且不产生业务副作用，提交、执行与读取都可能解析工厂。

- `run()` 直接执行。未声明输出编解码器时，成功输出仅随本次调用返回。
- `submit()` 保存可调度 Run 及输入，首次领取才起算期限。调度器按空闲容量轮询，只领取 scheduled 任务，顺序不承诺 FIFO。
- `get_result()` 返回已确认终态对应的 RunResult。未结束或成功但没有保存输出时抛出 RunResultUnavailable。可显式传入匹配的 workflow 读取输出。宿主须先验证访问权限。
- `stop()` 先停派发，等待宽限期后中断在途执行。需要再次启动时创建新调度器。宿主在关闭前自行停止受理新提交。

## 可选 PostgreSQL 存储基础

在本目录用 `python -m pip install ".[postgres]"` 安装驱动。以下示例从环境变量读取连接串，显式迁移默认的 `harness` Schema。首次部署使用专用的空 Schema 和有建表权限的迁移账号。已有 4.1 Schema 可原地升级。

```python
import asyncio
import os

from ai_read_harness.storage.postgres import PostgresStore


async def bootstrap():
    async with PostgresStore.connect(os.environ["HARNESS_POSTGRES_URL"]) as store:
        await store.migrate()
        await store.check_compatibility()
        print(await store.current_version())


if __name__ == "__main__":
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(bootstrap())
```

Windows 上 Psycopg 异步连接需要兼容的事件循环。示例仅为当前 Runner 选择 SelectorEventLoop。已有异步宿主可在兼容的事件循环中使用 `PostgresStore.from_pool(pool, schema="harness")`，由宿主打开和关闭连接池。普通启动只调用 `check_compatibility()`，版本不兼容时停止。不要在每次运行时迁移。

### 持久化直接执行

在兼容的事件循环中调用以下函数。异步装配入口会检查 Schema 版本，不会自动迁移。

```python
from ai_read_harness.assembly import postgres_runtime
from ai_read_harness.run.policy import RunPolicy
from ai_read_harness.run.service import RunService
from ai_read_harness.storage.postgres import PostgresStore


async def execute(dsn, workflow, data):
    async with PostgresStore.connect(dsn) as store:
        runtime = await postgres_runtime(store=store)
        service = RunService(runtime=runtime, policy=RunPolicy(lease_seconds=30))
        result = await service.run(workflow=workflow, input=data)
        return result, await runtime.repository.list_attempts(result.run_id)
```

`lease_seconds=None` 表示采用仓储默认值。内存默认无租约，PostgreSQL 默认 30 秒，Runtime 自动续租。租期与 Run 总期限独立。应用可复用同一个 Store、Runtime 和 RunService 执行多个 Workflow，关闭连接池前先等待运行结束。

重连后用 `service.get(run_id)` 查询生命周期记录。可恢复输入保存在独立快照中，声明 output_codec 后成功输出随 Run 终态保存，重复调用 `run()` 会创建新 Run。AgentRunner 自动保存图断点，跨进程恢复还需要持久化仓储和支持恢复的 Workflow。

### 保存可恢复的输入

升级到迁移 0004 后，在 Workflow 上声明 `input_codec` 即可让 `RunService.run()` 在创建 Run 时原子保存输入。内存仓储支持相同接口，但数据仅保留在当前 Store 中。没有声明编解码器的普通 Workflow 仍接收原 Python 对象，不保存输入。

```python
from pydantic import BaseModel
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.workflows import PydanticInputCodec


class Article(BaseModel):
    title: str


class TitleWorkflow:
    identity = WorkflowIdentity(name="title", version="1")
    input_codec = PydanticInputCodec(Article, version="1")

    async def run(self, input: Article, *, context):
        return input.title
```

自定义编解码器须声明稳定的 `version`，同步实现 `encode(value)` 与 `decode(payload)`。载荷须是能无损往返的 JSON 对象。首次执行也使用解码后的输入。编解码失败会阻止创建 Run。不要在输入中携带凭据、连接或其他进程内资源。

### 在 Runtime 中使用恢复能力

可信宿主可用 `await service.resume(run_id=run_id, workflow=workflow)` 继续已有 Run。传入的 `ResumableWorkflow` 须提供 input_codec 和显式的 `async def resume(self, input, *, context)`。上面的示例只具备输入编解码能力，不能直接接管。恢复不接受替代输入或新期限，也不会抢占有效执行者。

首次领取走 `run`，包括创建后尚未领取就中断的情况。后继 Attempt 只走 `resume`。Workflow 须重新授权并根据有效断点和执行事实选择位置，禁止直接从头重跑。终态不会重开，已完成且无法取回原输出时抛出 RunResultUnavailable。

后继 Attempt 在恢复原输入之后、进入 Workflow.resume 之前处理遗留工具。自定义仓储若提供 bind_tools，也须实现 ToolRecovery.recover_tool_attempts(ownership)，缺少此能力将拒绝续行。内置仓储先把旧 RUNNING 转为 UNKNOWN，再用宿主的 ToolVerifier 在事务外查询回执。核对器应只查询可信事实，不能派发工具。无证据时返回 None，调用仍占名额。核对异常或回执不匹配会阻止进入业务。返回的未核实工具尝试 ID 仅供当前 Attempt 首次遇到同一 UNKNOWN 时复用核对结论，此后可再次查询。独立分支可以继续，依赖未知结果的调用不得盲重试。

Runtime 在调用 Workflow.run 或 Workflow.resume 前读取并校验已保存输入。声明了编解码器却缺少快照、已保存输入却移除编解码器、身份或版本不兼容时，执行中止。普通 Workflow 仍可直接使用原 Python 对象。

使用 AgentRunner 时，首次进入调用 `runner.run`，后继 Attempt 在 Workflow 恢复到 Agent 位置并重新授权后调用 `runner.resume`。两者传入相同的输入、配置、资源范围及匹配的依赖，使用当前 Attempt 的 context。Runner 负责准备 Agent 快照与图断点，无需手工调用下方的 prepare。每个 Run 仅支持一个可恢复 Agent。

只使用最新合法断点，图版本必须一致。已有完整模型决策或已确定的工具结果会被复用。模型请求已标记但没有保存完整响应时，默认抛出 `ModelOutcomeUnknown`。仅当宿主已接受重复计费和不同输出的风险，才在本次 `runner.resume` 入口显式传入 `allow_regeneration=True`。异常若逃出 Workflow，Run 可能已失败，不能重开。该选项不允许重试结果未知的工具。

ReAct 在恢复时核对已保存的工具反馈，交付结果前再次核对完整轮次。实际执行的调用必须有匹配的已结算记录。派发前拒绝的调用应当没有执行记录，且拒绝原因须能从当前授权视图和参数复核。缺少证据时禁止补做调用。工具记录和断点应共同保留。严格 Token 预算下，用量未知或超限的状态不能作为正常答案交付。

以下为底层恢复接口。宿主为同一个 Runtime 创建 `RecoveryFactory`，注入需要恢复能力的 Workflow。以下辅助函数在可恢复 Workflow 的 run 或 resume 方法内调用，context 必须是当前 WorkflowContext。进入 Agent 前由宿主重新授权并按当前资源、工具视图及依赖生成 identity。

```python
from ai_read_harness.runtime.recovery import RecoveryFactory


async def prepare(factory: RecoveryFactory, context, config, identity):
    workflow = await factory.workflow_checkpoints(context=context)
    agent = await factory.prepare_agent(
        context=context, config=config, identity=identity
    )
    return await workflow.load(), await agent.checkpoints.load(), agent.materials
```

使用 `factory = RecoveryFactory(runtime=runtime)` 完成装配。两个断点句柄已固定作用域，调用 load、commit 和 get_commit 时省略 scope。把 agent.materials 传给 ContextPipeline.build 的 material_recovery 参数。独立 Context 可使用 `await factory.standalone_materials(context=context)`。

首次 Attempt 可直接建立 Agent 基础快照。若需要在建立快照前中断后仍能接管，可信 Workflow 在首次 Attempt 提交明确表示“尚未进入 Agent”的 Workflow 断点后，使用提交返回的 position 和当前授权身份登记证据。

```python
await factory.record_before_agent(context=context, position=position, identity=identity)
```

后继 Attempt 先恢复 Workflow 位置并重新授权，再调用 prepare_agent。仅当位置和七分区身份仍一致、无 Agent 断点及提交记录、无工具调用或持久化材料时，才能消费证据并首次建立快照。首轮未成功登记、登记后继续推进 Workflow 位置、消费后快照丢失均不能凭空重建。当前材料存储不区分来源，独立 Context 留下的材料也会阻止使用此证据。PostgreSQL 须显式迁移到当前版本（含 0007、0008），历史 Run 不补造证据。

句柄仅在当前 Workflow 调用及其存活期间的子任务中有效。每次接管重新取得句柄。Runtime 不解析断点内容，也不会自行选择图入口。下文的仓储示例仅供可信宿主使用。

### 保存与核对断点

迁移 0005 为每个 Run 提供独立的 Workflow 与 Agent 断点序列。可信宿主先保存对应的输入或 Agent 恢复快照，再用当前执行权取得仓储。以下示例提交一个由工作流定义的 JSON 恢复位置。

```python
from uuid import uuid4
from ai_read_harness.checkpoints import CheckpointPayload, CheckpointScope


async def save_position(runs, ownership):
    checkpoints = runs.bind_checkpoints(ownership)
    scope = CheckpointScope.WORKFLOW
    current = await checkpoints.load(scope)
    commit_id = uuid4()
    expected = current.ref.revision if current else None
    payload = CheckpointPayload(
        format="workflow-json", version="1", data=b'{"stage":"prepared"}'
    )
    return await checkpoints.commit(
        scope, commit_id=commit_id, expected_revision=expected, payload=payload
    )
```

示例展示一次新提交。实际使用时应在基于旧状态计算新位置前取得预期版本。调用方保留这次请求的 UUID、预期版本和原始载荷。响应丢失时使用 `await checkpoints.get_commit(scope, commit_id=commit_id)` 核对，或在有效执行权下重交完全相同的请求。不要重新生成 UUID 或自动推进预期版本。重复请求返回原引用，最新位置以 `load()` 为准。接管后须用新执行权重新绑定。

仓储只校验归属、版本、提交记录和字节完整性。适配器须校验格式、版本及内容语义，只使用可信的安全解码器。禁止 pickle。断点不代表实时进度，提交成功也不会自动执行后续步骤。

### 恢复上下文材料

迁移 0006 增加 `material_snapshots`。内存与 PostgreSQL 仓储使用相同入口。可信宿主保存 Agent 恢复快照后，使用本次 Attempt 的执行权和 ContextCall 绑定句柄。接管后重新绑定。

```python
materials = repository.bind_material_recovery(ownership, context=call.run)
result = await pipeline.build(
    call, count_input_tokens=count_input_tokens,
    ensure_active=ensure_active, material_recovery=materials,
)
```

独立于 Agent 的 ContextCollector 可显式绑定 `agent=False`。仓储句柄仅交给可信协调层。Provider 通过 `ProviderSpec` 声明材料策略。

- `SNAPSHOT` 保存完整编码结果，并发时使用首次确认的内容。
- `VERSIONED` 通过 `provide_versioned` 返回材料及稳定引用，恢复时 `restore_versioned` 按原引用读取。找不到版本时抛出 `RecoveryResourceMissing`，禁止改读最新版。
- `REFRESH` 每次重新获取，访问控制由数据源负责。

前两种模式都需要稳定的输入指纹、确定性 JSON 编解码器，以及带版本的授权器或显式的 `public_material=True`。授权器的异步 `authorize(call, inputs, key)` 成功时返回 None，拒绝时抛出 PermissionError。引用仅包含定位所需的数据，避免写入凭据或正文。

### 持久化工具与核对

升级到迁移 0003 后，`AgentExecutionFactory` 自动绑定当前 Attempt 的工具仓储。工具调用仍须经过 `execute_tool()`，只接受明确声明为 PURE 或 READ_ONLY 的绑定。写入型和效果未知的工具在登记前被拒绝。每个 Run 首次绑定后固定并发上限（1 至 3），RUNNING 和 UNKNOWN 都占用名额。

宿主可在 `PostgresStore.connect(dsn, tool_verifier=verify)` 或 `PostgresStore.from_pool(pool, tool_verifier=verify)` 注入异步核对器。核对器接收独立的 ToolExecution 快照，在事务外查验可信回执。无法确认原操作已结束及其结果时返回 None。能确认时返回绑定原 attempt_id 的 ToolResolution。不得通过再次调用原工具获取证据。

对于已终止且没有后继 Attempt 的 Run，可信宿主可以独立核对遗留调用。

```python
from ai_read_harness.tools import ToolOutcomeUnknown


async def reconcile_closed_run(store, run_id):
    admin = store.management_repository().terminal_tools()
    unresolved = []
    for item in await admin.list_unresolved(run_id):
        try:
            await admin.reconcile_terminal_tool(run_id, item.record.call_id)
        except ToolOutcomeUnknown:
            unresolved.append(item.record.call_id)
    return unresolved
```

管理句柄仅供宿主使用。终态核对只接受成功或失败证据，不允许重试，不改变 Run 终态和 Attempt 历史。没有证据时保留 UNKNOWN。核对器应只读取外部事实，允许多次查询。工具有效参数及可复用结果会存入数据库，请勿将密钥或未脱敏诊断文本写入这些字段。

## 选择入口

- [普通 Workflow](examples/direct_workflow.py) 使用 `RunService.in_memory()`。适合只需要运行、取消和查询的异步任务。
- [ReAct Workflow](examples/direct_agent.py) 通过以下方式让服务和执行工厂共享同一 Runtime。Workflow 将任务交给 AgentRunner，后者为当前 Attempt 装配工具视图、执行器和图。

```python
from ai_read_harness.agent import AgentRunner
from ai_read_harness.agent.strategies.react import REACT
from ai_read_harness.assembly import memory_runtime
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime.execution import AgentExecutionFactory

runtime = memory_runtime()
service = RunService(runtime=runtime)
factory = AgentExecutionFactory(runtime=runtime)
runner = AgentRunner(graph=REACT, host=factory)
```

示例由 ContextPipeline 构建请求，使用内存断点，只演示首次运行。每个内存 Runtime 使用独立存储，仅限单进程、单事件循环。当前内存和 PostgreSQL 模式均只派发明确声明为 PURE 或 READ_ONLY 的工具。宿主负责如实声明工具行为。
