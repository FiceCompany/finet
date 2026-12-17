"""Regression tests for the hardened Fi.t2t encryption layer.

The first design had four holes this file pins shut:

* the AES-GCM associated data was only the routing context, so a relay could
  change the message id, timestamp, destination or action without breaking
  authentication;
* every packet for a pair used the same static-static X25519 secret, so a
  stolen static private key opened all past traffic;
* a captured packet could be delivered again and again;
* call signalling (SDP and ICE candidates, i.e. addresses) travelled in the
  clear even when both peers already knew each other's keys.

Version 1 envelopes are still accepted so peers that have not upgraded can
still talk; new packets are version 2.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: E402

from finet.core import e2ee as e2ee_mod  # noqa: E402
from finet.core.account import Account  # noqa: E402
from finet.core.e2ee import decrypt_json, encrypt_json, public_key_b64  # noqa: E402
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network.protocols import t2t as t2t_proto  # noqa: E402
from finet.services.t2t_service import T2TService  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


def make_account(name: str):
    seed, salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    account = Account(
        name=name, password_hash="x", password_salt=salt, color="#ffffff",
        n_font="Verdana", m_font="Verdana", nid=generate_nid(seed),
        linklocal=generate_linklocal(seed), identity_salt=salt,
        peer_pub=pub.hex(), peer_priv_enc=priv.hex(), snpid=generate_snpid(seed),
        ecdh_pub=public_key_b64(priv),
    )
    return account, priv


def make_service(account, priv, pins: Path) -> T2TService:
    return T2TService(account, lambda _op: None, None,
                      private_material=priv, key_pins_path=pins)


def legacy_envelope(priv_a, acc_a, acc_b, clear: dict, context: str) -> dict:
    """A version-1 envelope exactly as the previous build produced it."""
    key = e2ee_mod._derive_key(priv_a, acc_b.ecdh_pub, context)
    nonce = os.urandom(12)
    plaintext = json.dumps(clear, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, context.encode("utf-8"))
    return {
        "v": 1,
        "alg": e2ee_mod.E2EE_ALG,
        "from_pub": acc_a.ecdh_pub,
        "nonce": e2ee_mod._b64(nonce),
        "ciphertext": e2ee_mod._b64(ciphertext),
    }


def test_envelope() -> None:
    print("\n-- t2t crypto: envelope --")
    acc_a, priv_a = make_account("CRYPTOA")
    acc_b, priv_b = make_account("CRYPTOB")
    context = "finet.t2t.v1:enet:test"

    one = encrypt_json(priv_a, acc_a.ecdh_pub, acc_b.ecdh_pub,
                       {"text": "hello"}, context, aad=b'{"id":"1"}')
    two = encrypt_json(priv_a, acc_a.ecdh_pub, acc_b.ecdh_pub,
                       {"text": "hello"}, context, aad=b'{"id":"1"}')
    check("new envelopes are version 2", one.get("v") == 2)
    check("every envelope carries an ephemeral key", bool(one.get("eph")))
    check("two encryptions of the same text differ",
          one["eph"] != two["eph"] and one["ciphertext"] != two["ciphertext"])
    check("the recipient decrypts with matching metadata",
          decrypt_json(priv_b, acc_a.ecdh_pub, one, context, aad=b'{"id":"1"}')
          == {"text": "hello"})

    raised = False
    try:
        decrypt_json(priv_b, acc_a.ecdh_pub, one, context, aad=b'{"id":"2"}')
    except Exception:
        raised = True
    check("changed associated data breaks decryption", raised)

    # The old static-static secret is derivable from the sender's private key
    # and the recipient's public key.  It must no longer open a v2 packet.
    old_key = e2ee_mod._derive_key(priv_a, acc_b.ecdh_pub, context)
    v2_aad = e2ee_mod._aad_bytes(context, b'{"id":"1"}', 2)
    raised = False
    try:
        AESGCM(old_key).decrypt(
            e2ee_mod._unb64(one["nonce"]),
            e2ee_mod._unb64(one["ciphertext"]),
            v2_aad,
        )
    except Exception:
        raised = True
    check("the old static-only secret cannot open a v2 packet", raised)


def test_legacy_envelopes_still_load() -> None:
    print("\n-- t2t crypto: version 1 compatibility --")
    acc_a, priv_a = make_account("LEGACYA")
    acc_b, priv_b = make_account("LEGACYB")
    context = "finet.t2t.v1:enet:legacy"
    clear = {"id": "legacy-1", "text": "old peer", "ts": time.time()}
    envelope = legacy_envelope(priv_a, acc_a, acc_b, clear, context)
    try:
        opened = decrypt_json(priv_b, acc_a.ecdh_pub, envelope, context,
                              aad=b'{"id":"ignored-by-v1"}')
    except Exception as exc:  # pragma: no cover - failure detail
        opened = {"error": repr(exc)}
    check("a version 1 envelope still decrypts", opened.get("text") == "old peer", str(opened))


def test_metadata_is_authenticated() -> None:
    print("\n-- t2t crypto: authenticated routing metadata --")
    with tempfile.TemporaryDirectory() as tmp:
        pins_a = Path(tmp) / "a.json"
        pins_b = Path(tmp) / "b.json"
        acc_a, priv_a = make_account("META_A")
        acc_b, priv_b = make_account("META_B")
        svc_a = make_service(acc_a, priv_a, pins_a)
        svc_b = make_service(acc_b, priv_b, pins_b)
        svc_a.remember_profile(acc_b.public_profile())
        svc_b.remember_profile(acc_a.public_profile())

        def sealed_message(text: str = "authentic") -> dict:
            pkt = t2t_proto.make_msg(text, acc_a.public_profile())
            return svc_a.protect_packet(pkt, "enet", acc_b.nid)

        def refused(packet: dict, label: str) -> None:
            # Content that fails to authenticate is dropped outright, so the
            # delivery layer returns nothing at all.  The crypto layer is asked
            # separately why, which keeps the reason under test without ever
            # handing a forged body back to the UI.
            opened = svc_b._decrypt_payload(packet["payload"], packet.get("action", "msg"))
            delivered = svc_b.handle_packet("peer", packet)
            check(label,
                  delivered is None and opened.get("e2ee_status") != "encrypted",
                  str(opened.get("e2ee_error") or opened.get("e2ee_status")))

        original = sealed_message()
        got = svc_b.handle_packet("peer", json.loads(json.dumps(original)))
        check("an untouched packet is accepted",
              bool(got) and got["payload"].get("text") == "authentic")

        tampered = json.loads(json.dumps(original))
        tampered["payload"]["id"] = "another-message"
        refused(tampered, "a changed message id is refused")

        tampered = json.loads(json.dumps(original))
        tampered["payload"]["ts"] = float(tampered["payload"]["ts"]) + 60.0
        refused(tampered, "a changed timestamp is refused")

        tampered = json.loads(json.dumps(original))
        tampered["payload"]["to_nid"] = "SOMEONE-ELSE"
        refused(tampered, "a changed destination is refused")

        tampered = json.loads(json.dumps(original))
        tampered["payload"]["sender"]["nid"] = acc_b.nid
        refused(tampered, "a changed sender identity is refused")

        tampered = json.loads(json.dumps(original))
        tampered["action"] = "call_offer"
        check("a message relabelled as a call is dropped",
              svc_b.handle_packet("peer", tampered) is None)

        # File chunks are bound the same way: a relay that shifts a chunk to a
        # different offset must not be able to corrupt a stored file.
        chunk = t2t_proto.make_file_chunk(
            "file-1", "notes.txt", 0,
            base64.b64encode(b"hello").decode("ascii"), 5, False,
            acc_a.public_profile(),
        )
        chunk_pkt = svc_a.protect_packet(chunk, "enet", acc_b.nid)
        chunk_pkt["payload"]["offset"] = 5
        opened = svc_b._decrypt_payload(chunk_pkt["payload"], "file_chunk")
        check("a changed file offset is refused",
              opened.get("e2ee_status") != "encrypted", str(opened.get("e2ee_error")))

        # Replay: the same captured packet is refused after its first delivery.
        replay = json.loads(json.dumps(original))
        reason = svc_b._decrypt_payload(replay["payload"], "msg").get("e2ee_error")
        again = svc_b.handle_packet("peer", replay)
        check("a replayed packet is refused", again is None and reason == "replay",
              str(reason))

        # A new encryption of the same text is not a replay.
        fresh = sealed_message()
        got = svc_b.handle_packet("peer", fresh)
        check("a freshly encrypted repeat is accepted",
              bool(got) and got["payload"].get("text") == "authentic")

        # Stale and future-dated packets are both outside the window.  The
        # decrypt layer has to be asked before delivery, because delivery
        # records the nonce and a second look would report a replay instead.
        old = t2t_proto.make_msg("authentic", acc_a.public_profile())
        old["payload"]["ts"] = time.time() - 3600
        old_pkt = svc_a.protect_packet(old, "enet", acc_b.nid)
        reason = svc_b._decrypt_payload(old_pkt["payload"], "msg").get("e2ee_error")
        delivered = svc_b.handle_packet("peer", old_pkt)
        check("an old packet is refused", delivered is None and reason == "stale",
              str(reason))

        future = t2t_proto.make_msg("authentic", acc_a.public_profile())
        future["payload"]["ts"] = time.time() + 3600
        future_pkt = svc_a.protect_packet(future, "enet", acc_b.nid)
        reason = svc_b._decrypt_payload(future_pkt["payload"], "msg").get("e2ee_error")
        delivered = svc_b.handle_packet("peer", future_pkt)
        check("a future-dated packet is refused", delivered is None and reason == "stale",
              str(reason))


def test_pins_survive_restart() -> None:
    print("\n-- t2t crypto: persistent trust-on-first-use --")
    with tempfile.TemporaryDirectory() as tmp:
        pins_b = Path(tmp) / "bob.json"
        acc_a, priv_a = make_account("PINA")
        acc_b, priv_b = make_account("PINB")
        bob_one = make_service(acc_b, priv_b, pins_b)
        bob_one.remember_profile(acc_a.public_profile())
        check("the first key is known in this session",
              bob_one.has_key("enet", acc_a.nid))
        stored = json.loads(pins_b.read_text(encoding="utf-8"))
        check("the pin is written to disk",
              stored.get("nid", {}).get(acc_a.nid) == acc_a.ecdh_pub)
        check("the pin file holds no private material",
              priv_a.hex() not in pins_b.read_text(encoding="utf-8"))

        bob_two = make_service(acc_b, priv_b, pins_b)
        check("a restarted service still knows the key",
              bob_two.has_key("enet", acc_a.nid))
        pkt = bob_two.protect_packet(
            t2t_proto.make_msg("after restart", acc_b.public_profile()),
            "enet", acc_a.nid,
        )
        alice = make_service(acc_a, priv_a, Path(tmp) / "alice.json")
        alice.remember_profile(acc_b.public_profile())
        got = alice.handle_packet("peer", pkt)
        check("a message after restart decrypts",
              bool(got) and got["payload"].get("text") == "after restart")

        # A different key for the same nid is refused even after the restart.
        replacement = public_key_b64(os.urandom(32))
        bob_two.remember_profile(dict(acc_a.public_profile(), ecdh_pub=replacement))
        check("a replacement key after restart is ignored",
              bob_two.known_profile("enet", acc_a.nid).get("ecdh_pub") == acc_a.ecdh_pub)


def test_call_signalling_is_sealed() -> None:
    print("\n-- t2t crypto: call signalling --")
    with tempfile.TemporaryDirectory() as tmp:
        acc_a, priv_a = make_account("CALL_A")
        acc_b, priv_b = make_account("CALL_B")
        svc_a = make_service(acc_a, priv_a, Path(tmp) / "a.json")
        svc_b = make_service(acc_b, priv_b, Path(tmp) / "b.json")
        svc_a.remember_profile(acc_b.public_profile())
        svc_b.remember_profile(acc_a.public_profile())

        offer = t2t_proto.make_call_signal(
            "call_offer", sdp="TOP-SECRET-SDP", call_id="call-1",
            sender_profile=acc_a.public_profile(), transport="enet",
        )
        sealed = svc_a.seal_call_signal(offer, "enet", acc_b.nid)
        check("a known peer's offer is encrypted", "e2ee" in sealed["payload"])
        check("the SDP is not visible on the wire",
              "TOP-SECRET-SDP" not in json.dumps(sealed))
        got = svc_b.handle_packet("peer", sealed)
        check("the offer decrypts for the peer",
              bool(got) and got.get("kind") == "call_offer"
              and got["payload"].get("sdp") == "TOP-SECRET-SDP")

        replayed = json.loads(json.dumps(sealed))
        check("a replayed offer is dropped",
              svc_b.handle_packet("peer", replayed) is None)

        clear = t2t_proto.make_call_signal(
            "call_hangup", call_id="call-1",
            sender_profile=acc_a.public_profile(), transport="enet",
        )
        check("cleartext signalling from a known peer is dropped",
              svc_b.handle_packet("peer", clear) is None)

        # All call signalling (including first-contact offers) must be E2EE-sealed;
        # callers queue the call until the X25519 key exchange completes.
        acc_c, priv_c = make_account("CALL_C")
        svc_c = make_service(acc_c, priv_c, Path(tmp) / "c.json")
        first = t2t_proto.make_call_signal(
            "call_offer", sdp="first-contact", call_id="call-2",
            sender_profile=acc_c.public_profile(), transport="enet",
        )
        got = svc_b.handle_packet("peer-c", first)
        check("a first-contact cleartext offer is refused", got is None)
        svc_c.remember_profile(acc_b.public_profile())
        sealed_first = svc_c.seal_call_signal(
            t2t_proto.make_call_signal(
                "call_offer", sdp="sealed-first-contact", call_id="call-2",
                sender_profile=acc_c.public_profile(), transport="enet",
            ),
            "enet",
            acc_b.nid,
        )
        got_sealed = svc_b.handle_packet("peer-c", sealed_first)
        check(
            "a first-contact E2EE offer decrypts once keys are known",
            bool(got_sealed)
            and got_sealed.get("kind") == "call_offer"
            and got_sealed["payload"].get("sdp") == "sealed-first-contact",
        )


def main() -> int:
    test_envelope()
    test_legacy_envelopes_still_load()
    test_metadata_is_authenticated()
    test_pins_survive_restart()
    test_call_signalling_is_sealed()
    print()
    failed = [label for label, passed in checks if not passed]
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    if failed:
        print("FAILED:")
        for label in failed:
            print(f"  - {label}")
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
