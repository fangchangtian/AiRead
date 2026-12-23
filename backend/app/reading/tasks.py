"""Task hooks. Reading Workflow composition belongs to the host."""

import asyncio
from .memory.retrieval import recall
from pydantic import ValidationError
from ai_read_harness.agent.result import AgentCompleted, AgentStopped
from app.tasks.delivery import DeliveryRejected
from app.shared.ids import new_ulid
from .citations.collector import ReadingCompleted
from .citations.validator import validate
from .models import InvalidReading, Question, ReadingInput, SelectedNote


class ReadingTask:
    def __init__(self, service, workflow):
        self.service = service
        self.workflow = workflow

    async def authorize(self, request):
        try:
            question = Question.model_validate(request.input)
        except ValidationError as exc:
            raise InvalidReading() from exc
        if question.web_query and getattr(self.workflow, "web_search", None) is None:
            raise InvalidReading()
        await self.service.authorize(request.user_id, question)

    def ordering_key(self, request):
        return "reading:" + request.input["session_id"]

    async def prepare_input(self, task):
        question = Question.model_validate(task.input)
        session = await self.service.sessions.get(task.user_id, question.session_id)
        history = await self.service.sessions.history(task.user_id, question.session_id)
        notes = []
        if question.note_ids:
            if not self.service.notes:
                raise InvalidReading()
            notes = await self.service.notes.frozen(
                task.user_id, session.book_id, task.task_id, question.note_ids
            )
            try:
                notes = [SelectedNote.model_validate(n) for n in notes]
            except ValidationError as exc:
                raise InvalidReading() from exc
        history, memories = await asyncio.to_thread(recall, question, history)
        return ReadingInput(
            notes=notes,
            memories=[
                t.model_copy(update={"citations": [], "citation_warnings": []})
                for t in memories
            ],
            user_id=task.user_id,
            book_id=session.book_id,
            request=question,
            # Never carry source cards into another Run, including inherited turns.
            history=[
                turn.model_copy(update={"citations": [], "citation_warnings": []})
                for turn in history
            ],
        )

    async def validate_output(self, task, output):
        if isinstance(output, AgentStopped):
            return output
        if not isinstance(output, AgentCompleted) or "\0" in output.answer:
            raise DeliveryRejected()
        question = Question.model_validate(task.input)
        session = await self.service.authorize(task.user_id, question)
        if question.note_ids:
            await self.service.notes.check(
                task.user_id, session.book_id, question.note_ids
            )
        if isinstance(output, ReadingCompleted):
            if output.run_id != task.run_id:
                raise DeliveryRejected()
            records = output.evidence
        elif self.workflow.identity.name != "reading.ask":
            # Independent host Workflows without receipts cannot issue verified citations.
            records = ()
        else:
            raise DeliveryRejected()
        version, body, _ = await self.service.books.store.document(
            task.user_id, session.book_id, question.version_id
        )
        if (
            version.book_id != session.book_id
            or version.version_id != question.version_id
        ):
            raise DeliveryRejected()
        bound = question.readable_end
        return {
            **(
                {"web_sources": [s.model_dump() for s in output.web_sources]}
                if isinstance(output, ReadingCompleted)
                and output.web_sources is not None
                else {}
            ),
            **(
                {"web_used": output.web_used}
                if question.web_query and isinstance(output, ReadingCompleted)
                else {}
            ),
            **(
                {"web_queries": list(output.web_queries)}
                if question.web_query and isinstance(output, ReadingCompleted)
                else {}
            ),
            "turn_id": new_ulid(),
            "usage": dict(
                **output.usage.model_dump(), total_tokens=output.usage.total_tokens
            ),
            "session_id": task.input["session_id"],
            **validate(
                output.answer,
                records,
                version,
                body,
                version.length if bound is None else bound,
            ),
        }
