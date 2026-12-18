"""BookService 单元测试。

用内存 fake 替换仓储 / 对象存储 / 队列，不依赖 PostgreSQL 与云服务，
重点验证 9.2 的状态机、秒传、配额、完整性校验和 worker 回调。
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.modules.books import constants
from app.modules.books.enums import BookStatus, IngestMode, JobStage, JobType
from app.modules.books.exceptions import (
    BookIdTaken,
    BookIngestInProgress,
    BookNotFound,
    BookNotReady,
    BookQuotaExceeded,
    BookUploadRequired,
    FileTooLarge,
    IngestEnqueueFailed,
    InvalidArgument,
    InvalidFileType,
    InvalidState,
    JobNotFound,
    UploadIntegrityFailed,
)
from app.modules.books.models import Book, BookJob
from app.modules.books.ports import ObjectInfo, UploadTarget
from app.modules.books.schemas import (
    CreateBookRequest,
    FileDecl,
    IngestRequest,
    UploadCompleteRequest,
)
from app.modules.books.service import BookService
from ai_read_harness.rag.chunking.models import Chunk

pytestmark = pytest.mark.asyncio

NOW = datetime(2026, 11, 19, 7, 30, tzinfo=UTC)
SHA = "a" * 64


class FakeSession:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


class FakeBookRepository:
    def __init__(self) -> None:
        self.books: dict[str, Book] = {}
        self.book_numbers: dict[str, int] = {}

    async def next_book_number(self, user_id: str) -> int:
        number = self.book_numbers.get(user_id, 0) + 1
        self.book_numbers[user_id] = number
        return number

    async def get(self, book_id: str) -> Book | None:
        return self.books.get(book_id)

    async def get_for_update(self, book_id: str) -> Book | None:
        return self.books.get(book_id)

    async def exists(self, book_id: str) -> bool:
        return book_id in self.books

    async def find_by_sha256(
        self,
        user_id: str,
        sha256: str,
        *,
        status: str = BookStatus.READY,
    ) -> Book | None:
        for book in self.books.values():
            if (
                book.user_id == user_id
                and book.file_sha256 == sha256
                and book.status == status
            ):
                return book
        return None

    async def count_for_user(
        self,
        user_id: str,
        *,
        exclude_statuses: tuple[str, ...] = (
            BookStatus.DELETED,
            BookStatus.PURGED,
        ),
    ) -> int:
        return sum(
            1
            for book in self.books.values()
            if book.user_id == user_id
            and book.status not in exclude_statuses
        )

    async def create_if_absent(self, book: Book) -> Book | None:
        if book.id in self.books:
            return None
        book.created_at = NOW
        book.updated_at = NOW
        self.books[book.id] = book
        return book

    async def mark_uploaded(
        self,
        book_id: str,
        storage_path: str,
    ) -> Book | None:
        book = self.books.get(book_id)
        if book is None:
            return None
        book.storage_path = storage_path
        book.status = BookStatus.UPLOADED.value
        book.ingest_error = None
        return book

    async def begin_ingest(self, book_id: str) -> Book | None:
        book = self.books.get(book_id)
        if book is None:
            return None
        book.status = BookStatus.PARSING.value
        book.ingest_error = None
        return book

    async def mark_ready(self, book_id: str) -> Book | None:
        book = self.books.get(book_id)
        if book is None:
            return None
        book.status = BookStatus.READY.value
        book.ingest_error = None
        return book

    async def mark_failed(
        self,
        book_id: str,
        error: dict,
    ) -> Book | None:
        book = self.books.get(book_id)
        if book is None:
            return None
        book.status = BookStatus.FAILED.value
        book.ingest_error = error
        return book

    async def update_status(self, book_id: str, status: str) -> Book | None:
        book = self.books.get(book_id)
        if book is None:
            return None
        book.status = status
        return book


class FakeJobRepository:
    def __init__(self) -> None:
        self.jobs: dict[str, BookJob] = {}

    async def create(self, job: BookJob) -> BookJob:
        job.created_at = NOW
        job.updated_at = NOW
        self.jobs[job.id] = job
        return job

    async def get(self, job_id: str) -> BookJob | None:
        return self.jobs.get(job_id)

    async def get_for_update(self, job_id: str) -> BookJob | None:
        return self.jobs.get(job_id)

    async def get_latest_for_book(self, book_id: str) -> BookJob | None:
        candidates = [j for j in self.jobs.values() if j.book_id == book_id]
        if not candidates:
            return None
        return max(candidates, key=lambda j: (j.created_at, j.id))

    async def get_active_for_book(self, book_id: str) -> BookJob | None:
        candidates = [
            j
            for j in self.jobs.values()
            if j.book_id == book_id and j.finished_at is None
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda j: (j.created_at, j.id))

    async def mark_started(self, job_id: str, at: datetime) -> BookJob | None:
        job = self.jobs.get(job_id)
        if job is None or job.finished_at is not None:
            return None
        if job.started_at is None:
            job.started_at = at
        return job

    async def update_progress(
        self,
        job_id: str,
        *,
        stage: str,
        progress: int,
    ) -> BookJob | None:
        job = self.jobs.get(job_id)
        if job is None or job.finished_at is not None:
            return None
        job.stage = stage
        job.progress = progress
        return job

    async def finish(self, job_id: str, at: datetime) -> BookJob | None:
        job = self.jobs.get(job_id)
        if job is None or job.finished_at is not None:
            return None
        job.stage = JobStage.DONE.value
        job.progress = 100
        job.finished_at = at
        job.error = None
        return job

    async def fail(
        self,
        job_id: str,
        *,
        error: dict,
        at: datetime,
    ) -> BookJob | None:
        job = self.jobs.get(job_id)
        if job is None or job.finished_at is not None:
            return None
        job.error = error
        job.finished_at = at
        return job


class FakeStorage:
    def __init__(self) -> None:
        self.presigned: list[dict] = []
        self.infos: dict[str, ObjectInfo] = {}
        self.puts: list[dict] = []
        self.deleted: list[str] = []

    async def presign_put(
        self,
        *,
        key: str,
        content_type: str,
        expires_in: int,
        max_size: int,
    ) -> UploadTarget:
        self.presigned.append(
            {
                "key": key,
                "content_type": content_type,
                "expires_in": expires_in,
                "max_size": max_size,
            }
        )
        return UploadTarget(
            url=f"https://oss.example.com/{key}?Signature=x",
            method="PUT",
            headers={"Content-Type": content_type},
            expires_at=NOW + timedelta(seconds=expires_in),
            max_size=max_size,
        )

    async def inspect(self, *, key: str) -> ObjectInfo | None:
        return self.infos.get(key)

    async def put(
        self,
        *,
        key: str,
        data: bytes,
        content_type: str,
    ) -> None:
        self.puts.append(
            {"key": key, "size": len(data), "content_type": content_type}
        )
        self.infos[key] = ObjectInfo(
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )

    async def delete(self, *, key: str) -> None:
        self.deleted.append(key)
        self.infos.pop(key, None)

    async def presign_get(self, *, key: str, expires_in: int) -> str:
        return f"https://oss.example.com/{key}?get=1"


class FakeQueue:
    def __init__(self) -> None:
        self.enqueued: list[dict] = []
        self.fail = False

    async def enqueue(
        self,
        *,
        job_id: str,
        book_id: str,
        job_type: str,
        mode: str,
    ) -> None:
        if self.fail:
            raise RuntimeError("broker down")
        self.enqueued.append(
            {
                "job_id": job_id,
                "book_id": book_id,
                "job_type": job_type,
                "mode": mode,
            }
        )


def _id_factory():
    counters: dict[str, int] = {}

    def new_id(prefix: str) -> str:
        counters[prefix] = counters.get(prefix, 0) + 1
        return f"{prefix}_T{counters[prefix]:04d}"

    return new_id


@pytest.fixture
def env() -> SimpleNamespace:
    session = FakeSession()
    books = FakeBookRepository()
    jobs = FakeJobRepository()
    storage = FakeStorage()
    queue = FakeQueue()
    chunks = SimpleNamespace(replace=AsyncMock())
    service = BookService(
        session,  # type: ignore[arg-type]
        storage=storage,
        queue=queue,
        books=books,  # type: ignore[arg-type]
        jobs=jobs,  # type: ignore[arg-type]
        chunks=chunks,  # type: ignore[arg-type]
        now=lambda: NOW,
        new_id=_id_factory(),
    )
    return SimpleNamespace(
        service=service,
        session=session,
        books=books,
        jobs=jobs,
        storage=storage,
        queue=queue,
        chunks=chunks,
    )


def make_file_decl(**overrides) -> FileDecl:
    values = {
        "name": "zhuangzi.pdf",
        "size": 12,
        "sha256": SHA,
        "mime": "application/pdf",
    }
    values.update(overrides)
    return FileDecl(**values)


def make_create_request(**overrides) -> CreateBookRequest:
    values: dict = {"file": make_file_decl()}
    values.update(overrides)
    return CreateBookRequest(**values)


def insert_book(
    env: SimpleNamespace,
    *,
    book_id: str = "book_existing",
    user_id: str = "user_1",
    status: BookStatus = BookStatus.READY,
    sha256: str = SHA,
    size: int = 12,
    mime: str = "application/pdf",
    name: str = "zhuangzi.pdf",
    storage_path: str | None = "books/user_1/book_existing/a.pdf",
) -> Book:
    book = Book(
        id=book_id,
        user_id=user_id,
        title="已有书",
        author=None,
        file_name=name,
        file_size=size,
        file_sha256=sha256,
        file_mime=mime,
        storage_path=storage_path,
        status=status.value,
        ingest_error=None,
        skill_config=None,
        extra=None,
    )
    book.created_at = NOW
    book.updated_at = NOW
    env.books.books[book_id] = book
    return book


async def create_and_complete(env: SimpleNamespace, **request_overrides):
    created = await env.service.create_book(
        "user_1",
        make_create_request(**request_overrides),
    )
    book_id = created.data.book.id
    book = env.books.books[book_id]
    env.storage.infos[book.storage_path] = ObjectInfo(
        size=book.file_size,
        sha256=book.file_sha256,
    )
    completed = await env.service.complete_upload(
        "user_1",
        book_id,
        UploadCompleteRequest(sha256=book.file_sha256, size=book.file_size),
    )
    return book_id, completed


# --------------------------------------------------------------------------- #
# 创建 / 秒传 / 配额 / 校验
# --------------------------------------------------------------------------- #


async def test_create_book_returns_presigned_upload(env: SimpleNamespace) -> None:
    result = await env.service.create_book("user_1", make_create_request())

    assert result.status_code == 201
    assert result.data.reused is False
    assert result.data.book.id == "user_1_001"
    assert result.data.book.status == BookStatus.DRAFT.value
    assert result.data.book.title == "zhuangzi"
    assert result.data.upload is not None
    assert result.data.upload.method == "PUT"
    assert result.data.upload.max_size == constants.MAX_FILE_SIZE
    assert result.data.upload.headers == {"Content-Type": "application/pdf"}
    assert len(env.storage.presigned) == 1
    assert env.session.commits == 2


async def test_book_numbers_are_independent_for_each_user(env: SimpleNamespace) -> None:
    insert_book(env, book_id="001", sha256="b" * 64)

    first = await env.service.create_book("user_1", make_create_request())
    other = await env.service.create_book_from_upload(
        "user_2", filename="notes.md", content=b"# hello"
    )
    second = await env.service.create_book("user_1", make_create_request())

    assert first.data.book.id == "user_1_001"
    assert other.data.book.id == "user_2_001"
    assert second.data.book.id == "user_1_002"
    assert (await env.service.get_book("user_1", "001")).id == "001"
    with pytest.raises(BookNotFound):
        await env.service.get_book("user_1", other.data.book.id)


async def test_create_book_normalizes_sha_and_derives_title(
    env: SimpleNamespace,
) -> None:
    result = await env.service.create_book(
        "user_1",
        make_create_request(
            file=make_file_decl(
                name="《庄子》内篇.PDF",
                sha256=SHA.upper(),
            )
        ),
    )

    stored = env.books.books[result.data.book.id]
    assert result.data.book.title == "《庄子》内篇"
    assert stored.file_sha256 == SHA


async def test_create_book_reuses_ready_book_by_sha256(
    env: SimpleNamespace,
) -> None:
    insert_book(env, book_id="book_old", status=BookStatus.READY)

    result = await env.service.create_book("user_1", make_create_request())

    assert result.status_code == 200
    assert result.data.reused is True
    assert result.data.upload is None
    assert result.data.book.id == "book_old"
    assert len(env.books.books) == 1
    assert env.storage.presigned == []


async def test_create_book_rejects_too_large(
    env: SimpleNamespace,
) -> None:
    with pytest.raises(FileTooLarge):
        await env.service.create_book(
            "user_1",
            make_create_request(
                file=make_file_decl(size=constants.MAX_FILE_SIZE + 1)
            ),
        )


async def test_create_book_rejects_invalid_mime(
    env: SimpleNamespace,
) -> None:
    with pytest.raises(InvalidFileType):
        await env.service.create_book(
            "user_1",
            make_create_request(
                file=make_file_decl(mime="application/zip")
            ),
        )


async def test_create_book_rejects_book_id_conflict(
    env: SimpleNamespace,
) -> None:
    insert_book(env, book_id="book_dup", sha256="b" * 64)

    with pytest.raises(BookIdTaken):
        await env.service.create_book(
            "user_1",
            make_create_request(book_id="book_dup"),
        )


async def test_create_book_idempotent_same_book_id(
    env: SimpleNamespace,
) -> None:
    insert_book(env, book_id="book_dup", status=BookStatus.DRAFT)

    result = await env.service.create_book(
        "user_1",
        make_create_request(book_id="book_dup"),
    )

    assert result.status_code == 200
    assert result.data.reused is False
    assert result.data.upload is not None
    assert len(env.books.books) == 1


async def test_create_book_quota_exceeded(
    env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(constants, "MAX_BOOKS_PER_USER", 1)
    insert_book(env, book_id="book_other", sha256="b" * 64)

    with pytest.raises(BookQuotaExceeded):
        await env.service.create_book("user_1", make_create_request())


async def test_create_book_rejects_other_users_book_id(
    env: SimpleNamespace,
) -> None:
    insert_book(env, book_id="book_dup", user_id="user_2")

    with pytest.raises(BookIdTaken):
        await env.service.create_book(
            "user_1",
            make_create_request(book_id="book_dup"),
        )


# --------------------------------------------------------------------------- #
# 上传回执
# --------------------------------------------------------------------------- #


async def test_complete_upload_starts_ingest(env: SimpleNamespace) -> None:
    created = await env.service.create_book("user_1", make_create_request())
    book_id = created.data.book.id
    book = env.books.books[book_id]
    env.storage.infos[book.storage_path] = ObjectInfo(
        size=book.file_size,
        sha256=book.file_sha256,
    )

    result = await env.service.complete_upload(
        "user_1",
        book_id,
        UploadCompleteRequest(sha256=SHA.upper(), size=12),
    )

    assert result.status_code == 202
    assert result.data.book.status == BookStatus.PARSING.value
    assert result.data.job.stage == JobStage.PARSE.value
    assert result.data.job.progress == 0
    assert result.data.job.started_at is None
    assert env.books.books[book_id].status == BookStatus.PARSING.value
    assert len(env.jobs.jobs) == 1
    assert len(env.queue.enqueued) == 1
    assert env.queue.enqueued[0]["job_type"] == JobType.INGEST.value


async def test_complete_upload_rejects_receipt_mismatch(
    env: SimpleNamespace,
) -> None:
    created = await env.service.create_book("user_1", make_create_request())
    book_id = created.data.book.id

    with pytest.raises(UploadIntegrityFailed):
        await env.service.complete_upload(
            "user_1",
            book_id,
            UploadCompleteRequest(sha256="b" * 64, size=12),
        )

    assert env.books.books[book_id].status == BookStatus.DRAFT.value
    assert env.jobs.jobs == {}
    assert env.queue.enqueued == []


async def test_complete_upload_rejects_storage_hash_mismatch(
    env: SimpleNamespace,
) -> None:
    created = await env.service.create_book("user_1", make_create_request())
    book_id = created.data.book.id
    book = env.books.books[book_id]
    env.storage.infos[book.storage_path] = ObjectInfo(
        size=12,
        sha256="c" * 64,
    )

    with pytest.raises(UploadIntegrityFailed):
        await env.service.complete_upload(
            "user_1",
            book_id,
            UploadCompleteRequest(sha256=SHA, size=12),
        )

    assert env.books.books[book_id].status == BookStatus.DRAFT.value
    assert env.jobs.jobs == {}


async def test_complete_upload_missing_object(env: SimpleNamespace) -> None:
    created = await env.service.create_book("user_1", make_create_request())

    with pytest.raises(UploadIntegrityFailed):
        await env.service.complete_upload(
            "user_1",
            created.data.book.id,
            UploadCompleteRequest(sha256=SHA, size=12),
        )


async def test_refresh_upload_url(env: SimpleNamespace) -> None:
    created = await env.service.create_book("user_1", make_create_request())

    result = await env.service.refresh_upload_url(
        "user_1",
        created.data.book.id,
    )

    assert result.status_code == 200
    assert result.data.upload.url.startswith("https://")
    assert len(env.storage.presigned) == 2


# --------------------------------------------------------------------------- #
# ingest 触发
# --------------------------------------------------------------------------- #


async def test_start_ingest_reingest_ready_book(env: SimpleNamespace) -> None:
    insert_book(env, book_id="book_ready", status=BookStatus.READY)

    result = await env.service.start_ingest(
        "user_1",
        "book_ready",
        IngestRequest(mode=IngestMode.FULL),
    )

    assert result.status_code == 202
    assert result.data.job.type == JobType.REINGEST.value
    assert result.data.job.stage == JobStage.PARSE.value
    assert env.books.books["book_ready"].status == BookStatus.PARSING.value
    job = env.jobs.jobs[result.data.job.id]
    assert job.mode == IngestMode.FULL.value
    assert env.queue.enqueued[0]["mode"] == IngestMode.FULL.value


async def test_start_ingest_rejects_in_progress(env: SimpleNamespace) -> None:
    insert_book(env, book_id="book_parsing", status=BookStatus.PARSING)

    with pytest.raises(BookIngestInProgress):
        await env.service.start_ingest("user_1", "book_parsing")


async def test_start_ingest_requires_upload(env: SimpleNamespace) -> None:
    insert_book(env, book_id="book_draft", status=BookStatus.DRAFT)

    with pytest.raises(BookUploadRequired):
        await env.service.start_ingest("user_1", "book_draft")


# --------------------------------------------------------------------------- #
# multipart 小文件兜底
# --------------------------------------------------------------------------- #


async def test_direct_upload_marks_uploaded_only(env: SimpleNamespace) -> None:
    created = await env.service.create_book("user_1", make_create_request())
    assert created.data.book.id == "user_1_001"

    result = await env.service.create_book_from_upload(
        "user_1",
        filename="notes.md",
        content=b"# hello",
        content_type="text/markdown",
    )

    assert result.status_code == 201
    assert result.data.reused is False
    assert result.data.book.id == "user_1_002"
    assert result.data.book.status == BookStatus.UPLOADED.value
    assert result.data.book.title == "notes"
    assert env.queue.enqueued == []
    assert env.storage.puts[0]["content_type"] == "text/markdown"

    ingested = await env.service.start_ingest(
        "user_1",
        result.data.book.id,
    )
    assert ingested.status_code == 202
    assert len(env.queue.enqueued) == 1


async def test_direct_upload_rejects_large_file(
    env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(constants, "MAX_DIRECT_UPLOAD_SIZE", 4)

    with pytest.raises(FileTooLarge):
        await env.service.create_book_from_upload(
            "user_1",
            filename="a.txt",
            content=b"12345",
            content_type="text/plain",
        )


async def test_direct_upload_reuses_sha256(env: SimpleNamespace) -> None:
    content = b"hello"
    sha = hashlib.sha256(content).hexdigest()
    insert_book(
        env,
        book_id="book_same",
        sha256=sha,
        size=len(content),
        mime="text/plain",
        name="hello.txt",
    )

    result = await env.service.create_book_from_upload(
        "user_1",
        filename="hello.txt",
        content=content,
        content_type="text/plain",
    )

    assert result.status_code == 200
    assert result.data.reused is True
    assert result.data.book.id == "book_same"
    assert env.storage.puts == []
    assert len(env.books.books) == 1


# --------------------------------------------------------------------------- #
# job 进度与失败
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("write_fails", [False, True])
async def test_save_job_chunks_checkpoints_once_and_rolls_back_on_failure(
    env: SimpleNamespace, write_fails: bool
) -> None:
    book_id, completed = await create_and_complete(env)
    job_id = completed.data.job.id
    await env.service.begin_job(job_id)
    chunks = [Chunk(
        ord=0, text="原文", heading_path=(), page_start=1, page_end=1,
        char_start=0, char_end=2, page_spans=(), strategy_version="structure-v1",
    )]
    commits = env.session.commits
    rollbacks = env.session.rollbacks

    if write_fails:
        env.chunks.replace.side_effect = RuntimeError("insert failed")
        with pytest.raises(RuntimeError, match="insert failed"):
            await env.service.save_job_chunks(job_id, chunks)
        assert env.session.rollbacks == rollbacks + 1
        assert env.session.commits == commits
        assert env.jobs.jobs[job_id].progress == 0
    else:
        await env.service.save_job_chunks(job_id, chunks)
        await env.service.save_job_chunks(job_id, chunks)
        env.chunks.replace.assert_awaited_once_with(book_id, chunks)
        job = env.jobs.jobs[job_id]
        assert (job.stage, job.progress) == (JobStage.SLICE, constants.CHUNKS_SAVED_PROGRESS)
        assert job.finished_at is None
        assert env.books.books[book_id].status == BookStatus.PARSING


async def test_job_progress_drives_book_status(
    env: SimpleNamespace,
) -> None:
    book_id, completed = await create_and_complete(env)
    job_id = completed.data.job.id

    started = await env.service.begin_job(job_id)
    assert started.started_at is not None

    await env.service.update_job_progress(
        job_id,
        stage=JobStage.SLICE,
        progress=50,
    )
    assert env.books.books[book_id].status == BookStatus.PARSING.value

    await env.service.update_job_progress(
        job_id,
        stage=JobStage.INDEX,
        progress=80,
    )
    assert env.books.books[book_id].status == BookStatus.INDEXING.value

    finished = await env.service.finish_job(job_id)
    assert finished.stage == JobStage.DONE.value
    assert finished.progress == 100
    assert finished.finished_at is not None
    assert env.books.books[book_id].status == BookStatus.READY.value
    assert env.books.books[book_id].ingest_error is None


async def test_job_progress_cannot_go_backwards(env: SimpleNamespace) -> None:
    _book_id, completed = await create_and_complete(env)
    job_id = completed.data.job.id
    await env.service.update_job_progress(
        job_id,
        stage=JobStage.SLICE,
        progress=50,
    )

    with pytest.raises(InvalidArgument):
        await env.service.update_job_progress(
            job_id,
            stage=JobStage.PARSE,
            progress=40,
        )


async def test_fail_job_sets_ingest_error_and_allows_retry(
    env: SimpleNamespace,
) -> None:
    book_id, completed = await create_and_complete(env)
    job_id = completed.data.job.id

    failed = await env.service.fail_job(
        job_id,
        code="ENCRYPTED_PDF",
        message="PDF 有密码保护",
    )

    assert failed.error is not None
    assert failed.error.code == "ENCRYPTED_PDF"
    assert env.books.books[book_id].status == BookStatus.FAILED.value
    assert env.books.books[book_id].ingest_error["code"] == "ENCRYPTED_PDF"

    retried = await env.service.start_ingest("user_1", book_id)
    assert retried.status_code == 202
    assert retried.data.job.type == JobType.INGEST.value
    assert env.books.books[book_id].status == BookStatus.PARSING.value
    assert env.books.books[book_id].ingest_error is None


async def test_enqueue_failure_marks_book_failed(
    env: SimpleNamespace,
) -> None:
    created = await env.service.create_book("user_1", make_create_request())
    book_id = created.data.book.id
    book = env.books.books[book_id]
    env.storage.infos[book.storage_path] = ObjectInfo(
        size=book.file_size,
        sha256=book.file_sha256,
    )
    env.queue.fail = True

    with pytest.raises(IngestEnqueueFailed):
        await env.service.complete_upload(
            "user_1",
            book_id,
            UploadCompleteRequest(sha256=SHA, size=12),
        )

    assert env.books.books[book_id].status == BookStatus.FAILED.value
    job = next(iter(env.jobs.jobs.values()))
    assert job.error["code"] == "INGEST_ENQUEUE_FAILED"


# --------------------------------------------------------------------------- #
# 查询与归属
# --------------------------------------------------------------------------- #


async def test_get_latest_job(env: SimpleNamespace) -> None:
    book_id, completed = await create_and_complete(env)

    result = await env.service.get_latest_job("user_1", book_id)

    assert result.job.id == completed.data.job.id
    assert result.book_status == BookStatus.PARSING.value


async def test_require_ready_blocks_unfinished_book(
    env: SimpleNamespace,
) -> None:
    insert_book(env, book_id="book_parsing", status=BookStatus.PARSING)

    with pytest.raises(BookNotReady):
        await env.service.require_ready("user_1", "book_parsing")


async def test_require_ready_returns_ready_book(
    env: SimpleNamespace,
) -> None:
    insert_book(env, book_id="book_ready", status=BookStatus.READY)

    book = await env.service.require_ready("user_1", "book_ready")

    assert book.id == "book_ready"
    assert book.status == BookStatus.READY.value


async def test_get_job_hides_other_users_resource(
    env: SimpleNamespace,
) -> None:
    _book_id, completed = await create_and_complete(env)

    with pytest.raises(JobNotFound):
        await env.service.get_job("user_2", completed.data.job.id)


async def test_get_book_hides_other_users_resource(
    env: SimpleNamespace,
) -> None:
    insert_book(env, book_id="book_ready")

    with pytest.raises(BookNotFound):
        await env.service.get_book("user_2", "book_ready")


# --------------------------------------------------------------------------- #
# worker 任务上下文
# --------------------------------------------------------------------------- #


async def test_get_job_context_returns_file_and_job_fields(
    env: SimpleNamespace,
) -> None:
    book_id, completed = await create_and_complete(env)
    book = env.books.books[book_id]

    context = await env.service.get_job_context(completed.data.job.id)

    assert context.job_id == completed.data.job.id
    assert context.book_id == book_id
    assert context.user_id == "user_1"
    assert context.job_type == JobType.INGEST.value
    assert context.mode == IngestMode.RESUME.value
    assert context.storage_path == book.storage_path
    assert context.file_name == "zhuangzi.pdf"
    assert context.file_mime == "application/pdf"


async def test_get_job_context_unknown_job_raises(
    env: SimpleNamespace,
) -> None:
    with pytest.raises(JobNotFound):
        await env.service.get_job_context("job_missing")


async def test_get_job_context_rejects_deleted_book(
    env: SimpleNamespace,
) -> None:
    book_id, completed = await create_and_complete(env)
    env.books.books[book_id].status = BookStatus.DELETED.value

    with pytest.raises(InvalidState):
        await env.service.get_job_context(completed.data.job.id)


async def test_get_job_context_requires_storage_path(
    env: SimpleNamespace,
) -> None:
    book_id, completed = await create_and_complete(env)
    env.books.books[book_id].storage_path = None

    with pytest.raises(InvalidState):
        await env.service.get_job_context(completed.data.job.id)
