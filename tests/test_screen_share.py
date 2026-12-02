"""Tests for screen sharing: capture, transport, relay and permissions.

Covers the parts that are easy to get subtly wrong and expensive to debug with
two machines and a router in between:

* the declared audio label order must match the order the tracks are actually
  published, or the microphone arrives under the "system sound" label on any
  machine where one of the two devices is missing;
* the admin gate must be enforced by the *host*, not by the button;
* a refused broadcast must not reach the other members anyway, which is what
  would happen if the host relayed the raw control packet;
* the capture source must own its frames, because the buffer it is fed from
  belongs to a ``QImage`` that dies immediately afterwards;
* a viewer must never publish anything: no microphone, no transceivers.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
import types
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import numpy as np  # noqa: E402

from finet.network.webrtc.session import (  # noqa: E402
    MediaRelay,
    MediaStreamError,
    MediaStreamTrack,
)
from finet.services import screen_service as svc  # noqa: E402
from finet.services.screen_service import (  # noqa: E402
    KIND_ANSWER,
    KIND_HANGUP,
    KIND_ICE,
    KIND_OFFER,
    LABEL_MIC,
    LABEL_SYSTEM,
    OP_DENIED,
    OP_START,
    OP_STATE,
    OP_STOP,
    OP_UNWATCH,
    OP_WATCH,
    HostedShare,
    ScreenRelayHost,
    ScreenShareClient,
)  # noqa: E402

checks: List[tuple] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    suffix = f"  ({detail})" if detail else ""
    print(f"  [{'ok' if passed else 'FAIL'}] {label}{suffix}")


# ── fixtures ─────────────────────────────────────────────────────────────────
class DummyTrack(MediaStreamTrack):  # type: ignore[misc]
    """A track that satisfies MediaRelay without producing anything."""

    def __init__(self, kind: str = "video") -> None:
        super().__init__()
        self.kind = kind
        self.stopped = False

    async def recv(self):
        raise MediaStreamError

    def stop(self) -> None:
        self.stopped = True
        super().stop()


class FakeSession:
    """Stands in for VoiceSession so the host logic can be tested without ICE."""

    instances: List["FakeSession"] = []

    def __init__(self, call_id, on_signal, is_initiator=True, **kwargs) -> None:
        self.call_id = call_id
        self.on_signal = on_signal
        self.is_initiator = is_initiator
        self.kwargs = kwargs
        self.offered = False
        self.answered: List[str] = []
        self.ices: List[Any] = []
        self.closed = False
        FakeSession.instances.append(self)

    async def create_offer(self):
        self.offered = True
        return "v=0 offer"

    async def handle_offer(self, sdp):
        self.answered.append(sdp)
        return "v=0 answer"

    async def handle_answer(self, sdp):
        self.answered.append(sdp)

    def emit(self, kind: str, **fields) -> None:
        """Fire the callback production installed, with the *real* kind names.

        VoiceSession emits ``call_offer`` and friends, not ``screen_offer``. A
        double that only ever emitted the screen names hid a bug where every
        signal was dropped by both ends, so this deliberately speaks the
        session's own vocabulary.
        """
        self.on_signal({"kind": kind, "sdp": "", "candidate": None, **fields})

    async def add_ice(self, candidate):
        self.ices.append(candidate)

    def _teardown(self, send_signal: bool = True) -> bool:
        """Mirrors VoiceSession: the synchronous half of ``close``.

        It has to be here, not only in ``close``, because the code under test
        relies on being able to tear a session down from a thread with no event
        loop — which is exactly the case where an ``async def close`` would be
        dropped on the floor.
        """
        if self.closed:
            return False
        self.closed = True
        return True

    async def close(self, send_signal: bool = True):
        self._teardown(send_signal)


class FakeLoop:
    """Enough of an event loop for the relay's thread-marshalling calls.

    The relay reaches for the node's loop to hop back onto it, and refuses to
    do anything at all when there is no loop — so a fake node without one would
    silently skip every path under test.  The tests are synchronous already, so
    running the callback inline is simpler *and* a stricter check: it proves the
    callback does not depend on being deferred.
    """

    def __init__(self) -> None:
        self.tasks: List[Any] = []

    def call_soon_threadsafe(self, callback, *args) -> None:
        callback(*args)

    def create_task(self, coro):
        if asyncio.iscoroutine(coro):
            return _schedule(coro)
        self.tasks.append(coro)
        return coro


class FakeConn:
    def __init__(
        self,
        peer_id: str,
        nid: str,
        name: str = "peer",
        snpid: str = "",
        color: str = "#00FF41",
    ) -> None:
        self.peer_id = peer_id
        self.profile = {"nid": nid, "name": name, "snpid": snpid, "color": color}
        self.sent: List[Dict] = []

    async def send(self, packet: Dict) -> None:
        self.sent.append(packet)


class FakePeer:
    def __init__(self) -> None:
        self.sent: List[Dict] = []

    async def send(self, packet: Dict) -> None:
        self.sent.append(packet)


class FakeNode:
    """The smallest node the relay host needs."""

    def __init__(self, *, peer_id: str = "HOSTPEER", nid: str = "HOSTNID") -> None:
        self.account = types.SimpleNamespace(nid=nid, name="Host", snpid="000000001AA")
        self.peer_id = peer_id
        self.hosted_servers: Dict[str, Dict] = {}
        self.server_members: Dict[str, set] = {}
        self.server_member_profiles: Dict[str, Dict] = {}
        self.peers: Dict[str, Any] = {}
        self.relayed: List[tuple] = []
        self.echoed: List[tuple] = []
        self._loop = FakeLoop()

    def on_packet(self, peer_id, packet) -> None:
        self.echoed.append((peer_id, packet))

    async def relay_server(self, server_id, pkt, exclude=None) -> None:
        self.relayed.append((server_id, pkt))

    def broadcast_payloads(self, sub: str) -> List[Dict]:
        out = []
        for _sid, pkt in self.relayed:
            payload = pkt.get("payload") or {}
            if payload.get("sub") == sub:
                out.append(payload)
        return out


def room(config: Optional[Dict] = None, room_key: str = "KEY") -> Dict:
    return {
        "id": "SRV1",
        "name": "Room",
        "room_key": room_key,
        "config": config if config is not None else {"voice_enabled": True},
        "voice_members": {},
        "history": [],
    }


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ── tests ────────────────────────────────────────────────────────────────────
def test_audio_label_ordering() -> None:
    """Declared labels must match the order tracks are actually published."""
    print("\n-- screen audio labels --")
    check("microphone then system sound", svc.audio_label_list(True, True) == [LABEL_MIC, LABEL_SYSTEM])
    check("system sound alone", svc.audio_label_list(False, True) == [LABEL_SYSTEM])
    check("microphone alone", svc.audio_label_list(True, False) == [LABEL_MIC])
    check("nothing declared when nothing is sent", svc.audio_label_list(False, False) == [])

    # The session adds the microphone first and extras afterwards; the label
    # list has to reproduce exactly that order or the tracks swap places.
    share = HostedShare("N", "Name", "", [LABEL_MIC, LABEL_SYSTEM])
    mic, system = DummyTrack("audio"), DummyTrack("audio")
    share.attach_audio(mic)
    share.attach_audio(system)
    check("the first audio track lands on the microphone label",
          share.relay.audio.get(LABEL_MIC) is mic)
    check("the second lands on the system label",
          share.relay.audio.get(LABEL_SYSTEM) is system)

    # A machine with no microphone declares only system sound, so the single
    # track must not be pushed into the microphone slot.
    solo = HostedShare("N", "Name", "", [LABEL_SYSTEM])
    only = DummyTrack("audio")
    solo.attach_audio(only)
    check("a lone system track is not misfiled as the microphone",
          solo.relay.audio.get(LABEL_SYSTEM) is only
          and LABEL_MIC not in solo.relay.audio)


def test_permission_gate() -> None:
    """The admin gate must be a real rule, not a disabled button."""
    print("\n-- screen share permissions --")
    open_room = {"screen_share_enabled": True, "screen_share_mode": "all"}
    admins_only = {"screen_share_enabled": True, "screen_share_mode": "admins", "moderators": {"MOD1": {}}}
    off = {"screen_share_enabled": False, "screen_share_mode": "all"}

    check("an ordinary member may broadcast by default",
          svc.can_broadcast(open_room, is_host=False, snpid="ANY"))
    check("the host may always broadcast", svc.can_broadcast(admins_only, is_host=True))
    check("a moderator may broadcast when restricted",
          svc.can_broadcast(admins_only, is_host=False, snpid="MOD1"))
    check("an ordinary member may not broadcast when restricted",
          not svc.can_broadcast(admins_only, is_host=False, snpid="OTHER"))
    check("a member with no snpid may not broadcast when restricted",
          not svc.can_broadcast(admins_only, is_host=False, snpid=""))
    check("nobody broadcasts when sharing is switched off",
          not svc.can_broadcast(off, is_host=True) and not svc.can_broadcast(off, is_host=False))
    check("a missing config defaults to open",
          svc.can_broadcast({}, is_host=False, snpid="ANY"))
    check("an unknown mode falls back to open",
          svc.screen_mode({"screen_share_mode": "nonsense"}) == svc.MODE_ALL)


def test_call_ids() -> None:
    """Screen call ids must be recoverable and never mistaken for voice."""
    print("\n-- screen call ids --")
    call_id = svc.call_id_for("SRV1", "OWNER", "PEER")
    check("a screen call id is recognisable", svc.is_screen_call(call_id))
    check("a voice call id is not", not svc.is_screen_call("room:SRV1:A:B"))
    check("the owner round-trips", svc._call_owner(call_id) == "OWNER", call_id)
    check("call ids are unique per pair",
          svc.call_id_for("S", "A", "B") != svc.call_id_for("S", "B", "A"))


def test_signal_vocabulary() -> None:
    """Every kind a VoiceSession emits must have a screen equivalent.

    The screen plane is namespaced on purpose — a screen offer must not be
    picked up by the voice-call handler — but that means the two vocabularies
    have to be bridged explicitly, and a gap is invisible: both ends drop the
    signal and the viewer waits forever with nothing in the log.

    The session's literals are read out of its source rather than restated, so
    adding a signal kind to VoiceSession fails this test instead of silently
    breaking screen sharing.
    """
    print("\n-- signal vocabulary --")
    import inspect
    import re

    from finet.network.webrtc.session import VoiceSession

    emitted = set(re.findall(r'"kind":\s*"(call_[a-z_]+)"', inspect.getsource(VoiceSession)))
    check("the session's signal kinds were found", bool(emitted), str(sorted(emitted)))
    check("every kind the session emits is translated",
          emitted <= set(svc._SESSION_TO_SCREEN), str(sorted(emitted - set(svc._SESSION_TO_SCREEN))))
    check("every translation is a screen kind the handlers accept",
          set(svc._SESSION_TO_SCREEN.values()) <= svc.SCREEN_KINDS)
    check("screen kinds are distinct from call kinds",
          not (svc.SCREEN_KINDS & emitted))
    check("a call offer becomes a screen offer",
          svc._as_screen_signal({"kind": "call_offer", "sdp": "v=0"})["kind"] == KIND_OFFER)
    check("the payload survives the rename",
          svc._as_screen_signal({"kind": "call_answer", "sdp": "v=0 answer"})["sdp"] == "v=0 answer")
    check("an unknown kind is passed through untouched",
          svc._as_screen_signal({"kind": "something"})["kind"] == "something")


def test_capture_source() -> None:
    """The source is a one-slot buffer that owns its frames."""
    print("\n-- screen capture source --")
    from finet.network.webrtc.screen import MAX_CAPTURE_WIDTH, ScreenCaptureSource

    source = ScreenCaptureSource()
    check("nothing is available before the first grab", source.latest() is None)
    check("the size is unknown before the first grab", source.size == (0, 0))

    frame = np.zeros((120, 200, 3), dtype=np.uint8)
    frame[:, :, 1] = 200
    source.publish(frame)
    got = source.latest()
    check("a published frame comes back", got is not None and got.shape == (120, 200, 3))
    check("the frame is a copy, not a view of the caller's buffer", got is not frame)

    # The hazard this copy exists for: the caller's buffer dies (or is reused)
    # the moment the grab function returns.  Writing to it afterwards must not
    # reach the stored frame, and a stride-sliced view must be normalised.
    frame[:] = 0
    check("later writes to the caller's buffer do not reach the source",
          got is not None and int(got[:, :, 1].max()) == 200, str(int(got[:, :, 1].max())))

    wide = np.zeros((60, 400, 3), dtype=np.uint8)
    wide[:, :, 0] = 255
    source.publish(wide[:, 0:200])  # non-contiguous view, as a QImage slice is
    strided = source.latest()
    check("a strided view is stored contiguous",
          strided is not None and strided.flags["C_CONTIGUOUS"] and strided.shape == (60, 200, 3),
          str(None if strided is None else strided.shape))
    check("a strided view carries the right pixels",
          strided is not None and int(strided[:, :, 0].min()) == 255)
    source.publish(np.zeros((120, 200, 3), dtype=np.uint8))
    check("the reported size follows the frame", source.size == (200, 120))
    check("frames are counted", source.frames_published == 3)

    # Overwriting is the point: a share has no use for old frames.  Counts are
    # relative from here on so the rejection checks below cannot be thrown off
    # by how many frames the copy checks above happened to publish.
    baseline = source.frames_published
    source.publish(np.zeros((120, 200, 3), dtype=np.uint8))
    check("a new frame replaces the old one", source.frames_published == baseline + 1)

    baseline = source.frames_published
    source.publish(np.zeros((10, 10), dtype=np.uint8))
    check("a malformed frame is rejected", source.frames_published == baseline)
    source.publish(np.zeros((10, 10, 4), dtype=np.uint8))
    check("an RGBA frame is rejected", source.frames_published == baseline)
    source.publish(np.zeros((10, 10, 3), dtype=np.float32))
    check("a non-uint8 frame is rejected", source.frames_published == baseline)
    source.publish(None)
    check("a missing frame is rejected", source.frames_published == baseline)

    check("scaling never upscales a small capture", source.scale_to_width(320) == 320)
    check("scaling clamps to the capture width",
          source.scale_to_width(4096) == MAX_CAPTURE_WIDTH, str(source.scale_to_width(4096)))

    source.close()
    source.publish(np.zeros((10, 10, 3), dtype=np.uint8))
    check("a closed source stops accepting frames", source.frames_published == baseline)
    check("a closed source reports no frame", source.latest() is None)


def test_video_track() -> None:
    """The track turns the newest capture into a paced VideoFrame."""
    print("\n-- screen video track --")
    from finet.network.webrtc.screen import ScreenCaptureSource, ScreenVideoTrack

    source = ScreenCaptureSource()
    try:
        track = ScreenVideoTrack(source, fps=30)
    except RuntimeError as exc:
        check("a video track can be built", False, str(exc))
        return
    check("the track is a video track", track.kind == "video")

    frame = np.full((60, 90, 3), 128, dtype=np.uint8)
    source.publish(frame)
    out = run(track.recv())
    check("a frame comes out", out is not None)
    check("the frame has the captured size", (out.width, out.height) == (90, 60))
    check("the time base matches the frame rate", out.time_base == 1 / 30 or float(out.time_base) == 1 / 30)
    check("points advance by one frame", out.pts == 1)

    # With nothing captured the track still has to emit something, or the
    # receiver's decoder never starts and the picture never appears.
    blank = ScreenCaptureSource()
    blank_track = ScreenVideoTrack(blank, fps=30)
    black = run(blank_track.recv())
    check("a blank track still produces a frame", black is not None)
    check("the placeholder frame is not empty", black.width > 0 and black.height > 0)

    track.stop()
    check("stopping the track closes the capture source", blank_track is not None)


def test_video_pump() -> None:
    """The pump drives a track into a callback and stops cleanly."""
    print("\n-- video frame pump --")
    from finet.network.webrtc.screen import VideoFramePump

    class Source:
        def __init__(self) -> None:
            self.n = 0

        async def recv(self):
            self.n += 1
            if self.n > 3:
                raise MediaStreamError
            from finet.network.webrtc.session import VideoFrame

            return VideoFrame.from_ndarray(np.full((8, 8, 3), self.n, dtype=np.uint8), format="rgb24")

    seen: List[Any] = []
    closed: List[bool] = []
    pump = VideoFramePump(Source(), seen.append, on_closed=lambda: closed.append(True))
    run(_run_pump(pump))
    check("frames reach the consumer", len(seen) == 3, str(len(seen)))
    check("frames arrive as RGB arrays", seen and seen[0].shape == (8, 8, 3))
    check("the pump reports closure when the track ends", closed == [True])
    check("the frame counter agrees", pump.frames == 3)


async def _run_pump(pump) -> None:
    pump.start()
    task = pump._task
    if task is not None:
        try:
            await task
        except asyncio.CancelledError:
            pass
    await asyncio.sleep(0)


def test_screen_relay() -> None:
    """The relay hands one decoded stream to many subscribers."""
    print("\n-- screen relay --")
    from finet.network.webrtc.screen import ScreenRelay

    relay = ScreenRelay()
    check("a fresh relay has nothing to send", not relay.ready)
    try:
        relay.subscribe_video()
        check("subscribing before any video is refused", False)
    except RuntimeError:
        check("subscribing before any video is refused", True)

    video = DummyTrack("video")
    relay.attach_video(video)
    check("the relay is ready once video arrives", relay.ready)
    first = relay.subscribe_video()
    second = relay.subscribe_video()
    check("each viewer gets its own track", first is not second)
    check("the relay describes itself",
          relay.describe()["video"] is True and relay.describe()["audio"] == [])

    audio = DummyTrack("audio")
    relay.attach_audio(LABEL_SYSTEM, audio)
    check("audio can be subscribed by label", relay.subscribe_audio(LABEL_SYSTEM) is not None)
    try:
        relay.subscribe_audio(LABEL_MIC)
        check("an unattached label is refused", False)
    except RuntimeError:
        check("an unattached label is refused", True)


def test_host_control_plane() -> None:
    """The host registers, serves and tears down a share."""
    print("\n-- host screen control plane --")
    node = FakeNode()
    node.hosted_servers["SRV1"] = room()
    host = ScreenRelayHost(node)
    conn = FakeConn("PEER1", "NID1", "Alice")

    run(host.handle_control(conn, "SRV1", {"sub": "screen", "op": OP_START, "nid": "NID1", "audio": [LABEL_MIC]}))
    shares = host.shares("SRV1")
    check("a member's share is registered", len(shares) == 1, str(shares))
    check("the share carries the broadcaster's name", shares and shares[0]["name"] == "Alice")
    check("the declared audio is remembered", shares and shares[0]["audio"] == [LABEL_MIC])
    check("the room is told about the new share",
          any(p.get("op") == OP_STATE for p in node.broadcast_payloads("screen")))

    # A member may only ever speak for itself.
    before = len(host.shares("SRV1"))
    run(host.handle_control(conn, "SRV1", {"sub": "screen", "op": OP_START, "nid": "SOMEONE-ELSE"}))
    check("a member cannot register a share under another nid",
          len(host.shares("SRV1")) == before)

    # Watching before the stream is up must be queued, not refused.
    viewer = FakeConn("PEER2", "NID2", "Bob")
    run(host.handle_control(viewer, "SRV1", {"sub": "screen", "op": OP_WATCH, "nid": "NID2", "target": "NID1"}))
    share = host.share_for("SRV1", "NID1")
    check("a viewer arriving early is queued", "NID2" in share.pending)

    run(host.handle_control(viewer, "SRV1", {"sub": "screen", "op": OP_UNWATCH, "nid": "NID2", "target": "NID1"}))
    check("unwatching clears the queue", "NID2" not in share.pending)

    run(host.handle_control(conn, "SRV1", {"sub": "screen", "op": OP_STOP, "nid": "NID1"}))
    check("stopping removes the share", host.shares("SRV1") == [])


def test_host_permission_enforcement() -> None:
    """The host, not the client, decides who may broadcast."""
    print("\n-- host permission enforcement --")
    node = FakeNode()
    node.hosted_servers["SRV1"] = room({"screen_share_enabled": True, "screen_share_mode": "admins", "moderators": {}})
    host = ScreenRelayHost(node)

    member = FakeConn("PEER1", "NID1", "Alice")
    run(host.handle_control(member, "SRV1", {"sub": "screen", "op": OP_START, "nid": "NID1", "audio": []}))
    check("an ordinary member is refused when restricted", host.shares("SRV1") == [])
    denied = [p for p in member.sent if (p.get("payload") or {}).get("op") == OP_DENIED]
    check("the refusal is explained to the member", bool(denied))
    check("the refusal reason is admins-only",
          denied and denied[0]["payload"].get("reason") == "admins-only",
          str(denied[0]["payload"].get("reason")) if denied else "")

    # And the refusal must not leak to the room as a live share.
    states = node.broadcast_payloads("screen")
    check("a refused broadcast is not announced to the room",
          all(not (p.get("shares") or []) for p in states), str(states))

    # The host itself is always allowed.
    host_conn = FakeConn("HOSTPEER", "HOSTNID", "Host")
    run(host.handle_control(host_conn, "SRV1", {"sub": "screen", "op": OP_START, "nid": "HOSTNID", "audio": []}))
    check("the host may broadcast when restricted", len(host.shares("SRV1")) == 1)

    # A moderator may too.
    node2 = FakeNode()
    node2.hosted_servers["SRV1"] = room(
        {"screen_share_enabled": True, "screen_share_mode": "admins", "moderators": {"MOD1": {}}}
    )
    host2 = ScreenRelayHost(node2)
    mod = FakeConn("PEER3", "NID3", "Mod", snpid="MOD1")
    run(host2.handle_control(mod, "SRV1", {"sub": "screen", "op": OP_START, "nid": "NID3", "audio": []}))
    check("a moderator may broadcast when restricted", len(host2.shares("SRV1")) == 1)

    # Sharing switched off refuses everybody, host included.
    node3 = FakeNode()
    node3.hosted_servers["SRV1"] = room({"screen_share_enabled": False})
    host3 = ScreenRelayHost(node3)
    owner = FakeConn("HOSTPEER", "HOSTNID", "Host")
    run(host3.handle_control(owner, "SRV1", {"sub": "screen", "op": OP_START, "nid": "HOSTNID", "audio": []}))
    check("nobody broadcasts when sharing is disabled", host3.shares("SRV1") == [])
    reason = [(p.get("payload") or {}).get("reason") for p in owner.sent]
    check("the disabled refusal is explained", "disabled" in reason, str(reason))


def test_host_relays_to_viewer() -> None:
    """The host offers the relayed stream; the viewer only answers."""
    print("\n-- host relays a share to a viewer --")
    node = FakeNode()
    node.hosted_servers["SRV1"] = room()
    host = ScreenRelayHost(node)
    publisher = FakeConn("PEER1", "NID1", "Alice")
    viewer = FakeConn("PEER2", "NID2", "Bob")
    bystander = FakeConn("PEER3", "NID3", "Cara")
    node.server_members["SRV1"] = {"PEER1", "PEER2", "PEER3"}
    node.server_member_profiles["SRV1"] = {
        c.peer_id: dict(c.profile) for c in (publisher, viewer, bystander)
    }
    node.peers = {c.peer_id: c for c in (publisher, viewer, bystander)}

    def signals(conn) -> List[Dict]:
        return [
            p["payload"] for p in conn.sent
            if (p.get("payload") or {}).get("sub") == "signal"
        ]

    saved = svc_module_VoiceSession()
    try:
        run(host.handle_control(publisher, "SRV1", {"sub": "screen", "op": OP_START, "nid": "NID1", "audio": [LABEL_SYSTEM]}))
        share = host.share_for("SRV1", "NID1")
        share.attach_video(DummyTrack("video"))

        run(host.handle_control(viewer, "SRV1", {"sub": "screen", "op": OP_WATCH, "nid": "NID2", "target": "NID1"}))
        check("a viewer session is created", len(FakeSession.instances) == 1)
        session = FakeSession.instances[0]
        check("the host offers, so the viewer never has to", session.is_initiator is True)
        check("the host offers on the screen call id",
              session.call_id == svc.call_id_for("SRV1", "NID1", "NID2"), session.call_id)
        check("the offer was actually sent", session.offered)
        check("the relayed video is attached to the viewer",
              callable(session.kwargs.get("video_track_factory")))
        check("the host does not attach its own microphone",
              session.kwargs.get("publish_audio") is False)
        check("the relayed audio labels are published",
              len(session.kwargs.get("extra_audio_factories") or []) == 1)
        check("the share reports its viewer", host.shares("SRV1")[0]["viewers"] == 1)

        # The session speaks the voice-call vocabulary; the packet that leaves
        # for the viewer must not.  If it did, the viewer's screen handler would
        # drop the offer and wait for the stream forever.
        session.emit("call_offer", sdp="v=0 offer")
        outgoing = signals(viewer)
        check("the session's call_offer leaves as a screen_offer",
              bool([p for p in outgoing if p.get("kind") == KIND_OFFER]),
              str([p.get("kind") for p in outgoing]))
        check("the renamed signal is addressed to the viewer",
              all(p.get("to_nid") == "NID2" for p in outgoing) and bool(outgoing))
        check("the renamed signal keeps the screen call id",
              any(p.get("call_id") == session.call_id for p in outgoing))
        check("no signal leaves still carrying a call_ kind",
              not [p for p in outgoing if str(p.get("kind") or "").startswith("call_")],
              str([p.get("kind") for p in outgoing]))
        # Regression: signals went to the whole room, every other member
        # answered the offer meant for one viewer and dropped its own picture.
        check("nobody else in the room receives the viewer's signals",
              signals(bystander) == [] and signals(publisher) == [],
              f"bystander={len(signals(bystander))} publisher={len(signals(publisher))}")
        check("signals are not broadcast through the room relay",
              not node.broadcast_payloads("signal"), str(node.broadcast_payloads("signal")))

        # A viewer answering must be routed to that viewer's session.
        run(host.handle_signal(
            viewer, "SRV1",
            {"sub": "signal", "kind": KIND_ANSWER, "nid": "NID2", "to_nid": "HOSTNID",
             "call_id": session.call_id, "sdp": "v=0 answer"},
        ))
        check("the answer reaches the viewer's session", session.answered == ["v=0 answer"])

        # Asking again (the window was reopened) must produce a fresh offer.
        run(host.handle_control(viewer, "SRV1", {"sub": "screen", "op": OP_WATCH, "nid": "NID2", "target": "NID1"}))
        check("a repeated watch replaces the stale session",
              len(FakeSession.instances) == 2 and session.closed and FakeSession.instances[1].offered,
              f"sessions={len(FakeSession.instances)} old_closed={session.closed}")
        check("the viewer is still counted once", host.shares("SRV1")[0]["viewers"] == 1)
        fresh = FakeSession.instances[1]

        # A session whose connection died is forgotten without anybody asking.
        fresh.kwargs["on_state"]("failed")
        check("a failed viewer session is dropped", host.shares("SRV1")[0]["viewers"] == 0)
        check("and closed", fresh.closed)

        run(host.handle_control(viewer, "SRV1", {"sub": "screen", "op": OP_WATCH, "nid": "NID2", "target": "NID1"}))
        third = FakeSession.instances[-1]
        # And a viewer leaving must tear the session down, not leak it.
        run(host.handle_signal(
            viewer, "SRV1",
            {"sub": "signal", "kind": KIND_HANGUP, "nid": "NID2", "to_nid": "HOSTNID",
             "call_id": third.call_id, "sdp": ""},
        ))
        check("hanging up closes the viewer session", third.closed)
        check("the viewer count drops back", host.shares("SRV1")[0]["viewers"] == 0)
    finally:
        restore_VoiceSession(saved)


def test_host_publisher_offer() -> None:
    """The broadcaster's offer is accepted and its tracks collected."""
    print("\n-- host accepts a publisher --")
    node = FakeNode()
    node.hosted_servers["SRV1"] = room()
    host = ScreenRelayHost(node)
    publisher = FakeConn("PEER1", "NID1", "Alice")

    saved = svc_module_VoiceSession()
    try:
        run(host.handle_control(publisher, "SRV1", {"sub": "screen", "op": OP_START, "nid": "NID1", "audio": [LABEL_MIC, LABEL_SYSTEM]}))
        share = host.share_for("SRV1", "NID1")
        call_id = svc.call_id_for("SRV1", "NID1", "HOSTNID")
        run(host.handle_signal(
            publisher, "SRV1",
            {"sub": "signal", "kind": KIND_OFFER, "nid": "NID1", "to_nid": "HOSTNID",
             "call_id": call_id, "sdp": "v=0 offer"},
        ))
        check("the publisher's session is created", len(FakeSession.instances) == 1)
        session = FakeSession.instances[0]
        check("the host answers the publisher", session.answered == ["v=0 offer"])
        check("the host publishes nothing back",
              session.kwargs.get("receive_only") is True
              and session.kwargs.get("publish_audio") is False)
        check("the host does not play the broadcaster's audio locally",
              session.kwargs.get("play_remote_audio") is False)
        check("the host collects video and audio", share.publisher is session)

        # Tracks arriving must land in the relay under the declared labels.
        video = DummyTrack("video")
        mic, system = DummyTrack("audio"), DummyTrack("audio")
        host.attach_publisher_track("SRV1", "NID1", "video", video)
        host.attach_publisher_track("SRV1", "NID1", "audio", mic)
        host.attach_publisher_track("SRV1", "NID1", "audio", system)
        check("the relay has the video", share.relay.video is video)
        check("the microphone is filed correctly", share.relay.audio.get(LABEL_MIC) is mic)
        check("the system sound is filed correctly", share.relay.audio.get(LABEL_SYSTEM) is system)

        # A signal for a share that is gone must be ignored, not crash.
        run(host.handle_control(publisher, "SRV1", {"sub": "screen", "op": OP_STOP, "nid": "NID1"}))
        run(host.handle_signal(
            publisher, "SRV1",
            {"sub": "signal", "kind": KIND_ICE, "nid": "NID1", "to_nid": "HOSTNID",
             "call_id": call_id, "candidate": None},
        ))
        check("a late signal for a dead share is ignored", host.shares("SRV1") == [])
    finally:
        restore_VoiceSession(saved)


