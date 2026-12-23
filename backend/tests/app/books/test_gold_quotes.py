import json
from pathlib import Path

from ai_read_harness.rag.chunking.chunker import chunk_document
from ai_read_harness.rag.chunking.options import ChunkingOptions
from ai_read_harness.rag.parsing.registry import parse_document
from ai_read_harness.rag.parsing.txt import decode_text, text_to_blocks
from ai_read_harness.rag.parsing.types import ParseInput

CASES_PATH = Path(__file__).with_name("cases.json")


def text_source(raw):
    return "\n\n".join(block.text.strip() for block in text_to_blocks(decode_text(raw)))


def load_fixture():
    return json.loads(CASES_PATH.read_bytes())


async def test_gold_quotes_and_offsets_match_real_txt_chunks():
    fixture = load_fixture()
    for role, book in fixture["books"].items():
        raw = book["text"].encode()
        document = await parse_document(
            ParseInput(role, f"{role}.txt", "text/plain", raw)
        )
        source = text_source(raw)
        for strategy in ("legacy", "paragraph-v2"):
            chunks = await chunk_document(document, ChunkingOptions(strategy=strategy))
            assert all(
                source[chunk.char_start : chunk.char_end] == chunk.text
                for chunk in chunks
            )
            for case in fixture["turns"]:
                if case["book"] == role and case["quote"]:
                    assert any(case["quote"] in chunk.text for chunk in chunks), case[
                        "id"
                    ]
