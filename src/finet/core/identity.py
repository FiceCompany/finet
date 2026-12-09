"""Fi.nID (87-HEX) and Fi.linklocal generation."""
from __future__ import annotations

import hashlib
import os
import uuid
from typing import Tuple

from finet.core.config import LINKLOCAL_LEN, NID_HEX_LEN
from finet.core.crypto import aes_encrypt, derive_key, sha256_bytes, sha256_hex


BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _b58encode(data: bytes) -> str:
    n = int.from_bytes(data, "big")
    if n == 0:
        return BASE58_ALPHABET[0]
    out = []
    while n:
        n, r = divmod(n, 58)
        out.append(BASE58_ALPHABET[r])
    pad = 0
    for b in data:
        if b == 0:
            pad += 1
        else:
            break
    return BASE58_ALPHABET[0] * pad + "".join(reversed(out))


def generate_identity_seed(
    display_name: str,
    nick_color: str,
    nick_font: str,
    msg_font: str,
    password_hash: str,
    salt: bytes | None = None,
) -> Tuple[bytes, bytes]:
    """Deterministic identity seed from registration fields + random salt."""
    if salt is None:
        salt = os.urandom(32)
    seed = sha256_bytes(
        display_name,
        nick_color.lower(),
        nick_font,
        msg_font,
        password_hash,
        salt,
    )
    return seed, salt


def generate_nid(seed: bytes, master_key: bytes | None = None) -> str:
    """
    Produce an 87-character hex Fi.nID.
    Encrypts a 32-byte identity private key with AES-256-GCM under master_key
    (or a key derived from seed), then pads/truncates hex to exactly 87 chars.
    """
    identity_priv = sha256_bytes(seed, b"finet-nid-priv")
    if master_key is None:
        master_key = derive_key(seed.hex(), salt=sha256_bytes(b"finet-master", seed)[:16])
    blob = aes_encrypt(master_key, identity_priv, aad=b"finet.nid.v1")
    digest = sha256_hex(blob, seed)
    expanded = (digest + sha256_hex(seed, blob) + sha256_hex(blob)).replace(" ", "")
    nid = expanded[:NID_HEX_LEN].upper()
    if len(nid) < NID_HEX_LEN:
        nid = (nid + hashlib.sha256(nid.encode()).hexdigest().upper())[:NID_HEX_LEN]
    return nid


def generate_linklocal(local_key: bytes, hardware_hint: str | None = None) -> str:
    """LAN-scoped Fi.linklocal identifier (base58, fixed length)."""
    hint = hardware_hint or _machine_hint()
    digest = sha256_bytes(local_key, hint, b"finet-linklocal")
    encoded = _b58encode(digest)
    return encoded[:LINKLOCAL_LEN]


def _machine_hint() -> str:
    """Best-effort stable machine fingerprint for linklocal binding."""
    try:
        node = uuid.getnode()
        return f"{node:012x}"
    except Exception:
        return "unknown-host"


def generate_peer_keypair_material(seed: bytes) -> Tuple[bytes, bytes]:
    """Return (public_material, private_material) derived from identity seed."""
    priv = sha256_bytes(seed, b"finet-peer-priv")
    pub = sha256_bytes(priv, b"finet-peer-pub")
    return pub, priv


def format_display_name(name: str, nid: str, short: int = 6) -> str:
    return f"{name}#{nid[:short]}"


def generate_snpid(seed: bytes) -> str:
    """
    Generate Fi.snpID: 9 digits + 2 latin letters.
    Format: XXXXXXXXXYY where X are digits (0-9) and Y are latin letters (A-Z).
    """
    import random
    
    hash_digest = hashlib.sha256(seed).hexdigest()
    
    digits = ""
    for i in range(9):
        digit_val = int(hash_digest[i], 16) % 10
        digits += str(digit_val)
    
    letters = ""
    for i in range(9, 11):
        letter_val = int(hash_digest[i], 16) % 26
        letters += chr(ord('A') + letter_val)
    
    return digits + letters
