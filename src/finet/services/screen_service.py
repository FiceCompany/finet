"""Screen sharing for server rooms: control plane, publish, watch, and relay.

The media never touches the JSON relay — the video is a real WebRTC track and
the only thing that travels as room traffic is signalling.  What *does* travel
through the host server is the media itself, deliberately:

    broadcaster ──WebRTC──▶ host ──WebRTC──▶ viewer A
                                   └──────▶ viewer B

A mesh would mean every viewer had to reach the broadcaster directly, so a
broadcaster behind an ordinary router would be unwatchable.  Routing through
the host means a viewer only has to reach the one address it already connected
to.  The cost is honest and worth stating: the host pays one upload per viewer,
so ten viewers cost ten uploads of the same stream.

**Signalling reuse.**  Everything rides the existing ``voice`` server packet,
because that is the only envelope the host already validates, sanitises and
relays to specific members.  ``sub: "screen"`` is the control plane and
``sub: "signal"`` with a ``screen_*`` kind is the WebRTC plane.  Control
packets carry a ``call_id`` that starts with ``screen:`` so a client can tell a
screen session from a voice call at a glance.

**Who offers.**  Whoever publishes offers.  That single rule removes the
direction-negotiation problem entirely: the broadcaster offers to the host, the
host offers to each viewer, and a viewer only ever answers.  A viewer therefore
never has to add a track, which is what keeps "just watch" from turning into
"and also publish an empty microphone".
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Set

from finet.network.protocols import server as srv_proto

logger = logging.getLogger("finet.screen")

PROTOCOL_SERVER = "/finet/server/1.0.0"

# ── control plane ────────────────────────────────────────────────────────────
OP_START = "start"
OP_STOP = "stop"
OP_WATCH = "watch"
OP_UNWATCH = "unwatch"
OP_STATE = "state"
OP_DENIED = "denied"
#: Drawing on somebody's broadcast.  Coordinates are normalised to 0..1 so a
#: mark lands in the same place whatever the window size or capture resolution
#: — the one thing that makes annotation work between two different machines.
OP_ANNOTATE = "annotate"
#: The broadcaster forbids (or re-allows) drawing by named participants.
OP_BLOCK = "annotate_block"
#: Broadcaster reports adaptive stream quality degradation/recovery to viewers.
OP_QUALITY = "quality"

# ── WebRTC plane ─────────────────────────────────────────────────────────────
KIND_OFFER = "screen_offer"
KIND_ANSWER = "screen_answer"
KIND_ICE = "screen_ice"
KIND_HANGUP = "screen_hangup"
SCREEN_KINDS = frozenset({KIND_OFFER, KIND_ANSWER, KIND_ICE, KIND_HANGUP})

#: Screen sessions are plain :class:`VoiceSession` objects, and a VoiceSession
#: speaks the *voice call* vocabulary: it emits ``call_offer``, ``call_answer``,
#: ``call_ice`` and ``call_hangup`` because that is what the 1:1 call handler
#: has always consumed.  Screen traffic has to be namespaced — a screen offer
#: arriving in a room where somebody is in a voice call must not be picked up by
#: the call handler, and vice versa — so every signal is renamed on the way out.
#:
#: Getting this wrong is silent and total: the screen handlers filter on the
#: ``screen_`` names, so a signal carrying ``call_offer`` is dropped by both
#: ends, no answer is ever produced, and the viewer sits on "waiting for the
#: stream" forever with nothing in the logs to explain why.
_SESSION_TO_SCREEN = {
    "call_offer": KIND_OFFER,
    "call_answer": KIND_ANSWER,
    "call_ice": KIND_ICE,
    "call_hangup": KIND_HANGUP,
}


def _as_screen_signal(signal: Dict[str, Any]) -> Dict[str, Any]:
    """Rename one VoiceSession signal into the screen vocabulary."""
    kind = str(signal.get("kind") or "")
    return dict(signal, kind=_SESSION_TO_SCREEN.get(kind, kind))

#: Audio track labels, in the exact order they are added to the peer
#: connection.  The order is load-bearing: WebRTC gives a receiver no way to
#: tell *which* audio track is the microphone and which is system sound, so the
#: publisher declares the order and everybody else maps m-lines onto it by
#: index.  ``_ensure_media_senders`` adds the microphone first and extras
#: afterwards, and :func:`audio_label_list` reproduces that order.
LABEL_MIC = "microphone"
LABEL_SYSTEM = "system"

#: What a broadcast carries.  Both ride the same relay, but a camera is not a
#: screen: the room's "only admins may demonstrate" rule is about showing the
#: desktop, and it would make a voice-chat camera unturnable.
SHARE_SCREEN = "screen"
SHARE_CAMERA = "camera"
SHARE_KINDS = frozenset({SHARE_SCREEN, SHARE_CAMERA})

MODE_ALL = "all"
MODE_ADMINS = "admins"

#: Call ids are namespaced so a screen session can never be confused with a
#: voice call, even though both use the same packet envelope.
CALL_PREFIX = "screen:"


def call_id_for(server_id: str, owner_nid: str, peer_nid: str) -> str:
    return f"{CALL_PREFIX}{server_id}:{owner_nid}:{peer_nid}"


def is_screen_call(call_id: Any) -> bool:
    return isinstance(call_id, str) and call_id.startswith(CALL_PREFIX)


def audio_label_list(microphone: bool, system_audio: bool) -> List[str]:
    """Labels in the order the tracks will actually be added."""
    labels: List[str] = []
    if microphone:
        labels.append(LABEL_MIC)
    if system_audio:
        labels.append(LABEL_SYSTEM)
    return labels


def clean_color(value: Any) -> str:
    """A ``#rrggbb`` nickname colour, or "" when the value is not one.

    Marks are drawn in the drawer's nickname colour, and that colour arrives
    from another machine, so it is validated before it reaches a ``QColor``.
    """
    text = str(value or "").strip()
    if len(text) in (4, 7, 9) and text.startswith("#"):
        if all(ch in "0123456789abcdefABCDEF" for ch in text[1:]):
            return text.lower()
    return ""


# ── config helpers ───────────────────────────────────────────────────────────
def screen_enabled(config: Optional[Dict[str, Any]]) -> bool:
    """Master switch: is screen sharing allowed in this room at all?"""
    return bool((config or {}).get("screen_share_enabled", True))


def screen_mode(config: Optional[Dict[str, Any]]) -> str:
    """``"all"`` or ``"admins"`` — who is allowed to broadcast."""
    mode = str((config or {}).get("screen_share_mode", MODE_ALL) or MODE_ALL)
    return mode if mode in (MODE_ALL, MODE_ADMINS) else MODE_ALL


def can_broadcast(
    config: Optional[Dict[str, Any]],
    *,
    is_host: bool,
    snpid: str = "",
    kind: str = SHARE_SCREEN,
) -> bool:
    """Whether this member may start a broadcast under the room's rules.

    Mirrors the host's own check exactly.  The client-side copy exists only so
    the button can be disabled with a reason instead of letting the user press
    it and be refused; the host is what actually decides.

    The admins-only mode governs the *desktop*: a member whose room is set to
    "admins demonstrate only" may still turn on their own camera in a voice
    chat, because that is their face, not their files.
    """
    if not screen_enabled(config):
        return False
    if str(kind or SHARE_SCREEN) == SHARE_CAMERA:
        return True
    if is_host:
        return True
    if screen_mode(config) == MODE_ADMINS:
        return bool(snpid) and snpid in ((config or {}).get("moderators") or {})
    return True


def screen_state_payload(server_id: str, shares: List[Dict[str, Any]]) -> Dict[str, Any]:
    """A ``screen``/``state`` payload listing every live broadcast."""
    return {
        "server_id": server_id,
        "sub": "screen",
        "op": OP_STATE,
        "shares": shares,
        "ts": time.time(),
    }


def describe_share(share: Dict[str, Any]) -> Dict[str, Any]:
    """Trim a share record down to what a viewer actually needs."""
    return {
        "nid": share.get("nid", ""),
        "name": share.get("name", ""),
        "snpid": share.get("snpid", ""),
        "audio": list(share.get("audio") or []),
        "viewers": int(share.get("viewers", 0) or 0),
        "blocked": [str(n) for n in (share.get("blocked") or []) if str(n)],
        "viewer_list": [
            {"nid": str(v.get("nid") or ""), "name": str(v.get("name") or "peer")}
            for v in (share.get("viewer_list") or [])
            if isinstance(v, dict)
        ],
        "started": float(share.get("started", 0.0) or 0.0),
        "fps": int(share.get("fps", 0) or 0),
        "kind": str(share.get("kind") or SHARE_SCREEN),
    }


# ── host side ────────────────────────────────────────────────────────────────
class HostedShare:
    """One member's live share, as the host sees it.

    Holds the publisher's session and every viewer session, plus the
    :class:`~finet.network.webrtc.screen.ScreenRelay` that connects them.  The
    relay is what makes the host an SFU: one decode in, N encodes out.
    """

    def __init__(self, nid: str, name: str, snpid: str, audio_labels: List[str], fps: int = 0, kind: str = SHARE_SCREEN):
        from finet.network.webrtc.screen import ScreenRelay

        self.nid = str(nid)
        self.name = str(name or "peer")
        self.snpid = str(snpid or "")
        #: ``"screen"`` or ``"camera"`` — what the relay is carrying.
        self.kind = str(kind) if str(kind) in SHARE_KINDS else SHARE_SCREEN
        self.audio_labels = list(audio_labels or [])
        self.fps = int(fps or 0)
        self.relay = ScreenRelay()
        self.publisher = None  # the session the broadcaster offered to us
        self.viewers: Dict[str, Any] = {}
        #: nid -> {"name", "snpid"} for everyone currently watching.  A count
        #: alone tells a broadcaster nothing they can act on; knowing *who* is
        #: watching is the difference between "2 people" and "my boss".
        self.viewer_profiles: Dict[str, Dict[str, str]] = {}
        #: Viewers who asked before the first frame arrived.  Held rather than
        #: refused: "the picture is still starting" is a normal thing to hit
        #: and turning it into an error would make people click twice.
        self.pending: List[str] = []
        #: Fi.nIDs the broadcaster forbade to draw.  Cleared with the share.
        self.blocked: Set[str] = set()
        self.started = time.time()
        self._audio_seen = 0
        self.frames_relayed = 0

    def attach_audio(self, track) -> None:
        """File an incoming audio track under its declared label.

        WebRTC fires ``track`` in SDP order, which is the order the publisher
        added them, so counting is enough — and if a track is missing, the
        remaining ones still land on the right labels instead of shifting.
        """
        if self._audio_seen < len(self.audio_labels):
            self.relay.attach_audio(self.audio_labels[self._audio_seen], track)
        self._audio_seen += 1

    def attach_video(self, track) -> None:
        self.relay.attach_video(track)

    @property
    def ready(self) -> bool:
        return self.relay.ready

    def to_dict(self) -> Dict[str, Any]:
        return describe_share(
            {
                "nid": self.nid,
                "name": self.name,
                "snpid": self.snpid,
                "audio": self.audio_labels,
                "viewers": len(self.viewers),
                "blocked": sorted(self.blocked),
                "viewer_list": [
                    {"nid": nid, "name": info.get("name") or "peer"}
                    for nid, info in sorted(self.viewer_profiles.items())
                    if nid in self.viewers
                ],
                "started": self.started,
                "fps": self.fps,
                "kind": self.kind,
            }
        )

    def close(self) -> None:
        for session in list(self.viewers.values()):
            _close_session(session)
        self.viewers.clear()
        self.pending.clear()
        if self.publisher is not None:
            _close_session(self.publisher)
            self.publisher = None


def _close_session(session) -> None:
    """Best-effort teardown of a session from a non-async context.

    ``VoiceSession.close`` is a coroutine, and most of the places that stop a
    share are not: the stop button, the viewer window closing, a member
    dropping off.  Dropping the coroutine there would leave the capture track
    running, so the synchronous half is applied immediately and only the
    peer-connection close is deferred — onto the running loop when there is
    one, and nowhere at all when there is not, which is fine because the
    transport dies with the process anyway.
    """
    if session is None:
        return
    teardown = getattr(session, "_teardown", None)
    if callable(teardown):
        try:
            teardown(send_signal=False)
        except Exception as exc:
            logger.debug("Screen session teardown failed: %s", exc)
    close = getattr(session, "close", None)
    if not callable(close):
        return
    try:
        result = close(send_signal=False)
        if asyncio.iscoroutine(result):
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            loop = current if current is not None else getattr(session, "loop", None)
            if loop is not None and loop is not current:
                # Started from the GUI thread (the stop button, a closing
                # viewer).  Discarding the coroutine here left the peer
                # connection — ICE, DTLS, sockets — alive after "stop".
                asyncio.run_coroutine_threadsafe(_swallow(result), loop)
            elif loop is not None:
                loop.create_task(_swallow(result))
            else:
                result.close()
    except Exception as exc:
        logger.debug("Screen session close failed: %s", exc)


async def _swallow(coro) -> None:
    try:
        await coro
    except Exception as exc:
        logger.debug("Deferred screen session close failed: %s", exc)


class ScreenRelayHost:
    """Host-side relay for every room this node hosts.

    Owned by the node rather than by a window, because the host has to keep
    serving a share to somebody who joins the room five minutes in, and nobody
    is going to have a dialog open to make that happen.
    """

    def __init__(self, node) -> None:
        self.node = node
        self._rooms: Dict[str, Dict[str, HostedShare]] = {}
        self._lock = threading.Lock()

    # ── queries ─────────────────────────────────────────────────────────────
    def shares(self, server_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            room = self._rooms.get(server_id) or {}
            return [share.to_dict() for share in room.values()]

    def share_for(self, server_id: str, nid: str) -> Optional[HostedShare]:
        with self._lock:
            return (self._rooms.get(server_id) or {}).get(str(nid))

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                room_id: [share.to_dict() for share in room.values()]
                for room_id, room in self._rooms.items()
                if room
            }

    # ── control plane ───────────────────────────────────────────────────────
    async def handle_control(self, conn, server_id: str, payload: Dict[str, Any]) -> bool:
        """Apply a ``screen`` control packet from a member.

        Returns True when the packet was a screen control packet at all, so the
        caller knows whether it still has to relay it.
        """
        op = payload.get("op")
        profile = conn.profile or {}
        nid = str(profile.get("nid") or "")
        if not nid or payload.get("nid") != nid:
            return True  # a member may only ever speak for itself
        if op == OP_START:
            await self._on_start(conn, server_id, payload, profile, nid)
            return True
        if op == OP_STOP:
            await self._on_stop(server_id, nid, reason="stopped")
            return True
        if op == OP_WATCH:
            await self._on_watch(server_id, payload, profile, nid)
            return True
        if op == OP_UNWATCH:
            await self._on_unwatch(server_id, payload, nid)
            return True
        if op == OP_ANNOTATE:
            await self._on_annotate(server_id, payload, profile, nid)
            return True
        if op == OP_BLOCK:
            await self._on_block(server_id, payload, nid)
            return True
        if op == OP_QUALITY:
            share = self.share_for(server_id, nid)
            if share is not None:
                await self._relay_server(
                    server_id,
                    make_screen_control(
                        server_id,
                        OP_QUALITY,
                        nid=nid,
                        degraded=bool(payload.get("degraded")),
                    ),
                )
            return True
        return True

    async def _on_annotate(
        self, server_id: str, payload: Dict[str, Any], profile: Dict, nid: str
    ) -> None:
        """Relay a drawing stroke to everyone watching the same broadcast.

        The host is the only relay, so a stroke reaches the broadcaster and the
        other viewers without every participant needing a connection to every
        other.  The drawer's identity comes from the *connection*, never from
        the payload, so nobody can draw under somebody else's name.
        """
        target = str(payload.get("target") or "")
        share = self.share_for(server_id, target)
        if share is None:
            return
        srv = self.node.hosted_servers.get(server_id) or {}
        if not bool((srv.get("config") or {}).get("screen_annotate", True)):
            # The host decides.  A refused mark is dropped rather than relayed,
            # so a client that ignores its own UI cannot scrawl anyway.
            return
        # ``mark``, not ``sub``: ``sub`` is what routed this packet to the screen
        # control plane at all.
        mark = str(payload.get("mark") or "stroke")
        if mark not in ("stroke", "cursor", "clear"):
            return
        # Clearing what one already drew stays possible even after the
        # broadcaster forbade further drawing; everything else is refused.
        if nid in share.blocked and mark != "clear":
            return
        points = payload.get("points")
        if mark == "stroke":
            if not isinstance(points, list) or not points:
                return
            clean: List[List[float]] = []
            for point in points[:512]:
                try:
                    x, y = float(point[0]), float(point[1])
                except (TypeError, ValueError, IndexError):
                    continue
                # Clamp rather than reject: one bad point should not throw away
                # a whole stroke.
                clean.append([min(1.0, max(0.0, x)), min(1.0, max(0.0, y))])
            if not clean:
                return
            points = clean
        try:
            seq = int(payload.get("seq", 0) or 0)
        except (TypeError, ValueError):
            seq = 0
        try:
            sid = int(payload.get("sid", 0) or 0)
        except (TypeError, ValueError):
            sid = 0
        out = {
            "server_id": server_id,
            "op": OP_ANNOTATE,
            "target": target,
            "mark": mark,
            "nid": nid,
            "name": str(profile.get("name") or "peer"),
            "snpid": str(profile.get("snpid") or ""),
            # Marks are the drawer's nickname colour, and the connection is the
            # only trustworthy source for it — never the payload.
            "color": clean_color(profile.get("color")),
            "seq": seq,
            "sid": sid,
            "done": bool(payload.get("done")),
            "points": points if mark == "stroke" else [],
            "x": payload.get("x"),
            "y": payload.get("y"),
        }
        packet = srv_proto.make_server_packet("voice", {"sub": "screen", **out})
        # To the broadcaster...
        owner = self._peer_by_nid(server_id, target)
        if owner is not None:
            await owner.send(packet)
        else:
            local = getattr(self.node, "account", None)
            if local is not None and target == str(getattr(local, "nid", "")):
                # The broadcaster *is* the host: it has no peer connection to
                # itself, and without this echo it never saw what others drew
                # on its own stream.
                on_packet = getattr(self.node, "on_packet", None)
                if on_packet is not None:
                    try:
                        on_packet(self.node.peer_id, packet)
                    except Exception:
                        logger.debug("Screen annotation echo to host UI failed", exc_info=True)
        # ...and to every other viewer, so everybody sees the same marks.
        for viewer_nid in list(share.viewers):
            if viewer_nid in (nid, target):
                continue
            peer = self._peer_by_nid(server_id, viewer_nid)
            if peer is not None:
                await peer.send(packet)

    async def _on_block(self, server_id: str, payload: Dict[str, Any], nid: str) -> None:
        """Apply the broadcaster's drawing ban for this share.

        Only the person whose stream it is may change the list (or the host,
        who is the relay and room owner).  Verification is done here, on the
        host, so no client can unblock itself by editing a packet.
        """
        target = str(payload.get("target") or "")
        share = self.share_for(server_id, target)
        if share is None:
            return
        host_nid = str(getattr(getattr(self.node, "account", None), "nid", "") or "")
        if nid not in (share.nid, host_nid):
            return
        raw = payload.get("blocked")
        if not isinstance(raw, list):
            return
        blocked: Set[str] = set()
        for item in raw[:256]:
            value = str(item or "").strip()
            # The broadcaster cannot block itself, and only real ids are kept.
            if value and value not in (share.nid, host_nid):
                blocked.add(value)
        with self._lock:
            share.blocked = blocked
        await self._broadcast_state(server_id)

    async def set_blocked_local(self, server_id: str, blocked: List[str]) -> None:
        """The host is also the broadcaster: apply a ban without a packet."""
        share = self.share_for(server_id, str(getattr(getattr(self.node, "account", None), "nid", "")))
        if share is None:
            return
        share.blocked = {
            str(item) for item in blocked[:256] if str(item) and str(item) != share.nid
        }
        await self._broadcast_state(server_id)

    @staticmethod
    def _voice_only(srv: Dict[str, Any]) -> bool:
        """A Field demonstrates inside its voice channel — only there.

        Plain rooms are room-wide on purpose (there is nothing else), but in a
        Field the demonstration is part of the ГЧ: you walk in to watch, and
        walking in is what makes you visible to the broadcaster.
        """
        return bool(srv.get("field"))

    @staticmethod
    def _in_voice(srv: Dict[str, Any], nid: str) -> bool:
        return str(nid) in (srv.get("voice_members") or {})

    async def _on_start(self, conn, server_id: str, payload: Dict[str, Any], profile: Dict, nid: str) -> None:
        srv = self.node.hosted_servers.get(server_id) or {}
        cfg = srv.get("config") or {}
        if not screen_enabled(cfg):
            await self._deny(conn, server_id, nid, "disabled")
            return
        if self._voice_only(srv) and not self._in_voice(srv, nid):
            await self._deny(conn, server_id, nid, "not-in-voice")
            return
        # The authoritative permission check.  The client's own copy only
        # decides whether to enable a button; this is what actually stops a
        # member who ignores it.
        is_host = conn.peer_id == getattr(self.node, "peer_id", "")
        kind = str(payload.get("kind") or SHARE_SCREEN)
        if kind not in SHARE_KINDS:
            kind = SHARE_SCREEN
        if not can_broadcast(cfg, is_host=is_host, snpid=str(profile.get("snpid") or ""), kind=kind):
            await self._deny(conn, server_id, nid, "admins-only")
            logger.info("Refused screen share from %s: admins only", nid)
            return
        audio = payload.get("audio")
        labels = [str(a) for a in audio if str(a) in (LABEL_MIC, LABEL_SYSTEM)] if isinstance(audio, list) else []
        with self._lock:
            room = self._rooms.setdefault(server_id, {})
            existing = room.get(nid)
            if existing is not None:
                existing.close()
            share = HostedShare(nid, profile.get("name", "peer"), profile.get("snpid", ""), labels, payload.get("fps", 0), kind)
            room[nid] = share
        logger.info("Share started in %s by %s (kind=%s audio=%s)", server_id, nid, kind, labels)
        await self._broadcast_state(server_id)

    async def _on_stop(self, server_id: str, nid: str, reason: str = "") -> None:
        with self._lock:
            room = self._rooms.get(server_id) or {}
            share = room.pop(str(nid), None)
            if not room:
                self._rooms.pop(server_id, None)
        if share is not None:
            share.close()
            logger.info("Screen share ended in %s by %s (%s)", server_id, nid, reason or "stopped")
            await self._broadcast_state(server_id)

    async def _on_watch(self, server_id: str, payload: Dict[str, Any], profile: Dict, nid: str) -> None:
        target = str(payload.get("target") or "")
        srv = self.node.hosted_servers.get(server_id) or {}
        if self._voice_only(srv) and not self._in_voice(srv, nid):
            await self._notify_watch_denied(server_id, nid, target, "not-in-voice")
            return
        share = self.share_for(server_id, target)
        if share is None:
            await self._notify_watch_denied(server_id, nid, target, "gone")
            return
        share.viewer_profiles[nid] = {
            "name": str(profile.get("name") or "peer"),
            "snpid": str(profile.get("snpid") or ""),
        }
        stale = share.viewers.pop(nid, None)
        if stale is not None:
            # Asking again means the viewer's side of the old session is gone —
            # the window was closed and reopened, or the connection died.  The
            # old code kept the stale session and offered nothing, so a viewer
            # who reopened a share stared at a black window for good.
            _close_session(stale)
        if not share.ready:
            if nid not in share.pending:
                share.pending.append(nid)
            logger.debug("Viewer %s queued until %s has video", nid, target)
            return
        await self._start_viewer_session(server_id, share, nid, profile)

    async def _on_unwatch(self, server_id: str, payload: Dict[str, Any], nid: str) -> None:
        target = str(payload.get("target") or "")
        share = self.share_for(server_id, target)
        if share is None:
            return
        session = share.viewers.pop(str(nid), None)
        share.viewer_profiles.pop(str(nid), None)
        if nid in share.pending:
            share.pending.remove(nid)
        if session is not None:
            _close_session(session)
        await self._broadcast_state(server_id)

    async def _start_viewer_session(self, server_id: str, share: HostedShare, viewer_nid: str, profile: Dict) -> None:
        """Offer the relayed stream to one viewer.

        The host offers, so the viewer only ever answers and never has to add a
        track of its own.
        """
        from finet.network.webrtc import session as session_mod

        loop = getattr(self.node, "_loop", None)
        if loop is None:
            return
        call_id = call_id_for(server_id, share.nid, viewer_nid)
        labels = list(share.audio_labels)

        def factory(label: str):
            return lambda: share.relay.subscribe_audio(label)

        def signal_sender(signal: Dict[str, Any]) -> None:
            loop.call_soon_threadsafe(
                self._send_signal_to, server_id, viewer_nid, share.nid, call_id, signal
            )

        holder: Dict[str, Any] = {}

        def on_state(state: str) -> None:
            # A viewer whose connection failed must stop costing the host an
            # encode per frame, and must stop being counted as watching.
            if state in ("failed", "closed"):
                loop.call_soon_threadsafe(
                    self._viewer_session_ended, server_id, share, viewer_nid, holder.get("session")
                )

        try:
            session = session_mod.VoiceSession(
                call_id,
                signal_sender,
                is_initiator=True,
                # The host has nothing of its own to send: it publishes the
                # broadcaster's tracks and must not attach a microphone.
                publish_audio=False,
                video_track_factory=share.relay.subscribe_video,
                extra_audio_factories=[factory(label) for label in labels],
                on_state=on_state,
            )
        except Exception as exc:
            logger.warning("Could not create viewer session: %s", exc)
            await self._notify_watch_denied(server_id, viewer_nid, share.nid, "unavailable")
            return
        holder["session"] = session
        share.viewers[str(viewer_nid)] = session
        try:
            await session.create_offer()
        except Exception as exc:
            logger.warning("Viewer offer failed: %s", exc)
            share.viewers.pop(str(viewer_nid), None)
            _close_session(session)
            await self._notify_watch_denied(server_id, viewer_nid, share.nid, "unavailable")
            return
        logger.info("Relaying %s's screen to %s", share.nid, viewer_nid)
        await self._broadcast_state(server_id)

    def _viewer_session_ended(self, server_id: str, share: HostedShare, viewer_nid: str, session) -> None:
        """A viewer's WebRTC session died; forget it (runs on the event loop)."""
        if session is None or share.viewers.get(str(viewer_nid)) is not session:
            return  # already replaced or removed
        share.viewers.pop(str(viewer_nid), None)
        share.viewer_profiles.pop(str(viewer_nid), None)
        _close_session(session)
        logger.info("Viewer %s of %s dropped (connection lost)", viewer_nid, share.nid)
        loop = getattr(self.node, "_loop", None)
        if loop is not None:
            loop.create_task(self._broadcast_state(server_id))

    def _publisher_session_ended(self, server_id: str, share: HostedShare, session) -> None:
        """The broadcaster's WebRTC session died: the share is over."""
        if session is None or share.publisher is not session:
            return
        if self.share_for(server_id, share.nid) is not share:
            return
        loop = getattr(self.node, "_loop", None)
        if loop is not None:
            loop.create_task(self._on_stop(server_id, share.nid, reason="connection lost"))

    def _profile_by_nid(self, server_id: str, nid: str) -> Dict[str, Any]:
        """The roster profile of a member, found by Fi.nID.

        ``server_member_profiles`` is keyed by peer id, so a direct ``.get(nid)``
        always returned an empty dict — queued viewers were served with a blank
        profile and showed up in the audience as "peer".
        """
        for _peer_id, profile in (self.node.server_member_profiles.get(server_id, {}) or {}).items():
            if str((profile or {}).get("nid") or "") == str(nid):
                return dict(profile or {})
        return {}

    async def _flush_pending(self, server_id: str, share: HostedShare) -> None:
        """Serve everyone who asked while the stream was still starting."""
        pending, share.pending = list(share.pending), []
        for nid in pending:
            profile = self._profile_by_nid(server_id, nid)
            await self._start_viewer_session(server_id, share, nid, profile)

    # ── WebRTC plane ────────────────────────────────────────────────────────
    def attach_publisher_track(self, server_id: str, nid: str, kind: str, track) -> None:
        """Called from the publisher session's track handlers."""
        share = self.share_for(server_id, nid)
        if share is None:
            return
        if kind == "video":
            share.attach_video(track)
            logger.info("Relay for %s has video", nid)
        elif kind == "audio":
            share.attach_audio(track)
        if share.ready and share.pending:
            loop = getattr(self.node, "_loop", None)
            if loop is not None:
                loop.create_task(self._flush_pending(server_id, share))

    def register_publisher_session(self, server_id: str, nid: str, session) -> None:
        share = self.share_for(server_id, nid)
        if share is not None:
            share.publisher = session

    async def handle_signal(self, conn, server_id: str, payload: Dict[str, Any]) -> bool:
        """Route a ``screen_*`` signal.  True when it was a screen signal."""
        kind = payload.get("kind")
        if kind not in SCREEN_KINDS:
            return False
        nid = str((conn.profile or {}).get("nid") or "")
        call_id = str(payload.get("call_id") or "")
        if not is_screen_call(call_id):
            return False
        # A member may only signal the host, never another member.  The host
        # generates its own signals to viewers; a packet addressed elsewhere is
        # somebody trying to reach past it.
        to_nid = str(payload.get("to_nid") or "")
        host_nid = str(getattr(getattr(self.node, "account", None), "nid", "") or "")
        # call_id is "<prefix><server>:<owner>:<peer>" and the host is always
        # one of the two ends, so the owner can be read straight back out of it.
        owner = _call_owner(call_id)
        share = self.share_for(server_id, owner) if owner else None
        if share is None:
            return True
        if to_nid and to_nid not in {host_nid, share.nid} - {""}:
            return True
        if kind == KIND_OFFER:
            await self._accept_publisher_offer(server_id, share, conn, nid, call_id, payload)
            return True
        if kind == KIND_ANSWER:
            session = share.viewers.get(nid)
            if session is not None:
                await session.handle_answer(str(payload.get("sdp") or ""))
            return True
        if kind == KIND_ICE:
            # The broadcaster's candidates belong to the publisher session and
            # a viewer's to that viewer's session.  Falling back to the
            # publisher for an unknown viewer used to let any member inject
            # candidates into the broadcaster's connection.
            session = share.publisher if nid == share.nid else share.viewers.get(nid)
            if session is not None:
                await session.add_ice(payload.get("candidate"))
            return True
        if kind == KIND_HANGUP:
            if nid == share.nid:
                await self._on_stop(server_id, share.nid, reason="hangup")
            else:
                session = share.viewers.pop(nid, None)
                share.viewer_profiles.pop(nid, None)
                if session is not None:
                    _close_session(session)
                    await self._broadcast_state(server_id)
            return True
        return True

    async def _accept_publisher_offer(self, server_id: str, share: HostedShare, conn, nid: str, call_id: str, payload: Dict[str, Any]) -> None:
        """Answer the broadcaster's offer and start collecting its tracks."""
        from finet.network.webrtc import session as session_mod

        if nid != share.nid:
            return
        if share.publisher is not None:
            _close_session(share.publisher)
            share.publisher = None

        def on_video(track):
            self.attach_publisher_track(server_id, share.nid, "video", track)

        def on_audio(track):
            self.attach_publisher_track(server_id, share.nid, "audio", track)

        def signal_sender(signal: Dict[str, Any]) -> None:
            loop = getattr(self.node, "_loop", None)
            if loop is None:
                return
            loop.call_soon_threadsafe(
                self._send_signal_to, server_id, share.nid, nid, call_id, signal
            )

        holder: Dict[str, Any] = {}

        def on_state(state: str) -> None:
            if state in ("failed", "closed"):
                loop = getattr(self.node, "_loop", None)
                if loop is not None:
                    loop.call_soon_threadsafe(
                        self._publisher_session_ended, server_id, share, holder.get("session")
                    )

        session = session_mod.VoiceSession(
            call_id,
            signal_sender,
            is_initiator=False,
            receive_only=True,
            # Belt and braces.  ``receive_only`` is what actually stops the
            # senders being attached, but ``publish_audio`` defaults to True, so
            # a later change that relaxed receive_only would silently have the
            # host open a microphone into the room it is relaying for.
            publish_audio=False,
            play_remote_audio=False,
            on_video_track=on_video,
            on_audio_track=on_audio,
            on_state=on_state,
        )
        holder["session"] = session
        share.publisher = session
        try:
            await session.handle_offer(str(payload.get("sdp") or ""))
        except Exception as exc:
            logger.warning("Publisher offer rejected: %s", exc)
            share.publisher = None
            _close_session(session)

    # ── outbound ────────────────────────────────────────────────────────────
    def _send_signal_to(self, server_id: str, to_nid: str, from_nid: str, call_id: str, signal: Dict[str, Any]) -> None:
        """Queue one WebRTC signal for one member (runs on the event loop).

        Sent to that member only.  It used to go through ``relay_server`` —
        to the whole room — and every other member answered the offer meant
        for one viewer, tearing down its own session to do so: each new viewer
        killed the picture of everybody already watching.
        """
        loop = getattr(self.node, "_loop", None)
        if loop is None:
            return
        signal = _as_screen_signal(signal)
        payload = {
            "server_id": server_id,
            "sub": "signal",
            "nid": from_nid,
            "to_nid": to_nid,
            "call_id": call_id,
            "kind": signal.get("kind"),
            "sdp": signal.get("sdp", ""),
            "candidate": signal.get("candidate"),
        }
        packet = {"action": "voice", "protocol": PROTOCOL_SERVER, "payload": payload}
        peer = self._peer_by_nid(server_id, to_nid)
        if peer is None:
            logger.debug("No connection to %s for a screen signal", to_nid)
            return
        loop.create_task(self._send_quietly(peer, packet))

    @staticmethod
    async def _send_quietly(peer, packet: Dict[str, Any]) -> None:
        try:
            await peer.send(packet)
        except Exception as exc:  # noqa: BLE001 - a lost signal is retried by ICE
            logger.debug("Screen signal send failed: %s", exc)

    async def _broadcast_state(self, server_id: str) -> None:
        packet = {
            "action": "voice",
            "protocol": PROTOCOL_SERVER,
            "payload": screen_state_payload(server_id, self.shares(server_id)),
        }
        srv = self.node.hosted_servers.get(server_id) or {}
        if self._voice_only(srv):
            # The share roster is ГЧ business: only the people in the voice
            # channel learn who is demonstrating.  Everybody else's room stays
            # exactly as quiet as it looks.
            for nid in list((srv.get("voice_members") or {}).keys()):
                peer = self._peer_by_nid(server_id, str(nid))
                if peer is not None:
                    await self._send_quietly(peer, packet)
        else:
            try:
                await self.node.relay_server(server_id, packet)
            except Exception as exc:
                logger.debug("Screen state broadcast failed: %s", exc)
        # The host's own UI is not a member of its room, so the relay above
        # never reaches it.  Without this echo the host sees no tile for its
        # own broadcast, cannot open a self-view, and never learns who is
        # watching — which is exactly "I can't look at my own stream".
        on_packet = getattr(self.node, "on_packet", None)
        if on_packet:
            try:
                on_packet(self.node.peer_id, packet)
            except Exception:
                logger.debug("Screen state echo to host UI failed", exc_info=True)

    async def send_state_to(self, conn, server_id: str) -> None:
        """Tell one freshly joined member about the broadcasts already running.

        Room state is broadcast when it *changes*, so somebody who joins while a
        demo is live would otherwise never hear about it: no tile, no way to
        watch, and nothing on screen explaining why.  Called on join.
        """
        shares = self.shares(server_id)
        if not shares:
            return
        try:
            await conn.send(
                {
                    "action": "voice",
                    "protocol": PROTOCOL_SERVER,
                    "payload": screen_state_payload(server_id, shares),
                }
            )
        except Exception as exc:  # noqa: BLE001 - joining must not fail over this
            logger.debug("Could not send the screen state to a new member: %s", exc)

    async def _deny(self, conn, server_id: str, nid: str, reason: str) -> None:
        try:
            await conn.send(
                {
                    "action": "voice",
                    "protocol": PROTOCOL_SERVER,
                    "payload": {
                        "server_id": server_id,
                        "sub": "screen",
                        "op": OP_DENIED,
                        "nid": nid,
                        "target": nid,
                        "reason": reason,
                    },
                }
            )
        except Exception as exc:
            logger.debug("Screen deny failed: %s", exc)

    async def _notify_watch_denied(self, server_id: str, viewer_nid: str, target: str, reason: str) -> None:
        peer = self.node.peers.get(str(viewer_nid)) or self._peer_by_nid(server_id, viewer_nid)
        if peer is None:
            return
        try:
            await peer.send(
                {
                    "action": "voice",
                    "protocol": PROTOCOL_SERVER,
                    "payload": {
                        "server_id": server_id,
                        "sub": "screen",
                        "op": OP_DENIED,
                        "nid": target,
                        "target": target,
                        "reason": reason,
                    },
                }
            )
        except Exception as exc:
            logger.debug("Watch deny failed: %s", exc)

    def _peer_by_nid(self, server_id: str, nid: str):
        for peer_id, profile in (self.node.server_member_profiles.get(server_id, {}) or {}).items():
            if str((profile or {}).get("nid") or "") == str(nid):
                return self.node.peers.get(peer_id)
        return None

    async def start_local_share(
        self,
        server_id: str,
        nid: str,
        name: str,
        snpid: str,
        audio_labels: List[str],
        fps: int,
        video_track,
        audio_tracks: Optional[List[Any]] = None,
        kind: str = SHARE_SCREEN,
    ) -> Dict[str, Any]:
        """Register a share published by this very machine.

        The host is both broadcaster and relay, so there is no WebRTC hop to
        itself: the local tracks go straight into the relay, which is exactly
        where a remote broadcaster's tracks end up after the first hop.  It
        also means the host's own share cannot fail on NAT, which matters
        because the host is the one machine everybody else depends on.
        """
        srv = self.node.hosted_servers.get(server_id) or {}
        if self._voice_only(srv) and not self._in_voice(srv, str(nid)):
            return {"ok": False, "reason": "not-in-voice"}
        with self._lock:
            room = self._rooms.setdefault(server_id, {})
            existing = room.get(str(nid))
            if existing is not None:
                existing.close()
            share = HostedShare(nid, name, snpid, list(audio_labels or []), fps, kind)
            room[str(nid)] = share
        if video_track is not None:
            share.attach_video(video_track)
        for label, track in zip(share.audio_labels, list(audio_tracks or [])):
            share.relay.attach_audio(label, track)
        share._audio_seen = len(share.audio_labels)
        logger.info("Local share started in %s (kind=%s audio=%s)", server_id, share.kind, share.audio_labels)
        await self._broadcast_state(server_id)
        return share.to_dict()

    async def stop_local_share(self, server_id: str, nid: str) -> None:
        await self._on_stop(server_id, str(nid), reason="local-stop")

    # ── teardown ────────────────────────────────────────────────────────────
    async def drop_member(self, server_id: str, nid: str) -> None:
        """A member left the room: stop their share and their viewing."""
        with self._lock:
            room = self._rooms.get(server_id) or {}
            changed = False
            key = str(nid)
            if key in room:
                share = room.pop(key)
                share.close()
                changed = True
            for share in room.values():
                session = share.viewers.pop(key, None)
                share.viewer_profiles.pop(key, None)
                if session is not None:
                    _close_session(session)
                    changed = True
                if key in share.pending:
                    share.pending.remove(key)
                    changed = True
            if not room:
                self._rooms.pop(server_id, None)
        if changed:
            await self._broadcast_state(server_id)

    async def drop_room(self, server_id: str) -> None:
        with self._lock:
            room = self._rooms.pop(server_id, None) or {}
        for share in room.values():
            share.close()