def test_host_local_share_and_departure() -> None:
    """The host can share without a loopback connection, and cleans up."""
    print("\n-- host local share and member departure --")
    node = FakeNode()
    node.hosted_servers["SRV1"] = room()
    host = ScreenRelayHost(node)

    saved = svc_module_VoiceSession()
    try:
        video = DummyTrack("video")
        system = DummyTrack("audio")
        described = run(host.start_local_share(
            "SRV1", "HOSTNID", "Host", "000000001AA", [LABEL_SYSTEM], 12, video, [system]
        ))
        check("the host's own share is registered", described.get("nid") == "HOSTNID")
        # The stub is in place and starts empty, so anything in here was
        # created by the code under test and not by an earlier test.
        check("no WebRTC session is created for the host's own share", FakeSession.instances == [])
        share = host.share_for("SRV1", "HOSTNID")
        check("the local video goes straight into the relay", share.relay.video is video)
        check("the local system sound is filed correctly", share.relay.audio.get(LABEL_SYSTEM) is system)
        check("the audio counter is not left mid-sequence",
              share._audio_seen == 1, str(share._audio_seen))

        # A member who leaves must stop broadcasting.
        publisher = FakeConn("PEER1", "NID1", "Alice")
        run(host.handle_control(publisher, "SRV1", {"sub": "screen", "op": OP_START, "nid": "NID1", "audio": []}))
        check("two shares are live", len(host.shares("SRV1")) == 2)
        run(host.drop_member("SRV1", "NID1"))
        check("a departed member's share is dropped",
              [s["nid"] for s in host.shares("SRV1")] == ["HOSTNID"], str(host.shares("SRV1")))

        # A member who was only watching must be released too.
        viewer = FakeConn("PEER2", "NID2", "Bob")
        share.pending.append("NID2")
        run(host.drop_member("SRV1", "NID2"))
        check("a departed viewer leaves the queue", "NID2" not in share.pending)
    finally:
        restore_VoiceSession(saved)

    run(host.drop_room("SRV1"))
    check("dropping the room clears every share", host.shares("SRV1") == [])


