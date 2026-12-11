"""File helpers for downloads.

Everything that turns an *untrusted* name (a peer-supplied filename, transfer
id or attachment name) into a path on disk goes through this module.  The two
invariants enforced here are:

1. the result is a single path component — never a directory, never ``..``;
2. the result cannot address a Windows device (``CON``, ``NUL``, ``COM1`` …),
   which would otherwise silently redirect a write away from the filesystem.
"""
from __future__ import annotations

import base64
import hashlib
from pathlib import Path
from typing import Optional

from finet.core.config import DOWNLOADS_DIR, TEMP_DIR

_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

_MAX_NAME_LEN = 200

_ILLEGAL_CHARS = frozenset('<>:"/\\|?*')


def safe_token(value: object, *, max_len: int = 64, fallback: str = "part") -> str:
    """Return a filesystem-safe token derived from an untrusted identifier.

    Only ``[A-Za-z0-9_-]`` survive.  Used for transfer ids, which are never
    meant to be human-readable.
    """
    cleaned = "".join(ch for ch in str(value or "") if ch.isalnum() or ch in ("-", "_"))
    return cleaned[:max_len] or fallback


def safe_filename(name: object) -> str:
    """Return a basename that is safe to create inside a directory.

    Strips any directory component (including ``..``), replaces characters that
    are illegal on Windows, neutralises reserved device names, and trims
    trailing dots/spaces — Windows drops those silently, so ``secret.txt.``
    would otherwise overwrite ``secret.txt``.
    """
    candidate = Path(str(name or "")).name
    cleaned = "".join(ch if (ch.isprintable() and ch not in _ILLEGAL_CHARS) else "_" for ch in candidate)
    cleaned = cleaned.strip().rstrip(". ")
    if not cleaned or cleaned in (".", ".."):
        return "file.bin"
    if cleaned.split(".")[0].rstrip(" ").upper() in _RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    if len(cleaned) > _MAX_NAME_LEN:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and 0 < len(ext) <= 16:
            cleaned = f"{stem[: _MAX_NAME_LEN - len(ext) - 1]}.{ext}"
        else:
            cleaned = cleaned[:_MAX_NAME_LEN]
    return cleaned or "file.bin"


def unique_path(directory: Path, name: object) -> Path:
    """Return a non-existing path inside ``directory`` for ``name``.

    The result is guaranteed to stay inside ``directory``: the name is reduced
    to a single safe component first, and the resolved path is re-checked
    against the directory afterwards.
    """
    base = Path(directory)
    safe = safe_filename(name)
    candidate = base / safe
    counter = 1
    while candidate.exists() or candidate.is_symlink():
        candidate = base / f"{Path(safe).stem}_{counter}{Path(safe).suffix}"
        counter += 1
    resolved = candidate.resolve()
    try:
        resolved.relative_to(base.resolve())
    except ValueError as exc:  # pragma: no cover - defence in depth
        raise ValueError(f"refusing to write outside {base}: {safe!r}") from exc
    return resolved


def incoming_part_path(file_id: object) -> Path:
    """Return a temp path for an in-progress transfer.

    The name is derived entirely from a digest of the untrusted transfer id, so
    a peer cannot steer the write out of the temp directory nor collide with
    another transfer's partial file.
    """
    digest = hashlib.sha256(str(file_id or "").encode("utf-8", "replace")).hexdigest()[:24]
    return TEMP_DIR / f"incoming-{digest}.part"


def ensure_dirs(downloads_dir: Optional[Path] = None) -> None:
    """Create the temp and download directories, ignoring unwritable paths.

    The temp folder and Fi.Net's own ``files`` folder are made owner-only.  A
    downloads folder the user pointed somewhere else is left alone: on a shared
    drive that choice may be deliberate, and changing its ACL would surprise
    everybody using it.
    """
    from finet.core.privacy import restrict_path

    target = Path(downloads_dir) if downloads_dir else DOWNLOADS_DIR
    for directory in (TEMP_DIR, target):
        try:
            Path(directory).mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
    restrict_path(TEMP_DIR, directory=True)
    try:
        if target.resolve() == DOWNLOADS_DIR.resolve():
            restrict_path(target, directory=True)
    except OSError:
        pass


def b64_to_pixmap_bytes(b64: str) -> Optional[bytes]:
    if not b64:
        return None
    try:
        return base64.b64decode(b64)
    except Exception:
        return None


def save_download(name: str, data: bytes, directory: Optional[Path] = None) -> Path:
    """Write ``data`` into the downloads directory under a safe name."""
    target_dir = Path(directory) if directory is not None else DOWNLOADS_DIR
    ensure_dirs(target_dir)
    path = unique_path(target_dir, name)
    path.write_bytes(data)
    return path
