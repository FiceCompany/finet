"""Chat export: plain JSON and the sealed ``.fijson`` envelope.

The admin panels must never write a room key, a join code or an inline
attachment into a transcript export, and a ``.fijson`` file must not open with
the wrong password or with tampered KDF parameters.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_chat_export.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir

from finet.core import chat_export  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((bool(ok), name))
    suffix = f" ({detail})" if detail else ""
    print(("  [ok] " if ok else "  [FAIL] ") + name + suffix)


ROOM = {
    "id": "srv1",
    "name": "Тестовый сервер",
    "room_key": "SECRET-ROOM-KEY",
    "join_code": "FMS-SECRET-INVITE",
    "ipv4": "192.168.1.5",
    "config": {
        "channels": [
            {"id": "general", "kind": "text", "name": ""},
            {"id": "voice", "kind": "voice", "name": ""},
        ]
    },
}

HISTORY = [
    {
        "id": "m2",
        "ts": 1700000100,
        "kind": "text",
        "chan": "general",
        "sender": "ann",
        "sender_nid": "n2",
        "sender_snpid": "SNP2",
        "body": "second",
        "attachment": {"name": "photo.png", "size": 12, "data_b64": "AAAA"},
    },
    {
        "id": "m1",
        "ts": 1700000000,
        "kind": "text",
        "chan": "general",
        "sender": "bob",
        "body": "first",
        "notice": {"key": "notice_x", "args": {}},
    },
    {"id": "empty", "ts": 0, "body": ""},
]


def test_plain_payload() -> None:
    print("\n-- plain export --")
    payload = chat_export.build_export(ROOM, HISTORY, exported_at=1700000200)
    check("format is the shared export marker", payload["format"] == chat_export.EXPORT_FORMAT)
    check("room kind is server", payload["room"]["kind"] == "server")
    check("channel list is copied", len(payload["room"]["channels"]) == 2)
    check("empty rows are dropped", payload["message_count"] == 2)
    check("messages are sorted by time", [m["id"] for m in payload["messages"]] == ["m1", "m2"])
    check("notice survives", payload["messages"][0].get("notice", {}).get("key") == "notice_x")
    attachment = payload["messages"][1].get("attachment") or {}
    check("attachment name survives", attachment.get("name") == "photo.png")
    check("attachment bytes are not exported", "data_b64" not in attachment)
    text = json.dumps(payload, ensure_ascii=False)
    check("room key is not exported", "SECRET-ROOM-KEY" not in text)
    check("join code is not exported", "FMS-SECRET-INVITE" not in text)
    check("local address is not exported", "192.168.1.5" not in text)


def test_json_roundtrip() -> None:
    print("\n-- json round-trip --")
    payload = chat_export.build_export(ROOM, HISTORY)
    with tempfile.TemporaryDirectory() as tmp:
        path = chat_export.write_json(Path(tmp) / "chats.json", payload)
        loaded = json.loads(path.read_text(encoding="utf-8"))
        check("json keeps readable Russian text", "Тестовый сервер" in path.read_text(encoding="utf-8"))
        reopened = chat_export.read_export(path)
        check("the shared reader opens a plain export",
              reopened["message_count"] == loaded["message_count"] == 2)
        foreign = Path(tmp) / "foreign.json"
        foreign.write_text('{"format": "not-finet"}', encoding="utf-8")
        try:
            chat_export.read_export(foreign)
            check("the shared reader rejects a foreign JSON file", False)
        except ValueError as exc:
            check("the shared reader rejects a foreign JSON file",
                  str(exc) == "bad-payload")
        broken = Path(tmp) / "broken.json"
        broken.write_text("{", encoding="utf-8")
        try:
            chat_export.read_export(broken)
            check("the shared reader rejects broken JSON", False)
        except ValueError as exc:
            check("the shared reader rejects broken JSON",
                  str(exc) == "bad-envelope")
    check("json re-reads", loaded["message_count"] == 2)
    check("default name is safe", ".." not in chat_export.default_export_name({"name": "..\\x"}))
    transcript = chat_export.transcript_text(payload)
    check("the transcript names the room", "Тестовый сервер" in transcript)
    check("the transcript lists messages",
          "second" in transcript and "notice_x" in transcript)
    check("the transcript names an attachment",
          "photo.png" in transcript and "12 B" in transcript)


def test_fijson_roundtrip() -> None:
    print("\n-- .fijson encryption --")
    payload = chat_export.build_export(ROOM, HISTORY)
    with tempfile.TemporaryDirectory() as tmp:
        path = chat_export.write_fijson(Path(tmp) / "chats.fijson", payload, "correct horse")
        raw = path.read_text(encoding="utf-8")
        check("envelope names the format", json.loads(raw)["format"] == chat_export.FIJSON_FORMAT)
        check("plaintext body is not in the file", "second" not in raw)
        opened = chat_export.read_fijson(path, "correct horse")
        check("the right password opens it", opened["message_count"] == 2)
        reopened = chat_export.read_export(path, "correct horse")
        check("the shared reader opens a sealed export",
              reopened["message_count"] == 2)
        try:
            chat_export.read_export(path, "wrong")
            check("the shared reader refuses a wrong password", False)
        except ValueError as exc:
            check("the shared reader refuses a wrong password",
                  str(exc) == "bad-password")
        try:
            chat_export.read_fijson(path, "wrong")
            check("the wrong password is rejected", False)
        except ValueError as exc:
            check("the wrong password is rejected", str(exc) == "bad-password")

        envelope = json.loads(raw)
        envelope["n"] = 1 << 20
        bad = Path(tmp) / "bad.fijson"
        bad.write_text(json.dumps(envelope), encoding="utf-8")
        try:
            chat_export.read_fijson(bad, "correct horse")
            check("expensive KDF parameters are rejected", False)
        except ValueError:
            check("expensive KDF parameters are rejected", True)

        envelope = json.loads(raw)
        data = envelope["data"]
        envelope["data"] = ("A" if data[:1] != "A" else "B") + data[1:]
        tampered = Path(tmp) / "tampered.fijson"
        tampered.write_text(json.dumps(envelope), encoding="utf-8")
        try:
            chat_export.read_fijson(tampered, "correct horse")
            check("tampered ciphertext is rejected", False)
        except ValueError:
            check("tampered ciphertext is rejected", True)


def test_viewer() -> None:
    print("\n-- export viewer --")
    try:
        from PyQt6.QtWidgets import QApplication
    except ImportError:
        print("  [skip] PyQt6 is not installed")
        return
    app = QApplication.instance() or QApplication([])
    from finet.ui.export_viewer import FijsonViewerDialog

    payload = chat_export.build_export(ROOM, HISTORY, exported_at=1700000200)
    with tempfile.TemporaryDirectory() as tmp:
        sealed = chat_export.write_fijson(
            Path(tmp) / "chats.fijson", payload, "correct horse"
        )
        dialog = FijsonViewerDialog(path=str(sealed), password="correct horse")
        try:
            text = dialog.view.toPlainText()
            check("the viewer opens a sealed file with its password",
                  "second" in text and "notice_x" in text)
            check("the viewer names the room and count",
                  "Тестовый сервер" in dialog.meta.text()
                  and "2" in dialog.meta.text(),
                  dialog.meta.text())
            check("the opened export can be saved as plain JSON",
                  dialog.btn_save.isEnabled())
            check("the viewer window is titled after the room",
                  "Тестовый сервер" in dialog.windowTitle())
        finally:
            dialog.close()
            dialog.deleteLater()
            app.processEvents()

        plain = chat_export.write_json(Path(tmp) / "chats.json", payload)
        plain_dialog = FijsonViewerDialog(path=str(plain))
        try:
            check("the viewer opens a plain export without a password",
                  "second" in plain_dialog.view.toPlainText())
        finally:
            plain_dialog.close()
            plain_dialog.deleteLater()
            app.processEvents()


def test_admin_buttons() -> None:
    print("\n-- admin panels --")
    try:
        from PyQt6.QtWidgets import QApplication
    except ImportError:
        print("  [skip] PyQt6 is not installed")
        return
    app = QApplication.instance() or QApplication([])
    from finet.ui.servers import AdminPanel, FieldAdminPanel

    class Service:
        current_id = "srv1"
        active = {"srv1": dict(ROOM)}
        current_data = ROOM

    panel = AdminPanel(Service())
    check("Servers admin has an export button", panel.btn_export.text() != "")
    field_panel = FieldAdminPanel(Service(), "srv1")
    check("Fields admin has an export button", field_panel.btn_export.text() != "")
    panel.close()
    field_panel.close()
    app.processEvents()


def main() -> int:
    test_plain_payload()
    test_json_roundtrip()
    test_fijson_roundtrip()
    test_viewer()
    test_admin_buttons()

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
