import ctypes
from aura.ui.runner import main

try:
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AuraAI.Desktop.App")
except Exception as exc:
    import logging
    logging.getLogger("aura.launcher").debug("AppUserModelID setup skipped: %s", exc)

if __name__ == "__main__":
    raise SystemExit(main())
