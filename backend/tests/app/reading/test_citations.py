import asyncio
import json
from types import SimpleNamespace

import pytest

from ai_read_harness.agent.receipts import record_request, restore_requests
from ai_read_harness.checkpoints import InvalidCheckpoint, RecoveryResourceMissing
from ai_read_harness.models import ModelMessage
from app.reading.agent.tools import read
from app.reading.citations.collector import ReadingReceipts
from app.reading.citations.validator import validate
from app.tasks.delivery import DeliveryRejected
from tests.app.reading.test_agent import VERSION, BODY


def request(row):
    data = dict(
        citation_id=row["citation_id"],
        char_start=row["start"],
        char_end=row["end"],
        text=row["text"],
    )
    return SimpleNamespace(
        messages=[
            ModelMessage(role="user", content=json.dumps({"references": [data]})),
            ModelMessage(role="assistant", content="history"),
            ModelMessage(
                role="user",
                content=json.dumps(
                    {
                        "task": json.dumps(data),
                        "references": [data] if row["start"] == 0 else [],
                    }
                ),
            ),
        ]
    )


def source():
    item = read(VERSION, BODY, 6, {"start": 0})
    collector = ReadingReceipts()
    collector.restore((collector.project(request(item)),))
    return item["citation_id"], collector.evidence


def test_only_projected_rows_and_current_run():
    row = read(VERSION, BODY, 6, {"start": 1})
    assert ReadingReceipts().project(request(row)) == {"rows": []}
    result = validate("观点[[cite:" + row["citation_id"] + "]]", (), VERSION, BODY, 6)
    assert result == dict(
        answer="观点", citations=[], citation_warnings=["UNVERIFIED_CITATION_REMOVED"]
    )


def test_precise_and_ambiguous():
    key, items = source()
    result = validate(
        f"🌿[[cite:{key}|原文]][[quote:{key}|原文]][[cite:{key}|可读]]",
        items,
        VERSION,
        BODY,
        6,
    )
    assert result["answer"] == "🌿[1]“原文”[1][2]"
    exact, broad = result["citations"]
    assert exact["precision"] == "excerpt" and exact["offsets"] == [1, 8]
    assert exact["anchor"]["start"] == 2 and exact["anchor"]["end"] == 4
    assert broad["precision"] == "passage" and broad["text"] == BODY[:6]
    assert result["citation_warnings"] == ["AMBIGUOUS_EXCERPT"]
    assert "秘密" not in str(result)


@pytest.mark.parametrize(
    "answer",
    [
        "[[quote:fake|原文]]",
        "[[cite:fake]]",
        "无法分离[[quote:bad",
        "[[cite:x[[cite:y]]",
        "泄露ref-" + "a" * 24,
    ],
)
def test_unsafe_answer(answer):
    with pytest.raises(DeliveryRejected):
        validate(answer, (), VERSION, BODY, 6)


def test_changed_source_or_authorization():
    key, items = source()
    for v, body, end in [
        (VERSION, BODY, 5),
        (VERSION, "错" + BODY[1:], 6),
        (VERSION.model_copy(update={"version_id": "new"}), BODY, 6),
    ]:
        with pytest.raises(DeliveryRejected):
            validate(f"解释[[cite:{key}]]", items, v, body, end)
    with pytest.raises(DeliveryRejected):
        validate(f"[[quote:{key}|秘密]]", items, VERSION, BODY, 6)
    with pytest.raises(DeliveryRejected):
        validate(f"作者说“伪造”[[cite:{key}]]", items, VERSION, BODY, 6)
    bad = validate(f"观点[[cite:{key}|编造]]", items, VERSION, BODY, 6)
    assert bad["citation_warnings"] and not bad["citations"]


def test_layout_whitespace_restores_verbatim_quotes_and_offsets():
    body = "可\n读 原文秘密"
    row = read(VERSION, body, 6, {"start": 0})
    collector = ReadingReceipts()
    collector.restore((collector.project(request(row)),))
    key = row["citation_id"]
    answer = f"🌿“可读原文”。[[cite:{key}]]与[[quote:{key}|可读原文]]"
    result = validate(answer, collector.evidence, VERSION, body, 6)
    [card] = result["citations"]
    assert card["text"] == body[:6]
    assert result["answer"] == "🌿“可\n读 原文”。[1]与“可\n读 原文”[1]"
    assert card["offsets"] == [
        result["answer"].index("[1]"),
        result["answer"].rindex("[1]"),
    ]
    for fake in ("可读，原文", "可读文", "可读原文秘密"):
        with pytest.raises(DeliveryRejected):
            validate(f"“{fake}”[[cite:{key}]]", collector.evidence, VERSION, body, 6)


def test_ambiguous_layout_cannot_grant_a_quote():
    body = "可 读可\n读秘密"
    row = read(VERSION, body, 6, {"start": 0})
    collector = ReadingReceipts()
    collector.restore((collector.project(request(row)),))
    with pytest.raises(DeliveryRejected):
        validate(
            f"“可读”[[cite:{row['citation_id']}]]", collector.evidence, VERSION, body, 6
        )


def test_receipts_preserve_earlier_projection_and_require_every_step():
    class Storage:
        context = SimpleNamespace(run_id="r")

        def __init__(self):
            self.rows = {}

        async def load(self, key):
            return self.rows.get(key)

        async def commit(self, snapshot):
            return self.rows.setdefault(snapshot.key, snapshot)

    async def run():
        storage = Storage()
        collector = ReadingReceipts()
        first = request(read(VERSION, BODY, 6, {"start": 0}))
        second = request(read(VERSION, BODY, 6, {"start": 1}))
        await record_request(storage, 1, collector, first)
        with pytest.raises(InvalidCheckpoint):
            await record_request(storage, 1, collector, second)
        with pytest.raises(RecoveryResourceMissing):
            await restore_requests(storage, 2, collector)
        await record_request(storage, 2, collector, second)
        restored = ReadingReceipts()
        await restore_requests(storage, 2, restored)
        assert restored.evidence == source()[1]

    asyncio.run(run())
