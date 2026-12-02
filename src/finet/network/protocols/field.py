"""Fields: public, ownerless rooms that live as long as somebody is in them.

A Field is not owned by anybody.  The record in the DHT is *signed by its
creator*, which proves the room's name, avatar and content key cannot be
swapped by a stranger — it does not give the creator any control over the
room.  The room itself runs on the machine of a temporary caretaker: the
online member with the lowest nID.  When that member disappears the next one
takes over, and because every member keeps the transcript, nothing is lost.

Two access modes exist, both public in the list:

* an **open** field publishes its content key in the signed record, so anyone
  who finds it can read the room;
* a **password** field publishes only a salt.  The content key is derived with
  PBKDF2 from the password, so the listing is visible to everyone but the
  conversation stays sealed for people who do not know the password.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from typing import Any, Dict, Iterable, List, Optional

from finet.core.transport_crypto import sign_bytes, verify_bytes

#: DHT key layout.  Every record under this prefix is gossiped; the head record
#: is ``/finet/field/<id>`` and a member's heartbeat is ``/finet/field/<id>/m/<nid>``.
FIELD_PREFIX = "/finet/field/"
#: A member that has not refreshed its heartbeat inside this window is offline.
FIELD_ONLINE_TTL = 90.0
#: A member (or a field with no online member) is forgotten after this.  The
#: head record survives much longer than a heartbeat because a field is meant
#: to be findable again after everybody has left for the night.
FIELD_TTL = 7 * 24 * 3600.0
#: PBKDF2 work factor for a password field.  High enough to make guessing a
#: real cost, low enough that joining does not visibly hang.
FIELD_KEY_ITERATIONS = 120_000
#: A square avatar is a small picture.  Anything bigger is not a field avatar
#: but an attachment, and the record has to fit the 32 KB gossip budget.
MAX_AVATAR_CHARS = 24_000
_FIELD_SIGN_PREFIX = b"finet.field.v1|"
_FIELD_ID_PREFIX = b"finet.field.id.v1|"
_CLAIM_SIGN_PREFIX = b"finet.field.caretaker.v1|"
_FIELD_KEY_SALT = b"finet.field.key.v1|"


def generate_field_id(creator_nid: str) -> tuple[str, str]:
    """A field id only its creator can produce.

    A random id would let anybody republish a known field under their own
    signature and rename it.  Binding the id to the creator's nID and a signed
    nonce means a record with that id cannot be forged by anybody else.
    """
    nonce = secrets.token_hex(16)
    material = _FIELD_ID_PREFIX + str(creator_nid or "").encode("utf-8") + b"|" + nonce.encode("ascii")
    return hashlib.sha256(material).hexdigest()[:16], nonce


def field_id_matches_creator(record: Dict[str, Any]) -> bool:
    creator = (record or {}).get("creator")
    if not isinstance(creator, dict):
        return False
    nid = str(creator.get("nid") or "")
    nonce = str((record or {}).get("nonce") or "")
    field_id = str((record or {}).get("field_id") or "")
    if not nid or not nonce or not field_id:
        return False
    material = _FIELD_ID_PREFIX + nid.encode("utf-8") + b"|" + nonce.encode("ascii")
    return hashlib.sha256(material).hexdigest()[:16] == field_id


def field_key(field_id: str) -> str:
    return f"{FIELD_PREFIX}{field_id}"


def field_member_key(field_id: str, nid: str) -> str:
    return f"{FIELD_PREFIX}{field_id}/m/{nid}"


def field_id_from_key(key: str) -> str:
    """The field a DHT key belongs to, or "" when it is not a field key."""
    if not str(key or "").startswith(FIELD_PREFIX):
        return ""
    rest = str(key)[len(FIELD_PREFIX):]
    return rest.split("/", 1)[0]


def is_head_key(key: str) -> bool:
    return bool(field_id_from_key(key)) and "/m/" not in str(key)


def generate_field_salt() -> str:
    return base64.b64encode(secrets.token_bytes(16)).decode("ascii")


def field_key_check(room_key: str) -> str:
    """A short fingerprint of a room key, published so a joiner can tell a
    mistyped password from a bad connection without revealing the key."""
    if not room_key:
        return ""
    material = b"finet.field.keycheck.v1|" + str(room_key).encode("utf-8")
    return hashlib.sha256(material).hexdigest()[:16]


def derive_field_key(password: str, salt_b64: str, field_id: str) -> str:
    """The content key of a password field: hex, like a generated room key.

    Deriving instead of publishing means the record can be signed once and the
    key never has to travel; a member with the password computes the same key
    on every device.  The field id is bound in, so the same password in two
    different fields yields two different keys.
    """
    if not password or not salt_b64 or not field_id:
        return ""
    try:
        salt = base64.b64decode(str(salt_b64))
    except Exception:
        return ""
    material = hashlib.pbkdf2_hmac(
        "sha256",
        str(password).encode("utf-8"),
        _FIELD_KEY_SALT + salt + b"|" + str(field_id).encode("utf-8"),
        FIELD_KEY_ITERATIONS,
        dklen=32,
    )
    return material.hex()


def valid_avatar(data: Any) -> str:
    """Normalise an avatar to a bounded base64 string, or ""."""
    if not isinstance(data, str):
        return ""
    value = data.strip()
    if not value or len(value) > MAX_AVATAR_CHARS:
        return ""
    try:
        raw = base64.b64decode(value, validate=True)
    except Exception:
        return ""
    if not raw:
        return ""
    return value


# ── the signed record ───────────────────────────────────────────────────────
#: Fields that define the field itself.  They are covered by the creator's
#: signature, so neither a relay nor a later caretaker can rename the room or
#: swap its content key.
CORE_FIELDS = (
    "field_id",
    "name",
    "avatar",
    "creator",
    "protected",
    "salt",
    "room_key",
    "key_check",
    "created_ts",
    "nonce",
)


def field_core(record: Dict[str, Any]) -> Dict[str, Any]:
    return {key: (record or {}).get(key) for key in CORE_FIELDS}


def field_canonical(record: Dict[str, Any]) -> bytes:
    raw = json.dumps(field_core(record), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _FIELD_SIGN_PREFIX + raw.encode("utf-8")


def sign_field(private_key, record: Dict[str, Any]) -> Dict[str, Any]:
    signed = dict(record)
    signature = sign_bytes(private_key, field_canonical(signed))
    if not signature:
        return {}
    signed["sig"] = signature
    signed["sign_pub"] = str((signed.get("creator") or {}).get("sign_pub") or "")
    return signed


def verify_field(record: Dict[str, Any]) -> bool:
    """A field record is only usable when its creator signed the core."""
    if not isinstance(record, dict):
        return False
    creator = record.get("creator")
    if not isinstance(creator, dict):
        return False
    sign_pub = str(creator.get("sign_pub") or "")
    signature = str(record.get("sig") or "")
    if not str(record.get("field_id") or "") or not sign_pub or not signature:
        return False
    if not field_id_matches_creator(record):
        return False
    return verify_bytes(field_canonical(record), signature, sign_pub)


# ── caretaker claim ─────────────────────────────────────────────────────────
CLAIM_FIELDS = ("field_id", "nid", "peer_id", "host", "port", "ts")


def claim_canonical(claim: Dict[str, Any]) -> bytes:
    fields = {key: (claim or {}).get(key) for key in CLAIM_FIELDS}
    raw = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return _CLAIM_SIGN_PREFIX + raw.encode("utf-8")


def sign_claim(private_key, sign_pub: str, claim: Dict[str, Any]) -> Dict[str, Any]:
    signed = {key: (claim or {}).get(key) for key in CLAIM_FIELDS}
    signed["sign_pub"] = str(sign_pub or "")
    signature = sign_bytes(private_key, claim_canonical(signed))
    if not signature:
        return {}
    signed["sig"] = signature
    return signed


def verify_claim(claim: Dict[str, Any]) -> bool:
    if not isinstance(claim, dict):
        return False
    sign_pub = str(claim.get("sign_pub") or "")
    signature = str(claim.get("sig") or "")
    if not sign_pub or not signature:
        return False
    if not str(claim.get("field_id") or "") or not str(claim.get("nid") or ""):
        return False
    return verify_bytes(claim_canonical(claim), signature, sign_pub)


# ── membership and election ─────────────────────────────────────────────────
MEMBER_FIELDS = ("field_id", "nid", "name", "peer_id", "host", "port", "ts")


def member_canonical(record: Dict[str, Any]) -> bytes:
    raw = json.dumps(
        {key: (record or {}).get(key) for key in MEMBER_FIELDS},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return _CLAIM_SIGN_PREFIX + raw.encode("utf-8")


def make_member_record(
    private_key,
    sign_pub: str,
    field_id: str,
    nid: str,
    name: str,
    peer_id: str,
    host: str,
    port: int,
    ts: Optional[float] = None,
) -> Dict[str, Any]:
    record = {
        "field_id": str(field_id),
        "nid": str(nid),
        "name": str(name or ""),
        "peer_id": str(peer_id or ""),
        "host": str(host or ""),
        "port": int(port or 0),
        "ts": float(ts if ts is not None else time.time()),
        "sign_pub": str(sign_pub or ""),
    }
    signature = sign_bytes(private_key, member_canonical(record))
    if not signature:
        return {}
    record["sig"] = signature
    return record


def verify_member_record(record: Dict[str, Any]) -> bool:
    if not isinstance(record, dict):
        return False
    sign_pub = str(record.get("sign_pub") or "")
    signature = str(record.get("sig") or "")
    if not sign_pub or not signature:
        return False
    if not str(record.get("field_id") or "") or not str(record.get("nid") or ""):
        return False
    return verify_bytes(member_canonical(record), signature, sign_pub)


def elect(member_nids: Iterable[str], creator_nid: str = "") -> str:
    """Who hosts the room: the creator while they are here, else a caretaker.

    The creator owns the Field, so their machine is the room whenever it is
    online.  While they are away the online member with the lowest nID looks
    after it as *caretaker*.  Both rules are deterministic, so every client
    picks the same host from the same roster without a vote or a claim anybody
    could race for.
    """
    ids = sorted(str(n) for n in member_nids if n)
    if creator_nid and str(creator_nid) in ids:
        return str(creator_nid)
    return ids[0] if ids else ""


def listing(record: Dict[str, Any], online: int = 0, total: int = 0) -> Dict[str, Any]:
    """A record safe to show in the public list.

    Nothing secret is here: a password field never publishes its derived key,
    and an open field's key is public by design.
    """
    return {
        "field_id": str(record.get("field_id") or ""),
        "name": str(record.get("name") or ""),
        "avatar": str(record.get("avatar") or ""),
        "creator": {
            "nid": str((record.get("creator") or {}).get("nid") or ""),
            "name": str((record.get("creator") or {}).get("name") or ""),
            "sign_pub": str((record.get("creator") or {}).get("sign_pub") or ""),
        },
        "protected": bool(record.get("protected")),
        "salt": str(record.get("salt") or "") if record.get("protected") else "",
        "room_key": "" if record.get("protected") else str(record.get("room_key") or ""),
        "key_check": str(record.get("key_check") or ""),
        "created_ts": float(record.get("created_ts") or 0.0),
        "nonce": str(record.get("nonce") or ""),
        # The signature travels with the listing so a joiner can check the
        # record itself instead of trusting whoever relayed it.
        "sig": str(record.get("sig") or ""),
        "network": list(record.get("network") or []),
        "online": int(online),
        "total": int(total),
        "ts": float(record.get("ts") or 0.0),
    }
