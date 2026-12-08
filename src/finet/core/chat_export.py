"""Chat export used by the Servers and Fields admin panels.

Two formats share one payload:

* ``.json`` — plain, readable, meant for inspection and migration;
* ``.fijson`` — the same JSON sealed with a passphrase (scrypt + AES-256-GCM).
  The envelope is self-describing, so a future import can open it without any
  hidden state from the machine that wrote it.

The payload deliberately leaves out room keys, join codes, addresses and local
attachment paths: an export is a transcript, not a copy of the invitation.
"""
from __future__ import annotations

import base64
import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from finet.core.crypto import aes_decrypt, aes_encrypt
from finet.storage.files import safe_filename

EXPORT_FORMAT = "finet.chat-export"
EXPORT_VERSION = 1
FIJSON_FORMAT = "finet.fijson"
FIJSON_VERSION = 1

#: Export KDF cost.  The file is written once and opened rarely, so 2^14 is
#: enough to make a stolen file expensive without making the save button feel
#: broken on a laptop.
FIJSON_N = 1 << 14
FIJSON_R = 8
FIJSON_P = 1
FIJSON_MAX_N = 1 << 18
FIJSON_MAX_R = 16
FIJSON_MAX_P = 4


def _clean_attachment(value: Any) -> Dict[str, Any]:
    """Attachment metadata without inline bytes or the local file path."""
    if not isinstance(value, dict):
        return {}
    out: Dict[str, Any] = {}
    for key in (
        "name", "size", "mime", "description", "is_video", "is_gif",
        "width", "height", "duration", "unavailable",
    ):
        if key in value and value[key] not in (None, ""):
            out[key] = value[key]
    return out


def _format_utc(stamp: float) -> str:
    if not stamp:
        return ""
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stamp))
    except (OSError, OverflowError, ValueError):
        return ""


def _clean_message(item: Dict[str, Any]) -> Dict[str, Any]:
    """One history row reduced to what a reader needs."""
    ts = item.get("ts")
    try:
        stamp = float(ts) if ts is not None else 0.0
    except (TypeError, ValueError):
        stamp = 0.0
    row: Dict[str, Any] = {
        "id": str(item.get("id") or ""),
        "ts": stamp,
        "time": _format_utc(stamp),
        "kind": str(item.get("kind") or "text"),
        "channel": str(item.get("chan") or ""),
        "sender": str(item.get("sender") or ""),
        "sender_nid": str(item.get("sender_nid") or ""),
        "sender_snpid": str(item.get("sender_snpid") or ""),
        "body": str(item.get("body") or ""),
    }
    attachment = _clean_attachment(item.get("attachment"))
    if attachment:
        row["attachment"] = attachment
    notice = item.get("notice")
    if isinstance(notice, dict) and notice:
        row["notice"] = dict(notice)
    return row


def _channels(room: Dict[str, Any]) -> List[Dict[str, str]]:
    config = room.get("config") if isinstance(room.get("config"), dict) else {}
    raw = config.get("channels")
    if not isinstance(raw, list):
        return []
    out: List[Dict[str, str]] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("id") or "")
        if not cid:
            continue
        out.append(
            {
                "id": cid,
                "kind": str(entry.get("kind") or "text"),
                "name": str(entry.get("name") or ""),
            }
        )
    return out


def build_export(
    room: Dict[str, Any],
    history: Iterable[Dict[str, Any]],
    *,
    exported_at: Optional[float] = None,
) -> Dict[str, Any]:
    """The plain JSON document behind both file formats."""
    room = room if isinstance(room, dict) else {}
    field = room.get("field") if isinstance(room.get("field"), dict) else {}
    rows = [
        _clean_message(item)
        for item in (history or [])
        if isinstance(item, dict) and (item.get("body") or item.get("attachment") or item.get("notice"))
    ]
    rows.sort(key=lambda row: (row.get("ts") or 0.0, row.get("id") or ""))
    stamp = float(exported_at if exported_at is not None else time.time())
    return {
        "format": EXPORT_FORMAT,
        "version": EXPORT_VERSION,
        "exported_at": stamp,
        "exported_time": _format_utc(stamp),
        "room": {
            "id": str(room.get("id") or ""),
            "name": str(room.get("name") or ""),
            "kind": "field" if field else "server",
            "channels": _channels(room),
        },
        "message_count": len(rows),
        "messages": rows,
    }


def default_export_name(room: Dict[str, Any], suffix: str = ".json") -> str:
    """A user-friendly file name that is safe on every platform."""
    name = str((room or {}).get("name") or "chats")
    stamp = time.strftime("%Y%m%d-%H%M")
    base = safe_filename(f"{name}-chats-{stamp}")
    if base.lower().endswith((".json", ".fijson")):
        return base
    return base + suffix


def write_json(path: Path | str, payload: Dict[str, Any]) -> Path:
    """Write a readable UTF-8 JSON export."""
    target = Path(path)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(
        password.encode("utf-8")
    )


def _header(n: int, r: int, p: int, salt: bytes) -> Dict[str, Any]:
    return {
        "format": FIJSON_FORMAT,
        "version": FIJSON_VERSION,
        "kdf": "scrypt",
        "n": n,
        "r": r,
        "p": p,
        "salt": base64.b64encode(salt).decode("ascii"),
    }


