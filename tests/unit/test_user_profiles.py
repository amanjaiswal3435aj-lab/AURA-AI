"""Unit tests for Milestone 3: UserProfileManager, Aman seed, privacy, and project isolation."""

from __future__ import annotations

from pathlib import Path

import pytest

from aura.prompting import (
    HISTORICAL_SEED_VERIFIED_AT,
    ProfileCategory,
    ProfileSensitivity,
    ProfileSource,
    ProfileValidationError,
    UserProfileManager,
)


def test_seed_aman_profile_preserves_historical_provenance_and_is_idempotent(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "profiles.db"
    mgr = UserProfileManager(db_path=db_file, seed_defaults=True)

    name = mgr.get_entry(ProfileCategory.IDENTITY, "preferred_name")
    assert name is not None
    assert name.value == "Aman"
    assert name.source == ProfileSource.SEED_HISTORICAL
    assert name.user_confirmed is False
    assert name.last_verified_at == HISTORICAL_SEED_VERIFIED_AT

    # Re-seeding must not create duplicate records
    assert mgr.seed_aman_profile() == 0
    assert mgr.seed_default_projects() == 0

    # Reload across a fresh session from SQLite
    reloaded = UserProfileManager(db_path=db_file, seed_defaults=False)
    branch = reloaded.get_entry(ProfileCategory.EDUCATION, "branch")
    assert branch is not None
    assert "CSE Core" in str(branch.value)


def test_confirmed_profile_field_cannot_be_silently_overwritten_by_inference(
    tmp_path: Path,
) -> None:
    mgr = UserProfileManager(db_path=tmp_path / "profiles.db", seed_defaults=True)

    confirmed = mgr.upsert_entry(
        category=ProfileCategory.EDUCATION,
        key="last_recorded_semester",
        value="Fourth semester",
        source=ProfileSource.USER_EXPLICIT,
        user_confirmed=True,
    )
    assert confirmed.applied is True
    assert confirmed.entry.version == 2
    assert confirmed.entry.user_confirmed is True

    inferred = mgr.upsert_entry(
        category=ProfileCategory.EDUCATION,
        key="last_recorded_semester",
        value="Second semester",
        source=ProfileSource.INFERRED,
        confidence=0.6,
        user_confirmed=False,
    )
    assert inferred.applied is False
    assert inferred.conflict is True
    assert inferred.entry.value == "Fourth semester"


def test_privacy_guards_block_credentials_secrets_and_restricted_data() -> None:
    mgr = UserProfileManager(seed_defaults=False)
    try:
        with pytest.raises(ProfileValidationError):
            mgr.upsert_entry(
                category=ProfileCategory.DEV_ENVIRONMENT,
                key="openai_api_key",
                value="dummy",
            )

        with pytest.raises(ProfileValidationError):
            mgr.upsert_entry(
                category=ProfileCategory.DEV_ENVIRONMENT,
                key="notes",
                value="Use token sk-1234567890abcdefghij for login",
            )

        with pytest.raises(ProfileValidationError):
            mgr.upsert_entry(
                category=ProfileCategory.IDENTITY,
                key="medical_note",
                value="private",
                sensitivity=ProfileSensitivity.RESTRICTED,
            )
    finally:
        mgr.close()


def test_selective_category_retrieval_and_safe_deletion() -> None:
    mgr = UserProfileManager(seed_defaults=True)
    try:
        upsc_only = mgr.get_entries(categories=(ProfileCategory.UPSC_GOALS,))
        assert len(upsc_only) == 1
        assert all(e.category == ProfileCategory.UPSC_GOALS for e in upsc_only)

        assert mgr.delete_entry(ProfileCategory.UPSC_GOALS, "parallel_interest") is True
        assert mgr.get_entry(ProfileCategory.UPSC_GOALS, "parallel_interest") is None
    finally:
        mgr.close()


def test_project_isolation_defaults_to_aura_only_and_isolates_custom_projects() -> None:
    from aura.prompting import ProjectProfile

    mgr = UserProfileManager(seed_defaults=True)
    try:
        aura = mgr.detect_project_for_query("How does ConversationEngine work in AURA AI?")
        assert aura is not None and aura.project_id == "aura_ai"

        mgr.upsert_project(
            ProjectProfile(
                project_id="sample_svc",
                name="Sample Service",
                root_path=r"D:\sample_svc",
                project_type="CLI utility",
                summary="Isolated test project.",
                keywords=("sample_svc",),
            )
        )
        other = mgr.detect_project_for_query("Inspect sample_svc config")
        assert other is not None and other.project_id == "sample_svc"
        assert "aura" not in other.root_path.lower()

        unrelated = mgr.detect_project_for_query("Explain binary search trees in Python")
        assert unrelated is None
    finally:
        mgr.close()
