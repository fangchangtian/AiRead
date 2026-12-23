"""One frozen reading question per Run. The same Runtime owns both entries."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from pydantic import TypeAdapter
from ai_read_harness.agent import AgentDependencies, AgentRunner, AgentStopped
from ai_read_harness.checkpoints import WorkflowIdentity
from ai_read_harness.contracts import canonical_json
from ai_read_harness.models import ModelAdapter
from ai_read_harness.workflows import PydanticInputCodec
from app.books.reading import visible_version
from .citations.collector import ReadingCompleted, ReadingReceipts
from .models import ReadingInput, InvalidReading
from .service import ReadingService
from .preview import Preview
from .agent.config import configuration
from .agent.input import build_input
from .agent.context import reading_pipeline
from .agent.tools import Access, ReadingToolScope, registry


class ResultCodec:
    version = "2"

    def encode(self, value):
        return value.model_dump(mode="json")

    def decode(self, payload):
        return TypeAdapter(ReadingCompleted | AgentStopped).validate_json(
            canonical_json(payload)
        )


@dataclass(frozen=True)
class ReadingWorkflow:
    service: ReadingService
    runner: AgentRunner
    model: ModelAdapter | None
    model_name: str
    guest_adapter: Callable[[str, str | None], ModelAdapter] | None = None
    web_search: Callable | None = None
    identity = WorkflowIdentity(name="reading.ask", version="3")
    input_codec = PydanticInputCodec(ReadingInput, version="2")
    output_codec = ResultCodec()

    async def run(self, input, *, context):
        return await self._execute(self.runner.run, input, context)

    async def resume(self, input, *, context):
        return await self._execute(self.runner.resume, input, context)

    async def _execute(self, entry, snapshot, context):
        await context.ensure_active()
        run = context.run_context
        key = (snapshot.user_id, run.run_id)
        preview = Preview(run.attempt)
        current = self.service.previews.get(key)
        if current is None or current.attempt < run.attempt:
            self.service.previews[key] = preview
        try:
            return await self._invoke(entry, snapshot, context, preview)
        finally:
            if self.service.previews.get(key) is preview:
                self.service.previews.pop(key, None)

    async def _invoke(self, entry, snapshot, context, preview):
        user, book, q = snapshot.user_id, snapshot.book_id, snapshot.request
        if self.guest_adapter:
            adapter = self.guest_adapter(user, q.key_generation)
        elif q.key_generation is not None or self.model is None:
            raise InvalidReading()
        else:
            adapter = self.model
        session = await self.service.authorize(user, q)
        if session.book_id != book:
            raise InvalidReading()
        store = self.service.books.store
        title = (await store.get(user, book)).title
        version, body, _ = await store.document(user, book, q.version_id)
        bound = version.length if q.readable_end is None else q.readable_end
        scope = ReadingToolScope(user, book, q.version_id, q.reading_scope, bound)
        access = Access(
            self.service.books,
            scope,
            self.service.notes if q.note_ids else None,
            tuple(q.note_ids),
            preview,
        )
        if q.note_ids:
            if not self.service.notes:
                raise InvalidReading()
            await self.service.notes.check(user, book, q.note_ids)
        receipts = ReadingReceipts()
        tools = registry(access)
        if q.web_query:
            if self.web_search is None or q.reading_scope != "FULL_BOOK":
                raise InvalidReading()
            from .agent.tools.web import bind_search

            bind_search(
                tools,
                self.web_search,
                q.web_query.strip(),
                preview,
                snapshot.web_results,
            )
        dependencies = AgentDependencies(
            receipts=receipts,
            model=adapter,
            registry=tools,
            context_builder=reading_pipeline(),
            checks=(access,),
        )
        result = await entry(
            context=context,
            on_text=preview.append,
            input=build_input(
                snapshot,
                title,
                visible_version(version, body, bound),
                body[:bound],
                bound,
            ),
            config=configuration(self.model_name, web=bool(q.web_query)),
            dependencies=dependencies,
            resource_scope={**asdict(scope), "session_id": q.session_id},
        )
        if isinstance(result, AgentStopped):
            return result
        if receipts.evidence is None:
            raise InvalidReading()
        return ReadingCompleted(
            answer=result.answer,
            usage=result.usage,
            run_id=context.run_context.run_id,
            evidence=receipts.evidence,
            web_used=receipts.web_used,
            web_sources=receipts.web_sources,
        )
