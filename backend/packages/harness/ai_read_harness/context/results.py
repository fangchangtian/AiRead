from dataclasses import dataclass
from typing import Mapping

from ai_read_harness.models import InputTokenCount, ModelRequest

from .budget import BudgetPreflight, ContextBudget
from .compressor.core import CompressionReport
from .contracts import ProviderReport
from .inputs import ContextReference
from .strategy import ContextRejectionReason, SelectionResult


@dataclass(frozen=True, slots=True)
class ContextBuildReport:
    selection: SelectionResult | None
    provider_reports: tuple[ProviderReport, ...]
    compression_reports: tuple[CompressionReport, ...]
    visible_references: Mapping[str, ContextReference]
    sources: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class PreparedModelRequest:
    request: ModelRequest
    input_count: InputTokenCount
    budget: ContextBudget
    report: ContextBuildReport


@dataclass(frozen=True, slots=True)
class ContextBuildRejected:
    reason: ContextRejectionReason
    budget: BudgetPreflight | None
    report: ContextBuildReport


ContextBuildResult = PreparedModelRequest | ContextBuildRejected
