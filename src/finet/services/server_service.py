"""Fi.Servers service."""
from __future__ import annotations

import asyncio
import inspect
import ipaddress
import base64
import logging
import socket
import time
import uuid
from typing import Any, Awaitable, Callable, Dict, List, Optional

from finet.core.account import Account
from finet.core.config import (
    DEFAULT_TCP_PORT,
    PROTOCOL_SERVER,
    SERVER_CHUNK_BYTES,
    SERVER_CHUNK_MAX_BYTES,
    SERVER_INLINE_ATTACHMENT_BYTES,
    SERVER_MAX_FILE_GB,
    SERVER_MAX_VIDEO_MB,
    SERVER_MAX_VIDEO_SECONDS,
)
from finet.network.protocols import server as srv_proto

logger = logging.getLogger("finet.servers")

_HOST_AUTHORITATIVE = frozenset(
    {
        "join_ok", "join_denied", "admin", "members", "msg",
        "poll_create", "poll_vote",
        "board_op", "voice", "signal", "file_uploading", "field_sync_resp",
    }
)


def _from_host(srv: Dict[str, Any], peer_id: str) -> bool:
    """True when ``peer_id`` is allowed to speak for the room in ``srv``.

    Room state (roster, admin config, chat history) is authoritative only when
    it comes from the host.  Without this check any mesh peer could forge a
    ``join_ok``, an admin push or a chat line and have our client apply it.
    """
    if srv.get("is_host"):
        return True
    host_peer = str(srv.get("host_peer") or "")
    if not host_peer or not peer_id:
        return False
    return peer_id == host_peer


