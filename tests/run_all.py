#!/usr/bin/env python3
"""Run every standalone test file in this folder and report one summary.

Each ``test_*.py`` here is a self-contained script with its own ``main()`` and
its own exit code, so there was no way to ask "is the tree green?" without
starting seventy files by hand and reading seventy tails.  This runner starts
them one after another in separate processes and answers that question with
one exit code.

Usage:
    python tests/run_all.py                 # everything
    python tests/run_all.py drop server     # only files whose name contains a word
    python tests/run_all.py --stop          # stop at the first failure
    python tests/run_all.py --list          # print what would run

The environment a test needs is set here, once: UTF-8 output (the checks print
Cyrillic) and the offscreen Qt platform (there is no display on a build
machine).  ``_isolate`` still keeps each test inside its own throwaway data
folder, so nothing here touches the real account.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _test_files(filters: list[str]) -> list[Path]:
    files = sorted(HERE.glob("test_*.py"))
    if filters:
        files = [
            path
            for path in files
            if any(word.lower() in path.stem.lower() for word in filters)
        ]
    return files


def main(argv: list[str]) -> int:
    stop = "--stop" in argv
    list_only = "--list" in argv
    filters = [arg for arg in argv if not arg.startswith("-")]

    files = _test_files(filters)
    if not files:
        print("No test files matched.")
        return 1
    if list_only:
        for path in files:
            print(path.name)
        print(f"{len(files)} file(s)")
        return 0

    env = dict(os.environ)
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("QT_QPA_PLATFORM", "offscreen")

    failures: list[tuple[str, int]] = []
    started = time.monotonic()
    for index, path in enumerate(files, start=1):
        begin = time.monotonic()
        result = subprocess.run(
            [sys.executable, str(path)],
            cwd=str(HERE.parent),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        elapsed = time.monotonic() - begin
        mark = "ok  " if result.returncode == 0 else "FAIL"
        print(f"[{mark}] {index:2}/{len(files)} {path.name} ({elapsed:.1f}s)")
        if result.returncode != 0:
            failures.append((path.name, result.returncode))
            tail = (result.stdout or "").strip().splitlines()[-12:]
            for line in tail:
                print(f"       {line}")
            if stop:
                break

    total = time.monotonic() - started
    print()
    if failures:
        print(f"FAILED {len(failures)} of {len(files)} file(s) in {total:.0f}s:")
        for name, code in failures:
            print(f"  {name} (exit {code})")
        return 1
    print(f"ALL PASSED: {len(files)} file(s) in {total:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
