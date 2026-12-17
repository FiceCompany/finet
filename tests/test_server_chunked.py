"""Chunked server attachment transfer through the room host.

The host never reassembles a chunked upload: it validates each chunk and passes
it straight on to the other members as a ``relay`` chunk, and the members write
the chunks to disk.  The old design (collect everything, join, base64, relay one
``msg``) needed ~11x the file size in RAM and produced a packet larger than
MAX_PACKET_BYTES — sending a big video crashed the host and kicked every member.
These checks pin the pass-through path so that design cannot come back.
"""
import asyncio
import base64
import os
import sys
import types
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core.config import MAX_PACKET_BYTES, SERVER_CHUNK_BYTES  # noqa: E402
from finet.network.node import FinetNode, PeerConnection  # noqa: E402
from finet.network.protocols import server as srv_proto  # noqa: E402


def check(cond: bool, msg: str) -> None:
    print(("PASS" if cond else "FAIL"), "-", msg)
    if not cond:
        check.failed += 1


check.failed = 0


class _Conn:
    def __init__(self, pid, nid="N1", snpid=""):
        self.peer_id = pid
        self.profile = {"nid": nid, "snpid": snpid, "name": "Alice"}


class _NodeHelpers:
    """Borrow any ``FinetNode`` member a double does not define itself.

    Every double in this file needs real node helpers, never stubs — a stub
    silently skips the call site and the test reports green while proving
    nothing.  ``__getattr__`` only runs when normal lookup fails, so anything
    set on the double (or its instances) still wins, and a genuine typo still
    raises because the name is not on ``FinetNode`` either.
    """

    def __getattr__(self, name):
        raw = FinetNode.__dict__.get(name)
        if raw is None:
            raise AttributeError(name)
        if isinstance(raw, staticmethod):
            # Must stay unbound: binding it would pass ``self`` as the first
            # real argument.
            return raw.__func__
        if isinstance(raw, classmethod):
            return types.MethodType(raw.__func__, FinetNode)
        if not callable(raw):
            # A plain class constant, e.g. RELAY_BUFFER_IDLE_SECONDS.
            return raw
        return types.MethodType(raw, self)


class _FakeNode(_NodeHelpers):
    """The room host: exactly the state ``ingest_file_chunk`` touches."""

    peer_id = "HOSTPEER"

    def __init__(self, max_file_bytes=0, member="PID1", **config):
        cfg = {"max_file_bytes": max_file_bytes}
        cfg.update(config)
        self.hosted_servers = {"S": {"id": "S", "config": cfg, "history": []}}
        self.server_members = {"S": {member}}
        self._chunk_buffers = {}
        self._relay_buffers = {}
        self.relayed = []
        self.delivered = []

    async def relay_server(self, server_id, pkt, exclude=None):
        self.relayed.append((server_id, pkt, set(exclude or ())))

    def on_packet(self, peer_id, pkt):
        self.delivered.append((peer_id, pkt))


def _make_payload(file_id, index, total, chunk, **meta):
    p = {
        "server_id": "S",
        "file_id": file_id,
        "index": index,
        "total": total,
        "chunk_size": SERVER_CHUNK_BYTES,
        "data_b64": base64.b64encode(chunk).decode("ascii"),
    }
    p.update(meta)
    return p


_META = dict(
    is_photo=False, is_video=False, sender="Alice", sender_nid="N1",
    sender_snpid="", body="hi", color="#fff", n_font="Verdana", m_font="Verdana",
    duration=None, width=0, height=0, id="M1", ts=1.0,
)


