"""Phase 18 evaluation harness and resource benchmark tests."""

from __future__ import annotations

import psutil

from aura.evaluation import (
    EvaluationMetricSample,
    build_evaluation_report,
    measure_sync_operation,
    score_tool_selection,
)


def test_evaluation_report_and_tool_selection_scoring() -> None:
    acc = score_tool_selection(
        expected_tools=["search_files", "read_text_file"],
        predicted_tools=["search_files", "read_text_file", "get_system_info"],
    )
    assert acc == 1.0

    _, lat_sample = measure_sync_operation(
        lambda: sum(range(1000)),
        metric_name="response_latency_ms",
    )
    assert lat_sample.value >= 0.0
    assert lat_sample.unit == "ms"

    report = build_evaluation_report(
        "phase18_reliability",
        [
            lat_sample,
            EvaluationMetricSample(
                metric_name="task_completion_rate",
                value=0.95,
                unit="ratio",
                passed=True,
                target=0.90,
            ),
        ],
        total_cases=20,
        passed_cases=19,
    )
    assert report.pass_rate == 0.95
    summary = report.metric_summary("response_latency_ms")
    assert summary["count"] == 1


def test_process_resource_telemetry_is_accessible() -> None:
    proc = psutil.Process()
    rss_mb = proc.memory_info().rss / (1024 * 1024)
    assert rss_mb > 0.0
