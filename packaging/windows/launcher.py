"""PyInstaller entry point for Manu Desktop Buddy (Windows portable build)."""

from __future__ import annotations

import sys

from manu_buddy.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
