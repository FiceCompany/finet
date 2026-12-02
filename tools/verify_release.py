#!/usr/bin/env python3
"""Verify a built distribution against its signed manifest."""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from finet.core.integrity import PUBLIC_KEY_HEX, verify_release  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dist", help="distribution directory to verify")
    args = parser.parse_args()

    root = Path(args.dist)
    problems = verify_release(root)
    print("public key SHA-256:", hashlib.sha256(bytes.fromhex(PUBLIC_KEY_HEX)).hexdigest())
    if problems:
        print("VERIFY FAILED")
        for problem in problems:
            print(" -", problem)
        return 1
    print(f"VERIFY OK: {root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
