from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response, UploadFile, Query
from pydantic import Field
from app.shared.auth import get_current_user_id
from app.shared.exceptions import DependencyUnavailable, Unauthorized
from app.shared.http import ApiResponse
from app.shared.request_context import get_request_id
from .models import Book, BookVersion, Hit, Passage, Record
from .parsing import LIMIT

router = APIRouter(prefix="/books", tags=["books"])


class Search(Record):
    query: str = Field(min_length=1, max_length=256)
    limit: int = Field(default=5, ge=1, le=20)
    version_id: str | None = None


def library(
    request: Request,
    response: Response,
    user: Annotated[str, Depends(get_current_user_id)],
):
    if not user or any(c.isspace() or c == "\0" for c in user):
        raise Unauthorized()
    response.headers["Cache-Control"] = "no-store"
    runtime = getattr(request.app.state, "task_runtime", None)
    if not runtime or not runtime.books:
        raise DependencyUnavailable()
    return runtime.books, user, get_request_id(request)


Library = Annotated[tuple, Depends(library)]


@router.get("/workspace/identity")
async def identity(access: Library):
    from hashlib import sha256

    _, user, rid = access
    return ApiResponse(data=sha256(user.encode()).hexdigest(), request_id=rid)


@router.get("/workspace/policy")
async def policy(request: Request, access: Library):
    library, user, rid = access
    return ApiResponse(
        data={
            "cloud_documents": library.cloud is not None,
            "guest": user.startswith("guest_"),
            "model": request.app.state.reader_mode,
            **(
                {"web_search": True}
                if getattr(request.app.state, "web_search", False)
                else {}
            ),
            **(
                {"available": await request.app.state.site_budget.available()}
                if hasattr(request.app.state, "site_budget")
                else {}
            ),
        },
        request_id=rid,
    )


@router.post("")
async def upload(file: UploadFile, access: Library) -> ApiResponse[Book]:
    books, user, rid = access
    filename = file.filename or ""
    data = await file.read(LIMIT + 1)
    book = await books.upload(user, filename, file.content_type, data)
    return ApiResponse(data=book, request_id=rid)


@router.get("")
async def list_books(access: Library) -> ApiResponse[list[Book]]:
    books, user, rid = access
    return ApiResponse(data=await books.store.list_books(user), request_id=rid)


@router.get("/{book_id}")
async def get_book(book_id: str, access: Library) -> ApiResponse[Book]:
    books, user, rid = access
    return ApiResponse(data=await books.store.get(user, book_id), request_id=rid)


@router.get("/{book_id}/structure")
async def structure(
    book_id: str, access: Library, version_id: str | None = None
) -> ApiResponse[BookVersion]:
    books, user, rid = access
    version, _, _ = await books.store.document(user, book_id, version_id)
    return ApiResponse(data=version, request_id=rid)


@router.get("/{book_id}/read")
async def read(
    book_id: str,
    access: Library,
    start: Annotated[int, Query(ge=0)] = 0,
    length: Annotated[int, Query(ge=1, le=8192)] = 2000,
    version_id: str | None = None,
) -> ApiResponse[Passage]:
    books, user, rid = access
    return ApiResponse(
        data=await books.read(user, book_id, start, length, version_id), request_id=rid
    )


@router.post("/{book_id}/search")
async def search(book_id: str, body: Search, access: Library) -> ApiResponse[list[Hit]]:
    books, user, rid = access
    return ApiResponse(
        data=await books.search(user, book_id, body.query, body.limit, body.version_id),
        request_id=rid,
    )


@router.get("/{book_id}/pages/{number}")
async def pdf_page(book_id: str, number: int, version_id: str, access: Library):
    from .pdf import render

    library, user, rid = access
    return ApiResponse(
        data=await render(library, user, book_id, version_id, number), request_id=rid
    )


@router.get("/{book_id}/text")
async def full_text(book_id: str, version_id: str, access: Library):
    library, user, rid = access
    _, text, _ = await library.store.document(user, book_id, version_id)
    return ApiResponse(data=text, request_id=rid)
