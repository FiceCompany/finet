"""The Fi.Net encryption suite: XChaCha20-Poly1305, X25519, Ed25519.

One module owns the answer to "how does Fi.Net encrypt?", and every part of
the app that touches traffic goes through it:

* **XChaCha20-Poly1305** — authenticated encryption of everything that moves:
  mesh packets, t2t messages and Drop chunks.  Extended-nonce AEAD: a 192-bit
  random nonce makes accidental collision a non-event even at billions of
  messages per key, which the 96-bit nonces of AES-GCM/GCM-style AEADs cannot
  promise.  Implemented as the standard construction — HChaCha20 derives a
  per-message subkey from the first half of the nonce, the second half runs the
  IETF ChaCha20-Poly1305 AEAD from ``cryptography`` — so the bulk of every
  message is native code and the result is bit-compatible with libsodium's
  ``crypto_aead_xchacha20poly1305_ietf`` (the tests check exactly that);
* **X25519** — key agreement for every session (mesh transport, UDP punches,
  t2t E2EE), HKDF-SHA256 as the key derivation above it;
* **Ed25519** — signatures: the mesh hello, UDP punches, device-mesh rosters
  and the build manifest are all signed with it.

Wire format of one sealed envelope::

    body = TAG_SUITE (0x02) || nonce (24) || ciphertext || tag (16)

The leading suite tag keeps envelopes self-describing: the pre-suite AES-256-GCM
envelopes began with a zero-padded sequence nonce and are still accepted on
read, so a session can be upgraded without losing the ability to talk to the
build that came before.

At-rest account storage keeps its AES-256-GCM + scrypt format on purpose: a
password file that changes algorithm is an account users cannot open.  This
module is for *traffic*.
"""
from __future__ import annotations

import os
from typing import Optional, Tuple

try:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey,
        X25519PublicKey,
    )
    from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    AVAILABLE = True
except Exception:  # pragma: no cover - cryptography is a hard dependency
    AVAILABLE = False

#: The suite, as one line worth putting in documentation.
SUITE_NAME = "XChaCha20-Poly1305 + X25519 + Ed25519"
SUITE_ID = "xchacha20poly1305-x25519-ed25519"

KEY_LEN = 32
NONCE_LEN = 24
TAG_LEN = 16
#: First byte of every envelope sealed by this suite.  The AES-256-GCM
#: envelopes of earlier builds began with a zero byte (a left-padded counter),
#: so the two are told apart by this byte alone.
TAG_SUITE = 0x02


# ── XChaCha20-Poly1305 ──────────────────────────────────────────────────────
_SIGMA = (0x61707865, 0x3320646E, 0x79622D32, 0x6B206574)
_MASK32 = 0xFFFFFFFF


def _rotl(value: int, shift: int) -> int:
    return ((value << shift) | (value >> (32 - shift))) & _MASK32


def _quarter_round(state: list, a: int, b: int, c: int, d: int) -> None:
    state[a] = (state[a] + state[b]) & _MASK32
    state[d] = _rotl(state[d] ^ state[a], 16)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotl(state[b] ^ state[c], 12)
    state[a] = (state[a] + state[b]) & _MASK32
    state[d] = _rotl(state[d] ^ state[a], 8)
    state[c] = (state[c] + state[d]) & _MASK32
    state[b] = _rotl(state[b] ^ state[c], 7)


def hchacha20(key: bytes, nonce16: bytes) -> bytes:
    """HChaCha20 subkey derivation (draft-irtf-cfrg-xchacha, §2.2).

    Pure Python, but it runs exactly once per message — the per-byte work is
    all inside the native ChaCha20-Poly1305 that consumes the result.
    """
    if len(key) != KEY_LEN:
        raise ValueError("hchacha20: key must be 32 bytes")
    if len(nonce16) != 16:
        raise ValueError("hchacha20: nonce must be 16 bytes")
    words = [
        int.from_bytes(key[i : i + 4], "little") for i in range(0, 32, 4)
    ]
    state = list(_SIGMA) + words + [
        int.from_bytes(nonce16[i : i + 4], "little") for i in range(0, 16, 4)
    ]
    for _ in range(10):
        # column rounds, then diagonal rounds
        _quarter_round(state, 0, 4, 8, 12)
        _quarter_round(state, 1, 5, 9, 13)
        _quarter_round(state, 2, 6, 10, 14)
        _quarter_round(state, 3, 7, 11, 15)
        _quarter_round(state, 0, 5, 10, 15)
        _quarter_round(state, 1, 6, 11, 12)
        _quarter_round(state, 2, 7, 8, 13)
        _quarter_round(state, 3, 4, 9, 14)
    out = state[0:4] + state[12:16]
    return b"".join(word.to_bytes(4, "little") for word in out)


def _subkey_and_nonce(key: bytes, nonce: bytes) -> Tuple[bytes, bytes]:
    """Split the 24-byte nonce into an HChaCha20 subkey and an IETF nonce."""
    subkey = hchacha20(key, nonce[:16])
    # The IETF AEAD takes 12 bytes; XChaCha pads the second half with four
    # zero bytes, exactly as libsodium does.
    return subkey, b"\x00\x00\x00\x00" + nonce[16:24]


