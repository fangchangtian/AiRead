from ai_read_harness.exceptions import CheckpointError


class InvalidCheckpoint(CheckpointError):
    code = "INVALID_RUN_CHECKPOINT"


class CheckpointConflict(CheckpointError):
    code = "CHECKPOINT_CONFLICT"


class RecoveryIncompatible(CheckpointError):
    code = "RECOVERY_INCOMPATIBLE"


class RecoveryResourceMissing(CheckpointError):
    code = "RECOVERY_RESOURCE_MISSING"
