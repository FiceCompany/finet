"""Fi.Drop regression checks.

A Drop is a one-time, encrypted handover that needs no contact on either side:
the sender shows a ``finet://drop/…`` code, the receiver dials it, downloads
AES-GCM chunks, and the offer is spent the moment the hashes match.

These checks pin the promises that would otherwise rot silently:

  * the code round-trips and refuses anything malformed or expired;
  * chunks and control packets are bound to their drop id and index, so
    tampering, reordering and splicing fail authentication;
  * a resume asks for a chunk-aligned offset and lands on identical bytes;
  * file, folder and text drops complete over the wire, and a folder archive
    cannot escape the destination;
  * a completed drop cannot be pulled again with the same code;
  * the tab renders the code, progress and text result without a live network.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_drop.py
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys
import tempfile
import time
import types
import zipfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, HERE)

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from finet.network.drop_manager import (  # noqa: E402
    DropManager,
    _extract_zip,
    _safe_name,
    _unique_path,
)
from finet.network import drop_manager as dm  # noqa: E402
from finet.network.protocols import drop as proto  # noqa: E402
from finet.ui.drop import DropView, qr_pixmap  # noqa: E402

failed = 0
checks = 0


def check(cond: bool, msg: str, detail: str = "") -> bool:
    global failed, checks
    checks += 1
    if cond:
        print(f"  [ok] {msg}")
    else:
        failed += 1
        suffix = f" :: {detail}" if detail else ""
        print(f"  [FAIL] {msg}{suffix}")
    return bool(cond)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# ── the code ────────────────────────────────────────────────────────────────
def code_checks() -> None:
    print("code")
    now = time.time()
    hosts = [
        ["192.0.2.10", 45001],
        ["[2001:db8::1]", 45001],
        ["127.0.0.1", 45001],
        ["192.0.2.10", 45001],   # duplicate is dropped
        ["bad", 0],              # invalid port is dropped
    ]
    code = proto.build_code("drop1234", "k" * 64, hosts, "report.pdf", "f", 4096, now + 600)
    record = proto.parse_code(proto.make_link(code))
    check(record["drop_id"] == "drop1234", "the drop id survives the code")
    check(record["key"] == "k" * 64, "the content key survives the code")
    check(record["kind"] == "f", "the kind survives the code")
    check(record["size"] == 4096, "the size survives the code")
    check(record["name"] == "report.pdf", "the name survives the code")
    check(
        record["hosts"] == [["192.0.2.10", 45001], ["2001:db8::1", 45001], ["127.0.0.1", 45001]],
        "hosts are normalised and de-duplicated",
        repr(record["hosts"]),
    )
    check(
        proto.split_link(f"  {proto.make_link(code)}  ") == code,
        "a pasted link with whitespace still parses",
    )
    check(
        proto.parse_code(code)["drop_id"] == "drop1234",
        "a bare code parses without the scheme",
    )
    check(len(proto.make_link(code)) < 1024, "the link stays short enough to retype",
          str(len(proto.make_link(code))))

    # The download kit in the code: web token, pinned certificate fingerprint
    # and payload hash — the receiver's anti-interception pin.  Codes from an
    # older sender carry none of these and must still parse.
    kit = proto.build_code(
        "drop1234", "k" * 64, hosts, "report.pdf", "f", 4096, now + 600,
        nid="n" * 64, web="AbC-123_token", web_port=9412, cert_fp="cd" * 32, digest="ef" * 32,
    )
    kit_record = proto.parse_code(kit)
    check(kit_record["web_token"] == "AbC-123_token",
          "the web token survives the code", kit_record["web_token"])
    check(kit_record["web_port"] == 9412,
          "the handover port survives the code", kit_record["web_port"])
    check(kit_record["cert_fp"] == "cd" * 32,
          "the pinned certificate fingerprint survives", kit_record["cert_fp"][:16])
    check(kit_record["digest"] == "ef" * 32,
          "and the payload hash binds the bytes to this code", kit_record["digest"][:16])
    legacy = proto.parse_code(code)
    check(not legacy["web_token"] and not legacy["cert_fp"] and not legacy["digest"],
          "a code from an older sender still parses without the kit",
          repr(legacy["web_token"]))
    check(legacy["web_port"] == 0, "and reports no handover port", legacy["web_port"])

    for label, text in (
        ("empty text", ""),
        ("random prose", "hello there, no drop here"),
        ("truncated base64", code[:-12]),
        ("a non-drop JSON blob", "eJyrVkrLz1eyUlAqSS0uVrJSSs7PLShKLS5OTVGyUipJLS4BAG0uDsQ"),
    ):
        try:
            proto.parse_code(text)
            check(False, f"parse refuses {label}")
        except ValueError as exc:
            check(str(exc) == "drop_bad_code", f"parse refuses {label}", str(exc))

    for label, bad in (
        ("an unknown kind", proto.build_code("d1", "k", [["h", 1]], "x", "z", 1, now + 60)),
        ("no hosts", proto.build_code("d1", "k", [], "x", "f", 1, now + 60)),
        ("an expired stamp", proto.build_code("d1", "k", [["h", 1]], "x", "f", 1, 0)),
        ("an oversized size", proto.build_code("d1", "k", [["h", 1]], "x", "f", proto.MAX_DROP_BYTES + 1, now + 60)),
    ):
        try:
            proto.parse_code(bad)
            check(False, f"parse refuses {label}")
        except ValueError:
            check(True, f"parse refuses {label}")

    check(not proto.expired(record), "a fresh invitation is not expired")
    check(proto.expired(record, now=record["expires"]), "the invitation expires on time")
    check(proto.chunk_count(0) == 0 and proto.chunk_count(1) == 1, "chunk count covers tiny files")
    check(proto.chunk_count(proto.CHUNK_BYTES + 1) == 2, "chunk count covers a partial tail")
    check(proto.aligned_offset(0) == 0, "offset 0 stays 0")
    check(proto.aligned_offset(proto.CHUNK_BYTES - 1) == 0, "a sub-chunk offset rounds down")
    check(proto.aligned_offset(proto.CHUNK_BYTES + 5) == proto.CHUNK_BYTES,
          "a resume offset lands on a chunk boundary")


# ── the cryptography ────────────────────────────────────────────────────────
def crypto_checks() -> None:
    print("sealed chunks and control")
    key, other_key = "a" * 64, "b" * 64
    drop_id, index = "d1", 3
    data = os.urandom(1000)
    body = proto.seal_chunk(key, drop_id, index, data)
    check(proto.open_chunk(key, drop_id, index, body) == data, "a chunk opens with its own key")
    check(proto.open_chunk(key, drop_id, index + 1, body) is None,
          "a chunk moved to another index fails authentication")
    check(proto.open_chunk(key, "d2", index, body) is None,
          "a chunk spliced into another drop fails authentication")
    check(proto.open_chunk(other_key, drop_id, index, body) is None,
          "a chunk opened with a stranger's key fails")
    check(proto.open_chunk(key, drop_id, index, body[:-8] + "AAAAAAAA") is None,
          "a corrupted chunk fails")
    check(proto.open_chunk("", drop_id, index, body) is None, "an empty key opens nothing")

    payload = {"offset": 1024, "nid": "n", "name": "ник"}
    sealed = proto.seal_control(key, drop_id, "req", payload)
    check(proto.open_control(key, drop_id, "req", sealed) == payload,
          "a control packet round-trips (including Cyrillic)")
    check(proto.open_control(key, drop_id, "meta", sealed) is None,
          "a control packet replayed under another purpose fails")
    check(proto.open_control(other_key, drop_id, "req", sealed) is None,
          "a control packet with the wrong key fails")

    packet = proto.control_packet("drop_request", drop_id, key, "req", {"offset": 0})
    check(packet["protocol"] == proto.PROTOCOL_DROP and packet["action"] == "drop_request",
          "a control packet carries the drop protocol and action")
    chunk = proto.chunk_packet(drop_id, key, "s1", 0, b"abc")
    check(
        chunk["payload"]["s"] == "s1"
        and chunk["payload"]["index"] == 0
        and proto.open_chunk(key, drop_id, 0, chunk["payload"]["blob"]) == b"abc",
        "a chunk packet is readable only through the key",
    )


# ── names and archives ──────────────────────────────────────────────────────
def filesystem_checks(tmp: Path) -> None:
    print("names and archives")
    check(_safe_name("", "drop.bin") == "drop.bin", "an empty name falls back")
    check(_safe_name("..\\..\\CON.txt", "x") == "_CON.txt",
          "a reserved Windows name is defused", _safe_name("..\\..\\CON.txt", "x"))
    check(_safe_name('a<b>c:d"e|f?g*.txt', "x") == "abcdefg.txt",
          "path and shell characters are stripped")
    check(_safe_name("x" * 400, "x") == "x" * proto.MAX_NAME_CHARS,
          "an oversized name is bounded")

    first = tmp / "same.txt"
    first.write_text("a", encoding="utf-8")
    second = _unique_path(tmp, "same.txt")
    check(second.name == "same (1).txt" and not second.exists(),
          "a colliding target gets a numbered name", second.name)

    dest = tmp / "extract"
    dest.mkdir()
    archive_path = tmp / "evil.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("../outside.txt", "escape")
        archive.writestr("safe/note.txt", "hello")
        archive.writestr("C:/windows.txt", "absolute")
    root = _extract_zip(archive_path, dest, "pack")
    check((root / "safe" / "note.txt").read_text(encoding="utf-8") == "hello",
          "a normal archive entry extracts inside the folder")
    check(not (dest / "outside.txt").exists() and not (tmp / "outside.txt").exists(),
          "a ../ entry cannot climb out of the destination")
    check(not (dest / "windows.txt").exists(),
          "an absolute-looking entry is ignored")

    own = tmp / "own.zip"
    with zipfile.ZipFile(own, "w") as archive:
        archive.writestr("pack/inside.txt", "x")
        archive.writestr("pack/sub/deep.txt", "y")
    own_root = _extract_zip(own, dest, "pack")
    check((own_root / "inside.txt").exists() and (own_root / "sub" / "deep.txt").exists(),
          "an archive made from a folder is not nested twice", str(own_root))
    check(not (own_root / "pack").exists(),
          "the archive's own top folder is not repeated inside the destination")

    # A network archive is not trusted to describe itself.  The declared
    # expansion and the entry count are both capped, and a refused unpack
    # must not leave a half-written folder behind.
    save_entries, save_min, save_ratio = (
        dm._ZIP_MAX_ENTRIES, dm._ZIP_MIN_BUDGET, dm._ZIP_MAX_RATIO,
    )
    try:
        many = tmp / "many.zip"
        with zipfile.ZipFile(many, "w") as archive:
            archive.writestr("a.txt", "a")
            archive.writestr("b.txt", "b")
        dm._ZIP_MAX_ENTRIES = 1
        try:
            _extract_zip(many, dest, "many")
            check(False, "an archive with too many entries is refused")
        except ValueError as exc:
            check(str(exc) == "drop_too_big", "an archive with too many entries is refused")
        dm._ZIP_MAX_ENTRIES = save_entries

        bomb = tmp / "bomb.zip"
        with zipfile.ZipFile(bomb, "w") as archive:
            archive.writestr("huge.bin", b"x" * 100_000)
        dm._ZIP_MIN_BUDGET = 8
        dm._ZIP_MAX_RATIO = 0
        try:
            _extract_zip(bomb, dest, "bomb")
            check(False, "an archive that expands past its budget is refused")
        except ValueError as exc:
            check(str(exc) == "drop_too_big", "an archive that expands past its budget is refused")
        check(not any(dest.glob("bomb*")), "a refused unpack leaves no half folder")
    finally:
        dm._ZIP_MAX_ENTRIES, dm._ZIP_MIN_BUDGET, dm._ZIP_MAX_RATIO = (
            save_entries, save_min, save_ratio,
        )


async def endpoint_checks() -> None:
    """The code must offer TCP addresses, closest network first.

    Regression: the sender used ``node._own_endpoints()``, which also contains
    STUN ``udp://`` mappings.  Those ports have no TCP listener, so every one
    of them cost a full connect timeout, and because the code holds a bounded
    number of hosts the loopback entry could be cut off entirely — a transfer
    between two instances on one PC then failed with «не удалось подключиться».
    """
    print("endpoints and dialling")
    from finet.network.drop_manager import DropManager

    class TcpOnlyNode:
        def _own_tcp_endpoints(self):
            return (
                [("203.0.113.9", 45001), ("2001:db8::5", 45001)]
                + [(f"10.0.0.{i}", 45001) for i in range(1, 12)]
                + [("127.0.0.1", 45001)]
            )

    manager = DropManager(TcpOnlyNode(), types.SimpleNamespace(nid="n", name="x"))
    hosts = manager._endpoints()
    check(all("udp" not in str(host) for host, _port in hosts),
          "UDP mappings never reach a TCP dial", repr(hosts))
    check(["127.0.0.1", 45001] in hosts,
          "loopback survives the host limit", repr(hosts))
    check(hosts and str(hosts[0][0]).startswith("127."),
          "loopback is offered first", repr(hosts))
    check(len(hosts) <= proto.MAX_HOSTS, "the code stays bounded", str(len(hosts)))

    class SlowNode:
        def __init__(self) -> None:
            self.dialed: list[tuple[str, int]] = []

        async def dial(self, host, port):
            self.dialed.append((host, port))
            if host == "127.0.0.1":
                return FakeConn("live")
            await asyncio.sleep(5)
            return None

    slow = SlowNode()
    manager = DropManager(slow, types.SimpleNamespace(nid="n", name="x"))
    start = time.monotonic()
    conn = await manager._connect([
        ["203.0.113.9", 45001], ["2001:db8::5", 45001], ["127.0.0.1", 45001],
    ])
    elapsed = time.monotonic() - start
    check(conn is not None, "a live address is found")
    check(elapsed < 1.5, "dead addresses do not hold the dial", f"{elapsed:.2f}s")
    check(len(slow.dialed) == 3, "every address is tried at once", repr(slow.dialed))

    class DeadNode:
        async def dial(self, host, port):
            await asyncio.sleep(5)
            return None

    dead = DropManager(DeadNode(), types.SimpleNamespace(nid="n", name="x"))
    dead.CONNECT_TIMEOUT = 0.1
    start = time.monotonic()
    check(await dead._connect([["203.0.113.9", 1], ["2001:db8::5", 2]]) is None,
          "no live address means no connection")
    check(time.monotonic() - start < 1.5,
          "an unreachable code fails inside one timeout",
          f"{time.monotonic() - start:.2f}s")


class FakeConn:
    def __init__(self, peer_id: str) -> None:
        self.peer_id = peer_id
        self.alive = True
        self.closed = False

    def close(self) -> None:
        self.closed = True


class FakeNode:
    """Two nodes wired directly: every send lands in the peer's manager."""

    def __init__(self, peer_id: str) -> None:
        self.peer_id = peer_id
        self.peer: "FakeNode | None" = None
        self.drop: DropManager | None = None
        self.dialed: list = []
        self.sent: list = []

    def _own_endpoints(self):
        return [("127.0.0.1", 45001), ("192.0.2.10", 45001)]

    async def dial(self, host, port):
        self.dialed.append((host, port))
        if self.peer is None:
            return None
        return FakeConn(self.peer.peer_id)

    async def send_to_peer(self, peer_id, packet):
        self.sent.append(packet)
        if self.peer is None or self.peer.drop is None:
            return False
        # Delivered synchronously, like a loopback socket with no latency.
        self.peer.drop.handle_packet(self.peer_id, packet)
        return True


