"""Composition root for the new API. No legacy worker or implicit business startup."""

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING

from fastapi import FastAPI
from pydantic import SecretStr

from app.config import Settings
from app.notes.routes import router as notes_router
from app.books.routes import router as books_router
from app.reading.routes import router as reading_router
from app.shared.auth import development_user_id, get_current_user_id
from app.shared.http import install_api
from app.shared.logging import configure_logging
from app.tasks.routes import router as tasks_router

if TYPE_CHECKING:
    from ai_read_harness.models import ModelAdapter
    from app.bootstrap.tasks import TaskBindings
    from ai_read_harness.storage.postgres import PostgresStore

DatabaseFactory = Callable[[SecretStr], AbstractAsyncContextManager["PostgresStore"]]


def create_app(
    settings: Settings,
    *,
    database_factory: DatabaseFactory | None = None,
    task_bindings: "TaskBindings | None" = None,
    reading_factory: Callable | None = None,
    reading_model: "tuple[ModelAdapter, str] | None" = None,
    configure_process_logging: bool = False,
) -> FastAPI:
    from app.infrastructure.bocha import Bocha

    search = None
    from pathlib import Path

    search_key = settings.bocha_api_key
    secret = Path("/run/secrets/bocha_api_key")
    if secret.is_file():
        search_key = SecretStr(secret.read_text(encoding="ascii").strip())
    if search_key and search_key.get_secret_value().strip():
        search = Bocha(search_key)
    site = settings.app_reading_model == "site-flash"
    key = settings.deepseek_api_key
    if site:
        if (
            settings.app_daily_budget_fen != 500
            or settings.app_call_reserve_fen != 8
            or settings.app_debug
            or settings.logging_level == "DEBUG"
            or (key and key.get_secret_value())
        ):
            raise ValueError(
                "Site Flash requires the reviewed budget and a dedicated secret file"
            )
        import re

        key = SecretStr(
            Path("/run/secrets/site_flash").read_text(encoding="ascii").strip()
        )
        if not re.fullmatch(r"sk-[A-Za-z0-9_-]{12,200}", key.get_secret_value()):
            raise ValueError("Invalid site credential")
    if settings.app_http_ip_test and (
        not settings.app_guest_origin
        or settings.app_debug
        or settings.app_reading_model not in {"disabled", "site-flash"}
        or reading_factory is not None
        or reading_model is not None
        or settings.deepseek_api_key
        and settings.deepseek_api_key.get_secret_value()
    ):
        raise ValueError(
            "HTTP test deployment excludes visitor keys and unreviewed models"
        )
    if reading_model is not None and reading_factory is not None:
        raise ValueError("Choose a reading model or a custom workflow")
    if (
        reading_factory is not None or reading_model is not None
    ) and not settings.app_books_enabled:
        raise ValueError("Reading requires APP_BOOKS_ENABLED")
    if settings.app_books_enabled and task_bindings is not None:
        raise ValueError("Explicit task bindings conflict with built-in book bindings")

    if settings.app_guest_origin and (
        settings.app_dev_auth or not settings.app_books_enabled
    ):
        raise ValueError("Guest access requires books and excludes development headers")
    byok = settings.app_reading_model == "byok"
    if byok:
        if (
            not settings.app_guest_origin
            or settings.app_debug
            or settings.logging_level == "DEBUG"
            or reading_model
            or reading_factory
            or settings.deepseek_api_key
            and settings.deepseek_api_key.get_secret_value()
        ):
            raise ValueError(
                "BYOK requires guest mode without debug, host keys or overrides"
            )
    elif settings.app_reading_model != "disabled":
        if settings.app_dev_auth:
            # Local development only: developer identity with host key, no guest budgets.
            if not settings.app_books_enabled or reading_model or reading_factory:
                raise ValueError(
                    "Local model requires book bindings without overrides"
                )
        else:
            if (
                not settings.app_guest_origin
                or not 0 < settings.app_call_reserve_fen <= settings.app_daily_budget_fen
            ):
                raise ValueError(
                    "Guest origin and explicit daily and per-call budgets required"
                )
            if (
                not settings.app_books_enabled
                or reading_model
                or reading_factory
            ):
                raise ValueError(
                    "Configured model requires book bindings without development auth or overrides"
                )
        if not key or not key.get_secret_value().strip():
            raise ValueError("DEEPSEEK_API_KEY required")

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if settings.app_reading_model == "disabled":
            async with resources(app, reading_model):
                yield
            return

        import httpx

        if byok:
            from app.bootstrap.byok import GuestKeys

            async with httpx.AsyncClient(
                trust_env=False, follow_redirects=False
            ) as client:
                app.state.keys = GuestKeys(client)
                try:
                    async with resources(app, None):
                        yield
                finally:
                    app.state.keys.close()
                    del app.state.keys
            return
        from app.infrastructure.deepseek import DeepSeekConfig, DeepSeekModelAdapter

        from app.infrastructure.postgres.database import open_app_pool
        from app.infrastructure.postgres.quota import DailyBudget

        if settings.app_database_url is None:
            raise ValueError("APP_DATABASE_URL required")
        async with (
            open_app_pool(settings.app_database_url) as pool,
            httpx.AsyncClient(trust_env=False, follow_redirects=False) as client,
        ):
            if settings.app_dev_auth:

                async def budget() -> None:
                    return None

            else:
                budget = DailyBudget(
                    pool, settings.app_daily_budget_fen, settings.app_call_reserve_fen
                )
                if site:
                    app.state.site_budget = budget
            adapter = DeepSeekModelAdapter(
                client,
                DeepSeekConfig(api_key=key),
                reserve=budget,
                site_flash=site,
            )
            async with resources(
                app, (adapter, "deepseek-flash" if site else settings.app_reading_model)
            ):
                yield

    @asynccontextmanager
    async def resources(app: FastAPI, model) -> AsyncIterator[None]:
        if configure_process_logging:
            configure_logging(settings.logging_level, settings.logging_format)
        if settings.app_database_url is None:
            if task_bindings is not None or settings.app_books_enabled:
                raise RuntimeError("Task bindings require APP_DATABASE_URL")
            yield
            return

        factory = database_factory
        if factory is None:
            from app.infrastructure.database import open_database

            factory = open_database
        async with factory(settings.app_database_url) as store:
            app.state.harness_store = store
            try:
                if task_bindings is None and not settings.app_books_enabled:
                    yield
                else:
                    from app.bootstrap.tasks import open_tasks

                    async with open_tasks(
                        settings.app_database_url,
                        store,
                        task_bindings,
                        cloud_documents=settings.app_cloud_documents,
                        embedding_key=settings.embedding_api_key,
                        mineru_token=settings.mineru_token,
                        reading_factory=reading_factory,
                        reading_model=model,
                        web_search=search,
                        guest_keys=app.state.keys if byok else None,
                        site_budget=app.state.site_budget if site else None,
                        guest_storage_mib=settings.app_guest_storage_mib,
                        low_memory=settings.app_http_ip_test or byok or site,
                    ) as runtime:
                        app.state.task_runtime = runtime
                        try:
                            yield
                        finally:
                            del app.state.task_runtime
            finally:
                del app.state.harness_store

    app = FastAPI(title=settings.app_name, debug=settings.app_debug, lifespan=lifespan)
    install_api(app)
    if byok:
        from app.bootstrap.byok import router as key_router

        app.include_router(key_router)
    app.state.web_search = search is not None
    app.state.reader_mode = (
        "byok"
        if byok
        else "deepseek"
        if settings.app_reading_model != "disabled"
        else "host"
        if reading_factory is not None or reading_model is not None
        else "disabled"
    )
    app.include_router(tasks_router)
    if settings.app_books_enabled:
        app.include_router(books_router)
        app.include_router(reading_router)
        app.include_router(notes_router)
    if settings.app_guest_origin:
        from app.bootstrap.guests import guest_identity

        app.dependency_overrides[get_current_user_id] = guest_identity(
            settings.app_guest_origin
        )
    if settings.app_dev_auth:
        app.dependency_overrides[get_current_user_id] = development_user_id

    @app.get("/health", summary="API 进程存活检查")
    async def health_check() -> dict[str, str]:
        return {"status": "ok"}

    return app
