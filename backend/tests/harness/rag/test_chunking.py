import pytest

from ai_read_harness.rag.chunking.options import ChunkingOptions
from ai_read_harness.rag.chunking.chunker import chunk_document
from ai_read_harness.rag.parsing.types import Block, ParsedDocument


def _settings(**overrides):
    return ChunkingOptions(
        **{
            "min_chars": 10,
            "target_chars": 20,
            "max_chars": 30,
            "overlap_sentences": 0,
            "semantic_min_gap_chars": 10,
            **overrides,
        }
    )


@pytest.mark.asyncio
async def test_chunk_spans_pages_and_keeps_question_with_answer():
    blocks = (
        Block("paragraph", "为什么叫作无为？", page=12, page_char_start=100),
        Block(
            "paragraph", "无为指的是顺应事物本身的变化。", page=13, page_char_start=0
        ),
        Block("paragraph", "换一个问题，怎样理解自由？", page=13, page_char_start=17),
    )
    chunks = await chunk_document(ParsedDocument(blocks, "pymupdf"), _settings())
    assert len(chunks) == 2
    assert chunks[0].text == f"{blocks[0].text}\n\n{blocks[1].text}"
    assert [(span.page, span.start, span.end) for span in chunks[0].page_spans] == [
        (12, 100, 100 + len(blocks[0].text)),
        (13, 0, len(blocks[1].text)),
    ]
    text = "\n\n".join(block.text for block in blocks)
    assert all(
        text[chunk.char_start : chunk.char_end] == chunk.text for chunk in chunks
    )


@pytest.mark.asyncio
async def test_unpunctuated_text_obeys_size_bound_with_overlap():
    text = "长" * 101
    document = ParsedDocument((Block("paragraph", text),), "text")
    chunks = await chunk_document(document, _settings(overlap_sentences=2))
    assert all(0 < len(chunk.text) <= 30 for chunk in chunks)
    assert chunks[-1].char_end == len(text)
    assert all(
        left.char_end >= right.char_start for left, right in zip(chunks, chunks[1:])
    )


class _TopicEmbedder:
    async def embed(self, texts):
        return [
            [1.0, 0.0]
            if "甲" in (text[-2:] if i % 2 == 0 else text[:2])
            else [0.0, 1.0]
            for i, text in enumerate(texts)
        ]


@pytest.mark.asyncio
async def test_semantic_break_can_split_two_topics_that_fit_in_one_chunk():
    blocks = tuple(Block("paragraph", char * 8 + "。") for char in "甲甲乙乙")
    document = ParsedDocument(blocks, "text")
    settings = _settings(max_chars=50, target_chars=25)
    assert settings.strategy == "legacy"
    baseline = await chunk_document(document, settings)
    semantic = await chunk_document(document, settings, embedder=_TopicEmbedder())
    assert len(baseline) == 1
    assert all(chunk.strategy_version == "semantic-v1" for chunk in semantic)
    assert [chunk.text for chunk in semantic] == [
        "\n\n".join(block.text for block in blocks[:2]),
        "\n\n".join(block.text for block in blocks[2:]),
    ]


class _ParagraphEmbedder:
    def __init__(self, vectors):
        self.vectors = vectors
        self.inputs = []

    async def embed(self, texts):
        self.inputs.extend(texts)
        return [self.vectors[text] for text in texts]


def _paragraph_settings(**overrides):
    return _settings(
        **{
            "strategy": "paragraph-v2",
            "min_chars": 10,
            "target_chars": 80,
            "max_chars": 120,
            "paragraph_min_chars": 8,
            "paragraph_max_chars": 100,
            "overlap_sentences": 1,
            **overrides,
        }
    )


@pytest.mark.parametrize(
    ("strategy", "version"),
    [("legacy", "structure-v1"), ("paragraph-v2", "paragraph-structure-v2")],
)
@pytest.mark.asyncio
async def test_missing_embedder_matches_disabled_semantics(strategy, version):
    document = ParsedDocument(
        tuple(Block("paragraph", char * 8 + "。") for char in "甲甲乙乙"),
        "text",
    )
    embedder = _ParagraphEmbedder({})
    disabled = await chunk_document(
        document,
        _settings(strategy=strategy, semantic_enabled=False),
        embedder=embedder,
    )
    missing = await chunk_document(document, _settings(strategy=strategy))

    assert embedder.inputs == []
    assert missing == disabled
    assert {chunk.strategy_version for chunk in missing} == {version}


