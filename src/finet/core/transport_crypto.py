"""Transport encryption for the Fi.Net mesh.

The mesh speaks newline-delimited JSON, which means every packet a peer can
read off the wire is readable by anybody on the path.  This module adds an
opportunistic, backward-compatible encrypted envelope:

* an ephemeral **X25519** keypair is generated per node and advertised in the
  ``hello`` handshake;
* if both ends advertise one, the shared secret is run through **HKDF-SHA256**
  to produce two directional session keys;
* from then on every packet on that connection is an envelope
  ``{"finet_enc": "<base64>"}`` carrying an explicit nonce and the ciphertext.

Encryption itself is the Fi.Net suite (``finet.core.cryptosuite``):
**XChaCha20-Poly1305** with a 192-bit nonce.  The hello also advertises
``enc_suite``, so a peer that runs the older AES-256-GCM envelope is still
understood — on read both are accepted, on write the suite is used only where
the peer said it speaks it.  Every envelope starts with a one-byte suite tag
(or a zero byte, which is what the counter-nonce of the old format always
began with), so the receiver never has to guess.

Peers that do not advertise a key keep speaking plaintext, so an encrypted node
still talks to an older one — the link is simply not private, which is reported
rather than silently assumed.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
from typing import Optional, Tuple

try:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    AVAILABLE = True
except Exception:  # pragma: no cover - cryptography is a hard dependency
    AVAILABLE = False
    X25519PrivateKey = None  # type: ignore
    AESGCM = None  # type: ignore
    Ed25519PrivateKey = None  # type: ignore
    Ed25519PublicKey = None  # type: ignore

from finet.core import cryptosuite

#: Marks an encrypted envelope on the wire.
ENVELOPE_KEY = "finet_enc"
#: What this node puts in its hello for suite negotiation.
ENC_SUITE = cryptosuite.SUITE_ID
#: Domain separator for the key derivation, so a transport key can never be
#: confused with another use of the same shared secret.
_HKDF_SALT = b"finet.transport.v1"
#: The UDP key agreement runs over an unauthenticated, spoofable channel, so it
#: must not reuse the TCP key material: a different salt means a different key
#: even for a pair that also has an encrypted TCP session.
UDP_SALT = b"finet.udp.v1"
NONCE_LEN = 12
#: The Fi.Net suite uses the extended 192-bit nonce of XChaCha20-Poly1305.
NONCE_LEN_V2 = 24


def generate_keypair() -> Tuple[Optional[object], str]:
    """Return ``(private_key, public_key_b64)``; ``(None, "")`` if unavailable."""
    if not AVAILABLE:
        return None, ""
    try:
        priv = X25519PrivateKey.generate()
        pub = priv.public_key().public_bytes_raw()
        return priv, base64.b64encode(pub).decode("ascii")
    except Exception:
        return None, ""


def derive_session_keys(
    private_key, peer_public_b64: str, initiator: bool, salt: bytes = _HKDF_SALT
) -> Optional[Tuple[bytes, bytes]]:
    """Derive ``(send_key, recv_key)`` from an X25519 exchange.

    Directional keys stop a reflection attack in which a peer replays our own
    ciphertext back at us and we accept it as fresh.  The initiator encrypts
    with ``tx`` and decrypts with ``rx``; the responder does the opposite.

    ``salt`` is the domain separator: the UDP path passes :data:`UDP_SALT` so a
    datagram key is never the same key as the TCP session it shares a peer with.
    """
    if not AVAILABLE or private_key is None or not peer_public_b64:
        return None
    try:
        peer_pub = X25519PublicKey.from_public_bytes(base64.b64decode(peer_public_b64))
        shared = private_key.exchange(peer_pub)
    except Exception:
        return None

    def kdf(info: bytes) -> bytes:
        return HKDF(
            algorithm=hashes.SHA256(), length=32, salt=salt, info=info
        ).derive(shared)

    tx, rx = kdf(b"finet-tx"), kdf(b"finet-rx")
    return (tx, rx) if initiator else (rx, tx)


def derive_session_keys_ephemeral(
    private_key, peer_public_b64: str, ephemeral, peer_ephemeral_b64: str,
    initiator: bool, salt: bytes = _HKDF_SALT,
) -> Optional[Tuple[bytes, bytes]]:
    """Session keys from static *and* per-connection X25519 keys.

    Four Diffie-Hellman results are concatenated in an order fixed by role, so
    both ends derive the same material:

    ``DH(a_static, b_static) || DH(a_eph, b_static) || DH(a_static, b_eph) ||
    DH(a_eph, b_eph)`` — where ``a`` is the initiator.

    The static half keeps the existing identity binding, the ephemeral half is
    what gives forward secrecy: the private ephemeral keys exist only for the
    duration of one connection, so traffic recorded today cannot be decrypted
    with a long-term key stolen tomorrow.  Both ephemeral public keys are inside
    the signed hello, otherwise an on-path attacker would simply substitute
    their own and the exchange would be worthless.
    """
    if (
        not AVAILABLE
        or private_key is None
        or ephemeral is None
        or not peer_public_b64
        or not peer_ephemeral_b64
    ):
        return None
    try:
        peer_pub = X25519PublicKey.from_public_bytes(base64.b64decode(peer_public_b64))
        peer_eph = X25519PublicKey.from_public_bytes(base64.b64decode(peer_ephemeral_b64))
        if initiator:
            parts = (
                private_key.exchange(peer_pub),
                ephemeral.exchange(peer_pub),
                private_key.exchange(peer_eph),
                ephemeral.exchange(peer_eph),
            )
        else:
            parts = (
                private_key.exchange(peer_pub),
                private_key.exchange(peer_eph),
                ephemeral.exchange(peer_pub),
                ephemeral.exchange(peer_eph),
            )
    except Exception:
        return None

    shared = b"".join(parts)

    def kdf(info: bytes) -> bytes:
        return HKDF(
            algorithm=hashes.SHA256(), length=32, salt=salt, info=info
        ).derive(shared)

    tx, rx = kdf(b"finet-tx"), kdf(b"finet-rx")
    return (tx, rx) if initiator else (rx, tx)


def signing_keypair(secret_material: bytes) -> Tuple[Optional[object], str]:
    """Deterministic Ed25519 identity from the decrypted account secret.

    ``peer_id`` is only a hash, so a hello that merely repeats it proves
    nothing.  Signing the handshake with a key derived from the same secret
    lets a peer prove possession of the identity and lets the receiver pin it:
    a later connection claiming the same id with a different key is refused.
    """
    if not AVAILABLE or not secret_material:
        return None, ""
    try:
        seed = hashlib.sha256(b"finet.transport.sign.v1" + bytes(secret_material)).digest()
        private = Ed25519PrivateKey.from_private_bytes(seed)
        public = private.public_key().public_bytes_raw()
        return private, base64.b64encode(public).decode("ascii")
    except Exception:
        return None, ""


#: Fields the signature covers.  ``enc_eph`` is new in 1.3 and must stay inside
#: the signature: otherwise an on-path attacker could swap the ephemeral key and
#: silently remove forward secrecy.  Older 1.2.5 builds sign the same fields
#: without it, which is why both encodings are accepted on read.
_HELLO_FIELDS = (
    "peer_id", "nid", "enc", "enc_eph", "port", "ts", "nonce", "sign_pub", "profile",
)
_HELLO_LEGACY_FIELDS = tuple(key for key in _HELLO_FIELDS if key != "enc_eph")


def hello_canonical(payload: dict, legacy: bool = False) -> bytes:
    """The exact fields a hello signature covers, in a stable encoding.

    ``legacy=True`` produces the 1.2.5 encoding (no ``enc_eph``), used for the
    signature field old clients verify.  A 1.3 node also sends a second
    signature over the current encoding, so the ephemeral key stays bound
    between two 1.3 nodes while a 1.2.5 peer still accepts the handshake.
    """
    keys = _HELLO_LEGACY_FIELDS if legacy else _HELLO_FIELDS
    fields = {key: payload.get(key) for key in keys}
    raw = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return b"finet.hello.v1|" + raw.encode("utf-8")


def sign_hello(private_key, payload: dict, legacy: bool = False) -> str:
    if private_key is None or not AVAILABLE:
        return ""
    try:
        return base64.b64encode(
            private_key.sign(hello_canonical(payload, legacy=legacy))
        ).decode("ascii")
    except Exception:
        return ""


def verify_hello(
    payload: dict, signature: str, sign_pub: str, allow_legacy: bool = True
) -> bool:
    """Check a hello signature, accepting the pre-1.3 canonical form.

    ``allow_legacy`` is disabled for the signature that covers ``enc_eph``:
    that one has to be verified against the current encoding exactly, or the
    ephemeral-key binding would be meaningless.
    """
    if not AVAILABLE or not isinstance(payload, dict):
        return False
    if not isinstance(signature, str) or not signature or not isinstance(sign_pub, str) or not sign_pub:
        return False
    try:
        public = Ed25519PublicKey.from_public_bytes(base64.b64decode(sign_pub))
        raw_sig = base64.b64decode(signature)
        for legacy in ((False, True) if allow_legacy else (False,)):
            try:
                public.verify(raw_sig, hello_canonical(payload, legacy=legacy))
                return True
            except Exception:
                continue
    except Exception:
        return False
    return False


def sign_bytes(private_key, data: bytes) -> str:
    """Signature of arbitrary bytes under the identity key, base64."""
    if private_key is None or not AVAILABLE:
        return ""
    try:
        return base64.b64encode(private_key.sign(data)).decode("ascii")
    except Exception:
        return ""


def verify_bytes(data: bytes, signature: str, sign_pub: str) -> bool:
    if not AVAILABLE or not isinstance(signature, str) or not signature:
        return False
    if not isinstance(sign_pub, str) or not sign_pub:
        return False
    try:
        public = Ed25519PublicKey.from_public_bytes(base64.b64decode(sign_pub))
        public.verify(base64.b64decode(signature), data)
        return True
    except Exception:
        return False


def punch_canonical(payload: dict) -> bytes:
    """The fields a UDP punch signature covers.

    The punch is where a peer hands over its X25519 key for the datagram
    session, so an on-path attacker who can swap that key can read everything
    that follows.  Signing the same identity key the TCP ``hello`` uses — and
    pinning it per nID — means the datagram handshake cannot be silently
    re-keyed by somebody who is neither end of it.
    """
    fields = {
        key: payload.get(key)
        for key in ("peer_id", "nid", "enc", "ts", "nonce")
    }
    raw = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return b"finet.punch.v1|" + raw.encode("utf-8")


def seal(
    key: bytes, plaintext: bytes, seq: int, aad: bytes = b"", modern: bool = True
) -> Optional[str]:
    """Encrypt ``plaintext`` into a base64 envelope body with an explicit nonce.

    ``modern`` selects the Fi.Net suite (XChaCha20-Poly1305) and is what both
    ends use whenever the peer advertised ``enc_suite``; ``False`` keeps the
    older AES-256-GCM envelope for a peer that predates the suite.  The
    sequence number stays in the nonce either way: it keeps the frame
    self-describing and lets the receiver reject replays by sequence.
    """
    if not AVAILABLE or not key:
        return None
    try:
        seq_bytes = struct.pack(">Q", seq & 0xFFFFFFFFFFFFFFFF)
        if modern:
            nonce = bytes(cryptosuite.NONCE_LEN - 8) + seq_bytes
            body = cryptosuite.seal(key, nonce, plaintext, aad)
            if body is None:
                return None
            raw = bytes([cryptosuite.TAG_SUITE]) + nonce + body
        else:
            nonce = bytes(NONCE_LEN - 8) + seq_bytes
            raw = nonce + AESGCM(key).encrypt(nonce, plaintext, aad or None)
        return base64.b64encode(raw).decode("ascii")
    except Exception:
        return None


def open_envelope(key: bytes, blob: str, aad: bytes = b"") -> Optional[bytes]:
    """Decrypt an envelope body produced by :func:`seal`, either suite."""
    if not AVAILABLE or not key or not isinstance(blob, str):
        return None
    try:
        raw = base64.b64decode(blob)
    except Exception:
        return None
    if not raw:
        return None
    if raw[0] == cryptosuite.TAG_SUITE:
        # Fi.Net suite: tag || nonce(24) || ct||tag
        if len(raw) <= 1 + cryptosuite.NONCE_LEN + cryptosuite.TAG_LEN:
            return None
        nonce = raw[1 : 1 + cryptosuite.NONCE_LEN]
        return cryptosuite.open_sealed(key, nonce, raw[1 + cryptosuite.NONCE_LEN :], aad)
    # Older AES-256-GCM envelope: nonce(12) || ct||tag.  Tried second so an
    # old-format body that happens to start with the suite tag still opens.
    if len(raw) <= NONCE_LEN:
        return None
    nonce, ct = raw[:NONCE_LEN], raw[NONCE_LEN:]
    try:
        return AESGCM(key).decrypt(nonce, ct, aad or None)
    except Exception:
        return None


def envelope_seq(blob: str) -> Optional[int]:
    """The sequence number a sealed body carries in its nonce, either suite."""
    try:
        raw = base64.b64decode(blob)
    except Exception:
        return None
    if not raw:
        return None
    if raw[0] == cryptosuite.TAG_SUITE:
        if len(raw) <= 1 + cryptosuite.NONCE_LEN:
            return None
        nonce = raw[1 : 1 + cryptosuite.NONCE_LEN]
    else:
        if len(raw) <= NONCE_LEN:
            return None
        nonce = raw[:NONCE_LEN]
    try:
        return int.from_bytes(nonce, "big")
    except Exception:
        return None


