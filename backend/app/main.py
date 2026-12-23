"""ASGI entry point. Run from backend with python -m app.main."""

import sys

from app.bootstrap.api import create_app
from app.config import Settings

settings = Settings()
app = create_app(settings, configure_process_logging=True)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=settings.app_host,
        port=settings.app_port,
        reload=False,
        log_config=None,
        access_log=False,
        loop="asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto",
    )
