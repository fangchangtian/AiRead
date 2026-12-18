"""worker 进程入口：python -m app.worker。"""

import asyncio
import sys

from app.core.settings import settings
from app.bootstrap.worker import run_worker
from app.core.logging import configure_logging, get_logger


def main() -> None:
    configure_logging(
        settings.logging.level, settings.logging.format, service_role="worker", sql_echo=settings.db.echo
    )
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        get_logger(__name__).info("worker_stopped")


if __name__ == "__main__":
    main()
