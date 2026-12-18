"""Read-only benchmark. Run from backend with python -B -m evals.retrieval.evaluate_hybrid."""

import argparse
import asyncio
import json
import math
import sys
from contextlib import AsyncExitStack
from pathlib import Path
from statistics import mean
from time import perf_counter

from sqlalchemy import select, text

from app.core.settings import settings
from app.infra.database.session import AsyncSessionFactory, engine
from app.infra.queue import build_ingest_queue
from app.infra.storage import build_object_storage
from app.modules.books.exceptions import BookNotFound
from app.modules.books.models import Book
from app.modules.books.repository import BookChunkRepository, BookRepository
from app.bootstrap.retrieval import (
    get_book_keyword_retriever,
    open_book_hybrid_retriever,
    open_book_vector_retriever,
)
from app.modules.reading.retrieval import fuse_rankings


async def load_corpus(cases):
    books = {}
    async with AsyncSessionFactory() as session:
        await session.execute(text("SET TRANSACTION READ ONLY"))
        for title in {case["book"] for case in cases}:
            book = (await session.scalars(
                select(Book).where(Book.title == title, Book.status == "ready")
            )).one()
            version = await BookRepository(session).get_ready_index_version(book.id, book.user_id)
            books[title] = (book.id, book.user_id, version)
        for case in cases:
            orders = case["orders"]
            if not orders:
                continue
            chunks = await BookChunkRepository(session).get_by_orders(books[case["book"]][0], orders)
            if {chunk.ord for chunk in chunks} != set(orders):
                raise ValueError(f"Labelled chunks no longer available for {case['id']}")
            if case["kind"] in {"quote", "term"} and not all(
                case["query"] in chunk.text for chunk in chunks
            ):
                raise ValueError(f"Labelled text no longer matches the query for {case['id']}")
    return books


async def timed(call):
    start = perf_counter()
    result = await call()
    return result, (perf_counter() - start) * 1000


def metrics(sorted_orders, expected, depth, final):
    ranks = [rank for rank, order in enumerate(sorted_orders[:depth], 1) if order in expected]
    first = next((rank for rank in ranks if rank <= final), None)
    return {
        "recall": len(ranks) / len(expected),
        "hit": int(first is not None),
        "mrr": 1 / first if first is not None else 0,
    }


async def evaluate(cases, *, enable_rerank, repeats):
    books = await load_corpus(cases)
    cfg = settings.retrieval
    storage = build_object_storage(settings.storage)
    queue = build_ingest_queue(settings.queue)
    keyword = get_book_keyword_retriever(storage, queue)
    rows = []
    async with AsyncExitStack() as resources:
        baseline = await resources.enter_async_context(open_book_hybrid_retriever(
            storage, queue, rerank_settings=settings.rerank.model_copy(update={"provider": "none"}),
        ))
        reranked = None
        if enable_rerank:
            alternate = settings.rerank.model_copy(update={"provider": "dashscope", "max_retries": 0})
            reranked = await resources.enter_async_context(open_book_hybrid_retriever(
                storage, queue, rerank_settings=alternate,
            ))
        for title, (book_id, user_id, _) in books.items():
            try:
                await baseline.retrieve("evaluation-non-owner", book_id, "经济")
            except BookNotFound:
                pass
            else:
                raise AssertionError(f"Unauthorized book was accessible: {title}")

        async def run_case(case):
            book_id, user_id, version = books[case["book"]]
            query = case["query"]

            async def vector_only():
                async with open_book_vector_retriever(
                    storage, queue, connect_timeout=cfg.recall_timeout_seconds / 3,
                    search_timeout=cfg.recall_timeout_seconds / 2,
                ) as vector:
                    return await vector.retrieve(user_id, book_id, query, limit=cfg.vector_k)

            vector, vector_ms = await timed(vector_only)
            literal, literal_ms = await timed(
                lambda: keyword.retrieve(user_id, book_id, query, limit=cfg.keyword_k)
            )
            fused, fusion_ms = await timed(lambda: baseline.retrieve(user_id, book_id, query))
            if fused.index_version != version:
                raise ValueError(f"Index changed during the evaluation: {case['book']}")
            for hit in [*vector, *literal, *(evidence.chunk for evidence in fused.evidence)]:
                if hit.book_id != book_id:
                    raise AssertionError("Cross-book chunk returned")
            fusion_orders = [hit.chunk.ord for hit in fuse_rankings(
                book_id, vector, literal, rrf_k=cfg.rrf_k,
            )]
            final_orders = [hit.chunk.ord for hit in fused.evidence]
            if not fused.failed_sources and final_orders != fusion_orders[:cfg.final_k]:
                raise ValueError(f"Live and replayed baseline differ: {case['id']}")
            variants = {
                "vector": ([hit.ord for hit in vector], vector_ms, False),
                "literal": ([hit.ord for hit in literal], literal_ms, False),
                "rrf": (final_orders, fusion_ms, bool(fused.failed_sources)),
            }
            status = reason = None
            if reranked is not None:
                ranked, rank_ms = await timed(lambda: reranked.retrieve(user_id, book_id, query))
                if ranked.index_version != version or any(
                    hit.chunk.book_id != book_id for hit in ranked.evidence
                ):
                    raise AssertionError("Invalid reranked scope or version")
                status, reason = ranked.rerank_status, ranked.rerank_reason
                variants["rrf_rerank"] = (
                    [hit.chunk.ord for hit in ranked.evidence], rank_ms,
                    bool(ranked.failed_sources) or status == "degraded",
                )
            expected = set(case["orders"])
            output = {
                "case": case["id"], "split": case["split"], "kind": case["kind"],
                "rerank_status": status, "rerank_reason": reason, "variants": {},
            }
            if expected:
                output["union_recall"] = len(expected.intersection(fusion_orders)) / len(expected)
            for name, (orders, elapsed, degraded) in variants.items():
                entry = {"ms": round(elapsed, 1), "degraded": degraded, "returned": len(orders[:cfg.final_k])}
                if expected:
                    if name.startswith("rrf"):
                        entry.update(metrics(orders, expected, cfg.rerank_candidates, cfg.final_k))
                        entry["recall"] = metrics(
                            fusion_orders, expected, cfg.rerank_candidates, cfg.final_k
                        )["recall"]
                    else:
                        entry.update(metrics(orders, expected, cfg.rerank_candidates, cfg.final_k))
                output["variants"][name] = entry
            return output

        await run_case(cases[0])  # Warm up each path before measurement.
        for _ in range(repeats):
            for case in cases:
                row = await run_case(case)
                rows.append(row)
                print(json.dumps(row, ensure_ascii=False), flush=True)
    return books, rows


