from typing import Annotated

from pydantic import Field

from ai_read_harness.contracts import Contract
from ai_read_harness.run.models import TimeoutSeconds


class SchedulerConfig(Contract):
    max_concurrency: Annotated[int, Field(gt=0)] = 4
    poll_interval_seconds: TimeoutSeconds = 1.0
    shutdown_grace_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 10.0
