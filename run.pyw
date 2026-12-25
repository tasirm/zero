"""Windowless entrypoint for Freefall for Windows GUI."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from freefall_win.app import run_app  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(run_app())
