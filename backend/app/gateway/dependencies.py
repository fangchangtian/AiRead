"""books 路由的依赖装配（把 service 需要的零件凑齐）。

为什么要单独一个文件？
`BookService.__init__` 需要三样东西：

    session : AsyncSession      数据库会话，来自 app.infra.database.get_session
    storage : ObjectStorage     对象存储，来自 infra 层
    queue   : IngestQueue       任务队列，来自 infra 层

路由函数不应该自己去 new 这些对象（那样每个接口都要重复一遍，测试也没法替换）。
所以用 FastAPI 的 Depends 把“怎么造 service”集中在这里：

    service = Depends(get_book_service)

测试时可以这样替换掉整个 service（不需要数据库）：

    app.dependency_overrides[get_book_service] = lambda: FakeService()

对象存储 / 队列从 `app.state` 取，是因为它们是“应用级单例”（连接池、客户端），
不该每个请求都新建。它们已经在 app.main 的 lifespan 里装配好：

    app.state.object_storage = build_object_storage(settings.storage)
    app.state.ingest_queue = build_ingest_queue(settings.queue)
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import DependencyUnavailable
from app.infra.database import get_session
from app.modules.books.ports import IngestQueue, ObjectStorage
from app.modules.books.service import BookService


def get_object_storage(request: Request) -> ObjectStorage:
    """取对象存储实现；还没装配时返回 503，而不是神秘的 500。"""
    storage = getattr(request.app.state, "object_storage", None)
    if storage is None:
        raise DependencyUnavailable(
            "对象存储未装配：请在 app.state 上挂载 ObjectStorage 实现"
        )
    return storage


def get_ingest_queue(request: Request) -> IngestQueue:
    """取任务队列实现；还没装配时返回 503。"""
    queue = getattr(request.app.state, "ingest_queue", None)
    if queue is None:
        raise DependencyUnavailable(
            "任务队列未装配：请在 app.state 上挂载 IngestQueue 实现"
        )
    return queue


def get_book_service(
    session: Annotated[AsyncSession, Depends(get_session)],
    storage: Annotated[ObjectStorage, Depends(get_object_storage)],
    queue: Annotated[IngestQueue, Depends(get_ingest_queue)],
) -> BookService:
    """每个请求创建一个 BookService。

    注意：BookService 自己负责事务的 commit / rollback，
    所以这里**不要**再包 `async with session.begin()`。
    """
    return BookService(session, storage=storage, queue=queue)
