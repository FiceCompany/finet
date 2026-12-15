"""Fi.Servers room protocol helpers."""
from __future__ import annotations

import base64
import json
import secrets
import time
import uuid
from typing import Any, Dict, List, Optional

from finet.core.config import SERVER_HISTORY_ATTACHMENT_BUDGET
from finet.core.crypto import aes_decrypt, aes_encrypt, sha256_bytes

ROOM_ENVELOPE = "room-v1"
ROOM_ENCRYPTED_ACTIONS = frozenset(
    {"msg", "file_chunk", "board_op", "voice", "signal", "channel"}
)
_ROOM_KEY_SALT = b"finet.server.room.v1"
_ROOM_AAD_PREFIX = b"finet.server.aad.v1\x00"


def generate_server_id() -> str:
    return uuid.uuid4().hex[:16]


def generate_room_key() -> str:
    return secrets.token_hex(32)


def room_key_bytes(room_key: str) -> bytes:
    """Derive the AES key from the join-code room key."""
    return sha256_bytes(_ROOM_KEY_SALT, str(room_key or ""))


def _room_aad(action: str, server_id: str, sender: str, msg_id: str, ts: float) -> bytes:
    meta = {
        "action": str(action or ""),
        "server_id": str(server_id or ""),
        "sender": str(sender or ""),
        "id": str(msg_id or ""),
        "ts": int(float(ts or 0) * 1000),
    }
    raw = json.dumps(meta, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _ROOM_AAD_PREFIX + raw.encode("utf-8")


def payload_sender(payload: Dict[str, Any], action: str) -> str:
    """The identity a payload claims, used as the AAD sender field."""
    if not isinstance(payload, dict):
        return ""
    sender = payload.get("sender_nid")
    if not sender and action == "board_op":
        sender = (payload.get("op") or {}).get("author_nid")
    if not sender:
        sender = payload.get("sender")
    return str(sender or "")


def seal_room_payload(
    room_key: str,
    action: str,
    payload: Dict[str, Any],
    *,
    server_id: str = "",
    sender: str = "",
    msg_id: str = "",
    ts: float = 0.0,
) -> Optional[Dict[str, Any]]:
    """Encrypt one content payload with the room key.

    The envelope keeps the routing fields (server id, sender, id, ts) in the
    clear so a host can relay without a key of its own, but they are all bound
    into the GCM tag: changing any of them makes decryption fail.
    """
    if not room_key or not isinstance(payload, dict):
        return None
    sid = str(server_id or payload.get("server_id") or "")
    who = str(sender or payload_sender(payload, action))
    mid = str(payload.get("id") or msg_id or "")
    stamp = float(payload.get("ts") or ts or 0.0)
    try:
        plain = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        blob = aes_encrypt(
            room_key_bytes(room_key),
            plain,
            aad=_room_aad(action, sid, who, mid, stamp),
        )
    except Exception:
        return None
    return {
        "enc": ROOM_ENVELOPE,
        "server_id": sid,
        "sender": who,
        "id": mid,
        "ts": stamp,
        "blob": base64.b64encode(blob).decode("ascii"),
    }


def open_room_payload(
    room_key: str,
    action: str,
    envelope: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Decrypt a payload produced by :func:`seal_room_payload`."""
    if not room_key or not isinstance(envelope, dict):
        return None
    if envelope.get("enc") != ROOM_ENVELOPE:
        return None
    sid = str(envelope.get("server_id") or "")
    who = str(envelope.get("sender") or "")
    mid = str(envelope.get("id") or "")
    try:
        stamp = float(envelope.get("ts") or 0.0)
        blob = base64.b64decode(str(envelope.get("blob") or ""))
        plain = aes_decrypt(
            room_key_bytes(room_key),
            blob,
            aad=_room_aad(action, sid, who, mid, stamp),
        )
        payload = json.loads(plain.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    if str(payload.get("server_id") or "") != sid:
        return None
    if payload.get("id") not in (None, "") and str(payload.get("id")) != mid:
        return None
    expected_sender = payload_sender(payload, action)
    if expected_sender and expected_sender != who:
        return None
    if payload.get("ts") not in (None, ""):
        try:
            if abs(float(payload.get("ts") or 0.0) - stamp) > 0.001:
                return None
        except (TypeError, ValueError):
            return None
    return payload


def make_join_code(
    server_id: str,
    host_peer: str,
    room_key: str,
    ipv6: str = "",
    ipv4: str = "",
    port: int = 0,
    host_nid: str = "",
) -> str:
    raw = f"{server_id}|{host_peer}|{room_key}|{ipv6}|{ipv4}|{int(port or 0)}"
    if host_nid:
        # The trailing field is optional: older parsers stop after the port, so
        # a 1.4 code still opens on a 1.3 client.  New clients use it to reach
        # the host through a relay when no direct route exists.
        raw += f"|{host_nid}"
    encoded = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    return "FMS" + encoded


def parse_join_code(code: str) -> tuple[str, str, str, str, str, int]:
    if code.startswith("FMS"):
        code = code[3:]
    pad = "=" * (-len(code) % 4)
    try:
        raw = base64.urlsafe_b64decode(code + pad).decode('utf-8', errors='ignore')
    except Exception:
        raise ValueError("Invalid FMS code - decoding failed")
    parts = raw.split("|")
    if len(parts) < 3:
        raise ValueError("Invalid FMS code - missing required fields")
    server_id = parts[0]
    host_peer = parts[1]
    room_key = parts[2]
    ipv6 = parts[3] if len(parts) > 3 else ""
    ipv4 = parts[4] if len(parts) > 4 else ""
    try:
        port = int(parts[5]) if len(parts) > 5 and parts[5] else 0
    except ValueError:
        port = 0
    return server_id, host_peer, room_key, ipv6, ipv4, port


def parse_join_code_host_nid(code: str) -> str:
    """The optional host nID appended by 1.4 invite codes, or ``""``."""
    if code.startswith("FMS"):
        code = code[3:]
    pad = "=" * (-len(code) % 4)
    try:
        raw = base64.urlsafe_b64decode(code + pad).decode("utf-8", errors="ignore")
    except Exception:
        return ""
    parts = raw.split("|")
    return str(parts[6]) if len(parts) > 6 else ""


def parse_join_code_old(code: str) -> tuple[str, str, str]:
    """Parse old FMS format without IPv6/IPv4 for backward compatibility."""
    if code.startswith("FMS"):
        code = code[3:]
    pad = "=" * (-len(code) % 4)
    try:
        raw = base64.urlsafe_b64decode(code + pad).decode('utf-8', errors='ignore')
    except Exception:
        raise ValueError("Invalid FMS code - decoding failed")
    parts = raw.split("|")
    if len(parts) < 3:
        raise ValueError("Invalid FMS code - missing required fields")
    server_id = parts[0]
    host_peer = parts[1]
    room_key = parts[2]
    return server_id, host_peer, room_key


GENERAL_CHANNEL = "general"
VOICE_CHANNEL = "voice"
ACTIONS_CHANNEL = "actions"
CHANNEL_LIMIT = 24
CHANNEL_NAME_MAX = 40


def default_channels() -> List[Dict[str, Any]]:
    """The two channels every room starts with.

    Their names stay empty on purpose: the UI translates them, while a channel
    the creator named keeps that name in every language.
    """
    return [
        {"id": GENERAL_CHANNEL, "kind": "text", "name": ""},
        {"id": VOICE_CHANNEL, "kind": "voice", "name": ""},
    ]


def default_field_channels() -> List[Dict[str, Any]]:
    """A Field starts with a chat, a voice channel and the locked #Actions log."""
    return default_channels() + [
        {"id": ACTIONS_CHANNEL, "kind": "text", "name": "#Actions"}
    ]


def ensure_field_channels(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Make an older or newly received Field config carry #Actions.

    Fields created before 1.3 did not know the channel, and a caretaker running
    an older build may broadcast a config without it.  Re-adding it here keeps
    the channel present without touching the channels the creator made.
    """
    channels = channels_of(cfg)
    if not any(c["id"] == ACTIONS_CHANNEL for c in channels):
        actions = {"id": ACTIONS_CHANNEL, "kind": "text", "name": "#Actions"}
        if len(channels) >= CHANNEL_LIMIT:
            channels = channels[: CHANNEL_LIMIT - 1] + [actions]
        else:
            channels.append(actions)
    cfg["channels"] = channels[:CHANNEL_LIMIT]
    cfg.setdefault("actions_enabled", True)
    cfg.setdefault("actions_admin_only", False)
    return cfg


def visible_channels(cfg: Dict[str, Any], is_admin: bool = False) -> List[Dict[str, Any]]:
    """Channels this viewer may see, with a switched-off #Actions removed."""
    channels = channels_of(cfg)
    if not cfg.get("actions_enabled", True):
        channels = [c for c in channels if c["id"] != ACTIONS_CHANNEL]
    elif cfg.get("actions_admin_only", False) and not is_admin:
        channels = [c for c in channels if c["id"] != ACTIONS_CHANNEL]
    return channels


def channels_of(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The room's channels, junk and duplicates dropped, defaults guaranteed."""
    raw = cfg.get("channels")
    if not isinstance(raw, list) or not raw:
        raw = default_channels()
    out: List[Dict[str, Any]] = []
    seen: set = set()
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        cid = str(entry.get("id") or "")[:32]
        kind = str(entry.get("kind") or "")
        if not cid or kind not in ("text", "voice") or cid in seen:
            continue
        seen.add(cid)
        out.append({"id": cid, "kind": kind, "name": str(entry.get("name") or "")[:CHANNEL_NAME_MAX]})
    if not any(c["kind"] == "text" for c in out):
        out.insert(0, default_channels()[0])
    if not any(c["kind"] == "voice" for c in out):
        out.append(default_channels()[1])
    return out[:CHANNEL_LIMIT]


def default_text_channel(cfg: Dict[str, Any]) -> str:
    return next((c["id"] for c in channels_of(cfg) if c["kind"] == "text"), GENERAL_CHANNEL)


def make_channel(name: str, kind: str) -> Optional[Dict[str, Any]]:
    """A channel the creator asked for, or None when the request is not usable."""
    label = str(name or "").strip()[:CHANNEL_NAME_MAX]
    if not label or kind not in ("text", "voice"):
        return None
    return {"id": uuid.uuid4().hex[:8], "kind": kind, "name": label}


CHANNEL_OPS = ("add", "rename", "delete", "move", "actions")
CHANNEL_LOCKED = frozenset({GENERAL_CHANNEL, VOICE_CHANNEL, ACTIONS_CHANNEL})


def channel_by_id(cfg: Dict[str, Any], channel_id: str) -> Optional[Dict[str, Any]]:
    """One channel of the room, or None when the id is not in the list."""
    cid = str(channel_id or "")
    if not cid:
        return None
    return next((c for c in channels_of(cfg) if c["id"] == cid), None)


def apply_channel_op(
    cfg: Dict[str, Any],
    op: str,
    name: str = "",
    kind: str = "text",
    chan: str = "",
    index: Optional[int] = None,
    actions_enabled: Optional[bool] = None,
    actions_admin_only: Optional[bool] = None,
) -> tuple:
    """Apply one creator edit to ``cfg["channels"]`` in place.

    Returns ``(changed, notice)`` where ``notice`` is ``{"key", "args"}`` — the
    same shape the room's system messages use — or ``None`` when nothing moved.
    Pure and host-authoritative: the caller has already proved the sender is the
    Field's creator, so this only has to keep the list itself sane.
    """
    channels = channels_of(cfg)
    op = str(op or "add")
    if op == "actions":
        if actions_enabled is None and actions_admin_only is None:
            return False, None
        changed = False
        if actions_enabled is not None:
            wanted = bool(actions_enabled)
            if bool(cfg.get("actions_enabled", True)) != wanted:
                cfg["actions_enabled"] = wanted
                changed = True
        if actions_admin_only is not None:
            wanted = bool(actions_admin_only)
            if bool(cfg.get("actions_admin_only", False)) != wanted:
                cfg["actions_admin_only"] = wanted
                changed = True
        if not changed:
            return False, None
        ensure_field_channels(cfg)
        return True, {
            "key": "notice_actions_updated",
            "args": {
                "state_key": "actions_state_on"
                if cfg.get("actions_enabled", True)
                else "actions_state_off",
                "who_key": "actions_visible_admins"
                if cfg.get("actions_admin_only", False)
                else "actions_visible_all",
            },
        }
    if op == "add":
        made = make_channel(name, kind)
        if made is None or len(channels) >= CHANNEL_LIMIT:
            return False, None
        channels.append(made)
        cfg["channels"] = channels
        return True, {
            "key": "notice_channel_added",
            "args": {
                "name": made["name"],
                "kind_key": "chan_kind_voice" if made["kind"] == "voice" else "chan_kind_text",
            },
        }
    target = channel_by_id(cfg, chan)
    if target is None:
        return False, None
    if op == "rename":
        if target["id"] == ACTIONS_CHANNEL:
            return False, None
        label = str(name or "").strip()[:CHANNEL_NAME_MAX]
        if not label or label == target["name"]:
            return False, None
        previous = target["name"]
        for entry in channels:
            if entry["id"] == target["id"]:
                entry["name"] = label
        cfg["channels"] = channels
        return True, {
            "key": "notice_channel_renamed",
            "args": {"old": _channel_label(previous, target["kind"]), "name": label},
        }
    if op == "delete":
        if target["id"] in CHANNEL_LOCKED:
            return False, None
        cfg["channels"] = [c for c in channels if c["id"] != target["id"]]
        return True, {
            "key": "notice_channel_deleted",
            "args": {"name": target["name"] or _channel_label("", target["kind"])},
        }
    if op == "move":
        same = [c for c in channels if c["kind"] == target["kind"]]
        if len(same) < 2 or index is None:
            return False, None
        try:
            wanted = max(0, min(len(same) - 1, int(index)))
        except (TypeError, ValueError):
            return False, None
        order = [c["id"] for c in same]
        if order.index(target["id"]) == wanted:
            return False, None
        order.remove(target["id"])
        order.insert(wanted, target["id"])
        by_id = {c["id"]: c for c in channels}
        rebuilt = list(channels)
        slots = [i for i, c in enumerate(channels) if c["kind"] == target["kind"]]
        for slot, cid in zip(slots, order):
            rebuilt[slot] = by_id[cid]
        cfg["channels"] = rebuilt
        return True, None
    return False, None


def _channel_label(name: str, kind: str) -> str:
    """A channel's display name for a notice, without the UI's translations.

    A channel the creator named keeps that name; the two built-ins have no name
    of their own (the UI translates them), so a notice about them uses a plain
    word instead of leaking an empty string into the system line.
    """
    if name:
        return name
    return "voice" if kind == "voice" else "general"


def default_server_config(field: bool = False) -> Dict[str, Any]:
    config = {
        "channels": default_field_channels() if field else default_channels(),
        "max_file_bytes": 0,
        "max_msg_len": 500,
        "files_enabled": True,
        "photos_enabled": True,
        "videos_enabled": True,
        "max_video_bytes": 0,
        "max_video_seconds": 0,
        "gifs_enabled": True,
        "chat_mode": "all",
        "boards_enabled": True,
        "boards_admin_only": False,
        "polls_admin_only": False,
        "moderators": {},
        "banlist_nid": [],
        "banlist_snpid": [],
        "banlist_ip": [],
        "voice_enabled": True,
        "screen_share_enabled": True,
        "screen_share_mode": "all",
        "screen_annotate": True,
        "public": False,
        "guests_see_fms": True,
        "actions_enabled": True,
        "actions_admin_only": False,
        "welcome_message": "",
        "antiflood_limit": 0,
        "announce_text": "",
        "announce_interval_min": 0,
        "audit_log": [],
    }
    return config


def append_audit_log(
    config: Dict[str, Any],
    actor: str,
    action: str,
    detail: str = "",
) -> List[Dict[str, Any]]:
    """Append a structured admin audit entry into ``config['audit_log']`` (capped at 200)."""
    log = list(config.get("audit_log") or []) if isinstance(config.get("audit_log"), list) else []
    log.append(
        {
            "ts": time.time(),
            "actor": str(actor or "")[:64],
            "action": str(action or "")[:64],
            "detail": str(detail or "")[:200],
        }
    )
    if len(log) > 200:
        log = log[-200:]
    config["audit_log"] = log
    return log


def make_server_packet(action: str, payload: Optional[Dict] = None) -> Dict[str, Any]:
    return {
        "action": action,
        "protocol": "/finet/server/1.0.0",
        "payload": payload or {},
        "ts": time.time(),
        "id": str(uuid.uuid4()),
    }


def system_message(text: str = "", notice: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """A room system line: either prose (``text``) or a translatable notice.

    ``notice`` is ``{"key": …, "args": …}`` and is what new code sends, because
    the host cannot know the reader's language.  Plain ``text`` stays supported
    for callers with a literal line and for history written before notices.
    """
    payload: Dict[str, Any] = {
        "kind": "system",
        "body": text,
        "sender": "system",
        "id": str(uuid.uuid4()),
        "ts": time.time(),
    }
    if notice:
        payload["notice"] = dict(notice)
    return make_server_packet("msg", payload)


def actions_packet(notice: Dict[str, Any], server_id: str = "") -> Dict[str, Any]:
    """A system line that belongs to a Field's read-only ``#Actions`` log."""
    pkt = system_message(notice=notice)
    payload = pkt["payload"]
    payload["chan"] = ACTIONS_CHANNEL
    if server_id:
        payload["server_id"] = str(server_id)
    return pkt


ACTIONS_NAME_LIMIT = 12


def compact_names(names: Any, limit: int = ACTIONS_NAME_LIMIT) -> str:
    """Join participant names for one audit line, without duplicates.

    A busy room can have more members than a transcript line can comfortably
    hold; the trailing ``+N`` keeps the count honest instead of silently
    dropping the rest.
    """
    seen: List[str] = []
    for value in names or []:
        text = " ".join(str(value or "").split())
        if text and text not in seen:
            seen.append(text)
    if len(seen) > int(limit):
        return ", ".join(seen[: int(limit)]) + f" +{len(seen) - int(limit)}"
    return ", ".join(seen)


def strip_attachment_data(payload: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of a room message whose attachment keeps only its description."""
    out = dict(payload)
    att = dict(out.get("attachment") or {})
    att.pop("data_b64", None)
    att.pop("local_path", None)
    att["unavailable"] = True
    out["attachment"] = att
    return out


def append_history(srv: Dict[str, Any], payload: Dict[str, Any]) -> None:
    """Remember a room message for members who join later.

    The history travels in a single ``join_ok`` packet, so the attachment bytes
    it holds are budgeted, newest first.  Older attachments keep their name and
    size and are marked unavailable, so the conversation still reads correctly
    without the history outgrowing one packet (or the host's memory).
    """
    hist = srv.setdefault("history", [])
    hist.append(payload)
    if len(hist) > 500:
        del hist[:200]
    budget = SERVER_HISTORY_ATTACHMENT_BUDGET
    for i in range(len(hist) - 1, -1, -1):
        entry = hist[i]
        att = entry.get("attachment") if isinstance(entry, dict) else None
        if not isinstance(att, dict):
            continue
        if att.get("local_path"):
            # The host keeps its own path so it can still serve the file to a late joiner.
            att.pop("data_b64", None)
            continue
        data = att.get("data_b64")
        if not data:
            continue
        if len(data) <= budget:
            budget -= len(data)
        else:
            hist[i] = strip_attachment_data(entry)
