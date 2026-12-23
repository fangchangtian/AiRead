"""Bounded, process-local previews. Never used as a source of completed turns."""

import asyncio
import json
from dataclasses import dataclass, field

from app.tasks.status import public_snapshot
from .models import Question


@dataclass
class Preview:
    attempt: int
    text: str = ""
    tools: list[str] = field(default_factory=list)
    phase: str = "准备上下文"

    def model(self):
        self.phase = "模型处理中"
        self.text = ""

    def tool(self, name):
        self.phase = "联网搜索中" if name == "web__search" else "查阅书籍"
        if len(self.tools) < 100:
            self.tools.append(name)

    def append(self, part):
        self.phase = "生成回答"
        self.text = (self.text + part)[:32000]

    def event(self):
        # Hide partial citation syntax until business validation has succeeded.
        text = self.text.split("[[", 1)[0].rstrip("[")
        return (
            "data: "
            + json.dumps(
                dict(phase=self.phase, tools=self.tools, text=text), ensure_ascii=False
            )
            + "\n\n"
        )


async def events(runtime, user, task_id):
    previous = None
    while True:
        task = await runtime.tasks.get(user_id=user, task_id=task_id)
        status = (await public_snapshot(task, runtime.runs)).status
        if status not in ("queued", "running"):
            yield "event: end\ndata: {}\n\n"
            return
        preview = runtime.reading.previews.get((user, task.run_id))
        if preview and status == "running":
            run = await runtime.runs.verify_submission(task.submission())
            if run.last_attempt == preview.attempt:
                q = Question.model_validate(task.input)
                if q.note_ids:
                    session = await runtime.reading.authorize(user, q)
                    await runtime.reading.notes.check(user, session.book_id, q.note_ids)
                frame = preview.event()
                if frame != previous:
                    yield frame
                    previous = frame
        await asyncio.sleep(0.22)
