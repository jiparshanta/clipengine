"""Entry point: `python -m v2.run ...` (see v2/app/cli.py)."""
from __future__ import annotations

import sys

from .app.cli import main

if __name__ == "__main__":
    sys.exit(main())
