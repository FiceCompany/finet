"""#84 — one account, many devices: the signed device table.

The mesh must stay usable by a future Fi.Net Android client, so the pairing
payload is plain JSON/base64url and every field a certificate covers is named
explicitly.  These tests pin three properties that are easy to break later:

* a certificate is trusted only when the account master key signed it;
* a revoked device cannot be re-added by replaying its certificate;
* device rows and this installation's own device key survive a save/login.
"""
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import finet.core.account as account_mod  # noqa: E402
from finet.core import devices_mesh, transport_crypto  # noqa: E402

account_mod.USERS_DIR = Path(tempfile.mkdtemp(prefix="finet-mesh-users-"))

_SEQ = 0


def check(label: str, passed: bool, detail: str = "") -> None:
    suffix = f"  ({detail})" if detail else ""
    print(("PASS" if passed else "FAIL"), "-", label + suffix)
    if not passed:
        check.failed += 1


check.failed = 0  # type: ignore[attr-defined]


def account(name: str = "mesh"):
    global _SEQ
    _SEQ += 1
    return account_mod.register_account(
        f"{name}{_SEQ}", "pw", "#88aaff", "Verdana", "Verdana"
    )


def other_device(name: str = "Pixel"):
    seed = os.urandom(32)
    private, public = transport_crypto.signing_keypair(seed)
    request = devices_mesh.build_pair_request(name, "android", public)
    return private, public, request


