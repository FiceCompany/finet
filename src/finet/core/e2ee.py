"""End-to-end encryption helpers for Fi.t2t.

Fi.t2t uses X25519 for peer-to-peer key agreement and XChaCha20-Poly1305 for
message confidentiality/integrity. Routing metadata stays outside the encrypted
blob so mesh nodes can forward packets without reading chat/call/file content.

Version 2 of the envelope adds two things the first version lacked:

* the sender's *static* key is combined with a fresh ephemeral key for every
  packet, so a stolen sender key alone does not decrypt past traffic;
* the visible routing fields (action, sender identity, message/file/call id,
  timestamp and destination) are passed as associated data, so a relay cannot
  re-address, re-label or re-time a packet without breaking decryption.

Version 1 envelopes are still accepted for peers that have not upgraded yet.
"""
from __future__ import annotations

import base64
import json
import os
from typing import Any, Dict

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import x25519
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from finet.core import cryptosuite
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


E2EE_VERSION = 2
E2EE_VERSION_LEGACY = 1
#: The Fi.Net suite.  Messages sealed before the suite existed carry the older
#: ``E2EE_ALG_LEGACY`` tag and are still opened — history stays readable.
E2EE_ALG = "X25519-HKDF-SHA256-XChaCha20Poly1305"
E2EE_ALG_LEGACY = "X25519-HKDF-SHA256-AES256GCM"

_AAD_PREFIX = b"\x00finet.t2t.aad.v2\x00"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode((text or "") + "=" * (-(len(text or "")) % 4))


def private_key_from_material(material: bytes | str) -> x25519.X25519PrivateKey:
    """Build an X25519 private key from existing 32-byte Fi.Net material."""
    if isinstance(material, str):
        try:
            material_bytes = bytes.fromhex(material)
        except ValueError:
            material_bytes = material.encode("utf-8")
    else:
        material_bytes = material
    if len(material_bytes) < 32:
        material_bytes = material_bytes.ljust(32, b"\0")
    return x25519.X25519PrivateKey.from_private_bytes(material_bytes[:32])


def public_key_b64(private_material: bytes | str) -> str:
    priv = private_key_from_material(private_material)
    pub = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return _b64(pub)


def public_bytes_b64(public_key: x25519.X25519PublicKey) -> str:
    return _b64(
        public_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
    )


def _public_key_from_b64(value: str) -> x25519.X25519PublicKey:
    return x25519.X25519PublicKey.from_public_bytes(_unb64(value))


def _hkdf(shared: bytes, salt: bytes, context: str) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=context.encode("utf-8"),
    ).derive(shared)


def _derive_key(material: bytes, remote_public_b64: str, context: str) -> bytes:
    """Static-static key used by version 1 envelopes."""
    local_priv = private_key_from_material(material)
    remote_pub = _public_key_from_b64(remote_public_b64)
    return _hkdf(local_priv.exchange(remote_pub), b"finet-t2t-e2ee-v1", context)


def _derive_key_v2_sender(
    material: bytes,
    remote_public_b64: str,
    ephemeral: x25519.X25519PrivateKey,
    context: str,
) -> bytes:
    local_priv = private_key_from_material(material)
    remote_pub = _public_key_from_b64(remote_public_b64)
    shared = local_priv.exchange(remote_pub) + ephemeral.exchange(remote_pub)
    return _hkdf(shared, b"finet-t2t-e2ee-v2", context)


def _derive_key_v2_receiver(
    material: bytes,
    remote_public_b64: str,
    ephemeral_public_b64: str,
    context: str,
) -> bytes:
    local_priv = private_key_from_material(material)
    shared = local_priv.exchange(_public_key_from_b64(remote_public_b64))
    shared += local_priv.exchange(_public_key_from_b64(ephemeral_public_b64))
    return _hkdf(shared, b"finet-t2t-e2ee-v2", context)


def _aad_bytes(context: str, metadata: bytes, version: int) -> bytes:
    base = context.encode("utf-8")
    if version == E2EE_VERSION_LEGACY:
        return base
    return base + _AAD_PREFIX + bytes(metadata or b"")


def encrypt_json(
    local_private_material: bytes,
    local_public_b64: str,
    remote_public_b64: str,
    payload: Dict[str, Any],
    context: str,
    aad: bytes = b"",
) -> Dict[str, Any]:
    ephemeral = x25519.X25519PrivateKey.generate()
    key = _derive_key_v2_sender(local_private_material, remote_public_b64, ephemeral, context)
    nonce = os.urandom(cryptosuite.NONCE_LEN)
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ciphertext = cryptosuite.seal(key, nonce, plaintext, _aad_bytes(context, aad, E2EE_VERSION))
    if ciphertext is None:
        raise ValueError("Encryption failed")
    ephemeral_public = ephemeral.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return {
        "v": E2EE_VERSION,
        "alg": E2EE_ALG,
        "from_pub": local_public_b64,
        "eph": _b64(ephemeral_public),
        "nonce": _b64(nonce),
        "ciphertext": _b64(ciphertext),
    }


def decrypt_json(
    local_private_material: bytes,
    remote_public_b64: str,
    envelope: Dict[str, Any],
    context: str,
    aad: bytes = b"",
) -> Dict[str, Any]:
    version = int(envelope.get("v", 0) or 0)
    if version not in (E2EE_VERSION, E2EE_VERSION_LEGACY):
        raise ValueError("Unsupported e2ee version")
    if not remote_public_b64:
        raise ValueError("Missing sender key")
    if version == E2EE_VERSION_LEGACY:
        key = _derive_key(local_private_material, remote_public_b64, context)
    else:
        ephemeral = envelope.get("eph") or ""
        if not ephemeral:
            raise ValueError("Missing ephemeral key")
        key = _derive_key_v2_receiver(local_private_material, remote_public_b64, ephemeral, context)
    nonce = _unb64(envelope.get("nonce", ""))
    blob = _unb64(envelope.get("ciphertext", ""))
    aad = _aad_bytes(context, aad, version)
    # Dispatch on the algorithm tag: messages written before the suite are
    # AES-GCM and stay readable, everything new is XChaCha20-Poly1305.
    if str(envelope.get("alg") or "") == E2EE_ALG and len(nonce) == cryptosuite.NONCE_LEN:
        plaintext = cryptosuite.open_sealed(key, nonce, blob, aad)
    else:
        plaintext = AESGCM(key).decrypt(nonce, blob, aad)
    if plaintext is None:
        raise ValueError("Decryption failed")
    data = json.loads(plaintext.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Encrypted payload is not an object")
    return data
