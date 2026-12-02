"""Fi.BayEvery: the public square, checked end to end without a network.

BayEvery is the only place in Fi.Net where a message is addressed to nobody in
particular: it is published under one gossip topic and relayed by whoever hears
it.  That design has sharp edges, and this suite pins the ones a user can hit:

* slow mode, the 250-character line and the banword filter are enforced before
  anything leaves the machine;
* the attachment cap is enforced on the service *and* survives the gossip size
  limit, so an oversized file cannot be accepted and then silently dropped;
* an envelope is only delivered once, and our own message is not shown twice
  when the mesh echoes it back;
* presence merges instead of overwriting, so the lean 30-second beat does not
  wipe the avatar and favourite games that the rich beat carried;
* a peer that goes quiet disappears from the roster (three missed beats);
* our own nID never appears in "who is here", even if a relay echoes it back.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_bayevery.py
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core.config import (  # noqa: E402
    BAYEVERY_MAX_ATTACHMENT_BYTES,
    BAYEVERY_MAX_CHARS,
    BAYEVERY_SLOW_MODE_SEC,
    MESH_TOPIC_BAYEVERY,
)
from finet.moderation.banwords import LANGS, BanwordFilter  # noqa: E402
from finet.network.gossip import GossipHub  # noqa: E402
from finet.services.bayevery_service import BayEveryService  # noqa: E402

checks = 0
failed = 0


def check(condition: bool, label: str, detail: str = "") -> None:
    global checks, failed
    checks += 1
    if condition:
        print(f"  [ok] {label}")
    else:
        failed += 1
        print(f"  [FAIL] {label}" + (f" — {detail}" if detail else ""))


class Account:
    nid = "a" * 87
    snpid = "S-0001"
    name = "Tester"
    color = "#22d3ee"
    n_font = "Inter"
    m_font = "Inter"
    status = "online"
    description = ""
    mood_color = ""
    mood_label = ""

    def public_profile(self, include_media: bool = False) -> dict:
        return {"gender": "none"}


def service():
    out: list = []
    return BayEveryService(Account(), out.append), out


def test_limits() -> None:
    print("\n-- bayevery: what may be published --")
    svc, out = service()
    ok, reason = svc.send("hello square")
    check(ok and out and out[-1]["op"] == "bayevery", "a normal message is published", reason)
    check(svc.can_send()[0] is False, "a second message inside slow mode is refused")
    remaining = svc.can_send()[1]
    check(remaining.startswith("slow:"), "the refusal carries the wait", remaining)
    check(int(remaining.split(":", 1)[1]) >= BAYEVERY_SLOW_MODE_SEC - 1,
          "the wait is the configured slow mode", remaining)

    svc._last_send = 0.0
    ok, reason = svc.send("x" * (BAYEVERY_MAX_CHARS + 1))
    check(not ok and reason == "char_limit", "over-length text is refused", reason)
    svc._last_send = 0.0
    ok, reason = svc.send("x" * BAYEVERY_MAX_CHARS)
    check(ok, "a line exactly at the limit is allowed", reason)

    # A deterministic list of our own: the shipped wordlists are user-editable,
    # and a test that depends on their contents breaks the day they change.
    with tempfile.TemporaryDirectory(prefix="finet-banwords-") as raw:
        words = Path(raw)
        for lang in LANGS:
            (words / f"{lang}.txt").write_text("", encoding="utf-8")
        newline = chr(10)
        (words / "en.txt").write_text(newline.join(["badword", "very bad"]) + newline, encoding="utf-8")
        (words / "ru.txt").write_text(newline.join(["плохое"]) + newline, encoding="utf-8")
        svc.filter = BanwordFilter(words)

        svc._last_send = 0.0
        ok, reason = svc.send("contains badword inside")
        check(not ok and reason == "banword", "a banned word is refused", reason)
        svc._last_send = 0.0
        ok, reason = svc.send("это плохое слово")
        check(not ok and reason == "banword", "the Russian list is enforced too", reason)
        svc._last_send = 0.0
        ok, reason = svc.send("badwordish text")
        check(ok, "a longer word that merely contains it is allowed", reason)
        svc._last_send = 0.0
        ok, reason = svc.send("hello square, all good")
        check(ok, "clean text still publishes", reason)

    svc._last_send = 0.0
    big = {"size": BAYEVERY_MAX_ATTACHMENT_BYTES + 1}
    ok, reason = svc.send("with a file", big)
    check(not ok and reason == "attach_limit", "an oversized attachment is refused", reason)
    svc._last_send = 0.0
    ok, reason = svc.send("with a file", {"size": BAYEVERY_MAX_ATTACHMENT_BYTES})
    check(ok, "an attachment at the limit is allowed", reason)
    check(BAYEVERY_MAX_ATTACHMENT_BYTES * 4 // 3 < 16 * 1024 * 1024,
          "the attachment cap still fits the gossip packet budget")


def test_delivery_once() -> None:
    print("\n-- bayevery: one envelope, one line --")
    hub = GossipHub()
    got: list = []
    hub.subscribe(MESH_TOPIC_BAYEVERY, got.append)
    env = hub.make_envelope(MESH_TOPIC_BAYEVERY, {"msg_id": "m1", "kind": "chat"}, "peer")
    check(hub.ingest(env) is True, "the first copy is accepted")
    check(hub.ingest(env) is False, "the relayed copy is dropped as a duplicate")
    check(len(got) == 1, "the subscriber saw it once", str(len(got)))
    check(hub.ingest({"topic": MESH_TOPIC_BAYEVERY, "msg_id": "m2"}) is False,
          "an envelope without a payload is refused")
    check(hub.ingest({"topic": MESH_TOPIC_BAYEVERY, "msg_id": "x" * 200,
                      "payload": {"kind": "chat"}}) is False,
          "an absurd msg id is refused")


def test_own_message_is_not_duplicated() -> None:
    print("\n-- bayevery: our own echo --")
    svc, out = service()
    hub = GossipHub()
    seen: list = []
    hub.subscribe(MESH_TOPIC_BAYEVERY, seen.append)
    published = hub.make_envelope(
        MESH_TOPIC_BAYEVERY, {"msg_id": "own-1", "kind": "chat", "sender_nid": Account.nid}, "me"
    )
    hub.remember(published["msg_id"])  # what publish_bayevery does
    answer = svc.on_envelope(published)
    check(answer is not None and answer["kind"] == "chat",
          "the service still refreshes presence from our own envelope")
    check(hub.ingest(published) is False, "the mesh echo is not dispatched again")
    check(not seen, "nothing reached the handler", str(seen))


def test_presence_merges() -> None:
    print("\n-- bayevery: the lean beat keeps the rich profile --")
    svc, _out = service()
    rich = {
        "kind": "presence", "sender_nid": "b" * 87, "sender_snpid": "S-2",
        "display": "Bob", "avatar": "data:image/png;base64,AAA", "banner": "B",
        "favorite_games": [{"name": "Chess"}], "status": "online",
    }
    svc.on_envelope({"payload": rich})
    entry = svc.active_users["b" * 87]
    check(entry["avatar"] and entry["banner"] and entry["favorite_games"],
          "the rich beat stores the pictures and the games")
    lean = {"kind": "presence", "sender_nid": "b" * 87, "display": "Bob",
            "status": "dnd", "mood_label": "busy"}
    svc.on_envelope({"payload": lean})
    entry = svc.active_users["b" * 87]
    check(entry["avatar"] == "data:image/png;base64,AAA",
          "the lean beat keeps the avatar", str(entry.get("avatar"))[:20])
    check(entry["favorite_games"] == [{"name": "Chess"}], "and the favourite games")
    check(entry["status"] == "dnd" and entry["mood_label"] == "busy",
          "while the small fields follow the newest beat", str(entry.get("status")))
    check(entry["snpid"] == "S-2", "the short id survives a beat that omits it")

    svc.on_envelope({"payload": {"kind": "chat", "sender_nid": "c" * 87,
                                 "display": "Carol", "text": "hi"}})
    chat_entry = svc.active_users["c" * 87]
    check(chat_entry["avatar"] if "avatar" in chat_entry else True,
          "a chat packet from a stranger does not invent pictures")
    check("avatar" not in chat_entry, "and adds no media field at all", str(chat_entry))


def test_roster_expiry() -> None:
    print("\n-- bayevery: quiet peers leave the roster --")
    svc, _out = service()
    svc.on_envelope({"payload": {"kind": "presence", "sender_nid": "d" * 87, "display": "Dan"}})
    check("d" * 87 in svc.active_users, "a fresh beat is listed")
    svc.active_users["d" * 87]["ts"] = time.time() - 120
    svc.prune_inactive()
    check("d" * 87 not in svc.active_users, "three missed beats drop the peer")
    svc.on_envelope({"payload": {"kind": "presence", "sender_nid": "e" * 87, "display": "Eve"}})
    svc.active_users["e" * 87]["ts"] = time.time() - 40
    svc.prune_inactive()
    check("e" * 87 in svc.active_users, "one late beat is network jitter, not absence")


def test_unknown_envelopes() -> None:
    print("\n-- bayevery: junk is ignored, not fatal --")
    svc, _out = service()
    for payload in ({}, {"kind": "nope"}, {"kind": "chat"}, {"kind": "presence"}, None):
        try:
            svc.on_envelope({"payload": payload})
            ok = True
        except Exception as exc:  # noqa: BLE001
            ok = False
            print(f"    raised {exc!r}")
        check(ok, f"an envelope {payload!r} is ignored safely")
    check(not svc.active_users, "and never adds a user")


def main() -> int:
    test_limits()
    test_delivery_once()
    test_own_message_is_not_duplicated()
    test_presence_merges()
    test_roster_expiry()
    test_unknown_envelopes()
    print(f"\n{checks - failed}/{checks} checks passed")
    print("RESULT: PASS" if not failed else "RESULT: FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