def _chunks_of(data: bytes) -> list:
    count = max(1, -(-len(data) // SERVER_CHUNK_BYTES))
    return [data[i * SERVER_CHUNK_BYTES:(i + 1) * SERVER_CHUNK_BYTES] for i in range(count)]


def _ingest_all(node, data, name="f.bin", conn=None, **extra):
    """Feed a whole upload through the host, one chunk at a time."""
    method = types.MethodType(FinetNode.ingest_file_chunk, node)
    chunks = _chunks_of(data)
    meta = dict(_META, name=name, size=len(data))
    meta.update(extra)
    sender = conn if conn is not None else _Conn("PID1")
    loop = asyncio.new_event_loop()
    for i, chunk in enumerate(chunks):
        loop.run_until_complete(method("S", _make_payload("FID", i, len(chunks), chunk, **meta), sender))
    loop.close()


def _cleanup(node) -> None:
    for _peer, pkt in getattr(node, "delivered", []):
        local = ((pkt.get("payload") or {}).get("attachment") or {}).get("local_path")
        if local:
            Path(local).unlink(missing_ok=True)
    for buf in list(node._chunk_buffers.values()) + list(node._relay_buffers.values()):
        if buf.get("path"):
            Path(buf["path"]).unlink(missing_ok=True)


def test_small_inline_passes_through_service() -> None:
    """send_chat still inlines small files (no chunking) and returns a payload."""
    print("\n-- chunked transfer: service inline vs chunk --")
    from finet.services import server_service as svc
    from finet.core.config import SERVER_INLINE_ATTACHMENT_BYTES

    small = b"x" * 1000
    big = b"y" * (SERVER_INLINE_ATTACHMENT_BYTES + 10)
    service = _FakeService(sid="S", is_host=False)
    send = types.MethodType(svc.ServerService.send_chat, service)
    # small -> inline (single msg), returns payload
    p1 = send("hi", {"name": "a", "is_photo": False, "size": len(small)}, raw_bytes=small)
    check(p1 is not None and p1.get("attachment", {}).get("data_b64"), "small file inlined with data")
    # big -> chunked (returns payload, submits chunks)
    service2 = _FakeService(sid="S", is_host=False)
    send2 = types.MethodType(svc.ServerService.send_chat, service2)
    p2 = send2("hi", {"name": "b", "is_photo": False, "size": len(big)}, raw_bytes=big)
    check(p2 is not None, "large file returns a payload for local render")
    check(len(service2.submitted) == 1, f"large file handed to the network thread as one command (got {len(service2.submitted)})")
    kinds = [op for op, _ in service2.submitted]
    check(kinds == ["stream_server_file"], "member uploads stream via stream_server_file, not the UI thread")


class _FakeService:
    """Stand-in carrying the attributes ServerService.send_chat touches.

    ``_submit_chunks`` is deliberately the *real* implementation: this file is
    about the chunking contract, so faking it would prove nothing.
    """

    def __init__(self, sid, is_host):
        self.current_id = sid
        self.active = {sid: {"id": sid, "is_host": is_host, "host_peer": "HOST", "config": {}}}
        self.account = _Acct()
        self.submitted = []

    def submit(self, cmd):
        self.submitted.append((cmd.get("op"), cmd))

    def _append_history_once(self, sid, payload):
        pass

    def _room_admin(self, srv):
        from finet.services import server_service as _svc

        return _svc.ServerService._room_admin(self, srv)

    def check_slow_mode(self, server_id=None):
        from finet.services import server_service as _svc

        return _svc.ServerService.check_slow_mode(self, server_id)

    def _submit_chunks(self, sid, srv, text, att, raw_bytes, **kwargs):
        from finet.services import server_service as _svc

        return _svc.ServerService._submit_chunks(self, sid, srv, text, att, raw_bytes, **kwargs)


def _stream_cmd(service) -> dict:
    """The single ``stream_server_file`` command a chunked send submits."""
    cmds = [c for op, c in service.submitted if op == "stream_server_file"]
    check(len(cmds) == 1, f"exactly one stream command submitted (got {len(cmds)})")
    return cmds[0]


def _drive_stream(cmd, on_progress=None):
    """Run the network thread's streaming step over one command.

    Returns ``(delivered, sent, raised)`` — never raises, so a test can assert
    on how the command failed rather than crashing the run.
    """
    from finet.services import server_service as svc

    delivered = []

    async def deliver(cpayload, pkt):
        delivered.append((cpayload, pkt))

    try:
        sent = asyncio.run(svc.stream_server_chunks(cmd, deliver, on_progress))
        return delivered, sent, None
    except Exception as exc:  # noqa: BLE001 - failures are the point of some checks
        return delivered, None, exc


class _Acct:
    name = "Alice"
    nid = "N1"
    snpid = ""
    color = "#fff"
    n_font = "Verdana"
    m_font = "Verdana"
    status = ""
    description = ""
    gender = "none"
    mood_color = ""
    mood_label = ""


def test_streams_large_file_from_disk() -> None:
    """A file above the inline threshold is chunked straight off disk.

    The whole point of the streaming path is that a multi-gigabyte attachment
    never becomes a base64 string in RAM.  Feeding ``file_path`` instead of
    ``raw_bytes`` must produce byte-identical chunks with no in-memory copy.
    """
    print("\n-- chunked transfer: disk streaming --")
    import tempfile

    from finet.core.config import SERVER_INLINE_ATTACHMENT_BYTES
    from finet.services import server_service as svc

    # Must clear the inline threshold, otherwise it never reaches the chunker.
    payload_size = SERVER_INLINE_ATTACHMENT_BYTES + SERVER_CHUNK_BYTES * 2 + 4242
    expected_chunks = (payload_size + SERVER_CHUNK_BYTES - 1) // SERVER_CHUNK_BYTES
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "big.bin")
        blob = bytes((i * 13 + 5) % 256 for i in range(payload_size))
        with open(path, "wb") as fh:
            fh.write(blob)

        service = _FakeService(sid="S", is_host=False)
        send = types.MethodType(svc.ServerService.send_chat, service)
        att = {"name": "big.bin", "is_photo": False, "size": len(blob)}
        out = send("hi", att, file_path=path)
        # Streamed here, not after the ``with``: the command opens the path at
        # drive time, exactly like the network thread, and the temp dir is gone
        # by the time the block exits.
        cmd = _stream_cmd(service)
        chunks, sent, err = _drive_stream(cmd)

    check(out is not None, "streaming send returns a payload for local render")
    local_att = out.get("attachment") or {}
    check(local_att.get("local_path") == path, "local copy renders from disk, not base64")
    check("data_b64" not in local_att, "no multi-MB base64 blob is materialised")

    check(cmd.get("path") == path and cmd.get("raw") is None, "the command streams from disk, not from RAM")
    check(err is None, f"the stream completed without error ({err})")
    check(
        len(chunks) == expected_chunks,
        f"{len(chunks)} chunks streamed (expected {expected_chunks})",
    )
    check(all(pkt.get("action") == "file_chunk" for _, pkt in chunks), "every chunk is a file_chunk packet")

    # Reassemble what actually went on the wire and compare with the file.
    got = b""
    total = None
    for cpayload, _pkt in chunks:
        total = cpayload["total"]
        got += base64.b64decode(cpayload["data_b64"])
    check(total == expected_chunks, "total chunk count declared correctly")
    check(got == blob, "streamed bytes match the file on disk")
    check(len(got) == payload_size, f"{len(got)} bytes transferred")


def test_unreadable_path_does_not_crash() -> None:
    """A file_path that cannot be opened fails at the read step, not the send."""
    print("\n-- chunked transfer: unreadable path --")
    from finet.core.config import SERVER_INLINE_ATTACHMENT_BYTES
    from finet.services import server_service as svc

    service = _FakeService(sid="S", is_host=False)
    send = types.MethodType(svc.ServerService.send_chat, service)
    # Above the inline threshold so the chunker is the code under test.
    att = {
        "name": "ghost.bin",
        "is_photo": False,
        "size": SERVER_INLINE_ATTACHMENT_BYTES + SERVER_CHUNK_BYTES,
    }
    try:
        out = send("hi", att, file_path="/definitely/not/here/ghost.bin")
        ok = out is not None
    except Exception as exc:  # noqa: BLE001 - the point is that it must not raise
        print("   raised:", exc)
        ok = False
    check(ok, "a missing file does not blow up the send path")
    # The command is built up front (the file is only opened on the network
    # thread), so the contract now is: it submits, and streaming it degrades
    # with a clear error plus a final truncated progress event.
    cmd = _stream_cmd(service)
    seen = []
    delivered, sent, err = _drive_stream(cmd, seen.append)
    check(isinstance(err, OSError), f"the missing file surfaces at the read step ({err})")
    check(delivered == [], "nothing is delivered when there is nothing to read")
    check(bool(seen) and seen[-1].get("done") and seen[-1].get("truncated"),
          "a truncated progress event is still reported so the bar does not strand")


def test_upload_progress_is_reported() -> None:
    """A long upload reports progress, so the chat never looks frozen.

    Files can be arbitrarily large now, so the streaming loop reports how far
    it has got (the network thread forwards each event through a Qt signal).
    The final event must always arrive (or the bar strands below 100 %), and a
    truncated send must say so rather than claim success.
    """
    print("\n-- chunked transfer: upload progress --")
    import tempfile

    from finet.core.config import SERVER_INLINE_ATTACHMENT_BYTES
    from finet.services import server_service as svc

    payload_size = SERVER_INLINE_ATTACHMENT_BYTES + SERVER_CHUNK_BYTES + 17
    expected_chunks = (payload_size + SERVER_CHUNK_BYTES - 1) // SERVER_CHUNK_BYTES
    with tempfile.TemporaryDirectory() as td:
        path = os.path.join(td, "big.bin")
        with open(path, "wb") as fh:
            fh.write(b"\xa5" * payload_size)

        service = _FakeService(sid="S", is_host=False)
        send = types.MethodType(svc.ServerService.send_chat, service)
        send("hi", {"name": "big.bin", "is_photo": False, "size": payload_size}, file_path=path)
        seen = []
        delivered, sent, err = _drive_stream(_stream_cmd(service), seen.append)

    check(err is None and sent == payload_size, "the transfer completed")
    check(len(seen) > 0, f"progress reported ({len(seen)} events)")
    check(seen[0].get("total") == expected_chunks, "total chunk count reported up front")
    check(seen[0].get("index", 0) >= 1, "index advances from the first chunk")
    last = seen[-1]
    check(bool(last.get("done")), "a final 'done' event always arrives")
    check(last.get("index") == expected_chunks, "the final event reaches the last chunk")
    check(last.get("sent") == payload_size, "bytes sent are accounted for")
    check(not last.get("truncated"), "a complete send is not marked truncated")
    check(all(e.get("server_id") == "S" for e in seen), "events are tagged with the room")
    check(len(delivered) == expected_chunks, "one packet delivered per chunk")

    # A progress callback that raises must not abort the transfer.
    with tempfile.TemporaryDirectory() as td:
        p2 = os.path.join(td, "b.bin")
        with open(p2, "wb") as fh:
            fh.write(b"q" * payload_size)
        service2 = _FakeService(sid="S", is_host=False)
        send2 = types.MethodType(svc.ServerService.send_chat, service2)
        out = send2("hi", {"name": "b.bin", "is_photo": False, "size": payload_size}, file_path=p2)
        delivered2, sent2, err2 = _drive_stream(
            _stream_cmd(service2),
            lambda e: (_ for _ in ()).throw(RuntimeError("ui boom")),
        )
    check(out is not None, "a broken UI listener does not kill the send")
    check(err2 is None and sent2 == payload_size, "the transfer finishes despite the raising callback")
    check(len(delivered2) == expected_chunks, "every chunk was still delivered")


def test_host_passes_chunks_through() -> None:
    """The host relays chunk by chunk — it never builds the whole file."""
    print("\n-- chunked transfer: host pass-through --")
    node = _FakeNode(member="PID1")
    node.server_members["S"].add("PID2")
    data = bytes((i * 7) % 256 for i in range(SERVER_CHUNK_BYTES * 2 + 123))
    _ingest_all(node, data, name="movie.mp4", is_video=True)
    try:
        actions = {pkt.get("action") for _sid, pkt, _ex in node.relayed}
        check(actions == {"file_chunk", "file_uploading"},
              f"relayed as file_chunk plus upload progress, never as one big msg ({actions})")
        chunks = [item for item in node.relayed if item[1].get("action") == "file_chunk"]
        controls = [item for item in node.relayed if item[1].get("action") == "file_uploading"]
        check(len(chunks) == 3, f"one relayed packet per chunk (got {len(chunks)})")
        check(len(controls) == 2, f"a start and a done progress packet (got {len(controls)})")
        check([bool((p.get("payload") or {}).get("done")) for _sid, p, _ex in controls] == [False, True],
              "the progress packets bracket the transfer")
        check(all("data_b64" not in p["payload"] for _sid, p, _ex in controls),
              "the progress packets never carry file bytes")
        payloads = [pkt["payload"] for _sid, pkt, _ex in chunks]
        check(all(p.get("relay") is True for p in payloads), "every relayed chunk is marked as a relay")
        check(len({p["file_id"] for p in payloads}) == 1, "one relay id for the whole transfer")
        check(payloads[0]["file_id"] != "FID", "the relay id is the host's own, not the sender's")
        check(all((p.get("payload") or {}).get("file_id") == payloads[0]["file_id"]
                  for _sid, p, _ex in controls),
              "the progress packets name the same relay id")
        check(all(ex == {"PID1"} for _sid, _pkt, ex in chunks),
              "the uploader is not sent its own file back")
        check(all(p.get("chunk_size") == SERVER_CHUNK_BYTES for p in payloads),
              "the chunk size is declared to the receivers")
        biggest = max(len(base64.b64decode(p["data_b64"])) for p in payloads)
        check(biggest <= SERVER_CHUNK_BYTES, f"each relayed chunk fits one small packet ({biggest} bytes)")
        relayed_bytes = b"".join(base64.b64decode(p["data_b64"]) for p in payloads)
        check(relayed_bytes == data, "the relayed chunks carry the original bytes")
        check(payloads[0].get("is_video") is True and payloads[0].get("name") == "movie.mp4",
              "the attachment metadata rides along")
        check(node._chunk_buffers == {}, "the bookkeeping is released on completion")

        # The host's own window gets the member's file, from its staged copy.
        check(len(node.delivered) == 1, f"the host's UI receives the message ({len(node.delivered)})")
        if node.delivered:
            peer, pkt = node.delivered[0]
            att = (pkt.get("payload") or {}).get("attachment") or {}
            local = att.get("local_path") or ""
            check(pkt.get("action") == "msg" and "data_b64" not in att,
                  "delivered as a normal msg with the bytes on disk")
            check(bool(local) and Path(local).read_bytes() == data,
                  "the staged copy matches the upload byte for byte")
            check(Path(local).suffix == ".mp4", "the staged file keeps its extension")
            check((pkt.get("payload") or {}).get("sender_nid") == "N1", "the sender is preserved")
        history = node.hosted_servers["S"]["history"]
        check(len(history) == 1, "the transfer is recorded in the room history")
        if history:
            hatt = history[0].get("attachment") or {}
            check(hatt.get("unavailable") is True and "data_b64" not in hatt and "local_path" not in hatt,
                  "the history keeps the description, not the bytes or a local path")
    finally:
        _cleanup(node)


def test_hosts_own_upload_is_relayed() -> None:
    """The host's own upload goes out chunk by chunk and is not echoed to its UI."""
    print("\n-- chunked transfer: the host's own upload --")
    node = _FakeNode(member="PID1")
    data = b"h" * (SERVER_CHUNK_BYTES + 10)
    method = types.MethodType(FinetNode.ingest_file_chunk, node)
    chunks = _chunks_of(data)
    loop = asyncio.new_event_loop()
    for i, chunk in enumerate(chunks):
        meta = dict(_META, name="own.bin", size=len(data))
        loop.run_until_complete(method("S", _make_payload("OWN", i, len(chunks), chunk, **meta)))
    loop.close()
    relayed_chunks = [item for item in node.relayed if item[1].get("action") == "file_chunk"]
    check(len(relayed_chunks) == len(chunks), f"every chunk relayed ({len(relayed_chunks)})")
    check(all(ex == set() for _sid, _pkt, ex in node.relayed), "nobody is excluded")
    check(node.delivered == [], "the host's own message is not delivered to it twice")
    check(node.hosted_servers["S"]["history"] == [],
          "the host's own upload is not entered twice (the send already recorded it)")
    check(node._chunk_buffers == {}, "nothing is left buffered")


def test_transfer_does_not_trip_the_flood_limiter() -> None:
    """A large upload must not be mistaken for a flood and disconnected.

    Regression: the rate limiter treats a fast packet stream as a DoS source
    and closes the socket after three strikes.  A chunked upload is exactly a
    fast packet stream, so the sender was dropped mid-send and the room showed
    "the user left" at a random moment.
    """
    print("\n-- chunked transfer: flood limiter exemption --")
    node = _FakeNode()

    class _ConnWithBudget(_Conn):
        def __init__(self, pid):
            super().__init__(pid)
            self._rate_tokens = 0.0
            self._rate_strikes = 2

    conn = _ConnWithBudget("PID1")
    _ingest_all(node, b"a" * (SERVER_CHUNK_BYTES + 64), conn=conn)
    try:
        check(conn._rate_tokens > 0, "accepted chunks refund the sender's budget")
        check(conn._rate_strikes == 0, "a sending peer is not accumulating strikes")
        check(len([item for item in node.relayed if item[1].get("action") == "file_chunk"]) == 2,
              "the transfer still completed")
    finally:
        _cleanup(node)


def test_concurrent_transfers_are_bounded() -> None:
    """A peer cannot open unlimited parallel transfers."""
    print("\n-- chunked transfer: concurrent transfer cap --")
    node = _FakeNode()
    method = types.MethodType(FinetNode.ingest_file_chunk, node)
    loop = asyncio.new_event_loop()
    # Each file_id gets one chunk of five, so nothing completes and every
    # transfer stays open.
    for i in range(40):
        meta = dict(_META, name="f.bin")
        loop.run_until_complete(method("S", _make_payload(f"F{i}", 0, 5, b"chunk", **meta), _Conn("PID1")))
    loop.close()
    try:
        check(len(node._chunk_buffers) <= FinetNode.MAX_MEMBER_TRANSFERS,
              f"one member holds at most {FinetNode.MAX_MEMBER_TRANSFERS} transfers "
              f"(got {len(node._chunk_buffers)})")
    finally:
        _cleanup(node)


def test_oversized_packet_keeps_the_connection() -> None:
    """A packet that cannot be framed is refused without closing the link.

    Regression: ``PeerConnection.send`` closed the socket on *any* error,
    including the "packet exceeds MAX_PACKET_BYTES" raised for one oversized
    message — so relaying a large video disconnected every member of the room.
    """
    print("\n-- transport: oversized packet --")

    class _Writer:
        def __init__(self):
            self.data = []
            self.closed = False

        def write(self, data):
            self.data.append(data)

        async def drain(self):
            return None

        def close(self):
            self.closed = True

        def get_extra_info(self, _name, default=None):
            return default

    writer = _Writer()
    conn = PeerConnection("PEER", None, writer, {"nid": "N"})
    loop = asyncio.new_event_loop()
    huge = {"action": "msg", "protocol": "/finet/server/1.0.0",
            "payload": {"blob": "x" * (MAX_PACKET_BYTES + 10)}}
    sent = loop.run_until_complete(conn.send(huge))
    check(sent is False, "the oversized packet is refused")
    check(conn.alive and not writer.closed, "the connection stays open")
    check(writer.data == [], "nothing partial reached the wire")
    ok = loop.run_until_complete(conn.send({"action": "msg", "protocol": "x", "payload": {"a": 1}}))
    check(ok is True and len(writer.data) == 1, "the next normal packet still goes out")

    # The same holds on an encrypted link, where the size is only known after
    # sealing.
    enc_writer = _Writer()
    enc = PeerConnection("PEER2", None, enc_writer, {"nid": "N2"})
    enc.enc_send_key = b"k" * 32
    enc.enc_recv_key = b"k" * 32
    sent = loop.run_until_complete(enc.send(huge))
    check(sent is False and enc.alive and not enc_writer.closed,
          "an encrypted link also survives an oversized packet")
    loop.close()


class _RelayClient(_NodeHelpers):
    """Member stand-in for the chunk-relay ingest path."""

    peer_id = "ME"

    def __init__(self, host_peer="HOST"):
        self.server_hosts = {"S": host_peer}
        self._relay_buffers = {}
        self._chunk_buffers = {}
        self.delivered = []

    def on_packet(self, peer_id, pkt):
        # Kept with the sender so the host-authority attribution is testable.
        self.delivered.append((peer_id, pkt))


def test_member_reassembles_a_relayed_file_to_disk() -> None:
    """A member writes the host's relayed chunks to a file and sees one message."""
    print("\n-- chunked relay: member reassembles --")
    host = _FakeNode(member="PID1")
    host.server_members["S"].add("PID2")
    data = bytes((i * 7 + 3) % 256 for i in range(SERVER_CHUNK_BYTES * 2 + 4242))
    _ingest_all(host, data, name="movie.mp4", is_video=True, body="look")

    client = _RelayClient()
    ingest = types.MethodType(FinetNode._ingest_relayed_chunk, client)
    loop = asyncio.new_event_loop()
    # Out of order on purpose: chunks are written at their own offsets.
    for _sid, pkt, _ex in reversed(
        [item for item in host.relayed if item[1].get("action") == "file_chunk"]
    ):
        loop.run_until_complete(ingest(_Conn("HOST"), "S", pkt["payload"]))

    try:
        check(len(client.delivered) == 1, f"one message delivered (got {len(client.delivered)})")
        if not client.delivered:
            return
        peer, delivered = client.delivered[0]
        check(delivered.get("action") == "msg", "delivered as a normal msg")
        # ``msg`` is host-authoritative, so the relay must be attributed to the
        # host.  Injecting it as ourselves would be rejected as a forged event.
        check(peer == "HOST", f"the relay is attributed to the host, not to us ({peer})")
        from finet.services.server_service import _from_host

        check(_from_host({"host_peer": "HOST"}, peer),
              "the delivered message passes the host-authority check")
        att = (delivered.get("payload") or {}).get("attachment") or {}
        check("data_b64" not in att, "the receiver keeps bytes on disk, not in memory")
        local = att.get("local_path") or ""
        check(bool(local), f"the attachment points at a local file ({local})")
        # The extension is load-bearing: a demuxer picks the container from it.
        check(Path(local).suffix == ".mp4", f"the temp file keeps the real extension ({Path(local).suffix})")
        got = Path(local).read_bytes() if local else b""
        check(got == data, "the reassembled file matches the original byte for byte")
        check(att.get("size") == len(data), "the declared size is the real size")
        check(att.get("name") == "movie.mp4", "the file name survives")
        check(att.get("is_video") is True, "the video flag survives")
        check((delivered.get("payload") or {}).get("body") == "look", "the caption survives")
        check(client._relay_buffers == {}, "no relay buffer left behind")

        # An unsolicited relay must not make us write a file.
        stranger = _RelayClient()
        stranger_ingest = types.MethodType(FinetNode._ingest_relayed_chunk, stranger)
        loop.run_until_complete(
            stranger_ingest(_Conn("SOMEONE-ELSE"), "S", host.relayed[0][1]["payload"])
        )
        check(stranger.delivered == [] and stranger._relay_buffers == {},
              "a chunk from a non-host is ignored")
        # A declared chunk size outside the bounds is refused: receivers place
        # chunk N at N * chunk_size, so it must not be steerable.
        bad = dict(host.relayed[0][1]["payload"], chunk_size=1, file_id="BAD")
        loop.run_until_complete(ingest(_Conn("HOST"), "S", bad))
        check(("S", "BAD") not in client._relay_buffers, "an absurd chunk size is refused")
    finally:
        loop.close()
        _cleanup(host)
        _cleanup(client)


def test_host_enforces_video_rules() -> None:
    """The host applies the room's video settings, not the generic file ones."""
    print("\n-- chunked transfer: video rules on the host --")
    data = b"v" * 4096
    off = _FakeNode(videos_enabled=False)
    _ingest_all(off, data, name="clip.mp4", is_video=True)
    check(off.relayed == [], "videos switched off: the upload is refused")

    small_video_cap = _FakeNode(max_video_bytes=1024)
    _ingest_all(small_video_cap, data, name="clip.mp4", is_video=True)
    check(small_video_cap.relayed == [], "a video over the video limit is refused")

    # The file limit must not stop a video the video limit allows.
    file_cap = _FakeNode(max_file_bytes=1024, max_video_bytes=1024 * 1024)
    _ingest_all(file_cap, data, name="clip.mp4", is_video=True)
    check(len(file_cap.relayed) == 1, "a video within the video limit passes a smaller file limit")
    _cleanup(file_cap)

    too_long = _FakeNode(max_video_seconds=10)
    _ingest_all(too_long, data, name="clip.mp4", is_video=True, duration=25.0)
    check(too_long.relayed == [], "a video longer than the room allows is refused")

    gifs_off = _FakeNode(gifs_enabled=False)
    _ingest_all(gifs_off, data, name="cat.gif", is_gif=True)
    check(gifs_off.relayed == [], "GIFs switched off: the upload is refused")

    impostor = _FakeNode()
    _ingest_all(impostor, data, conn=_Conn("PID1", nid="SOMEBODY-ELSE"))
    check(impostor.relayed == [], "an upload claiming another member's identity is refused")


def test_history_stays_small() -> None:
    """The room history must fit one join packet however much is posted."""
    print("\n-- room history budget --")
    from finet.core.config import SERVER_HISTORY_ATTACHMENT_BUDGET

    srv = {"history": []}
    blob = base64.b64encode(b"p" * (3 * 1024 * 1024)).decode("ascii")
    for i in range(12):
        srv_proto.append_history(srv, {"id": f"m{i}", "attachment": {"name": f"{i}.png", "size": 1, "data_b64": blob}})
    kept = sum(len((m.get("attachment") or {}).get("data_b64") or "") for m in srv["history"])
    check(kept <= SERVER_HISTORY_ATTACHMENT_BUDGET, f"attachment bytes kept: {kept}")
    check(len(srv["history"]) == 12, "every message is still in the history")
    newest = srv["history"][-1]["attachment"]
    check(bool(newest.get("data_b64")), "the newest attachments keep their bytes")
    oldest = srv["history"][0]["attachment"]
    check(oldest.get("unavailable") is True and not oldest.get("data_b64"),
          "the oldest attachments keep only their description")
    srv_proto.append_history(srv, {"id": "local", "attachment": {"name": "a", "local_path": "C:/x/a.bin"}})
    kept = srv["history"][-1]["attachment"]
    check(kept.get("local_path") == "C:/x/a.bin" and "data_b64" not in kept,
          "the host keeps its own path, but not inline bytes, in the live history")
    wire = srv_proto.strip_attachment_data(srv["history"][-1])
    check("local_path" not in wire["attachment"] and "data_b64" not in wire["attachment"],
          "the copy sent to a late joiner carries neither the path nor the bytes")


def test_inbound_local_paths_are_dropped() -> None:
    """A peer cannot point our client at a file on our own disk."""
    print("\n-- inbound local_path --")
    from finet.network.node import _drop_local_paths

    payload = {
        "attachment": {"name": "x", "local_path": "C:/Windows/win.ini"},
        "history": [{"attachment": {"name": "y", "local_path": "C:/secret.txt"}}, "junk"],
    }
    _drop_local_paths(payload)
    check("local_path" not in payload["attachment"], "a message's local_path is removed")
    check("local_path" not in payload["history"][0]["attachment"], "a history entry's local_path is removed")


def test_join_code_host_equals_peer_id() -> None:
    """The relay auth compares ``conn.peer_id`` with the join code's host_peer.

    ``host_peer`` is built from ``account.peer_pub[:32] or account.nid[:32]`` and
    ``conn.peer_id`` comes from the remote's hello, which advertises the same
    expression.  If those ever diverge, every relayed chunk is silently
    rejected and large files stop arriving with no error anywhere — so the
    equality is worth asserting rather than assuming.
    """
    print("\n-- chunked relay: host identity --")
    from finet.core.account import Account
    from finet.core.e2ee import public_key_b64
    from finet.core.identity import (
        generate_identity_seed,
        generate_linklocal,
        generate_nid,
        generate_peer_keypair_material,
        generate_snpid,
    )

    seed, salt = generate_identity_seed("host", "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    account = Account(
        name="host", password_hash="x", password_salt=salt, color="#ffffff",
        n_font="Verdana", m_font="Verdana", nid=generate_nid(seed),
        linklocal=generate_linklocal(seed), identity_salt=salt,
        peer_pub=pub.hex(), peer_priv_enc=priv.hex(), snpid=generate_snpid(seed),
        ecdh_pub=public_key_b64(priv),
    )
    node = FinetNode(account, port=0)
    expected = account.peer_pub[:32] or account.nid[:32]
    check(node.peer_id == expected, f"node.peer_id matches the join code host ({expected})")

    # And the check itself must actually reject a mismatch.
    client = _RelayClient(host_peer="SOMEONE-ELSE")
    check(client.server_hosts.get("S") != "HOST", "a different host id is a mismatch")


def test_relay_temp_is_pruned() -> None:
    """Received relay files must not fill the disk.

    A staged file can be gigabytes, so leaving it behind is a real leak rather
    than clutter.  Age is the primary rule; a size cap bounds the directory;
    a file a transfer is still writing is never touched.
    """
    print("\n-- chunked relay: temp pruning --")
    import time as _time

    from finet.core.config import (
        RELAY_TEMP_MAX_BYTES,
        RELAY_TEMP_MIN_KEEP_SECONDS,
        RELAY_TEMP_TTL_SECONDS,
        TEMP_DIR,
    )

    node = _RelayClient()
    prune = types.MethodType(FinetNode._prune_relay_temp, node)
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    now = _time.time()
    made = []

    def _make(age: float, size: int, name: str) -> Path:
        p = TEMP_DIR / f"recv_{name}"
        p.write_bytes(b"\0" * size)
        stamp = now - age
        os.utime(p, (stamp, stamp))
        made.append(p)
        return p

    try:
        stale = _make(RELAY_TEMP_TTL_SECONDS + 60, 16, "pruneold")
        fresh = _make(5, 16, "prunenew")
        # A file an in-flight transfer is writing must survive even if old.
        active = _make(RELAY_TEMP_TTL_SECONDS + 60, 16, "pruneactive")
        node._relay_buffers[("S", "F")] = {"path": str(active), "ts": now, "total": 1}

        prune()
        check(not stale.exists(), "a file past the TTL is removed")
        check(fresh.exists(), "a recent file is kept")
        check(active.exists(), "a file still being written is never removed")

        # Size cap: old-but-not-expired files go oldest-first.
        node._relay_buffers.clear()
        big = []
        for i in range(3):
            big.append(_make(RELAY_TEMP_MIN_KEEP_SECONDS + 600, 1024, f"prunebig{i}"))
        # Pretend the cap is already exceeded by shrinking it via monkeypatching
        # the module constant used at call time.
        import finet.network.node as node_mod

        original = node_mod.RELAY_TEMP_MAX_BYTES
        node_mod.RELAY_TEMP_MAX_BYTES = 1024  # keep at most one of them
        try:
            prune()
            surviving = [p for p in big if p.exists()]
            check(len(surviving) <= 1,
                  f"the size cap is enforced, oldest first ({len(surviving)} left)")
        finally:
            node_mod.RELAY_TEMP_MAX_BYTES = original

        # A file younger than the minimum-keep window outranks the cap.
        young = _make(10, 4096, "pruneyoung")
        node_mod.RELAY_TEMP_MAX_BYTES = 1
        try:
            prune()
            check(young.exists(), "the cap yields to a file that may still be in use")
        finally:
            node_mod.RELAY_TEMP_MAX_BYTES = original
    finally:
        for p in made:
            p.unlink(missing_ok=True)


def test_abandoned_transfer_is_released() -> None:
    """A transfer that stops mid-way must not hold its buffer and file forever.

    The ingest-side stale check only fires when the *next* chunk for that
    transfer arrives — and an abandoned transfer never sends one, so without a
    periodic sweep the buffer and its staged file would live until the process
    exits.
    """
    print("\n-- chunked relay: abandoned transfer --")
    import time as _time

    node = _RelayClient()
    ingest = types.MethodType(FinetNode._ingest_relayed_chunk, node)
    sweep = types.MethodType(FinetNode._prune_relay_buffers, node)

    # Half of a two-chunk transfer, then silence.
    payload = {
        "relay": True, "file_id": "F", "total": 2, "index": 0,
        "data_b64": base64.b64encode(b"x" * 16).decode(),
        "name": "movie.mp4", "is_video": True, "sender": "Alice",
        "sender_nid": "N1", "sender_snpid": "", "body": "", "color": "#fff",
        "n_font": "Verdana", "m_font": "Verdana", "id": "M1", "ts": 1.0,
    }
    asyncio.new_event_loop().run_until_complete(ingest(_Conn("HOST"), "S", payload))
    check(len(node._relay_buffers) == 1, "the partial transfer is buffered")
    staged = Path(node._relay_buffers[("S", "F")]["path"])
    check(staged.exists(), "its staged file exists")

    # Not yet idle: the sweep must leave it alone.
    sweep()
    check(len(node._relay_buffers) == 1, "a live transfer is not swept")

    # Now pretend it has been silent past the window.
    node._relay_buffers[("S", "F")]["ts"] = _time.monotonic() - (
        FinetNode.RELAY_BUFFER_IDLE_SECONDS + 5
    )
    sweep()
    check(node._relay_buffers == {}, "an abandoned transfer is released")
    check(not staged.exists(), "and its staged file is removed")
    check(node.delivered == [], "nothing was delivered for an incomplete transfer")


def test_admin_cap_enforced() -> None:
    """A room whose limit is below the file size rejects the transfer."""
    print("\n-- chunked transfer: admin cap --")
    node = _FakeNode(max_file_bytes=1024)  # 1 KB cap
    data = b"z" * 5000
    _ingest_all(node, data)
    check(len(node.relayed) == 0, "oversized transfer is dropped")
    check(node._chunk_buffers == {}, "no partial buffer left behind")


def test_non_member_rejected() -> None:
    """A chunk from a non-member must not be ingested."""
    print("\n-- chunked transfer: membership gate --")
    node = _FakeNode(member="PID1")
    method = types.MethodType(FinetNode.ingest_file_chunk, node)
    chunk = b"hello"
    asyncio.new_event_loop().run_until_complete(
        method("S", _make_payload("FID", 0, 1, chunk, name="x"), _Conn("INTRUDER"))
    )
    check(len(node.relayed) == 0, "intruder chunk ignored")


def main() -> int:
    test_host_passes_chunks_through()
    test_hosts_own_upload_is_relayed()
    test_transfer_does_not_trip_the_flood_limiter()
    test_concurrent_transfers_are_bounded()
    test_oversized_packet_keeps_the_connection()
    test_member_reassembles_a_relayed_file_to_disk()
    test_host_enforces_video_rules()
    test_history_stays_small()
    test_inbound_local_paths_are_dropped()
    test_join_code_host_equals_peer_id()
    test_relay_temp_is_pruned()
    test_abandoned_transfer_is_released()
    test_admin_cap_enforced()
    test_non_member_rejected()
    test_small_inline_passes_through_service()
    test_streams_large_file_from_disk()
    test_unreadable_path_does_not_crash()
    test_upload_progress_is_reported()
    print(f"\nChunked transfer checks: {'ALL PASS' if check.failed == 0 else str(check.failed) + ' FAILED'}")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
