from ai_read_harness.exceptions import (
    ConfigurationError,
    ExecutionError,
    RunControlError,
    StorageError,
)


class InvalidRunTransition(ExecutionError):
    code = "INVALID_RUN_TRANSITION"


class RunOwnershipLost(RunControlError):
    code = "RUN_OWNERSHIP_LOST"


class RunCancellationRequested(RunControlError):
    code = "RUN_CANCELLATION_REQUESTED"


class RunResultUnavailable(ExecutionError):
    """A confirmed completion lacks the original Workflow output."""

    code = "RUN_RESULT_UNAVAILABLE"


class RunAlreadyExists(ExecutionError):
    code = "RUN_ALREADY_EXISTS"


class RunNotFound(ExecutionError):
    code = "RUN_NOT_FOUND"


class RunRepositoryError(StorageError):
    code = "RUN_REPOSITORY_ERROR"


class RunRepositoryUnavailable(RunRepositoryError):
    """The current state of the authority cannot be established."""

    code = "RUN_REPOSITORY_UNAVAILABLE"


class RunPolicyViolation(ConfigurationError):
    code = "RUN_POLICY_VIOLATION"
