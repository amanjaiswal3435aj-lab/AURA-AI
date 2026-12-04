"""Module entry point supporting `python -m aura` and `python -m aura --gui`."""

import sys

from aura.core.application import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
