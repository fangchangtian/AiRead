import sys

import uvicorn
from fastapi import FastAPI

from app.bootstrap.api import lifespan
from app.core.settings import settings
from app.core.logging import configure_logging, get_logger
from app.gateway.http import install_api
from app.gateway.routers.books import router as books_router
from app.gateway.routers.reading import router as reading_router
from app.gateway.routers.notes import router as notes_router
from app.gateway.routers.runs import router as runs_router

configure_logging(
    settings.logging.level, settings.logging.format, service_role="api", sql_echo=settings.db.echo
)
logger = get_logger(__name__)

app = FastAPI(
    title=settings.app.name,
    debug=settings.app.debug,
    lifespan=lifespan,
)

# 统一响应包络 + request_id + 领域异常 → HTTP 响应
install_api(app)

# 业务路由。以后新增模块（workspace / session ...）在这里继续 include。
app.include_router(books_router)
app.include_router(reading_router)
app.include_router(notes_router)
app.include_router(runs_router)


@app.get("/health", summary="健康检测接口")
async def health_check() -> dict[str, str]:
    logger.debug("health_check")
    return {"status": "ok"}


if __name__ == "__main__":
    # Windows 默认 ProactorEventLoop，psycopg 异步模式不支持，改用 SelectorEventLoop
    uvicorn.run(
        app,
        host=settings.app.host,
        port=settings.app.port,
        reload=False,
        log_config=None,
        access_log=False,
        loop="asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto",
    )
