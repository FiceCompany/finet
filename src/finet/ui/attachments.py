"""Attachment rendering and saving helpers for chat widgets.

One place turns an attachment payload into HTML.  Four flavours are supported:

* **photo** — inline image plus a filename link;
* **GIF** — inline image (the server chat upgrades it to an animated object
  when the animated-GIF renderer is available) plus a filename link;
* **video** — a first-frame poster with a baked-in play badge, wrapped in a
  ``finet-video:`` link that opens the player, plus a filename link that saves
  the original file;
* **file** — a filename link only.

Everything that ends up as a path on disk goes through the hardened helpers in
:mod:`finet.storage.files`; nothing here trusts a peer-supplied name.
"""
from __future__ import annotations

import base64
import hashlib
import html
import logging
from pathlib import Path
from typing import Dict, Optional, Tuple

from PyQt6.QtCore import QUrl

from finet.core.config import TEMP_DIR
from finet.ui.i18n import T
from finet.storage.files import safe_filename, safe_token

logger = logging.getLogger("finet.ui.attachments")

#: Attachment kind -> the dictionary key naming it in the chat line.
_KIND_KEYS = {
    "video": "attach_kind_video",
    "photo": "attach_kind_photo",
    "gif": "attach_kind_gif",
    "file": "attach_kind_file",
}


AttachmentStore = Dict[str, dict]

#: Custom ``href`` schemes understood by the chat windows.
FILE_HREF = "finet-file:"
VIDEO_HREF = "finet-video:"

#: Characters allowed in an attachment id.  The id is rendered into an anchor
#: ``href`` and used as a dictionary key, so anything else is hashed away.
_SAFE_ID_CHARS = frozenset("0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ-_")


