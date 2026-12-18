"""Schema and initialization for the Milvus book chunk collection."""

import asyncio
import hashlib
import json
from collections.abc import Sequence
from contextlib import closing
from dataclasses import dataclass

from pymilvus import DataType, MilvusClient
from pymilvus.client.types import LoadState

from app.core.settings import VectorSettings
from ai_read_harness.rag.ports import MAX_VECTOR_CANDIDATES, VectorHit

EMBEDDING_FIELD = "embedding"
# The book service accepts ASCII IDs up to 363 bytes.
BOOK_ID_MAX_BYTES = 512


class CollectionMismatch(RuntimeError):
    """The existing collection cannot be reused with the requested settings."""


@dataclass(frozen=True)
class InitializationResult:
    collection_created: bool
    index_created: bool


def chunk_id(book_id: str, ord: int) -> str:
    """Map the PostgreSQL composite key to a stable Milvus primary key."""
    encoded = json.dumps([book_id, ord], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _chunk_schema(dimension: int):
    schema = MilvusClient.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("chunk_id", DataType.VARCHAR, is_primary=True, max_length=64)
    schema.add_field("book_id", DataType.VARCHAR, max_length=BOOK_ID_MAX_BYTES)
    schema.add_field("ord", DataType.INT64)
    schema.add_field(EMBEDDING_FIELD, DataType.FLOAT_VECTOR, dim=dimension)
    return schema


def _validate_schema(name: str, actual: dict, expected: dict) -> None:
    differences = []
    for key in ("auto_id", "enable_dynamic_field"):
        if actual.get(key, False) != expected.get(key, False):
            differences.append(
                f"{key}: expected {expected.get(key, False)!r}, got {actual.get(key)!r}"
            )

    actual_fields = {field["name"]: field for field in actual["fields"]}
    expected_fields = {field["name"]: field for field in expected["fields"]}
    if actual_fields.keys() != expected_fields.keys():
        differences.append(
            f"fields: expected {sorted(expected_fields)}, got {sorted(actual_fields)}"
        )

    for name_in_schema in expected_fields.keys() & actual_fields.keys():
        actual_field = actual_fields[name_in_schema]
        expected_field = expected_fields[name_in_schema]
        for key in ("type", "is_primary", "auto_id", "nullable", "is_partition_key"):
            expected_value = expected_field.get(key, False)
            actual_value = actual_field.get(key, False)
            if actual_value != expected_value:
                differences.append(
                    f"{name_in_schema}.{key}: expected {expected_value!r}, got {actual_value!r}"
                )
        for key, expected_value in expected_field.get("params", {}).items():
            actual_value = actual_field.get("params", {}).get(key)
            if str(actual_value) != str(expected_value):
                differences.append(
                    f"{name_in_schema}.{key}: expected {expected_value!r}, got {actual_value!r}"
                )

    if differences:
        raise CollectionMismatch(f"{name} schema mismatch: " + "; ".join(differences))


def initialize_chunk_collection(
    client: MilvusClient,
    config: VectorSettings,
    dimension: int,
) -> InitializationResult:
    name = config.chunk_collection
    schema = _chunk_schema(dimension)
    collection_created = not client.has_collection(name)
    if collection_created:
        client.create_collection(name, schema=schema)
    _validate_schema(name, client.describe_collection(name), schema.to_dict())

    indexes = client.list_indexes(name, field_name=EMBEDDING_FIELD)
    index_created = not indexes
    if index_created:
        index_params = client.prepare_index_params()
        index_params.add_index(
            field_name=EMBEDDING_FIELD,
            index_type=config.index_type,
            metric_type=config.metric_type,
        )
        client.create_index(name, index_params)
        indexes = client.list_indexes(name, field_name=EMBEDDING_FIELD)

    if len(indexes) != 1:
        raise CollectionMismatch(
            f"{name}.{EMBEDDING_FIELD}: expected one index, got {indexes}"
        )
    index = client.describe_index(name, indexes[0])
    expected_index = {
        "index_type": config.index_type,
        "metric_type": config.metric_type,
    }
    actual_index = {key: index.get(key) for key in expected_index}
    if actual_index != expected_index:
        raise CollectionMismatch(
            f"{name}.{EMBEDDING_FIELD} index mismatch: expected {expected_index}, got {actual_index}"
        )

    if client.get_load_state(name)["state"] != LoadState.Loaded:
        client.load_collection(name)
    if client.get_load_state(name)["state"] != LoadState.Loaded:
        raise RuntimeError(f"{name} did not reach the Loaded state")
    return InitializationResult(collection_created, index_created)


class VectorWriteError(RuntimeError):
    """The index did not confirm the expected book vectors."""


class VectorSearchError(RuntimeError):
    """The vector index returned an invalid search result."""


class MilvusChunkSearch:
    def __init__(self, client: MilvusClient, config: VectorSettings, *, timeout: float = 10) -> None:
        self._client = client
        self._config = config
        self._timeout = timeout

    async def search(
        self, book_id: str, vector: Sequence[float], *, limit: int
    ) -> list[VectorHit]:
        if not 1 <= limit <= MAX_VECTOR_CANDIDATES:
            raise ValueError(f"limit must be between 1 and {MAX_VECTOR_CANDIDATES}")

        (hits,) = await _finish_milvus_call(
            self._client.search,
            collection_name=self._config.chunk_collection,
            data=[list(vector)],
            anns_field=EMBEDDING_FIELD,
            filter=f"book_id == {json.dumps(book_id)}",
            limit=limit,
            search_params={"metric_type": self._config.metric_type},
            output_fields=["book_id", "ord"],
            consistency_level="Strong",
            timeout=self._timeout,
        )
        result = []
        for hit in hits:
            entity = hit["entity"]
            order = entity["ord"]
            if entity["book_id"] != book_id or hit["id"] != chunk_id(book_id, order):
                raise VectorSearchError("Milvus hit does not match the requested book chunk")
            # L2 distances and COSINE scores have different sorting directions.
            result.append(VectorHit(ord=order, score=float(hit["distance"])))
        return result


async def _finish_milvus_call(operation, *args, **kwargs):
    # Keep the caller's client and any per-book lock alive until the RPC returns.
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


class MilvusChunkIndex:
    def __init__(self, client: MilvusClient, collection: str) -> None:
        self._client = client
        self._collection = collection

    async def upsert(
        self, book_id: str, orders: Sequence[int], vectors: Sequence[list[float]]
    ) -> None:
        records = [
            {
                "chunk_id": chunk_id(book_id, order),
                "book_id": book_id,
                "ord": order,
                EMBEDDING_FIELD: vector,
            }
            for order, vector in zip(orders, vectors, strict=True)
        ]
        result = await _finish_milvus_call(
            self._client.upsert, self._collection, records, timeout=30
        )
        if result["upsert_count"] != len(records):
            raise VectorWriteError("Milvus did not acknowledge the entire batch")

    async def reconcile(self, book_id: str, orders: Sequence[int]) -> None:
        await _finish_milvus_call(self._reconcile, book_id, orders)

    def _reconcile(self, book_id: str, orders: Sequence[int]) -> None:
        expected = {chunk_id(book_id, order): order for order in orders}
        actual = self._read_book_keys(book_id)
        if any(actual.get(key) != order for key, order in expected.items()):
            raise VectorWriteError("Milvus is missing expected chunk keys")

        stale = sorted(actual.keys() - expected.keys())
        for start in range(0, len(stale), 1000):
            self._client.delete(self._collection, ids=stale[start:start + 1000], timeout=30)
        self._client.flush(self._collection, timeout=60)
        if self._read_book_keys(book_id) != expected:
            raise VectorWriteError("Milvus chunk keys differ from PostgreSQL")

    def _read_book_keys(self, book_id: str) -> dict[str, int]:
        keys = {}
        with closing(self._client.query_iterator(
            self._collection,
            batch_size=1000,
            filter=f"book_id == {json.dumps(book_id)}",
            output_fields=["chunk_id", "ord"],
            consistency_level="Strong",
            timeout=30,
        )) as rows:
            while batch := rows.next():
                for row in batch:
                    key = row["chunk_id"]
                    if key in keys:
                        raise VectorWriteError("Milvus returned a duplicate chunk key")
                    keys[key] = row["ord"]
        return keys
