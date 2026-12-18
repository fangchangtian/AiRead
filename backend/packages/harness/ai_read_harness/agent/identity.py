from typing import Literal

from ai_read_harness.context.builder import ContextBuilder, ContextIdentity
from ai_read_harness.contracts import Contract, Identifier, JSONObject
from ai_read_harness.models import ModelBehavior, ModelCapabilities, ModelSettings
from ai_read_harness.tools.registry import ToolView

from .config import AgentConfig
from .context import authorized_tools
from .input import AgentInput
from .state import input_fingerprint


class PolicyIdentity(Contract):
    name: Identifier
    version: Identifier
    configuration: JSONObject


class InputIdentity(Contract):
    initial: AgentInput
    resource_scope: JSONObject


class ModelIdentity(Contract):
    behavior: ModelBehavior
    settings: ModelSettings
    context_window: int | None
    max_output_tokens: int | None
    supports_tools: bool | None


class GraphIdentity(Contract):
    name: Identifier
    version: Identifier


class RecoveryIdentity(Contract):
    identity_version: Literal[2] = 2
    input: InputIdentity
    config: JSONObject
    model: ModelIdentity
    context: ContextIdentity
    tools: JSONObject
    graph: GraphIdentity
    policies: tuple[PolicyIdentity, ...]


def build_input_identity(
    *,
    config: AgentConfig,
    input: AgentInput,
    view: ToolView,
    context_builder: ContextBuilder,
    graph_name: str,
    graph_version: str,
    behavior: ModelBehavior,
    capabilities: ModelCapabilities,
    resource_scope: JSONObject,
    policies=(),
) -> RecoveryIdentity:
    tools = {}
    for tool in authorized_tools(config, view):
        binding = view.resolve(tool.name)
        assert (
            binding.retry_policy is not None
        )  # Normalized by ToolBinding.__post_init__.
        tools[tool.name] = {
            "description": tool.description,
            "version": binding.version,
            "input_schema": tool.input_schema,
            "output_schema": binding.output_schema,
            "output_projection": list(binding.context_output_fields),
            "timeout_seconds": float(
                binding.timeout_seconds or config.default_tool_timeout_seconds
            ),
            "retry_policy": binding.retry_policy.value,
            "effect": binding.effect.value,
        }
    return RecoveryIdentity(
        input=InputIdentity(initial=input, resource_scope=resource_scope),
        config=config.model_dump(mode="json", exclude={"model_settings"}),
        model=ModelIdentity(
            behavior=behavior,
            settings=config.model_settings,
            **capabilities.model_dump(exclude={"supports_streaming"}),
        ),
        tools=tools,
        context=context_builder.recovery_identity(),
        graph=GraphIdentity(name=graph_name, version=graph_version),
        policies=tuple(policies),
    ).model_copy(deep=True)


def identity_digests(identity: RecoveryIdentity):
    return {
        k: input_fingerprint({k: v})
        for k, v in identity.model_dump(mode="json").items()
        if k != "identity_version"
    }