def wire_pair():
    sender_events = {"shared": [], "progress": [], "done": [], "error": []}
    receiver_events = {"shared": [], "progress": [], "done": [], "error": []}
    send_node = FakeNode("nid-sender")
    recv_node = FakeNode("nid-receiver")
    send_node.peer = recv_node
    recv_node.peer = send_node
    account = types.SimpleNamespace(nid="nid", name="Tester")
    sender = DropManager(
        send_node, account,
        on_shared=sender_events["shared"].append,
        on_progress=sender_events["progress"].append,
        on_done=sender_events["done"].append,
        on_error=sender_events["error"].append,
    )
    receiver = DropManager(
        recv_node, account,
        on_shared=receiver_events["shared"].append,
        on_progress=receiver_events["progress"].append,
        on_done=receiver_events["done"].append,
        on_error=receiver_events["error"].append,
    )
    send_node.drop, recv_node.drop = sender, receiver
    sender.start()
    receiver.start()
    return sender, receiver, send_node, recv_node, sender_events, receiver_events


async def wait_until(predicate, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return bool(predicate())


async def finish(sender, receiver) -> None:
    await sender.stop()
    await receiver.stop()


async def file_text_folder_checks(tmp: Path) -> None:
    print("file, text and folder drops")
    payload = os.urandom(proto.CHUNK_BYTES * 2 + 12345)
    src = tmp / "payload.bin"
    src.write_bytes(payload)
    dest = tmp / "received"
    sender, receiver, send_node, recv_node, sev, rev = wire_pair()
    try:
        info = await sender.share_path(str(src))
        check(info is not None and info["link"].startswith(proto.CODE_PREFIX),
              "sharing a file produces a drop link")
        check(info is not None and bool(info.get("code"))
              and not str(info["code"]).startswith("finet://"),
              "the shown code carries no dead URL scheme", str((info or {}).get("code"))[:40])
        check(info["size"] == len(payload) and info["kind"] == "f",
              "the shared size and kind describe the file")
        check(len(sender.outgoing) == 1, "the sender keeps the offer until it is spent")

        record = proto.parse_code(info["code"])
        check(record["drop_id"] == info["drop_id"], "the code carries the offer's id")
        check(proto.parse_code(info["link"])["drop_id"] == info["drop_id"],
              "a legacy link is still accepted")

        accepted = await receiver.accept(info["code"], str(dest))
        check(accepted is not None and accepted["offset"] == 0,
              "a fresh receive starts at offset 0")
        check(bool(recv_node.dialed) and recv_node.dialed[0][1] == 45001,
              "the receiver dials a host from the code", repr(recv_node.dialed))
        got = await wait_until(lambda: rev["done"])
        check(got, "the file transfer completes")
        received = dest / "payload.bin"
        check(received.exists() and received.read_bytes() == payload,
              "the received bytes are identical")
        done = rev["done"][-1] if rev["done"] else {}
        check(done.get("direction") == "receive" and done.get("kind") == "f",
              "the receiver reports a finished file")
        check(bool(sev["done"]) and sev["done"][-1].get("direction") == "send",
              "the sender reports the same drop as sent")
        check(not sender.outgoing, "a spent offer is forgotten by the sender")
        check(
            any(p.get("state") == "sending" for p in sev["progress"]),
            "the sender reports streaming progress",
        )
        check(
            any(p.get("state") == "receiving" for p in rev["progress"])
            and any(p.get("state") == "done" for p in rev["progress"]),
            "the receiver reports progress and completion",
        )

        # The code is one-time: replaying it must not fetch a second copy.
        errors_before = len(rev["error"])
        replay_dir = tmp / "replay"
        replay = await receiver.accept(info["link"], str(replay_dir))
        await wait_until(lambda: len(rev["error"]) > errors_before)
        check(replay is None and rev["error"][-1].get("code") == "drop_not_found",
              "a spent link is refused with drop_not_found",
              str(rev["error"][-1:] if rev["error"] else []))
        check(not (replay_dir / "payload.bin").exists(),
              "a refused replay writes nothing")

        # Text.
        rev["done"].clear()
        sev["done"].clear()
        text = "привет, это Fi.Drop\nline two"
        text_info = await sender.share_text(text)
        check(text_info is not None and text_info["kind"] == "x",
              "sharing text produces a text drop")
        text_dest = tmp / "text"
        await receiver.accept(text_info["link"], str(text_dest))
        check(await wait_until(lambda: rev["done"]), "the text drop completes")
        text_done = rev["done"][-1] if rev["done"] else {}
        check(text_done.get("kind") == "x" and text_done.get("text") == text,
              "the note arrives verbatim")
        written = Path(text_done.get("path") or "")
        check(written.exists() and written.read_text(encoding="utf-8") == text,
              "the note is saved as a text file")
        check(not list(text_dest.glob("*.part")), "no partial file is left behind")

        # Folder.
        rev["done"].clear()
        folder = tmp / "project"
        (folder / "nested").mkdir(parents=True)
        (folder / "a.txt").write_text("A", encoding="utf-8")
        (folder / "nested" / "b.txt").write_text("B", encoding="utf-8")
        folder_info = await sender.share_path(str(folder))
        check(folder_info is not None and folder_info["kind"] == "d",
              "sharing a folder produces an archive drop")
        folder_dest = tmp / "folder_received"
        await receiver.accept(folder_info["link"], str(folder_dest))
        check(await wait_until(lambda: rev["done"]), "the folder drop completes")
        extracted = folder_dest / "project"
        check(
            (extracted / "a.txt").read_text(encoding="utf-8") == "A"
            and (extracted / "nested" / "b.txt").read_text(encoding="utf-8") == "B",
            "the folder structure is restored",
        )
        check(not list(folder_dest.glob("*.zip")), "the intermediate archive is removed")
        check(not list(folder_dest.glob("*.part")), "no archive partial is left behind")

        # Errors that never touch the wire.
        bad = await sender.share_path(str(tmp / "does-not-exist.bin"))
        check(bad is None and sev["error"][-1].get("code") == "drop_bad_path",
              "a missing source is refused before sharing")
        empty = await sender.share_text("   ")
        check(empty is None and sev["error"][-1].get("code") == "drop_empty",
              "an empty note is refused")
        big = await sender.share_text("x" * (proto.MAX_TEXT_BYTES + 1))
        check(big is None and sev["error"][-1].get("code") == "drop_text_too_big",
              "an oversized note is refused")
    finally:
        await finish(sender, receiver)


async def resume_checks(tmp: Path) -> None:
    print("resume and cancellation")
    payload = os.urandom(proto.CHUNK_BYTES * 3 + 7)
    src = tmp / "resume.bin"
    src.write_bytes(payload)
    dest = tmp / "resumed"
    dest.mkdir()
    sender, receiver, _sn, _rn, sev, rev = wire_pair()
    try:
        info = await sender.share_path(str(src))
        offer = sender.outgoing[info["drop_id"]]
        part = dest / f"{offer['name']}.{info['drop_id']}.part"
        part.write_bytes(payload[: proto.CHUNK_BYTES])
        part.with_name(part.name + ".json").write_text(
            json.dumps({"hash": offer["hash"], "size": offer["size"]}), encoding="utf-8"
        )

        accepted = await receiver.accept(info["link"], str(dest))
        check(accepted is not None and accepted["offset"] == proto.CHUNK_BYTES,
              "a matching partial file resumes from the last chunk boundary",
              str(accepted))
        check(await wait_until(lambda: rev["done"]), "a resumed transfer completes")
        received = dest / "resume.bin"
        check(received.exists() and received.read_bytes() == payload,
              "the resumed file is byte-identical")
        checking = [p for p in sev["progress"] if p.get("state") == "sending"]
        check(bool(checking) and min(int(p["transferred"]) for p in checking) >= proto.CHUNK_BYTES,
              "the sender never re-sends the resumed prefix")

        # A partial file whose hash does not match the sender starts over.
        info2 = await sender.share_path(str(src))
        dest2 = tmp / "stale"
        dest2.mkdir()
        offer2 = sender.outgoing[info2["drop_id"]]
        stale = dest2 / f"{offer2['name']}.{info2['drop_id']}.part"
        stale.write_bytes(b"x" * proto.CHUNK_BYTES)
        stale.with_name(stale.name + ".json").write_text(
            json.dumps({"hash": "0" * 64, "size": offer2["size"]}), encoding="utf-8"
        )
        rev["done"].clear()
        await receiver.accept(info2["link"], str(dest2))
        check(await wait_until(lambda: rev["done"]), "a stale partial file still completes")
        final2 = dest2 / info2["name"]
        check(final2.exists() and final2.read_bytes() == payload,
              "a stale partial file is discarded and re-received")

        # Cancelling a shared offer removes the code from the sender.
        info3 = await sender.share_path(str(src))
        offer3 = sender.outgoing[info3["drop_id"]]
        tmp_dir = offer3["tmp_dir"]
        await sender.cancel(info3["drop_id"], "send")
        check(info3["drop_id"] not in sender.outgoing, "cancelling forgets the offer")
        check(
            any(p.get("state") == "cancelled" for p in sev["progress"]),
            "cancelling reports a cancelled transfer",
        )
        check(not tmp_dir or not Path(tmp_dir).exists(),
              "cancelling a folder share cleans its temporary archive")
    finally:
        await finish(sender, receiver)


async def refusal_checks(tmp: Path) -> None:
    print("refusals")
    src = tmp / "refuse.bin"
    src.write_bytes(b"data")
    dest = tmp / "refused"
    sender, receiver, _sn, _rn, _sev, rev = wire_pair()
    try:
        info = await sender.share_path(str(src))

        # A code sealed with the wrong key proves nothing to the sender.
        wrong = proto.build_code(
            info["drop_id"], "f" * 64,
            [["127.0.0.1", 45001]], "refuse.bin", "f", 4, time.time() + 600,
        )
        errors_before = len(rev["error"])
        await receiver.accept(proto.make_link(wrong), str(dest))
        check(
            await wait_until(lambda: len(rev["error"]) > errors_before),
            "a wrong-key request is answered rather than left hanging",
        )
        check(rev["error"][-1].get("code") == "drop_bad_key",
              "the refusal names the bad key", str(rev["error"][-1:]))

        # An offer whose clock ran out is refused even if the link says otherwise.
        second = await sender.share_path(str(src))
        sender.outgoing[second["drop_id"]]["expires"] = 0.0
        errors_before = len(rev["error"])
        await receiver.accept(second["link"], str(dest))
        check(
            await wait_until(lambda: len(rev["error"]) > errors_before),
            "an expired offer is answered",
        )
        check(rev["error"][-1].get("code") == "drop_expired",
              "the refusal names the expiry", str(rev["error"][-1:]))

        # A locally expired link never dials at all.
        expired_code = proto.build_code(
            "d-expired", "a" * 64, [["127.0.0.1", 45001]], "x", "f", 1, time.time() - 1
        )
        check(await receiver.accept(proto.make_link(expired_code), str(dest)) is None
              and rev["error"][-1].get("code") == "drop_expired",
              "an expired link is refused before dialling")

        check(await receiver.accept("garbage", str(dest)) is None
              and rev["error"][-1].get("code") == "drop_bad_code",
              "a malformed code is refused before dialling")
        check(await receiver.accept(second["link"], "") is None
              and rev["error"][-1].get("code") == "drop_no_dest",
              "a missing destination is refused")
    finally:
        await finish(sender, receiver)


async def self_drop_checks(tmp: Path) -> None:
    """A drop shared and received by the same instance must still work.

    Regression: the receiver dialled the code's addresses, which on a solo
    machine all lead back to this very node.  The peer handshake refuses a
    connection to ourselves ("not a Fi.Net peer"), so every self-drop failed
    with «не удалось подключиться к отправителю».  The offer now hands over in
    process through the loopback peer ids — no socket, still sealed and spent.
    """
    print("self-drop (one instance)")
    node = FakeNode("solo")  # no peer: a network dial would return None
    ev = {"shared": [], "progress": [], "done": [], "error": []}
    account = types.SimpleNamespace(nid="solo", name="Solo")
    mgr = DropManager(
        node, account,
        on_shared=ev["shared"].append, on_progress=ev["progress"].append,
        on_done=ev["done"].append, on_error=ev["error"].append,
    )
    node.drop = mgr
    mgr.start()
    try:
        payload = os.urandom(proto.CHUNK_BYTES + 55)
        src = tmp / "self.bin"
        src.write_bytes(payload)
        info = await mgr.share_path(str(src))
        check(info is not None, "a self-share still produces a code")
        dest = tmp / "self_out"
        accepted = await mgr.accept(info["code"], str(dest))
        check(accepted is not None and accepted["offset"] == 0,
              "a self-accept starts at offset 0")
        check(not node.dialed, "a self-drop never dials the network", repr(node.dialed))
        check(await wait_until(lambda: ev["done"]), "the self-drop completes")
        got = dest / "self.bin"
        check(got.exists() and got.read_bytes() == payload,
              "the self-received bytes are identical")
        check(not mgr.outgoing, "the self-drop offer is spent once")
        check(not list(dest.glob("*.part")), "no partial file is left behind")
        check(any(p.get("state") == "sending" for p in ev["progress"])
              and any(p.get("state") == "done" for p in ev["progress"]),
              "the self-drop reports send and receive progress")

        errors_before = len(ev["error"])
        replay = await mgr.accept(info["code"], str(tmp / "self_replay"))
        await wait_until(lambda: len(ev["error"]) > errors_before)
        check(replay is None and len(ev["error"]) > errors_before,
              "a spent self-drop is refused on replay", str(ev["error"][-1:]))
        check(not (tmp / "self_replay" / "self.bin").exists(),
              "a refused self-replay writes nothing")

        ev["done"].clear()
        text_info = await mgr.share_text("привет, это self-drop")
        await mgr.accept(text_info["code"], str(tmp / "self_text"))
        check(await wait_until(lambda: ev["done"]), "a self text drop completes")
        check(ev["done"][-1].get("text") == "привет, это self-drop",
              "the self note arrives verbatim")

        ev["done"].clear()
        folder = tmp / "selfproj"
        (folder / "nested").mkdir(parents=True)
        (folder / "a.txt").write_text("A", encoding="utf-8")
        (folder / "nested" / "b.txt").write_text("B", encoding="utf-8")
        folder_info = await mgr.share_path(str(folder))
        await mgr.accept(folder_info["code"], str(tmp / "self_folder"))
        check(await wait_until(lambda: ev["done"]), "a self folder drop completes")
        extracted = tmp / "self_folder" / "selfproj"
        check((extracted / "a.txt").read_text(encoding="utf-8") == "A"
              and (extracted / "nested" / "b.txt").read_text(encoding="utf-8") == "B",
              "the self folder structure is restored")
        check(not list((tmp / "self_folder").glob("*.part")),
              "no archive partial is left behind")
    finally:
        await mgr.stop()


async def mesh_fallback_checks(tmp: Path) -> None:
    """A drop must ride the mesh when neither side can be dialled.

    The code carries the sender's nID next to its addresses, so a receiver has
    three ways to reach the sender: a link that already exists (direct or
    relayed — the cross-network case), the dial list baked into the code, and
    the mesh itself as a tracker: the request travels by nID through DHT
    lookup and relays, and the answer comes back on whatever connection
    carried it, like a torrent announce and its peers.
    """
    print("mesh fallback: live link, torrent announce, honest failure")

    class MeshPeer:
        def __init__(self, peer_id: str, nid: str) -> None:
            self.peer_id = peer_id
            self.alive = True
            self.profile = {"nid": nid}

    class MeshNode:
        """Manager-to-manager wire with knobs per scenario."""

        def __init__(self, peer_id: str) -> None:
            self.peer_id = peer_id
            self.peer = None
            self.drop = None
            self.dialed: list = []
            self.nid_sends: list = []
            self.peers: dict = {}
            self.dial_ok = False

        def _own_endpoints(self):
            return [("198.51.100.7", 45001)]

        async def dial(self, host, port):
            self.dialed.append((host, port))
            if not self.dial_ok or self.peer is None:
                return None
            return FakeConn(self.peer.peer_id)

        async def send_to_peer(self, peer_id, packet):
            if self.peer is None or self.peer.drop is None:
                return False
            self.peer.drop.handle_packet(self.peer_id, packet)
            return True

        async def send_to_nid(self, nid, packet):
            self.nid_sends.append((nid, packet))
            if self.peer is None or self.peer.drop is None:
                return False
            self.peer.drop.handle_packet(self.peer_id, packet)
            return True

    def pair():
        sev = {"shared": [], "progress": [], "done": [], "error": []}
        rev = {"shared": [], "progress": [], "done": [], "error": []}
        send_node = MeshNode("send-link")
        recv_node = MeshNode("recv-link")
        send_node.peer, recv_node.peer = recv_node, send_node
        sender = DropManager(
            send_node, types.SimpleNamespace(nid="nid-sender", name="Sender"),
            on_shared=sev["shared"].append, on_progress=sev["progress"].append,
            on_done=sev["done"].append, on_error=sev["error"].append,
        )
        receiver = DropManager(
            recv_node, types.SimpleNamespace(nid="nid-recv", name="Receiver"),
            on_shared=rev["shared"].append, on_progress=rev["progress"].append,
            on_done=rev["done"].append, on_error=rev["error"].append,
        )
        send_node.drop, recv_node.drop = sender, receiver
        sender.start()
        receiver.start()
        return sender, receiver, send_node, recv_node, sev, rev

    src = tmp / "mesh.bin"
    payload = os.urandom(200_000)
    src.write_bytes(payload)

    # ── 1. the code carries the sender's nID ───────────────────────────────
    sender, receiver, send_node, recv_node, sev, rev = pair()
    info = await sender.share_path(str(src))
    record = proto.parse_code(info["code"])
    check(record.get("sender_nid") == "nid-sender",
          "the code carries the sender's nID", str(record.get("sender_nid")))

    # ── 2. an existing mesh link wins over dialling ────────────────────────
    recv_node.peers = {"mesh-link": MeshPeer("mesh-link", "nid-sender")}
    dest = tmp / "mesh-live"
    accepted = await receiver.accept(info["code"], str(dest))
    check(accepted is not None, "an already-connected sender is used as-is")
    check(not recv_node.dialed, "no dial is attempted when the link exists",
          repr(recv_node.dialed))
    got = await wait_until(lambda: rev["done"])
    check(got, "the transfer completes over the existing link")
    check((dest / "mesh.bin").read_bytes() == payload,
          "the bytes arrived intact over the mesh link")

    # ── 3. nothing dialable: the request travels by nID (torrent announce) ─
    sender, receiver, send_node, recv_node, sev, rev = pair()
    info = await sender.share_path(str(src))
    recv_node.peers = {}
    recv_node.dial_ok = False
    dest = tmp / "mesh-announce"
    accepted = await receiver.accept(info["code"], str(dest))
    check(accepted is not None,
          "with no dialable address the receive still starts")
    check(bool(recv_node.nid_sends)
          and recv_node.nid_sends[0][0] == "nid-sender",
          "the request is announced to the sender by nID",
          repr([(n, p.get("action")) for n, p in recv_node.nid_sends[:2]]))
    got = await wait_until(lambda: rev["done"])
    check(got, "the torrent path completes without any direct connection")
    check((dest / "mesh.bin").read_bytes() == payload,
          "the bytes arrived intact over the announce path")

    # ── 4. no nID and no reachable address: say so, do not hang ────────────
    sender, receiver, send_node, recv_node, sev, rev = pair()
    info = await sender.share_path(str(src))
    plain = proto.build_code(
        info["drop_id"], info.get("code") and proto.parse_code(info["code"])["key"],
        [["198.51.100.7", 45001]], "mesh.bin", "f", len(payload), 9e18,
    )
    dest = tmp / "mesh-none"
    accepted = await receiver.accept(plain, str(dest))
    check(accepted is None and rev["error"],
          "a code with no nID and dead addresses fails honestly")
    check(rev["error"][-1].get("code") == "drop_unreachable",
          "and reports unreachable, not a hang", str(rev["error"][-1].get("code")))


async def shared_conn_checks() -> None:
    """The dial winner must survive duplicate results.

    Regression: several addresses of one sender settle on the *same* adopted
    PeerConnection.  ``_connect`` used to close every result after the first,
    so a duplicate that was the very same object closed the winner's socket —
    the transfer then failed with drop_unreachable even though a live link had
    been found.  Only a genuinely different connection may be discarded.
    """
    print("shared connection across addresses")

    class SharedNode:
        def __init__(self) -> None:
            self.conn = FakeConn("one-peer")
            self.dialed: list = []

        async def dial(self, host, port):
            self.dialed.append((host, port))
            await asyncio.sleep(0.01)
            return self.conn  # every address adopts the same connection

    node = SharedNode()
    mgr = DropManager(node, types.SimpleNamespace(nid="n", name="x"))
    conn = await mgr._connect([
        ["127.0.0.1", 45001], ["192.0.2.10", 45001], ["203.0.113.9", 45001],
    ])
    check(conn is node.conn, "the shared connection is chosen as the winner")
    check(conn.alive and not conn.closed,
          "a duplicate result does not close the winner", f"closed={conn.closed}")
    check(len(node.dialed) == 3, "every address was still tried", repr(node.dialed))


# ── the tab ─────────────────────────────────────────────────────────────────
class FakeSignal:
    def __init__(self) -> None:
        self._slots = []

    def connect(self, slot) -> None:
        self._slots.append(slot)

    def emit(self, *args) -> None:
        for slot in list(self._slots):
            slot(*args)


class FakeNetwork:
    def __init__(self) -> None:
        self.drop_shared = FakeSignal()
        self.drop_progress = FakeSignal()
        self.drop_done = FakeSignal()
        self.drop_error = FakeSignal()
        self.commands = []

    def submit(self, cmd) -> None:
        self.commands.append(dict(cmd))


def ui_checks() -> None:
    print("tab")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    net = FakeNetwork()
    view = DropView(None, net)
    try:
        check(view.code_view.isReadOnly(), "the drop code field is read-only")
        check(not view.share_panel.isVisible(), "the code panel is hidden before a share")

        code = proto.build_code(
            "ui-drop", "k" * 64, [["127.0.0.1", 45001]], "ui.bin", "f", 10, time.time() + 600
        )
        link = proto.make_link(code)
        net.drop_shared.emit(
            {"drop_id": "ui-drop", "code": code, "link": link, "name": "ui.bin",
             "kind": "f", "size": 10, "expires": time.time() + 600}
        )
        check(view.code_view.text() == code,
              "the tab shows the bare code, not a dead link", view.code_view.text()[:40])
        check(not view.code_view.text().startswith("finet://"),
              "no finet:// link is offered to the user")
        check(bool(view.share_expiry.text()), "the tab shows when the link expires")
        pixmap = qr_pixmap(view.code_view.text())
        if pixmap.isNull():
            print("  [ok] QR encoder unavailable; the copyable link is the fallback")
        else:
            check(view.qr_label.pixmap() is not None, "the tab shows a QR square")

        net.drop_progress.emit(
            {"drop_id": "ui-drop", "direction": "receive", "name": "ui.bin",
             "kind": "f", "transferred": 5, "total": 10, "state": "receiving"}
        )
        check(view.receive_bar.value() == 500, "receive progress reaches the bar")
        net.drop_progress.emit(
            {"drop_id": "ui-drop", "direction": "send", "name": "ui.bin",
             "kind": "f", "transferred": 10, "total": 10, "state": "sending"}
        )
        check(view.share_bar.value() == 1000, "send progress reaches the bar")
        net.drop_progress.emit(
            {"drop_id": "ui-drop", "direction": "send", "name": "ui.bin",
             "kind": "f", "transferred": 4, "total": 10, "state": "sending"}
        )
        check(view.share_bar.value() == 400, "a later send update moves the bar")
        net.drop_shared.emit(
            {"drop_id": "ui-drop", "code": code, "link": link, "name": "ui.bin",
             "kind": "f", "size": 10, "expires": time.time() + 600,
             "fw_ok": True, "local_ok": True}
        )
        check(view.share_bar.value() == 400,
              "a firewall update does not restart a transfer in progress")
        net.drop_progress.emit(
            {"drop_id": "ui-drop", "direction": "send", "name": "ui.bin",
             "kind": "f", "transferred": 10, "total": 10, "state": "done"}
        )
        net.drop_shared.emit(
            {"drop_id": "ui-drop", "code": code, "link": link, "name": "ui.bin",
             "kind": "f", "size": 10, "expires": time.time() + 600,
             "fw_ok": True, "local_ok": True}
        )
        check(not view.btn_copy.isEnabled(),
              "a late share update does not resurrect a spent code")

        net.drop_done.emit(
            {"drop_id": "ui-drop", "direction": "receive", "name": "note.txt",
             "kind": "x", "size": 5, "path": str(Path(tempfile.gettempdir()) / "note.txt"),
             "text": "hello"}
        )
        check(view.text_result.toPlainText() == "hello" and view.text_result.isVisibleTo(view),
              "a received note is shown in the tab")
        check(view.btn_open.isEnabled(), "the received item can be opened in its folder")

        net.drop_error.emit({"direction": "receive", "code": "drop_bad_code"})
        check("drop_bad_code" not in view.receive_status.text(),
              "an error is translated rather than printed as a key")

        view.text_edit.setPlainText("note to self")
        view._send_text()
        check(
            net.commands and net.commands[-1].get("op") == "drop_share"
            and net.commands[-1].get("text") == "note to self",
            "the tab submits text through the network thread",
        )
        view.retranslate()
        check(True, "retranslate completes")
    finally:
        view.deleteLater()
        app.processEvents()


def dispatch_checks() -> None:
    """The tab's commands must actually reach the transfer engine.

    Regression: ``_handle_cmd`` used to pass a *coroutine object* to
    ``_spawn``, which calls its argument as a factory.  The TypeError was
    swallowed by the command pump, so sharing sat at "preparing the file"
    forever with no code and no error.  Calling the dispatcher through the real
    ``NetworkThread`` here pins the factory contract.
    """
    print("dispatch")
    from finet.network.thread import NetworkThread

    class FakeDrop:
        def __init__(self) -> None:
            self.calls: list[tuple] = []

        async def share_text(self, text: str, name: str = "") -> None:
            self.calls.append(("text", text, name))

        async def share_path(self, path: str) -> None:
            self.calls.append(("path", path))

        async def accept(self, code: str, dest: str = "") -> None:
            self.calls.append(("accept", code, dest))

        async def cancel(self, drop_id: str, direction: str = "") -> None:
            self.calls.append(("cancel", drop_id, direction))

    async def scenario() -> FakeDrop:
        thread = NetworkThread(types.SimpleNamespace(nid="drop-dispatch-test", linklocal=""))
        thread.node = object()  # the drop commands only touch ``thread.drop``
        fake = FakeDrop()
        thread.drop = fake
        await thread._handle_cmd({"op": "drop_share", "text": "hello", "name": "note"})
        await thread._handle_cmd({"op": "drop_share", "path": "C:/tmp/a.bin"})
        await thread._handle_cmd({"op": "drop_accept", "code": "finet://drop/x", "dest": "C:/tmp"})
        await thread._handle_cmd({"op": "drop_cancel", "drop_id": "d1", "direction": "send"})
        await asyncio.sleep(0.05)
        return fake

    fake = asyncio.run(scenario())
    check(
        ("text", "hello", "note") in fake.calls,
        "a text share command runs the transfer engine",
        str(fake.calls),
    )
    check(
        ("path", "C:/tmp/a.bin") in fake.calls,
        "a file share command runs the transfer engine",
        str(fake.calls),
    )
    check(
        ("accept", "finet://drop/x", "C:/tmp") in fake.calls,
        "an accept command runs the transfer engine",
        str(fake.calls),
    )
    check(
        ("cancel", "d1", "send") in fake.calls,
        "a cancel command runs the transfer engine",
        str(fake.calls),
    )


async def sender_binding_checks(tmp: Path) -> None:
    """A clear drop id must not let a bystander steer somebody else's drop."""
    print("sender binding")
    node = FakeNode("peer-a")
    mgr = DropManager(node, types.SimpleNamespace(nid="nid-sender", name="x"))
    part = tmp / "spoof.part"
    sidecar = tmp / "spoof.part.json"
    handle = open(part, "w+b")
    inc = {
        "drop_id": "spoof1", "key": "k" * 64, "peer_id": "peer-a",
        "sender_nid": "nid-sender", "name": "x.bin", "kind": "f", "size": 1,
        "closed": False, "queue": asyncio.Queue(), "fh": handle,
        "part": part, "sidecar": sidecar, "received": 0, "failed": "",
        "done_event": asyncio.Event(), "done_reason": "",
    }
    mgr.incoming["spoof1"] = inc
    mgr.handle_packet("peer-b", {"action": "drop_deny", "payload": {
        "drop_id": "spoof1", "reason": "drop_not_found"}})
    await asyncio.sleep(0)
    check("spoof1" in mgr.incoming and not inc.get("done_reason"),
          "a refusal from another connection is ignored")
    mgr.handle_packet("peer-b", {"action": "drop_chunk", "payload": {
        "drop_id": "spoof1", "s": "s1", "index": 0, "blob": "x"}})
    check(inc["queue"].empty(), "a data packet from another connection is ignored")
    mgr.handle_packet("peer-a", {"action": "drop_cancel", "payload": {
        "drop_id": "spoof1", "blob": "not-a-seal"}})
    await asyncio.sleep(0.05)
    check("spoof1" in mgr.incoming, "an unauthenticated cancel is ignored")
    sealed = proto.seal_control(inc["key"], "spoof1", "cancel", {"ok": True})
    mgr.handle_packet("peer-a", {"action": "drop_cancel", "payload": {
        "drop_id": "spoof1", "blob": sealed}})
    await asyncio.sleep(0.05)
    check("spoof1" not in mgr.incoming, "the sealed cancel from the sender still works")
    await mgr.stop()


def main() -> int:
    code_checks()
    crypto_checks()
    with tempfile.TemporaryDirectory(prefix="finet-drop-test-") as raw:
        tmp = Path(raw)
        filesystem_checks(tmp)
        asyncio.run(endpoint_checks())
        asyncio.run(file_text_folder_checks(tmp))
        asyncio.run(resume_checks(tmp))
        asyncio.run(refusal_checks(tmp))
        asyncio.run(self_drop_checks(tmp))
        asyncio.run(mesh_fallback_checks(tmp))
        asyncio.run(sender_binding_checks(tmp))
    asyncio.run(shared_conn_checks())
    dispatch_checks()
    ui_checks()

    print(f"{checks - failed}/{checks} checks passed")
    print("RESULT: PASS" if not failed else "RESULT: FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
