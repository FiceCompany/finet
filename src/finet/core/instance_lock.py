"""One Fi.Net process per data folder.

Two copies of the client share the same accounts, database, downloads and
cache.  Running both at once is how a database gets corrupted and how the
second window silently misses messages, so the second instance is refused.

``QLockFile`` is used instead of a named mutex because it records the owning
PID: a crashed process does not leave the program permanently refusing to
start.  A folder that cannot be locked at all (read-only medium, restricted
ACL) is reported as ``permission`` and the caller continues without a lock
rather than blocking the application.
"""
from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import QLockFile

#: Hidden on purpose: it sits next to the accounts and must not look like data.
LOCK_NAME = ".finet-instance.lock"
#: A lock abandoned by a crashed process on another host is considered stale
#: after this long.  A dead local PID is detected immediately by QLockFile.
STALE_LOCK_MS = 30_000
TRY_LOCK_MS = 100

OK = "ok"
BUSY = "busy"
PERMISSION = "permission"


def acquire(data_root: Path) -> tuple[QLockFile | None, str]:
    """Try to become the one running instance for ``data_root``.

    Returns ``(lock, "ok")`` on success, ``(None, "busy")`` when another
    process holds the lock, and ``(None, "permission")`` when the lock file
    cannot be created at all.
    """
    try:
        lock = QLockFile(str(Path(data_root) / LOCK_NAME))
    except Exception:
        return None, PERMISSION

    lock.setStaleLockTime(STALE_LOCK_MS)
    if lock.tryLock(TRY_LOCK_MS):
        return lock, OK
    if lock.error() == QLockFile.LockError.PermissionError:
        return None, PERMISSION
    return None, BUSY
