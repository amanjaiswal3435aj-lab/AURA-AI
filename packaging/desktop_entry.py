"""Frozen Windows executable entry point for AURA AI."""

from __future__ import annotations

import multiprocessing
import sys


def launch(argv: list[str] | None = None) -> int:
    """Launch AURA AI in GUI mode by default, or headless mode when --headless is passed."""
    from aura.core.application import main

    args = list(sys.argv[1:] if argv is None else argv)
    if "--headless" in args:
        cleaned = [arg for arg in args if arg != "--headless"]
        return int(main(cleaned))
    if "--gui" not in args:
        args.append("--gui")
    return int(main(args))


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(launch())
