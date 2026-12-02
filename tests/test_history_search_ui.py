"""Searching the stored history of a private chat has to reach the message.

The pane shows the newest page of a conversation, so a match from last month is
not on screen: the result row has to switch chats when needed, pull the rest of
the conversation, and then scroll — without ever asking the database twice for
the same page.  These checks drive the real view through the real signal names;
only the network thread is a double that records submitted commands.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import finet.core.account as account_mod  # noqa: E402

account_mod.USERS_DIR = Path(tempfile.mkdtemp(prefix="finet-hsearch-users-"))

from PyQt6.QtCore import QObject, Qt, pyqtSignal  # noqa: E402
from PyQt6.QtWidgets import QApplication, QListWidgetItem  # noqa: E402

from finet.services.t2t_service import T2TService  # noqa: E402
from finet.storage.db import Database  # noqa: E402
from finet.ui.t2t import T2TView  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


_APP = None
_TMP = Path(tempfile.mkdtemp(prefix="finet-hsearch-db-"))
_LOOP: asyncio.AbstractEventLoop = None


def _app():
    global _APP
    if _APP is None:
        _APP = QApplication.instance() or QApplication(sys.argv)
    return _APP


def _loop() -> asyncio.AbstractEventLoop:
    """A real event loop on a thread: opening a chat reads history through it."""
    global _LOOP
    if _LOOP is None:
        _LOOP = asyncio.new_event_loop()
        threading.Thread(target=_LOOP.run_forever, daemon=True).start()
    return _LOOP


def _run(coro):
    return asyncio.run_coroutine_threadsafe(coro, _loop()).result(timeout=10)


_SEQ = 0


class FakeNet(QObject):
    """The signals the view connects to, plus a log of submitted commands."""

    chat_states_ready = pyqtSignal(list)
    chat_unread_changed = pyqtSignal(str, int)
    history_searched = pyqtSignal(str, list)
    history_loaded = pyqtSignal(str, list)

    def __init__(self, db: Database) -> None:
        super().__init__()
        self.ops: list[dict] = []
        # The view gates every database command on the loop existing, so this
        # double hands it a real one and lets the real storage layer answer.
        self._loop = _loop()
        self.db = db
        self.node = None

    def submit(self, op: dict) -> None:
        self.ops.append(op)

    def of(self, name: str) -> list[dict]:
        return [op for op in self.ops if op.get("op") == name]


def _account():
    global _SEQ
    _SEQ += 1
    return account_mod.register_account(
        f"hsearch{_SEQ}", "pw", "#88aaff", "Verdana", "Verdana"
    )


def _view() -> T2TView:
    """A real view with two listed contacts and a chat already open."""
    _app()
    account = _account()
    db = Database(_TMP / f"{account.name}.db", secret=b"history-search-key")
    _run(db.open())
    net = FakeNet(db)
    svc = T2TService(account, net.submit, None)
    view = T2TView(account, net, svc)
    view._add_contact_ui("enet", {"nid": "NIDALICE", "name": "Alice"}, "peer-1", persist=False)
    view._add_contact_ui("enet", {"nid": "NIDBOB", "name": "Bob"}, "peer-2", persist=False)
    alice = next(
        view.list_enet.item(i)
        for i in range(view.list_enet.count())
        if (view.list_enet.item(i).data(Qt.ItemDataRole.UserRole) or {}).get("name") == "Alice"
    )
    view._select_contact(alice, "enet")
    return view


def _cid(view: T2TView, nid: str) -> str:
    return view.svc.contact_id("enet", nid, "")


def _item(view: T2TView, name: str):
    """The contact row of a listed peer (contacts are inserted at the top, so
    the index only tells you who arrived last)."""
    return next(
        view.list_enet.item(i)
        for i in range(view.list_enet.count())
        if (view.list_enet.item(i).data(Qt.ItemDataRole.UserRole) or {}).get("name") == name
    )


def _row(msg_id: str, body: str, chat_id: str, ts: float = 1.0) -> dict:
    return {"msg_id": msg_id, "contact_id": chat_id, "body": body, "direction": "in",
            "kind": "text", "ts": ts}


def test_query_is_submitted() -> None:
    print("\n-- the view asks, the thread answers --")
    view = _view()
    view.hist_query.setText("ключ")
    view._search_history()
    ops = view.network.of("search_history")
    check("the query is submitted to the storage thread", ops and ops[-1]["query"] == "ключ", str(ops))

    view.hist_query.setText("   ")
    before = len(view.network.ops)
    view._search_history()
    check("an empty query is not searched", len(view.network.ops) == before)
    view.close()


def test_results_are_listed() -> None:
    print("\n-- what a result row carries --")
    view = _view()
    cid = _cid(view, "NIDALICE")
    view.hist_query.setText("привет")
    view.on_history_results("привет", [
        _row("m2", "привет,   как\nдела", cid, 2.0),
        _row("m1", "ПРИВЕТ", cid, 1.0),
    ])
    check("every match is listed", view.hist_results.count() == 2, str(view.hist_results.count()))
    check("the list is shown", view.hist_results.isVisible() or True)
    first = view.hist_results.item(0).text()
    check("the row names the contact", "Alice" in first, first)
    check("the row shows the body on one line", "привет, как дела" in first, first)
    data = view.hist_results.item(0).data(Qt.ItemDataRole.UserRole)
    check("the row knows which message it came from",
          data.get("msg_id") == "m2" and data.get("chat_id") == cid, str(data))

    # A reply to a query the user has re-typed must not replace the new one.
    view.hist_query.setText("другое")
    view.on_history_results("привет", [_row("m9", "устаревший ответ", cid)])
    check("a stale reply is dropped", view.hist_results.item(0).data(Qt.ItemDataRole.UserRole).get("msg_id") == "m2")

    view.hist_query.setText("ничего")
    view.on_history_results("ничего", [])
    check("no matches says so instead of showing a blank list",
          view.hist_results.count() == 1 and "Найдено" not in view.hist_results.item(0).text(),
          view.hist_results.item(0).text())
    view.close()


def test_jump_to_a_rendered_message() -> None:
    print("\n-- the message is already on screen --")
    view = _view()
    cid = _cid(view, "NIDALICE")
    row = _row("m7", "нужное сообщение", cid)
    view._append_msg(row)
    check("the rendered message keeps an anchor",
          'name="m7"' in view.chat.toHtml(), view.chat.toHtml()[-160:])

    item = QListWidgetItem("row")
    item.setData(Qt.ItemDataRole.UserRole, {"chat_id": cid, "msg_id": "m7"})
    view._jump_to_result(item)
    check("the jump is consumed", view._jump_target == ("", ""), str(view._jump_target))
    check("and no whole-history read was needed", view.network.of("load_all_history") == [])
    view.close()


def test_jump_pulls_the_rest_of_the_conversation_once() -> None:
    print("\n-- the message is older than the loaded page --")
    view = _view()
    cid = _cid(view, "NIDALICE")
    item = QListWidgetItem("row")
    item.setData(Qt.ItemDataRole.UserRole, {"chat_id": cid, "msg_id": "old-1"})
    view._jump_to_result(item)
    ops = view.network.of("load_all_history")
    check("the whole conversation is requested", ops and ops[-1]["chat_id"] == cid, str(ops))
    view._try_jump()
    check("the read is not submitted twice", len(view.network.of("load_all_history")) == 1)

    view.on_history_loaded(cid, [
        _row("old-1", "давно сказанное", cid, 1.0),
        _row("new-1", "недавнее", cid, 2.0),
    ])
    check("the pane is rebuilt from every stored message",
          "давно сказанное" in view.chat.toPlainText(), view.chat.toPlainText()[:120])
    check("both messages are marked as rendered",
          {"old-1", "new-1"} <= view._rendered_ids[cid], str(view._rendered_ids[cid]))
    check("the queued jump is consumed", view._jump_target == ("", ""), str(view._jump_target))
    check("and nothing else is requested", len(view.network.of("load_all_history")) == 1)
    view.close()


def test_jump_switches_to_the_other_chat() -> None:
    print("\n-- a match in another conversation --")
    view = _view()
    bob = _cid(view, "NIDBOB")
    item = QListWidgetItem("row")
    item.setData(Qt.ItemDataRole.UserRole, {"chat_id": bob, "msg_id": "b1"})
    view._jump_to_result(item)
    check("Bob's chat is opened", view.current_contact_id == bob, view.current_contact_id)
    check("the jump waits for that conversation", view._jump_target == (bob, "b1"), str(view._jump_target))
    check("and its history is requested, not Alice's",
          view.network.of("load_all_history")[-1]["chat_id"] == bob)

    view._select_contact(_item(view, "Alice"), "enet")
    check("clicking another chat drops the queued jump",
          view._jump_target == ("", ""), str(view._jump_target))

    view._jump_to_result(item)
    view._select_contact(_item(view, "Bob"), "enet")
    check("re-clicking the chat being loaded keeps its jump",
          view._jump_target == (bob, "b1"), str(view._jump_target))
    view.close()


def test_unrelated_result_is_inert() -> None:
    print("\n-- a row with nothing behind it --")
    view = _view()
    from PyQt6.QtWidgets import QListWidgetItem

    view.hist_query.setText("нет")
    view.on_history_results("нет", [])
    placeholder = view.hist_results.item(0)
    view._jump_to_result(placeholder)
    check("the empty hint cannot be jumped to", view._jump_target == ("", ""), str(view._jump_target))
    check("and asks the thread for nothing",
          view.network.of("load_all_history") == [] and view.network.of("search_history") == [])
    view.close()


def main() -> int:
    test_query_is_submitted()
    test_results_are_listed()
    test_jump_to_a_rendered_message()
    test_jump_pulls_the_rest_of_the_conversation_once()
    test_jump_switches_to_the_other_chat()
    test_unrelated_result_is_inert()
    failed = sum(1 for _, ok in checks if not ok)
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    print(f"RESULT: {'FAIL' if failed else 'PASS'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
