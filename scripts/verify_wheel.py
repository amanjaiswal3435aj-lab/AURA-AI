"""Verify built wheel bundles Alembic migrations and boots cleanly out-of-repo."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REQUIRED_ALEMBIC = {
    "aura/storage/alembic/__init__.py",
    "aura/storage/alembic/env.py",
    "aura/storage/alembic/versions/__init__.py",
    "aura/storage/alembic/versions/0007_external_integrations.py",
}

REQUIRED_ASSETS = {
    "aura/prompting/templates/master_v1.0.0.md",
    "aura/ui/assets/aura_login_reference.png",
    "aura/ui/assets/aura_static_login_reference.png",
}


def verify_wheel(dist_dir: Path) -> None:
    wheels = sorted(dist_dir.glob("*.whl"))
    if not wheels:
        raise RuntimeError(f"No wheel found in {dist_dir}")
    with tempfile.TemporaryDirectory(prefix="aura_whl_") as tmp:
        tpath = Path(tmp)
        unpacked, data_dir = tpath / "unpacked", tpath / "data"
        unpacked.mkdir()
        data_dir.mkdir()
        with zipfile.ZipFile(wheels[0]) as zf:
            namelist = set(zf.namelist())
            missing_alembic = sorted(REQUIRED_ALEMBIC - namelist)
            if missing_alembic:
                raise RuntimeError(f"Wheel missing Alembic files: {missing_alembic}")
            missing_assets = sorted(REQUIRED_ASSETS - namelist)
            if missing_assets:
                raise RuntimeError(f"Wheel missing package assets: {missing_assets}")
            zf.extractall(unpacked)
        site_pkg = Path.cwd() / ".venv" / "Lib" / "site-packages"
        smoke = "\n".join(
            [
                "import asyncio, logging, os, sys",
                "from pathlib import Path",
                f"sys.path.insert(0, {str(unpacked)!r})",
                f"sys.path.append({str(site_pkg)!r})",
                "import aura",
                "actual = os.path.normcase(str(Path(aura.__file__).resolve()))",
                f"expected = os.path.normcase(str(Path({str(unpacked)!r}).resolve()))",
                "if not actual.startswith(expected):",
                "    raise RuntimeError(f'Imported aura from {actual}')",
                "from sqlalchemy import text",
                "from aura.core.application import Application",
                "from aura.core.config import Settings",
                "async def run():",
                (
                    "    s = Settings(_env_file=None, environment='testing', "
                    f"data_dir=Path({str(data_dir)!r}))"
                ),
                "    app = Application(s, logging.getLogger('wheel.smoke'))",
                "    await app.start()",
                "    try:",
                "        tools = len(app.tool_registry.list_metadata())",
                "        if tools != 175:",
                "            raise RuntimeError(f'Expected 175 tools, got {tools}')",
                "        with app.database_manager.session_scope() as sess:",
                (
                    "            rev = sess.execute("
                    "text('SELECT version_num FROM alembic_version')).scalar_one()"
                ),
                "        if rev != '0007_external_integrations':",
                "            raise RuntimeError(f'Unexpected revision: {rev}')",
                "        print(f'Wheel smoke PASSED: tools={tools}, revision={rev}')",
                "    finally:",
                "        await app.shutdown()",
                "asyncio.run(run())",
            ]
        )
        proc = subprocess.run([sys.executable, "-I", "-c", smoke], cwd=str(tpath), check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"Wheel smoke exited with {proc.returncode}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python scripts/verify_wheel.py <dist_dir>")
    verify_wheel(Path(sys.argv[1]))
