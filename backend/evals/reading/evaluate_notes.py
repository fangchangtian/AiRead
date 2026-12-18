"""Evaluate a saved notebook using labeled queries and the running reading API."""

import argparse
import json
from math import ceil
from pathlib import Path
from statistics import mean
from time import perf_counter
from urllib.parse import quote

import httpx


def evaluate(client, endpoint, cases, limit):
    report = {}
    for mode in ("question", "answer", "both"):
        recalls, ranks, durations, negatives = [], [], [], []
        for case in cases:
            start = perf_counter()
            data = (
                client.get(endpoint, params=dict(query=case["query"], mode=mode, limit=limit))
                .raise_for_status()
                .json()["data"]
            )
            durations.append((perf_counter() - start) * 1000)
            if data["failed"] or any(note["state"] != "ready" for note in data["notes"]):
                raise RuntimeError("索引或召回渠道未就绪，无法比较三种模式")
            expected = set(case["expected"])
            known = {unit["id"] for note in data["notes"] for unit in note["units"]}
            if not expected.issubset(known):
                raise ValueError("标注含本书不存在的片段")
            ids = [hit["id"] for hit in data["hits"]]
            if not expected:
                negatives.append(bool(ids))
                continue
            recalls.append(len(expected.intersection(ids)) / len(expected))
            ranks.append(next((i for i, key in enumerate(ids, 1) if key in expected), None))
        report[mode] = dict(
            k=limit,
            recall_at_k=mean(recalls) if recalls else None,
            first_ranks=ranks,
            negative_hit_rate=mean(negatives) if negatives else None,
            p95_ms=sorted(durations)[ceil(len(durations) * 0.95) - 1],
        )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("base_url")
    parser.add_argument("user")
    parser.add_argument("book")
    parser.add_argument("cases", type=Path)
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    cases = json.loads(args.cases.read_text(encoding="utf-8"))
    if not cases:
        parser.error("请至少提供一条评测样本")
    endpoint = f"/api/v1/books/{quote(args.book, safe='')}/notes"
    with httpx.Client(base_url=args.base_url, headers={"X-User-Id": args.user}, timeout=60) as client:
        print(json.dumps(evaluate(client, endpoint, cases, args.limit), indent=2))
