"""Account license keys: move an account between devices, refresh an existing one.

A key is the encrypted ``.fdbt`` in a copy-paste wrapper.  These checks pin the
promises the login panel relies on:

* a key round-trips through the ``finet:license:`` and ``finet://license/``
  forms, ignores chat line breaks, and refuses corruption;
* installing on a **fresh** device keeps the account identity but mints a new
  device id/key and signs that device's own certificate;
* installing on a **known** device refreshes profile/device data from the key
  while preserving machine-local settings and this device's identity;
* wrong password, a damaged key, and a name that belongs to another account
  are refused with stable codes rather than half-written files.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_account_license.py
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import finet.core.account as account_mod  # noqa: E402
from finet.core import account_license, devices_mesh  # noqa: E402

checks = 0
failed = 0


def check(cond: bool, label: str, detail: str = "") -> bool:
    global checks, failed
    checks += 1
    if cond:
        print(f"  [ok] {label}")
    else:
        failed += 1
        print(f"  [FAIL] {label}{(' :: ' + detail) if detail else ''}")
    return bool(cond)


def error_code(fn, *args, **kwargs) -> str:
    try:
        fn(*args, **kwargs)
    except account_license.LicenseError as exc:
        return exc.code
    except Exception as exc:  # noqa: BLE001 - an unexpected type is a failure
        return f"unexpected:{type(exc).__name__}"
    return ""


def use_dir(path: Path) -> None:
    """Point account storage at another folder, like another machine."""
    account_mod.USERS_DIR = path
    path.mkdir(parents=True, exist_ok=True)


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="finet-license-test-"))
    device_a = root / "device-a"
    device_b = root / "device-b"
    device_c = root / "device-c"
    use_dir(device_a)

    source = account_mod.register_account("licence", "secret", "#88aaff", "Verdana", "Verdana")
    account_mod.update_mutable_profile(
        source, "secret", status="on-a", description="made on A", camera_device=2
    )
    source_path = account_mod.account_path(source.name)

    print("export")
    check(error_code(account_license.export_from_file, source_path, "nope") ==
          "license-wrong-password", "a wrong password cannot export a key")
    code = account_license.export_from_file(source_path, "secret")
    check(code.startswith(account_license.LICENSE_PREFIX), "the key has the license prefix")
    bundle = account_license.parse_license(code)
    check(bundle["data"] == source_path.read_bytes(), "the key carries the exact .fdbt bytes")

    url = "finet://license/" + code[len(account_license.LICENSE_PREFIX):]
    check(account_license.parse_license(url)["data"] == bundle["data"],
          "the link form carries the same account")
    wrapped = code[:40] + "\n  " + code[40:]
    check(account_license.parse_license(wrapped)["data"] == bundle["data"],
          "line breaks from a chat client are ignored")
    damaged = code[:-6] + "AAAAAA"
    check(error_code(account_license.parse_license, damaged) == "license-invalid",
          "a corrupted key is refused")
    check(error_code(account_license.parse_license, "hello") == "license-invalid",
          "a random string is refused")
    tampered = bundle["data"][:-8] + b"\x00" * 8
    forged = account_license.license_code(tampered)
    check(error_code(account_license.parse_license, forged) == "" and
          account_license.parse_license(forged)["data"] == tampered,
          "a recomputed checksum is a valid (different) container")

    print("new device")
    use_dir(device_b)
    check(error_code(account_license.install, code, "wrong") == "license-wrong-password",
          "installation needs the right password")
    account, path, updated = account_license.install(code, "secret")
    check(not updated, "a fresh device reports an install, not an update")
    check(account.nid == source.nid, "the account identity is preserved")
    check(account.name == source.name and account.status == "on-a",
          "profile data arrives with the account")
    check(account.device_id and account.device_id != source.device_id,
          "the new device gets its own id", f"{account.device_id} vs {source.device_id}")
    check(bool(account.device_pub), "the new device mints its own key")
    own_private, own_public = account_mod.device_private_key(account, "secret")
    check(own_private is not None and own_public == account.device_pub,
          "the new device key unlocks")
    row = devices_mesh.find_device(account, account.device_id)
    check(row is not None, "the new device appears in the device table")
    own_cert = devices_mesh.own_certificate(account)
    check(bool(own_cert) and devices_mesh.verify_standalone(own_cert),
          "this device's row is signed by the account master key")
    check(path == account_mod.account_path(source.name), "the account is saved under its name")
    reloaded = account_mod.login_account(path, "secret")
    check(reloaded.nid == source.nid and reloaded.device_id == account.device_id,
          "the installed account logs in again")

    print("update from another device")
    use_dir(device_a)
    source = account_mod.login_account(source_path, "secret")
    account_mod.update_mutable_profile(source, "secret", status="from-a", description="new")
    # A paired phone appears in the source's table; the update must carry it.
    import secrets as _secrets
    from finet.core import transport_crypto

    phone_seed = _secrets.token_bytes(32)
    phone_private, phone_public = transport_crypto.signing_keypair(phone_seed)
    request = devices_mesh.build_pair_request("Pixel", "android", phone_public)
    master_private, master_public = devices_mesh.master_keypair(source, "secret")
    phone_cert = devices_mesh.build_certificate(
        request, source.nid, master_private, master_public
    )
    devices_mesh.add_device(source, phone_cert)
    account_mod.update_mutable_profile(source, "secret", devices=source.devices)
    fresh_code = account_license.export_from_file(source_path, "secret")

    use_dir(device_b)
    target = account_mod.login_account(account_mod.account_path(source.name), "secret")
    local_device_id = target.device_id
    account_mod.update_mutable_profile(
        target, "secret", downloads_dir="D:/only-here", camera_device=1
    )
    target, path, updated = account_license.install(fresh_code, "secret")
    check(updated, "the known device reports an update")
    check(target.status == "from-a" and target.description == "new",
          "changes made on the other device appear here")
    check(target.device_id == local_device_id,
          "an update keeps this installation's device id")
    check(target.downloads_dir == "D:/only-here" and target.camera_device == 1,
          "machine-local settings are not replaced")
    check(any(row.get("device_id") == request["device_id"] for row in target.devices),
          "the other device's pairing row arrives with the update")
    check(devices_mesh.find_device(target, local_device_id) is not None,
          "this device keeps its own row")

    print("refusals")
    use_dir(device_c)
    other = account_mod.register_account("licence", "other-pw", "#ff0000", "Verdana", "Verdana")
    check(other.nid != source.nid, "the fixture is a different account with the same name")
    check(error_code(account_license.install, code, "secret") == "license-name-taken",
          "a key never overwrites another account with the same nickname")
    check(account_mod.account_path(other.name).exists(),
          "the existing account file is left in place")

    print("tamper")
    use_dir(device_b)
    corrupt = account_license.parse_license(code)
    corrupt["data"] = corrupt["data"][:64]
    check(error_code(account_license.install,
                     account_license.license_code(corrupt["data"]), "secret")
          == "license-wrong-password", "a truncated container cannot be installed")

    print("login handshake and panels")
    from unittest.mock import patch
    from PyQt6.QtWidgets import QApplication, QInputDialog, QMessageBox, QTabWidget
    from PyQt6.QtTest import QTest
    from PyQt6.QtCore import Qt
    from finet.ui.auth import AuthUI
    from finet.ui.account_devices import AccountDevicesBox, DevicePairingDialog
    from finet.ui.i18n import T

    app = QApplication.instance() or QApplication([])
    use_dir(root / "device-d")
    check(error_code(account_license.pending_login_request) == "login-request-required",
          "there is no pending request before the copy action")
    captured = []
    with patch.object(QMessageBox, "information"), \
            patch.object(QMessageBox, "warning") as warning, \
            patch.object(QMessageBox, "critical") as critical, \
            patch.object(QInputDialog, "getText", return_value=("secret", True)) as password:
        auth = AuthUI()
        auth.show()
        app.processEvents()
        QTest.mouseClick(auth.btn_license_copy, Qt.MouseButton.LeftButton)
        request_code = app.clipboard().text()
        login_request = account_license.parse_login_request(request_code)
        check(request_code.startswith(account_license.LOGIN_REQUEST_PREFIX),
              "copy login key works without an account file or password")
        check(password.call_count == 0, "request creation does not ask for a password")
        check(account_license.pending_login_request()["id"] == login_request["id"],
              "the pending request is saved locally")
        QTest.mouseClick(auth.btn_license_copy, Qt.MouseButton.LeftButton)
        check(app.clipboard().text() == request_code, "copy again keeps the pending request")
        auth.close()
        auth.deleteLater()
        auth = AuthUI()
        auth.authenticated.connect(lambda acct, pw: captured.append((acct, pw)))
        auth.show()
        app.processEvents()

        use_dir(device_a)
        signed = account_mod.login_account(source_path, "secret")
        box = AccountDevicesBox(signed, "secret")
        dialog = DevicePairingDialog(signed, "secret")
        dialog.show()
        app.processEvents()
        check(not dialog.findChildren(QTabWidget), "signed-in device has no new-device tab")
        check("1." in box.license_note.text() and "3." in auth.license_note.text(),
              "both sides have step-by-step instructions")
        app.clipboard().setText(request_code)
        QTest.mouseClick(dialog.btn_paste, Qt.MouseButton.LeftButton)
        QTest.mouseClick(dialog.btn_answer, Qt.MouseButton.LeftButton)
        QTest.mouseClick(dialog.btn_copy, Qt.MouseButton.LeftButton)
        answer_code = app.clipboard().text()
        answer = account_license.parse_login_answer(answer_code)
        check(answer["id"] == login_request["id"], "answer matches the entering device's key")
        check(answer["data"] == source_path.read_bytes(), "answer carries the encrypted account")
        dialog.request_input.setPlainText("invalid")
        check(not dialog.btn_copy.isEnabled() and not dialog.answer_result.toPlainText(),
              "changing the request discards the old answer")
        QTest.mouseClick(dialog.btn_answer, Qt.MouseButton.LeftButton)
        check(warning.called and not dialog.answer_result.toPlainText(),
              "invalid request cannot produce an answer")
        check(error_code(account_license.parse_login_request,
                         account_license._json_code(account_license.LOGIN_REQUEST_PREFIX,
                                                    dict(login_request, v=999))) == "license-invalid",
              "unsupported request version is rejected")
        check(error_code(account_license.install_login_answer, answer_code, "secret", "other")
              == "login-request-mismatch", "core rejects a mismatching request")
        check(error_code(account_license.parse_login_answer, answer_code[:-8] + "!!!!!!!!")
              == "license-invalid", "damaged answer is rejected")

        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as question:
            box.list.setCurrentRow(1)
            box._revoke()
            check(question.called and question.call_args.args[0] is box,
                  "revoke confirmation has a QWidget parent and supports cancellation")
        with patch.object(box.list, "currentItem", return_value=box.list.item(0)):
            box._revoke()
            check(warning.call_args.args[0] is box, "revoke-self warning has a QWidget parent")

        use_dir(root / "device-d")
        auth.license_edit.setPlainText("invalid")
        QTest.mouseClick(auth.btn_license_login, Qt.MouseButton.LeftButton)
        check(password.call_count == 0 and not captured, "invalid answer never prompts for password")
        mismatched = account_license._json_code(
            account_license.LOGIN_ANSWER_PREFIX,
            dict(account_license._decode_code(answer_code, account_license.LOGIN_ANSWER_PREFIX,
                                              "login-answer"), id="other"),
        )
        auth.license_edit.setPlainText(mismatched)
        QTest.mouseClick(auth.btn_license_login, Qt.MouseButton.LeftButton)
        check(password.call_count == 0 and warning.call_args.args[-1] == T("login_request_mismatch"),
              "another device's answer is refused before asking for password")
        app.clipboard().setText(answer_code)
        QTest.mouseClick(auth.btn_license_paste, Qt.MouseButton.LeftButton)
        password.return_value = ("", False)
        QTest.mouseClick(auth.btn_license_login, Qt.MouseButton.LeftButton)
        check(not captured and not account_mod.account_path(source.name).exists(),
              "cancelling the password leaves the device unsigned-in")
        password.return_value = ("wrong", True)
        QTest.mouseClick(auth.btn_license_login, Qt.MouseButton.LeftButton)
        check(not captured and not account_mod.account_path(source.name).exists(),
              "wrong password never installs the account")
        check(account_license.pending_login_request()["id"] == login_request["id"],
              "wrong password preserves the request for retry")
        password.return_value = ("secret", True)
        QTest.mouseClick(auth.btn_license_login, Qt.MouseButton.LeftButton)
        check(len(captured) == 1 and captured[0][0].nid == source.nid,
              "request, answer, then password signs in on a fresh device")
        check(captured and captured[0][1] == "secret", "password is passed to the session")
        check(captured and captured[0][0].device_id != source.device_id,
              "handshake installation creates a distinct device identity")
        check(error_code(account_license.pending_login_request) == "login-request-required",
              "successful login consumes the pending request")
        check(not critical.called, "UI button actions produce no unexpected errors")
        for widget in (auth, dialog, box):
            widget.close()
            widget.deleteLater()
        app.processEvents()

    print("bounded decoding")
    oversized = account_license.license_code(b"x" * (16 * 1024 * 1024 + 1))
    check(error_code(account_license.parse_license, oversized) == "license-invalid",
          "compressed payload cannot expand past the size limit")

    print("login backfills a missing device certificate")
    use_dir(device_b)
    stripped = account_mod.login_account(account_mod.account_path(source.name), "secret")
    account_mod.update_mutable_profile(stripped, "secret", devices=[])
    restored = account_mod.login_account(account_mod.account_path(source.name), "secret")
    own = devices_mesh.find_device(restored, restored.device_id)
    check(own is not None, "a login gives this installation its own device row")
    check(bool(own) and devices_mesh.verify_standalone(devices_mesh.own_certificate(restored)),
          "the backfilled row is signed by the account master key")

    print(f"{checks - failed}/{checks} checks passed")
    print("RESULT: PASS" if not failed else "RESULT: FAIL")
    shutil.rmtree(root, ignore_errors=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
