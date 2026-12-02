"""What the chat database may not leave lying around in plain text.

Message bodies, the preview shown under a contact and an unsent draft are all
user text, so they are sealed at rest like the room keys were.  Sealing them has
a second consequence that used to be invisible: ``search_messages`` matched with
SQL ``LIKE``, which cannot see inside a ciphertext — a keyed database searched
its own history and reported nothing.  These checks pin both halves.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

import aiosqlite

from finet.storage.db import (
    _BODY_AAD,
    _DRAFT_AAD,
    _PREVIEW_AAD,
    _PROFILE_AAD,
    Database,
)

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


def on_disk(path: Path, needle: str) -> bool:
    """Whether the database file holds ``needle`` as plain UTF-8 text.

    The file is swept as bytes: decoding it as any single-byte codec would turn
    Russian text into unrelated characters and a leak would slip through.
    """
    return needle.encode("utf-8") in path.read_bytes()


async def test_user_text_is_not_on_disk(tmp: Path) -> None:
    print("\n-- user text at rest --")
    secret = b"identity-material-for-history"
    path = tmp / "history.db"
    body = "Пароль от вайфая: hunter2-сети"
    draft = "неотправленная заметка"

    db = Database(path, secret=secret)
    await db.open()
    await db.upsert_contact({"id": "c1", "mode": "enet", "display_name": "Alice", "nid": "N1"})
    await db.add_message("m1", "c1", "in", body, ts=1000.0)
    await db.set_chat_state("c1", draft=draft)
    await db.add_server_message("s1", "srv1", "Alice", body, ts=1000.0)
    await db.close()

    check("the message body is not in the file", not on_disk(path, body))
    check("the contact preview is not in the file", not on_disk(path, body[:80]))
    check("the draft is not in the file", not on_disk(path, draft))
    check("the ASCII part of the body is not in the file", not on_disk(path, "hunter2"))
    check("the sealed marker is in the file", "enc1:" in path.read_bytes().decode("ascii", "replace"))

    db = Database(path, secret=secret)
    await db.open()
    msgs = await db.get_messages("c1")
    state = await db.get_chat_state("c1")
    contacts = await db.list_contacts()
    room = await db.get_server_messages("srv1")
    check("the body reads back intact", msgs and msgs[0]["body"] == body,
          f"got {msgs[0]['body']!r}" if msgs else "no rows")
    check("the preview reads back intact", bool(contacts) and contacts[0]["last_message"] == body[:80],
          f"got {contacts[0]['last_message']!r}" if contacts else "no contacts")
    check("the draft reads back intact", state.get("draft") == draft)
    check("a room message reads back intact", bool(room) and room[0]["body"] == body)
    await db.close()


async def test_search_finds_sealed_text(tmp: Path) -> None:
    print("\n-- search over a sealed history --")
    path = tmp / "search.db"
    db = Database(path, secret=b"search-secret")
    await db.open()
    await db.upsert_contact({"id": "a", "mode": "enet", "display_name": "Ann"})
    await db.upsert_contact({"id": "b", "mode": "enet", "display_name": "Bob"})
    await db.add_message("m1", "a", "in", "Привет, как дела?", ts=1.0)
    await db.add_message("m2", "a", "out", "ПРИВЕТ! всё хорошо", ts=2.0)
    await db.add_message("m3", "b", "in", "другая беседа", ts=3.0)
    await db.add_message("m4", "b", "in", "цена 100% товара", ts=4.0)
    await db.add_server_message("s1", "srv", "Ann", "Привет из комнаты", ts=5.0)

    hits = await db.search_messages("привет")
    check("the search is case-insensitive", len(hits) == 2, f"got {len(hits)}")
    check("Cyrillic is matched, not folded away by ASCII-only LIKE",
          {h["msg_id"] for h in hits} == {"m1", "m2"}, f"got {[h['msg_id'] for h in hits]}")
    check("results come back newest first", [h["msg_id"] for h in hits] == ["m2", "m1"])

    scoped = await db.search_messages("привет", contact_id="a")
    check("the scope column limits the search", len(scoped) == 2)
    other = await db.search_messages("беседа", contact_id="b")
    check("another chat is not searched", len(other) == 1 and other[0]["msg_id"] == "m3")

    wild = await db.search_messages("100%")
    check("% is a literal, not a wildcard", len(wild) == 1 and wild[0]["msg_id"] == "m4",
          f"got {[h['msg_id'] for h in wild]}")
    empty = await db.search_messages("   ")
    check("an empty query matches nothing", empty == [])

    room_hits = await db.search_server_messages("комнат")
    check("room history is searchable too", len(room_hits) == 1, f"got {len(room_hits)}")
    await db.close()


async def test_wrong_secret_and_lock(tmp: Path) -> None:
    print("\n-- another identity, or none --")
    path = tmp / "wrong.db"
    body = "секретное сообщение"
    db = Database(path, secret=b"the-real-identity")
    await db.open()
    await db.upsert_contact({"id": "a", "mode": "enet", "display_name": "Ann"})
    await db.add_message("m1", "a", "in", body, ts=1.0)
    await db.set_chat_state("a", draft=body)
    await db.close()

    db = Database(path, secret=b"a-different-identity")
    await db.open()
    msgs = await db.get_messages("a")
    state = await db.get_chat_state("a")
    check("a wrong secret does not yield ciphertext",
          bool(msgs) and msgs[0]["body"] == "", f"got {msgs[0]['body']!r}" if msgs else "no rows")
    check("a wrong secret does not yield the draft", state.get("draft") == "")
    check("a wrong secret finds nothing", (await db.search_messages("секретное")) == [])
    await db.close()

    db = Database(path)
    await db.open()
    msgs = await db.get_messages("a")
    check("a locked session reads no bodies", bool(msgs) and msgs[0]["body"] == "")
    await db.close()

    # A keyless database stores what it is given and keeps the indexed path.
    plain = tmp / "plain.db"
    db = Database(plain)
    await db.open()
    check("without a key there is nothing to seal", not db.can_seal)
    await db.upsert_contact({"id": "a", "mode": "enet", "display_name": "Ann"})
    await db.add_message("m1", "a", "in", body, ts=1.0)
    hits = await db.search_messages("секретное")
    check("an unsealed history still searches", len(hits) == 1)
    await db.close()
    check("an unsealed body is on disk as it was written", on_disk(plain, body))


async def test_contact_profile_is_not_on_disk(tmp: Path) -> None:
    """A contact's banner URL, mood and gender are personal, not public.

    The profile column used to be plain JSON beside the sealed preview, so a
    copied ``finet.db`` showed where every contact's picture was hosted and
    what they had set as their mood.
    """
    print("\n-- the contact profile at rest --")
    path = tmp / "profile.db"
    marker = "https://private.example/banner-of-alice.png"
    db = Database(path, secret=b"profile-secret")
    await db.open()
    check(
        "deleted rows are zeroed rather than left in free pages",
        (await (await db.db.execute("PRAGMA secure_delete")).fetchone())[0] == 1,
    )
    await db.upsert_contact(
        {
            "id": "a",
            "mode": "enet",
            "display_name": "Alice",
            "profile_json": {"banner": marker, "mood_label": "секретное настроение"},
        }
    )
    await db.close()

    check("the profile is not on disk in the clear", not on_disk(path, marker))
    check("the mood is not on disk in the clear",
          not on_disk(path, "секретное настроение"))

    db = Database(path, secret=b"profile-secret")
    await db.open()
    contacts = await db.list_contacts()
    profile = json.loads(contacts[0]["profile_json"]) if contacts else {}
    check("the profile reads back intact", profile.get("banner") == marker, str(profile))
    check("a profile blob is not readable as a preview",
          db._open(db._seal("{}", _PROFILE_AAD), _PREVIEW_AAD) == "")
    await db.close()


async def test_sealed_contexts_are_not_interchangeable(tmp: Path) -> None:
    print("\n-- each column has its own context --")
    path = tmp / "context.db"
    db = Database(path, secret=b"context-secret")
    await db.open()
    text = "один и тот же текст"
    body_blob = db._seal(text, _BODY_AAD)
    draft_blob = db._seal(text, _DRAFT_AAD)
    check("the same text seals differently per context", body_blob != draft_blob)
    check("a body blob is not readable as a draft", db._open(body_blob, _DRAFT_AAD) == "")
    check("a draft blob is not readable as a body", db._open(draft_blob, _BODY_AAD) == "")
    check("the preview context is its own too", db._open(body_blob, _PREVIEW_AAD) == "")
    check("the right context reads it back", db._open(body_blob, _BODY_AAD) == text)
    await db.close()


async def test_legacy_plaintext_rows(tmp: Path) -> None:
    print("\n-- a database written before sealing --")
    path = tmp / "legacy.db"
    body = "старое сообщение"
    db = Database(path, secret=b"legacy-secret")
    await db.open()
    await db.upsert_contact({"id": "a", "mode": "enet", "display_name": "Ann"})
    await db.close()

    async with aiosqlite.connect(path) as raw:
        await raw.execute(
            "INSERT INTO messages (id, contact_id, direction, kind, body, ts, meta_json) "
            "VALUES ('old','a','in','text',?,1.0,'{}')",
            (body,),
        )
        await raw.execute(
            "UPDATE contacts SET last_message=?, last_message_ts=1.0 WHERE id='a'", (body,)
        )
        await raw.commit()

    db = Database(path, secret=b"legacy-secret")
    await db.open()
    msgs = await db.get_messages("a")
    check("an old plain row is still readable", bool(msgs) and msgs[0]["body"] == body)
    hits = await db.search_messages("старое")
    check("an old plain row is still searchable", len(hits) == 1, f"got {len(hits)}")
    contacts = await db.list_contacts()
    check("an old plain preview is still readable",
          bool(contacts) and contacts[0]["last_message"] == body)
    await db.add_message("new", "a", "in", "старое, но записанное заново", ts=2.0)
    hits = await db.search_messages("старое")
    check("sealed and plain rows match side by side",
          {h["msg_id"] for h in hits} == {"old", "new"}, f"got {sorted(h['msg_id'] for h in hits)}")
    await db.close()


async def main() -> int:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        await test_user_text_is_not_on_disk(tmp)
        await test_search_finds_sealed_text(tmp)
        await test_wrong_secret_and_lock(tmp)
        await test_contact_profile_is_not_on_disk(tmp)
        await test_sealed_contexts_are_not_interchangeable(tmp)
        await test_legacy_plaintext_rows(tmp)
    failed = sum(1 for _, ok in checks if not ok)
    print(f"\n{len(checks) - failed}/{len(checks)} checks passed")
    print(f"RESULT: {'FAIL' if failed else 'PASS'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
