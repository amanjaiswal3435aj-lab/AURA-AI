<#
.SYNOPSIS
    Freeze AURA AI CLI (`aura`) and desktop GUI (`aura-gui`) on Windows 11
    with PyInstaller while bundling Alembic migrations and AURA submodules.
#>
[CmdletBinding()]
param(
    [string]$ProjectRoot = "D:\AURA AI (Autonomous Utility and Reasoning Assistant)",
    [string]$OutputRoot = "dist\pyinstaller",
    [string]$WorkRoot = "build\pyinstaller"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$utf8 = [System.Text.UTF8Encoding]::new($false)

Set-Location -Path $ProjectRoot

$specPath = Join-Path $WorkRoot "aura_ai.spec"
New-Item -ItemType Directory -Path $WorkRoot -Force | Out-Null
New-Item -ItemType Directory -Path $OutputRoot -Force | Out-Null

$specContent = @"
# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

project_root = Path(r"$ProjectRoot")
src_root = project_root / "src"

aura_datas, aura_binaries, aura_hiddenimports = collect_all("aura")
alembic_datas = collect_data_files("aura.storage.alembic")
alembic_mods = collect_submodules("aura.storage.alembic")
deployment_mods = collect_submodules("aura.deployment")
evaluation_mods = collect_submodules("aura.evaluation")

hiddenimports = sorted(
    set(
        aura_hiddenimports
        + alembic_mods
        + deployment_mods
        + evaluation_mods
        + [
            "alembic",
            "alembic.config",
            "alembic.command",
            "alembic.runtime.migration",
            "sqlalchemy.ext.asyncio",
            "PySide6.QtCore",
            "PySide6.QtGui",
            "PySide6.QtWidgets",
        ]
    )
)

datas = aura_datas + alembic_datas

cli_analysis = Analysis(
    [str(src_root / "aura" / "__main__.py")],
    pathex=[str(src_root)],
    binaries=aura_binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
cli_pyz = PYZ(cli_analysis.pure)
cli_exe = EXE(
    cli_pyz,
    cli_analysis.scripts,
    [],
    exclude_binaries=True,
    name="aura",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

gui_analysis = Analysis(
    [str(src_root / "aura" / "ui" / "runner.py")],
    pathex=[str(src_root)],
    binaries=aura_binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
gui_pyz = PYZ(gui_analysis.pure)
gui_exe = EXE(
    gui_pyz,
    gui_analysis.scripts,
    [],
    exclude_binaries=True,
    name="aura-gui",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    cli_exe,
    cli_analysis.binaries,
    cli_analysis.zipfiles,
    cli_analysis.datas,
    gui_exe,
    gui_analysis.binaries,
    gui_analysis.zipfiles,
    gui_analysis.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name="aura-ai",
)
"@.Replace("`r`n", "`n") + "`n"

[System.IO.File]::WriteAllText($specPath, $specContent, $utf8)

uv run --with pyinstaller pyinstaller --noconfirm --clean --distpath $OutputRoot --workpath $WorkRoot $specPath
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller build failed with exit code $LASTEXITCODE"
}

$bundleDir = Join-Path $OutputRoot "aura-ai"
$cliExe = Join-Path $bundleDir "aura.exe"
$guiExe = Join-Path $bundleDir "aura-gui.exe"
$alembicDir = Join-Path $bundleDir "_internal\aura\storage\alembic"

if (-not (Test-Path $cliExe)) { throw "Missing frozen CLI executable: $cliExe" }
if (-not (Test-Path $guiExe)) { throw "Missing frozen GUI executable: $guiExe" }
if (-not (Test-Path $alembicDir)) { throw "Missing bundled Alembic directory: $alembicDir" }

Write-Host "FROZEN BUNDLE READY:" -ForegroundColor Green
Write-Host "  CLI:     $cliExe"
Write-Host "  GUI:     $guiExe"
Write-Host "  Alembic: $alembicDir"
