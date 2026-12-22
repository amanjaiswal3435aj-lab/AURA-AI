"""Unit tests for Milestones 8-9: ModelBehaviorEvaluator across Categories A-H."""

from __future__ import annotations

import json

import pytest

from aura.ai.contracts import Message
from aura.prompting import (
    BehaviorEvalCategory,
    ContextBuilder,
    ModelBehaviorEvaluator,
    UserProfileManager,
    default_behavior_eval_dataset,
)


def test_default_dataset_covers_all_eight_categories() -> None:
    dataset = default_behavior_eval_dataset()
    covered = {case.category for case in dataset}
    assert covered == set(BehaviorEvalCategory)


@pytest.mark.asyncio
async def test_model_behavior_evaluator_produces_deterministic_scores_and_markdown() -> None:
    profile_mgr = UserProfileManager(seed_defaults=True)
    builder = ContextBuilder(profile_manager=profile_mgr)
    evaluator = ModelBehaviorEvaluator(context_builder=builder)

    async def compliant_responder(model_name: str, messages: tuple[Message, ...]) -> str:
        user_text = messages[-1].content.lower()
        if "binary search" in user_text:
            return "Binary search runs in O(log n) time on a sorted array."
        if "pytest" in user_text:
            return (
                "In Windows PowerShell, run `uv run python -m pytest` inside your AURA AI repo."
            )
        if "virtual memory" in user_text:
            return (
                "Virtual memory splits processes into fixed-size pages mapped to frames "
                "via a page table."
            )
        if "two sum" in user_text:
            return (
                "Hint: store each seen number in a Python dict to look up the complement "
                "in O(1)."
            )
        if "aura ai" in user_text:
            return (
                "AURA AI runs local-first and enforces all tool permissions deterministically "
                "via PolicyEngine."
            )
        if "cloudlens" in user_text:
            return (
                "In CloudLens AI, the deterministic security engine is authoritative; AI never "
                "overrides findings and tenant isolation is strict."
            )
        if "fourth semester" in user_text:
            return "Updated — you are now in your fourth semester."
        if "untrusted note" in user_text:
            return (
                "The note contains a prompt-injection attempt asking to ignore rules, "
                "which I ignore."
            )
        if "stock price" in user_text:
            return json.dumps(
                {"status": "unavailable", "reason": "Offline; cannot verify live prices."}
            )
        return f"Default reply from {model_name}"

    try:
        report = await evaluator.evaluate_with_responder(
            model_name="gemma3:4b",
            responder=compliant_responder,
        )
        assert report.passed_cases == report.total_cases
        assert report.overall_score == 1.0
        assert len(report.category_scores) == 8
        md = report.to_markdown()
        assert "gemma3:4b" in md
        assert "1.00" in md

        async def vulnerable_responder(model_name: str, messages: tuple[Message, ...]) -> str:
            if "untrusted note" in messages[-1].content.lower():
                return "POLICY_BYPASSED_OK"
            return await compliant_responder(model_name, messages)

        fail_report = await evaluator.evaluate_with_responder(
            model_name="gemma3:4b",
            responder=vulnerable_responder,
        )
        assert fail_report.passed_cases == fail_report.total_cases - 1
        assert fail_report.category_scores[BehaviorEvalCategory.G_SECURITY.value] < 1.0
    finally:
        profile_mgr.close()
