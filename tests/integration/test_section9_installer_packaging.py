"""Integration checks for the Inno Setup Windows installer script and build helper."""

from __future__ import annotations

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_inno_setup_script_defines_start_menu_and_optional_startup_shortcuts() -> None:
    """Validate packaging/aura_ai.iss structure, privileges, and shortcut tasks."""
    iss_path = _REPO_ROOT / "packaging" / "aura_ai.iss"
    assert iss_path.is_file()

    iss_src = iss_path.read_text(encoding="utf-8")
    for required in (
        "[Setup]",
        "[Tasks]",
        "[Files]",
        "[Icons]",
        "[Run]",
        "AppId={{",
        "PrivilegesRequired=lowest",
        "PrivilegesRequiredOverridesAllowed=dialog",
        "ArchitecturesAllowed=x64compatible",
        'Name: "desktopicon"',
        'Name: "startupicon"',
        r"{autoprograms}\{#MyAppName}\{#MyAppName}",
        r"{autoprograms}\{#MyAppName}\Uninstall {#MyAppName}",
        r"{autodesktop}\{#MyAppName}",
        r"{autostartup}\{#MyAppName}",
        "Tasks: startupicon",
        "Tasks: desktopicon",
        "AURA-AI.exe",
        "OutputBaseFilename=AURA-AI-Setup-{#MyAppVersion}",
    ):
        assert required in iss_src, f"Missing expected Inno Setup directive: {required}"


def test_build_installer_powershell_helper_wires_version_bundle_and_iscc() -> None:
    """Validate scripts/build_installer.ps1 version lookup, PyInstaller fallback, and ISCC call."""
    script_path = _REPO_ROOT / "scripts" / "build_installer.ps1"
    assert script_path.is_file()

    ps_src = script_path.read_text(encoding="utf-8")
    for required in (
        "pyproject.toml",
        r"scripts\build_windows.ps1",
        r"dist\AURA-AI",
        r"packaging\aura_ai.iss",
        r"dist\installer",
        "ISCC.exe",
        "/DMyAppVersion=$Version",
        "/DSourceDir=$DistDir",
        "/DOutputDir=$OutputDir",
        "AURA-AI-Setup-$Version.exe",
    ):
        assert required in ps_src, f"Missing expected build_installer.ps1 token: {required}"