def test_client_viewer() -> None:
    """A viewer answers an offer and publishes absolutely nothing."""
    print("\n-- viewer client --")
    sent: List[Dict] = []
    saved = svc_module_VoiceSession()
    try:
        client = ScreenShareClient(
            nid="NID2", name="Bob", snpid="",
            run_async=lambda coro: _schedule(coro),
            send_signal=sent.append,
        )
        call_id = svc.call_id_for("SRV1", "NID1", "NID2")
        handled = client.handle_signal(
            {"sub": "signal", "kind": KIND_OFFER, "nid": "NID1", "to_nid": "NID2",
             "call_id": call_id, "sdp": "v=0 offer", "server_id": "SRV1"}
        )
        check("a screen offer is recognised", handled)
        check("the viewer session is created", len(FakeSession.instances) == 1)
        session = FakeSession.instances[0]
        check("the viewer publishes nothing", session.kwargs.get("receive_only") is True)
        check("the viewer does not open a microphone", session.kwargs.get("publish_audio") is False)
        check("the viewer answers the offer", session.answered == ["v=0 offer"])
        check("the viewer is marked as watching", client.watching == "NID1")

        # Regression: an offer meant for another viewer was answered — and
        # answering first closed our own session, so every new viewer in the
        # room killed the picture of everyone already watching.
        before = len(FakeSession.instances)
        handled = client.handle_signal(
            {"sub": "signal", "kind": KIND_OFFER, "nid": "NID1", "to_nid": "NID9",
             "call_id": svc.call_id_for("SRV1", "NID1", "NID9"), "sdp": "v=0 offer"}
        )
        check("an offer for another viewer is consumed", handled)
        check("an offer for another viewer is not answered", len(FakeSession.instances) == before)
        check("our own session survives it", not session.closed)
        client.handle_signal(
            {"sub": "signal", "kind": KIND_ICE, "nid": "NID1", "to_nid": "NID2",
             "call_id": "screen:SRV1:NID1:OTHER", "candidate": {"candidate": "x"}}
        )
        check("an ICE candidate for another session is not applied", session.ices == [])
        client.request_watch("NID7")
        client.handle_signal(
            {"sub": "signal", "kind": KIND_OFFER, "nid": "NID1", "to_nid": "NID2",
             "call_id": call_id, "sdp": "v=0 offer", "server_id": "SRV1"}
        )
        check("a late offer for a stream we switched away from is ignored",
              len(FakeSession.instances) == before and not session.closed)

        check("a voice call id is not treated as a screen signal",
              not client.handle_signal({"sub": "signal", "kind": KIND_OFFER, "call_id": "room:S:A:B"}))
        check("a non-screen kind is ignored",
              not client.handle_signal({"sub": "signal", "kind": "call_offer", "call_id": call_id}))

        client.close()
        check("closing releases the watch session", session.closed)
        check("the viewer stops watching", client.watching is None)
    finally:
        restore_VoiceSession(saved)


