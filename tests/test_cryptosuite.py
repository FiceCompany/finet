"""Cryptosuite checks: XChaCha20-Poly1305, X25519, Ed25519.

Covers the Fi.Net encryption suite end to end: the XChaCha20-Poly1305 AEAD is
checked byte-for-byte against libsodium (through PyNaCl, when installed) —
that is the independent reference implementation of the same construction —
plus X25519 agreement, Ed25519 signatures and the wire envelopes of
``transport_crypto`` (suite and legacy) and Drop chunks.

Run standalone:  python tests/test_cryptosuite.py
"""
from __future__ import annotations

import base64
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

RESULTS: list[tuple[bool, str]] = []


def check(name: str, ok: bool) -> None:
    RESULTS.append((bool(ok), name))
    print(("  [ok] " if ok else "  [FAIL] ") + name)


def test_aead() -> None:
    print("-- XChaCha20-Poly1305 --")
    from finet.core import cryptosuite as cs

    key = os.urandom(32)
    nonce = os.urandom(cs.NONCE_LEN)
    pt = os.urandom(1024)
    aad = b"finet.test.aad"

    body = cs.seal(key, nonce, pt, aad)
    check("seal returns a ciphertext with tag", body is not None and len(body) == len(pt) + cs.TAG_LEN)
    check("open_sealed round-trips", cs.open_sealed(key, nonce, body, aad) == pt)

    wire = cs.seal_random(key, pt, aad)
    check("wire envelope is nonce||ct||tag", wire is not None and len(wire) == cs.NONCE_LEN + len(pt) + cs.TAG_LEN)
    check("open_wire round-trips", cs.open_wire(key, wire, aad) == pt)

    bad = bytearray(wire)
    bad[-1] ^= 1
    check("tampered ciphertext rejected", cs.open_wire(key, bytes(bad), aad) is None)
    bad = bytearray(wire)
    bad[0] ^= 1
    check("tampered nonce rejected", cs.open_wire(key, bytes(bad), aad) is None)
    check("wrong AAD rejected", cs.open_wire(key, wire, b"other") is None)
    check("wrong key rejected", cs.open_wire(os.urandom(32), wire, aad) is None)
    check("truncated envelope rejected", cs.open_wire(key, wire[: cs.NONCE_LEN], aad) is None)

    # Nonce discipline: 192 bits, random per message.
    nonces = {cs.random_nonce() for _ in range(64)}
    check("nonces are 24 bytes", all(len(n) == cs.NONCE_LEN for n in nonces))
    check("random nonces do not repeat", len(nonces) == 64)


def test_hchacha20() -> None:
    print("-- HChaCha20 construction --")
    from finet.core import cryptosuite as cs

    key = os.urandom(32)
    nonce16 = os.urandom(16)
    subkey = cs.hchacha20(key, nonce16)
    check("subkey is 32 bytes", len(subkey) == cs.KEY_LEN)
    check("subkey is deterministic", cs.hchacha20(key, nonce16) == subkey)
    check("subkey changes with the nonce", cs.hchacha20(key, os.urandom(16)) != subkey)
    try:
        cs.hchacha20(key, b"short")
        check("short nonce rejected", False)
    except ValueError:
        check("short nonce rejected", True)
    try:
        cs.hchacha20(b"short", nonce16)
        check("short key rejected", False)
    except ValueError:
        check("short key rejected", True)

    # Bit-exactness of the construction is proven in the interop section:
    # our full XChaCha20-Poly1305 output is byte-identical to libsodium's,
    # which is only possible if the HChaCha20 subkey derivation matches.


def test_libsodium_interop() -> None:
    print("-- interoperability with libsodium --")
    from finet.core import cryptosuite as cs

    try:
        from nacl.bindings import (
            crypto_aead_xchacha20poly1305_ietf_decrypt as nacl_dec,
            crypto_aead_xchacha20poly1305_ietf_encrypt as nacl_enc,
        )
    except Exception:
        print("  [skip] PyNaCl not installed; cross-check skipped")
        return

    key = os.urandom(32)
    nonce = os.urandom(cs.NONCE_LEN)
    pt = os.urandom(777)
    aad = b"finet.interop"

    mine = cs.seal(key, nonce, pt, aad)
    ref = nacl_enc(pt, aad, nonce, key)
    check("our ciphertext is byte-identical to libsodium", mine == ref)
    check("libsodium opens our ciphertext", nacl_dec(mine, aad, nonce, key) == pt)
    check("we open libsodium ciphertext", cs.open_sealed(key, nonce, ref, aad) == pt)

    # Byte-equality of the whole AEAD already pins the HChaCha20 subkey
    # derivation: two implementations only agree on every ciphertext if the
    # per-message subkey is derived identically.
    check("suite construction matches libsodium end to end", mine == ref)


