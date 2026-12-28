# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller Windows onedir build specification for AURA AI."""

import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules

REPO_ROOT = Path(SPECPATH).resolve().parent
SRC_DIR = REPO_ROOT / "src"
AURA_PKG_DIR = SRC_DIR / "aura"
ALEMBIC_DIR = AURA_PKG_DIR / "storage" / "alembic"
ENTRY_SCRIPT = REPO_ROOT / "packaging" / "desktop_entry.py"
CONSOLE_MODE = os.environ.get("AURA_BUILD_CONSOLE", "0").strip() == "1"

ASSET_SUFFIXES = {
    ".qss",
    ".yaml",
    ".yml",
    ".json",
    ".svg",
    ".png",
    ".ico",
    ".ini",
    ".mako",
    ".sql",
    ".md",
}
datas = []
seen_datas = set()


def _add_data_file(file_path: Path) -> None:
    rel_parent = file_path.parent.relative_to(SRC_DIR).as_posix()
    entry = (str(file_path), rel_parent)
    if entry not in seen_datas:
        seen_datas.add(entry)
        datas.append(entry)


if AURA_PKG_DIR.exists():
    for asset_path in AURA_PKG_DIR.rglob("*"):
        if asset_path.is_file() and asset_path.suffix.lower() in ASSET_SUFFIXES:
            _add_data_file(asset_path)

if ALEMBIC_DIR.exists():
    for migration_file in ALEMBIC_DIR.rglob("*"):
        if (
            migration_file.is_file()
            and "__pycache__" not in migration_file.parts
            and migration_file.suffix.lower() not in {".pyc", ".pyo"}
        ):
            _add_data_file(migration_file)

icon_candidates = [
    REPO_ROOT / "assets" / "aura.ico",
    AURA_PKG_DIR / "ui" / "assets" / "aura.ico",
]
icon_file = next((str(p) for p in icon_candidates if p.is_file()), None)

hiddenimports = sorted(
    set(
        collect_submodules("aura")
        + collect_submodules("alembic")
        + [
            "PySide6.QtCore",
            "PySide6.QtGui",
            "PySide6.QtWidgets",
            "pydantic",
            "pydantic_settings",
            "sqlalchemy.dialects.sqlite",
            "logging.config",
            "sqlite3",
            "imaplib",
            "smtplib",
            "urllib.request",
            "pyttsx3.drivers",
            "pyttsx3.drivers.sapi5",
            "keyring.backends.Windows",
        ]
    )
)

a = Analysis(
    [str(ENTRY_SCRIPT)],
    pathex=[str(SRC_DIR)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "pytest",
        "_pytest",
        "ruff",
        "mypy",
        "tkinter",
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AURA-AI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=CONSOLE_MODE,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=icon_file,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="AURA-AI",
)