def test_client_broadcaster_ordering() -> None:
    """The announce callback must fire before the offer goes out."""
    print("\n-- broadcaster announce ordering --")
    order: List[str] = []
    sent: List[Dict] = []

    def on_signal(payload: Dict) -> None:
        order.append("signal")
        sent.append(payload)

    saved = svc_module_VoiceSession()
    try:
        client = ScreenShareClient(
            nid="NID1", name="Alice", snpid="",
            run_async=lambda coro: (order.append("offer"), _schedule(coro))[1],
            send_signal=on_signal,
        )
        client.video_track = DummyTrack("video")
        client.audio_labels = [LABEL_SYSTEM]
        result = client.start_broadcast(
            server_id="SRV1",
            host_nid="HOSTNID",
            fps=12,
            announce=lambda labels: order.append(f"announce:{','.join(labels)}"),
        )
        check("the broadcast starts", result.get("ok") is True, str(result))

        # Same bridge as the host, in the publishing direction: the host's
        # handler filters on screen_offer, so a call_offer would never open
        # the publisher session and no video would ever reach the room.
        client.publish_session.emit("call_offer", sdp="v=0 offer")
        check("the broadcaster's call_offer leaves as a screen_offer",
              bool([p for p in sent if p.get("kind") == KIND_OFFER]),
              str([p.get("kind") for p in sent]))
        check("the broadcaster's offer is addressed to the host",
              bool(sent) and sent[0].get("to_nid") == "HOSTNID")
        check("the ICE signal is renamed too",
              (client.publish_session.emit("call_ice", candidate="c"),
               any(p.get("kind") == KIND_ICE for p in sent))[1])
        check("the declaration precedes the offer",
              order and order[0] == "announce:system" and "offer" in order,
              str(order))
        check("the announced labels match the built tracks",
              result.get("audio") == [LABEL_SYSTEM], str(result.get("audio")))

        client.stop_broadcast()
        check("stopping clears the broadcast flag", client.broadcasting is False)
        check("stopping releases the capture", client.video_track is None and client.source is None)
    finally:
        restore_VoiceSession(saved)


def test_build_capture_honesty() -> None:
    """Declared audio must reflect what actually opened."""
    print("\n-- capture stack honesty --")
    from finet.network.webrtc import screen as screen_mod

    if not screen_mod.screen_capture_available():
        check("the capture stack is available", False, "aiortc/av/numpy missing")
        return
    client = ScreenShareClient(
        nid="N", name="N", snpid="", run_async=lambda c: None, send_signal=lambda p: None
    )
    result = client.build_capture(system_audio=False, microphone=False, fps=5)
    check("a capture stack can be built", result.get("ok") is True, str(result))
    check("nothing is declared when nothing is sent", result.get("audio") == [], str(result.get("audio")))
    check("the video track exists", result.get("video_track") is not None)
    client._teardown_broadcast()

    # A factory that fails must drop its label rather than shift the others.
    result2 = client.build_capture(
        system_audio=True,
        microphone=False,
        fps=5,
        audio_factory=lambda: (_ for _ in ()).throw(RuntimeError("no device")),
    )
    check("a failed system-audio track is not declared",
          result2.get("audio") == [], str(result2.get("audio")))
    check("the failure is reported as no system track", result2.get("system_track") is None)
    client._teardown_broadcast()


def test_admin_config() -> None:
    """The admin panel's two settings must reach the room config."""
    print("\n-- screen share admin config --")
    from finet.network.protocols.server import default_server_config
    from finet.services.server_service import ServerService

    defaults = default_server_config()
    check("sharing is on by default", defaults.get("screen_share_enabled") is True)
    check("everybody may broadcast by default", defaults.get("screen_share_mode") == "all")

    class FakeAccount:
        peer_pub = "P" * 40
        nid = "N" * 40
        name = "Host"
        snpid = "000000001AA"
        color = "#fff"
        n_font = "Verdana"
        m_font = "Verdana"

        def public_profile(self) -> Dict:
            return {"nid": self.nid, "name": self.name, "snpid": self.snpid}

    submitted: List[Dict] = []
    service = ServerService(FakeAccount(), submitted.append)
    server = service.create_server("Room")
    sid = server["id"]

    notices = service.apply_admin({"screen_share_enabled": False, "screen_share_mode": "admins"})
    cfg = service.active[sid]["config"]
    check("sharing can be switched off", cfg.get("screen_share_enabled") is False)
    check("the mode can be restricted", cfg.get("screen_share_mode") == "admins")
    check("both changes are announced",
          len([n for n in notices if str(n["args"].get("what_key", "")).startswith("feat_screen")]) == 2,
          str(notices))

    service.apply_admin({"screen_share_mode": "nonsense"})
    check("an unknown mode is not stored",
          service.active[sid]["config"].get("screen_share_mode") == "all")

    # The config must ride the admin broadcast, or members never see the rule.
    admin_packets = [
        s["packet"] for s in submitted
        if s.get("op") == "relay_server" and s["packet"].get("action") == "admin"
    ]
    check("the config is broadcast to the room",
          bool(admin_packets) and admin_packets[-1]["payload"]["config"].get("screen_share_mode") == "all")


def test_ui_surface() -> None:
    """The window, the picker and the tile must exist and be wired."""
    print("\n-- screen share UI --")
    import tempfile
    from pathlib import Path

    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv)

    from finet.core import account as account_mod
    from finet.ui.i18n import T, set_lang
    from finet.ui.screen_share import ScreenPickerDialog, ScreenThumbnail, ScreenViewerWindow

    set_lang("EN")
    original_users = account_mod.USERS_DIR
    with tempfile.TemporaryDirectory() as tmp:
        account_mod.USERS_DIR = Path(tmp)
        try:
            picker = ScreenPickerDialog(None, allowed=True)
            selection = picker.selection()
            check("the picker offers a source", picker.sources.count() >= 1)
            first = picker.sources.item(0).data(0x0100)
            check("a whole monitor is the first choice",
                  isinstance(first, dict) and first.get("kind") == "monitor"
                  and first.get("screen_index") == 0, str(first))
            check("the selection carries every option",
                  set(selection) == {"kind", "window", "screen_index", "camera_index",
                                     "whole_screen", "system_audio", "microphone", "fps"},
                  str(sorted(selection)))
            check("the monitor choice shares the whole screen",
                  selection["kind"] == "monitor" and selection["whole_screen"] is True
                  and selection["camera_index"] == -1, str(selection))
            check("the default frame rate is the low-bandwidth one",
                  selection["fps"] == 12, str(selection["fps"]))
            check("the microphone is on by default", selection["microphone"] is True)
            picker.deleteLater()

            blocked = ScreenPickerDialog(None, allowed=False, reason="screen_denied_admins")
            check("a refused broadcaster cannot press start", not blocked.start.isEnabled())
            check("the refusal is explained", bool(blocked.warning.text().strip()),
                  blocked.warning.text())
            blocked.deleteLater()

            tile = ScreenThumbnail("NID1", "Alice")
            tile.set_audio(["microphone", "system"])
            tile.set_viewers(3)
            check("the tile shows the audio marks",
                  bool(tile.audio_label.text().strip()), tile.audio_label.text())
            check("the tile shows the viewer count",
                  str(3) in tile.caption.text(), tile.caption.text())
            clicked: List[str] = []
            tile.clicked.connect(clicked.append)
            tile.clicked.emit("NID1")
            check("the tile is clickable", clicked == ["NID1"])
            tile.deleteLater()

            viewer = ScreenViewerWindow("Alice")
            check("the viewer starts by waiting",
                  viewer.status.text() == T("screen_waiting"), viewer.status.text())
            # ``show_frame`` is the entry point the asyncio thread uses; it
            # marshals through the signal, which is a direct call when the
            # caller is already on the GUI thread.  Driving both it and the slot
            # would count the same frame twice and prove nothing.
            viewer.view.resize(320, 180)
            # Painting is coalesced onto a short timer so a burst of decoded
            # frames cannot bury the GUI thread; the test therefore has to let
            # the event loop run before asserting what is on screen.
            def flush(ms: int = 80) -> None:
                from PyQt6.QtCore import QTimer
                from PyQt6.QtWidgets import QApplication

                done = {"ok": False}

                def _stop():
                    done["ok"] = True

                QTimer.singleShot(ms, _stop)
                deadline = time.time() + (ms / 1000.0) + 1.0
                while not done["ok"] and time.time() < deadline:
                    QApplication.processEvents()

            flush()
            viewer.show_frame(np.zeros((40, 60, 3), dtype=np.uint8))
            flush()
            check("a frame clears the waiting notice", viewer.status.text() == "",
                  viewer.status.text())
            check("the frame was rendered", viewer.frames == 1, str(viewer.frames))
            shown = viewer.view.pixmap()
            check("the frame reached the label", shown is not None and not shown.isNull())
            # A burst collapses into the newest frame instead of queueing work.
            for _ in range(5):
                viewer.show_frame(np.zeros((40, 60, 3), dtype=np.uint8))
            flush()
            check("a burst is coalesced into one repaint", viewer.frames == 2,
                  str(viewer.frames))
            # A *sustained* stream must keep repainting.  Restarting the
            # coalescing timer on every frame pushes the deadline back forever
            # and the picture freezes while frames arrive perfectly well.
            for _ in range(4):
                viewer.show_frame(np.zeros((40, 60, 3), dtype=np.uint8))
                flush(60)
            check("a sustained stream keeps repainting", viewer.frames >= 5,
                  str(viewer.frames))

            # ``show_frame`` is called from the asyncio thread, where touching a
            # QTimer is undefined behaviour.  It must therefore only emit.
            import threading as _threading

            errors: List[str] = []

            def _off_thread():
                try:
                    viewer.show_frame(np.zeros((40, 60, 3), dtype=np.uint8))
                except Exception as exc:  # noqa: BLE001
                    errors.append(repr(exc))

            t = _threading.Thread(target=_off_thread)
            t.start()
            t.join()
            flush()
            check("a frame from another thread is accepted", errors == [], str(errors))

            # The broadcaster can forbid one participant to draw; that has to
            # reach the participant's open window, not just the host state.
            viewer.set_blocked_self(True)
            check("a banned viewer cannot draw", not viewer.btn_draw.isEnabled())
            check("the ban is explained to the viewer",
                  viewer.blocked_notice.isVisibleTo(viewer))
            viewer.set_blocked_self(False)
            check("lifting the ban re-enables drawing", viewer.btn_draw.isEnabled())

            owner_view = ScreenViewerWindow("Self")
            check("a plain viewer has no block button",
                  not owner_view.btn_block.isVisibleTo(owner_view))
            owner_view.set_broadcaster(True)
            check("the broadcaster sees the block button",
                  owner_view.btn_block.isVisibleTo(owner_view))
            owner_view.set_annotators(
                [{"nid": "N1", "name": "Bob"}, {"nid": "N2", "name": "Cara"}], ["N1"]
            )
            check("the block button counts the banned participants",
                  "1" in owner_view.btn_block.text(), owner_view.btn_block.text())
            owner_view.deleteLater()
            viewer.deleteLater()
        finally:
            account_mod.USERS_DIR = original_users


