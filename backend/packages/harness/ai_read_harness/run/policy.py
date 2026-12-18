"""Host limits resolved before a Run is accepted."""

from datetime import UTC, datetime
from typing import Self

from pydantic import model_validator

from ai_read_harness.contracts import Contract

from .exceptions import RunPolicyViolation
from .models import RunOptions, TimeoutSeconds, run_deadline_at


class RunPolicy(Contract):
    # None delegates to the store default (memory: no lease, PostgreSQL: 30s).
    lease_seconds: TimeoutSeconds | None = None
    default_timeout_seconds: TimeoutSeconds | None = 300.0
    max_timeout_seconds: TimeoutSeconds | None = None
    allow_unlimited: bool = True

    @model_validator(mode="after")
    def validate_default(self) -> Self:
        if self.lease_seconds is not None:
            run_deadline_at(datetime.now(UTC), self.lease_seconds)
        default = self.default_timeout_seconds
        if default is None:
            if not self.allow_unlimited:
                raise ValueError("The default cannot be unlimited under this policy")
        elif (
            self.max_timeout_seconds is not None and default > self.max_timeout_seconds
        ):
            raise ValueError("Default Run timeout exceeds the finite limit")
        return self


def resolve_run_timeout(policy: RunPolicy, options: RunOptions) -> float | None:
    """A finite cap and permission for unlimited execution are independent."""
    timeout = (
        policy.default_timeout_seconds
        if options.inherits_timeout
        else options.timeout_seconds
    )
    if timeout is None:
        if not policy.allow_unlimited:
            raise RunPolicyViolation("Unlimited execution is disabled")
    elif (
        policy.max_timeout_seconds is not None and timeout > policy.max_timeout_seconds
    ):
        raise RunPolicyViolation("Requested Run timeout exceeds the finite limit")
    return timeout