def _safe_int(value: object, default: int = 0) -> int:
    """Best-effort int conversion for peer-supplied numeric fields."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def _remote_path(value: object) -> bool:
    """Whether ``value`` is a network (UNC) path.

    ``local_path`` can ride in on a peer-supplied payload.  Opening a
    ``\\\\host\\share`` path on Windows makes the OS authenticate to that host,
    which hands the attacker the user's NTLM hash.  Such paths are never read.
    """
    text = str(value or "")
    return text.startswith(("\\\\", "//"))


def attachment_id(att: dict) -> str:
    """Return a stable, attribute-safe UI id for an attachment payload.

    The id may originate from a peer (``file_id``).  Values that already look
    like identifiers are kept verbatim so they stay stable across peers;
    anything else is replaced by a digest so it cannot break out of the anchor
    attribute it is rendered into.
    """
    existing = att.get("id") or att.get("file_id")
    if existing:
        text = str(existing)
        if text and set(text) <= _SAFE_ID_CHARS:
            return text[:64]
        return "h" + hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:32]
    digest_src = f"{att.get('name', '')}|{att.get('size', 0)}|{att.get('data_b64', '')[:128]}"
    return hashlib.sha256(digest_src.encode("utf-8", errors="ignore")).hexdigest()[:24]


def remember_attachment(store: AttachmentStore, att: dict) -> str:
    """Store ``att`` for later clicks — with its bytes on disk, not in memory.

    Materialising here rather than at each call site means no store can
    accidentally keep a whole conversation's worth of base64 alive.
    """
    aid = attachment_id(att)
    att.setdefault("id", aid)
    store[aid] = materialize_attachment(att)
    return aid


def decode_attachment(att: dict) -> bytes:
    """Return an attachment's bytes, from disk when that is where they live.

    A file we are sending ourselves is *not* re-encoded: a large attachment
    carries ``local_path`` and no ``data_b64`` at all, because base64-encoding
    a multi-gigabyte file just to hand it to the local player is what turned a
    large send into an out-of-memory crash.  Reading it back from disk is the
    cheap equivalent, and without it the sender cannot play their own video.
    """
    local = str(att.get("local_path") or "")
    if local and not att.get("data_b64") and not _remote_path(local):
        try:
            return Path(local).read_bytes()
        except Exception:
            logger.debug("attachment local_path unreadable: %s", local, exc_info=True)
    return base64.b64decode(att.get("data_b64") or "")


def attachment_kind(att: dict) -> str:
    """Classify an attachment payload: ``video``, ``gif``, ``photo`` or ``file``.

    The flags come from the sender, but a video is also recognised by its
    extension.  Otherwise a video attached through the generic *file* button —
    or one whose flag was lost — arrives as an opaque "File:" link with no
    player, which is what "my 30 MB video was sent as a regular file" means.
    """
    if att.get("is_video"):
        return "video"
    if att.get("is_gif"):
        return "gif"
    if att.get("is_photo"):
        return "photo"
    name = str(att.get("name") or "")
    try:
        from finet.ui.media import is_video_name

        if is_video_name(name):
            return "video"
    except Exception:  # noqa: BLE001 - classification must never raise
        pass
    # A GIF attached through the generic file button — or one whose ``is_gif``
    # flag was dropped somewhere in the chunked transfer — still has to animate.
    # Recognising it by extension is what keeps it from arriving as a dead
    # "File:" link with a .gif name.
    lowered = name.lower()
    if lowered.endswith(".gif"):
        return "gif"
    # Same for ordinary pictures: a photo sent through the file button (or one
    # whose flag was lost) was drawn as an opaque link instead of an image.
    if lowered.endswith((".png", ".jpg", ".jpeg", ".bmp", ".webp")):
        return "photo"
    return "file"


#: Largest inline payload written to the cache during a render pass.  A chat
#: window stores every attachment it has drawn so its link stays clickable, and
#: those arrive with the bytes inline — keeping that for a whole conversation
#: would make the window's memory grow with the entire history.  Bounded by what
#: one packet can carry anyway.
MATERIALIZE_MAX_BYTES = 48 * 1024 * 1024


def materialize_attachment(att: dict) -> dict:
    """Return ``att`` with its bytes on disk rather than in memory.

    The bytes are already needed on disk to draw the picture (see
    :func:`cache_media`), so the store keeps a path instead of the base64.
    ``decode_attachment`` reads from ``local_path`` first, so downloads, the
    video player and the poster generator all keep working unchanged — and the
    player now opens the file in place instead of making a second copy.

    **Pin the attachment id before calling this.**  The fallback id is a digest
    of the payload, so computing it after the bytes are gone would yield a
    different one.
    """
    out = dict(att)
    if out.get("local_path"):
        # Already a file: a large send, or an attachment received over the
        # chunked relay.
        out.pop("data_b64", None)
        return out
    b64 = out.get("data_b64")
    if not b64:
        return out
    # Rough decoded size — exactness does not matter for a threshold.
    if len(b64) * 3 // 4 > MATERIALIZE_MAX_BYTES:
        return out
    path = cache_media(out)
    if path is None:
        return out
    out["local_path"] = str(path)
    out.pop("data_b64", None)
    return out


def cache_media(att: dict) -> Optional[Path]:
    """Decode an image-like attachment to temp and return a local path.

    ``QTextBrowser`` is far happier with local file URLs than with multi-megabyte
    ``data:`` URLs, so every inline image is materialised once and reused.
    """
    try:
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        # The attachment id may come from a peer (``file_id``), so it must be
        # reduced to a safe token before it becomes part of a path.
        token = safe_token(attachment_id(att))
        suffix = Path(safe_filename(att.get("name") or "photo.png")).suffix or ".png"
        if len(suffix) > 8 or not suffix.startswith("."):
            suffix = ".png"
        path = TEMP_DIR / f"chat_media_{token}{suffix}"
        if not path.exists():
            # A file we are sending ourselves is still on disk: materialising it
            # from the local path costs nothing, whereas decoding it would mean
            # holding a multi-gigabyte base64 blob in memory just to show it.
            local = str(att.get("local_path") or "")
            if local and not _remote_path(local):
                try:
                    import shutil

                    shutil.copyfile(local, path)
                    return path
                except Exception:
                    pass
            path.write_bytes(decode_attachment(att))
        return path
    except Exception:
        return None


#: Backwards-compatible alias — the function is no longer photo-specific.
cache_photo = cache_media


def video_poster_path(att: dict) -> Optional[Path]:
    """First-frame thumbnail for a video attachment, or ``None``."""
    try:
        from finet.ui.media import video_poster

        local = str(att.get("local_path") or "")
        if local and not _remote_path(local):
            poster = video_poster(attachment_id(att), b"", path=local)
            if poster is not None:
                return poster
        return video_poster(attachment_id(att), decode_attachment(att))
    except Exception:
        return None


def _local_url(path: Path) -> str:
    return html.escape(QUrl.fromLocalFile(str(path)).toString())


def render_attachment_html(att: dict, store: AttachmentStore) -> str:
    """Render attachment HTML and keep the payload in a side store for clicks.

    For downloads a short custom ``href`` is used instead of embedding base64
    into the link, so clicking a file name works even for larger payloads.

    What lands in ``store`` has its bytes on disk, not in memory — see
    :func:`materialize_attachment`.  The id is pinned first, because the
    fallback id is derived from the payload and would change once the base64 is
    dropped.
    """
    aid = remember_attachment(store, att)
    att = store[aid]
    name = html.escape(att.get("name") or T("attach_kind_file").lower())
    # ``size`` arrives from the wire and may not be a number at all.
    size = _safe_int(att.get("size"))
    file_href = f"{FILE_HREF}{aid}"
    kind = attachment_kind(att)

    if att.get("unavailable") or not (att.get("data_b64") or att.get("local_path")):
        # Replayed from a room's history without its bytes (the history keeps
        # only the newest attachments).  A broken image would read as a bug.
        noun = T(_KIND_KEYS.get(kind, "attach_kind_file"))
        return (
            f'<i>{noun}: {name} ({size} {T("unit_bytes")}) — '
            f'{html.escape(T("attachment_unavailable"))}</i>'
        )

    if kind == "video":
        poster = video_poster_path(att)
        label = (
            f'<i>{T("attach_kind_video")}: <a href="{file_href}">{name}</a> '
            f'({size} {T("unit_bytes")})</i>'
        )
        if poster:
            try:
                from finet.ui.media import poster_display_width

                width = poster_display_width(poster)
            except Exception:  # noqa: BLE001
                width = 420
            return (
                f'<a href="{VIDEO_HREF}{aid}">'
                f'<img src="{_local_url(poster)}" alt="{name}" width="{width}"></a><br>{label}'
            )
        return (
            f'<i>{T("attach_kind_video")}: <a href="{VIDEO_HREF}{aid}">{name} '
            f'({size} {T("unit_bytes")})</a></i><br>{label}'
        )

    if kind in ("photo", "gif"):
        media = cache_media(att)
        noun = T(_KIND_KEYS[kind])
        width = 360 if kind == "gif" else 400
        if media:
            return (
                f'<img src="{_local_url(media)}" alt="{name}" width="{width}"><br>'
                f'<i>{noun}: <a href="{file_href}">{name}</a> ({size} {T("unit_bytes")})</i>'
            )
        return f'<i>{noun}: <a href="{file_href}">{name}</a> ({size} {T("unit_bytes")})</i>'

    return f'<i>{T("attach_kind_file")}: <a href="{file_href}">{name}</a> ({size} {T("unit_bytes")})</i>'


def attachment_by_id(store: AttachmentStore, aid: str) -> Optional[dict]:
    """Look up a stored attachment by its UI id."""
    return store.get(aid)


def attachment_from_url(store: AttachmentStore, url_str: str) -> Tuple[bytes, str]:
    """Resolve a QTextBrowser anchor URL to attachment bytes and filename."""
    for prefix in (FILE_HREF, VIDEO_HREF):
        if url_str.startswith(prefix):
            aid = url_str[len(prefix) :]
            att = store.get(aid)
            if not att:
                raise ValueError("attachment_unavailable")
            data = decode_attachment(att)
            # decode_attachment is deliberately quiet about an unreadable
            # local_path or missing bytes; saving a 0-byte file in place of a
            # photo the user expects would look like silent data loss.
            if not data and _safe_int(att.get("size")) > 0:
                raise ValueError("attachment_unavailable")
            return data, safe_filename(att.get("name") or "file.bin")

    # Legacy links produced by older builds: file:<base64>:<name>:<size>
    if url_str.startswith("file:"):
        parts = url_str[5:].split(":")
        if len(parts) < 2:
            raise ValueError("attach_link_invalid")
        return base64.b64decode(parts[0]), safe_filename(parts[1])

    raise ValueError("attach_link_unsupported")
