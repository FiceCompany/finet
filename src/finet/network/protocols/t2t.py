"""Fi.t2t protocol packet builders."""
from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List, Optional


def make_msg(
    text: str,
    sender_profile: Dict[str, Any],
    attachments: Optional[List[Dict]] = None,
    msg_id: str = "",
    reply_to: Optional[Dict[str, Any]] = None,
    silent: bool = False,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "id": msg_id or str(uuid.uuid4()),
        "text": text,
        "ts": time.time(),
        "attachments": attachments or [],
        "sender": sender_profile,
    }
    if silent:
        payload["silent"] = True
    if isinstance(reply_to, dict) and reply_to.get("id"):
        payload["reply_to"] = reply_to
    return {
        "action": "msg",
        "protocol": "/finet/t2t/1.0.0",
        "payload": payload,
    }


def make_file_chunk(
    file_id: str,
    name: str,
    offset: int,
    data_b64: str,
    total: int,
    is_photo: bool,
    sender_profile: Dict[str, Any],
    is_video: bool = False,
    is_audio: bool = False,
    audio_title: str = "",
    duration: float = 0.0,
    is_voice: bool = False,
    file_sha256: str = "",
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "file_id": file_id,
        "name": name,
        "offset": offset,
        "data_b64": data_b64,
        "total": total,
        "is_photo": is_photo,
        "sender": sender_profile,
        "ts": time.time(),
    }
    if is_video:
        payload["is_video"] = True
    if is_audio:
        payload["is_audio"] = True
    if audio_title:
        payload["audio_title"] = str(audio_title)[:120]
    if duration and duration > 0:
        payload["duration"] = float(duration)
    if is_voice:
        payload["is_voice"] = True
    if file_sha256:
        payload["file_sha256"] = str(file_sha256)[:128]
    return {
        "action": "file_chunk",
        "protocol": "/finet/t2t/1.0.0",
        "payload": payload,
    }


def make_file_resume_req(
    file_id: str,
    offset: int,
    sender_profile: Dict[str, Any],
    transport: str = "enet",
) -> Dict[str, Any]:
    return {
        "action": "file_resume_req",
        "protocol": "/finet/t2t/1.0.0",
        "payload": {
            "file_id": str(file_id or ""),
            "offset": max(0, int(offset or 0)),
            "sender": sender_profile,
            "transport": transport,
            "ts": time.time(),
        },
    }


def make_receipt(
    msg_id: str,
    state: str,
    sender_profile: Dict[str, Any],
    transport: str = "enet",
) -> Dict[str, Any]:
    """Delivery/read acknowledgement for one message.

    Carried inside the same E2EE envelope as the message it answers, so a
    relay cannot fabricate a "read" for words the recipient never saw.
    """
    return {
        "action": "receipt",
        "protocol": "/finet/t2t/1.0.0",
        "payload": {
            "id": str(msg_id or ""),
            "state": "read" if state == "read" else "delivered",
            "sender": sender_profile,
            "transport": transport,
            "ts": time.time(),
        },
    }


def make_presence(sender_profile: Dict[str, Any], status: str = "online", reply: bool = False) -> Dict[str, Any]:
    """A key-exchange hello.  ``reply`` marks an answer, which is never answered."""
    return {
        "action": "presence",
        "protocol": "/finet/t2t/1.0.0",
        "payload": {
            "status": status,
            "sender": sender_profile,
            "reply": bool(reply),
            "ts": time.time(),
        },
    }


def make_call_signal(
    kind: str,
    sdp: str = "",
    candidate: str = "",
    call_id: str = "",
    sender_profile: Optional[Dict[str, Any]] = None,
    transport: str = "enet",
    muted: Optional[bool] = None,
    deafened: Optional[bool] = None,
    recording: Optional[bool] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "call_id": call_id or str(uuid.uuid4()),
        "sdp": sdp,
        "candidate": candidate,
        "sender": sender_profile or {},
        "transport": transport,
        "ts": time.time(),
    }
    # Only call_state carries the flags; leaving them absent on offer/answer keeps the wire format for older peers...
    if muted is not None:
        payload["muted"] = bool(muted)
    if deafened is not None:
        payload["deafened"] = bool(deafened)
    if recording is not None:
        payload["recording"] = bool(recording)
    return {
        "action": kind,
        "protocol": "/finet/t2t/1.0.0",
        "payload": payload,
    }


