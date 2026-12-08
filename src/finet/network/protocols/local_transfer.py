"""Local network direct transfer protocol (`/finet/local/1.0.0`).

Transfers up to 2.5 GiB directly between discovered Fi.Net instances on the
same LAN, with receiver Accept/Decline confirmation before payload bytes move.
"""
from __future__ import annotations

import os
import re
from typing import Any, Dict

from finet.core.config import LOCAL_CHUNK_BYTES, LOCAL_MAX_BYTES, PROTOCOL_LOCAL

KINDS = frozenset({"file", "photo", "video", "text"})
LOCAL_MAX_TEXT_BYTES = 256 * 1024
LOCAL_MAX_NAME_CHARS = 180

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def valid_transfer_id(value: Any) -> bool:
    return bool(_ID_RE.match(str(value or "")))


def safe_local_name(name: Any, fallback: str = "file.bin") -> str:
    base = os.path.basename(str(name or "").replace("\\", "/")).strip()
    base = "".join(ch for ch in base if ord(ch) >= 32 and ch not in '<>:"/\\|?*')
    base = base.strip(". ")
    if not base or base in (".", ".."):
        return fallback
    return base[:LOCAL_MAX_NAME_CHARS]


def make_packet(action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "protocol": PROTOCOL_LOCAL,
        "action": str(action),
        "payload": dict(payload or {}),
    }


def make_offer(
    transfer_id: str,
    kind: str,
    name: str,
    size: int,
    *,
    text: str = "",
    sha256: str = "",
    sender_name: str = "",
    sender_nid: str = "",
    device_name: str = "",
) -> Dict[str, Any]:
    return make_packet(
        "offer",
        {
            "transfer_id": str(transfer_id),
            "kind": str(kind if kind in KINDS else "file"),
            "name": safe_local_name(name, "text.txt" if kind == "text" else "file.bin"),
            "size": max(0, int(size)),
            "chunk_size": LOCAL_CHUNK_BYTES,
            "max_bytes": LOCAL_MAX_BYTES,
            "text": str(text or "")[:LOCAL_MAX_TEXT_BYTES],
            "sha256": str(sha256 or ""),
            "sender_name": str(sender_name or "")[:64],
            "sender_nid": str(sender_nid or "")[:128],
            "device_name": str(device_name or "")[:64],
        },
    )


def make_accept(transfer_id: str) -> Dict[str, Any]:
    return make_packet("accept", {"transfer_id": str(transfer_id)})


def make_decline(transfer_id: str, reason: str = "") -> Dict[str, Any]:
    return make_packet("decline", {"transfer_id": str(transfer_id), "reason": str(reason or "")})


def make_chunk(transfer_id: str, index: int, offset: int, data_b64: str) -> Dict[str, Any]:
    return make_packet(
        "chunk",
        {
            "transfer_id": str(transfer_id),
            "index": int(index),
            "offset": int(offset),
            "data_b64": data_b64,
        },
    )


def make_eof(transfer_id: str, sha256: str = "") -> Dict[str, Any]:
    return make_packet("eof", {"transfer_id": str(transfer_id), "sha256": str(sha256 or "")})


def make_done(transfer_id: str) -> Dict[str, Any]:
    return make_packet("done", {"transfer_id": str(transfer_id)})


def make_cancel(transfer_id: str, reason: str = "") -> Dict[str, Any]:
    return make_packet("cancel", {"transfer_id": str(transfer_id), "reason": str(reason or "")})


def make_error(transfer_id: str, message: str) -> Dict[str, Any]:
    return make_packet("error", {"transfer_id": str(transfer_id), "message": str(message or "")})
