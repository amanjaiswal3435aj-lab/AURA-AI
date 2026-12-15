"""Unit tests for hardened local authentication and Aurora Login UI controls."""

from __future__ import annotations

from pathlib import Path

import pytest

from aura.core.auth import LocalAuthService


def _make_service(tmp_path: Path) -> LocalAuthService:
    return LocalAuthService(
        auth_file=tmp_path / "auth.json",
        verify_email_dns=False,
        env_file=tmp_path / ".env.empty",
    )


def test_email_validation_rejects_typos_and_fake_domains(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)

    ok_typo, msg_typo = svc.validate_email_address("aman@gmai.com")
    assert not ok_typo
    assert "gmail.com" in msg_typo

    ok_fake, _ = svc.validate_email_address("user@example.com")
    assert not ok_fake

    ok_bad_fmt, _ = svc.validate_email_address("not-an-email")
    assert not ok_bad_fmt

    ok_valid, normalized = svc.validate_email_address("Aman.Test@Gmail.com")
    assert ok_valid
    assert normalized == "aman.test@gmail.com"


def test_single_owner_lock_prevents_unauthorized_account_creation(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)

    owner_res = svc.register_user("owner@gmail.com", "OwnerPass123!")
    assert owner_res.ok
    assert owner_res.recovery_key.startswith("AURA-")

    blocked = svc.register_user("intruder@gmail.com", "IntruderPass123!")
    assert not blocked.ok
    assert "owner" in blocked.message.lower()

    wrong_owner = svc.register_user(
        "intruder@gmail.com",
        "IntruderPass123!",
        owner_password="WrongPassword123!",
    )
    assert not wrong_owner.ok

    authorized = svc.register_user(
        "member@gmail.com",
        "MemberPass123!",
        owner_password="OwnerPass123!",
    )
    assert authorized.ok
    assert authorized.recovery_key.startswith("AURA-")


def test_password_reset_requires_valid_recovery_key_and_rotates_key(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)
    reg = svc.register_user("owner@gmail.com", "InitialPass123!")
    assert reg.ok
    first_key = reg.recovery_key

    no_key = svc.reset_password("owner@gmail.com", "HijackedPass123!")
    assert not no_key.ok
    assert svc.authenticate("owner@gmail.com", "InitialPass123!").ok

    bad_key = svc.reset_password(
        "owner@gmail.com",
        "HijackedPass123!",
        recovery_key="AURA-0000-0000-0000-0000",
    )
    assert not bad_key.ok
    assert svc.authenticate("owner@gmail.com", "InitialPass123!").ok

    good_reset = svc.reset_password(
        "owner@gmail.com",
        "UpdatedPass456!",
        recovery_key=first_key,
    )
    assert good_reset.ok
    assert good_reset.recovery_key.startswith("AURA-")
    assert good_reset.recovery_key != first_key
    assert svc.authenticate("owner@gmail.com", "UpdatedPass456!").ok

    reused_key = svc.reset_password(
        "owner@gmail.com",
        "AnotherPass789!",
        recovery_key=first_key,
    )
    assert not reused_key.ok


def test_google_identity_enforces_verified_email_and_owner_lock(tmp_path: Path) -> None:
    svc = _make_service(tmp_path)

    unverified = svc.complete_google_identity("owner@gmail.com", email_verified=False)
    assert not unverified.ok

    first_owner = svc.complete_google_identity("owner@gmail.com", email_verified=True)
    assert first_owner.ok
    assert first_owner.username == "owner@gmail.com"

    stranger = svc.complete_google_identity("stranger@gmail.com", email_verified=True)
    assert not stranger.ok
    assert "not authorized" in stranger.message.lower()

    returning = svc.complete_google_identity("owner@gmail.com", email_verified=True)
    assert returning.ok


def test_remember_checkbox_width_fits_full_label_without_clipping() -> None:
    pytest.importorskip("PySide6")
    from PySide6.QtGui import QFontMetrics
    from PySide6.QtWidgets import QApplication

    from aura.ui.aurora_login import RememberCheckBox

    app = QApplication.instance() or QApplication([])
    assert app is not None

    checkbox = RememberCheckBox("Remember me")
    hint = checkbox.sizeHint()
    fm = QFontMetrics(checkbox.font())
    text_width = fm.horizontalAdvance("Remember me")
    painted_left = checkbox._BOX_X + checkbox._BOX_SIZE + checkbox._SPACING

    assert hint.width() >= painted_left + text_width + 8
    assert checkbox.minimumWidth() >= hint.width()
