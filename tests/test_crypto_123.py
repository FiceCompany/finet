"""Encryption fixes shipped with 1.2.3.

Three holes this suite pins shut:

* a crafted ``.fdbt`` could ask for an enormous scrypt cost and freeze the app
  before the password was even checked, so KDF parameters are bounded;
* transport trust-on-first-use pins (signing keys and "this peer speaks
  encrypted") lived only in memory, so restarting the app re-opened the door a
  peer's changed key had just been refused at;
* a t2t presence profile could name anybody's nID and hand out the attacker's
  X25519 key, redirecting that person's private messages.  The published key is
  now signed with the identity key, and the signature must match the key the
  transport pinned for the same nID.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

import finet.core.account as account_mod  # noqa: E402

account_mod.USERS_DIR = Path(tempfile.mkdtemp(prefix="finet-crypto123-users-"))

from finet.core import transport_crypto as tcrypto  # noqa: E402
from finet.core.account import (  # noqa: E402
    Account,
    clean_app_icon,
    clean_sound_name,
    ecdh_canonical,
    login_account,
    register_account,
)
from finet.core.crypto import (  # noqa: E402
    derive_account_keys_v3,
    parse_account_kdf_parameters,
)
from finet.core.e2ee import public_key_b64  # noqa: E402
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network.node import FinetNode  # noqa: E402
from finet.services.t2t_service import T2TService  # noqa: E402

checks: list[tuple[str, bool]] = []
_seq = 0


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


def make_account(name: str = "peer") -> tuple[Account, bytes]:
    global _seq
    _seq += 1
    seed, salt = generate_identity_seed(f"{name}{_seq}", "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    return (
        Account(
            name=f"{name}{_seq}", password_hash="x", password_salt=salt,
            color="#ffffff", n_font="Verdana", m_font="Verdana",
            nid=generate_nid(seed), linklocal=generate_linklocal(seed),
            identity_salt=salt, peer_pub=pub.hex(), peer_priv_enc=priv.hex(),
            snpid=generate_snpid(seed), ecdh_pub=public_key_b64(priv),
        ),
        priv,
    )


# ── KDF bounds ──────────────────────────────────────────────────────────────
def test_kdf_bounds() -> None:
    print("\n-- scrypt parameters from an untrusted file --")
    check("the shipped parameters are accepted",
          parse_account_kdf_parameters("32768,8,1") == (32768, 8, 1))
    for raw, why in (
        ("2097152,8,1", "n above the cap"),
        ("32768,64,1", "an absurd r"),
        ("32768,8,32", "an absurd p"),
        ("30000,8,1", "n that is not a power of two"),
        ("512,8,1", "n below the floor"),
        ("32768,8", "a truncated value"),
    ):
        try:
            parse_account_kdf_parameters(raw)
            rejected = False
        except ValueError:
            rejected = True
        check(f"rejected: {why}", rejected, raw)
    try:
        derive_account_keys_v3("pw", b"\x00" * 16, n=1 << 21, r=8, p=1)
        rejected = False
    except ValueError:
        rejected = True
    check("derivation refuses an oversized n before running scrypt", rejected)


# ── transport pins survive a restart ────────────────────────────────────────
def test_transport_pins_persist() -> None:
    print("\n-- transport trust pins --")
    account, _priv = make_account("pins")
    first = FinetNode(account)
    first._pin_sign_key("nid-alice", "sign-key-alice")
    first._peer_sign_keys["peer-9"] = "sign-key-9"
    first._enc_peers.add("peer-encrypted")
    first._mark_pins_dirty()
    first._save_transport_pins(force=True)
    check("the pin file is written", first._pins_path.is_file(), str(first._pins_path))

    stored = json.loads(first._pins_path.read_text(encoding="utf-8"))
    check("the nID pin is on disk", stored.get("nids", {}).get("nid-alice") == "sign-key-alice")
    check("the peer pin is on disk", stored.get("peers", {}).get("peer-9") == "sign-key-9")
    check("the encrypted-peer set is on disk", "peer-encrypted" in stored.get("encrypted", []))

    second = FinetNode(account)
    check("the nID pin comes back after a restart",
          second.sign_pin("nid-alice") == "sign-key-alice")
    check("the peer pin comes back after a restart",
          second._peer_sign_keys.get("peer-9") == "sign-key-9")
    check("so does the downgrade guard",
          "peer-encrypted" in second._enc_peers)

    second._pins_path.write_text("{not json", encoding="utf-8")
    try:
        third = FinetNode(account)
        survived = True
    except Exception:
        survived = False
    check("a damaged pin file does not stop the node", survived)
    if survived:
        check("a damaged pin file pins nothing", third.sign_pin("nid-alice") == "")


# ── signed t2t key binding ──────────────────────────────────────────────────
def _signed_profile(account: Account, priv: bytes, ecdh_pub: str = "") -> dict:
    private, sign_pub = tcrypto.signing_keypair(priv)
    published = ecdh_pub or account.ecdh_pub
    return {
        "nid": account.nid,
        "linklocal": account.linklocal,
        "ecdh_pub": published,
        "sign_pub": sign_pub,
        "ecdh_sig": tcrypto.sign_bytes(
            private, ecdh_canonical(account.nid, published)
        ),
    }


def test_t2t_key_binding(tmp: Path) -> None:
    print("\n-- a published t2t key is bound to the nID --")
    local, local_priv = make_account("local")
    remote, remote_priv = make_account("remote")
    profile = _signed_profile(remote, remote_priv)

    def service(lookup=None, pins: str = "pins") -> T2TService:
        return T2TService(
            local, lambda _op: None, None, private_material=local_priv,
            key_pins_path=tmp / f"{pins}.json", sign_pin_lookup=lookup,
        )

    svc = service()
    svc.remember_profile(dict(profile))
    known = svc.known_profile("enet", remote.nid)
    check("a correctly signed key is accepted", known.get("ecdh_pub") == remote.ecdh_pub)
    check("its signature is kept", bool(known.get("ecdh_sig") and known.get("sign_pub")))

    tampered = dict(profile)
    tampered["ecdh_pub"] = public_key_b64(b"\x01" * 32)
    svc_bad = service(pins="tampered")
    svc_bad.remember_profile(tampered)
    check("a key swapped under the signature is refused",
          svc_bad.known_profile("enet", remote.nid).get("ecdh_pub") != tampered["ecdh_pub"])

    svc_pin = service(lookup=lambda nid: "a-different-identity-key", pins="unpinned")
    svc_pin.remember_profile(dict(profile))
    check("a signature from an unpinned identity is refused",
          not svc_pin.known_profile("enet", remote.nid).get("ecdh_pub"))

    svc_ok = service(lookup=lambda nid: profile["sign_pub"], pins="matched")
    svc_ok.remember_profile(dict(profile))
    check("a signature from the transport-pinned identity is accepted",
          svc_ok.known_profile("enet", remote.nid).get("ecdh_pub") == remote.ecdh_pub)

    legacy = {"nid": remote.nid, "linklocal": remote.linklocal,
              "ecdh_pub": remote.ecdh_pub}
    svc_legacy = service(pins="legacy")
    svc_legacy.remember_profile(legacy)
    check("an unsigned profile from an older build still works",
          svc_legacy.known_profile("enet", remote.nid).get("ecdh_pub") == remote.ecdh_pub)

    half = dict(legacy, sign_pub=profile["sign_pub"])
    svc_half = service(pins="half")
    svc_half.remember_profile(half)
    check("half a binding is treated as forged",
          not svc_half.known_profile("enet", remote.nid).get("ecdh_pub"))


# ── the account publishes its binding ───────────────────────────────────────
def test_account_publishes_binding() -> None:
    print("\n-- account key binding --")
    account = register_account("binding", "pw", "#88aaff", "Verdana", "Verdana")
    check("registration signs the t2t key",
          bool(account.ecdh_sig and account.sign_pub))
    check("the signature verifies against the nID",
          tcrypto.verify_bytes(
              ecdh_canonical(account.nid, account.ecdh_pub),
              account.ecdh_sig,
              account.sign_pub,
          ))
    profile = account.public_profile()
    check("the public profile carries the binding",
          bool(profile.get("ecdh_sig") and profile.get("sign_pub")))

    again = login_account(account_mod.account_path(account.name), "pw")
    check("the binding survives a save and login",
          bool(again.ecdh_sig) and tcrypto.verify_bytes(
              ecdh_canonical(again.nid, again.ecdh_pub),
              again.ecdh_sig,
              again.sign_pub,
          ))


# ── filenames from settings cannot escape their folders ─────────────────────
def test_setting_names_are_bare() -> None:
    print("\n-- stored sound and icon names --")
    check("a plain sound name passes", clean_sound_name("reg-notif-sound.ogg") == "reg-notif-sound.ogg")
    check("a path is rejected", clean_sound_name("../../evil.ogg") == "")
    check("a bare folder reference is rejected", clean_sound_name("..") == "")
    check("an icon outside the catalogue is rejected", clean_app_icon("missing.png") == "")
    check("an icon path is rejected", clean_app_icon("custom:../evil.png") == "")
    check("a wrong extension is rejected", clean_app_icon("custom:evil.exe") == "")


def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        test_kdf_bounds()
        test_transport_pins_persist()
        test_t2t_key_binding(tmp)
        test_account_publishes_binding()
        test_setting_names_are_bare()
    failed = sum(1 for _, ok in checks if not ok)
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    print(f"RESULT: {'FAIL' if failed else 'PASS'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
