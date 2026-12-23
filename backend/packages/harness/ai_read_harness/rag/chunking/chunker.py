from ai_read_harness.rag.parsing.types import ParsedDocument
from ai_read_harness.rag.ports import Embedder

from .models import Chunk
from .options import ChunkingOptions
from .structural_semantic import pipeline as structural_semantic


def chunk_structure(document: ParsedDocument, settings: ChunkingOptions) -> list[Chunk]:
    """Synchronous sentence and section boundaries for local search workers."""
    if settings.strategy == "paragraph-v2":
        return structural_semantic.paragraph_chunks(document, settings)
    if settings.strategy != "legacy":
        raise ValueError("Unknown chunking strategy")
    return structural_semantic.structural_chunks(document, settings)


async def chunk_document(
    document: ParsedDocument,
    settings: ChunkingOptions,
    *,
    embedder: Embedder | None = None,
) -> list[Chunk]:
    """Both legacy and paragraph-v2 use the structural-semantic pipeline."""
    return await structural_semantic.run(document, settings, embedder=embedder)
