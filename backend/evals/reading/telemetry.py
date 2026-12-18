"""Associate Worker JSON logs with the Runs in an evaluation report."""

import json
from collections import defaultdict
from pathlib import Path


def attach_metrics(report: dict, paths: list[Path]) -> None:
    by_run = {turn["run_id"]: defaultdict(list) for turn in report["turns"]}
    for path in paths:
        with path.open(encoding="utf-8-sig") as log:
            for line in log:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict) or event.get("run_id") not in by_run:
                    continue
                by_run[event["run_id"]][event.get("event")].append(event)

    complete = True
    matches = True
    models = set()
    for turn in report["turns"]:
        records = by_run[turn["run_id"]]
        modes = records["reading_run_mode"]
        if not modes:
            complete = False
            continue
        matches &= all(
            mode["agent_enabled"] == (report["agent_mode"] == "on")
            and mode["memory_enabled"] == (report["memory_mode"] == "on")
            for mode in modes
        )
        models.update(mode["model"] for mode in modes)
        if not records["agent_run_finished"] or (modes[-1]["agent_enabled"] and not records["reading_agent_usage"]):
            complete = False
            continue
        reading = records["reading_token_usage"]
        planning = records["reading_agent_usage"]
        usage = [event.get("total_tokens") for event in reading]
        turn["model_calls"] = len(reading)
        if planning:
            # Planner usage is cumulative across checkpoint recovery attempts.
            turn["model_calls"] += planning[-1]["model_calls"]
            usage.append(planning[-1]["total_tokens"])
        turn["reported_tokens"] = sum(usage) if None not in usage else None
        base = records["reading_context_retrieved"]
        turn["supplemental_searches"] = len(records["reading_agent_search"])
        turn["retrieval_calls"] = sum(event.get("source") == "hybrid" for event in base) + turn["supplemental_searches"]
        if turn["gold_orders"] and base:
            orders = set(base[0]["candidate_orders"])
            turn["base_evidence_complete"] = all(orders.intersection(expected) for expected in turn["gold_orders"])
    report["model"] = next(iter(models)) if len(models) == 1 else None
    report["checks"]["telemetry_complete"] = complete and bool(by_run)
    report["checks"]["treatment_matches_worker"] = matches and len(models) == 1
