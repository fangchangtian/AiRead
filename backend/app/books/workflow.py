import asyncio
import subprocess
from hashlib import sha256
from importlib.metadata import version

from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import Contract, canonical_json
from ai_read_harness.run.result import RunFailure
from ai_read_harness.workflows import PydanticInputCodec, PydanticOutputCodec
from app.tasks.delivery import DeliveryRejected
from .models import InvalidBook
from .parsing import DocumentRejected, NeedsOCR, ParserUnavailable, from_ocr, parse

PARSER = "source-v2-pymupdf-" + version("PyMuPDF")


CLOUD_PARSER = PARSER + "+mineru-page-v1"


class Ingest(Contract):
    user_id: str
    book_id: str
    parser: str
    recipe: str


class Indexed(Contract):
    book_id: str
    version_id: str
    index_id: str


class IngestWorkflow:
    public_failures = {
        ParserUnavailable: RunFailure(code="BOOK_PARSER_UNAVAILABLE", message="解析组件不可用"),
        DocumentRejected: RunFailure(code="BOOK_PARSE_FAILED", message="文档解析失败"),
        NeedsOCR: RunFailure(code="BOOK_OCR_REQUIRED", message="文档需要文字识别"),
        subprocess.TimeoutExpired: RunFailure(code="BOOK_PARSE_TIMEOUT", message="文档解析超时"),
    }
    identity = WorkflowIdentity(name="books.ingest", version="1")
    input_codec = PydanticInputCodec(Ingest, version="1")
    output_codec = PydanticOutputCodec(Indexed, version="1")

    def __init__(self, store, index, cloud=None, ocr=None):
        self.cloud = cloud
        self.ocr = ocr
        self.store = store
        self.index = index

    async def run(self, input, *, context):
        await context.ensure_active()
        external = input.parser == CLOUD_PARSER
        index = self.cloud if external else self.index
        if (
            input.parser not in {PARSER, CLOUD_PARSER}
            or index is None
            or input.recipe != index.recipe
        ):
            raise InvalidBook()
        fmt, data, digest = await self.store.source(input.user_id, input.book_id)
        try:
            doc = await asyncio.to_thread(parse, fmt, data)
        except NeedsOCR as exc:
            if not external or not self.ocr or fmt != "pdf" or exc.page_count > 200:
                raise
            await context.ensure_active()
            rows = await self.ocr.extract(data)
            doc = await asyncio.to_thread(from_ocr, rows, exc.page_count)
        await context.ensure_active()
        version_id = await asyncio.to_thread(
            lambda: sha256((digest + canonical_json(doc)).encode()).hexdigest()
        )
        chunks = await index.build(
            doc["text"],
            context,
            pages=doc["pages"],
            levels={c["start"]: c["level"] for c in doc["chapters"]},
        )
        index_id = sha256(
            version_id.encode() + input.recipe.encode() + chunks
        ).hexdigest()
        await context.ensure_active()
        await self.store.stage(
            input.user_id,
            input.book_id,
            version_id,
            doc,
            index_id,
            input.recipe,
            chunks,
        )
        return Indexed(book_id=input.book_id, version_id=version_id, index_id=index_id)

    async def resume(self, input, *, context):
        if input.parser == CLOUD_PARSER:
            raise InvalidBook("外部处理结果待确认，请手动重试")
        # Rebuilding immutable, unpublished artifacts cannot switch the live index.
        return await self.run(input, context=context)


class IngestTask:
    def __init__(self, workflow):
        self.workflow = workflow

    async def authorize(self, request):
        if (
            set(request.input) not in ({"book_id"}, {"book_id", "external"})
            or type(request.input.get("external", False)) is not bool
            or not isinstance(request.input["book_id"], str)
            or len(request.input["book_id"]) != 32
            or not request.input["book_id"].isalnum()
        ):
            raise InvalidBook()
        await self.workflow.store.get(request.user_id, request.input["book_id"])

    def ordering_key(self, request):
        return "books:" + request.input["book_id"]

    async def prepare_input(self, task):
        external = task.input.get("external", False)
        if external and not self.workflow.cloud:
            raise InvalidBook()
        return Ingest(
            user_id=task.user_id,
            book_id=task.input["book_id"],
            parser=CLOUD_PARSER if external else PARSER,
            recipe=(self.workflow.cloud if external else self.workflow.index).recipe,
        )

    async def validate_output(self, task, output):
        if output.book_id != task.input["book_id"]:
            raise DeliveryRejected()
        return output.model_dump()
