"""Instance marker for a data folder.

The launcher uses the marker to give a second window its own profile, so a
busy folder must be detectable, a released lock must become available again,
and a crashed holder must not leave the folder looking busy forever.  The
cross-process case runs in a child interpreter because QLockFile is
process-scoped.
"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
SRC = PROJECT_ROOT / "src"

CHILD = f"""
import sys, time
sys.path.insert(0, {SRC.as_posix()!r})
from pathlib import Path
from finet.core.instance_lock import acquire
lock, status = acquire(Path(sys.argv[1]))
print(status, flush=True)
time.sleep(60)
"""


def _check(label: str, ok: bool, detail: str = "") -> bool:
    print(f"  [{'ok' if ok else 'FAIL'}] {label}{f' :: {detail}' if detail else ''}")
    return ok


def main() -> int:
    sys.path.insert(0, str(SRC))
    from finet.core.instance_lock import acquire

    print("-- instance marker --")
    checks: list[bool] = []

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        first, status = acquire(root)
        checks.append(_check("first acquire", status == "ok" and first is not None, status))

        second, status = acquire(root)
        checks.append(_check("second acquire is busy", status == "busy", status))

        if first is not None:
            first.unlock()
        third, status = acquire(root)
        checks.append(_check("after release", status == "ok" and third is not None, status))
        if third is not None:
            third.unlock()

        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        env.setdefault("QT_QPA_PLATFORM", "offscreen")
        child = subprocess.Popen(
            [sys.executable, "-c", CHILD, str(root)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(PROJECT_ROOT),
            env=env,
        )
        try:
            line = child.stdout.readline().strip() if child.stdout else ""
            checks.append(_check("child process acquired", line == "ok", line or "no output"))

            held, status = acquire(root)
            checks.append(_check("parent sees child as busy", status == "busy", status))
        finally:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)

        recovered = None
        recovered_status = "busy"
        for _ in range(30):
            recovered, recovered_status = acquire(root)
            if recovered_status == "ok":
                break
            time.sleep(0.1)
        checks.append(
            _check("dead holder does not block", recovered_status == "ok", recovered_status)
        )
        if recovered is not None:
            recovered.unlock()

    print()
    print("RESULT:", "PASS" if all(checks) else "FAIL")
    return 0 if all(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
