"""Only host-provided factories can construct a scheduled Workflow."""

from collections.abc import Callable
from inspect import iscoroutinefunction

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.exceptions import ConfigurationError
from ai_read_harness.workflows import ScheduledWorkflow


class WorkflowRegistry:
    def __init__(self) -> None:
        self._factories: dict[WorkflowIdentity, Callable[[], ScheduledWorkflow]] = {}

    def register(
        self, *, identity: WorkflowIdentity, factory: Callable[[], ScheduledWorkflow]
    ) -> None:
        if (
            identity in self._factories
            or not callable(factory)
            or iscoroutinefunction(factory)
        ):
            raise ConfigurationError(
                "Expected a unique Workflow identity and synchronous factory"
            )
        self._factories[identity] = factory

    def resolve(self, identity: WorkflowIdentity) -> ScheduledWorkflow:
        factory = self._factories.get(identity)
        if factory is None:
            raise ConfigurationError("Unregistered Workflow identity")
        workflow = factory()
        identity.require_compatible(workflow.identity)
        for name in ("run", "resume"):
            if not iscoroutinefunction(getattr(workflow, name, None)):
                raise ConfigurationError(
                    "Scheduled Workflows require async run and resume"
                )
        for name in ("input_codec", "output_codec"):
            codec = getattr(workflow, name, None)
            if not getattr(codec, "version", None) or not all(
                callable(getattr(codec, method, None))
                for method in ("encode", "decode")
            ):
                raise ConfigurationError(
                    "Scheduled Workflows require input and output codecs"
                )
        return workflow
