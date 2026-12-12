"""Writing into a private chat should be as easy as reading it.

Three ways in, none of which used to exist:

* a message can be answered — the line under the cursor is quoted, the quote
  rides inside the encrypted message, is drawn above the answer on the other
  side, and is consumed by the send;
* a file dragged into the chat is sent (a picture by its own name, anything
  else as a file), and dropped text lands in the input without erasing a draft;
* a picture pasted with Ctrl+V is staged in the temp cache and sent as a photo
  instead of vanishing into a single-line input.

Two real views are wired together with real keys, so what a peer receives is
decrypted, checked and rendered by the code that will really show it.
"""
from __future__ import annotations

import asyncio
import itertools
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import QEvent, QMimeData, Qt, QUrl  # noqa: E402
from PyQt6.QtGui import QImage, QKeyEvent  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from test_t2t_delivery import Wire, make_view  # noqa: E402
from finet.core.config import TEMP_DIR  # noqa: E402
from finet.network.protocols import t2t as t2t_proto  # noqa: E402
from finet.services.t2t_service import T2TService  # noqa: E402
from finet.storage.db import Database  # noqa: E402
from finet.ui.i18n import T  # noqa: E402
from finet.ui.t2t import ChatInput, save_clipboard_image  # noqa: E402

checks: list[tuple[str, bool]] = []
warnings: list[str] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


class FakeDrop:
    """The few methods of a drop event the view uses."""

    def __init__(self, mime) -> None:
        self._mime = mime
        self.accepted = False

    def mimeData(self):  # noqa: N802 - Qt naming
        return self._mime

    def acceptProposedAction(self) -> None:  # noqa: N802
        self.accepted = True


def mime_with_files(paths) -> QMimeData:
    data = QMimeData()
    data.setUrls([QUrl.fromLocalFile(str(p)) for p in paths])
    return data


def image_mime() -> QMimeData:
    data = QMimeData()
    img = QImage(8, 6, QImage.Format.Format_RGBA8888)
    img.fill(Qt.GlobalColor.red)
    data.setImageData(img)
    return data


_TMP = Path(tempfile.mkdtemp(prefix="finet-input-"))
_LOOP = None
_PAIRS = itertools.count()


def _loop():
    """A real event loop on a thread: the view reads and writes history on it.

    A placeholder would raise inside a deferred Qt slot instead, which aborts
    the process rather than failing one check.
    """
    global _LOOP
    if _LOOP is None:
        _LOOP = asyncio.new_event_loop()
        threading.Thread(target=_LOOP.run_forever, daemon=True).start()
    return _LOOP


def _db(name: str) -> Database:
    db = Database(_TMP / f"{name}.db", secret=b"input-test-key")
    asyncio.run_coroutine_threadsafe(db.open(), _loop()).result(timeout=10)
    return db


def ops_of(view, name: str) -> list[dict]:
    return [op for op in view.network.ops if op.get("op") == name]


def paired_views():
    """Alice and Bob, keyed to each other, with one message on screen."""
    wire = Wire()
    alice, acc_a, _ = make_view(wire, "INPUTA")
    bob, acc_b, _ = make_view(wire, "INPUTB")
    pair = next(_PAIRS)
    for view, name in ((alice, f"alice-{pair}"), (bob, f"bob-{pair}")):
        view.network.db = _db(name)
        view.network._loop = _loop()
    alice.search.setText(acc_b.nid)
    alice._find()
    bob.search.setText(acc_a.nid)
    bob._find()
    for _ in range(4):
        wire.pump()
    assert alice.svc.has_key("enet", acc_b.nid) and bob.svc.has_key("enet", acc_a.nid)
    open_chat = alice.svc.contact_id("enet", acc_b.nid)
    alice.current_mode, alice.current_target, alice.current_contact_id = "enet", acc_b.nid, open_chat
    return wire, alice, bob, acc_a, acc_b