def _get_ipv4() -> str:
    """Get local IPv4 address."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ipv4 = s.getsockname()[0]
        s.close()
        return ipv4
    except Exception:
        return "127.0.0.1"


def _get_ipv6() -> str:
    """Get local IPv6 address."""
    try:
        hostname = socket.gethostname()
        ipv6_info = socket.getaddrinfo(hostname, None, socket.AF_INET6)
        for addr in ipv6_info:
            ip = addr[4][0]
            if not ip.startswith("fe80:") and not ip.startswith("::1"):
                return ip
        return ""
    except Exception:
        return ""


class DuplicateServerError(ValueError):
    """Raised when a new server would collide with one that already exists.

    ``reason`` is a stable key the UI translates; ``value`` is what collided.
    """

    def __init__(self, reason: str, value: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.value = value


class ServerService:
    def __init__(
        self,
        account: Account,
        network_submit,
        current_port: Optional[Callable[[], int]] = None,
        current_public_ip: Optional[Callable[[], str]] = None,
    ):
        self.account = account
        self.submit = network_submit
        self.current_port = current_port or (lambda: DEFAULT_TCP_PORT)
        self.current_public_ip = current_public_ip or (lambda: "")
        self.active: Dict[str, Dict[str, Any]] = {}
        self.current_id: Optional[str] = None
        self.notifier: Optional[Callable[[str, str], None]] = None
        self.foreground_room: str = ""

    @staticmethod
    def room_chat_id(server_id: str) -> str:
        """The per-chat database key of a room (badges and drafts)."""
        return f"server:{server_id}"

    @property
    def current_data(self) -> Dict[str, Any]:
        if self.current_id and self.current_id in self.active:
            return self.active[self.current_id]
        return {}

    def _clean_host(self, host: str) -> str:
        host = (host or "").strip()
        if host.startswith("[") and host.endswith("]"):
            return host[1:-1]
        return host

    def _dial_candidates(self, explicit_host: str, explicit_port: int, ipv6: str, ipv4: str, invite_port: int) -> List[tuple[str, int]]:
        out: List[tuple[str, int]] = []

        def add(host: str, port: int) -> None:
            host = self._clean_host(host)
            if not host:
                return
            try:
                ip = ipaddress.ip_address(host)
                if ip.version == 6 and ip.is_link_local:
                    return
            except ValueError:
                pass
            candidate = (host, int(port or DEFAULT_TCP_PORT))
            if candidate not in out:
                out.append(candidate)

        if explicit_host:
            add(explicit_host, explicit_port or invite_port or DEFAULT_TCP_PORT)
        add(ipv6, invite_port or explicit_port or DEFAULT_TCP_PORT)
        add(ipv4, invite_port or explicit_port or DEFAULT_TCP_PORT)
        return out

    def _unique_server_id(self) -> str:
        """A server id that is not already one of ours.

        Collisions are astronomically unlikely, but overwriting the room record
        of a server that is already running would strand its members, so the
        draw is simply repeated.
        """
        for _attempt in range(32):
            sid = srv_proto.generate_server_id()
            if sid and sid not in self.active:
                return sid
        raise DuplicateServerError("duplicate-id")

    def create_server(self, name: str) -> Dict[str, Any]:
        wanted = (name or "").strip()
        if not wanted:
            raise DuplicateServerError("empty-name")
        folded = wanted.casefold()
        for existing in self.active.values():
            if str(existing.get("name") or "").strip().casefold() == folded:
                raise DuplicateServerError("duplicate-name", wanted)
        sid = self._unique_server_id()
        room_key = srv_proto.generate_room_key()
        host_peer = self.account.peer_pub[:32] or self.account.nid[:32]
        lan_ipv4 = _get_ipv4()
        public_ip = (self.current_public_ip() or "").strip()
        ipv4 = public_ip if public_ip and not public_ip.startswith("127.") else lan_ipv4
        ipv6 = _get_ipv6()
        port = int(self.current_port() or DEFAULT_TCP_PORT)
        
        join_code = srv_proto.make_join_code(
            sid, host_peer, room_key, ipv6, ipv4, port, host_nid=self.account.nid
        )
        
        config = srv_proto.default_server_config()
        server = {
            "id": sid,
            "name": name,
            "host_peer": host_peer,
            "host_nid": self.account.nid,
            "room_key": room_key,
            "join_code": join_code,
            "ipv4": ipv4,
            "lan_ipv4": lan_ipv4,
            "public_ip": public_ip,
            "ipv6": ipv6,
            "port": port,
            "is_host": True,
            "config": config,
            "history": [],
            "members": {},
            "boards": {},
        }
        self.submit({"op": "host_server", "server": server})
        self.active[sid] = server
        self.current_id = sid
        self._persist_server(sid)
        return server

    def join_server(self, join_code: str, host: str = "", port: int = 0) -> Dict[str, Any]:
        if not join_code.startswith("FMS"):
            raise ValueError("Invalid FMS code format - must start with FMS")
            
        try:
            sid, host_peer, room_key, ipv6, ipv4, invite_port = srv_proto.parse_join_code(join_code)
        except Exception as e:
            try:
                sid, host_peer, room_key = srv_proto.parse_join_code_old(join_code)
                ipv6 = ""
                ipv4 = ""
                invite_port = 0
            except Exception as e2:
                raise ValueError(f"Invalid FMS code format: {e2}")

        if sid in self.active:
            raise DuplicateServerError("already-joined", sid)

        server = {
            "id": sid,
            "name": "",
            "host_peer": host_peer,
            "host_nid": srv_proto.parse_join_code_host_nid(join_code),
            "room_key": room_key,
            "join_code": join_code,
            "ipv4": ipv4,
            "ipv6": ipv6,
            "is_host": False,
            "config": srv_proto.default_server_config(),
            "history": [],
            "members": {},
            "boards": {},
        }
        self.active[sid] = server
        self.current_id = sid
        for dial_host, dial_port in self._dial_candidates(host, port, ipv6, ipv4, invite_port):
            self.submit({"op": "dial", "host": dial_host, "port": dial_port})

        self._send_join(sid)
        self._persist_server(sid)
        return server

    def _send_join(self, sid: str) -> None:
        """Dial the recorded host and submit the join packet for ``sid``."""
        srv = self.active.get(sid)
        if not srv or srv.get("is_host"):
            return
        pkt = srv_proto.make_server_packet(
            "join",
            {
                "server_id": sid,
                "room_key": srv.get("room_key"),
                "host_nid": srv.get("host_nid", ""),
                "profile": self.account.public_profile(include_media=True),
                "field": bool(srv.get("field")),
            },
        )
        self.submit({"op": "server_host", "server_id": sid, "peer_id": srv.get("host_peer", "")})
        self.submit({"op": "server_room_key", "server_id": sid, "room_key": srv.get("room_key")})
        self.submit({"op": "send_peer", "peer_id": srv.get("host_peer", ""), "packet": pkt})

    # ── Fields ───────────────────────────────────────────────────────────────
    def join_field(self, record: Dict[str, Any], room_key: str) -> Dict[str, Any]:
        """Join a Field: a public room with no fixed host.

        The record is the room's identity; ``room_key`` is either published by
        the creator (open field) or derived from the password (protected).
        """
        fid = str(record.get("field_id") or "")
        if not fid:
            raise ValueError("field id is missing")
        if fid in self.active:
            raise DuplicateServerError("already-joined", fid)
        creator = record.get("creator") or {}
        caretaker = record.get("caretaker") or {}
        server = {
            "id": fid,
            "name": str(record.get("name") or fid),
            "host_peer": str(caretaker.get("peer_id") or ""),
            "host_nid": str(caretaker.get("nid") or ""),
            "room_key": str(room_key or ""),
            "join_code": "",
            "ipv4": str(caretaker.get("host") or ""),
            "ipv6": "",
            "port": int(caretaker.get("port") or 0),
            "is_host": False,
            "config": srv_proto.default_server_config(field=True),
            "history": [],
            "members": {},
            "boards": {},
            "field": {
                "record": dict(record),
                "creator": {
                    "nid": str(creator.get("nid") or ""),
                    "name": str(creator.get("name") or ""),
                },
                "avatar": str(record.get("avatar") or ""),
                "protected": bool(record.get("protected")),
                "salt": str(record.get("salt") or ""),
                "network": list(record.get("network") or []),
            },
        }
        self.active[fid] = server
        self.current_id = fid
        if server["ipv4"] and server["host_peer"]:
            self.submit({"op": "dial", "host": server["ipv4"], "port": server["port"]})
        if server["host_peer"]:
            self._send_join(fid)
        self._persist_server(fid)
        return server

    def set_field_role(self, field_id: str, role: Dict[str, Any]) -> None:
        """Become or stop being the machine a Field runs on.

        The election lives on the network thread because only it can read the
        member heartbeats.  This method only carries out the verdict: the
        creator — or the caretaker looking after the room while they are away —
        registers it with the transcript it already has, and a member who was
        only temporarily hosting hands the room back.
        """
        srv = self.active.get(field_id)
        if not srv or not srv.get("field"):
            return
        is_caretaker = str(role.get("role") or "") in ("creator", "caretaker")
        caretaker_name = str(role.get("caretaker_name") or (self.account.name if is_caretaker else "") or "")
        field_meta = srv.setdefault("field", {})
        if caretaker_name and caretaker_name != str(field_meta.get("caretaker_name") or ""):
            field_meta["caretaker_name"] = caretaker_name
            self._persist_server(field_id)
        if is_caretaker and not srv.get("is_host"):
            srv["is_host"] = True
            host_pid = self.account.peer_pub[:32] or self.account.nid[:32]
            srv["host_peer"] = host_pid
            srv["host_nid"] = self.account.nid
            srv.setdefault("members", {})[host_pid] = {
                "nid": self.account.nid,
                "name": self.account.name,
                "snpid": self.account.snpid,
                "avatar": str(getattr(self.account, "avatar", "") or ""),
            }
            self.submit({"op": "server_room_key", "server_id": field_id, "room_key": srv.get("room_key")})
            self.submit({"op": "host_server", "server": srv})
            self._persist_server(field_id)
            return
        if not is_caretaker:
            peer = str(role.get("caretaker_peer") or "")
            host = str(role.get("host") or "")
            port = int(role.get("port") or 0)
            was_host = bool(srv.get("is_host"))
            if was_host:
                self.submit({"op": "unhost_server", "server_id": field_id})
                srv["is_host"] = False
            srv["host_nid"] = str(role.get("caretaker_nid") or srv.get("host_nid") or "")
            old_peer = str(srv.get("host_peer") or "")
            if peer and (
                peer != old_peer
                or was_host
                or host != str(srv.get("ipv4") or "")
                or not srv.get("joined")
            ):
                srv["host_peer"] = peer
                srv["ipv4"] = host or srv.get("ipv4", "")
                srv["port"] = port or srv.get("port", 0)
                if host and port:
                    self.submit({"op": "dial", "host": host, "port": port})
                self._send_join(field_id)
                self.request_field_sync(field_id)
                self._persist_server(field_id)


    def rejoin(self, sid: str) -> bool:
        """Re-dial the host and re-send the join for a room we are already in.

        A dropped TCP connection used to strand a member in a silent room
        forever: the window stayed open, but nothing arrived any more and the
        only way out was closing it and entering the FMS code again.  This
        re-runs only the transport half of :meth:`join_server` — the room
        record, its history and its member list are left exactly as they are,
        and the host answers a repeat join idempotently.
        """
        srv = self.active.get(sid)
        if not srv or srv.get("is_host"):
            return False
        ipv6 = str(srv.get("ipv6") or "")
        ipv4 = str(srv.get("ipv4") or "")
        port = int(srv.get("port") or 0)
        try:
            _sid, host_peer, _key, p_ipv6, p_ipv4, p_port = srv_proto.parse_join_code(
                str(srv.get("join_code") or "")
            )
            ipv6, ipv4 = ipv6 or str(p_ipv6 or ""), ipv4 or str(p_ipv4 or "")
            port = int(p_port or port)
        except Exception:
            host_peer = str(srv.get("host_peer") or "")
        else:
            host_peer = str(host_peer or srv.get("host_peer") or "")
        dialled = False
        for dial_host, dial_port in self._dial_candidates("", 0, ipv6, ipv4, port):
            self.submit({"op": "dial", "host": dial_host, "port": dial_port})
            dialled = True
        pkt = srv_proto.make_server_packet(
            "join",
            {
                "server_id": sid,
                "room_key": srv.get("room_key"),
                "host_nid": srv.get("host_nid", ""),
                "field": bool(srv.get("field")),
                "profile": self.account.public_profile(include_media=True),
            },
        )
        if host_peer:
            self.submit({"op": "server_room_key", "server_id": sid, "room_key": srv.get("room_key")})
            self.submit({"op": "send_peer", "peer_id": host_peer, "packet": pkt})
        return dialled or bool(host_peer)

    # ── persistence ─────────────────────────────────────────────────────────
    def _persist_server(self, sid: str) -> None:
        """Save the room record so it is still here after a restart.

        The room key never reaches disk in the clear — the database seals it
        with a key derived from the account identity.
        """
        srv = self.active.get(sid)
        if not srv:
            return
        row: Dict[str, Any] = {
            "id": sid,
            "name": srv.get("name", ""),
            "host_peer": srv.get("host_peer", ""),
            "room_key": srv.get("room_key", ""),
            "join_code": srv.get("join_code", ""),
            "is_host": bool(srv.get("is_host")),
            "config": srv.get("config") or {},
            "last_ts": time.time(),
        }
        field = srv.get("field")
        if isinstance(field, dict) and field:
            row["field"] = {
                **field,
                "host": srv.get("ipv4", ""),
                "port": srv.get("port", 0),
            }
        self.submit({"op": "save_server", "server": row})

    @staticmethod
    def _persisted_meta(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Everything a re-render needs, without the whole file in the row."""
        meta = {
            "sender": str(payload.get("sender") or ""),
            "nid": str(payload.get("sender_nid") or ""),
            "chan": str(payload.get("chan") or ""),
            "snpid": str(payload.get("sender_snpid") or ""),
            "color": payload.get("color", ""),
            "n_font": payload.get("n_font", ""),
            "m_font": payload.get("m_font", ""),
            "status": payload.get("status", ""),
            "description": payload.get("description", ""),
            "gender": payload.get("gender", ""),
            "mood_color": payload.get("mood_color", ""),
            "mood_label": payload.get("mood_label", ""),
        }
        notice = payload.get("notice")
        if isinstance(notice, dict) and notice:
            meta["notice"] = dict(notice)
        poll = payload.get("poll")
        if isinstance(poll, dict) and poll:
            meta["poll"] = dict(poll)
            meta["poll_id"] = str(poll.get("poll_id") or payload.get("poll_id") or payload.get("id") or "")
        reply = payload.get("reply_to")
        if isinstance(reply, dict) and reply.get("id"):
            meta["reply_to"] = {
                "id": str(reply.get("id") or "")[:64],
                "name": str(reply.get("name") or "")[:48],
                "text": str(reply.get("text") or "")[:300],
            }
        att = payload.get("attachment")
        if isinstance(att, dict):
            keep = {
                key: att.get(key)
                for key in (
                    "id", "name", "size", "is_photo", "is_video", "is_gif",
                    "duration", "width", "height", "local_path",
                )
                if att.get(key) not in (None, "")
            }
            data = att.get("data_b64")
            if data and len(data) <= 1_500_000:
                keep["data_b64"] = data
            elif not keep.get("local_path"):
                keep["unavailable"] = True
            meta["attachment"] = keep
        return meta

    def _persist_message(self, sid: str, payload: Dict[str, Any]) -> None:
        msg_id = str(payload.get("id") or "")
        if not msg_id:
            return
        self.submit(
            {
                "op": "save_server_msg",
                "msg_id": msg_id,
                "server_id": sid,
                "sender": str(payload.get("sender") or ""),
                "body": str(payload.get("body") or ""),
                "kind": str(payload.get("kind") or "text"),
                "meta": self._persisted_meta(payload),
                "ts": payload.get("ts"),
            }
        )

    def _room_notice_packet(self, sid: str, notice: Dict[str, Any]) -> Dict[str, Any]:
        """A system line in the place this room keeps system lines.

        A Field's ``#Actions`` is the audit log, so its notices go there while
        the channel is on.  If the creator has just switched the log off, the
        notice still has to be visible, so it falls back to the general chat.
        """
        srv = self.active.get(sid) or {}
        cfg = srv.get("config") or {}
        if srv.get("field") and cfg.get("actions_enabled", True):
            return srv_proto.actions_packet(notice, sid)
        pkt = srv_proto.system_message(notice=notice)
        pkt["payload"]["server_id"] = sid
        return pkt

    def restore_server(
        self, row: Dict[str, Any], history: Optional[List[Dict[str, Any]]] = None
    ) -> Optional[Dict[str, Any]]:
        """Rebuild an active room from a database row.

        Hosts are re-registered with the node (which refreshes their join code
        for this run's addresses); members are quietly re-dialled.  Nothing
        here opens a window — rooms are restored into the list only.
        """
        sid = str(row.get("id") or "")
        if not sid or sid in self.active:
            return None
        room_key = str(row.get("room_key") or "")
        join_code = str(row.get("join_code") or "")
        host_peer = str(row.get("host_peer") or "")
        field = row.get("field") if isinstance(row.get("field"), dict) else {}
        ipv6 = ipv4 = ""
        host_nid = str(row.get("host_nid") or "")
        if field:
            ipv4 = str(field.get("host") or "")
            port = int(field.get("port") or 0)
        else:
            port = 0
            try:
                _sid, code_host, code_key, ipv6, ipv4, _port = srv_proto.parse_join_code(
                    join_code
                )
                host_peer = host_peer or str(code_host or "")
                room_key = room_key or str(code_key or "")
                host_nid = host_nid or srv_proto.parse_join_code_host_nid(join_code)
            except Exception:
                pass
        restored_polls: Dict[str, Dict[str, Any]] = {}
        for entry in list(history or []):
            if isinstance(entry, dict) and entry.get("kind") == "poll" and isinstance(entry.get("poll"), dict):
                p = dict(entry["poll"])
                pid = str(p.get("poll_id") or entry.get("poll_id") or entry.get("id") or "")
                if pid:
                    restored_polls[pid] = p
        server = {
            "id": sid,
            "name": row.get("name") or "",
            "host_peer": host_peer,
            "host_nid": host_nid,
            "room_key": room_key,
            "join_code": join_code,
            "ipv4": ipv4,
            "ipv6": ipv6,
            "port": port,
            "is_host": bool(row.get("is_host")),
            "config": row.get("config") or srv_proto.default_server_config(),
            "history": list(history or []),
            "members": {},
            "boards": {},
            "polls": restored_polls,
        }
        if field:
            server["is_host"] = False
            server["field"] = {k: v for k, v in field.items() if k not in ("host", "port")}
            server["config"] = srv_proto.ensure_field_channels(server["config"])
        self.active[sid] = server
        if room_key:
            self.submit({"op": "server_room_key", "server_id": sid, "room_key": room_key})
        if field:
            record = field.get("record") or {}
            if record:
                self.submit({"op": "field_join", "record": record, "room_key": room_key})
            self.submit({"op": "unhost_server", "server_id": sid})
            if host_peer and ipv4 and port:
                self.submit({"op": "dial", "host": ipv4, "port": port})
            if host_peer:
                self._send_join(sid)
        elif server["is_host"]:
            self.submit({"op": "host_server", "server": server})
        elif host_peer:
            self.submit({"op": "server_host", "server_id": sid, "peer_id": host_peer})
            if room_key:
                self.rejoin(sid)
        return server

    def _append_history_once(self, server_id: str, payload: Dict[str, Any]) -> None:
        hist = self.active[server_id].setdefault("history", [])
        msg_id = payload.get("id")
        if msg_id and any(m.get("id") == msg_id for m in hist[-200:]):
            return
        srv_proto.append_history(self.active[server_id], payload)
        self._persist_message(server_id, payload)

    def request_field_sync(self, server_id: str) -> None:
        """Ask the Field host for any messages missed during caretaker transition."""
        srv = self.active.get(server_id)
        if not srv or not srv.get("field") or srv.get("is_host"):
            return
        hist = srv.get("history") or []
        known_ids = [str(m.get("id") or "") for m in hist[-100:] if isinstance(m, dict) and m.get("id")]
        latest_ts = max((float(m.get("ts") or 0.0) for m in hist if isinstance(m, dict)), default=0.0)
        since_ts = max(0.0, latest_ts - 60.0) if latest_ts else 0.0
        pkt = srv_proto.make_server_packet(
            "field_sync_req",
            {"server_id": server_id, "since_ts": since_ts, "known_ids": known_ids},
        )
        host_peer = str(srv.get("host_peer") or "")
        if host_peer:
            self.submit({"op": "send_peer", "peer_id": host_peer, "packet": pkt})

    def _note_incoming(self, server_id: str, payload: Dict[str, Any]) -> None:
        """Badge and ping a room the user is not looking at.

        The host echoes our own lines back to us, so the sender check is what
        keeps a room from counting every message we make as unread.  A room
        window that is raised and focused is being read instead.
        """
        if str(payload.get("sender_nid") or "") == str(self.account.nid):
            return
        body = str(payload.get("body") or "")
        low_body = body.casefold()
        my_name = str(getattr(self.account, "name", "") or "").strip().casefold()
        my_snpid = str(getattr(self.account, "snpid", "") or "").strip().casefold()
        mentioned = bool(
            (my_name and f"@{my_name}" in low_body)
            or (my_snpid and f"#{my_snpid}" in low_body)
        )
        if server_id == self.foreground_room and not mentioned:
            return
        if server_id != self.foreground_room:
            self.submit({"op": "bump_unread", "chat_id": self.room_chat_id(server_id)})
        if self.notifier is None:
            return
        if not body:
            att = payload.get("attachment")
            if isinstance(att, dict):
                body = str(att.get("name") or "")
        srv = self.active.get(server_id) or {}
        who = str(payload.get("sender") or "peer")
        room = str(srv.get("name") or server_id)
        source = "mention" if mentioned else ("fields" if srv.get("field") else "servers")
        try:
            try:
                sig = inspect.signature(self.notifier)
                params = list(sig.parameters.values())
                takes_source = len(params) >= 3 or any(
                    p.kind == inspect.Parameter.VAR_POSITIONAL for p in params
                )
            except (TypeError, ValueError):
                takes_source = False
            if takes_source:
                self.notifier(f"{who} · {room}", body, source)  # type: ignore[misc]
            else:
                self.notifier(f"{who} · {room}", body)
        except Exception:
            logger.debug("room notification failed", exc_info=True)

    def _room_admin(self, srv: Dict[str, Any]) -> bool:
        """Host, Field creator or a moderator named in the room config."""
        cfg = srv.get("config") or {}
        if srv.get("is_host"):
            return True
        creator = str(((srv.get("field") or {}).get("creator") or {}).get("nid") or "")
        if creator and creator == str(self.account.nid):
            return True
        snpid = str(getattr(self.account, "snpid", "") or "")
        return bool(snpid) and snpid in (cfg.get("moderators") or {})

    def check_slow_mode(self, server_id: Optional[str] = None) -> tuple[bool, int]:
        """Client-side check against room ``antiflood_limit`` (msgs per 10s)."""
        sid = str(server_id or self.current_id or "") or None
        srv = self.active.get(sid) if sid else None
        if not srv:
            return True, 0
        if self._room_admin(srv):
            return True, 0
        limit = int((srv.get("config") or {}).get("antiflood_limit", 0) or 0)
        if limit <= 0:
            return True, 0
        now = time.monotonic()
        stamps = [t for t in (srv.get("_send_stamps") or []) if now - t < 10.0]
        srv["_send_stamps"] = stamps
        if len(stamps) >= limit:
            wait_sec = max(1, int(10.0 - (now - stamps[0])) + 1)
            return False, wait_sec
        return True, 0

    def send_chat(
        self,
        text: str,
        attachment: Optional[Dict] = None,
        raw_bytes: Optional[bytes] = None,
        file_path: Optional[str] = None,
        channel: str = "",
        server_id: Optional[str] = None,
        reply_to: Optional[Dict] = None,
    ) -> Optional[Dict]:
        sid = str(server_id or self.current_id or "") or None
        if not sid or sid not in self.active:
            return None
        srv = self.active[sid]
        cfg = srv.get("config") or {}
        if str(channel or "") == srv_proto.ACTIONS_CHANNEL:
            return None
        ok_rate, _wait = self.check_slow_mode(sid)
        if not ok_rate:
            return None
        max_len = int(cfg.get("max_msg_len", 500) or 500)
        if text and len(text) > max_len:
            return None
        if cfg.get("chat_mode") == "staff_only":
            if not self._room_admin(srv):
                return None

        declared = int((attachment or {}).get("size", 0) or 0)
        if (
            raw_bytes is None
            and attachment
            and attachment.get("data_b64")
            and declared > SERVER_INLINE_ATTACHMENT_BYTES
        ):
            try:
                raw_bytes = base64.b64decode(attachment["data_b64"])
            except Exception:
                raw_bytes = None
        size = len(raw_bytes) if raw_bytes is not None else declared

        if attachment or raw_bytes is not None:
            if attachment and attachment.get("is_video"):
                if not cfg.get("videos_enabled", True):
                    return None
                cap = int(cfg.get("max_video_bytes", 0) or 0)
            else:
                cap = int(cfg.get("max_file_bytes", 0) or 0)
            effective_max = SERVER_CHUNK_MAX_BYTES if cap <= 0 else cap
            if max(size, declared) > effective_max:
                return None
            if attachment and attachment.get("is_video"):
                seconds = int(cfg.get("max_video_seconds", 0) or 0)
                try:
                    duration = float(attachment.get("duration", 0) or 0)
                except (TypeError, ValueError):
                    duration = 0.0
                if seconds > 0 and duration > seconds:
                    return None
            elif attachment and attachment.get("is_gif"):
                if not cfg.get("gifs_enabled", True):
                    return None
            elif attachment and attachment.get("is_photo"):
                if not cfg.get("photos_enabled", True):
                    return None
            elif attachment and not attachment.get("is_video") and not attachment.get("is_gif"):
                if not cfg.get("files_enabled", True):
                    return None

        payload = {
            "server_id": sid,
            "kind": "text",
            "body": text,
            "sender": self.account.name,
            "sender_nid": self.account.nid,
            "sender_snpid": self.account.snpid,
            "color": self.account.color,
            "n_font": self.account.n_font,
            "m_font": self.account.m_font,
            "status": self.account.status,
            "description": self.account.description,
            "gender": self.account.gender,
            "mood_color": self.account.mood_color,
            "mood_label": self.account.mood_label,
            "id": str(uuid.uuid4()),
            "ts": time.time(),
        }
        if srv.get("field"):
            channel = channel or srv_proto.default_text_channel(cfg)
            payload["chan"] = channel
        if isinstance(reply_to, dict) and reply_to.get("id"):
            payload["reply_to"] = {
                "id": str(reply_to.get("id") or "")[:64],
                "name": str(reply_to.get("name") or "")[:48],
                "text": str(reply_to.get("text") or "")[:300],
            }
        srv.setdefault("_send_stamps", []).append(time.monotonic())
        if attachment or raw_bytes is not None:
            att = dict(attachment or {})
            inline_b64 = str(att.get("data_b64") or "")
            att.pop("data_b64", None)
            att.pop("_file_path", None)
            # Transport-only keys.
            att.pop("raw_bytes", None)
            att.pop("file_path", None)
            att["size"] = size
            if (raw_bytes is not None or file_path) and size > SERVER_INLINE_ATTACHMENT_BYTES:
                att_local = dict(att)
                if file_path:
                    # Render the sender's own copy from disk: base64-encoding a multi-gigabyte file just to preview it is what tu...
                    att_local["local_path"] = str(file_path)
                    att["_file_path"] = str(file_path)
                else:
                    att_local["data_b64"] = base64.b64encode(raw_bytes).decode("ascii")
                payload["attachment"] = att_local
                payload["kind"] = "attachment" if not text else "text_with_attachment"
                self._submit_chunks(
                    sid,
                    srv,
                    text,
                    att,
                    raw_bytes,
                    msg_id=payload["id"],
                    ts=payload["ts"],
                    channel=str(payload.get("chan") or ""),
                )
                self._append_history_once(sid, payload)
                return payload
            if raw_bytes is not None:
                att["data_b64"] = base64.b64encode(raw_bytes).decode("ascii")
            elif inline_b64:
                att["data_b64"] = inline_b64
            payload["attachment"] = att
            payload["kind"] = "attachment" if not text else "text_with_attachment"

        pkt = srv_proto.make_server_packet("msg", payload)
        self._append_history_once(sid, payload)
        if srv.get("is_host"):
            self.submit({"op": "relay_server", "server_id": sid, "packet": pkt})
        else:
            self.submit({"op": "send_peer", "peer_id": srv["host_peer"], "packet": pkt})
        return payload

    @staticmethod
    def _apply_poll_vote(
        srv: Dict[str, Any], poll_id: str, option_index: int, voter_nid: str
    ) -> Optional[Dict[str, Any]]:
        poll = (srv.get("polls") or {}).get(str(poll_id or ""))
        if not isinstance(poll, dict):
            return None
        opts = list(poll.get("options") or [])
        if option_index < 0 or option_index >= len(opts):
            return None
        uid = str(voter_nid or "").strip()
        if not uid:
            return None
        votes = poll.setdefault("votes", {})
        for idx in range(len(opts)):
            bucket = votes.setdefault(str(idx), [])
            if uid in bucket:
                bucket.remove(uid)
        votes.setdefault(str(option_index), []).append(uid)
        return poll

    def send_poll(
        self,
        question: str,
        options: List[str],
        anonymous: bool = False,
        channel: str = "",
        server_id: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        sid = str(server_id or self.current_id or "") or None
        srv = self.active.get(sid) if sid else None
        if not sid or not srv:
            return None
        cfg = srv.get("config") or {}
        if cfg.get("polls_admin_only", False) and not self._room_admin(srv):
            return None
        q = str(question or "").strip()[:180]
        opts = [str(o or "").strip()[:80] for o in (options or []) if str(o or "").strip()][:6]
        if not q or len(opts) < 2:
            return None
        poll_id = uuid.uuid4().hex[:12]
        poll = {
            "poll_id": poll_id,
            "question": q,
            "options": opts,
            "anonymous": bool(anonymous),
            "votes": {str(i): [] for i in range(len(opts))},
            "creator_nid": str(self.account.nid or ""),
            "creator_name": str(self.account.name or ""),
            "ts": time.time(),
        }
        srv.setdefault("polls", {})[poll_id] = poll
        payload = {
            "server_id": sid,
            "kind": "poll",
            "poll": poll,
            "poll_id": poll_id,
            "body": q,
            "sender": self.account.name,
            "sender_nid": self.account.nid,
            "sender_snpid": self.account.snpid,
            "color": self.account.color,
            "n_font": self.account.n_font,
            "m_font": self.account.m_font,
            "id": poll_id,
            "ts": poll["ts"],
        }
        if srv.get("field"):
            payload["chan"] = channel or srv_proto.default_text_channel(cfg)
        srv_proto.append_audit_log(cfg, self.account.name, "poll_create", q)
        pkt = srv_proto.make_server_packet("poll_create", payload)
        self._append_history_once(sid, payload)
        if srv.get("is_host"):
            self.submit({"op": "relay_server", "server_id": sid, "packet": pkt})
        else:
            self.submit({"op": "send_peer", "peer_id": srv["host_peer"], "packet": pkt})
        return payload

    def send_poll_vote(
        self, poll_id: str, option_index: int, server_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        sid = str(server_id or self.current_id or "") or None
        srv = self.active.get(sid) if sid else None
        if not sid or not srv:
            return None
        poll = self._apply_poll_vote(srv, poll_id, int(option_index), str(self.account.nid or ""))
        if poll is None:
            return None
        payload = {
            "server_id": sid,
            "poll_id": str(poll_id),
            "option_index": int(option_index),
            "voter_nid": str(self.account.nid or ""),
        }
        pkt = srv_proto.make_server_packet("poll_vote", payload)
        if srv.get("is_host"):
            self.submit({"op": "relay_server", "server_id": sid, "packet": pkt})
        else:
            self.submit({"op": "send_peer", "peer_id": srv["host_peer"], "packet": pkt})
        return poll

    def _submit_chunks(
        self,
        sid: str,
        srv: Dict[str, Any],
        text: str,
        att: Dict[str, Any],
        raw_bytes: bytes,
        msg_id: str = "",
        ts: float = 0.0,
        channel: str = "",
    ) -> None:
        """Hand a chunked upload to the network thread as a stream command.

        The read/base64/submit loop used to run synchronously inside the
        send button's slot: the whole window froze for the duration of a
        large upload.  Now only the factory closure below runs per chunk, on
        the network thread, so a single chunk is ever resident and the UI
        returns immediately (same pattern as the t2t file stream).
        """
        is_host = srv.get("is_host")
        path = str(att.get("_file_path") or "")
        size = int(att.get("size") or len(raw_bytes or b"") or 0)
        total = max(1, (size + SERVER_CHUNK_BYTES - 1) // SERVER_CHUNK_BYTES)
        file_id = uuid.uuid4().hex
        meta = {
            "server_id": sid,
            "name": att.get("name"),
            "size": size,
            "chunk_size": SERVER_CHUNK_BYTES,
            "is_photo": bool(att.get("is_photo", False)),
            "is_video": bool(att.get("is_video", False)),
            "is_gif": bool(att.get("is_gif", False)),
            "sender": self.account.name,
            "sender_nid": self.account.nid,
            "sender_snpid": self.account.snpid,
            "body": text,
            "color": self.account.color,
            "n_font": self.account.n_font,
            "m_font": self.account.m_font,
            "duration": att.get("duration"),
            "width": att.get("width"),
            "height": att.get("height"),
            "id": msg_id or str(uuid.uuid4()),
            "ts": ts or time.time(),
        }
        if channel:
            meta["chan"] = channel

        def chunk_factory(index: int, chunk: bytes):
            cpayload = dict(meta)
            cpayload.update(
                {
                    "file_id": file_id,
                    "index": index,
                    "total": total,
                    "data_b64": base64.b64encode(chunk).decode("ascii"),
                }
            )
            return cpayload, srv_proto.make_server_packet("file_chunk", cpayload)

        self.submit(
            {
                "op": "stream_server_file",
                "server_id": sid,
                "is_host": bool(is_host),
                "host_peer": srv.get("host_peer", ""),
                "path": path,
                "raw": None if path else raw_bytes,
                "size": size,
                "chunk_size": SERVER_CHUNK_BYTES,
                "file_id": file_id,
                "name": meta.get("name"),
                "chunk_factory": chunk_factory,
            }
        )

    def apply_admin(
        self, updates: Dict[str, Any], server_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Apply an admin edit and return the notices it produced.

        A notice is a key plus arguments, never a sentence: this method runs on
        the host, but the same notice is broadcast to every member and written
        into the room's history.  Each reader renders it in their own language.
        An argument ending in ``_key`` is itself an i18n key.
        """
        sid = str(server_id or self.current_id or "") or None
        if not sid or not self.active.get(sid, {}).get("is_host"):
            return []
        cfg = self.active[sid].setdefault("config", srv_proto.default_server_config())
        if self.active[sid].get("field"):
            srv_proto.ensure_field_channels(cfg)
        notices: List[Dict[str, Any]] = []

        def note(key: str, **args: Any) -> None:
            notices.append({"key": key, "args": args})

        def note_flag(setting: str, feature_key: str) -> None:
            on = bool(cfg[setting])
            note("notice_on" if on else "notice_off", what_key=feature_key)

        if "name" in updates:
            self.active[sid]["name"] = (updates["name"] or self.active[sid].get("name") or "Server").strip()
            note("notice_server_name", name=self.active[sid]["name"])
        if "max_msg_len" in updates:
            cfg["max_msg_len"] = max(1, int(updates["max_msg_len"]))
            note("notice_set", what_key="feat_max_msg", value=cfg["max_msg_len"])
        if "max_file_gb" in updates:
            gb = int(updates["max_file_gb"])
            gb = max(0, min(SERVER_MAX_FILE_GB, gb))
            cfg["max_file_bytes"] = 0 if gb == 0 else gb * 1024 * 1024 * 1024
            if gb == 0:
                note("notice_set", what_key="feat_max_file", value_key="value_unlimited")
            else:
                note("notice_set", what_key="feat_max_file", value=f"{gb} GB")
        if "files_enabled" in updates:
            cfg["files_enabled"] = bool(updates["files_enabled"])
            note_flag("files_enabled", "feat_files")
        if "photos_enabled" in updates:
            cfg["photos_enabled"] = bool(updates["photos_enabled"])
            note_flag("photos_enabled", "feat_photos")
        if "videos_enabled" in updates:
            cfg["videos_enabled"] = bool(updates["videos_enabled"])
            note_flag("videos_enabled", "feat_videos")
        if "max_video_mb" in updates:
            mb = max(0, min(SERVER_MAX_VIDEO_MB, int(updates["max_video_mb"])))
            cfg["max_video_bytes"] = 0 if mb == 0 else mb * 1024 * 1024
            if mb == 0:
                note("notice_set", what_key="feat_max_video_mb", value_key="value_unlimited")
            else:
                note("notice_set", what_key="feat_max_video_mb", value=f"{mb} MB")
        if "max_video_seconds" in updates:
            seconds = max(0, min(SERVER_MAX_VIDEO_SECONDS, int(updates["max_video_seconds"])))
            cfg["max_video_seconds"] = seconds
            if seconds == 0:
                note("notice_set", what_key="feat_max_video_sec", value_key="value_unlimited")
            else:
                note("notice_set", what_key="feat_max_video_sec", value=f"{seconds} s")
        if "gifs_enabled" in updates:
            cfg["gifs_enabled"] = bool(updates["gifs_enabled"])
            note_flag("gifs_enabled", "feat_gifs")
        if "polls_admin_only" in updates:
            cfg["polls_admin_only"] = bool(updates["polls_admin_only"])
            note_flag("polls_admin_only", "poll_admin_only")
        if "chat_mode" in updates:
            cfg["chat_mode"] = updates["chat_mode"]
            note(
                "notice_set",
                what_key="admin_chat_mode",
                value_key="chat_mode_staff" if cfg["chat_mode"] == "staff_only" else "chat_mode_all",
            )
        if "voice_enabled" in updates:
            cfg["voice_enabled"] = bool(updates["voice_enabled"])
            note_flag("voice_enabled", "feat_voice")
        if "screen_share_enabled" in updates:
            cfg["screen_share_enabled"] = bool(updates["screen_share_enabled"])
            note_flag("screen_share_enabled", "feat_screen_share")
        if "screen_share_mode" in updates:
            mode = str(updates["screen_share_mode"] or "")
            cfg["screen_share_mode"] = mode if mode in ("all", "admins") else "all"
            note(
                "notice_set",
                what_key="feat_screen_mode",
                value_key="admin_screen_mode_admins"
                if cfg["screen_share_mode"] == "admins"
                else "admin_screen_mode_all",
            )
        if "boards_enabled" in updates:
            cfg["boards_enabled"] = bool(updates["boards_enabled"])
            note_flag("boards_enabled", "feat_boards")
        if "boards_admin_only" in updates:
            cfg["boards_admin_only"] = bool(updates["boards_admin_only"])
            note_flag("boards_admin_only", "feat_boards_admin_only")
        if "public" in updates:
            cfg["public"] = bool(updates["public"])
            note_flag("public", "feat_public")
        if "guests_see_fms" in updates:
            cfg["guests_see_fms"] = bool(updates["guests_see_fms"])
            note_flag("guests_see_fms", "feat_guests_see_fms")
        if "actions_enabled" in updates:
            cfg["actions_enabled"] = bool(updates["actions_enabled"])
            note_flag("actions_enabled", "feat_actions")
        if "actions_admin_only" in updates:
            cfg["actions_admin_only"] = bool(updates["actions_admin_only"])
            note_flag("actions_admin_only", "feat_actions_admin_only")
        if "welcome_message" in updates:
            cfg["welcome_message"] = str(updates.get("welcome_message") or "").strip()[:300]
            note("notice_set", what_key="feat_welcome_message", value=cfg["welcome_message"] or "-")
        if "antiflood_limit" in updates:
            try:
                cfg["antiflood_limit"] = max(0, min(60, int(updates["antiflood_limit"] or 0)))
            except (TypeError, ValueError):
                cfg["antiflood_limit"] = 0
            note("notice_set", what_key="feat_antiflood_limit", value=cfg["antiflood_limit"])
        if "announce_text" in updates:
            cfg["announce_text"] = str(updates.get("announce_text") or "").strip()[:300]
            note("notice_set", what_key="feat_announce_text", value=cfg["announce_text"] or "-")
        if "announce_interval_min" in updates:
            try:
                cfg["announce_interval_min"] = max(0, min(1440, int(updates["announce_interval_min"] or 0)))
            except (TypeError, ValueError):
                cfg["announce_interval_min"] = 0
            note("notice_set", what_key="feat_announce_interval", value=cfg["announce_interval_min"])
        if "add_channel" in updates:
            asked = updates["add_channel"] or {}
            made = srv_proto.make_channel(asked.get("name"), asked.get("kind"))
            if made and str(asked.get("id") or ""):
                made["id"] = str(asked["id"])[:32]
            creator_nid = str(((self.active[sid].get("field") or {}).get("creator") or {}).get("nid") or "")
            channels = srv_proto.channels_of(cfg)
            if made and creator_nid == self.account.nid and len(channels) < srv_proto.CHANNEL_LIMIT:
                cfg["channels"] = channels + [made]
                note(
                    "notice_channel_added",
                    name=made["name"],
                    kind_key="chan_kind_voice" if made["kind"] == "voice" else "chan_kind_text",
                )
        if "channel_op" in updates and isinstance(updates["channel_op"], dict):
            asked = updates["channel_op"]
            creator_nid = str(((self.active[sid].get("field") or {}).get("creator") or {}).get("nid") or "")
            if creator_nid == self.account.nid:
                changed, change = srv_proto.apply_channel_op(
                    cfg,
                    asked.get("op") or "",
                    name=asked.get("name") or "",
                    kind=asked.get("kind") or "text",
                    chan=asked.get("chan") or "",
                    index=asked.get("index"),
                    actions_enabled=asked.get("actions_enabled"),
                    actions_admin_only=asked.get("actions_admin_only"),
                )
                if changed and change:
                    note(change["key"], **(change.get("args") or {}))
        if "add_mod" in updates:
            snpid = updates["add_mod"]
            cfg.setdefault("moderators", {})[snpid] = {"kick": True, "mute": True}
            note("notice_mod_add", name=snpid)
        if "remove_mod" in updates:
            snpid = updates["remove_mod"]
            cfg.get("moderators", {}).pop(snpid, None)
            note("notice_mod_remove", name=snpid)
        if "ban_snpid" in updates:
            snpid = updates["ban_snpid"]
            lst = cfg.setdefault("banlist_snpid", [])
            if snpid not in lst:
                lst.append(snpid)
            note("notice_ban_snpid", id=snpid)
        if "ban_ip" in updates:
            ip = updates["ban_ip"]
            lst = cfg.setdefault("banlist_ip", [])
            if ip not in lst:
                lst.append(ip)
            note("notice_ban_ip", ip=ip)
        if "kick_snpid" in updates:
            note("notice_kick_snpid", id=updates["kick_snpid"])
        if "kick_name" in updates:
            note("notice_kick_name", name=updates["kick_name"])
        for n in notices:
            detail_parts = [f"{k}={v}" for k, v in (n.get("args") or {}).items()]
            srv_proto.append_audit_log(
                cfg, self.account.name, str(n.get("key") or "admin"), ", ".join(detail_parts)
            )
        pkt = srv_proto.make_server_packet(
            "admin",
            {"server_id": sid, "config": cfg, "name": self.active[sid].get("name")},
        )
        self.submit({"op": "relay_server", "server_id": sid, "packet": pkt})
        for n in notices:
            sys_pkt = self._room_notice_packet(sid, n)
            self.submit({"op": "relay_server", "server_id": sid, "packet": sys_pkt})
            self.active[sid].setdefault("history", []).append(sys_pkt["payload"])
            self._persist_message(sid, sys_pkt["payload"])
        self._persist_server(sid)
        return notices

    def add_channel(
        self, name: str, kind: str, server_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Add a chat or voice channel to a Field — the creator's privilege.

        While the creator hosts the room the edit is applied and broadcast here.
        While a caretaker looks after it the request travels to that machine,
        which checks the creator's nID again: a caretaker keeps the room running
        but cannot shape its channel list.
        """
        sid = str(server_id or self.current_id or "") or None
        srv = self.active.get(sid) if sid else None
        if not srv or not srv.get("field"):
            return None
        creator_nid = str((srv.get("field") or {}).get("creator", {}).get("nid") or "")
        if creator_nid != self.account.nid:
            return None
        made = srv_proto.make_channel(name, kind)
        if not made:
            return None
        if srv.get("is_host"):
            self.apply_admin({"add_channel": made}, server_id=sid)
            return made
        pkt = srv_proto.make_server_packet(
            "channel",
            {"server_id": sid, "op": "add", "name": made["name"], "kind": made["kind"]},
        )
        self.submit({"op": "send_peer", "peer_id": srv.get("host_peer"), "packet": pkt})
        return made

    def _channel_edit(
        self, op: str, chan: str, server_id: Optional[str] = None, **extra: Any
    ) -> bool:
        """Send one creator edit to a Field's channel list.

        Hosting: applied locally through ``apply_admin`` so the same notice and
        config broadcast happens.  Otherwise it travels to the caretaker, which
        re-checks that the sender really is the creator.
        """
        sid = str(server_id or self.current_id or "") or None
        srv = self.active.get(sid) if sid else None
        if not srv or not srv.get("field") or not chan:
            return False
        creator_nid = str((srv.get("field") or {}).get("creator", {}).get("nid") or "")
        if creator_nid != self.account.nid:
            return False
        request = {"op": op, "chan": chan}
        request.update({k: v for k, v in extra.items() if v is not None})
        if srv.get("is_host"):
            probe = {"channels": [dict(c) for c in srv_proto.channels_of(srv.get("config") or {})]}
            changed, _notice = srv_proto.apply_channel_op(probe, op, **{
                k: v for k, v in extra.items() if k in ("name", "kind", "index")
            } | {"chan": chan})
            if not changed:
                return False
            self.apply_admin({"channel_op": request}, server_id=sid)
            return True
        pkt = srv_proto.make_server_packet(
            "channel", {"server_id": sid, **request}
        )
        self.submit({"op": "send_peer", "peer_id": srv.get("host_peer"), "packet": pkt})
        return True

    def rename_channel(
        self, chan: str, name: str, server_id: Optional[str] = None
    ) -> bool:
        """Give a channel a new name — a Field creator's privilege."""
        label = str(name or "").strip()
        if not label:
            return False
        return self._channel_edit("rename", chan, server_id=server_id, name=label)

    def delete_channel(self, chan: str, server_id: Optional[str] = None) -> bool:
        """Remove a creator-made channel; the two built-ins stay."""
        return self._channel_edit("delete", chan, server_id=server_id)

    def move_channel(self, chan: str, index: int, server_id: Optional[str] = None) -> bool:
        """Reorder a channel inside its own list (chats stay above voice)."""
        try:
            position = int(index)
        except (TypeError, ValueError):
            return False
        return self._channel_edit("move", chan, server_id=server_id, index=position)

    def set_field_actions(
        self,
        enabled: bool,
        admin_only: bool,
        server_id: Optional[str] = None,
    ) -> bool:
        """Show, hide or switch off a Field's #Actions channel.

        Only the creator may change it; a caretaker that is not the creator
        keeps hosting the room but cannot reshape its channels.
        """
        sid = str(server_id or self.current_id or "") or None
        srv = self.active.get(sid) if sid else None
        if not srv or not srv.get("field"):
            return False
        creator_nid = str(((srv.get("field") or {}).get("creator") or {}).get("nid") or "")
        if creator_nid != self.account.nid:
            return False
        update = {
            "actions_enabled": bool(enabled),
            "actions_admin_only": bool(admin_only),
        }
        if srv.get("is_host"):
            notices = self.apply_admin(update, server_id=sid)
            return bool(notices)
        pkt = srv_proto.make_server_packet(
            "channel", {"server_id": sid, "op": "actions", **update}
        )
        self.submit({"op": "send_peer", "peer_id": srv.get("host_peer"), "packet": pkt})
        return True

    def update_field_config(
        self, updates: Dict[str, Any], server_id: Optional[str] = None
    ) -> bool:
        """Apply room rules/features on a Field (by its creator, even on a caretaker)."""
        sid = str(server_id or self.current_id or "") or None
        srv = self.active.get(sid) if sid else None
        if not srv or not srv.get("field"):
            return False
        creator_nid = str(((srv.get("field") or {}).get("creator") or {}).get("nid") or "")
        if creator_nid != self.account.nid:
            return False
        if srv.get("is_host"):
            self.apply_admin(updates, server_id=sid)
            return True
        pkt = srv_proto.make_server_packet(
            "channel", {"server_id": sid, "op": "config", "updates": dict(updates or {})}
        )
        self.submit({"op": "send_peer", "peer_id": srv.get("host_peer"), "packet": pkt})
        return True

    def handle_packet(self, peer_id: str, packet: Dict[str, Any]) -> Optional[Dict]:
        if packet.get("protocol") != PROTOCOL_SERVER:
            return None
        action = packet.get("action")
        payload = packet.get("payload") or {}
        sid = payload.get("server_id")
        srv = self.active.get(sid) if sid else None
        if srv is not None and action in _HOST_AUTHORITATIVE and not _from_host(srv, peer_id):
            logger.warning("Ignored %s from non-host peer %s on server %s", action, peer_id, sid)
            return None
        if action == "join_ok" and sid:
            if sid in self.active:
                cfg = payload.get("config") or self.active[sid]["config"]
                if self.active[sid].get("field"):
                    cfg = srv_proto.ensure_field_channels(cfg)
                self.active[sid]["config"] = cfg
                self.active[sid]["name"] = payload.get("name") or self.active[sid].get("name")
                if payload.get("network"):
                    self.active[sid]["network"] = payload.get("network")
                self.active[sid]["history"] = payload.get("history") or []
                self.active[sid]["members"] = payload.get("members") or self.active[sid].get("members", {})
                self.active[sid]["boards"] = payload.get("boards") or self.active[sid].get("boards", {})
                for entry in self.active[sid]["history"]:
                    if isinstance(entry, dict):
                        if entry.get("kind") == "poll" and isinstance(entry.get("poll"), dict):
                            p = dict(entry["poll"])
                            pid = str(p.get("poll_id") or entry.get("poll_id") or "")
                            if pid:
                                self.active[sid].setdefault("polls", {})[pid] = p
                        self._persist_message(sid, entry)
                self._persist_server(sid)
                if self.active[sid].get("field") and not self.active[sid].get("is_host"):
                    self.request_field_sync(sid)
            return {"kind": "joined", "payload": payload}
        if action == "join_denied":
            return {"kind": "denied", "payload": payload}
        if action == "file_uploading":
            return {"kind": "file_uploading", "payload": payload}
        if action == "field_sync_resp":
            added: List[Dict[str, Any]] = []
            if sid and sid in self.active:
                hist = self.active[sid].setdefault("history", [])
                seen = {str(m.get("id") or "") for m in hist if isinstance(m, dict) and m.get("id")}
                for item in payload.get("messages") or []:
                    if not isinstance(item, dict):
                        continue
                    mid = str(item.get("id") or "")
                    if mid and mid in seen:
                        continue
                    if mid:
                        seen.add(mid)
                    self._append_history_once(sid, item)
                    added.append(item)
            return {"kind": "field_sync_resp", "payload": {"server_id": sid, "messages": added}}
        if action == "msg":
            if sid and sid in self.active:
                self._append_history_once(sid, payload)
                self._note_incoming(sid, payload)
            return {"kind": "msg", "payload": payload}
        if action == "poll_create":
            if sid and sid in self.active and isinstance(payload.get("poll"), dict):
                poll = dict(payload["poll"])
                pid = str(poll.get("poll_id") or payload.get("poll_id") or "")
                if pid:
                    self.active[sid].setdefault("polls", {})[pid] = poll
                    self._append_history_once(sid, payload)
            return {"kind": "poll_create", "payload": payload}
        if action == "poll_vote":
            if sid and sid in self.active:
                raw_idx = payload.get("option_index")
                try:
                    opt_idx = -1 if raw_idx is None else int(raw_idx)
                except (TypeError, ValueError):
                    opt_idx = -1
                self._apply_poll_vote(
                    self.active[sid],
                    str(payload.get("poll_id") or ""),
                    opt_idx,
                    str(payload.get("voter_nid") or ""),
                )
            return {"kind": "poll_vote", "payload": payload}
        if action == "admin":
            if sid and sid in self.active:
                cfg = payload.get("config") or self.active[sid].get("config")
                if self.active[sid].get("field"):
                    cfg = srv_proto.ensure_field_channels(cfg)
                self.active[sid]["config"] = cfg
                if payload.get("name"):
                    self.active[sid]["name"] = payload.get("name")
                self._persist_server(sid)
            return {"kind": "admin", "payload": payload}
        if action == "members":
            if sid and sid in self.active:
                self.active[sid]["members"] = payload.get("members") or {}
            return {"kind": "members", "payload": payload}
        if action in ("board_op", "voice", "signal"):
            if action == "voice" and payload.get("sub") == "screen":
                return {"kind": "screen", "payload": payload, "peer_id": peer_id}
            return {"kind": action, "payload": payload, "peer_id": peer_id}
        return {"kind": action, "payload": payload}


async def stream_server_chunks(
    cmd: Dict[str, Any],
    deliver: Callable[[Dict[str, Any], Dict[str, Any]], Awaitable[None]],
    on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> int:
    """Deliver one chunked room upload: read, build, await ``deliver``.

    Shared by the network thread (production) and tests.  Only one chunk is
    ever resident; disk reads and base64 encoding hop to worker threads so
    neither the GUI thread nor the event loop freezes.  ``deliver`` gets the
    chunk payload and the wire packet.  Progress events always end with a
    final ``done`` entry, marked ``truncated`` when the send did not finish.
    Returns the number of bytes delivered.
    """
    path = str(cmd.get("path") or "")
    raw: Optional[bytes] = cmd.get("raw")
    size = int(cmd.get("size") or 0)
    chunk_size = max(16 * 1024, int(cmd.get("chunk_size", SERVER_CHUNK_BYTES)))
    total = max(1, (size + chunk_size - 1) // chunk_size)

    def _progress(index: int, sent: int, done: bool, truncated: bool = False) -> None:
        if on_progress is None:
            return
        info = {
            "server_id": cmd.get("server_id"),
            "file_id": cmd.get("file_id"),
            "name": cmd.get("name"),
            "index": index,
            "total": total,
            "sent": sent,
            "size": size,
            "done": done,
        }
        if truncated:
            info["truncated"] = True
        try:
            on_progress(info)
        except Exception:  # noqa: BLE001 - a UI glitch must not kill a send
            logger.debug("upload progress callback failed", exc_info=True)

    stream = None
    sent = 0
    last_emit = 0.0
    try:
        if path:
            stream = await asyncio.to_thread(open, path, "rb")
        for i in range(total):
            if stream is not None:
                chunk = await asyncio.to_thread(stream.read, chunk_size)
                if not chunk:
                    break
            elif raw is not None:
                chunk = raw[i * chunk_size:(i + 1) * chunk_size]
            else:
                break
            sent += len(chunk)
            cpayload, pkt = await asyncio.to_thread(cmd["chunk_factory"], i, chunk)
            await deliver(cpayload, pkt)
            now = time.monotonic()
            if i + 1 >= total or now - last_emit >= 0.1:
                last_emit = now
                _progress(i + 1, sent, i + 1 >= total)
    finally:
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass
        if sent < size:
            _progress(total, sent, True, truncated=True)
    return sent
