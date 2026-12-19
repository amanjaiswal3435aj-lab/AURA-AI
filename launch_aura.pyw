import ctypes
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

env_file = ROOT / ".env"
if env_file.is_file():
    for line in env_file.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

os.environ.setdefault("PYTHONUTF8", "1")

from aura.ui.runner import main  # noqa: E402

try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AuraAI.Desktop.App")
except Exception as exc:
    import logging
    logging.getLogger("aura.launcher").debug("AppUserModelID setup skipped: %s", exc)

if __name__ == "__main__":
    raise SystemExit(main())
