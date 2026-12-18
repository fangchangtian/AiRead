from dataclasses import replace

import pytest
from ai_read_harness.tools.contracts import ToolCall
from ai_read_harness.models import ModelMessage, ModelRequest
from ai_read_harness.run.context import RunContext
from ai_read_harness.tools import (
    DuplicateTool,
    InvalidToolDefinition,
    ToolBinding,
    ToolNotAvailable,
    ToolRegistry,
    ToolSchemaViolation,
)


async def local_lookup(call, context):
    return {"term": call.arguments["term"], "run_id": context.run_id}


def lookup(**overrides):
    fields = {
        "source": "local",
        "name": "lookup",
        "description": "Look up a term",
        "input_schema": {
            "type": "object",
            "properties": {"term": {"type": "string"}},
            "required": ["term"],
            "additionalProperties": False,
        },
        "handler": local_lookup,
    }
    return ToolBinding(**(fields | overrides))


def run_context(run_id="parent"):
    return RunContext(run_id=run_id, attempt=1, deadline=None)


async def test_local_and_injected_remote_bindings_share_model_request_and_resolution():
    class RemoteLookup:
        def __init__(self):
            self.calls = []

        async def __call__(self, call, context):
            self.calls.append(("catalog.lookup-v1", call.call_id, call.arguments, context.run_id))
            return "remote result"

    remote = RemoteLookup()
    registry = ToolRegistry()
    registry.register(lookup(source="remote", handler=remote, output_schema={"type": "string"}),
                      lookup(retry_safe=True))
    view = registry.view(run_context(), allowed_names=["remote__lookup", "local__lookup"])
    request=ModelRequest(model="test-model",messages=(ModelMessage(role="user",content="alpha"),),max_output_tokens=32,tools=view.model_tools())
    assert [tool.name for tool in request.tools] == ["local__lookup", "remote__lookup"]
    assert all(tool.input_schema == lookup().input_schema for tool in request.tools)

    outputs = []
    retry_policies = []
    for tool in request.tools:
        binding = view.resolve(tool.name)
        call = ToolCall(call_id=f"call-{tool.name}", name=tool.name, arguments={"term": "alpha"},
                        retry_safe=binding.retry_safe)
        binding.validate_arguments(call.arguments)
        output = await binding.handler(call, view.context)
        binding.validate_output(output)
        outputs.append(output)
        retry_policies.append(call.retry_safe)

    assert outputs == [{"term": "alpha", "run_id": "parent"}, "remote result"]
    assert retry_policies == [True, False]
    assert remote.calls == [("catalog.lookup-v1", "call-remote__lookup", {"term": "alpha"}, "parent")]


def test_parent_child_and_empty_allowlists_are_isolated():
    registry = ToolRegistry()
    registry.register(lookup(), lookup(source="remote"))
    parent = registry.view(run_context(), allowed_names=["remote__lookup", "local__lookup"])
    child = registry.view(run_context("child"), allowed_names=["remote__lookup", "remote__lookup"])
    empty = registry.view(run_context("empty"), allowed_names=[])
    assert parent.context.run_id == "parent" and child.context.run_id == "child"
    assert parent.resolve("local__lookup").handler is local_lookup
    assert [tool.name for tool in child.model_tools()] == ["remote__lookup"]
    assert empty.model_tools() == ()
    for name in ("local__lookup", "missing__lookup"):
        with pytest.raises(ToolNotAvailable, match="not available in this run"):
            child.resolve(name)
    with pytest.raises(ToolNotAvailable, match="not registered"):
        registry.view(run_context(), allowed_names=["missing__lookup"])