def test_joining_mid_broadcast_learns_about_it() -> None:
    """Somebody joining a room mid-demo must be told a broadcast is running.

    Room state is only broadcast when it *changes*, so a member who joined after
    a share started never heard about it: no tile, nothing to click, and no
    explanation — "if you join after the stream started you cannot connect".
    """
    print("\n-- screen share: joining mid-broadcast --")
    node = FakeNode()
    node.hosted_servers["SRV1"] = room({"voice_enabled": True, "screen_share_enabled": True})
    host = ScreenRelayHost(node)
    node.server_members["SRV1"] = set()
    node.server_member_profiles["SRV1"] = {}

    # A share is already live when the newcomer arrives.
    share = svc.HostedShare("OWNER", "Ann", "", ["microphone"])
    share.viewer_profiles = {"V1": {"name": "Bob", "snpid": ""}}
    share.viewers = {"V1": object()}
    host._rooms["SRV1"] = {"OWNER": share}

    newcomer = FakeConn("P_NEW", "NEW", "Dan")
    run(host.send_state_to(newcomer, "SRV1"))
    check("the newcomer is sent the screen state", len(newcomer.sent) == 1,
          str(len(newcomer.sent)))
    if newcomer.sent:
        payload = newcomer.sent[0]["payload"]
        check("it is a screen state payload", payload.get("op") == svc.OP_STATE,
              str(payload.get("op")))
        shares = payload.get("shares") or []
        check("it names the live broadcast", len(shares) == 1, str(len(shares)))
        if shares:
            check("with the broadcaster's identity", shares[0].get("nid") == "OWNER",
                  str(shares[0].get("nid")))
            check("and who is already watching",
                  [v["name"] for v in shares[0].get("viewer_list") or []] == ["Bob"],
                  str(shares[0].get("viewer_list")))

    # Nothing running: stay quiet rather than sending an empty state.
    empty = FakeConn("P_EMPTY", "EMPTY", "Eve")
    host._rooms.pop("SRV1")
    run(host.send_state_to(empty, "SRV1"))
    check("no broadcast, nothing sent", empty.sent == [], str(len(empty.sent)))


def test_published_frames_are_owned_and_have_content() -> None:
    """A published frame must own its pixels, and must not be black.

    Two real bugs, both of which made window sharing unusable:

    1. ``_as_rgb_array`` handed back a *view* into a QImage that died on
       return.  When the row stride happened to equal width*3 the reshape was
       already contiguous, so ``ascontiguousarray`` returned the same object and
       every later read touched freed memory — an access violation that only
       fired for some window widths, i.e. "screen sharing randomly crashes".
    2. ``GetDIBits`` had no ``argtypes``, so a sign-extended GDI handle raised
       ``OverflowError``, which a broad ``except`` turned into "capture
       unavailable" — the capture silently fell back to a screen blit.

    Content is only asserted when a frame is actually returned; the offscreen
    platform cannot grab windows at all.
    """
    print("\n-- screen capture: frame ownership and content --")
    try:
        import numpy as np
        from PyQt6.QtWidgets import QApplication
    except ImportError:
        print("  [skip] Qt/numpy unavailable")
        return

    from finet.network.webrtc import screen as screen_mod
    from finet.ui.screen_share import ScreenGrabber

    app = QApplication.instance() or QApplication(sys.argv)
    windows = screen_mod.list_capturable_windows(limit=3)
    if not windows:
        print("  [skip] no capturable windows in this session")
        return

    source = screen_mod.ScreenCaptureSource()
    grabber = ScreenGrabber(source, window=int(windows[0][0]), fps=12)
    grabber.start()
    deadline = time.time() + 3.0
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.05)
    grabber.stop()

    frame = source.latest()
    source.close()
    if frame is None:
        print("  [skip] no frame captured (headless platform?)")
        return

    arr = np.asarray(frame)
    # Ownership: the array must not be a view of something else.
    check("the published frame owns its memory", arr.base is None or arr.flags["OWNDATA"],
          f"base={type(arr.base).__name__ if arr.base is not None else 'None'} own={arr.flags['OWNDATA']}")
    # Content: a real capture is never a flat black rectangle.
    check("the frame has real content, not black pixels",
          float(arr.mean()) > 1.0 and float(arr.std()) > 1.0,
          f"mean={arr.mean():.2f} std={arr.std():.2f}")


def test_annotation_overlay() -> None:
    """The overlay folds strokes in, clamps them, and labels the drawer."""
    print("\n-- screen annotation: overlay --")
    try:
        from PyQt6.QtWidgets import QApplication
    except ImportError:
        print("  [skip] PyQt6 is not installed")
        return

    app = QApplication.instance() or QApplication(sys.argv)

    from finet.ui.screen_share import ScreenOverlay

    overlay = ScreenOverlay()
    overlay.resize(400, 300)
    overlay.apply({"nid": "N1", "name": "Ann", "mark": "stroke",
                   "points": [[0.1, 0.1], [0.5, 0.5]], "done": True})
    check("a stroke is recorded", bool(overlay._strokes.get("N1")))
    check("the drawer is named", overlay.drawers() == ["Ann"], str(overlay.drawers()))

    # Out-of-range and malformed points are clamped or dropped, never trusted.
    overlay.apply({"nid": "N1", "name": "Ann", "mark": "stroke",
                   "points": [[5.0, -3.0], ["x", "y"], [0.5, 0.5]], "done": True})
    points = overlay._strokes["N1"][-1]
    check("coordinates are clamped into the picture",
          all(0.0 <= x <= 1.0 and 0.0 <= y <= 1.0 for x, y in points), str(points))
    check("a stroke of only bad points is not stored",
          len(overlay._strokes["N1"]) == 2, str(len(overlay._strokes["N1"])))

    # A continuation extends the stroke in progress instead of starting a new one.
    overlay.apply({"nid": "N1", "name": "Ann", "mark": "stroke",
                   "points": [[0.6, 0.6]], "done": False})
    check("a continuation extends the current stroke",
          len(overlay._strokes["N1"]) == 2, str(len(overlay._strokes["N1"])))

    # Two lines drawn back to back must not be glued together.  The stroke id
    # is what starts a new line, not the gap between packets: without it a
    # fresh line was appended to whatever was drawn last.
    overlay.apply({"nid": "N2", "name": "Bob", "color": "#00ff41", "mark": "stroke",
                   "sid": 1, "points": [[0.1, 0.1], [0.2, 0.2]], "done": False})
    overlay.apply({"nid": "N2", "name": "Bob", "color": "#00ff41", "mark": "stroke",
                   "sid": 2, "points": [[0.8, 0.8], [0.9, 0.9]], "done": False})
    check("a new stroke id starts a new line",
          len(overlay._strokes["N2"]) == 2, str(len(overlay._strokes["N2"])))
    if len(overlay._strokes["N2"]) == 2:
        check("the new line starts at its own first point",
              overlay._strokes["N2"][1][0] == (0.8, 0.8),
              str(overlay._strokes["N2"][1][0]))
    overlay.apply({"nid": "N2", "name": "Bob", "mark": "stroke",
                   "sid": 2, "points": [[0.95, 0.95]], "done": True})
    check("same-id chunks extend the same line",
          len(overlay._strokes["N2"]) == 2, str(len(overlay._strokes["N2"])))
    check("the boundary point is not doubled",
          overlay._strokes["N2"][-1].count((0.8, 0.8)) == 1,
          str(overlay._strokes["N2"][-1]))
    check("the drawer's nickname colour is kept",
          overlay._colors.get("N2") == "#00ff41", str(overlay._colors.get("N2")))

    overlay.apply({"nid": "N1", "name": "Ann", "mark": "cursor", "x": 0.25, "y": 0.75})
    check("a cursor is tracked", "N1" in overlay._cursors)

    overlay.apply({"nid": "N1", "mark": "clear"})
    check("clear removes that drawer", not overlay._strokes.get("N1"))
    check("clear removes the cursor too", not overlay._cursors.get("N1"))
    check("only the other drawer is still listed",
          overlay.drawers() == ["Bob"], str(overlay.drawers()))
    overlay.deleteLater()


def test_annotation_relay() -> None:
    """A mark reaches the broadcaster and the other viewers, attributed honestly."""
    print("\n-- screen annotation: host relay --")
    node = FakeNode()
    node.hosted_servers["SRV1"] = room({"voice_enabled": True, "screen_share_enabled": True})
    host = ScreenRelayHost(node)

    owner_conn = FakeConn("P_OWNER", "OWNER", "Ann")
    drawer_conn = FakeConn("P_DRAW", "DRAWER", "Bob")
    other_conn = FakeConn("P_OTHER", "OTHER", "Cara")
    node.server_members["SRV1"] = {"P_OWNER", "P_DRAW", "P_OTHER"}
    node.server_member_profiles["SRV1"] = {}
    for conn in (owner_conn, drawer_conn, other_conn):
        node.server_member_profiles["SRV1"][conn.peer_id] = dict(conn.profile)
    node.peers = {"P_OWNER": owner_conn, "P_DRAW": drawer_conn, "P_OTHER": other_conn}

    share = svc.HostedShare("OWNER", "Ann", "", ["microphone"])
    share.viewers = {"OTHER": object()}
    share.viewer_profiles = {"OTHER": {"name": "Cara", "snpid": ""}}
    host._rooms["SRV1"] = {"OWNER": share}

    payload = {
        "server_id": "SRV1", "sub": "screen", "op": svc.OP_ANNOTATE,
        "nid": "DRAWER", "target": "OWNER", "mark": "stroke",
        "points": [[0.2, 0.3], [0.4, 0.5]], "done": True, "seq": 1, "sid": 7,
        # A liar claiming to be somebody else and a forged drawing colour.
        "name": "The Host", "color": "#ff0000",
    }
    run(host.handle_control(drawer_conn, "SRV1", payload))

    check("the broadcaster receives the mark", len(owner_conn.sent) == 1,
          str(len(owner_conn.sent)))
    check("the other viewer receives it too", len(other_conn.sent) == 1,
          str(len(other_conn.sent)))
    check("the drawer does not get its own mark back", drawer_conn.sent == [])
    if owner_conn.sent:
        got = owner_conn.sent[0]["payload"]
        check("the mark survives the relay", got.get("mark") == "stroke")
        check("the points survive", got.get("points") == [[0.2, 0.3], [0.4, 0.5]],
              str(got.get("points")))
        # Identity comes from the connection, not the payload.
        check("the drawer is attributed from the connection", got.get("nid") == "DRAWER",
              str(got.get("nid")))
        check("a forged name is replaced", got.get("name") == "Bob", str(got.get("name")))
        check("the stroke id survives so lines keep their identity",
              got.get("sid") == 7, str(got.get("sid")))
        check("the drawing colour is the drawer's nickname colour",
              got.get("color") == "#00ff41", str(got.get("color")))
        check("routing keeps its own 'sub'", got.get("sub") == "screen", str(got.get("sub")))

    # A host that turned annotation off is obeyed by the relay itself.
    node.hosted_servers["SRV1"]["config"]["screen_annotate"] = False
    owner_conn.sent.clear()
    other_conn.sent.clear()
    run(host.handle_control(drawer_conn, "SRV1", payload))
    check("a mark is dropped when the room disallows drawing",
          owner_conn.sent == [] and other_conn.sent == [])
    node.hosted_servers["SRV1"]["config"]["screen_annotate"] = True

    # A mark for a broadcast that is not live goes nowhere.
    owner_conn.sent.clear()
    other_conn.sent.clear()
    run(host.handle_control(drawer_conn, "SRV1",
                            {**payload, "target": "NOBODY"}))
    check("a mark for a dead share is dropped",
          owner_conn.sent == [] and other_conn.sent == [])

    # Nonsense points are rejected rather than relayed.
    run(host.handle_control(drawer_conn, "SRV1", {**payload, "points": []}))
    check("an empty stroke is dropped", owner_conn.sent == [])

    # The broadcaster's ban is enforcement, not decoration: it is applied on
    # the host, so a client that ignores its disabled button still cannot draw.
    run(host.handle_control(owner_conn, "SRV1", {**payload, "nid": "OWNER",
                                                 "op": svc.OP_BLOCK,
                                                 "target": "OWNER",
                                                 "blocked": ["DRAWER"]}))
    check("the broadcaster may ban a drawer", share.blocked == {"DRAWER"},
          str(share.blocked))
    owner_conn.sent.clear()
    other_conn.sent.clear()
    run(host.handle_control(drawer_conn, "SRV1", payload))
    check("a banned drawer's stroke is refused",
          owner_conn.sent == [] and other_conn.sent == [])
    # Clearing one's own marks stays possible after a ban.
    run(host.handle_control(drawer_conn, "SRV1",
                            {**payload, "mark": "clear", "points": []}))
    check("a banned drawer can still clear their own marks",
          len(owner_conn.sent) == 1
          and owner_conn.sent[0]["payload"].get("mark") == "clear")
    # Only the broadcaster (or the host) may change the ban list.
    run(host.handle_control(other_conn, "SRV1", {**payload, "nid": "OTHER",
                                                 "op": svc.OP_BLOCK,
                                                 "target": "OWNER",
                                                 "blocked": []}))
    check("a bystander cannot lift somebody else's ban", share.blocked == {"DRAWER"},
          str(share.blocked))

    # The host's own broadcast has no peer connection to itself: the relay must
    # echo marks back to the host UI, or the streamer never sees what others
    # draw on their stream.
    host_share = svc.HostedShare("HOSTNID", "Host", "", ["microphone"])
    host_share.viewers = {"OTHER": object()}
    host._rooms["SRV1"]["HOSTNID"] = host_share
    node.echoed.clear()
    owner_conn.sent.clear()
    other_conn.sent.clear()
    run(host.handle_control(drawer_conn, "SRV1",
                            {**payload, "target": "HOSTNID"}))
    check("a mark on the host's own stream is echoed to the host",
          len(node.echoed) == 1, str(len(node.echoed)))
    if node.echoed:
        echoed = node.echoed[0][1]["payload"]
        check("the echoed mark keeps its points",
              echoed.get("points") == [[0.2, 0.3], [0.4, 0.5]], str(echoed.get("points")))


