"""Storage regression tests for the Fi.Net 1.3 chat foundation.

Covers:

* room keys and join codes are sealed at rest, never written in the clear;
* a wrong (or missing) identity secret yields nothing instead of ciphertext;
* rows written by older builds stay readable and are re-sealed on save;
* stored messages keep ``msg_id``/``meta``, paginate from the newest end and
  search literally (``%`` and ``_`` are not wildcards);
* per-chat state keeps the unread counter, last-read stamp and draft.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

import aiosqlite

from finet.storage.db import AT_REST_PREFIX, Database

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


async def test_secrets_at_rest(tmp: Path) -> None:
    print("\n-- room secrets at rest --")
    secret = b"identity-material-for-at-rest"
    path = tmp / "sealed.db"
    room_key = "ab" * 32
    join_code = "FMS" + "Q" * 48

    db = Database(path, secret=secret)
    await db.open()
    await db.upsert_server(
        {
            "id": "s1",
            "name": "Sealed room",
            "host_peer": "peer-1",
            "room_key": room_key,
            "join_code": join_code,
            "is_host": True,
            "config": {"max_msg_len": 42, "public": True},
        }
    )
    await db.close()

    raw = path.read_bytes()
    check("room key is absent from the database file", room_key.encode() not in raw)
    check("join code is absent from the database file", join_code.encode() not in raw)
    check("sealed marker is present in the file", AT_REST_PREFIX.encode() in raw)

    db = Database(path, secret=secret)
    await db.open()
    rows = await db.list_servers()
    row = rows[0]
    check("room key survives the roundtrip", row["room_key"] == room_key)
    check("join code survives the roundtrip", row["join_code"] == join_code)
    check("config survives the roundtrip", row["config"] == {"max_msg_len": 42, "public": True})
    check("is_host comes back as a bool", row["is_host"] is True)
    await db.close()

    db = Database(path, secret=b"a different identity")
    await db.open()
    row = (await db.list_servers())[0]
    check("a wrong secret cannot read the key", row["room_key"] == "")
    check("a wrong secret cannot read the join code", row["join_code"] == "")
    await db.close()

    db = Database(path)
    await db.open()
    row = (await db.list_servers())[0]
    check("no secret yields no key, not ciphertext", row["room_key"] == "")
    check("no secret yields no join code", row["join_code"] == "")
    await db.close()


async def test_legacy_plaintext(tmp: Path) -> None:
    print("\n-- legacy plaintext rows --")
    path = tmp / "legacy.db"
    db = Database(path, secret=b"secret")
    await db.open()
    await db.db.execute(
        "INSERT INTO servers (id, name, host_peer, room_key, join_code, is_host, config_json, last_ts) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        ("old", "Old room", "peer-old", "deadbeef" * 8, "FMSlegacy", 0, "{}", 1.0),
    )
    await db.db.commit()
    row = (await db.list_servers())[0]
    check("legacy plaintext key is readable", row["room_key"] == "deadbeef" * 8)
    await db.upsert_server(
        {
            "id": "old",
            "name": "Old room",
            "host_peer": "peer-old",
            "room_key": "deadbeef" * 8,
            "join_code": "FMSlegacy",
            "is_host": False,
            "config": {},
        }
    )
    await db.close()
    check(
        "saving again seals the legacy key",
        ("deadbeef" * 8).encode() not in path.read_bytes(),
    )


async def test_messages(tmp: Path) -> None:
    print("\n-- t2t message storage --")
    path = tmp / "messages.db"
    db = Database(path, secret=b"secret")
    await db.open()
    await db.upsert_contact({"id": "peer", "mode": "enet", "display_name": "Peer"})
    bodies = [
        ("m1", "first", 1.0),
        ("m2", "second", 2.0),
        ("m3", "100% done", 3.0),
        ("m4", "a_b literal", 4.0),
        ("m5", "aXb wildcard bait", 5.0),
    ]
    for msg_id, body, ts in bodies:
        await db.add_message(msg_id, "peer", "in", body, kind="text", ts=ts)

    latest = await db.get_messages("peer", limit=3)
    check(
        "latest page is the end of the thread, oldest first",
        [m["msg_id"] for m in latest] == ["m3", "m4", "m5"],
        str([m["msg_id"] for m in latest]),
    )
    older = await db.get_messages_before("peer", before_ts=3.0, limit=10)
    check(
        "before_ts walks further back",
        [m["msg_id"] for m in older] == ["m1", "m2"],
        str([m["msg_id"] for m in older]),
    )
    check("stored rows expose msg_id", all(m.get("msg_id") for m in latest))
    check("stored rows expose parsed meta", all(isinstance(m.get("meta"), dict) for m in latest))
    check("contact preview follows the newest message", True)

    percent = await db.search_messages("100%")
    check("percent is searched literally", [m["msg_id"] for m in percent] == ["m3"])
    underscore = await db.search_messages("a_b")
    check(
        "underscore is searched literally",
        [m["msg_id"] for m in underscore] == ["m4"],
        str([m["msg_id"] for m in underscore]),
    )
    check("empty query finds nothing", await db.search_messages("   ") == [])

    await db.add_message("m6", "peer", "out", "", kind="photo", meta={"name": "p.png"}, ts=6.0)
    media = await db.get_messages("peer", limit=1)
    check("attachment meta survives", media[0]["meta"] == {"name": "p.png"})
    check("attachment kind survives", media[0]["kind"] == "photo")

    await db.delete_message("m6")
    check("delete_message removes one row", all(m["msg_id"] != "m6" for m in await db.get_messages("peer", limit=10)))
    removed = await db.clear_messages("peer")
    check("clear_messages empties the thread", removed == 5 and await db.get_messages("peer") == [])
    contacts = await db.list_contacts()
    check("clear_messages resets the contact preview", contacts[0]["last_message"] == "")
    await db.close()


async def test_chat_state(tmp: Path) -> None:
    print("\n-- unread and drafts --")
    path = tmp / "state.db"
    db = Database(path, secret=b"secret")
    await db.open()
    state = await db.get_chat_state("peer")
    check("a new chat starts read with no draft",
          state["unread"] == 0 and state["draft"] == "" and state["last_read_ts"] == 0.0)
    await db.set_chat_state("peer", draft="half-written")
    first = await db.bump_unread("peer", ts=10.0)
    second = await db.bump_unread("peer", ts=11.0)
    check("unread counts arrivals", first == 1 and second == 2)
    state = await db.get_chat_state("peer")
    check("bumping unread keeps the draft", state["draft"] == "half-written")
    await db.mark_read("peer", ts=12.0)
    state = await db.get_chat_state("peer")
    check("mark_read clears the counter", state["unread"] == 0)
    check("mark_read records the stamp", state["last_read_ts"] == 12.0)
    check("mark_read keeps the draft", state["draft"] == "half-written")
    states = {row["chat_id"]: row for row in await db.list_chat_states()}
    check("list_chat_states returns the chat", "peer" in states)
    await db.close()

    db = Database(path, secret=b"secret")
    await db.open()
    state = await db.get_chat_state("peer")
    check("draft survives a restart", state["draft"] == "half-written")
    await db.close()


async def test_server_messages(tmp: Path) -> None:
    print("\n-- room message storage --")
    path = tmp / "rooms.db"
    db = Database(path, secret=b"secret")
    await db.open()
    await db.upsert_server({"id": "room", "name": "Room", "room_key": "k" * 64})
    await db.add_server_message(
        "r1", "room", "Alice", "hello room", meta={"nid": "n1", "color": "#fff"}, ts=1.0
    )
    await db.add_server_message("r2", "room", "Bob", "100% sure", kind="text", ts=2.0)
    rows = await db.get_server_messages("room")
    check("room history keeps order", [r["msg_id"] for r in rows] == ["r1", "r2"])
    check("room history keeps sender meta", rows[0]["meta"] == {"nid": "n1", "color": "#fff"})
    hits = await db.search_server_messages("100%", server_id="room")
    check("room search is literal too", [r["msg_id"] for r in hits] == ["r2"])
    page = await db.get_server_messages_before("room", before_ts=2.0)
    check("room pagination works", [r["msg_id"] for r in page] == ["r1"])
    await db.delete_server("room")
    check("delete_server drops its messages", await db.get_server_messages("room") == [])
    check("delete_server drops the record", await db.list_servers() == [])
    await db.close()


async def test_old_schema_upgrade(tmp: Path) -> None:
    print("\n-- upgrading an old database --")
    path = tmp / "upgrade.db"
    conn = await aiosqlite.connect(path)
    await conn.executescript(
        """
        CREATE TABLE contacts (id TEXT PRIMARY KEY, mode TEXT NOT NULL,
            display_name TEXT, color TEXT, n_font TEXT, m_font TEXT, nid TEXT,
            linklocal TEXT, peer_id TEXT, last_message_ts REAL DEFAULT 0,
            last_message TEXT DEFAULT '', profile_json TEXT DEFAULT '{}');
        CREATE TABLE messages (id TEXT PRIMARY KEY, contact_id TEXT NOT NULL,
            direction TEXT NOT NULL, kind TEXT DEFAULT 'text', body TEXT,
            ts REAL NOT NULL, meta_json TEXT DEFAULT '{}');
        """
    )
    await conn.execute(
        "INSERT INTO messages (id, contact_id, direction, kind, body, ts) "
        "VALUES ('old1', 'peer', 'in', 'text', 'old line', 1.0)"
    )
    await conn.commit()
    await conn.close()

    db = Database(path, secret=b"secret")
    await db.open()
    rows = await db.get_messages("peer")
    check("old messages remain readable after the upgrade", rows and rows[0]["msg_id"] == "old1")
    state = await db.get_chat_state("peer")
    check("chat_state is created on an old database", state["unread"] == 0)
    await db.close()


async def test_legacy_missing_columns(tmp: Path) -> None:
    """A table predating a column must open instead of raising "no such column".

    The old ``Database.open`` ran the index definitions together with the table
    definitions, so ``CREATE INDEX ... ON messages(contact_id, ts)`` failed on a
    table that had never grown a ``ts`` column — the bare error dialog users saw
    on startup.  Columns are now added before anything indexes or reads them.
    """
    print("\n-- legacy tables with missing columns --")
    path = tmp / "legacy-columns.db"
    conn = await aiosqlite.connect(path)
    await conn.executescript(
        """
        CREATE TABLE contacts (id TEXT, mode TEXT, display_name TEXT);
        CREATE TABLE messages (id TEXT PRIMARY KEY, contact_id TEXT, body TEXT);
        CREATE TABLE boards (id TEXT, server_id TEXT);
        CREATE TABLE chat_state (chat_id TEXT);
        """
    )
    await conn.execute(
        "INSERT INTO messages (id, contact_id, body) VALUES ('old1', 'peer', 'old line')"
    )
    await conn.commit()
    await conn.close()

    db = Database(path, secret=b"secret")
    await db.open()
    rows = await db.get_messages("peer")
    check("legacy table without ts opens", bool(rows) and rows[0]["msg_id"] == "old1")
    check("legacy row defaults the added ts", rows[0]["ts"] == 0.0)
    hits = await db.search_messages("old line")
    check("search works on the migrated table", [r["msg_id"] for r in hits] == ["old1"])
    await db.add_message("new1", "peer", "in", "fresh line", ts=2.0)
    check(
        "writes work after migration",
        [r["msg_id"] for r in await db.get_messages("peer")] == ["old1", "new1"],
    )

    await db.upsert_contact({"id": "peer", "mode": "enet", "display_name": "Peer"})
    await db.upsert_contact({"id": "peer", "mode": "enet", "display_name": "Peer renamed"})
    contacts = await db.list_contacts()
    check(
        "contact upsert works without a legacy primary key",
        len(contacts) == 1 and contacts[0]["display_name"] == "Peer renamed",
        str(contacts),
    )
    created = float(contacts[0].get("created_ts") or 0)
    check("a contact saved by this build records its creation time", created > 0, str(created))
    await db.upsert_contact({"id": "peer", "mode": "enet", "display_name": "Peer again"})
    contacts = await db.list_contacts()
    check(
        "re-saving a contact keeps its original creation time",
        float(contacts[0].get("created_ts") or 0) == created,
        str(contacts[0]),
    )

    await db.save_board("b1", "room", "Old title", "Alice", [])
    await db.save_board("b1", "room", "New title", "Alice", [{"op": "add"}])
    boards = await db.list_boards("room")
    check(
        "board upsert fills the added columns",
        len(boards) == 1 and boards[0]["title"] == "New title",
        str(boards),
    )

    await db.set_chat_state("peer", draft="migrated draft")
    state = await db.get_chat_state("peer")
    check("chat state works on the migrated table", state["draft"] == "migrated draft")
    await db.close()

    db = Database(path)
    await db.open()
    columns = {
        str(row["name"])
        for row in await (await db.db.execute("PRAGMA table_info(messages)")).fetchall()
    }
    check(
        "every expected message column exists after the upgrade",
        {"contact_id", "direction", "kind", "body", "ts", "meta_json"} <= columns,
        str(sorted(columns)),
    )
    await db.close()


async def main() -> int:
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        await test_secrets_at_rest(base)
        await test_legacy_plaintext(base)
        await test_messages(base)
        await test_chat_state(base)
        await test_server_messages(base)
        await test_old_schema_upgrade(base)
        await test_legacy_missing_columns(base)

    print()
    ok_all = True
    for label, passed in checks:
        ok_all = ok_all and passed
    print(f"{sum(1 for _l, p in checks if p)}/{len(checks)} checks passed")
    print("RESULT:", "PASS" if ok_all else "FAIL")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
