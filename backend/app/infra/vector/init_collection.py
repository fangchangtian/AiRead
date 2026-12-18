"""Run from backend with python -m app.infra.vector.init_collection."""

import sys
from contextlib import closing
from urllib.parse import urlsplit

from pymilvus import MilvusClient, MilvusException

from app.core.settings import settings
from app.infra.vector.milvus import initialize_chunk_collection


def main() -> int:
    config = settings.vector
    dimension = settings.embedding.dimension
    uri = urlsplit(config.uri)
    address = uri.netloc.rsplit("@", 1)[-1] or uri.path
    target = f"{address}/{config.db_name}/{config.chunk_collection}"
    step = "connect to Milvus"
    try:
        with closing(
            MilvusClient(
                uri=config.uri, token=config.token, db_name=config.db_name, timeout=10
            )
        ) as client:
            client.list_collections(timeout=10)
            step = "initialize collection"
            result = initialize_chunk_collection(client, config, dimension)
    except (MilvusException, RuntimeError, ValueError) as error:
        detail = str(error).replace(config.uri, address)
        if config.token:
            detail = detail.replace(config.token, "<redacted>")
        print(f"Failed to {step} for {target}: {detail}", file=sys.stderr)
        return 1

    collection_status = "created" if result.collection_created else "reused"
    index_status = "created" if result.index_created else "reused"
    print(
        f"{target} loaded (collection {collection_status}, index {index_status}, "
        f"{config.index_type}, {config.metric_type}, dimension {dimension})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
