# Harness 进程内直接执行

需要 Python 3.11 或更高版本。进入本目录，在选定的虚拟环境中安装包并运行两个离线示例。首次安装依赖可能需要访问包索引。

```powershell
python -m pip install .
python examples/direct_workflow.py
python examples/direct_agent.py
```

两个示例都输出 `words=3`，输入是 `Hello from Harness`。运行时无需 API 密钥、数据库或消息队列。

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

重连后用 `service.get(run_id)` 查询生命周期记录。业务输入和输出不保存在 Run 表中，重复调用 `run()` 不会恢复旧 Run。图断点另行接入。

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

Runtime 在调用 Workflow.run 或 Workflow.resume 前读取并校验已保存输入。声明了编解码器却缺少快照、已保存输入却移除编解码器、身份或版本不兼容时，执行中止。普通 Workflow 仍可直接使用原 Python 对象。

宿主为同一个 Runtime 创建 `RecoveryFactory`，注入需要恢复能力的 Workflow。以下辅助函数在可恢复 Workflow 的 run 或 resume 方法内调用，context 必须是当前 WorkflowContext。进入 Agent 前由宿主重新授权并按当前资源、工具视图及依赖生成 identity。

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

后继 Attempt 先恢复 Workflow 位置并重新授权，再调用 prepare_agent。仅当位置和七分区身份仍一致、无 Agent 断点及提交记录、无工具调用或持久化材料时，才能消费证据并首次建立快照。首轮未成功登记、登记后继续推进 Workflow 位置、消费后快照丢失均不能凭空重建。当前材料存储不区分来源，独立 Context 留下的材料也会阻止使用此证据。PostgreSQL 须显式执行迁移 0007，历史 Run 不补造证据。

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
- [模型与工具 Workflow](examples/direct_agent.py) 通过以下方式让服务和执行工厂共享同一 Runtime。工厂在 Workflow 内按当前上下文创建执行句柄。每次执行都重新构建工具视图与执行器。

```python
from ai_read_harness.assembly import memory_runtime
from ai_read_harness.run.service import RunService
from ai_read_harness.runtime.execution import AgentExecutionFactory

runtime = memory_runtime()
service = RunService(runtime=runtime)
factory = AgentExecutionFactory(runtime=runtime)
```

模型示例使用确定性的本地适配器，固定执行两次模型调用和一次纯计算工具调用。它演示宿主装配，未包含通用 Agent 编排、上下文预算管理或断点恢复。内存模式只允许明确声明为 PURE 或 READ_ONLY 的工具。宿主负责如实声明工具行为。每个内存 Runtime 使用独立存储，仅限单进程、单事件循环。
