"""Fi.t2t: switching contacts must never wipe the conversation on screen.

Every click used to call ``chat.clear()`` and then refill asynchronously, so
looking at a second chat (or re-clicking the same one) lost what was there and
flashed an empty pane.  These checks bind the real methods to a minimal
stand-in so the behaviour is pinned without a full network stack.
"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from PyQt6.QtCore import Qt, QTimer  # noqa: E402
from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QPushButton,
    QTextBrowser,
)

from finet.ui.t2t import T2TView  # noqa: E402


def check(cond: bool, msg: str) -> None:
    print(("PASS" if cond else "FAIL"), "-", msg)
    if not cond:
        check.failed += 1


check.failed = 0


class _Item(QListWidgetItem):
    def __init__(self, cid, name):
        super().__init__(name)
        self.setData(Qt.ItemDataRole.UserRole, {"id": cid, "name": name, "nid": cid, "linklocal": cid,
                                                "color": "#fff", "n_font": "Verdana"})


class _FakeView:
    """Only the attributes the real selection path touches.

    This list is the contract: ``_select_contact`` grew drafts and read marks,
    and the fixture that did not grow with it died with
    ``AttributeError: '_FakeView' object has no attribute '_restore_draft'``.
    Anything new it reaches for has to be here, and the methods it calls are
    bound from ``T2TView`` below rather than faked, so this stays true on its
    own.
    """

    def __init__(self):
        self.chat = QTextBrowser()
        self.chat_title = QLabel()
        self.input = QLineEdit()
        self.btn_clear_saved = QPushButton()
        self.current_mode = "enet"
        self.current_target = ""
        self.current_contact_id = ""
        self._chat_cache = {}
        self._rendered_ids = {}
        self._last_date_by_chat = {}
        self._pins = set()
        self._drafts = {}
        self._draft_loading = False
        self._unread = {}
        self._jump_target = ("", "")
        self._loading_all = False
        #: ``mark_current_read`` flushes receipts queued for this chat.  The
        #: fixture has none, but the attribute has to exist for the real
        #: method to read it.
        self._pending_receipts = {}
        self._draft_timer = QTimer()
        self._draft_timer.setSingleShot(True)
        self._draft_timer.setInterval(400)
        # Connected in ``_bind``: the handler is one of the real methods, and
        # those are not on the instance until then.
        self.svc = type("S", (), {
            "remember_profile": lambda self, d: None,
            "has_key": lambda self, mode, target: True,
            "request_key": lambda self, mode, target: None,
            "send_receipt": lambda self, mode, target, msg_id, state: msg_id,
        })()
        self.network = type("N", (), {"_loop": None})()

    # The pane is on screen in these checks, which is what the read mark keys on.
    def isVisible(self) -> bool:
        return True

    def window(self):
        return self

    def isActiveWindow(self) -> bool:
        return True

    def _apply_pin_markers(self) -> None:
        pass

    def _update_crypto_status(self):
        pass

    def _refresh_pin_button(self):
        pass

    def _refresh_pin_banner(self, cid: str = "") -> None:
        pass

    def _show_reply_bar(self):
        pass

    def _sync_resume_banner(self):
        pass

    def _clear_typing_indicator(self):
        pass

    def _append_msg(self, m):
        self.chat.append(str(m.get("body") or ""))


def _bind(view):
    for name in ("_select_contact", "_load_history", "_restore_draft", "_save_draft",
                 "_request_key_if_missing", "mark_current_read", "_mark_read",
                 "_reader_present", "_flush_pending_receipts"):
        setattr(view, name, types.MethodType(getattr(T2TView, name), view))
    view._draft_timer.timeout.connect(view._save_draft)


def test_reselect_same_contact_keeps_chat() -> None:
    print("\n-- t2t: re-selecting the same chat --")
    view = _FakeView()
    _bind(view)
    item_a = _Item("A", "Alice")
    view._select_contact(item_a, "enet")
    check(view.current_contact_id == "A", "contact A selected")
    # The user types nothing but the pane shows something (e.g. loaded history).
    view.chat.setHtml("<p>hello</p>")
    view.input.setText("half a line")
    # Clicking the same contact again must not wipe it.
    view._select_contact(item_a, "enet")
    check("hello" in view.chat.toPlainText(),
          f"re-clicking the same chat keeps its content (got {view.chat.toPlainText()!r})")
    check(view.input.text() == "half a line",
          f"…and keeps the line being typed (got {view.input.text()!r})")


def test_switch_away_and_back_restores() -> None:
    print("\n-- t2t: switching away and back --")
    view = _FakeView()
    _bind(view)
    a = _Item("A", "Alice")
    b = _Item("B", "Bob")
    view._select_contact(a, "enet")
    view.chat.setHtml("<p>alice thread</p>")
    view.input.setText("draft to alice")
    # Switch to Bob: a different conversation, so the pane changes.
    view._select_contact(b, "enet")
    check(view.current_contact_id == "B", "switched to Bob")
    check("alice thread" not in view.chat.toPlainText(), "Bob's chat does not show Alice's thread")
    check(view.input.text() == "", f"Bob's input box is not Alice's draft ({view.input.text()!r})")
    # Switch back: Alice's conversation must come back intact.
    view._select_contact(a, "enet")
    check("alice thread" in view.chat.toPlainText(),
          f"returning restores Alice's thread (got {view.chat.toPlainText()!r})")
    check(view.input.text() == "draft to alice",
          f"…and so does the line left half-typed in it ({view.input.text()!r})")


def test_first_visit_starts_empty() -> None:
    print("\n-- t2t: first visit --")
    view = _FakeView()
    _bind(view)
    view._select_contact(_Item("C", "Carol"), "enet")
    check(view.chat.toPlainText().strip() == "",
          "a chat never opened before starts empty")


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)  # noqa: F841
    test_reselect_same_contact_keeps_chat()
    test_switch_away_and_back_restores()
    test_first_visit_starts_empty()
    print(f"\nt2t switching checks: {'ALL PASS' if check.failed == 0 else str(check.failed) + ' FAILED'}")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
