import os
from contextlib import closing
from uuid import uuid4

import pytest
from pymilvus import MilvusClient

from app.core.settings import settings
from app.infra.vector.milvus import (
    CollectionMismatch,
    InitializationResult,
    MilvusChunkIndex,
    MilvusChunkSearch,
    _chunk_schema,
    chunk_id,
    initialize_chunk_collection,
)

DIMENSION = 1024


def test_chunk_id_is_stable_and_represents_both_key_fields():
    assert chunk_id("book_001", 1) == (
        "21fa1d8fd6c16459df9bdebe5261b4762e9315943a16278f16cf97385e05e522"
    )
    assert len({chunk_id(book, ord) for book in ("a", "b") for ord in (1, 2)}) == 4


@pytest.fixture
def collection():
    if os.environ.get("RUN_MILVUS_INTEGRATION") != "1":
        pytest.skip("Set RUN_MILVUS_INTEGRATION=1 to use the configured Milvus")

    config = settings.vector.model_copy(
        update={
            "chunk_collection": f"test_book_chunks_{uuid4().hex}",
            "index_type": "FLAT",
            "metric_type": "COSINE",
        }
    )
    with closing(
        MilvusClient(
            uri=config.uri, token=config.token, db_name=config.db_name, timeout=10
        )
    ) as client:
        try:
            yield client, config
        finally:
            if client.has_collection(config.chunk_collection):
                client.drop_collection(config.chunk_collection)


@pytest.mark.asyncio
async def test_initialization_is_repeatable_and_search_filters_by_book(collection):
    client, config = collection
    assert initialize_chunk_collection(
        client, config, DIMENSION
    ) == InitializationResult(True, True)
    assert initialize_chunk_collection(
        client, config, DIMENSION
    ) == InitializationResult(False, False)

    name = config.chunk_collection
    query = [1.0] + [0.0] * (DIMENSION - 1)
    target = [0.0, 1.0] + [0.0] * (DIMENSION - 2)
    client.insert(
        name,
        [
            {
                "chunk_id": chunk_id("target", 7),
                "book_id": "target",
                "ord": 7,
                "embedding": target,
            },
            {
                "chunk_id": chunk_id("other", 3),
                "book_id": "other",
                "ord": 3,
                "embedding": query,
            },
        ],
    )
    search = dict(
        collection_name=name,
        data=[query],
        limit=1,
        search_params={"metric_type": "COSINE"},
        consistency_level="Strong",
        output_fields=["book_id", "ord"],
    )
    assert client.search(**search)[0][0]["id"] == chunk_id("other", 3)
    hits = await MilvusChunkSearch(client, config).search("target", query, limit=1)
    assert [(hit.ord, hit.score) for hit in hits] == [(7, pytest.approx(0.0))]


def test_initialization_recovers_missing_index(collection):
    client, config = collection
    client.create_collection(config.chunk_collection, schema=_chunk_schema(DIMENSION))
    assert initialize_chunk_collection(
        client, config, DIMENSION
    ) == InitializationResult(False, True)


@pytest.mark.asyncio
async def test_reconcile_removes_only_stale_vectors_for_its_book(collection):
    client, config = collection
    initialize_chunk_collection(client, config, DIMENSION)
    index = MilvusChunkIndex(client, config.chunk_collection)
    vector = [1.0] + [0.0] * (DIMENSION - 1)
    await index.upsert("target", [0, 1], [vector, vector])
    await index.upsert("other", [1], [vector])

    await index.reconcile("target", [0])
    await index.reconcile("target", [0])

    rows = client.query(
        config.chunk_collection, filter="", limit=10, output_fields=["book_id", "ord"],
        consistency_level="Strong",
    )
    assert {(row["book_id"], row["ord"]) for row in rows} == {("target", 0), ("other", 1)}


@pytest.mark.parametrize(
    "dimension,index_type,mismatch",
    [
        (DIMENSION - 1, "FLAT", "embedding.dim"),
        (DIMENSION, "HNSW", "index mismatch"),
    ],
)
def test_initialization_preserves_existing_data_on_conflict(
    collection, dimension, index_type, mismatch
):
    client, config = collection
    existing = config.model_copy(update={"index_type": index_type})
    initialize_chunk_collection(client, existing, dimension)
    pk = chunk_id("target", 1)
    client.insert(
        config.chunk_collection,
        [
            {
                "chunk_id": pk,
                "book_id": "target",
                "ord": 1,
                "embedding": [1.0] + [0.0] * (dimension - 1),
            }
        ],
    )

    with pytest.raises(CollectionMismatch, match=mismatch):
        initialize_chunk_collection(client, config, DIMENSION)

    rows = client.get(
        config.chunk_collection,
        ids=[pk],
        output_fields=["book_id"],
        consistency_level="Strong",
    )
    assert rows == [{"chunk_id": pk, "book_id": "target"}]
