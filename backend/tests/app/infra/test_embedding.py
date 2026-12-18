import json

import httpx
import pytest

from app.core.settings import EmbeddingSettings
from app.infra.embedding.dashscope import DashScopeEmbedder


@pytest.mark.asyncio
async def test_dashscope_embedding_batches_and_restores_input_order():
    requests = []

    def handle(request):
        batch = json.loads(request.content)["input"]
        requests.append(batch)
        assert request.url.path.endswith("/embeddings")
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": index, "embedding": [float(value), 1.0]}
                    for index, value in reversed(list(enumerate(batch)))
                ],
            },
        )

    settings = EmbeddingSettings.model_construct(dimension=2, batch_size=2)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        embedder = DashScopeEmbedder(client, settings)
        assert await embedder.embed(["1", "2", "3"]) == [[1, 1], [2, 1], [3, 1]]
    assert requests == [["1", "2"], ["3"]]
