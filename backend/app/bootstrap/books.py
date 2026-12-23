from ai_read_harness.scheduler import WorkflowRegistry
from app.books.indexing import SearchIndex
from app.books.service import Library
from app.books.workflow import IngestWorkflow, IngestTask
from app.infrastructure.postgres.books import PostgresBooks, publish_book
from app.infrastructure.postgres.reading import PostgresSessions, publish_turn
from app.reading.service import ReadingService
from app.reading.tasks import ReadingTask
from app.infrastructure.postgres.notes import PostgresNotes, freeze
from app.notes.service import Notebook
from .tasks import TaskBindings


def bind_books(
    pool,
    index: SearchIndex | None = None,
    *,
    reading_factory=None,
    reading_model=None,
    web_search=None,
    guest_keys=None,
    site_budget=None,
    external=None,
    guest_storage_mib=1024,
    runtime=None,
):
    cloud, ocr = external or (None, None)
    library = Library(
        PostgresBooks(pool, guest_storage_mib), index or SearchIndex(), cloud
    )
    workflow = IngestWorkflow(library.store, library.index, cloud, ocr)
    registry = WorkflowRegistry()
    registry.register(identity=workflow.identity, factory=lambda: workflow)
    notes = PostgresNotes(pool)
    reading = ReadingService(PostgresSessions(pool), library, notes)
    notebook = Notebook(notes, library, reading.sessions)
    definitions = {"books.ingest": IngestTask(workflow)}
    writers = {"books.ingest": publish_book}
    if reading_model is not None or guest_keys is not None:
        from ai_read_harness.agent import AgentRunner
        from ai_read_harness.agent.strategies.react import REACT
        from ai_read_harness.runtime.execution import AgentExecutionFactory
        from app.reading.workflow import ReadingWorkflow

        adapter, name = reading_model or (None, "deepseek-v4-flash")
        runner = AgentRunner(graph=REACT, host=AgentExecutionFactory(runtime=runtime))

        def reading_factory(library):
            return ReadingWorkflow(
                reading,
                runner,
                adapter,
                name,
                guest_keys.adapter if guest_keys else None,
                web_search=web_search,
            )

    if reading_factory is not None:

        def build():
            return reading_factory(library)

        reader = build()
        registry.register(identity=reader.identity, factory=build)
        definitions["reading.ask"] = ReadingTask(reading, reader)

        async def admit(conn, task):
            # Only new admissions need a live grant. Status and cancellation survive revocation.
            generation = task.input.get("key_generation")
            if guest_keys:
                guest_keys.require(task.user_id, generation)
            elif generation is not None:
                from app.reading.models import InvalidReading

                raise InvalidReading()
            if site_budget:
                await site_budget.check(conn)
            await freeze(conn, task)

        writers["reading.ask"] = publish_turn

    async def admit_book(conn, task):
        if task.input.get("external") and cloud is None:
            from app.books.models import InvalidBook

            raise InvalidBook("云端文档处理尚未开启")

    admissions = {"books.ingest": admit_book}
    if reading_factory is not None:
        admissions["reading.ask"] = admit
    return (
        library,
        reading,
        TaskBindings(
            registry=registry,
            definitions=definitions,
            writers=writers,
            admissions=admissions,
            notebook=notebook,
        ),
    )
