import asyncio

from ai_read_harness.run.exceptions import RunOwnershipLost, RunRepositoryUnavailable
from ai_read_harness.run.repository import RunChangeNotifier

from .cancellation import bounded, WaitExpired
from .control import AttemptControl


async def monitor(control: AttemptControl) -> None:
    repository = control.repository
    version = 0
    notifier = repository if isinstance(repository, RunChangeNotifier) else None
    while not control.stopped.done():
        wake = control.loop.time() + control.config.control_poll_seconds
        if control.renew_at is not None:
            wake = min(wake, control.renew_at)
        if notifier is not None:
            try:
                version = await bounded(
                    notifier.wait_for_change(control.owner.run_id, after=version),
                    wake,
                )
            except WaitExpired:
                pass
            except RunRepositoryUnavailable:
                # Notifications are optional. The authority check below is mandatory.
                notifier = None
        else:
            await asyncio.sleep(max(0, wake - control.loop.time()))
        await control.ensure_active()


async def maintain_lease(control: AttemptControl, deadline: float) -> None:
    """Keep a live grant during a slow terminal write, within the same cleanup budget."""
    seconds = control.lease_seconds
    wake = control.renew_at
    if seconds is None or wake is None:
        return
    while wake < deadline:
        await asyncio.sleep(max(0, wake - control.loop.time()))
        before = control.loop.time()
        try:
            await bounded(
                control.repository.renew(control.owner, lease_seconds=seconds), deadline
            )
        except (RunOwnershipLost, WaitExpired):
            return
        except RunRepositoryUnavailable:
            # A fenced write still determines whether the terminal record was committed.
            pass
        wake = before + seconds / 3
