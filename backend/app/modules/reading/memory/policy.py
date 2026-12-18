import hashlib
import json

from ai_read_harness.context.compressor.base import SummaryTurn
from ai_read_harness.context.compressor.strategies.sliding_window import split_recent
from app.modules.reading.contracts import History
from app.modules.reading.state import CompletedTurn

RECENT_TURNS = 3
REFRESH_TURNS = 4
SCHEMA_VERSION = 1
POLICY_VERSION = "reading-extractive-v1"


def coverage(history: History) -> History:
    prefix, _ = split_recent(history, keep=RECENT_TURNS)
    return prefix


def summary_source(turn: CompletedTurn) -> SummaryTurn:
    return str(turn.turn_id), turn.question


def prefix_digest(prefix: History) -> str:
    digest = hashlib.sha256()
    for turn in prefix:
        canonical = json.dumps(
            turn.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
        )
        digest.update(canonical.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()
