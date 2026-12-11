"""Phase 18 evaluation metrics, benchmark runner, and performance helpers for AURA AI."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class EvaluationMetricSample:
    """Single measurement recorded during a Phase 18 evaluation or benchmark run."""

    metric_name: str
    value: float
    unit: str
    passed: bool | None = None
    target: float | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EvaluationReport:
    """Aggregated Phase 18 evaluation report across reliability and performance metrics."""

    suite_name: str
    samples: tuple[EvaluationMetricSample, ...]
    total_cases: int
    passed_cases: int

    @property
    def pass_rate(self) -> float:
        if self.total_cases <= 0:
            return 0.0
        return round(self.passed_cases / self.total_cases, 4)

    def metric_summary(self, metric_name: str) -> dict[str, float | int | None]:
        values = [s.value for s in self.samples if s.metric_name == metric_name]
        if not values:
            return {"count": 0, "min": None, "max": None, "avg": None}
        return {
            "count": len(values),
            "min": round(min(values), 4),
            "max": round(max(values), 4),
            "avg": round(sum(values) / len(values), 4),
        }


def measure_sync_operation(
    fn: Callable[[], Any],
    *,
    metric_name: str = "operation_latency_ms",
) -> tuple[Any, EvaluationMetricSample]:
    """Execute a synchronous callable and record wall-clock latency in milliseconds."""
    start = time.perf_counter()
    result = fn()
    elapsed_ms = (time.perf_counter() - start) * 1000.0
    sample = EvaluationMetricSample(
        metric_name=metric_name,
        value=round(elapsed_ms, 4),
        unit="ms",
    )
    return result, sample


def score_tool_selection(
    expected_tools: Sequence[str],
    predicted_tools: Sequence[str],
) -> float:
    """Compute precision/overlap accuracy between expected and predicted tool selections."""
    if not expected_tools and not predicted_tools:
        return 1.0
    if not expected_tools or not predicted_tools:
        return 0.0
    expected_set = set(expected_tools)
    predicted_set = set(predicted_tools)
    hits = len(expected_set & predicted_set)
    return round(hits / len(expected_set), 4)


def build_evaluation_report(
    suite_name: str,
    samples: Sequence[EvaluationMetricSample],
    *,
    total_cases: int,
    passed_cases: int,
) -> EvaluationReport:
    """Build an immutable EvaluationReport from collected metric samples."""
    return EvaluationReport(
        suite_name=suite_name,
        samples=tuple(samples),
        total_cases=total_cases,
        passed_cases=passed_cases,
    )