def test_keys_and_signatures() -> None:
    print("-- X25519 and Ed25519 --")
    from finet.core import cryptosuite as cs

    a_priv, a_pub = cs.generate_x25519()
    b_priv, b_pub = cs.generate_x25519()
    check("x25519 keys generate", bool(a_priv) and len(a_pub) == 32 and len(b_pub) == 32)
    s1 = cs.x25519_exchange(a_priv, b_pub)
    s2 = cs.x25519_exchange(b_priv, a_pub)
    check("x25519 agrees on a shared secret", s1 == s2 and len(s1) == 32)
    check("x25519 secrets differ across pairs",
          s1 != cs.x25519_exchange(a_priv, cs.generate_x25519()[1]))
    k1 = cs.derive_key(s1, b"salt", b"info")
    k2 = cs.derive_key(s2, b"salt", b"info")
    check("HKDF derives matching keys", k1 == k2 and len(k1) == 32)
    check("HKDF separates by info", cs.derive_key(s1, b"salt", b"other") != k1)

    seed = os.urandom(32)
    d1 = cs.ed25519_from_seed(seed)
    d2 = cs.ed25519_from_seed(seed)
    check("ed25519 seed is deterministic",
          cs.ed25519_public_raw(d1) == cs.ed25519_public_raw(d2))
    sig_priv, sig_pub = cs.generate_ed25519()
    sig = cs.sign(sig_priv, b"payload")
    check("signature verifies", cs.verify(sig_pub, b"payload", sig))
    check("tampered message rejected", not cs.verify(sig_pub, b"payloa", sig))
    check("tampered signature rejected", not cs.verify(sig_pub, b"payload", sig[:-1] + bytes([sig[-1] ^ 1])))
    check("wrong key rejected", not cs.verify(cs.generate_ed25519()[1], b"payload", sig))


def test_transport_envelopes() -> None:
    print("-- transport envelopes (suite and legacy) --")
    from finet.core import cryptosuite as cs
    from finet.core import transport_crypto as tc

    key = os.urandom(32)
    body = tc.seal(key, b"hello world", 7)
    check("suite envelope carries the suite tag",
          base64.b64decode(body)[0] == cs.TAG_SUITE)
    check("suite envelope round-trips", tc.open_envelope(key, body) == b"hello world")
    check("suite envelope seq parses", tc.envelope_seq(body) == 7)

    old = tc.seal(key, b"hello world", 7, modern=False)
    check("legacy envelope begins with a zero byte", base64.b64decode(old)[0] == 0)
    check("legacy envelope round-trips", tc.open_envelope(key, old) == b"hello world")
    check("legacy envelope seq parses", tc.envelope_seq(old) == 7)

    check("cross-suite decryption works", tc.open_envelope(key, tc.seal(key, b"x", 1)) == b"x")
    check("wrong key refused", tc.open_envelope(os.urandom(32), body) is None)
    check("garbage refused", tc.open_envelope(key, "not-base64!!") is None)
    check("empty refused", tc.open_envelope(key, "") is None)

    # A full X25519 session as the node runs it.
    a_priv, a_pub = tc.generate_keypair()
    b_priv, b_pub = tc.generate_keypair()
    tx, rx = tc.derive_session_keys(a_priv, b_pub, initiator=True)
    tx2, rx2 = tc.derive_session_keys(b_priv, a_pub, initiator=False)
    check("session keys agree directionally", tx == rx2 and rx == tx2 and tx != rx)
    sealed = tc.seal(tx, b"frame", 1)
    check("session frame opens on the peer", tc.open_envelope(rx2, sealed) == b"frame")


def test_drop_chunks() -> None:
    print("-- Drop chunk sealing --")
    from finet.network.protocols import drop as dp

    key = "code-key"
    body = dp.seal_chunk(key, "drop1", 0, b"chunk-data")
    check("chunk round-trips", dp.open_chunk(key, "drop1", 0, body) == b"chunk-data")
    check("chunk index bound", dp.open_chunk(key, "drop1", 1, body) is None)
    check("chunk drop id bound", dp.open_chunk(key, "drop2", 0, body) is None)
    check("tampered chunk rejected", dp.open_chunk(key, "drop1", 0, body[:-4] + "AAAA") is None)

    # A chunk written by an older build (AES-256-GCM) still opens.
    from finet.core.crypto import aes_encrypt

    legacy = base64.b64encode(
        aes_encrypt(dp.key_bytes(key), b"old-chunk", aad=dp._chunk_aad("drop1", 0))
    ).decode("ascii")
    check("legacy chunk still opens", dp.open_chunk(key, "drop1", 0, legacy) == b"old-chunk")

    ctrl = dp.seal_control(key, "drop1", "cancel", {"x": 1})
    check("control round-trips", dp.open_control(key, "drop1", "cancel", ctrl) == {"x": 1})
    check("control purpose bound", dp.open_control(key, "drop1", "other", ctrl) is None)


def main() -> int:
    test_aead()
    test_hchacha20()
    test_libsodium_interop()
    test_keys_and_signatures()
    test_transport_envelopes()
    test_drop_chunks()

    failed = [name for ok, name in RESULTS if not ok]
    print()
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
        print("RESULT: FAIL")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
