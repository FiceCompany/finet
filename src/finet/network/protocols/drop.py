"""Fi.Drop: a one-time, encrypted handover between two machines.

A Drop is the opposite of a chat contact: nothing is added to anybody's
address book, and the invitation stops working as soon as it has been spent.
The sender publishes a short code that carries the drop id, the *content key*,
the sender's TCP listen addresses and an expiry.  The receiver dials one of
those addresses, proves possession of the key by sealing its request with it,
and downloads a stream of AEAD-sealed chunks (XChaCha20-Poly1305, with the
older AES-GCM chunks still readable).

The code is what a person copies, retypes or scans.  There is deliberately no
URL in front of it: no operating system has a ``finet:`` handler, so a link
would only open an error page on both a phone and a desktop.  The old
``finet://drop/`` prefix is still *accepted* when pasted, for compatibility
with codes saved by earlier versions.

The ciphertext, not the code, is what protects the payload: the key is inside
the code, so whoever holds the code may read the file, and a relay or a
stranger on the path learns only sizes.  Chunk headers stay readable so a
resume can ask for an offset, but each chunk is bound to its drop id and index
through the GCM associated data, which makes reordering, splicing two drops
together, or replaying an old chunk fail authentication.

The code is deflate-compressed JSON in urlsafe base64 because it has to be
small enough to render as a QR square and short enough to retype.
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import secrets
import time
import uuid
import zlib
from typing import Any, Dict, List, Optional

from finet.core import cryptosuite
from finet.core.crypto import aes_decrypt

#: The protocol name carried by every Drop packet.
PROTOCOL_DROP = "/finet/drop/1.0.0"
#: The envelope marker inside a Drop payload.
DROP_ENVELOPE = "drop-v1"
#: Plaintext bytes per chunk.  Large enough that per-packet overhead disappears,
#: small enough that one packet never balloons a slow uplink's write buffer.
CHUNK_BYTES = 256 * 1024
#: Legacy link prefix, accepted on input but never shown: there is no
#: registered ``finet:`` handler, so a link is only an error page.
CODE_PREFIX = "finet://drop/"
#: An invitation is short-lived on purpose: it is a door, not an address.
DROP_TTL = 10 * 60.0
#: A code is a whole drop description, never a document.
MAX_CODE_CHARS = 4096
#: Endpoints in one code.  Public, LAN, IPv6 and loopback usually fit; more
#: would only make the QR denser.  Eight was too few: a machine with several
#: virtual adapters (Hyper-V, WSL, Docker, a VPN) fills the list with LAN
#: addresses alone, and the forwarded public one — the only entry a receiver on
#: another network can dial — was the next one cut.  That is exactly "the drop
#: works on the same Wi-Fi and never across the internet".
MAX_HOSTS = 12
#: The share's one-time web token and the pinned certificate fingerprint ride
#: in the code so a receiver can verify the channel it downloads over.
MAX_TOKEN_CHARS = 64
#: A drop id and the web token end up in file names and URL paths, so the
#: parser accepts only an unambiguous, filesystem-safe alphabet.  The id is
#: minted as 16 hex characters; the wider set keeps codes from older builds
#: readable without ever allowing a separator, a drive letter or "..".
_DROP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: A drop key is 32 random bytes in hex.  Tests and very old codes may use a
#: urlsafe token instead, so validate the alphabet rather than the encoding.
_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
#: A code is small by construction; refuse a deflate bomb before JSON parsing.
_MAX_CODE_BYTES = 64 * 1024


def valid_drop_id(value: str) -> bool:
    """True when value is safe to embed in a file name or a packet."""
    return bool(_DROP_ID_RE.match(str(value or "")))

#: Long enough for a Fi.Net nID, short enough not to bloat a QR code.
MAX_NID_CHARS = 64
#: Text travels sealed inside the metadata packet, so it has to stay a note.
MAX_TEXT_BYTES = 64 * 1024
#: Long names wreck both the QR density and the file-system path limit.
MAX_NAME_CHARS = 120
#: Sanity bound on the advertised size (1 TB); the receiver refuses more.
MAX_DROP_BYTES = 1024 * 1024 * 1024 * 1024
DROP_VERSION = 1
KINDS = frozenset({"f", "d", "x"})  # file / folder archive / text

_DROP_KEY_SALT = b"finet.drop.key.v1|"
_CHUNK_AAD = b"finet.drop.chunk.v1\x00"
_CONTROL_AAD = b"finet.drop.control.v1\x00"


def generate_drop_id() -> str:
    return secrets.token_hex(8)


def generate_drop_key() -> str:
    return secrets.token_hex(32)


def key_bytes(key: str) -> bytes:
    """The AES key of a drop.  Hex is the wire form; bytes are the cipher form."""
    return hashlib.sha256(_DROP_KEY_SALT + str(key or "").encode("utf-8")).digest()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _chunk_aad(drop_id: str, index: int) -> bytes:
    return _CHUNK_AAD + f"{drop_id}|{int(index)}".encode("utf-8")


def _control_aad(drop_id: str, purpose: str) -> bytes:
    return _CONTROL_AAD + f"{drop_id}|{purpose}".encode("utf-8")


def seal_chunk(key: str, drop_id: str, index: int, data: bytes) -> str:
    """Encrypt one chunk; index binding stops reordering and splicing.

    Chunks ride the Fi.Net suite (XChaCha20-Poly1305 from
    ``finet.core.cryptosuite``) — this is user content, so it gets the same
    AEAD as everything else that moves.
    """
    blob = cryptosuite.seal_random(key_bytes(key), data, aad=_chunk_aad(drop_id, index))
    return base64.b64encode(blob or b"").decode("ascii")


def _open_aead(key: str, body: str, aad: bytes) -> Optional[bytes]:
    """Open a sealed body, new suite first, the older AES-GCM still accepted.

    The two are told apart by trying them in order: an old-format body that
    happens to begin with a suite-looking nonce still fails authentication
    under the suite and falls through to the legacy path.  Both formats are
    bound to the same AAD, so there is no seam to splice through.
    """
    if not key or not isinstance(body, str):
        return None
    try:
        raw = base64.b64decode(body)
    except Exception:
        return None
    plain = cryptosuite.open_wire(key_bytes(key), raw, aad=aad)
    if plain is not None:
        return plain
    try:
        return aes_decrypt(key_bytes(key), raw, aad=aad)
    except Exception:
        return None


def open_chunk(key: str, drop_id: str, index: int, body: str) -> Optional[bytes]:
    if not key or not drop_id:
        return None
    return _open_aead(key, body, _chunk_aad(drop_id, index))


def seal_control(key: str, drop_id: str, purpose: str, payload: Dict[str, Any]) -> str:
    raw = json.dumps(payload or {}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    blob = cryptosuite.seal_random(key_bytes(key), raw, aad=_control_aad(drop_id, purpose))
    return base64.b64encode(blob or b"").decode("ascii")


def open_control(key: str, drop_id: str, purpose: str, body: str) -> Optional[Dict[str, Any]]:
    if not key or not drop_id:
        return None
    raw = _open_aead(key, body, _control_aad(drop_id, purpose))
    if raw is None:
        return None
    try:
        value = json.loads(raw.decode("utf-8"))
        return value if isinstance(value, dict) else None
    except Exception:
        return None


# ── the link ────────────────────────────────────────────────────────────────

def _clean_host(host: str) -> str:
    text = str(host or "").strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return text[:64]


def normalise_hosts(hosts: List[Any]) -> List[List[Any]]:
    """A bounded list of ``[host, port]`` pairs, order preserved."""
    out: List[List[Any]] = []
    seen = set()
    for item in list(hosts or [])[:MAX_HOSTS * 2]:
        try:
            if isinstance(item, dict):
                host, port = item.get("host"), int(item.get("port") or item.get("p") or 0)
            else:
                host, port = item[0], int(item[1])
        except Exception:
            continue
        host = _clean_host(host)
        if not host or not 1 <= port <= 65535:
            continue
        key = (host, port)
        if key in seen:
            continue
        seen.add(key)
        out.append([host, port])
        if len(out) >= MAX_HOSTS:
            break
    return out


def build_code(
    drop_id: str,
    key: str,
    hosts: List[Any],
    name: str,
    kind: str,
    size: int,
    expires: float,
    nid: str = "",
    web: str = "",
    web_port: Optional[int] = None,
    cert_fp: str = "",
    digest: str = "",
    relay_nid: str = "",
    relay_addrs: Optional[List[Any]] = None,
) -> str:
    """Compress a drop description into the body of a link.

    ``nid`` is the sender's Fi.Net identity.  The address list alone only works
    while one side is dialable; the nID lets a receiver reach the sender over
    the mesh itself — through whatever connection already exists, a DHT
    lookup, or a relay — the way a torrent reaches a peer it cannot dial.

    ``web``/``wp``/``cert_fp``/``digest`` turn the link into a self-contained,
    interception-proof download kit: the web token addresses the sender's
    HTTPS handover and ``wp`` its port, the certificate fingerprint pins that
    TLS channel (an active MITM presents their own certificate and fails the
    pin), and the payload SHA-256 binds the bytes to *this* code — which
    travelled over an end-to-end encrypted chat.  A receiver verifies both
    before believing a single byte; without them (older sender) there is
    simply no web fallback.
    """
    payload = {
        "v": DROP_VERSION,
        "d": str(drop_id),
        "k": str(key),
        "i": str(nid or "")[:MAX_NID_CHARS],
        "h": normalise_hosts(hosts),
        "n": str(name or "")[:MAX_NAME_CHARS],
        "t": str(kind or "f"),
        "s": int(size or 0),
        "e": float(expires or 0.0),
        "w": str(web or "")[:MAX_TOKEN_CHARS],
        "wp": int(web_port or 0),
        "f": str(cert_fp or "")[:64],
        "g": str(digest or "")[:64],
    }
    cleaned_relay_nid = str(relay_nid or "")[:MAX_NID_CHARS]
    if cleaned_relay_nid:
        payload["rn"] = cleaned_relay_nid
    cleaned_relay_addrs = normalise_hosts(relay_addrs or [])[:4]
    if cleaned_relay_addrs:
        payload["ra"] = cleaned_relay_addrs
    raw = zlib.compress(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), 9
    )
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def make_link(code: str) -> str:
    return CODE_PREFIX + str(code or "")


def split_link(text: str) -> str:
    """The raw code from a link, a bare code, or something with whitespace."""
    value = str(text or "").strip()
    if value.lower().startswith(CODE_PREFIX):
        value = value[len(CODE_PREFIX):]
    return value.strip().strip("/").split()[0] if value.strip() else ""


def parse_code(text: str) -> Dict[str, Any]:
    """Decode and validate a code; raise ``ValueError`` with a stable token."""
    code = split_link(text)
    if not code:
        raise ValueError("drop_bad_code")
    if len(code) > MAX_CODE_CHARS:
        raise ValueError("drop_bad_code")
    try:
        padded = code + "=" * (-len(code) % 4)
        blob = base64.b64decode(padded, altchars=b"-_", validate=True)
        # A short code can expand enormously.  The parser only ever needs a
        # few KiB, so stop at the ceiling instead of allocating the bomb.
        inflater = zlib.decompressobj()
        raw = inflater.decompress(blob, _MAX_CODE_BYTES + 1)
    except Exception:
        raise ValueError("drop_bad_code")
    if len(raw) > _MAX_CODE_BYTES or inflater.unconsumed_tail:
        raise ValueError("drop_bad_code")
    try:
        record = json.loads(raw.decode("utf-8"))
    except Exception:
        raise ValueError("drop_bad_code")
    if not isinstance(record, dict):
        raise ValueError("drop_bad_code")
    try:
        version = int(record.get("v") or 0)
    except (TypeError, ValueError):
        raise ValueError("drop_bad_code")
    if version != DROP_VERSION:
        raise ValueError("drop_bad_code")
    drop_id = str(record.get("d") or "")
    key = str(record.get("k") or "")
    kind = str(record.get("t") or "")
    hosts = normalise_hosts(record.get("h") or [])
    try:
        size = int(record.get("s") or 0)
        expires = float(record.get("e") or 0.0)
    except (TypeError, ValueError):
        raise ValueError("drop_bad_code")
    if (
        not _DROP_ID_RE.match(drop_id)
        or not _KEY_RE.match(key)
        or kind not in KINDS
        or size < 0
        or size > MAX_DROP_BYTES
        or not hosts
        or not math.isfinite(expires)
        or expires <= 0
    ):
        raise ValueError("drop_bad_code")
    token = str(record.get("w") or "")
    try:
        web_port = int(record.get("wp") or 0)
    except (TypeError, ValueError):
        web_port = 0
    if not _TOKEN_RE.match(token) or not 1 <= web_port <= 65535:
        # A newer sender may advertise a web handover this build cannot use;
        # the mesh path still works, so only the unusable part is dropped.
        token, web_port = "", 0
    cert_fp = str(record.get("f") or "").lower()
    digest = str(record.get("g") or "").lower()
    return {
        "drop_id": drop_id,
        "key": key,
        "sender_nid": str(record.get("i") or "")[:MAX_NID_CHARS],
        "hosts": hosts,
        "name": str(record.get("n") or "")[:MAX_NAME_CHARS],
        "kind": kind,
        "size": size,
        "expires": expires,
        "web_token": token,
        "web_port": web_port,
        "cert_fp": cert_fp if _HEX64_RE.match(cert_fp) else "",
        "digest": digest if _HEX64_RE.match(digest) else "",
        "relay_nid": str(record.get("rn") or "")[:MAX_NID_CHARS],
        "relay_addrs": normalise_hosts(record.get("ra") or [])[:4],
    }


def expired(record: Dict[str, Any], now: Optional[float] = None) -> bool:
    try:
        return float((record or {}).get("expires") or 0.0) <= (now if now is not None else time.time())
    except (TypeError, ValueError):
        return True


def chunk_count(size: int) -> int:
    size = max(0, int(size or 0))
    return (size + CHUNK_BYTES - 1) // CHUNK_BYTES


def aligned_offset(offset: int) -> int:
    """Round a resume offset down to a chunk boundary."""
    offset = max(0, int(offset or 0))
    return offset - offset % CHUNK_BYTES


def make_packet(action: str, drop_id: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    body: Dict[str, Any] = {"drop_id": str(drop_id)}
    body.update(payload or {})
    return {
        "action": str(action),
        "protocol": PROTOCOL_DROP,
        "payload": body,
        "ts": time.time(),
        "id": uuid.uuid4().hex,
    }


def control_packet(
    action: str, drop_id: str, key: str, purpose: str, payload: Dict[str, Any]
) -> Dict[str, Any]:
    return make_packet(
        action,
        drop_id,
        {"enc": DROP_ENVELOPE, "purpose": purpose, "blob": seal_control(key, drop_id, purpose, payload)},
    )


def chunk_packet(drop_id: str, key: str, stream_id: str, index: int, data: bytes) -> Dict[str, Any]:
    return make_packet(
        "drop_chunk",
        drop_id,
        {
            "enc": DROP_ENVELOPE,
            "s": str(stream_id),
            "index": int(index),
            "blob": seal_chunk(key, drop_id, index, data),
        },
    )
