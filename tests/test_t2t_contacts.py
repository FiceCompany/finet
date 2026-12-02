"""A chat list should contain the chats the user asked for (Fi.Net 1.3).

The Fi.net list filled itself with machines nobody had added: BOOT-HOST,
BOOT-CLIENT, some neighbour's laptop.  None of it was a stub — every one of
those rows was real, and that was the problem:

* ``node.on_peer`` fires for every handshake the transport makes — a local
  announce, a mesh peer found through the DHT, a bootstrap node, a relay
  neighbour — and the view turned each into a saved contact, in *both* tabs;
* a presence beat from a stranger added them to the list as well.

So a router, a bootstrap node and a person are three different things, and only
the last one belongs in a private chat list.  These checks pin the line down:
a LAN announce is neither a chat nor a saved contact — it may only update a
chat the user started — a stranger's hello is answered and their key kept (so
their first message can be read) but no chat is opened for them, and the rows
the old builds already saved are cleared out.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtCore import Qt  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from test_t2t_delivery import Wire, make_view  # noqa: E402
from test_t2t_input import _TMP, _db, _loop, ops_of  # noqa: E402
from finet.network.thread import NetworkThread  # noqa: E402
from finet.storage.db import Database  # noqa: E402
from finet.ui import i18n  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


def names(lw) -> list[str]:
    return [lw.item(i).text() for i in range(lw.count())]


_APP = None


def _app():
    """The QApplication, held by the module.

    Dropping the last Python reference makes PyQt6 delete the C++ application,
    and the next widget then aborts the process without a traceback.
    """
    global _APP
    if _APP is None:
        _APP = QApplication.instance() or QApplication(sys.argv)
    return _APP


def _pump_until(condition, seconds: float = 5.0) -> bool:
    app = _app()
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        if condition():
            return True
        time.sleep(0.02)
    app.processEvents()
    return bool(condition())


_THREADS: list = []

#: The ops a test can hand to the storage thread without it needing a node.
STORAGE_OPS = {"load_contacts", "load_history", "delete_contact", "save_contact"}


def _attach_storage(view, db, loop) -> None:
    """Answer the view's storage requests the way the running app does.

    The view asks the network thread for its contacts and gets the answer back
    over a signal — it cannot use a timer, because that thread has no Qt event
    loop.  So a fake network that only records the request proves nothing about
    the restore path; this puts a real ``NetworkThread`` behind the fake and
    routes the database ops through its real command handler.
    """
    thread = NetworkThread(view.account)
    thread.db = db
    thread._loop = loop
    # The handler opens by asserting the thread is up and has a node.  None of
    # the database-only ops below look at it, so a stand-in is enough.
    thread.node = object()
    # A dropped last reference deletes the QThread's C++ object, and the next
    # widget built after that aborts the process without a traceback.
    _THREADS.append(thread)
    thread.contacts_loaded.connect(view.on_contacts_loaded)
    thread.contact_history.connect(view.on_contact_history)
    recorded = view.network.submit

    def submit(cmd: dict) -> None:
        recorded(cmd)
        if cmd.get("op") in STORAGE_OPS:
            future = asyncio.run_coroutine_threadsafe(
                thread._handle_cmd(dict(cmd)), loop
            )
            # A future nobody reads keeps its exception to itself — which is
            # exactly how this path stayed broken quietly.
            future.add_done_callback(lambda f: _storage_error(f, cmd))

    view.network.submit = submit


def _storage_error(future, cmd: dict) -> None:
    try:
        exc = future.exception()
    except BaseException as e:  # noqa: BLE001 - a cancelled future is not a failure
        exc = None if isinstance(e, asyncio.CancelledError) else e
    if exc is not None:
        print(f"    storage op {cmd.get('op')!r} raised: {type(exc).__name__}: {exc}")


def test_mesh_handshake_is_not_a_chat() -> None:
    print("\n-- discovery: meeting a node is not starting a chat --")
    _app()
    wire = Wire()
    alice, _, _ = make_view(wire, "MESH")
    profile = {"name": "BOOT-HOST", "nid": "NIDBOOT", "linklocal": "",
               "color": "#88aaff", "n_font": "Verdana", "m_font": "Consolas"}
    alice.on_peer({"peer_id": "p1", "nid": "NIDBOOT", "linklocal": "", "name": "BOOT-HOST",
                   "host": "203.0.113.9", "port": 9400, "mode": "enet", "profile": profile})
    alice.on_peer({"peer_id": "p2", "nid": "NIDRELAY", "linklocal": "", "name": "RELAY",
                   "host": "relay", "port": 0, "mode": "relay",
                   "profile": dict(profile, name="RELAY", nid="NIDRELAY")})
    check("a mesh neighbour does not join the Fi.net list", names(alice.list_enet) == [],
          str(names(alice.list_enet)))
    check("neither does a relay", "RELAY" not in names(alice.list_local),
          str(names(alice.list_local)))
    check("and nothing is written to the database", ops_of(alice, "save_contact") == [],
          str(ops_of(alice, "save_contact")))


def test_local_announce_is_not_a_chat() -> None:
    print("\n-- discovery: a machine on the LAN is not a chat --")
    wire = Wire()
    alice, _, _ = make_view(wire, "LANVIEW")
    announce = {"peer_id": "", "mode": "locals", "linklocal": "fe80::1", "nid": "NIDLAN",
                "name": "BRAVO", "host": "10.0.0.7", "port": 9400, "peer_key": "x"}
    alice.on_peer(announce)
    check("an announce does not open a Fi.Locals chat",
          names(alice.list_local) == [], str(names(alice.list_local)))
    check("nothing is written to the database", ops_of(alice, "save_contact") == [],
          str(ops_of(alice, "save_contact")))
    check("and it does not appear in Fi.net", names(alice.list_enet) == [],
          str(names(alice.list_enet)))
    check("the description is remembered without being listed",
          alice.svc.known_profile("locals", "fe80::1").get("name") == "BRAVO",
          str(alice.svc.known_profile("locals", "fe80::1")))

    # A chat the user started themselves still learns the announced name.
    alice.mode_tabs.setCurrentIndex(1)
    alice.search.setText("fe80::1")
    alice._find()
    check("searching the address opens the chat the user asked for",
          names(alice.list_local) == ["BRAVO"], str(names(alice.list_local)))
    alice.on_peer(dict(announce, name="BRAVO-2"))
    check("a later announce updates that chat instead of adding another",
          names(alice.list_local) == ["BRAVO-2"], str(names(alice.list_local)))


def test_writing_saves_the_local_chat() -> None:
    print("\n-- discovery: the first line saves the chat --")
    wire = Wire()
    alice, _, _ = make_view(wire, "WRITER")
    alice.mode_tabs.setCurrentIndex(1)
    alice.search.setText("fe80::9")
    alice._find()
    alice.on_peer({"peer_id": "", "mode": "locals", "linklocal": "fe80::9", "nid": "NIDW",
                   "name": "NEIGHBOUR", "host": "10.0.0.8", "port": 9400})
    cid = alice.svc.contact_id("locals", linklocal="fe80::9")
    alice.current_mode, alice.current_target, alice.current_contact_id = "locals", "fe80::9", cid
    alice.input.setText("привет, сосед")
    alice._send()
    saves = [op["contact"] for op in ops_of(alice, "save_contact")]
    check("writing to a machine on the LAN saves the chat",
          any(c.get("id") == cid and c.get("mode") == "locals" for c in saves), str(saves))
    check("under its local id only", saves and all(c.get("id") == cid for c in saves),
          str(saves))
    check("and the saved profile carries what the machine announced",
          saves[-1]["profile_json"].get("name") == "NEIGHBOUR",
          str(saves[-1]["profile_json"]))


def test_stranger_presence_is_answered_but_not_listed() -> None:
    print("\n-- presence: a hello from somebody unknown --")
    wire = Wire()
    alice, acc_a, _ = make_view(wire, "LISTENER")
    bob, acc_b, _ = make_view(wire, "PUSHER")
    bob.svc.request_key("enet", acc_a.nid)
    wire.pump()
    check("a stranger's hello does not open a chat", names(alice.list_enet) == [],
          str(names(alice.list_enet)))
    check("but their key is kept, so their first message can be read",
          alice.svc.has_key("enet", acc_b.nid))
    check("and we answer so they can encrypt too", any(
        p.get("action") == "presence" and (p.get("payload") or {}).get("reply")
        and (p.get("payload") or {}).get("to_nid") == acc_b.nid for p in wire.sent),
        str([p.get("action") for p in wire.sent]))
    check("answering does not list them on our side either",
          names(bob.list_enet) == [], str(names(bob.list_enet)))

    # Only a message makes them a person with a conversation.
    bob.current_mode, bob.current_target = "enet", acc_a.nid
    bob.input.setText("здравствуйте")
    bob._send()
    wire.pump()
    check("a message from them opens the chat", names(alice.list_enet) == ["PUSHER"],
          str(names(alice.list_enet)))
    check("and the chat is saved", any(
        op["contact"]["nid"] == acc_b.nid for op in ops_of(alice, "save_contact")),
        str(ops_of(alice, "save_contact")))


def test_presence_still_updates_a_known_contact() -> None:
    print("\n-- presence: a person already on the list --")
    wire = Wire()
    alice, acc_a, _ = make_view(wire, "UPDATER")
    bob, acc_b, _ = make_view(wire, "PEERB")
    alice.search.setText(acc_b.nid)
    alice._find()
    wire.pump()
    wire.pump()
    cid = alice.svc.contact_id("enet", acc_b.nid)
    check("the searched peer is on the list", names(alice.list_enet) == ["PEERB"],
          str(names(alice.list_enet)))
    check("and their key arrived", alice.svc.has_key("enet", acc_b.nid))
    stored = alice._contacts["enet"].get(cid) or {}
    check("the stored profile carries the key", bool(stored.get("ecdh_pub")), str(stored)[:120])
    # A later beat with a new nickname must still be applied to the row.
    bob.svc.request_key("enet", acc_a.nid)
    wire.pump()
    check("a later beat keeps the contact", names(alice.list_enet) == ["PEERB"],
          str(names(alice.list_enet)))


def test_old_discovery_rows_are_cleared() -> None:
    print("\n-- clean-up: the rows an older build already saved --")
    _app()
    loop = _loop()

    async def seed() -> None:
        db = Database(_TMP / "leftover.db", secret=b"contacts-test-key")
        await db.open()
        # ``created_ts: 0`` marks these as rows written before that column
        # existed, which is exactly the discovery leftovers this cleanup is for.
        for contact in (
            {"id": "enet:NIDJUNK", "mode": "enet", "display_name": "BOOT-HOST",
             "nid": "NIDJUNK", "linklocal": "", "peer_id": "", "created_ts": 0.0,
             "profile_json": {"name": "BOOT-HOST"}},
            {"id": "locals:fe80::junk", "mode": "locals", "display_name": "NEIGHBOUR",
             "nid": "", "linklocal": "fe80::junk", "peer_id": "", "created_ts": 0.0,
             "profile_json": {"name": "NEIGHBOUR"}},
            {"id": "enet:NIDKEYED", "mode": "enet", "display_name": "FRIEND",
             "nid": "NIDKEYED", "linklocal": "", "peer_id": "", "created_ts": 0.0,
             "profile_json": {"name": "FRIEND", "ecdh_pub": "aaaa"}},
            {"id": "enet:NIDWRITTEN", "mode": "enet", "display_name": "BOSS",
             "nid": "NIDWRITTEN", "linklocal": "", "peer_id": "", "created_ts": 0.0,
             "profile_json": {"name": "BOSS"}},
        ):
            await db.upsert_contact(contact)
        await db.add_message("m1", "enet:NIDWRITTEN", "in", "read this", "text", {}, 100.0)
        return db

    db = asyncio.run_coroutine_threadsafe(seed(), loop).result(timeout=15)
    wire = Wire()
    view, _, _ = make_view(wire, "LOADER")
    view.network.db = db
    view.network._loop = loop
    _attach_storage(view, db, loop)
    view.load_contacts()
    ok = _pump_until(lambda: names(view.list_enet) or ops_of(view, "delete_contact"))
    check("the list is read from the database", ok)
    check("a saved handshake with no key and no messages is dropped",
          "BOOT-HOST" not in names(view.list_enet), str(names(view.list_enet)))
    check("…and deleted from the database, not just hidden",
          any(op["contact_id"] == "enet:NIDJUNK" for op in ops_of(view, "delete_contact")),
          str(ops_of(view, "delete_contact")))
    check("a keyless locals sighting is dropped too",
          "NEIGHBOUR" not in names(view.list_local), str(names(view.list_local)))
    check("a contact with their key stays", "FRIEND" in names(view.list_enet),
          str(names(view.list_enet)))
    check("a contact with a conversation stays", "BOSS" in names(view.list_enet),
          str(names(view.list_enet)))

    async def rows() -> list:
        return [c["id"] for c in await db.list_contacts()]

    left = asyncio.run_coroutine_threadsafe(rows(), loop).result(timeout=15)
    check("the leftover rows are really gone", "enet:NIDJUNK" not in left, str(left))
    check("the kept contacts are still stored",
          {"enet:NIDKEYED", "enet:NIDWRITTEN"} <= set(left), str(left))

    # A contact is worthless without the thread under it.  The page is read on
    # the storage thread and reaches the pane over a signal.
    cid_written = "enet:NIDWRITTEN"
    view.current_mode = "enet"
    view.current_contact_id = cid_written
    view._chat_cache.pop(cid_written, None)
    view._rendered_ids.pop(cid_written, None)
    view.chat.clear()
    view._load_history()
    check("opening it draws the stored message",
          _pump_until(lambda: "read this" in view.chat.toPlainText()),
          repr(view.chat.toPlainText()[:80]))


def test_delete_contact_from_the_list() -> None:
    print("\n-- removal: deleting a chat by hand --")
    wire = Wire()
    alice, acc_a, _ = make_view(wire, "DELETER")
    bob, acc_b, _ = make_view(wire, "VICTIM")
    alice.search.setText(acc_b.nid)
    alice._find()
    wire.pump()
    cid = alice.svc.contact_id("enet", acc_b.nid)
    lw = alice.list_enet
    item = next(lw.item(i) for i in range(lw.count())
                if (lw.item(i).data(Qt.ItemDataRole.UserRole) or {}).get("id") == cid)
    check("the list can be opened with the right button",
          lw.contextMenuPolicy() == Qt.ContextMenuPolicy.CustomContextMenu)

    asked: list = []
    real_question = QMessageBox.question
    QMessageBox.question = staticmethod(  # type: ignore[assignment]
        lambda *a, **k: asked.append(a[2] if len(a) > 2 else k.get("text")) or
        QMessageBox.StandardButton.No
    )
    try:
        alice._delete_contact(lw, item, cid)
        check("deleting asks first", bool(asked), str(asked))
        check("and 'no' keeps the chat", cid in alice._contacts["enet"] and names(lw) == ["VICTIM"],
              f"{names(lw)}")
        QMessageBox.question = staticmethod(  # type: ignore[assignment]
            lambda *a, **k: QMessageBox.StandardButton.Yes
        )
        alice._delete_contact(lw, item, cid)
    finally:
        QMessageBox.question = real_question  # type: ignore[assignment]
    check("the row leaves the list", names(lw) == [], str(names(lw)))
    check("and the in-memory contact with it", cid not in alice._contacts["enet"])
    check("the pane stops showing the deleted thread",
          alice.current_contact_id == "" and alice.chat.toPlainText() == "",
          repr(alice.chat.toPlainText()[:60]))
    check("the database is told to drop it",
          any(op["contact_id"] == cid for op in ops_of(alice, "delete_contact")),
          str(ops_of(alice, "delete_contact")))
    check("…with its history and its counter",
          alice._chat_cache.get(cid) is None and alice._unread.get(cid) is None,
          f"cache={bool(alice._chat_cache.get(cid))} unread={alice._unread.get(cid)}")

    for lang in ("RU", "EN"):
        i18n.set_lang(lang)
        check(f"[{lang}] deleting a chat is labelled and explained",
              bool(i18n.T("t2t_delete_contact")) and "{name}" in i18n.T("t2t_delete_confirm")
              and not i18n.T("t2t_delete_contact").startswith("t2t_"),
              i18n.T("t2t_delete_contact"))
    i18n.set_lang("EN")


def main() -> int:
    test_mesh_handshake_is_not_a_chat()
    test_local_announce_is_not_a_chat()
    test_writing_saves_the_local_chat()
    test_stranger_presence_is_answered_but_not_listed()
    test_presence_still_updates_a_known_contact()
    test_old_discovery_rows_are_cleared()
    test_delete_contact_from_the_list()

    print()
    passed = sum(1 for _l, p in checks if p)
    print(f"{passed}/{len(checks)} checks passed")
    print("RESULT:", "PASS" if passed == len(checks) else "FAIL")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