def test_existing_view_survives_config_reload_and_schema_edits():
    initial = lookup(output_schema={"type": "string"})
    registry = ToolRegistry()
    registry.register(initial)
    view = registry.view(run_context(), allowed_names=[initial.public_name])

    initial.input_schema["properties"]["term"]["type"] = "number"
    view.model_tools()[0].input_schema["properties"]["term"]["type"] = "boolean"
    resolved = view.resolve(initial.public_name)
    resolved.input_schema["properties"]["term"]["type"] = "integer"
    resolved.output_schema["type"] = "array"
    assert view.resolve(initial.public_name).output_schema == {"type": "string"}
    view.resolve(initial.public_name).validate_arguments({"term": "alpha"})
    assert view.model_tools()[0].input_schema["properties"]["term"]["type"] == "string"

    registry.register(lookup(source="new"))
    later = registry.view(run_context(), allowed_names=["local__lookup", "new__lookup"])
    assert [tool.name for tool in later.model_tools()] == ["local__lookup", "new__lookup"]
    with pytest.raises(ToolNotAvailable):
        view.resolve("new__lookup")

    async def updated_lookup(call, context):
        return "updated"

    refreshed = ToolRegistry()
    refreshed.register(replace(initial, handler=updated_lookup))
    assert refreshed.view(run_context(), allowed_names=[initial.public_name]).resolve(initial.public_name).handler is (
        updated_lookup
    )
    assert view.resolve(initial.public_name).handler is local_lookup


def test_duplicate_public_name_rejects_whole_batch():
    registry = ToolRegistry()
    with pytest.raises(DuplicateTool, match="local__lookup"):
        registry.register(lookup(), lookup(description="Duplicate"))
    registry.register(lookup())
    with pytest.raises(DuplicateTool, match="local__lookup"):
        registry.register(lookup(source="remote"), lookup())
    with pytest.raises(ToolNotAvailable):
        registry.view(run_context(), allowed_names=["remote__lookup"])
    assert registry.view(run_context(), allowed_names=["local__lookup"]).model_tools()[0].description == "Look up a term"


@pytest.mark.parametrize(("overrides", "error"), [
    ({"source": "external.service"}, "source or name"),
    ({"name": "external__lookup"}, "source or name"),
    ({"name": "a" * 58}, "at most 64"),
    ({"description": " "}, "description"),
    ({"handler": lambda call, context: None}, "async handler"),
    ({"retry_safe": 1}, "boolean retry"),
    ({"input_schema": {"type": "array"}}, "type 'object'"),
    ({"input_schema": {"type": "object", "required": "term"}}, "Invalid input schema"),
    ({"input_schema": {"type": "object", "examples": [float("nan")]}}, "Invalid input schema"),
    ({"output_schema": {"type": "not-a-type"}}, "Invalid output schema"),
    ({"output_schema": {"$schema": "http://json-schema.org/draft-07/schema#"}}, "Draft 2020-12"),
])
def test_illegal_tool_definitions_are_rejected(overrides, error):
    with pytest.raises(InvalidToolDefinition, match=error):
        ToolRegistry().register(lookup(**overrides))


def test_schema_validation_accepts_local_refs_and_rejects_missing_or_non_json_values():
    binding = lookup(input_schema={
        "type": "object", "$defs": {"term": {"type": "string"}},
        "properties": {"term": {"$ref": "#/$defs/term"}}, "required": ["term"],
    }, output_schema={"type": "array", "items": {"type": "string"}})
    registry = ToolRegistry()
    registry.register(binding)
    resolved = registry.view(run_context(), allowed_names=[binding.public_name]).resolve(binding.public_name)
    resolved.validate_arguments({"term": "alpha"})
    resolved.validate_output(["alpha"])
    for arguments in ({}, {"term": 5}):
        with pytest.raises(ToolSchemaViolation, match="arguments"):
            resolved.validate_arguments(arguments)
    with pytest.raises(ToolSchemaViolation, match="output"):
        resolved.validate_output({"wrong": "shape"})
    with pytest.raises(ToolSchemaViolation, match="output"):
        lookup().validate_output({"score": float("nan")})


def test_outside_schema_references_have_no_loader():
    binding = lookup(input_schema={"type": "object", "$ref": "https://example.invalid/schema"})
    registry = ToolRegistry()
    registry.register(binding)
    resolved = registry.view(run_context(), allowed_names=[binding.public_name]).resolve(binding.public_name)
    with pytest.raises(InvalidToolDefinition, match="Unresolvable schema reference"):
        resolved.validate_arguments({})
