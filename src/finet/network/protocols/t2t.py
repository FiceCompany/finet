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
    # Only a real quote is carried: an absent or empty one would make every
    # receiver show an empty line, and older builds would see a field they
    # cannot fill.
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
    return {
        "action": "file_chunk",
        "protocol": "/finet/t2t/1.0.0",
        "payload": payload,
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
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "call_id": call_id or str(uuid.uuid4()),
        "sdp": sdp,
        "candidate": candidate,
        "sender": sender_profile or {},
        "transport": transport,
        "ts": time.time(),
    }
    # Only call_state carries the flags; leaving them absent on offer/answer
    # keeps the wire format for older peers unchanged.
    if muted is not None:
        payload["muted"] = bool(muted)
    if deafened is not None:
        payload["deafened"] = bool(deafened)
    return {
        "action": kind,  # call_offer | call_answer | call_ice | call_hangup | call_state
        "protocol": "/finet/t2t/1.0.0",
        "payload": payload,
    }