def _aad(header: Dict[str, Any]) -> bytes:
    return json.dumps(
        header, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def write_fijson(path: Path | str, payload: Dict[str, Any], password: str) -> Path:
    """Seal ``payload`` into the Fi.Net JSON envelope."""
    if not str(password or ""):
        raise ValueError("empty-password")

    salt = os.urandom(16)
    header = _header(FIJSON_N, FIJSON_R, FIJSON_P, salt)
    key = _derive(password, salt, FIJSON_N, FIJSON_R, FIJSON_P)
    plain = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    blob = aes_encrypt(key, plain, _aad(header))
    envelope = dict(header)
    envelope["data"] = base64.b64encode(blob).decode("ascii")
    target = Path(path)
    target.write_text(
        json.dumps(envelope, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return target


def read_fijson(path: Path | str, password: str) -> Dict[str, Any]:
    """Open a ``.fijson`` file; raises ``ValueError`` on any bad input."""
    try:
        envelope = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("bad-envelope") from exc
    if not isinstance(envelope, dict) or envelope.get("format") != FIJSON_FORMAT:
        raise ValueError("bad-envelope")
    try:
        if int(envelope.get("version") or 0) != FIJSON_VERSION:
            raise ValueError("bad-version")
        n = int(envelope.get("n") or 0)
        r = int(envelope.get("r") or 0)
        p = int(envelope.get("p") or 0)
        if (
            n < 1 << 10
            or n > FIJSON_MAX_N
            or (n & (n - 1)) != 0
            or r < 1
            or r > FIJSON_MAX_R
            or p < 1
            or p > FIJSON_MAX_P
            or 128 * n * r > 256 * 1024 * 1024
        ):
            raise ValueError("bad-kdf")
        salt = base64.b64decode(str(envelope.get("salt") or ""), validate=True)
        blob = base64.b64decode(str(envelope.get("data") or ""), validate=True)
    except (TypeError, ValueError) as exc:
        if str(exc) in ("bad-version", "bad-kdf"):
            raise
        raise ValueError("bad-envelope") from exc
    header = _header(n, r, p, salt)
    key = _derive(str(password or ""), salt, n, r, p)
    try:
        plain = aes_decrypt(key, blob, _aad(header))
    except Exception as exc:
        raise ValueError("bad-password") from exc
    try:
        payload = json.loads(plain.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError("bad-payload") from exc
    if not isinstance(payload, dict) or payload.get("format") != EXPORT_FORMAT:
        raise ValueError("bad-payload")
    return payload


def read_export(path: Path | str, password: str = "") -> Dict[str, Any]:
    """Open either format of an export: plain ``.json`` or sealed ``.fijson``.

    The suffix picks the reader, so a viewer can offer both files without the
    caller having to know which one the user picked.  A plain file is validated
    against the same format marker a sealed one carries after decryption.
    """
    target = Path(path)
    if target.suffix.lower() == ".fijson":
        return read_fijson(target, password)
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError("bad-envelope") from exc
    if not isinstance(payload, dict) or payload.get("format") != EXPORT_FORMAT:
        raise ValueError("bad-payload")
    return payload


def format_message(
    item: Dict[str, Any], translate: Optional[Callable[..., str]] = None
) -> str:
    """One exported message as a plain-text line, for the viewer and the CLI.

    ``translate`` is the UI's ``T``: notices are stored as keys so a file
    exported on one language still opens in the other.
    """
    item = item if isinstance(item, dict) else {}
    stamp = str(item.get("time") or "")
    if not stamp:
        try:
            value = float(item.get("ts") or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if value:
            stamp = _format_utc(value)
    channel = str(item.get("channel") or "")
    sender = str(item.get("sender") or "?")
    body = str(item.get("body") or "")
    notice = item.get("notice")
    if isinstance(notice, dict) and notice:
        key = str(notice.get("key") or "")
        args: Dict[str, Any] = {}
        raw_args = notice.get("args")
        for name, value in (raw_args if isinstance(raw_args, dict) else {}).items():
            name = str(name)
            if name.endswith("_key") and translate is not None:
                args[name[:-4]] = translate(str(value))
            else:
                args[name] = value
        if key and translate is not None:
            try:
                body = translate(key, **args)
            except Exception:
                body = key
        elif key:
            body = key
    attachment = item.get("attachment")
    if isinstance(attachment, dict) and attachment:
        name = str(attachment.get("name") or "file")
        try:
            size = int(attachment.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        suffix = f"[{name}, {size} B]"
        body = f"{body} {suffix}".strip()
    prefix = f"[{stamp}] " if stamp else ""
    if channel:
        prefix += f"#{channel} "
    return f"{prefix}{sender}: {body}".rstrip()


def transcript_text(
    payload: Dict[str, Any], translate: Optional[Callable[..., str]] = None
) -> str:
    """A readable transcript of an opened export (header plus one line each)."""
    payload = payload if isinstance(payload, dict) else {}
    room = payload.get("room") if isinstance(payload.get("room"), dict) else {}
    messages = payload.get("messages")
    rows = messages if isinstance(messages, list) else []
    kind = "field" if str(room.get("kind") or "") == "field" else "server"
    if translate is not None:
        kind_text = translate(f"fijson_kind_{kind}")
        empty = translate("fijson_no_messages")
    else:
        kind_text = "Field" if kind == "field" else "Server"
        empty = "No messages."
    try:
        count = int(payload.get("message_count") or len(rows))
    except (TypeError, ValueError):
        count = len(rows)
    header = (
        f"{room.get('name') or '?'} ({kind_text}) · "
        f"{payload.get('exported_time') or ''} · "
        f"{count}"
    )
    lines = [format_message(item, translate) for item in rows if isinstance(item, dict)]
    return "\n".join([header, ""] + (lines or [empty]))