def make_reaction(
    msg_id: str,
    emoji: str,
    sender_profile: Dict[str, Any],
    transport: str = "enet",
) -> Dict[str, Any]:
    """A like/heart/dislike attached to one stored message.

    The whole packet is sealed by the service, so a relay cannot invent a
    reaction or move one onto a different message.
    """
    return {
        "action": "reaction",
        "protocol": "/finet/t2t/1.0.0",
        "payload": {
            "msg_id": str(msg_id or "")[:80],
            "emoji": str(emoji or "")[:16],
            "sender": sender_profile,
            "transport": transport,
            "ts": time.time(),
        },
    }


def make_pin_msg(
    msg_id: str,
    text: str,
    sender_name: str,
    pinned: bool,
    sender_profile: Dict[str, Any],
    transport: str = "enet",
) -> Dict[str, Any]:
    return {
        "action": "pin_msg",
        "protocol": "/finet/t2t/1.0.0",
        "payload": {
            "msg_id": str(msg_id or ""),
            "text": str(text or "")[:300],
            "sender_name": str(sender_name or ""),
            "pinned": bool(pinned),
            "sender": sender_profile,
            "transport": transport,
            "ts": time.time(),
        },
    }


def make_typing(
    sender_profile: Dict[str, Any],
    active: bool = True,
    transport: str = "enet",
) -> Dict[str, Any]:
    """Ephemeral typing indicator sent inside the T2T E2EE envelope."""
    return {
        "action": "typing",
        "protocol": "/finet/t2t/1.0.0",
        "payload": {
            "active": bool(active),
            "sender": sender_profile,
            "transport": transport,
            "ts": time.time(),
        },
    }


def make_delete_msg(
    msg_id: str,
    sender_profile: Dict[str, Any],
    transport: str = "enet",
) -> Dict[str, Any]:
    """Request deletion of one previously sent text message in both peers' chats."""
    return {
        "action": "delete_msg",
        "protocol": "/finet/t2t/1.0.0",
        "payload": {
            "msg_id": str(msg_id or "")[:80],
            "sender": sender_profile,
            "transport": transport,
            "ts": time.time(),
        },
    }


def make_file_cancel(
    file_id: str,
    sender_profile: Dict[str, Any],
    transport: str = "enet",
) -> Dict[str, Any]:
    """Notify the recipient that an in-flight file upload was aborted."""
    return {
        "action": "file_cancel",
        "protocol": "/finet/t2t/1.0.0",
        "payload": {
            "file_id": str(file_id or "")[:80],
            "sender": sender_profile,
            "transport": transport,
            "ts": time.time(),
        },
    }


def make_blocked_notice(
    sender_profile: Dict[str, Any],
    transport: str = "enet",
) -> Dict[str, Any]:
    """Tell a blocked peer that access to this user's direct messages is restricted."""
    return {
        "action": "blocked_notice",
        "protocol": "/finet/t2t/1.0.0",
        "payload": {
            "sender": sender_profile,
            "transport": transport,
            "ts": time.time(),
        },
    }


def make_edit_msg(
    msg_id: str,
    text: str,
    sender_profile: Dict[str, Any],
    transport: str = "enet",
) -> Dict[str, Any]:
    """Edit the text of a previously sent T2T message inside the E2EE envelope."""
    return {
        "action": "edit_msg",
        "protocol": "/finet/t2t/1.0.0",
        "payload": {
            "msg_id": str(msg_id or "")[:80],
            "text": str(text or ""),
            "sender": sender_profile,
            "transport": transport,
            "ts": time.time(),
        },
    }
