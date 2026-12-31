"""Section 16 governance tests: installer rebuild safety, spec, wheel, and CI gates."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_s16_1_build_installer_enforces_clean_dist() -> None:
    script = (REPO_ROOT / "scripts/build_installer.ps1").read_text(encoding="utf-8")
    assert "[switch]$CleanDist" in script
    assert "$EffectiveCleanDist" in script
    assert "build_windows.ps1" in script and "-CleanDist" in script


def test_s16_2_pyinstaller_spec_and_build_windows_bundle_required_assets() -> None:
    spec = (REPO_ROOT / "packaging/aura_ai.spec").read_text(encoding="utf-8")
    assert ".md" in spec
    assert "pyttsx3.drivers.sapi5" in spec
    assert "alembic" in spec

    build_win = (REPO_ROOT / "scripts/build_windows.ps1").read_text(encoding="utf-8")
    assert "[switch]$CleanDist" in build_win
    assert "master_v1.0.0.md" in build_win
    assert "aura_login_reference.png" in build_win
    assert "aura_static_login_reference.png" in build_win

    migration_0007 = REPO_ROOT / "src/aura/storage/alembic/versions/0007_external_integrations.py"
    assert migration_0007.is_file()


def test_s16_3_verify_wheel_and_workflows_stay_aligned() -> None:
    verify_wheel = (REPO_ROOT / "scripts/verify_wheel.py").read_text(encoding="utf-8")
    assert "0007_external_integrations.py" in verify_wheel
    assert "aura/ui/assets/aura_login_reference.png" in verify_wheel
    assert "aura/ui/assets/aura_static_login_reference.png" in verify_wheel

    ci_yml = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "uv lock --check" in ci_yml
    assert "scripts/verify_wheel.py" in ci_yml

    gov_yml = (REPO_ROOT / ".github/workflows/governance.yml").read_text(encoding="utf-8")
    assert "scripts/verify_governance.ps1" in gov_yml
