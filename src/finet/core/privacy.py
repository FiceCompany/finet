"""Owner-only permissions for the files Fi.Net keeps on this machine.

Chats, drafts and received pictures are only as private as the folder they sit
in.  A default Windows install inherits the ACL of its parent (often
``Users\\Public`` or a shared drive) and POSIX folders inherit the umask, so a
second local account could read every message the user ever received.

:func:`restrict_path` applies the same rule the headless server already uses for
its identity file: the current account plus SYSTEM and Administrators, with no
inheritance.  Directories get ``(OI)(CI)`` so files created inside inherit the
restriction without an extra ``icacls`` call per message.

Everything is best-effort.  A FAT/exFAT stick, a domain policy that forbids ACL
changes, or a missing ``icacls`` must not stop the application from opening its
own database.
"""
from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import Set

logger = logging.getLogger("finet.privacy")

_DONE: Set[str] = set()


def _owner_principal() -> str:
    user = str(os.environ.get("USERNAME") or "").strip()
    domain = str(os.environ.get("USERDOMAIN") or "").strip()
    return f"{domain}\\{user}" if user and domain else user


def restrict_path(path: Path | str, *, directory: bool | None = None) -> bool:
    """Make ``path`` readable only by its owner (and the system).

    ``directory`` defaults to whether the path exists and is a folder.  Returns
    ``True`` when the path was already fine or the restriction succeeded; a
    ``False`` means the caller should still keep working, just without the
    extra protection.
    """
    try:
        target = Path(path)
    except (TypeError, ValueError):
        return False
    key = str(target)
    if key in _DONE:
        return True
    try:
        if not target.exists():
            return False
        is_dir = target.is_dir() if directory is None else bool(directory)
        os.chmod(target, 0o700 if is_dir else 0o600)
    except OSError:
        logger.debug("could not set permissions on %s", target, exc_info=True)
        return False
    if os.name != "nt":
        _DONE.add(key)
        return True

    principal = _owner_principal()
    if not principal:
        logger.warning("cannot determine the owner of %s; ACL left unchanged", target)
        return False
    inherit = "(OI)(CI)" if is_dir else ""
    grants = (
        f"{principal}:{inherit}F",
        f"*S-1-5-18:{inherit}F",  # LOCAL SYSTEM
        f"*S-1-5-32-544:{inherit}F",  # Administrators
    )
    command = ["icacls", str(target), "/inheritance:r"]
    for grant in grants:
        command.extend(["/grant:r", grant])
    try:
        done = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("could not restrict the ACL of %s: %s", target, exc)
        return False
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()
        logger.warning(
            "could not restrict the ACL of %s: %s",
            target,
            detail or f"icacls exited with {done.returncode}",
        )
        return False
    _DONE.add(key)
    return True