def test_quote_round_trip() -> None:
    print("\n-- answering a line --")
    wire, alice, bob, acc_a, acc_b = paired_views()
    bob.input.setText("первая реплика")
    bob._send()
    wire.pump()
    check("the received line is remembered for quoting", bool(alice._lines), str(list(alice._lines)))
    mid = next(iter(alice._lines))
    check("it is remembered under the peer's name", alice._lines[mid]["name"] == "INPUTB",
          str(alice._lines[mid]))
    check("every drawn line carries an anchor to answer it",
          f'name="{mid}"' in alice.chat.toHtml(), alice.chat.toHtml()[-160:])

    alice._start_reply(mid)
    check("the quote bar appears", not alice.reply_bar.isHidden())
    check("and shows what is being answered",
          "первая реплика" in alice.reply_label.text() and "INPUTB" in alice.reply_label.text(),
          alice.reply_label.text())

    alice.input.setText("отвечаю")
    alice._send()
    saved = ops_of(alice, "save_t2t_msg")
    check("the quote is stored with the answer",
          bool(saved) and (saved[-1].get("meta") or {}).get("reply_to", {}).get("id") == mid,
          str(saved[-1].get("meta") if saved else None))
    check("the quote is used once", alice._active_reply() is None and alice.reply_bar.isHidden())

    wire.pump()
    check("the peer sees the quoted line", "первая реплика" in bob.chat.toPlainText(),
          bob.chat.toPlainText()[-160:])
    check("and the answer too", "отвечаю" in bob.chat.toPlainText())
    check("the quote on the peer side is bounded text, not markup",
          "<b>" not in bob.chat.toHtml().split("первая реплика")[-1][:200],
          bob.chat.toHtml()[-200:])

    alice_text = alice.chat.toPlainText()
    bob_text = bob.chat.toPlainText()
    check("an incoming line is signed with the contact's name",
          "INPUTB:" in alice_text and T("label_peer") not in alice_text,
          alice_text[-200:])
    check("an outgoing line is signed with our account name",
          "INPUTA:" in alice_text and T("label_you") not in alice_text,
          alice_text[-200:])
    check("the peer sees both real names, not generic labels",
          "INPUTA:" in bob_text and "INPUTB:" in bob_text
          and T("label_you") not in bob_text and T("label_peer") not in bob_text,
          bob_text[-200:])

    alice._start_reply(mid)
    alice.current_contact_id = alice.svc.contact_id("enet", "NIDOTHER")
    alice._show_reply_bar()
    check("a quote does not follow the user into another chat", alice.reply_bar.isHidden())
    alice.current_contact_id = alice.svc.contact_id("enet", acc_b.nid)
    alice._show_reply_bar()
    check("and is waiting again when they come back", not alice.reply_bar.isHidden())
    alice.close()
    bob.close()


def test_quote_is_bounded() -> None:
    print("\n-- a quote from a peer is not trusted --")
    huge = {"id": "x" * 500, "name": "n" * 500, "text": "y" * 5000 + "\n\n<b>bold</b>"}
    clean = T2TService.clean_reply(huge)
    check("an oversized quote is cut to size",
          bool(clean)
          and len(clean["id"]) == T2TService.MAX_REPLY_ID
          and len(clean["text"]) == T2TService.MAX_REPLY_TEXT
          and len(clean["name"]) == T2TService.MAX_REPLY_NAME,
          str({k: len(v) for k, v in (clean or {}).items()}))
    check("its newlines are folded away", bool(clean) and "\n" not in clean["text"])
    check("a quote with nothing behind it is refused",
          T2TService.clean_reply({"text": "без id"}) is None
          and T2TService.clean_reply("строка") is None
          and T2TService.clean_reply(None) is None)
    check("an answer without a quote is shaped exactly like any other message",
          "reply_to" not in t2t_proto.make_msg("текст", {})["payload"])
    check("and one with a quote carries it",
          t2t_proto.make_msg("текст", {}, reply_to={"id": "m1", "name": "A", "text": "hi"})
          ["payload"].get("reply_to", {}).get("id") == "m1")


