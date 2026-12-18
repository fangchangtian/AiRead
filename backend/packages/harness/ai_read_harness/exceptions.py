"""Errors shared by Harness components and their adapters."""


class HarnessError(Exception):
    code = "HARNESS_ERROR"


class ConfigurationError(HarnessError):
    code = "CONFIGURATION_ERROR"


class ExecutionError(HarnessError):
    code = "EXECUTION_ERROR"


class RunControlError(ExecutionError):
    """Propagate to the run boundary before applying local retries or fallback."""


class ExecutionTimeoutError(RunControlError, TimeoutError):
    code = "EXECUTION_TIMEOUT"


class ContextError(HarnessError):
    code = "CONTEXT_ERROR"


class TokenLimitExceeded(ContextError):
    code = "TOKEN_LIMIT_EXCEEDED"


class ModelError(HarnessError):
    code = "MODEL_ERROR"


class StorageError(HarnessError):
    code = "STORAGE_ERROR"


class CheckpointError(StorageError):
    code = "CHECKPOINT_ERROR"


class ToolError(HarnessError):
    code = "TOOL_ERROR"


class ToolExecutionError(ToolError):
    code = "TOOL_EXECUTION_ERROR"
