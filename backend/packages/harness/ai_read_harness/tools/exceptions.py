from ai_read_harness.exceptions import RunControlError, StorageError, ToolError


class ToolClaimUnconfirmed(RunControlError, StorageError):
    """No caller may dispatch or wait forever on an unacknowledged claim."""

    code = "TOOL_CLAIM_UNCONFIRMED"


class ToolSettlementUnconfirmed(RunControlError, StorageError):
    """Stop the Attempt when no owner can confirm how a claimed call ended."""

    code = "TOOL_SETTLEMENT_UNCONFIRMED"


class ToolExecutionConflict(ToolError):
    code = "TOOL_EXECUTION_CONFLICT"


class ToolCallCancelled(ToolError):
    """A previously cancelled logical call cannot be replayed."""

    code = "TOOL_CALL_CANCELLED"


class ToolOutcomeUnknown(ToolError):
    code = "TOOL_OUTCOME_UNKNOWN"

    def __init__(self, message: str = "Tool outcome is unknown", *, call_id: str | None = None) -> None:
        super().__init__(message)
        self.call_id = call_id