def seal(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes = b"") -> Optional[bytes]:
    """XChaCha20-Poly1305 ``ciphertext || tag`` (no nonce in the output)."""
    if not AVAILABLE or not key or len(nonce) != NONCE_LEN:
        return None
    try:
        subkey, ietf_nonce = _subkey_and_nonce(key, nonce)
        return ChaCha20Poly1305(subkey).encrypt(ietf_nonce, plaintext, aad or None)
    except Exception:
        return None


def open_sealed(
    key: bytes, nonce: bytes, blob: bytes, aad: bytes = b""
) -> Optional[bytes]:
    """Decrypt what :func:`seal` produced; ``None`` on any failure."""
    if not AVAILABLE or not key or len(nonce) != NONCE_LEN:
        return None
    try:
        subkey, ietf_nonce = _subkey_and_nonce(key, nonce)
        return ChaCha20Poly1305(subkey).decrypt(ietf_nonce, blob, aad or None)
    except Exception:
        return None


def random_nonce() -> bytes:
    """A fresh 24-byte nonce.  Random, not sequential: with 192 bits of nonce
    the birthday bound is beyond any lifetime, and a random nonce cannot leak
    message counts the way a counter does."""
    return os.urandom(NONCE_LEN)


def seal_random(key: bytes, plaintext: bytes, aad: bytes = b"") -> Optional[bytes]:
    """``nonce || ciphertext || tag`` with a random nonce, ready for the wire."""
    if not AVAILABLE or not key:
        return None
    nonce = random_nonce()
    body = seal(key, nonce, plaintext, aad)
    return None if body is None else nonce + body


def open_wire(key: bytes, blob: bytes, aad: bytes = b"") -> Optional[bytes]:
    """Decrypt ``nonce || ciphertext || tag`` produced by :func:`seal_random`."""
    if not AVAILABLE or not key or not isinstance(blob, (bytes, bytearray)):
        return None
    if len(blob) <= NONCE_LEN + TAG_LEN:
        return None
    return open_sealed(key, bytes(blob[:NONCE_LEN]), bytes(blob[NONCE_LEN:]), aad)


# ── X25519 ──────────────────────────────────────────────────────────────────
def generate_x25519() -> Tuple[Optional[object], bytes]:
    """``(private_key, raw_public_bytes)``."""
    if not AVAILABLE:
        return None, b""
    try:
        private = X25519PrivateKey.generate()
        return private, private.public_key().public_bytes_raw()
    except Exception:
        return None, b""


def x25519_public_raw(private_key) -> bytes:
    return private_key.public_key().public_bytes_raw()


def x25519_exchange(private_key, peer_public: bytes) -> bytes:
    """The X25519 shared secret."""
    return private_key.exchange(X25519PublicKey.from_public_bytes(bytes(peer_public)))


def derive_key(shared: bytes, salt: bytes, info: bytes, length: int = KEY_LEN) -> bytes:
    """HKDF-SHA256, the KDF every Fi.Net session runs on top of X25519."""
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(shared)


# ── Ed25519 ─────────────────────────────────────────────────────────────────
def generate_ed25519() -> Tuple[Optional[object], bytes]:
    """``(private_key, raw_public_bytes)``."""
    if not AVAILABLE:
        return None, b""
    try:
        private = Ed25519PrivateKey.generate()
        return private, private.public_key().public_bytes_raw()
    except Exception:
        return None, b""


def ed25519_from_seed(seed: bytes) -> Optional[object]:
    """A deterministic signing key from 32 bytes of account material."""
    if not AVAILABLE:
        return None
    try:
        return Ed25519PrivateKey.from_private_bytes(bytes(seed))
    except Exception:
        return None


def ed25519_public_raw(private_key) -> bytes:
    return private_key.public_key().public_bytes_raw()


def sign(private_key, data: bytes) -> bytes:
    """Ed25519 signature."""
    return private_key.sign(data)


def verify(public_raw: bytes, data: bytes, signature: bytes) -> bool:
    """True only for a signature that really came from that key."""
    if not AVAILABLE:
        return False
    try:
        Ed25519PublicKey.from_public_bytes(bytes(public_raw)).verify(bytes(signature), data)
        return True
    except Exception:
        return False


__all__ = [
    "AVAILABLE",
    "KEY_LEN",
    "NONCE_LEN",
    "SUITE_ID",
    "SUITE_NAME",
    "TAG_LEN",
    "TAG_SUITE",
    "derive_key",
    "ed25519_from_seed",
    "ed25519_public_raw",
    "generate_ed25519",
    "generate_x25519",
    "hchacha20",
    "open_sealed",
    "open_wire",
    "random_nonce",
    "seal",
    "seal_random",
    "sign",
    "verify",
    "x25519_exchange",
    "x25519_public_raw",
]
