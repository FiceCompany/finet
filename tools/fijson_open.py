#!/usr/bin/env python3
"""Read a Fi.Net chat export without starting the messenger.

Usage:
    python tools/fijson_open.py path\\to\\chats.fijson
    python tools/fijson_open.py path\\to\\chats.json --lang EN

The passphrase is asked on the terminal; it is never written to disk, and the
script does not touch accounts, the database or the network.  Set
``FIJSON_PASSWORD`` to avoid the prompt in a scripted run.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from finet.core import chat_export  # noqa: E402
from finet.ui.i18n import T, set_lang  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Open a Fi.Net .fijson or .json chat export."
    )
    parser.add_argument("path", help="export file to read")
    parser.add_argument(
        "--lang",
        choices=("RU", "EN"),
        default="RU",
        help="language for system notices in the transcript",
    )
    args = parser.parse_args(argv)
    set_lang(args.lang)

    path = Path(args.path)
    if not path.is_file():
        print(T("fijson_open_failed", error=str(path)), file=sys.stderr)
        return 2

    sealed = path.suffix.lower() == ".fijson"
    password = os.environ.get("FIJSON_PASSWORD", "")
    from_env = bool(password)
    if sealed and not password:
        try:
            password = getpass.getpass(T("fijson_password") + " ")
        except (EOFError, KeyboardInterrupt):
            return 2

    while True:
        try:
            payload = chat_export.read_export(path, password)
            break
        except ValueError as exc:
            if sealed and str(exc) == "bad-password":
                print(T("fijson_password_wrong"), file=sys.stderr)
                if from_env:
                    # A scripted run must fail instead of silently waiting for
                    # a terminal that will never answer.
                    return 2
                try:
                    password = getpass.getpass(T("fijson_password") + " ")
                except (EOFError, KeyboardInterrupt):
                    return 2
                continue
            print(T("fijson_bad_format"), file=sys.stderr)
            return 2

    print(chat_export.transcript_text(payload, T))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