def test_drag_and_drop() -> None:
    print("\n-- dropping into the conversation --")
    wire, alice, bob, acc_a, acc_b = paired_views()
    with tempfile.TemporaryDirectory() as tmp:
        pic = Path(tmp) / "заставка.PNG"
        pic.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 40)
        note = Path(tmp) / "заметка.txt"
        note.write_text("текст файла", encoding="utf-8")
        folder = Path(tmp) / "папка"
        folder.mkdir()

        enter = FakeDrop(mime_with_files([pic]))
        alice.dragEnterEvent(enter)
        check("a drag of files offers to drop here", enter.accepted)

        alice.dropEvent(FakeDrop(mime_with_files([pic, note])))
        streams = ops_of(alice, "stream_t2t_file")
        saved = ops_of(alice, "save_t2t_msg")
        kinds = sorted((str(op.get("kind")), str((op.get("meta") or {}).get("name"))) for op in saved)
        check("both files went out", len(streams) == 2, str(kinds))
        check("a picture is sent as a photo by its name", ("photo", "заставка.PNG") in kinds, str(kinds))
        check("anything else as a file", ("file", "заметка.txt") in kinds, str(kinds))
        check("a sent file can be quoted like a line",
              any(str(op["msg_id"]) in alice._lines for op in saved), str(len(alice._lines)))

        before = len(streams)
        warnings.clear()
        alice.dropEvent(FakeDrop(mime_with_files([folder])))
        check("a folder is answered instead of sent",
              len(ops_of(alice, "stream_t2t_file")) == before and bool(warnings), str(warnings))

        mime = QMimeData()
        mime.setText("вставленный текст")
        alice.input.setText("черновик")
        alice.dropEvent(FakeDrop(mime))
        check("dropped text lands in the input", "вставленный текст" in alice.input.text(),
              alice.input.text())
        check("and does not erase what was typed", "черновик" in alice.input.text(), alice.input.text())
    alice.close()
    bob.close()


def test_pasted_picture() -> None:
    print("\n-- Ctrl+V of a picture --")
    wire, alice, bob, acc_a, acc_b = paired_views()
    path = save_clipboard_image(image_mime())
    check("the pasted picture is staged on disk", bool(path) and Path(path).is_file(), path)
    check("inside the temp cache", bool(path) and Path(path).resolve().is_relative_to(TEMP_DIR.resolve()),
          path)

    seen: list[str] = []
    box = ChatInput()
    box.image_pasted.connect(seen.append)
    check("pasting a picture is caught before the line can lose it",
          box.paste_mime(image_mime()) is True and len(seen) == 1, str(seen))
    check("and leaves the line alone", box.text() == "", box.text())

    text_mime = QMimeData()
    text_mime.setText("обычный текст")
    check("pasted text is still just text", box.paste_mime(text_mime) is False and len(seen) == 1)
    check("a clipboard with nothing on it pastes nothing", box.paste_mime(None) is False)

    clipboard = QApplication.clipboard()
    clipboard.clear()
    img = QImage(6, 4, QImage.Format.Format_RGBA8888)
    img.fill(Qt.GlobalColor.blue)
    clipboard.setImage(img)
    QApplication.sendEvent(
        box, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
    )
    check("Ctrl+V sends the clipboard picture", len(seen) == 2, str(seen))
    clipboard.clear()

    before = len(ops_of(alice, "save_t2t_msg"))
    alice._attach_path(seen[0])
    after = ops_of(alice, "save_t2t_msg")
    check("the sent picture is stored as a photo",
          len(after) == before + 1 and after[-1]["kind"] == "photo", str(after[-1].get("kind")))
    alice.close()
    bob.close()


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    QMessageBox.warning = staticmethod(lambda *a, **k: warnings.append(str(a[1] if len(a) > 1 else "")))
    QMessageBox.information = staticmethod(lambda *a, **k: None)
    test_quote_round_trip()
    test_quote_is_bounded()
    test_drag_and_drop()
    test_pasted_picture()
    app.processEvents()
    failed = sum(1 for _, ok in checks if not ok)
    print()
    print(f"{len(checks) - failed}/{len(checks)} checks passed")
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