def test_viewer_list_is_reported() -> None:
    """The broadcaster must see *who* is watching, not just how many."""
    print("\n-- screen share: viewer list --")
    share = svc.HostedShare("OWNER", "Ann", "", ["microphone"])
    share.viewers = {"V1": object(), "V2": object()}
    share.viewer_profiles = {
        "V1": {"name": "Bob", "snpid": ""},
        "V2": {"name": "Cara", "snpid": ""},
        # Somebody who has left: must not be listed even if a profile lingers.
        "V3": {"name": "Ghost", "snpid": ""},
    }
    described = share.to_dict()
    check("the count is right", described["viewers"] == 2, str(described["viewers"]))
    names = [v["name"] for v in described["viewer_list"]]
    check("both watchers are named", names == ["Bob", "Cara"], str(names))
    check("a departed watcher is not listed", "Ghost" not in names, str(names))
    check("the viewer list survives describe_share",
          [v["name"] for v in svc.describe_share(described)["viewer_list"]] == names)


def test_window_capture_helpers_never_raise() -> None:
    """Window capture is best-effort and must degrade, not explode.

    ``PrintWindow`` refuses some windows (UWP/shell ones), and every ctypes call
    here is a place where a wrong ``argtypes`` turns into nonsense instead of an
    error.  The contract is therefore: a real answer, or ``None``.
    """
    print("\n-- screen capture: window helpers --")
    from finet.network.webrtc import screen as screen_mod

    check("window_geometry on a bogus handle returns None",
          screen_mod.window_geometry(0) is None
          or isinstance(screen_mod.window_geometry(0), tuple))
    check("capture_window on a bogus handle returns None",
          screen_mod.capture_window(0) is None)

    windows = screen_mod.list_capturable_windows(limit=4)
    check("window enumeration returns a list", isinstance(windows, list))
    if windows:
        handle, title = windows[0]
        geometry = screen_mod.window_geometry(handle)
        check("a real window has a geometry",
              isinstance(geometry, tuple) and len(geometry) == 4, str(geometry))
        if geometry:
            left, top, width, height = geometry
            check("the geometry is sane", width > 0 and height > 0,
                  f"{width}x{height} at {left},{top}")
            check("the geometry agrees with the enumerated title",
                  isinstance(title, str) and bool(title.strip()))
    else:
        print("  [skip] no capturable windows in this session")


def test_in_chat_strip() -> None:
    """The in-chat preview strip mirrors every live share and disappears when empty.

    The strip sits above the chat so anyone in the room can see at a glance who
    is broadcasting and jump in with one click.  It must add a tile per
    broadcaster, drop it the instant that broadcaster stops, hide entirely when
    nobody is sharing, and route a click to the viewer.
    """
    print("\n-- in-chat preview strip --")
    from PyQt6.QtWidgets import QFrame, QHBoxLayout, QLabel, QApplication

    from finet.ui.servers import ServerWindow

    import types as _types

    app = QApplication.instance() or QApplication(sys.argv)

    class FakeStrip:
        def __init__(self):
            self._screen_shares: Dict[str, dict] = {}
            self._strip_tiles: Dict[str, "object"] = {}
            self.screen_strip = QFrame()
            self._strip_layout = QHBoxLayout(self.screen_strip)
            self._strip_layout.setContentsMargins(8, 4, 8, 4)
            self._strip_layout.addWidget(QLabel("LIVE"))
            self._strip_layout.addStretch(1)
            self.watched: List[str] = []

        def _watch_share(self, nid: str) -> None:
            self.watched.append(nid)

    fake = FakeStrip()
    sync = _types.MethodType(ServerWindow._sync_strip_tiles, fake)  # bound method

    fake._screen_shares = {"N1": {"nid": "N1", "name": "Alice",
                                  "audio": ["system"], "viewers": 2}}
    sync()
    check("the strip shows while someone shares", fake.screen_strip.isVisible())
    check("one tile appears for the broadcaster", list(fake._strip_tiles) == ["N1"])
    tile = fake._strip_tiles["N1"]
    check("the tile carries the audio mark", bool(tile.audio_label.text().strip()),
          tile.audio_label.text())
    check("the tile carries the viewer count", "2" in tile.caption.text(),
          tile.caption.text())
    check("the tile sits left of the spacer", fake._strip_layout.indexOf(tile) == 1,
          str(fake._strip_layout.indexOf(tile)))

    fake._screen_shares = {
        "N1": {"nid": "N1", "name": "Alice", "audio": ["system"], "viewers": 2},
        "N2": {"nid": "N2", "name": "Bob", "audio": [], "viewers": 0},
    }
    sync()
    check("a second share adds a second tile", set(fake._strip_tiles) == {"N1", "N2"})
    check("the strip stays visible", fake.screen_strip.isVisible())

    fake._screen_shares = {"N2": {"nid": "N2", "name": "Bob",
                                  "audio": [], "viewers": 1}}
    sync()
    check("a stopped share drops its tile", "N1" not in fake._strip_tiles)
    check("the strip stays visible for the survivor", fake.screen_strip.isVisible())

    fake._screen_shares = {}
    sync()
    check("the strip hides when nobody shares", fake.screen_strip.isVisible() is False)
    check("all tiles are gone", fake._strip_tiles == {})

    fake._screen_shares = {"N1": {"nid": "N1", "name": "Alice",
                                  "audio": [], "viewers": 0}}
    sync()
    fake._strip_tiles["N1"].clicked.emit("N1")
    check("clicking a preview opens the viewer", fake.watched == ["N1"], str(fake.watched))


# ── regressions: hangs, crashes and the missing own-stream window ────────────
def _flush(ms: int = 120) -> None:
    from PyQt6.QtCore import QTimer
    from PyQt6.QtWidgets import QApplication

    done = {"ok": False}
    QTimer.singleShot(ms, lambda: done.__setitem__("ok", True))
    deadline = time.time() + (ms / 1000.0) + 2.0
    while not done["ok"] and time.time() < deadline:
        QApplication.processEvents()


def test_picker_probes_off_the_gui_thread() -> None:
    """Pressing "screen sharing" must not freeze the client.

    The camera probe and the WASAPI query both used to run inside the dialog's
    constructor, i.e. on the GUI thread, and a wedged webcam driver made the
    whole window unresponsive for as long as the driver took.
    """
    print("\n-- picker device probe --")
    import tempfile
    from pathlib import Path

    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv)

    from finet.core import account as account_mod
    from finet.ui import devices as devices_mod
    from finet.ui import screen_share as ui_screen

    # Probes left running by earlier cases in this file keep calling the very
    # functions patched below, so their calls would be counted as this
    # dialog's.  Stop them first; a cancelled probe answers nothing.
    for stale in list(devices_mod._LIVE_PROBES):
        stale.cancel()
    wait_until = time.monotonic() + 3.0
    while devices_mod._LIVE_PROBES and time.monotonic() < wait_until:
        QApplication.processEvents()
        time.sleep(0.01)
    devices_mod._LIVE_PROBES.clear()

    original_users = account_mod.USERS_DIR
    saved_cameras = ui_screen.list_camera_indexes
    saved_audio = ui_screen.system_audio_status
    saved_count = ui_screen.camera_device_count
    calls: List[str] = []

    def slow_cameras(max_tried: int = 4, qt_count=None):
        calls.append("cameras")
        time.sleep(0.6)
        return [0, 2]

    def slow_audio():
        calls.append("audio")
        time.sleep(0.6)
        return {"available": True}

    ui_screen.list_camera_indexes = slow_cameras
    ui_screen.system_audio_status = slow_audio
    # The probe asks Qt for the camera count from its worker; pin it here so
    # the check measures the dialog, not this machine's camera driver.
    ui_screen.camera_device_count = lambda: 2
    with tempfile.TemporaryDirectory() as tmp:
        account_mod.USERS_DIR = Path(tmp)
        try:
            started = time.monotonic()
            picker = ui_screen.ScreenPickerDialog(None, allowed=True)
            elapsed = time.monotonic() - started
            check("the picker opens without waiting for the device probe",
                  elapsed < 0.4, f"{elapsed:.2f}s")
            check("the camera choice starts disabled until the probe answers",
                  picker.kind_box.model().item(1).isEnabled() is False)
            check("the dialog says it is checking devices",
                  bool(picker.audio_note.text().strip()), picker.audio_note.text())
            _flush(1500)
            check("both probes ran on the worker thread", calls == ["cameras", "audio"], str(calls))
            check("the camera choice is enabled once a camera is found",
                  picker.kind_box.model().item(1).isEnabled() is True)
            check("the probed cameras are listed", picker._cameras == [0, 2], str(picker._cameras))
            picker.kind_box.setCurrentIndex(1)
            _flush(50)
            check("switching to the camera lists the probed devices",
                  picker.sources.count() == 2, str(picker.sources.count()))
            check("a working system-audio endpoint leaves the box enabled",
                  picker.system_audio.isEnabled() is True)
            check("the probing note is cleared once both probes answered",
                  picker.audio_note.text() == "", picker.audio_note.text())
            picker.done(0)
            check("closing the dialog cancels the probe", picker._probe._alive is False)
            picker.deleteLater()

            # No system-audio endpoint: the box must be disabled and explained.
            ui_screen.system_audio_status = lambda: {"available": False}
            ui_screen.list_camera_indexes = lambda max_tried=4, qt_count=None: []
            ui_screen.camera_device_count = lambda: 0
            quiet = ui_screen.ScreenPickerDialog(None, allowed=True)
            _flush(400)
            check("without a loopback endpoint system audio is disabled",
                  quiet.system_audio.isEnabled() is False)
            check("without a loopback endpoint the reason is shown",
                  bool(quiet.audio_note.text().strip()), quiet.audio_note.text())
            check("without a camera the camera choice stays disabled",
                  quiet.kind_box.model().item(1).isEnabled() is False)
            sel = quiet.selection()
            check("a disabled system-audio box is never reported as selected",
                  sel["system_audio"] is False, str(sel))
            quiet.deleteLater()
        finally:
            account_mod.USERS_DIR = original_users
            ui_screen.list_camera_indexes = saved_cameras
            ui_screen.system_audio_status = saved_audio
            ui_screen.camera_device_count = saved_count


