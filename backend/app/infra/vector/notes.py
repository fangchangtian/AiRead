import asyncio
import hashlib
from contextlib import closing
from uuid import uuid4

import httpx
from pymilvus import DataType, MilvusClient

from app.core.settings import settings
from app.infra.embedding.dashscope import DashScopeEmbedder

COLLECTION = settings.vector.qa_collection
FIELDS = ("question", "answer")


def connect():
    config = settings.vector
    # PyMilvus 2.5 otherwise shares the book retriever's connection and closes it on exit.
    return MilvusClient(
        uri=config.uri, token=config.token, db_name=config.db_name, alias=f"notes_{uuid4().hex}", timeout=10
    )


def initialize(client):
    if COLLECTION == settings.vector.chunk_collection:
        raise ValueError("MILVUS_QA_COLLECTION 必须使用独立集合")
    if not client.has_collection(COLLECTION):
        schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
        schema.add_field("id", DataType.VARCHAR, max_length=36, is_primary=True)
        schema.add_field("scope", DataType.VARCHAR, max_length=64)
        schema.add_field("revision", DataType.VARCHAR, max_length=36)
        indexes = client.prepare_index_params()
        for field in FIELDS:
            schema.add_field(field, DataType.FLOAT_VECTOR, dim=settings.embedding.dimension)
            indexes.add_index(field, index_type="AUTOINDEX", metric_type="COSINE")
        client.create_collection(COLLECTION, schema=schema, index_params=indexes)
    client.load_collection(COLLECTION, timeout=30)


def scope(user, book):
    value = f"{user}\0{book}\0{settings.embedding.model}"
    return hashlib.sha256(value.encode()).hexdigest()


async def embed(texts):
    async with httpx.AsyncClient(timeout=30) as http:
        return await DashScopeEmbedder(http, settings.embedding).embed(texts)


async def write(client, note, units):
    vectors = await embed([unit[field] for unit in units for field in FIELDS])
    rows = [
        dict(
            id=str(unit["id"]),
            scope=scope(note.user_id, note.book_id),
            revision=str(note.revision),
            question=vectors[2 * i],
            answer=vectors[2 * i + 1],
        )
        for i, unit in enumerate(units)
    ]
    await asyncio.to_thread(client.upsert, COLLECTION, rows, timeout=15)


def search(user, book, vector, mode, limit, selected=None):
    routes = {}
    failed = []
    expression = f'scope == "{scope(user, book)}"'
    if selected is not None:
        expression += " and id in [" + ",".join(f'"{key}"' for key in selected) + "]"
    with closing(connect()) as client:
        for field in FIELDS if mode == "both" else (mode,):
            try:
                result = client.search(
                    COLLECTION,
                    data=[vector],
                    anns_field=field,
                    filter=expression,
                    limit=limit,
                    timeout=8,
                    consistency_level="Strong",
                    output_fields=["revision"],
                )
                routes[field] = [(hit["id"], hit["entity"]["revision"]) for hit in result[0]]
            except Exception:
                failed.append(field)
    return routes, failed
