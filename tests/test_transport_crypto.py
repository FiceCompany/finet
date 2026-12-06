"""Opportunistic transport encryption for the mesh.

Without this, every packet on the wire is readable by anybody on the path.  The
envelope is negotiated in the handshake and is backward compatible: a peer that
does not advertise a key keeps speaking plaintext.
"""
import asyncio
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core import transport_crypto as tc  # noqa: E402
from finet.network.node import PeerConnection  # noqa: E402


def check(cond: bool, msg: str) -> None:
    print(("PASS" if cond else "FAIL"), "-", msg)
    if not cond:
        check.failed += 1


check.failed = 0


class _FakeWriter:
    def __init__(self):
        self.data = b""

    def write(self, chunk):
        self.data += chunk

    async def drain(self):
        return None

    def close(self):
        pass


def test_key_agreement() -> None:
    print("\n-- transport crypto: key agreement --")
    if not tc.AVAILABLE:
        check(False, "cryptography is available")
        return
    priv_a, pub_a = tc.generate_keypair()
    priv_b, pub_b = tc.generate_keypair()
    check(bool(pub_a) and bool(pub_b), "both nodes produce a public key")
    check(pub_a != pub_b, "the keys are ephemeral (different per node)")

    # A dials B, so A is the initiator.
    ka = tc.derive_session_keys(priv_a, pub_b, initiator=True)
    kb = tc.derive_session_keys(priv_b, pub_a, initiator=False)
    check(ka is not None and kb is not None, "both sides derive session keys")
    check(ka[0] == kb[1], "A's send key is B's receive key")
    check(ka[1] == kb[0], "A's receive key is B's send key")


def test_round_trip() -> None:
    print("\n-- transport crypto: envelope --")
    priv_a, pub_a = tc.generate_keypair()
    priv_b, pub_b = tc.generate_keypair()
    # A dials B: each side combines its own private key with the *other* public.
    ka = tc.derive_session_keys(priv_a, pub_b, initiator=True)
    kb = tc.derive_session_keys(priv_b, pub_a, initiator=False)
    packet = {"action": "msg", "payload": {"body": "secret message"}}
    blob = tc.seal(ka[0], json.dumps(packet).encode("utf-8"), 1)
    check(blob is not None, "a packet seals into an envelope")
    check(isinstance(blob, str) and "secret" not in blob,
          "the plaintext is not visible in the envelope")
    # Different sequence numbers must produce different ciphertexts.
    check(tc.seal(ka[0], json.dumps(packet).encode("utf-8"), 2) != blob,
          "a repeated packet does not produce an identical frame")
    # The other direction must not be able to read it (reflection).
    check(tc.open_envelope(kb[1], blob) is not None, "the peer can read the frame")
    check(tc.open_envelope(ka[1], blob) is None, "the wrong direction cannot read it")
    check(tc.open_envelope(ka[0], "!!!not base64!!!") is None, "garbage is rejected")


def test_hello_compatibility() -> None:
    """A 1.3 hello must satisfy both its own and the 1.2.5 signature form."""
    print("\n-- transport crypto: 1.2.5 hello compatibility --")
    private, public = tc.signing_keypair(b"compat-test-secret")
    check(private is not None and bool(public), "the test identity is usable")
    if private is None:
        return
    payload = {
        "peer_id": "peer-a",
        "nid": "A" * 64,
        "enc": "enc-public",
        "enc_eph": "eph-public",
        "port": 9400,
        "ts": 1.0,
        "nonce": "n",
        "sign_pub": public,
        "profile": {"nid": "A" * 64, "name": "A"},
    }
    legacy = tc.sign_hello(private, payload, legacy=True)
    current = tc.sign_hello(private, payload)
    check(bool(legacy) and bool(current), "both signatures are produced")
    check(tc.verify_hello(payload, legacy, public), "a 1.2.5 verifier accepts the legacy form")
    check(
        tc.verify_hello(payload, current, public, allow_legacy=False),
        "the strict verifier accepts the current form",
    )
    check(
        not tc.verify_hello(payload, legacy, public, allow_legacy=False),
        "the ephemeral-key signature is not accepted from the legacy form",
    )

    old_payload = {key: value for key, value in payload.items() if key != "enc_eph"}
    old_sig = tc.sign_hello(private, old_payload, legacy=True)
    check(
        tc.verify_hello(old_payload, old_sig, public),
        "a 1.2.5 hello without an ephemeral key still verifies",
    )

    swapped = dict(payload, enc_eph="attacker-key")
    check(
        tc.verify_hello(swapped, legacy, public),
        "the legacy signature still verifies when read leniently",
    )
    check(
        not tc.verify_hello(swapped, current, public, allow_legacy=False),
        "but swapping the ephemeral key breaks the strict signature",
    )


def test_connection_enforcement() -> None:
    """A negotiated link must refuse plaintext, and pass it through otherwise."""
    print("\n-- transport crypto: link enforcement --")
    conn = PeerConnection("P1", None, _FakeWriter())
    plain = {"action": "msg", "payload": {}}
    check(conn.encrypted is False, "a link without keys is not encrypted")
    check(conn.decrypt_packet(plain) == plain, "plaintext passes through unencrypted")

    priv_a, pub_a = tc.generate_keypair()
    kb = tc.derive_session_keys(priv_a, pub_a, initiator=False)
    conn.enc_send_key, conn.enc_recv_key = kb
    check(conn.encrypted is True, "negotiated keys make the link encrypted")
    # A downgrade attempt: an unencrypted frame on an encrypted link.
    check(conn.decrypt_packet({"action": "msg"}) is None,
          "an unencrypted frame on an encrypted link is dropped")
    # A genuine frame is accepted.
    blob = tc.seal(kb[1], json.dumps(plain).encode("utf-8"), 1)
    check(conn.decrypt_packet({tc.ENVELOPE_KEY: blob}) == plain,
          "a genuine encrypted frame is accepted")


def main() -> int:
    test_key_agreement()
    test_round_trip()
    test_hello_compatibility()
    test_connection_enforcement()
    print(f"\nTransport crypto checks: {'ALL PASS' if check.failed == 0 else str(check.failed) + ' FAILED'}")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
