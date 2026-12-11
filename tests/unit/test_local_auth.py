"""Unit tests for LocalAuthService credential storage and verification."""

from __future__ import annotations

from pathlib import Path

from aura.core.auth import LocalAuthService


def test_register_and_authenticate_local_user(tmp_path: Path) -> None:
    service = LocalAuthService(auth_file=tmp_path / "auth_users.json")

    created = service.register_user("Aman.Jaiswal", "StrongPass!23")
    assert created.ok is True
    assert created.username == "Aman.Jaiswal"

    authenticated = service.authenticate("aman.jaiswal", "StrongPass!23")
    assert authenticated.ok is True
    assert authenticated.username == "Aman.Jaiswal"

    wrong_pw = service.authenticate("aman.jaiswal", "WrongPass!23")
    assert wrong_pw.ok is False
    assert "Invalid password" in wrong_pw.message


def test_duplicate_and_weak_registration_rejected(tmp_path: Path) -> None:
    service = LocalAuthService(auth_file=tmp_path / "auth_users.json")

    short_pw = service.register_user("aman", "short")
    assert short_pw.ok is False

    first = service.register_user("aman", "ValidPass!23")
    assert first.ok is True

    duplicate = service.register_user("AMAN", "ValidPass!23")
    assert duplicate.ok is False
    assert "already exists" in duplicate.message


def test_missing_user_rejected(tmp_path: Path) -> None:
    service = LocalAuthService(auth_file=tmp_path / "auth_users.json")
    result = service.authenticate("unknown@example.com", "AnyPassword123")
    assert result.ok is False
