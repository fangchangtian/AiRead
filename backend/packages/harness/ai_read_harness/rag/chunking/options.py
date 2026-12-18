from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class ChunkingOptions:
    target_chars: int = 500
    min_chars: int = 300
    max_chars: int = 800
    overlap_sentences: int = 1
    semantic_enabled: bool = True
    semantic_percentile: float = 0.2
    semantic_min_gap_chars: int = 200
    strategy: Literal["legacy", "paragraph-v2"] = "legacy"
    paragraph_min_chars: int = 120
    paragraph_max_chars: int = 500
    paragraph_similarity: float = 0.65