@pytest.mark.asyncio
async def test_paragraph_structure_keeps_lecture_examples_and_question_with_answer():
    claim = "最新的一次轮回，我国这个轮回就在本世纪初叶。"
    example = "就问你2012年之后的反腐败反的是什么？难道不是财阀吗？"
    topic = "所以为什么我们讲韩愈呢？"
    han_yu = "韩愈重视机会平等。"
    transition = "我在这里再多说两句吧，新时代有没有韩愈遇到的问题啊？"
    answer = "有的。我们来谈香港的案例。"
    blocks = (
        Block("paragraph", claim, page=12, page_char_start=0),
        Block(
            "paragraph",
            example + topic + han_yu + transition,
            page=12,
            page_char_start=len(claim) + 2,
        ),
        Block("paragraph", answer, page=13, page_char_start=0),
    )
    document = ParsedDocument(blocks, "pymupdf")
    embedder = _ParagraphEmbedder({})
    chunks = await chunk_document(
        document, _paragraph_settings(semantic_enabled=False), embedder=embedder
    )
    assert embedder.inputs == []
    assert [chunk.text for chunk in chunks] == [
        f"{claim}\n\n{example}",
        topic + han_yu,
        f"{transition}\n\n{answer}",
    ]
    assert [span.page for span in chunks[-1].page_spans] == [12, 13]
    assert chunks[-1].page_spans[0].start == len(claim) + 2 + len(
        example + topic + han_yu
    )
    assert all(chunk.strategy_version == "paragraph-structure-v2" for chunk in chunks)
    text = "\n\n".join(block.text for block in blocks)
    assert all(
        text[chunk.char_start : chunk.char_end] == chunk.text for chunk in chunks
    )
    assert all(
        left.char_end <= right.char_start for left, right in zip(chunks, chunks[1:])
    )


@pytest.mark.asyncio
async def test_short_paragraph_follows_the_stronger_neighbor():
    rows = ("左侧先介绍了背景和来历。", "税改。", "右侧详细介绍如何进行税改。")
    document = ParsedDocument(tuple(Block("paragraph", row) for row in rows), "text")
    embedder = _ParagraphEmbedder(
        dict(zip(rows, ([0.8, 0.6], [1, 0], [1, 0]), strict=True))
    )
    chunks = await chunk_document(document, _paragraph_settings(), embedder=embedder)
    assert [chunk.text for chunk in chunks] == [rows[0], "\n\n".join(rows[1:])]
    assert embedder.inputs == list(rows)
    assert all(chunk.strategy_version == "paragraph-v2" for chunk in chunks)


@pytest.mark.asyncio
async def test_paragraph_merge_checks_similarity_with_the_whole_chunk():
    rows = tuple(char * 10 + "。" for char in "甲乙丙")
    document = ParsedDocument(tuple(Block("paragraph", row) for row in rows), "text")
    embedder = _ParagraphEmbedder(
        dict(zip(rows, ([1, 0], [0.8, 0.6], [0.28, 0.96]), strict=True))
    )
    chunks = await chunk_document(
        document, _paragraph_settings(paragraph_similarity=0.75), embedder=embedder
    )
    assert [chunk.text for chunk in chunks] == ["\n\n".join(rows[:2]), rows[2]]


@pytest.mark.asyncio
async def test_paragraph_limits_and_heading_boundaries():
    text = "长" * 101
    document = ParsedDocument(
        (
            Block("paragraph", text),
            Block("heading", "下一章", level=1),
            Block("paragraph", "正文。"),
        ),
        "text",
    )
    settings = _paragraph_settings(
        target_chars=20, max_chars=30, paragraph_max_chars=23
    )
    structure = await chunk_document(document, settings)
    assert [len(chunk.text) for chunk in structure[:-1]] == [23, 23, 23, 23, 9]

    class _UniformEmbedder:
        async def embed(self, texts):
            return [[1, 0] for _ in texts]

    chunks = await chunk_document(document, settings, embedder=_UniformEmbedder())
    assert all(len(chunk.text) <= 30 for chunk in chunks)
    assert "".join(chunk.text for chunk in chunks[:-1]) == text
    assert chunks[-1].heading_path == ("下一章",)
    assert chunks[-1].text == "下一章\n\n正文。"
