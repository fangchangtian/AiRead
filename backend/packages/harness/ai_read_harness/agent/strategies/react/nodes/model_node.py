"""Build a temporary projection and return one complete model decision."""

from dataclasses import replace
from time import perf_counter
from uuid import uuid4

from langgraph.runtime import Runtime

from ai_read_harness.agent.context import (
    build_context_call,
    check_prepared_request,
    rejection_reason,
)
from ai_read_harness.agent.receipts import record_request
from ai_read_harness.agent.graph import AgentRuntimeContext
from ai_read_harness.agent.progress import degradation_reason, stalled_turns
from ai_read_harness.agent.state import AgentState, ModelDecision
from ai_read_harness.agent.stopping import AgentStopReason, check_after_model
from ai_read_harness.context import ContextBuildRejected
from ai_read_harness.models import FinishReason, reported_token_total
from ai_read_harness.observability.observer import emit, model_step


async def model_node(state: AgentState, runtime: Runtime[AgentRuntimeContext]) -> dict:

    # ==========================================================
    # 阶段一：获取运行时依赖与检查运行状态
    # ==========================================================

    # 从 LangGraph Runtime 中获取 Agent 运行时上下文
    ctx = runtime.context

    # 获取模块依赖、Agent 配置和执行控制器
    deps, config, execution = ctx.dependencies, ctx.config, ctx.execution

    # 确认当前 Run 仍然允许继续执行
    await execution.ensure_active()


    # ==========================================================
    # 阶段二：构建上下文调用参数
    # ==========================================================

    # 收集上下文构建所需要的输入、状态、配置、工具和模型能力
    # 此处仅准备构建参数，尚未生成最终的模型请求
    call = build_context_call(
        input=ctx.input,
        config=config,
        state=state,
        run=execution.context,
        view=ctx.tool_view,
        capabilities=deps.model.capabilities(config.model_settings.model),
        progress=deps.progress,
    )

    # 如果当前状态不满足继续执行的条件，则提前停止 Agent
    if isinstance(call, AgentStopReason):
        return {"stop_reason": call}

    degrade = degradation_reason(state, config.limits, deps.progress)
    if degrade is not None:
        emit(
            "agent_degraded",
            reason=degrade.value,
            step=call.step,
            stalled_turns=stalled_turns(state, deps.progress),
        )


    # ==========================================================
    # 阶段三：构建模型上下文与临时模型请求
    # ==========================================================

    # 记录上下文构建的开始时间
    started = perf_counter()

    # 发布上下文构建开始事件
    emit("context_started", step=call.step)

    # 调用 Context Builder，构建本轮模型调用所需的完整请求
    prepared = await deps.context_builder.build(
        call,

        # 注入模型输入 Token 统计能力
        count_input_tokens=deps.model.count_input_tokens,

        # 注入运行状态检查能力
        ensure_active=execution.ensure_active,

        # 注入上下文材料恢复能力
        material_recovery=ctx.materials,
    )

    # 对成功构建的模型请求进行深拷贝，获得独立的数据所有权
    # 防止 Context Builder 持有原始请求引用并在后续异步执行中修改数据
    # replace 创建新的外层 dataclass 对象，深拷贝仅针对 request
    if not isinstance(prepared, ContextBuildRejected):
        prepared = replace(
            prepared,
            request=prepared.request.model_copy(deep=True)
        )

    # 上下文构建属于异步操作，完成后重新检查 Run 的有效性
    await execution.ensure_active()

    # 处理上下文构建被拒绝的情况
    if isinstance(prepared, ContextBuildRejected):
        emit("context_rejected", step=call.step, started=started)

        # 将上下文构建拒绝原因转换为 Agent 停止原因
        return {"stop_reason": rejection_reason(prepared)}

    # 发布上下文构建完成事件
    emit("context_completed", step=call.step, started=started)


    # ==========================================================
    # 阶段四：模型调用前的请求校验
    # ==========================================================

    # 对构建完成的模型请求进行最终校验
    # 结合 Agent 配置、执行状态、工具视图、模型能力及预算信息，
    # 判断当前请求是否允许进入模型执行阶段
    reason = await check_prepared_request(
        prepared=prepared,
        call=call,
        config=config,
        state=state,
        view=ctx.tool_view,
        model=deps.model,
        checks=deps.checks,
        estimated_margin=prepared.budget.estimated_margin,
        progress=deps.progress,
    )

    # 如果请求未通过校验，则停止执行，不调用模型
    if reason:
        return {"stop_reason": reason}


    # ==========================================================
    # 阶段五：执行模型调用
    # ==========================================================

    # 如果启用了请求记录功能，则提前保存一份独立的请求快照
    # 防止模型调用过程中对请求对象的修改影响后续记录
    receipt_request = (
        prepared.request.model_copy(deep=True)
        if deps.receipts is not None
        else None
    )

    # 执行模型调用前的运行时准备操作
    await ctx.begin_model()

    # 将模型调用关联到当前执行步骤，提供可观测性支持
    with model_step(call.step):

        # 通过 Execution 在受控的运行环境中调用 Model Adapter
        response = await execution.invoke_model(
            deps.model,
            prepared.request,

            # 设置本次模型调用的超时时间
            timeout_seconds=config.model_timeout_seconds,

            # 注入模型文本输出回调
            on_text=ctx.on_text,
        )


    # ==========================================================
    # 阶段六：记录模型请求与统计资源消耗
    # ==========================================================

    # 模型正常返回后，保存本次模型调用的请求记录
    # 用于请求追溯、上下文分析和问题排查
    if receipt_request is not None:
        await record_request(
            ctx.materials,
            call.step,
            deps.receipts,
            receipt_request
        )

    # 获取模型报告的本次 Token 总消耗
    tokens = reported_token_total(response.usage)

    # 构建本次模型调用产生的资源消耗状态更新
    usage = dict(

        # 更新当前模型执行步数
        steps=call.step,

        # 累加模型已报告的 Token 消耗
        reported_tokens=state["reported_tokens"] + (tokens or 0),

        # 统计未能获取 Token 消耗信息的模型调用次数
        unknown_usage_steps=(
            state["unknown_usage_steps"] + int(tokens is None)
        ),
    )


    # ==========================================================
    # 阶段七：模型调用后的停止条件检查
    # ==========================================================

    # 根据实际资源消耗、Agent 运行限制和模型结束原因，
    # 判断 Agent 是否仍然允许继续执行
    reason = check_after_model(
        limits=config.limits,
        finish_reason=response.finish_reason,
        **usage
    )
    if (
        degrade is not None
        and response.finish_reason is FinishReason.TOOL_CALLS
        and reason in (None, AgentStopReason.STEP_LIMIT)
    ):
        reason = AgentStopReason.FALLBACK_FAILED

    # 如果触发停止条件，则返回资源消耗信息和停止原因
    if reason:
        return {**usage, "stop_reason": reason}


    # ==========================================================
    # 阶段八：处理模型响应与生成 State 更新
    # ==========================================================

    # 情况一：模型正常结束生成，返回最终答案
    if response.finish_reason is FinishReason.STOP:
        return {
            **usage,
            "answer": response.message.content
        }

    if degrade is not None:
        return {**usage, "stop_reason": AgentStopReason.FALLBACK_FAILED}

    # 情况二：模型未正常结束生成，且未触发停止条件
    # 将模型响应封装为完整的 ModelDecision，交给后续节点处理
    decision = ModelDecision(

        # 为本次模型决策生成唯一标识
        decision_id=uuid4().hex,

        # 保存模型响应消息的独立副本
        message=response.message.model_copy(deep=True),

        # 记录当前工具视图提供的模型工具定义
        available_tools=ctx.tool_view.model_tools(),
    )

    # 返回资源消耗信息与模型决策
    # 由 LangGraph 将返回结果合并到 AgentState 中
    return {**usage, "decision": decision}