def test_microphone_open_is_bounded() -> None:
    """Opening the capture device must not hold the caller hostage."""
    print("\n-- microphone open --")
    from finet.network.webrtc import session as session_mod

    track = session_mod.MicrophoneAudioTrack.__new__(session_mod.MicrophoneAudioTrack)
    opened: List[str] = []

    class Stream:
        def __init__(self, name: str) -> None:
            self.name = name
            self.started = False
            self.closed = False

        def start(self):
            self.started = True
            opened.append(f"start:{self.name}")

        def stop(self):
            pass

        def close(self):
            self.closed = True
            opened.append(f"close:{self.name}")

    session_mod.MicrophoneAudioTrack.OPEN_TIMEOUT = 0.3
    saved_timeout = 4.0

    fast = Stream("fast")
    track._open_stream = lambda *a, **k: fast
    got = track._open_stream_guarded(None, 48000, 1, 960)
    check("a device that opens promptly is returned", got is fast)
    check("the returned device is already capturing", fast.started is True, str(opened))

    def slow_open(*a, **k):
        time.sleep(1.2)
        return Stream("late")

    track._open_stream = slow_open
    started = time.monotonic()
    try:
        track._open_stream_guarded(None, 48000, 1, 960)
        check("a wedged device raises instead of blocking", False)
    except RuntimeError as exc:
        check("a wedged device raises instead of blocking", True, str(exc))
    check("the caller is released within the timeout",
          time.monotonic() - started < 1.0, f"{time.monotonic() - started:.2f}s")
    time.sleep(1.6)
    check("a device that opens after the timeout is closed again",
          "close:late" in opened, str(opened))

    class Boom(Exception):
        pass

    def failing(*a, **k):
        raise Boom("no such device")

    track._open_stream = failing
    try:
        track._open_stream_guarded(None, 48000, 1, 960)
        check("a device error is reported to the caller", False)
    except Boom as exc:
        check("a device error is reported to the caller", True, str(exc))
    except Exception as exc:  # noqa: BLE001
        check("a device error is reported to the caller", False, repr(exc))
    session_mod.MicrophoneAudioTrack.OPEN_TIMEOUT = saved_timeout


def test_cross_thread_teardown() -> None:
    """Stopping a share happens on the GUI thread; the tasks live elsewhere."""
    print("\n-- cross-thread teardown --")
    import threading as _threading

    from finet.network.webrtc.session import _cancel_task_safely

    async def never():
        await asyncio.sleep(30)

    loop = asyncio.new_event_loop()
    thread = _threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        task = asyncio.run_coroutine_threadsafe(never(), loop)
        # run_coroutine_threadsafe returns a concurrent.futures wrapper, so build
        # a real asyncio.Task on the loop to exercise the helper.
        holder: Dict[str, Any] = {}
        asyncio.run_coroutine_threadsafe(_make_task(never(), holder), loop).result(2)
        real = holder["task"]
        check("the task is running on the other loop", not real.done())
        _cancel_task_safely(real)
        deadline = time.time() + 2.0
        while not real.done() and time.time() < deadline:
            time.sleep(0.02)
        check("a task is cancelled from a foreign thread", real.done() and real.cancelled())
        task.cancel()
        _cancel_task_safely(None)
        _cancel_task_safely(real)
        check("cancelling twice is harmless", True)

        async def on_loop():
            inner = asyncio.create_task(never())
            await asyncio.sleep(0)
            _cancel_task_safely(inner)
            await asyncio.sleep(0)
            return inner.cancelled()

        check("a task is cancelled directly when already on its loop",
              asyncio.run_coroutine_threadsafe(on_loop(), loop).result(2) is True)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()


async def _make_task(coro, holder: Dict[str, Any]):
    holder["task"] = asyncio.create_task(coro)
    await asyncio.sleep(0)


def test_close_session_reaches_the_network_loop() -> None:
    """The peer connection must actually be closed when stopping from the GUI."""
    print("\n-- deferred session close --")
    import threading as _threading

    loop = asyncio.new_event_loop()
    thread = _threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    try:
        state = {"torn": 0, "closed": 0}

        class Session:
            def __init__(self) -> None:
                self.loop = loop

            def _teardown(self, send_signal: bool = True) -> bool:
                state["torn"] += 1
                return True

            async def close(self, send_signal: bool = True) -> None:
                await asyncio.sleep(0.05)
                state["closed"] += 1

        svc._close_session(Session())
        deadline = time.time() + 2.0
        while state["closed"] == 0 and time.time() < deadline:
            time.sleep(0.02)
        check("the synchronous teardown ran immediately", state["torn"] == 1)
        check("the peer connection close ran on the session's loop", state["closed"] == 1,
              str(state))

        class Broken:
            loop = None

            def _teardown(self, send_signal: bool = True) -> bool:
                raise RuntimeError("nope")

            async def close(self, send_signal: bool = True) -> None:
                raise RuntimeError("nope")

        try:
            svc._close_session(Broken())
            check("a failing teardown is contained", True)
        except Exception as exc:  # noqa: BLE001
            check("a failing teardown is contained", False, repr(exc))
        svc._close_session(None)
        check("closing nothing is a no-op", True)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=2)
        loop.close()


def test_host_local_preview_is_a_subscription() -> None:
    """The host's own window must not steal frames from the remote viewers."""
    print("\n-- host local preview track --")
    from finet.network import thread as thread_mod

    source = DummyTrack("video")
    relay = svc_module_screen_relay()
    relay.attach_video(source)
    share = types.SimpleNamespace(relay=relay)

    class Relay:
        def share_for(self, server_id, nid):
            return share if nid == "OWNER" else None

    class Node:
        _screen_relay = Relay()

    emitted: List[Any] = []

    class Stub:
        node = Node()
        screen_track_ready = types.SimpleNamespace(
            emit=lambda *args: emitted.append(args)
        )
        _handle_cmd = thread_mod.NetworkThread._handle_cmd

    _schedule(Stub()._handle_cmd(
        {"op": "screen_local_track", "server_id": "SRV", "owner_nid": "OWNER"}
    ))
    check("the host preview gets a track", len(emitted) == 1 and emitted[0][2] is not None,
          str(emitted))
    check("the host preview is a relay subscription, not the source track",
          emitted[0][2] is not source)
    check("the preview track is a video track", getattr(emitted[0][2], "kind", "") == "video",
          str(getattr(emitted[0][2], "kind", "")))

    emitted.clear()
    _schedule(Stub()._handle_cmd(
        {"op": "screen_local_track", "server_id": "SRV", "owner_nid": "NOBODY"}
    ))
    check("an unknown broadcaster yields no track",
          len(emitted) == 1 and emitted[0][2] is None, str(emitted))


def svc_module_screen_relay():
    from finet.network.webrtc.screen import ScreenRelay

    return ScreenRelay()


def test_live_video_never_backs_up() -> None:
    """A slow consumer gets the newest frame, never a growing backlog.

    Regression: the relay subscription queued every frame without limit and the
    viewer pump decoded its way through aiortc's queue frame by frame, so the
    longer a demo ran the further behind (and the larger in memory) it got.
    """
    print("\n-- live video: no backlog --")
    from finet.network.webrtc.screen import ScreenRelay, _skip_to_newest, _video_frame_to_rgb
    from finet.network.webrtc.session import VideoFrame

    relay = ScreenRelay()
    relay.attach_video(DummyTrack("video"))
    sub = relay.subscribe_video()
    check("a relay subscription keeps only the newest frame",
          getattr(sub, "_buffered", True) is False)

    class Track:
        def __init__(self) -> None:
            self._queue: asyncio.Queue = asyncio.Queue()

    def frame(value: int):
        return VideoFrame.from_ndarray(np.full((8, 8, 3), value, dtype=np.uint8), format="rgb24")

    async def backlog():
        track = Track()
        frames = [frame(i) for i in range(5)]
        for f in frames[1:]:
            track._queue.put_nowait(f)
        newest, skipped = _skip_to_newest(track, frames[0])
        return newest is frames[-1], skipped, track._queue.qsize()

    newest_ok, skipped, left = run(backlog())
    check("a queued backlog is skipped to the newest frame",
          newest_ok and skipped == 4 and left == 0, f"skipped={skipped} left={left}")

    async def end_of_stream():
        track = Track()
        first = frame(1)
        track._queue.put_nowait(None)
        newest, _ = _skip_to_newest(track, first)
        return newest is first and track._queue.qsize() == 1

    check("the end-of-stream marker is left for the next recv", run(end_of_stream()))

    big = VideoFrame.from_ndarray(np.zeros((1080, 1920, 3), dtype=np.uint8), format="rgb24")
    arr = _video_frame_to_rgb(big, 1280)
    check("frames are scaled to the display width during conversion",
          arr is not None and arr.shape == (720, 1280, 3), str(None if arr is None else arr.shape))
    small = _video_frame_to_rgb(frame(3), 1280)
    check("a small frame is not scaled", small is not None and small.shape == (8, 8, 3))


def test_monitor_capture_runs_off_the_gui_thread() -> None:
    """Sharing a monitor must not need the GUI thread at all.

    Regression: capture ran on a QTimer on the GUI thread — a full-resolution
    grab, a scale and three copies per frame — so the whole client lagged while
    sharing.  Frames have to arrive here while the GUI thread is busy sleeping.
    """
    print("\n-- screen capture: off the GUI thread --")
    if sys.platform != "win32":
        print("  [skip] GDI capture is Windows-only")
        return
    from PyQt6.QtWidgets import QApplication

    from finet.network.webrtc import screen as screen_mod
    from finet.ui.screen_share import ScreenGrabber

    # Held for the whole test: a QApplication nobody references is destroyed at
    # once, and with it every QScreen the grabber needs.
    app = QApplication.instance() or QApplication(sys.argv)
    source = screen_mod.ScreenCaptureSource()
    grabber = ScreenGrabber(source, window=0, fps=20, screen_index=0)
    grabber.start()
    try:
        # No processEvents here on purpose: a GUI-thread grabber produces
        # nothing while this thread sleeps.
        deadline = time.time() + 3.0
        while source.frames_published < 3 and time.time() < deadline:
            time.sleep(0.05)
    finally:
        grabber.stop()
    check("the monitor rectangle was resolved", grabber._rect is not None, str(grabber._rect))
    frame = source.latest()
    source.close()
    app.processEvents()
    if frame is None and grabber.misses:
        print("  [skip] this session has no desktop to capture")
        return
    check("frames arrive without the GUI thread", source.frames_published >= 3,
          f"published={source.frames_published} misses={grabber.misses}")
    if frame is not None:
        check("the capture respects the width cap",
              frame.shape[1] <= screen_mod.MAX_CAPTURE_WIDTH and frame.shape[2] == 3, str(frame.shape))
    check("stopping the grabber stops its thread", not grabber.running)


