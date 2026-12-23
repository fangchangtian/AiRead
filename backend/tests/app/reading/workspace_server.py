"""Loopback fixture for the workspace browser suite. Use only a disposable empty database."""

import asyncio
import json
import os
import sys
from pathlib import Path
import uvicorn
import psycopg
import pymupdf
from app.bootstrap.api import create_app
from app.config import Settings
from tests.app.reading.test_agent import Model
from tests.app.tasks.test_process_recovery import initialize


class Offline(Model):
    def capabilities(self, model):
        return (
            super().capabilities(model).model_copy(update={"supports_streaming": True})
        )

    async def invoke(self, request, *, timeout_seconds, on_text=None):
        if (
            request.messages[-1].role == "user"
            and json.loads(request.messages[-1].content)["task"] == "slow"
        ):
            await asyncio.sleep(12)
        result = await super().invoke(request, timeout_seconds=timeout_seconds)
        if request.messages[-1].role == "tool":
            ref = json.loads(request.messages[-2].content)["output"]["citation_id"]
            parts = ["先看", "这段", "原文", f"[[cite:{ref}]]"]
            for part in parts:
                if on_text:
                    on_text(part)
                await asyncio.sleep(0.32)
            return result.model_copy(
                update={
                    "message": result.message.model_copy(
                        update={"content": "".join(parts)}
                    )
                }
            )
        return result


async def main():
    url = os.environ["TEST_WORKSPACE_POSTGRES_URL"]
    if psycopg.conninfo.conninfo_to_dict(url)["host"] != "127.0.0.1":
        raise RuntimeError("Local tests only")
    async with await psycopg.AsyncConnection.connect(url) as conn:
        if await (
            await conn.execute(
                "SELECT 1 FROM pg_namespace WHERE nspname IN ('ai_read_app','harness')"
            )
        ).fetchone():
            raise RuntimeError("Expected empty database")
    await initialize(url)
    from tests.app.books.test_library import epub

    (Path(sys.argv[1]) / "trees.epub").write_bytes(epub())
    with pymupdf.open() as doc:
        doc.new_page().insert_text((50, 60), "Working paper")
        doc.new_page().insert_text((50, 60), "Second page")
        doc.save(Path(sys.argv[1]) / "paper.pdf")
    byok = os.getenv("WORKSPACE_BYOK") == "1"
    if byok:
        from app.bootstrap import byok as module

        def offline_adapter(client, config, *, reserve):
            assert config.api_key.get_secret_value() == "sk-browser-fixture-only"
            return Offline()

        module.DeepSeekModelAdapter = offline_adapter
    app = create_app(
        Settings(
            _env_file=None,
            app_database_url=url,
            app_guest_origin="http://127.0.0.1:" + os.environ["PLAYWRIGHT_PORT"],
            app_dev_auth=False,
            app_reading_model="byok" if byok else "disabled",
            deepseek_api_key=None,
            app_books_enabled=True,
        ),
        reading_model=None if byok else (Offline(), "offline"),
    )
    await uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=int(sys.argv[2]), log_level="warning"
        )
    ).serve()


if __name__ == "__main__":
    with asyncio.Runner(loop_factory=asyncio.SelectorEventLoop) as runner:
        runner.run(main())