def _call_owner(call_id: str) -> str:
    """Recover the broadcaster's nid from a screen call id.

    Layout is ``screen:<server_id>:<owner_nid>:<peer_nid>``.  ``server_id``
    contains no colon (it is generated alphanumerically) but a nid can, so the
    owner is taken as everything between the first and last colon rather than
    by splitting into fixed fields.
    """
    body = call_id[len(CALL_PREFIX):] if call_id.startswith(CALL_PREFIX) else call_id
    first = body.find(":")
    last = body.rfind(":")
    if first < 0 or last <= first:
        return ""
    return body[first + 1:last]


def new_share_id() -> str:
    return uuid.uuid4().hex[:12]


# ── client side ──────────────────────────────────────────────────────────────
class ScreenShareClient:
    """What a *member* needs to publish or watch a share.

    Owns at most two sessions: the one it publishes on, and the one it watches
    on.  Both are offered by the side that sends media, so this class only ever
    creates an offer when it is publishing.
    """

    def __init__(
        self,
        *,
        nid: str,
        name: str,
        snpid: str,
        run_async: Callable[[Any], Any],
        send_signal: Callable[[Dict[str, Any]], None],
        on_video_track: Optional[Callable[[Any], None]] = None,
        on_state: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.nid = nid
        self.name = name
        self.snpid = snpid
        self._run_async = run_async
        self._send_signal = send_signal
        self._on_video_track = on_video_track
        self._on_state = on_state
        #: The capture source and track for an active broadcast, so the
        #: grabber can be stopped and the screen released.
        self.source = None
        self.video_track = None
        self.mic_track = None
        self.system_track = None
        self.publish_session = None
        self.watch_session = None
        self.broadcasting = False
        self.watching: Optional[str] = None
        #: The broadcaster we asked to watch.  Offers for anybody else are not
        #: answered: a late offer for a stream we already switched away from
        #: would otherwise replace the picture in the window.
        self.wanted: Optional[str] = None
        self.audio_labels: List[str] = []

    # ── publishing ──────────────────────────────────────────────────────────
    def build_capture(
        self,
        *,
        system_audio: bool,
        microphone: bool,
        fps: int,
        audio_factory: Optional[Callable[[], Any]] = None,
        mic_device: Optional[int] = None,
        mic_loop: Optional[Any] = None,
        on_quality_changed: Optional[Callable[[bool], None]] = None,
    ) -> Dict[str, Any]:
        """Create the capture stack without opening any connection.

        Split out from :meth:`start_broadcast` because the host reuses it: the
        host relays its own tracks directly and needs no WebRTC hop to itself,
        but it must capture exactly the same way everybody else does.

        Every track is built *eagerly* here so the label list can be derived
        from what actually opened.  Declaring "microphone + system" and then
        publishing only system sound would shift every track one slot and put
        the sound under the microphone's label — a bug that only shows up on
        machines where one of the two devices is missing.
        """
        from finet.network.webrtc import screen as screen_mod
        from finet.network.webrtc.session import MicrophoneAudioTrack

        if not screen_mod.screen_capture_available():
            return {"ok": False, "reason": "no-capture-stack"}
        source = screen_mod.ScreenCaptureSource()
        try:
            video_track = screen_mod.ScreenVideoTrack(
                source, fps=fps, on_quality_changed=on_quality_changed
            )
        except Exception as exc:
            source.close()
            return {"ok": False, "reason": f"track:{exc}"}

        # Anything the user asked for that could not actually be opened.  The
        # caller reports it, so "I shared with a microphone and nobody heard
        # me" has an answer in the UI instead of only in a log file.
        notes: List[str] = []

        mic_track = None
        if microphone:
            try:
                # ``mic_device`` is the input saved on the account (or None for
                # the system default).  It is passed in by the caller because
                # this client has no reference to the account itself — reading
                # ``self.node.account`` here raised AttributeError, which the
                # except below turned into "microphone-unavailable" on every
                # single share: the "mic never works on streams" bug.
                # ``mic_loop`` matters just as much: capture is built on the
                # GUI thread, and a track whose queue is fed from a loop that
                # never runs transmits perfect silence.
                mic_track = MicrophoneAudioTrack(device=mic_device, loop=mic_loop)
            except Exception as exc:
                # Recorded, not just logged: publishing without a microphone
                # while the user ticked "microphone" is how "my mic doesn't work
                # on streams" happens with no explanation anywhere.
                logger.info("Microphone unavailable for the screen share: %s", exc)
                mic_track = None
                notes.append("microphone-unavailable")
        system_track = None
        if system_audio and audio_factory is not None:
            try:
                system_track = audio_factory()
            except Exception as exc:
                logger.info("System audio unavailable for the screen share: %s", exc)
                system_track = None
                notes.append("system-audio-unavailable")

        labels = audio_label_list(mic_track is not None, system_track is not None)
        self.source = source
        self.video_track = video_track
        self.mic_track = mic_track
        self.system_track = system_track
        self.audio_labels = labels
        return {
            "ok": True,
            "source": source,
            "video_track": video_track,
            "mic_track": mic_track,
            "system_track": system_track,
            "audio": labels,
            "notes": notes,
        }

    def start_broadcast(
        self,
        *,
        server_id: str,
        host_nid: str,
        fps: int,
        announce: Optional[Callable[[List[str]], None]] = None,
    ) -> Dict[str, Any]:
        """Offer the capture stack to the host.

        ``announce`` is called with the real audio label list immediately before
        the offer goes out.  The ordering is load-bearing: both messages travel
        on the same connection, and the host drops an offer that arrives for a
        broadcaster it has no share registered for yet.
        """
        from finet.network.webrtc import session as session_mod

        if self.video_track is None:
            return {"ok": False, "reason": "no-capture"}
        call_id = call_id_for(server_id, self.nid, host_nid)
        mic_track = self.mic_track
        system_track = self.system_track

        def signal_sender(signal: Dict[str, Any]) -> None:
            out = _as_screen_signal(signal)
            self._send_signal(
                {
                    "sub": "signal",
                    "nid": self.nid,
                    "to_nid": host_nid,
                    "call_id": call_id,
                    "kind": out.get("kind"),
                    "sdp": out.get("sdp", ""),
                    "candidate": out.get("candidate"),
                }
            )

        try:
            self.publish_session = session_mod.VoiceSession(
                call_id,
                signal_sender,
                is_initiator=True,
                # The tracks were already built, so hand them over explicitly
                # rather than letting the session open a second microphone.
                local_track_factory=(lambda: mic_track) if mic_track is not None else None,
                publish_audio=False,
                video_track_factory=lambda: self.video_track,
                extra_audio_factories=[(lambda: system_track)] if system_track is not None else [],
                on_state=self._emit_state,
            )
        except Exception as exc:
            self._teardown_broadcast()
            return {"ok": False, "reason": f"session:{exc}"}
        self.broadcasting = True
        if announce is not None:
            try:
                announce(list(self.audio_labels))
            except Exception as exc:
                logger.warning("Screen announce failed: %s", exc)
        self._run_async(self.publish_session.create_offer())
        return {"ok": True, "audio": list(self.audio_labels), "call_id": call_id}

    def stop_broadcast(self) -> None:
        self._teardown_broadcast()

    def _teardown_broadcast(self) -> None:
        self.broadcasting = False
        session, self.publish_session = self.publish_session, None
        if session is not None:
            _close_session(session)
        if self.video_track is not None:
            try:
                self.video_track.stop()
            except Exception:
                pass
            self.video_track = None
        # The tracks were built here rather than by the session, so the session
        # will not stop them for us.
        for track in (self.mic_track, self.system_track):
            if track is not None:
                try:
                    track.stop()
                except Exception:
                    pass
        self.mic_track = None
        self.system_track = None
        if self.source is not None:
            try:
                self.source.close()
            except Exception:
                pass
            self.source = None

    # ── watching ────────────────────────────────────────────────────────────
    def request_watch(self, owner_nid: str) -> None:
        """Record which broadcaster we are about to ask the host for."""
        self.wanted = str(owner_nid or "") or None

    def answer_offer(self, server_id: str, from_nid: str, call_id: str, sdp: str) -> None:
        """Answer the host's offer.  A viewer never offers anything itself."""
        from finet.network.webrtc import session as session_mod

        self._drop_watch_session()
        host_nid = from_nid

        def signal_sender(signal: Dict[str, Any]) -> None:
            out = _as_screen_signal(signal)
            self._send_signal(
                {
                    "sub": "signal",
                    "nid": self.nid,
                    "to_nid": "",
                    "call_id": call_id,
                    "kind": out.get("kind"),
                    "sdp": out.get("sdp", ""),
                    "candidate": out.get("candidate"),
                }
            )

        try:
            session = session_mod.VoiceSession(
                call_id,
                signal_sender,
                is_initiator=False,
                # A viewer publishes nothing: no microphone, no transceivers of
                # its own.  The host's offer already said what is coming.
                receive_only=True,
                publish_audio=False,
                on_video_track=self._on_video_track,
                on_state=self._emit_state,
            )
        except Exception as exc:
            logger.warning("Viewer session unavailable: %s", exc)
            self._emit_state(f"error:{exc}")
            return
        self.watch_session = session
        self.watching = str(from_nid)
        self._run_async(session.handle_offer(sdp))

    def close_watch(self) -> None:
        self.wanted = ""
        self._drop_watch_session()

    def _drop_watch_session(self) -> None:
        self.watching = None
        session, self.watch_session = self.watch_session, None
        if session is not None:
            _close_session(session)

    # ── signals in ──────────────────────────────────────────────────────────
    def handle_signal(self, payload: Dict[str, Any]) -> bool:
        """Apply a screen signal addressed to us.  True when it was handled.

        A screen signal for somebody else is consumed and ignored.  Answering
        it is what used to tear down our own viewing session whenever another
        member started watching.
        """
        kind = payload.get("kind")
        call_id = str(payload.get("call_id") or "")
        if not is_screen_call(call_id) or kind not in SCREEN_KINDS:
            return False
        to_nid = str(payload.get("to_nid") or "")
        if to_nid and to_nid != str(self.nid):
            return True
        if kind == KIND_OFFER:
            # Only the viewer side receives an offer: the broadcaster's offer
            # goes to the host, which is not us.
            owner = str(payload.get("nid") or "")
            if self.wanted is not None and owner != self.wanted:
                return True
            self.answer_offer(
                str(payload.get("server_id") or ""),
                owner,
                call_id,
                str(payload.get("sdp") or ""),
            )
            return True
        if kind == KIND_ANSWER:
            session = self.publish_session
            if session is not None and getattr(session, "call_id", call_id) == call_id:
                self._run_async(session.handle_answer(str(payload.get("sdp") or "")))
            return True
        if kind == KIND_ICE:
            for session in (self.publish_session, self.watch_session):
                if session is not None and getattr(session, "call_id", call_id) == call_id:
                    self._run_async(session.add_ice(payload.get("candidate")))
            return True
        if kind == KIND_HANGUP:
            if self.watching and str(payload.get("nid") or "") == self.watching:
                self._drop_watch_session()
                self._emit_state("ended")
            return True
        return False

    def _emit_state(self, state: str) -> None:
        if self._on_state:
            try:
                self._on_state(str(state))
            except Exception:
                pass

    def close(self) -> None:
        self._teardown_broadcast()
        self.close_watch()
