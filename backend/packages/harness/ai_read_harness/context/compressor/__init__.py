"""Strategies for reducing the model-visible projection of context."""

from ai_read_harness.context.compressor.base import (
    ExtractiveSummary as ExtractiveSummary,
)
from ai_read_harness.context.compressor.base import SummaryExcerpt as SummaryExcerpt

from .core import (
    TextClip,
    ExtractHistory,
    CandidateReplacement,
    CompressionReport,
    CompressionRequest,
    CompressionResult,
    CompressionSpec,
    CompressionStrategy,
    FieldProjection,
)

__all__ = [
    "TextClip",
    "ExtractHistory",
    "CompressionSpec",
    "CompressionStrategy",
    "CompressionRequest",
    "CompressionResult",
    "CandidateReplacement",
    "CompressionReport",
    "FieldProjection",
    "ExtractiveSummary",
    "SummaryExcerpt",
]
