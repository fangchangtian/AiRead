from ai_read_harness.contracts import Contract
from ai_read_harness.run.models import TimeoutSeconds


class RuntimeConfig(Contract):
    control_poll_seconds: TimeoutSeconds = 1.0
    ownership_uncertainty_timeout_seconds: TimeoutSeconds = 5.0
    cleanup_timeout_seconds: TimeoutSeconds = 5.0