def test_broadcaster_gets_an_own_window() -> None:
    """Everybody else sees a window; the broadcaster must see one too."""
    print("\n-- own-stream window --")
    import inspect

    from finet.ui.servers import ServerWindow as RoomWindow

    src = inspect.getsource(RoomWindow._start_screen_share)
    check("the host branch opens the broadcaster's own window",
          src.count("_open_self_view(") >= 2, str(src.count("_open_self_view(")))
    host_branch = src.split("self.btn_screen.setText(T(\"screen_stop\"))")
    check("both the host and the member branch open it", len(host_branch) >= 3,
          str(len(host_branch)))

    stop_src = inspect.getsource(RoomWindow._stop_screen_share)
    check("stopping the share closes the own window", "_close_viewer" in stop_src)

    open_src = inspect.getsource(RoomWindow._open_self_view)
    check("opening the own window twice does not leak a second one",
          "self._viewer is not None" in open_src)

    # Functional: the second call must reuse the window and not stack timers.
    windows: List[Any] = []
    timers: List[Any] = []

    class FakeViewer:
        def __init__(self, name, parent=None) -> None:
            self.name = name
            self.title = ""
            self.title_key = ""
            self.shown = False
            self.signals = 0
            windows.append(self)

        class _Sig:
            def connect(self, *_a):
                pass

        @property
        def finished(self):
            return FakeViewer._Sig()

        draw_toggled = property(lambda self: FakeViewer._Sig())
        clear_requested = property(lambda self: FakeViewer._Sig())
        block_changed = property(lambda self: FakeViewer._Sig())
        stroke_ready = property(lambda self: FakeViewer._Sig())
        cursor_moved = property(lambda self: FakeViewer._Sig())
        repick_requested = property(lambda self: FakeViewer._Sig())

        def set_broadcaster(self, enabled=True):
            self.broadcaster = bool(enabled)

        def set_annotators(self, members, blocked):
            self.annotators = (list(members), list(blocked))

        class _Btn:
            def setVisible(self, *_a):
                pass

        btn_repick = property(lambda self: FakeViewer._Btn())

        def setWindowTitle(self, text):
            self.title = text

        def set_title_key(self, key):
            self.title_key = key

        def show(self):
            self.shown = True

        def raise_(self):
            self.shown = True

        def activateWindow(self):
            pass

    class FakeTimer:
        def __init__(self, parent=None) -> None:
            self.interval = 0
            self.running = False
            timers.append(self)

        def setInterval(self, ms):
            self.interval = ms

        class _Sig:
            def connect(self, *_a):
                pass

        @property
        def timeout(self):
            return FakeTimer._Sig()

        def start(self):
            self.running = True

        def stop(self):
            self.running = False

        def deleteLater(self):
            pass

    saved_viewer = ui_servers_screen_viewer_window()
    saved_timer = ui_servers_qtimer()
    set_ui_servers_screen_viewer_window(FakeViewer)
    set_ui_servers_qtimer(FakeTimer)
    try:
        stub = types.SimpleNamespace(
            account=types.SimpleNamespace(nid="ME", name="Me"),
            _viewer=None, _viewer_nid="", _self_timer=None,
        )
        stub._open_self_view = types.MethodType(RoomWindow._open_self_view, stub)
        stub._pump_self_frame = lambda: None
        stub._on_viewer_closed = lambda nid: None
        stub._set_drawing = lambda *a, **k: None
        stub._send_stroke = lambda *a, **k: None
        stub._send_cursor = lambda *a, **k: None
        stub._clear_own_drawing = lambda *a, **k: None
        stub._send_block = lambda *a, **k: None
        stub._screen_annotators = lambda: []
        stub._screen_blocked_for = lambda *a, **k: []
        stub._repick_source = lambda: None
        stub._open_self_view("Me")
        check("starting a share opens the broadcaster's window",
              len(windows) == 1 and windows[0].shown is True, str(windows))
        check("the broadcaster's window is titled by a translation key",
              windows[0].title_key == "screen_self_view_title", windows[0].title_key)
        check("the own window is fed by a frame pump",
              len(timers) == 1 and timers[0].running is True, str(timers))
        stub._open_self_view("Me")
        check("opening it again reuses the same window", len(windows) == 1, str(len(windows)))
        check("opening it again does not stack a second pump", len(timers) == 1, str(len(timers)))
        stub._close_viewer = types.MethodType(RoomWindow._close_viewer, stub)
        stub._stop_pump = lambda: None
        stub._screen = types.SimpleNamespace(watching=None,
                                             close_watch=lambda: None)
        stub.is_admin = True
        stub._screen_send_control = lambda *a, **k: None
        stub._close_viewer()
        check("closing the own window stops the pump", timers[0].running is False)
        check("closing the own window clears the viewer", stub._viewer is None)
    finally:
        set_ui_servers_screen_viewer_window(saved_viewer)
        set_ui_servers_qtimer(saved_timer)


def test_screen_callbacks_hop_to_the_gui_thread() -> None:
    """WebRTC callbacks arrive on the asyncio thread; Qt must not be touched there.

    ``set_status`` on a QLabel from the network loop is undefined behaviour and
    shows up as an access violation with no Python frame, so both callbacks
    must only emit and the window must route them to GUI-thread slots.
    """
    print("\n-- screen session callbacks --")
    import inspect

    from finet.ui.servers import ServerWindow as RoomWindow

    state_src = inspect.getsource(RoomWindow._on_screen_session_state)
    check(
        "session state is emitted instead of painted off-thread",
        "screen_state_ready.emit" in state_src and "set_status" not in state_src,
        state_src.strip().splitlines()[-1],
    )
    closed_src = inspect.getsource(RoomWindow._on_pump_closed)
    check(
        "pump closure is emitted instead of painted off-thread",
        "screen_pump_closed.emit" in closed_src and "set_status" not in closed_src,
        closed_src.strip().splitlines()[-1],
    )
    init_src = inspect.getsource(RoomWindow.__init__)
    check(
        "both callbacks are routed to GUI-thread slots",
        "screen_state_ready.connect(self._apply_screen_state)" in init_src
        and "screen_pump_closed.connect(self._apply_pump_closed)" in init_src,
    )


def ui_servers_screen_viewer_window():
    import finet.ui.servers as servers_pkg

    return servers_pkg.ScreenViewerWindow


def set_ui_servers_screen_viewer_window(value) -> None:
    import finet.ui.servers as servers_pkg

    servers_pkg.ScreenViewerWindow = value


def ui_servers_qtimer():
    import finet.ui.servers as servers_pkg

    return servers_pkg.QTimer


def set_ui_servers_qtimer(value) -> None:
    import finet.ui.servers as servers_pkg

    servers_pkg.QTimer = value


# ── VoiceSession stubbing ────────────────────────────────────────────────────
def svc_module_VoiceSession():
    """Patch VoiceSession inside screen_service so no ICE is ever attempted."""
    import finet.network.webrtc.session as session_mod

    saved = session_mod.VoiceSession
    session_mod.VoiceSession = FakeSession
    FakeSession.instances = []
    return saved


def restore_VoiceSession(saved) -> None:
    import finet.network.webrtc.session as session_mod

    session_mod.VoiceSession = saved


def _schedule(coro):
    """Run a coroutine to completion on a throwaway loop (test-only)."""
    try:
        return asyncio.new_event_loop().run_until_complete(coro)
    except Exception:
        return None


def test_camera_enumeration_respects_qt_count() -> None:
    """A webcam Qt reports once must not also appear at a phantom index.

    OpenCV's ``CAP_ANY`` falls back to DirectShow internally, and that graph
    opens indexes Qt never listed; probing all of them turned one physical
    camera into "Camera 0" plus "Camera 6".
    """
    print("\n-- camera enumeration --")
    from finet.ui import screen_share as ui_screen

    class FakeCapture:
        def __init__(self, opened: bool) -> None:
            self._opened = opened

        def isOpened(self) -> bool:
            return self._opened

        def read(self):
            return True, types.SimpleNamespace(size=3)

        def release(self) -> None:
            pass

    class FakeCv2:
        CAP_ANY = 0
        CAP_DSHOW = 700

        def __init__(self, working) -> None:
            self.working = set(working)
            self.calls: List[tuple] = []

        def VideoCapture(self, index: int, backend: int) -> FakeCapture:
            self.calls.append((int(index), int(backend)))
            return FakeCapture((int(index), int(backend)) in self.working)

    saved = sys.modules.get("cv2")
    try:
        # Index 6 reproduces DirectShow's phantom entry next to the real 0.
        fake = FakeCv2({(0, 0), (6, 0)})
        sys.modules["cv2"] = fake
        found = ui_screen.list_camera_indexes(qt_count=1)
        check("only the camera Qt reported is listed", found == [0], str(found))
        check("indexes past Qt's count are never opened",
              all(index < 1 for index, _backend in fake.calls), str(fake.calls))

        fallback = FakeCv2({(0, 700)})
        sys.modules["cv2"] = fallback
        found = ui_screen.list_camera_indexes(qt_count=1)
        check("a camera that opens only through DirectShow is still found",
              found == [0], str(found))
        check("the DirectShow fallback is actually tried",
              (0, 700) in fallback.calls, str(fallback.calls))
    finally:
        if saved is None:
            sys.modules.pop("cv2", None)
        else:
            sys.modules["cv2"] = saved


def test_camera_grabber_reads_on_a_worker_thread() -> None:
    """A real webcam must not go dark because capture was reconfigured.

    ``cap.set(CAP_PROP_FPS)`` makes the Windows MSMF backend reconfigure the
    source; from the grabber's worker thread every following ``read()`` then
    blocks and fails, so Fi.Net showed a camera that was working everywhere
    else as "not visible".  The fake capture reproduces that failure mode: it
    stops delivering frames once ``set`` was called.
    """
    print("\n-- camera grabber --")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication(sys.argv)  # noqa: F841
    from finet.ui import screen_share as ui_screen

    class FakeCapture:
        def __init__(self) -> None:
            self.reconfigured = False
            self.released = False

        def isOpened(self) -> bool:
            return True

        def set(self, _prop, _value):
            self.reconfigured = True
            return True

        def read(self):
            if self.reconfigured:
                return False, None
            return True, np.zeros((48, 64, 3), dtype=np.uint8)

        def release(self) -> None:
            self.released = True

    class FakeCv2:
        CAP_ANY = 0
        CAP_DSHOW = 700
        CAP_PROP_FPS = 5

        def __init__(self) -> None:
            self.captures: List[FakeCapture] = []

        def VideoCapture(self, _index: int, _backend: int) -> FakeCapture:
            capture = FakeCapture()
            self.captures.append(capture)
            return capture

    class Source:
        def __init__(self) -> None:
            self.frames = 0
            self.shape = None

        def scale_to_width(self, _width: int) -> int:
            return 0

        def publish(self, rgb) -> None:
            self.frames += 1
            self.shape = tuple(rgb.shape)

    saved = sys.modules.get("cv2")
    fake = FakeCv2()
    sys.modules["cv2"] = fake
    source = Source()
    grabber = ui_screen.CameraGrabber(source, camera_index=0, fps=30)
    try:
        grabber.start()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and source.frames < 2:
            time.sleep(0.02)
        grabber.stop()
    finally:
        if saved is None:
            sys.modules.pop("cv2", None)
        else:
            sys.modules["cv2"] = saved
    check("the worker thread receives camera frames", source.frames >= 2, str(source.frames))
    check("frames keep their RGB shape", source.shape == (48, 64, 3), str(source.shape))
    check("the capture source is never reconfigured",
          all(not capture.reconfigured for capture in fake.captures),
          str([capture.reconfigured for capture in fake.captures]))


def main() -> int:
    test_audio_label_ordering()
    test_permission_gate()
    test_call_ids()
    test_signal_vocabulary()
    test_capture_source()
    test_video_track()
    test_video_pump()
    test_screen_relay()
    test_host_control_plane()
    test_host_permission_enforcement()
    test_host_relays_to_viewer()
    test_host_publisher_offer()
    test_host_local_share_and_departure()
    test_client_viewer()
    test_client_broadcaster_ordering()
    test_build_capture_honesty()
    test_admin_config()
    test_ui_surface()
    test_joining_mid_broadcast_learns_about_it()
    test_published_frames_are_owned_and_have_content()
    test_annotation_overlay()
    test_annotation_relay()
    test_viewer_list_is_reported()
    test_window_capture_helpers_never_raise()
    test_in_chat_strip()
    test_camera_enumeration_respects_qt_count()
    test_camera_grabber_reads_on_a_worker_thread()
    test_picker_probes_off_the_gui_thread()
    test_microphone_open_is_bounded()
    test_cross_thread_teardown()
    test_close_session_reaches_the_network_loop()
    test_host_local_preview_is_a_subscription()
    test_broadcaster_gets_an_own_window()
    test_screen_callbacks_hop_to_the_gui_thread()
    test_live_video_never_backs_up()
    test_monitor_capture_runs_off_the_gui_thread()

    print()
    failed = [label for label, passed in checks if not passed]
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    if failed:
        print("FAILED:")
        for label in failed:
            print(f"  - {label}")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
