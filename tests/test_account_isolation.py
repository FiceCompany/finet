"""One account must never see another account's chats (Fi.Net 1.3).

The client used to keep a single ``data/finet.db`` for the whole machine, so
every ``.fdbt`` account opened on it inherited every other account's contacts,
transcripts and rooms — and its own LAN announcement had been saved as a chat
with itself under both the Fi.Enet and the Fi.Locals tab.

These checks pin the replacement down:

* each account's identity (nID) selects its own database file;
* a contact or room saved under one account is invisible to another;
* a self contact is refused on write, hidden on read, and purged on start-up
  together with the thread it owned;
* the chat view refuses to create or open a conversation with oneself.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication  # noqa: E402

from test_t2t_delivery import Wire, make_view  # noqa: E402
from finet.storage.db import Database, account_db_path, account_storage_dir  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


def _account(nid: str, linklocal: str, name: str = "tester"):
    return SimpleNamespace(nid=nid, linklocal=linklocal, name=name)


async def _contact(db: Database, cid: str, nid: str = "", linklocal: str = "") -> None:
    await db.upsert_contact(
        {
            "id": cid,
            "mode": "locals" if linklocal else "enet",
            "display_name": cid,
            "nid": nid,
            "linklocal": linklocal,
            "profile_json": {},
        }
    )


async def test_per_account_paths(tmp: Path) -> None:
    print("\n-- per-account storage --")
    alice = _account("NIDALICE01", "LOCALALICE01", "alice")
    bob = _account("NIDBOB00002", "LOCALBOB00002", "bob")

    check(
        "different nIDs select different database files",
        account_db_path(alice) != account_db_path(bob),
    )
    check(
        "the same account keeps one database across restarts",
        account_db_path(alice) == account_db_path(_account("NIDALICE01", "LOCALALICE01", "alice")),
    )
    check(
        "the database sits in that account's own folder",
        account_db_path(alice).parent == account_storage_dir(alice),
    )

    db_a = Database(account_db_path(alice), secret=b"alice-secret", owner=alice)
    await db_a.open()
    await _contact(db_a, "enet:NIDFRIEND", nid="NIDFRIEND")
    await db_a.upsert_server(
        {"id": "room-a", "name": "Alice's room", "host_peer": "peer-a", "is_host": True}
    )
    await db_a.close()

    db_b = Database(account_db_path(bob), secret=b"bob-secret", owner=bob)
    await db_b.open()
    check("another account starts with an empty chat list", await db_b.list_contacts() == [])
    check("another account starts with no rooms", await db_b.list_servers() == [])
    await db_b.close()

    db_a = Database(account_db_path(alice), secret=b"alice-secret", owner=alice)
    await db_a.open()
    contacts = await db_a.list_contacts()
    check(
        "the account still sees the contact it saved",
        [row["id"] for row in contacts] == ["enet:NIDFRIEND"],
    )
    check("the account still sees the room it saved", len(await db_a.list_servers()) == 1)
    await db_a.close()


async def test_self_contact(tmp: Path) -> None:
    print("\n-- a chat with oneself --")
    me = _account("NIDSELF0003", "LOCALSELF0003", "me")
    db = Database(tmp / "self.db", secret=b"self-secret", owner=me)
    await db.open()

    await _contact(db, "enet:NIDSELF0003", nid="NIDSELF0003")
    await _contact(db, "local:LOCALSELF0003", linklocal="LOCALSELF0003")
    await _contact(db, "enet:NIDFRIEND", nid="NIDFRIEND")
    rows = await db.list_contacts()
    check(
        "a self contact is refused on write and hidden on read",
        [row["id"] for row in rows] == ["enet:NIDFRIEND"],
        f"got {[row['id'] for row in rows]}",
    )

    # A database written by an older build can contain the row already, with a
    # thread attached.  Opening it must clean both up.
    await db.db.execute(
        "INSERT INTO contacts (id, mode, display_name, nid, linklocal) VALUES (?, ?, ?, ?, ?)",
        ("local:LOCALSELF0003", "locals", "me", "", "LOCALSELF0003"),
    )
    await db.db.execute(
        "INSERT INTO messages (id, contact_id, direction, body, ts) VALUES (?, ?, ?, ?, ?)",
        ("old-self-message", "local:LOCALSELF0003", "in", "hello me", 1.0),
    )
    await db.db.execute(
        "INSERT INTO chat_state (chat_id, unread) VALUES (?, ?)",
        ("local:LOCALSELF0003", 3),
    )
    await db.db.commit()
    check(
        "the read path still hides a legacy self row",
        [row["id"] for row in await db.list_contacts()] == ["enet:NIDFRIEND"],
    )

    removed = await db.purge_self_contacts()
    check("the start-up purge removes the legacy self row", removed == 1, f"removed={removed}")
    check(
        "its thread goes with it",
        await db.get_messages("local:LOCALSELF0003") == [],
    )
    state = await db.get_chat_state("local:LOCALSELF0003")
    check("its unread counter goes with it", int(state.get("unread") or 0) == 0)
    check(
        "the real contact is untouched by the purge",
        [row["id"] for row in await db.list_contacts()] == ["enet:NIDFRIEND"],
    )
    await db.close()


def test_view_refuses_self(app: QApplication) -> None:
    print("\n-- chat view --")
    wire = Wire()
    view, account, _priv = make_view(wire, "SELFVIEW")
    before = view.list_enet.count()

    view._add_contact_ui(
        "enet",
        {"nid": account.nid, "name": account.name, "color": "#ffffff"},
        "peer-self",
        persist=True,
    )
    check("a self profile does not add a list item", view.list_enet.count() == before)
    check(
        "a self profile is not persisted",
        not any(op.get("op") == "save_contact" for op in view.network.ops),
    )

    view.open_chat_with(account.nid)
    check("opening a chat with oneself is refused", view.current_contact_id == "")
    check(
        "searching for oneself is refused",
        (view.search.setText(account.nid), view._find(), view.current_contact_id == "")[2],
    )


async def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        await test_per_account_paths(base)
        await test_self_contact(base)
    app = QApplication.instance() or QApplication(sys.argv)
    test_view_refuses_self(app)

    print()
    ok_all = all(passed for _label, passed in checks)
    print(f"{sum(1 for _l, p in checks if p)}/{len(checks)} checks passed")
    print("RESULT:", "PASS" if ok_all else "FAIL")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
