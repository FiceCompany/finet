#!/usr/bin/env python3
"""Run a dedicated Fi.Net server ("Your Server" connection method).

Usage:
    python server.py --port 9400 --name "My Fi.Net Server"

Keep the data directory (default ``~/.finet-server``) on persistent storage:
it holds the server identity, and deleting it gives the server a new Fi.nID.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from finet.server_node import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
