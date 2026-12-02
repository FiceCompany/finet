"""AES-256-GCM helpers and password hashing."""
from __future__ import annotations

import hashlib
import hmac
import os
import struct
from typing import Tuple

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
from cryptography.hazmat.primitives import hashes

from finet.core.config import PBKDF2_ITERATIONS


#: Parameters for the account-file KDF (FDBT3).  They are stored in the file
#: header, so changing these defaults only affects newly written accounts.
SCRYPT_N = 1 << 15
SCRYPT_R = 8
SCRYPT_P = 1
FDBT3_KDF_VERSION = 3

#: Upper bounds for parameters read back from a file header.  They are stored
#: in the clear, so a crafted ``.fdbt`` could otherwise ask scrypt for an
#: arbitrarily large allocation and take the process down before the password
#: is even checked.  The limits leave room for a future cost bump while
#: keeping the worst case at half a gigabyte.
MAX_SCRYPT_N = 1 << 20
MAX_SCRYPT_R = 32
MAX_SCRYPT_P = 16
MAX_SCRYPT_MEMORY = 512 * 1024 * 1024


def validate_scrypt_params(n: int, r: int, p: int) -> tuple[int, int, int]:
    """Reject KDF parameters that are malformed or dangerously expensive."""
    if n < 1 << 10 or n > MAX_SCRYPT_N or (n & (n - 1)) != 0:
        raise ValueError("invalid account KDF parameters")
    if r < 1 or r > MAX_SCRYPT_R or p < 1 or p > MAX_SCRYPT_P:
        raise ValueError("invalid account KDF parameters")
    if 128 * n * r > MAX_SCRYPT_MEMORY:
        raise ValueError("invalid account KDF parameters")
    return n, r, p


def hash_password(password: str, salt: bytes | None = None) -> Tuple[str, str]:
    """Return (hex_hash, hex_salt) using PBKDF2-HMAC-SHA256."""
    if salt is None:
        salt = os.urandom(16)
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
    )
    digest = kdf.derive(password.encode("utf-8"))
    return digest.hex(), salt.hex()


def verify_password(password: str, hex_hash: str, hex_salt: str) -> bool:
    try:
        salt = bytes.fromhex(hex_salt)
        candidate, _ = hash_password(password, salt)
        # Constant-time compare: a plain ``==`` leaks how many leading hex
        # characters matched, which is enough to recover the digest byte by
        # byte over many attempts.
        return hmac.compare_digest(candidate, hex_hash)
    except Exception:
        return False


def derive_key(password: str, salt: bytes, length: int = 32) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=length,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
    )
    return kdf.derive(password.encode("utf-8"))


def account_kdf_parameters(n: int | None = None, r: int | None = None, p: int | None = None) -> str:
    """Return the compact KDF parameter string stored in FDBT3 headers."""
    return f"{int(n or SCRYPT_N)},{int(r or SCRYPT_R)},{int(p or SCRYPT_P)}"


def parse_account_kdf_parameters(value: str | None) -> tuple[int, int, int]:
    raw = (value or "").strip()
    if not raw:
        return SCRYPT_N, SCRYPT_R, SCRYPT_P
    try:
        n, r, p = (int(part) for part in raw.split(",", 2))
        return validate_scrypt_params(n, r, p)
    except Exception as exc:
        raise ValueError("invalid account KDF parameters") from exc


def derive_account_keys_v3(
    password: str,
    salt: bytes,
    n: int = SCRYPT_N,
    r: int = SCRYPT_R,
    p: int = SCRYPT_P,
) -> tuple[bytes, bytes]:
    """Derive the FDBT3 file key and password verifier with key separation.

    The verifier is stored in the account payload.  Deriving both values from
    one scrypt output through different HKDF labels means a reader of the
    verifier cannot decrypt the account file.
    """
    n, r, p = validate_scrypt_params(n, r, p)
    master = Scrypt(salt=salt, length=64, n=n, r=r, p=p).derive(
        password.encode("utf-8")
    )
    header = b"finet.fdbt.kdf.v3|" + struct.pack(">IBB", n, r, p)
    file_key = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=header,
        info=b"finet.fdbt.file.v3",
    ).derive(master)
    verifier = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=header,
        info=b"finet.fdbt.verifier.v3",
    ).derive(master)
    return file_key, verifier


def verify_password_v3(
    password: str,
    verifier_hex: str,
    salt_hex: str,
    params: str | None = None,
) -> bool:
    try:
        n, r, p = parse_account_kdf_parameters(params)
        _, verifier = derive_account_keys_v3(
            password, bytes.fromhex(salt_hex), n=n, r=r, p=p
        )
        return hmac.compare_digest(verifier.hex(), (verifier_hex or "").lower())
    except Exception:
        return False


def aes_encrypt(key: bytes, plaintext: bytes, aad: bytes | None = None) -> bytes:
    """Return nonce(12) || ciphertext+tag."""
    aes = AESGCM(key)
    nonce = os.urandom(12)
    ct = aes.encrypt(nonce, plaintext, aad)
    return nonce + ct


def aes_decrypt(key: bytes, blob: bytes, aad: bytes | None = None) -> bytes:
    if len(blob) < 12 + 16:
        # A truncated blob would otherwise fail deep inside AESGCM with an
        # opaque error; reject it explicitly.
        raise ValueError("ciphertext is too short")
    aes = AESGCM(key)
    nonce, ct = blob[:12], blob[12:]
    return aes.decrypt(nonce, ct, aad)


def sha256_hex(*parts: bytes | str) -> str:
    h = hashlib.sha256()
    for p in parts:
        if isinstance(p, str):
            h.update(p.encode("utf-8"))
        else:
            h.update(p)
    return h.hexdigest()


def sha256_bytes(*parts: bytes | str) -> bytes:
    h = hashlib.sha256()
    for p in parts:
        if isinstance(p, str):
            h.update(p.encode("utf-8"))
        else:
            h.update(p)
    return h.digest()