def summarize(rows):
    for group in ("all", "development", "holdout", "quote", "term", "semantic", "no_evidence"):
        selected = [row for row in rows if group in {"all", row["split"], row["kind"]}]
        if not selected:
            continue
        variants = {}
        for name in selected[0]["variants"]:
            samples = [row["variants"][name] for row in selected]
            scored = [entry for entry in samples if "recall" in entry]
            latencies = sorted(entry["ms"] for entry in samples)
            stats = {
                "n": len(samples), "scored": len(scored),
                "p50_ms": latencies[math.ceil(0.5 * len(latencies)) - 1],
                "p95_ms": latencies[math.ceil(0.95 * len(latencies)) - 1],
                "degraded": sum(entry["degraded"] for entry in samples),
            }
            if scored:
                stats.update({metric: round(mean(entry[metric] for entry in scored), 3)
                              for metric in ("recall", "hit", "mrr")})
            else:
                stats["with_candidates"] = sum(entry["returned"] > 0 for entry in samples)
            variants[name] = stats
        print(json.dumps({
            "group": group, "variants": variants,
            "rerank_applied": sum(row["rerank_status"] == "applied" for row in selected),
        }, ensure_ascii=False))


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rerank", action="store_true", help="send the evaluation candidates to DashScope")
    parser.add_argument("--repeat", type=int, default=1)
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be positive")
    return args


async def main(args: argparse.Namespace) -> None:
    cases = json.loads(Path(__file__).with_name("hybrid_eval_cases.json").read_text(encoding="utf-8"))
    try:
        books, rows = await evaluate(cases, enable_rerank=args.rerank, repeats=args.repeat)
        cfg = settings.retrieval
        print(json.dumps({
            "versions": {title: list(version) for title, (_, _, version) in books.items()},
            "config": {
                "vector_k": cfg.vector_k, "keyword_k": cfg.keyword_k, "rrf_k": cfg.rrf_k,
                "rerank_candidates": cfg.rerank_candidates, "final_k": cfg.final_k,
                "recall_budget_s": cfg.recall_timeout_seconds, "rerank_budget_s": cfg.rerank_budget_seconds,
                "embedding_model": settings.embedding.model,
                "rerank_model": settings.rerank.model if args.rerank else None,
                "concurrency": 1,
            },
        }, ensure_ascii=False, default=str))
        summarize(rows)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(main(parse_args()))