def main() -> int:
    acct = account()

    # ── registration mints a per-installation key ───────────────────────────
    check("registration stamps a device id", bool(acct.device_id))
    check("registration stores a device public key", bool(acct.device_pub))
    private, public = account_mod.device_private_key(acct, "pw")
    check("device private key unlocks", private is not None and public == acct.device_pub)
    own_row = devices_mesh.find_device(acct, acct.device_id)
    check("registration signs this device's own row",
          bool(own_row) and devices_mesh.verify_standalone(devices_mesh.own_certificate(acct)))

    # ── request -> certificate roundtrip ────────────────────────────────────
    phone_private, phone_public, request = other_device()
    master_private, master_public = devices_mesh.master_keypair(acct, "pw")
    check("master keypair derives", master_private is not None and master_public == acct.sign_pub)
    cert = devices_mesh.build_certificate(request, acct.nid, master_private, master_public)
    check("certificate is built", cert is not None)
    check("certificate verifies standalone", devices_mesh.verify_standalone(cert))
    check("certificate verifies against account key",
          devices_mesh.verify_certificate(cert, acct.sign_pub))
    check("certificate names the requested device",
          cert["device_id"] == request["device_id"] and cert["pub"] == phone_public)
    check("certificate is fresh", devices_mesh.certificate_is_fresh(cert))

    ok, reason = devices_mesh.add_device(acct, cert)
    check("verified certificate is added", ok and reason == "ok", reason)
    check("device table has the phone",
          any(row.get("device_id") == request["device_id"] for row in acct.devices))
    active = devices_mesh.active_devices(acct)
    check("active device list has this device and the phone",
          len(active) == 2 and any(row.get("device_id") == acct.device_id for row in active),
          str(len(active)))

    # ── tampering and impersonation ─────────────────────────────────────────
    forged = dict(cert, device_name="Attacker")
    check("tampered certificate is rejected", not devices_mesh.verify_standalone(forged))
    check("tampered certificate is not added",
          devices_mesh.add_device(acct, forged)[0] is False)

    foreign = account()
    foreign_private, foreign_public = devices_mesh.master_keypair(foreign, "pw")
    # Signed by the *other* account's key, but claiming this account's nid:
    # the signature verifies, so the nid check is what must reject it.
    cross_signed = devices_mesh.build_certificate(
        request, acct.nid, foreign_private, foreign_public
    )
    check("certificate of another account is refused",
          devices_mesh.add_device(foreign, cross_signed) == (False, "wrong-account"))

    unsigned = dict(cert)
    unsigned.pop("sig", None)
    check("unsigned certificate is refused", not devices_mesh.verify_standalone(unsigned))

    # ── a pairing certificate is short-lived ────────────────────────────────
    _tablet_private, _tablet_public, tablet_request = other_device("Tablet")
    stale = devices_mesh.build_certificate(
        tablet_request, acct.nid, master_private, master_public
    )
    check("a current certificate can be aged", stale is not None)
    stale["issued"] = int(time.time()) - devices_mesh.PAIR_TTL_SECONDS - 60
    stale["sig"] = transport_crypto.sign_bytes(
        master_private, devices_mesh.canonical(stale)
    )
    check("the aged certificate still has a valid signature",
          devices_mesh.verify_standalone(stale))
    check("a stale pairing certificate is refused",
          devices_mesh.add_device(acct, stale) == (False, "stale-certificate"))
    check("the stale certificate did not add the device",
          devices_mesh.find_device(acct, tablet_request["device_id"]) is None)

    # ── revoke is sticky ────────────────────────────────────────────────────
    check("revoke finds the row", devices_mesh.revoke_device(acct, request["device_id"]))
    check("revoked device is not active",
          all(row["device_id"] != request["device_id"] for row in devices_mesh.active_devices(acct)))
    again, why = devices_mesh.add_device(acct, cert)
    check("replayed certificate cannot revive a revoked device",
          again is False and why == "revoked", why)

    # ── codes are URL-safe and round-trip ──────────────────────────────────
    code = devices_mesh.pairing_code(cert)
    url = devices_mesh.pairing_url(cert)
    check("pairing code has the short prefix", code.startswith(devices_mesh.PAIR_PREFIX))
    check("pairing URL has the link prefix", url.startswith(devices_mesh.PAIR_URL_PREFIX))
    check("pairing code round-trips", devices_mesh.parse_pairing_code(code) == devices_mesh.parse_pairing_code(url))
    check("garbage is not a pairing code", devices_mesh.parse_pairing_code("hello") is None)

    # ── wire format stays platform-neutral ─────────────────────────────────
    payload = devices_mesh.pair_request(acct, "pw")
    check("own request carries this device", payload["device_id"] == acct.device_id)
    check("request only contains JSON primitives", all(
        isinstance(value, (str, int, float, bool, type(None))) for value in payload.values()
    ))
    check("platform token is stable", devices_mesh.current_platform() in
          {"windows", "macos", "linux", "android", "ios", "unknown"})

    # ── persistence across save/login ──────────────────────────────────────
    path = account_mod.account_path(acct.name)
    account_mod.update_mutable_profile(acct, "pw", devices=acct.devices)
    loaded = account_mod.login_account(path, "pw")
    # Login backfills this installation's own signed row, so the foreign
    # (revoked) row and the local one are both present after the reload.
    check("device rows survive a save/login", len(loaded.devices) == 2,
          str(len(loaded.devices)))
    check("revocation survives a save/login",
          any(row.get("revoked") is True for row in loaded.devices))
    check("login adds this installation's signed row",
          any(row.get("device_id") == loaded.device_id and row.get("sig")
              for row in loaded.devices))
    check("device id survives a save/login", loaded.device_id == acct.device_id)
    loaded_private, loaded_public = account_mod.device_private_key(loaded, "pw")
    check("device key survives a save/login",
          loaded_private is not None and loaded_public == acct.device_pub)

    # ── own certificate is reconstructable for presence/sync ───────────────
    own = devices_mesh.build_certificate(
        devices_mesh.pair_request(acct, "pw"), acct.nid, master_private, master_public
    )
    devices_mesh.add_device(acct, own)
    check("own certificate is stored", devices_mesh.own_certificate(acct) is not None)
    check("own certificate verifies", devices_mesh.verify_standalone(devices_mesh.own_certificate(acct)))

    # ── UI smoke ───────────────────────────────────────────────────────────
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv)
    from finet.ui.account_devices import AccountDevicesBox, DevicePairingDialog

    box = AccountDevicesBox(acct, "pw")
    check("device box lists the current device", box.list.count() >= 1)
    dialog = DevicePairingDialog(acct, "pw")
    check("pairing dialog accepts the entering device's login key",
          "finet:login-request:" in dialog.request_input.placeholderText())
    check("answer copying is disabled until a request is approved",
          not dialog.btn_copy.isEnabled())
    dialog.deleteLater()
    box.deleteLater()
    app.processEvents()

    print(f"\n{check.failed} failure(s)")
    return 1 if check.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
