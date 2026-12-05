"""Fi.Drop Guest Portal: a browser client for the host's Fi.Servers and Fields.

The portal is the answer to "show me the room from a phone that has no Fi.Net
installed".  The host machine keeps doing all network work — DHT discovery,
room membership, transport and sealing — and exposes a tiny read/write web
client on its LAN address.  The QR link contains a one-time portal token; a
browser redeems it for a per-device session and appears in the account's device
table as ``<name>_Guested``.

Design constraints, all deliberate:

* The listener binds the host's LAN address (never a WAN mapping is created).
  Requests from non-private source addresses are refused as well.
* One portal invitation may register at most eight browser devices and expires
  after thirty minutes.  A new QR can be minted only after those thirty minutes,
  which also revokes every old session.
* Guests are always ``guest_zero``.  Their messages leave the host machine as
  the host's own authenticated peer — the room host accepts them because the
  host really is a member — while the displayed author stays ``guest_zero``.
* The page is self-contained: no CDN, no external font, no network access other
  than the portal's own JSON API.  A guest LAN often has no internet at all.

The module has no Qt imports; the GUI talks to it through the network thread's
signals.
"""
from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs

from finet.core import devices_mesh, transport_crypto
from finet.network.protocols import server as srv_proto

logger = logging.getLogger("finet.guest_portal")

#: The single account name every browser guest is shown as.
GUEST_ACCOUNT_NAME = "guest_zero"
#: The suffix that makes a guest obvious in Settings -> Devices.
GUEST_DEVICE_SUFFIX = "_Guested"
#: One invitation lives this long; a new QR may only be minted afterwards.
PORTAL_TTL_SECONDS = 30 * 60
#: How many browser devices one invitation may register.
PORTAL_MAX_DEVICES = 8
#: Request bodies are tiny JSON objects; refuse anything larger.
MAX_BODY_BYTES = 16 * 1024
#: Room transcripts are returned in pages, newest last.
HISTORY_LIMIT = 250
#: The portal does not speak to the internet and does not need CORS.
_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'"
)


class GuestPortalError(Exception):
    """A stable error token plus the HTTP status the handler should send."""

    def __init__(self, code: str, status: int = 400) -> None:
        super().__init__(code)
        self.code = str(code or "portal-error")
        self.status = int(status or 400)


def is_lan_address(address: str) -> bool:
    """Whether a client address may use the portal (loopback included)."""
    raw = str(address or "").split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    return bool(ip.is_loopback or ip.is_private or ip.is_link_local)


def clean_guest_name(raw: Any) -> str:
    """``<name>_Guested`` with the suffix applied exactly once."""
    text = "".join(
        ch for ch in str(raw or "") if ch.isprintable() and ch not in "\r\n\t"
    )
    text = " ".join(text.split()).strip()
    if text.endswith(GUEST_DEVICE_SUFFIX):
        text = text[: -len(GUEST_DEVICE_SUFFIX)].rstrip()
    if not text:
        text = "Guest"
    limit = 60 - len(GUEST_DEVICE_SUFFIX)
    return text[:limit] + GUEST_DEVICE_SUFFIX


def platform_from_user_agent(user_agent: str) -> str:
    """A short stable token, not a marketing string."""
    ua = str(user_agent or "").lower()
    for token, name in (
        ("android", "android"),
        ("iphone", "ios"),
        ("ipad", "ios"),
        ("windows", "windows"),
        ("macintosh", "macos"),
        ("mac os", "macos"),
        ("linux", "linux"),
    ):
        if token in ua:
            return name
    return "browser"


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(str(secret or "").encode("utf-8")).hexdigest()


def _detect_lan(node: Any) -> str:
    try:
        lan = str(node._local_ipv4() or "")
    except Exception:
        lan = ""
    if lan and not lan.startswith("127."):
        return lan
    return ""


def _channel_view(chan: Dict[str, Any]) -> Dict[str, str]:
    return {
        "id": str(chan.get("id") or ""),
        "kind": str(chan.get("kind") or "text"),
        "name": str(chan.get("name") or ""),
    }


def _visible_channels(cfg: Dict[str, Any]) -> List[Dict[str, str]]:
    """Text channels a guest may see: no voice, no hidden #Actions."""
    return [
        _channel_view(chan)
        for chan in srv_proto.visible_channels(cfg, is_admin=False)
        if chan.get("kind") == "text" and chan.get("id")
    ]


def _room_brief(row: Dict[str, Any]) -> Dict[str, Any]:
    """The public half of a saved room row — never keys, codes or addresses."""
    cfg = row.get("config") if isinstance(row.get("config"), dict) else {}
    if row.get("field"):
        cfg = srv_proto.ensure_field_channels(cfg)
    channels = _visible_channels(cfg)
    return {
        "id": str(row.get("id") or ""),
        "name": str(row.get("name") or "") or str(row.get("id") or ""),
        "kind": "field" if row.get("field") else "server",
        "channels": channels,
        "last_ts": float(row.get("last_ts") or 0.0),
    }


class GuestPortalManager:
    """Owns the portal token, browser devices and the LAN HTTP server."""

    def __init__(
        self,
        node: Any,
        account: Any,
        db: Any,
        *,
        identity_secret: bytes = b"",
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_devices: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
        on_packet: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        clock: Callable[[], float] = time.time,
        lan_ip: str = "",
        port: Optional[int] = None,
        lang: str = "RU",
    ) -> None:
        self.node = node
        self.account = account
        self.db = db
        self.identity_secret = bytes(identity_secret or b"")
        self._on_event = on_event
        self._on_devices = on_devices
        self._on_packet = on_packet
        self._clock = clock
        self._configured_lan = str(lan_ip or "")
        self._configured_port = port
        self.lang = "EN" if str(lang or "").upper().startswith("EN") else "RU"
        self._lock = threading.RLock()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._server: Optional[_PortalServer] = None
        self._thread: Optional[threading.Thread] = None
        self._lan_ip = ""
        self._token = ""
        self._issued = 0.0
        self._expires = 0.0
        self._devices: List[Dict[str, Any]] = []
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._last_error = ""

    # ── lifecycle ───────────────────────────────────────────────────────────
    async def start(self) -> Dict[str, Any]:
        """Bind the LAN listener (if needed) and mint a token when expired."""
        self._loop = asyncio.get_running_loop()
        with self._lock:
            if self._server is not None and self._token_active():
                self._last_error = ""
                state = self._state()
            else:
                if self._server is None:
                    self._bind_server()
                self._last_error = ""
                if not self._token_active():
                    self._mint_token()
                state = self._state()
        self._emit(state)
        return state

    async def stop(self) -> Dict[str, Any]:
        with self._lock:
            server, thread = self._server, self._thread
            self._server, self._thread = None, None
            self._token = ""
            self._issued = 0.0
            self._expires = 0.0
            self._devices = []
            self._sessions = {}
            self._last_error = ""
            state = self._state()
        if server is not None:
            try:
                await asyncio.to_thread(server.shutdown)
            except Exception:
                logger.debug("guest portal: shutdown failed", exc_info=True)
            try:
                server.server_close()
            except Exception:
                logger.debug("guest portal: close failed", exc_info=True)
            if thread is not None:
                try:
                    await asyncio.to_thread(thread.join, 2.0)
                except Exception:
                    logger.debug("guest portal: thread join failed", exc_info=True)
        self._emit(state)
        return state

    async def regenerate(self) -> Dict[str, Any]:
        """Mint a new QR, but not before the current invitation has aged out."""
        self._loop = asyncio.get_running_loop()
        with self._lock:
            if self._server is None:
                self._last_error = ""
            else:
                now = self._clock()
                if self._token and now < self._issued + PORTAL_TTL_SECONDS:
                    remain = int(self._issued + PORTAL_TTL_SECONDS - now)
                    raise GuestPortalError(f"too-early:{max(1, remain)}", 429)
                self._mint_token()
                self._last_error = ""
            state = self._state()
        self._emit(state)
        return state

    def report_error(self, code: str) -> Dict[str, Any]:
        """Record a start/stop failure so the panel can explain it."""
        with self._lock:
            self._last_error = str(code or "portal-error")
            state = self._state()
        self._emit(state)
        return state

    def state(self) -> Dict[str, Any]:
        with self._lock:
            return self._state()

    def _bind_server(self) -> None:
        lan = self._configured_lan or _detect_lan(self.node)
        if not lan:
            raise GuestPortalError("no-lan", 503)
        if self._configured_port is None:
            # Reuse the firewall-covered Fi.Drop range: Windows already allows
            # these ports on every profile, so opening the portal costs no UAC.
            try:
                from finet.network.webshare import DROP_WEB_PORT, DROP_WEB_PORT_SPAN

                ports = list(range(int(DROP_WEB_PORT), int(DROP_WEB_PORT) + int(DROP_WEB_PORT_SPAN)))
            except Exception:
                ports = []
            ports.append(0)
        else:
            ports = [int(self._configured_port)]
        last: Optional[OSError] = None
        server: Optional[_PortalServer] = None
        for port in ports:
            try:
                server = _PortalServer((lan, port), _PortalHandler)
                break
            except OSError as exc:
                last = exc
                continue
        if server is None:
            logger.warning("guest portal: cannot bind on %s (%s)", lan, last)
            raise GuestPortalError("no-port", 503)
        server.manager = self  # type: ignore[attr-defined]
        server.daemon_threads = True
        server.allow_reuse_address = True
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.25},
            name="finet-guest-portal",
            daemon=True,
        )
        thread.start()
        self._server = server
        self._thread = thread
        self._lan_ip = lan
        logger.info("guest portal listening on %s:%s", lan, server.server_address[1])

    def _mint_token(self) -> None:
        self._token = secrets.token_urlsafe(32)
        self._issued = self._clock()
        self._expires = self._issued + PORTAL_TTL_SECONDS
        self._devices = []
        self._sessions = {}

    def _token_active(self) -> bool:
        return bool(self._token) and self._clock() < self._expires

    # ── browser devices ─────────────────────────────────────────────────────
    def join_device(
        self,
        name: Any,
        user_agent: str = "",
        device_id: str = "",
        device_secret: str = "",
    ) -> Dict[str, Any]:
        """Redeem the QR token for a session and a signed device row."""
        with self._lock:
            if not self._token_active():
                raise GuestPortalError("expired", 410)
            known = None
            requested_id = str(device_id or "").strip()
            if requested_id:
                known = next(
                    (d for d in self._devices if d.get("device_id") == requested_id),
                    None,
                )
                if known is not None:
                    if not hmac.compare_digest(
                        str(known.get("secret_hash") or ""),
                        _hash_secret(device_secret),
                    ):
                        raise GuestPortalError("device-taken", 409)

            now = self._clock()
            if known is None:
                if len(self._devices) >= PORTAL_MAX_DEVICES:
                    raise GuestPortalError("full", 409)
                known = self._new_device(name, user_agent)
                self._devices.append(known)

            session = secrets.token_urlsafe(32)
            self._sessions[session] = {
                "device_id": known["device_id"],
                "created": now,
            }
            state = self._state()
        self._emit(state)
        return {
            "ok": True,
            "session": session,
            "device_id": known["device_id"],
            "device_secret": known["secret"],
            "name": known["name"],
            "guest": GUEST_ACCOUNT_NAME,
            "expires": state.get("expires", 0.0),
            "max_devices": PORTAL_MAX_DEVICES,
        }

    def _new_device(self, name: Any, user_agent: str) -> Dict[str, Any]:
        display = clean_guest_name(name)
        platform = platform_from_user_agent(user_agent)
        device_id = uuid.uuid4().hex
        secret = secrets.token_urlsafe(24)
        # The browser does not sign anything; it still gets a real device key so
        # the certificate in ``account.devices`` has the same shape as a paired
        # phone's and verifies under the account master key.
        try:
            _private, device_pub = transport_crypto.signing_keypair(os.urandom(32))
        except Exception as exc:
            raise GuestPortalError("no-identity", 503) from exc
        private, master_pub = transport_crypto.signing_keypair(self.identity_secret)
        if private is None:
            raise GuestPortalError("no-identity", 503)
        request = devices_mesh.build_pair_request(
            display, platform, device_pub, device_id=device_id
        )
        cert = devices_mesh.build_certificate(
            request,
            str(getattr(self.account, "nid", "") or ""),
            private,
            str(getattr(self.account, "sign_pub", "") or master_pub),
        )
        if not cert:
            raise GuestPortalError("no-identity", 503)
        ok, reason = devices_mesh.add_device(self.account, cert)
        if not ok:
            raise GuestPortalError(f"device-{reason}", 409)
        rows = [
            dict(row)
            for row in devices_mesh.devices(self.account)
            if isinstance(row, dict)
        ]
        if self._on_devices is not None:
            try:
                self._on_devices(rows)
            except Exception:
                logger.debug("guest portal: device callback failed", exc_info=True)
        return {
            "device_id": device_id,
            "name": display,
            "platform": platform,
            "joined": self._clock(),
            "secret": secret,
            "secret_hash": _hash_secret(secret),
            "nid": f"guest-{device_id[:16]}",
            # Kept in memory so the signed row can be re-verified without
            # trusting the mutable account table; never sent to the browser.
            "cert": cert,
        }

    def _session_device(self, session: str) -> Optional[Dict[str, Any]]:
        if not self._token_active():
            raise GuestPortalError("expired", 410)
        record = self._sessions.get(str(session or ""))
        if record is None:
            raise GuestPortalError("unauthorized", 401)
        return next(
            (
                device
                for device in self._devices
                if device.get("device_id") == record.get("device_id")
            ),
            None,
        )

    # ── room data ───────────────────────────────────────────────────────────
    async def list_rooms(self, session: str) -> Dict[str, Any]:
        self._session_device(session)
        rows = await self.db.list_servers()
        rooms = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            brief = _room_brief(row)
            brief["online"] = self._room_online(str(row.get("id") or ""), row)
            rooms.append(brief)
        return {
            "ok": True,
            "rooms": rooms,
            "guest": GUEST_ACCOUNT_NAME,
            "expires": float(self._expires or 0.0),
        }

    async def room_state(self, session: str, server_id: str) -> Dict[str, Any]:
        self._session_device(session)
        row = await self._room_row(server_id)
        brief = _room_brief(row)
        channels = brief.get("channels") or []
        visible_ids = {chan["id"] for chan in channels}
        rows = await self.db.get_server_messages(str(server_id), limit=HISTORY_LIMIT)
        messages = []
        for stored in rows:
            if not isinstance(stored, dict):
                continue
            meta = stored.get("meta") if isinstance(stored.get("meta"), dict) else {}
            chan = str(meta.get("chan") or "")
            if chan and visible_ids and chan not in visible_ids:
                continue
            body = str(stored.get("body") or "")
            attachment = meta.get("attachment") if isinstance(meta.get("attachment"), dict) else {}
            if not body and not attachment:
                continue
            entry = {
                "id": str(stored.get("id") or ""),
                "ts": float(stored.get("ts") or 0.0),
                "sender": str(stored.get("sender") or meta.get("sender") or "guest_zero"),
                "kind": str(stored.get("kind") or "text"),
                "body": body,
                "channel": chan,
            }
            if attachment:
                entry["attachment"] = {
                    "name": str(attachment.get("name") or ""),
                    "size": int(attachment.get("size") or 0),
                    "unavailable": True,
                }
            messages.append(entry)
        brief["online"] = self._room_online(str(server_id), row)
        return {
            "ok": True,
            "room": brief,
            "messages": messages,
            "guest": GUEST_ACCOUNT_NAME,
        }

    async def send_message(
        self, session: str, server_id: str, channel: str, text: Any
    ) -> Dict[str, Any]:
        device = self._session_device(session)
        if device is None:
            raise GuestPortalError("unauthorized", 401)
        row = await self._room_row(server_id)
        cfg = row.get("config") if isinstance(row.get("config"), dict) else {}
        if row.get("field"):
            cfg = srv_proto.ensure_field_channels(cfg)
        channels = _visible_channels(cfg)
        wanted = str(channel or "")
        chosen = next((chan for chan in channels if chan["id"] == wanted), None)
        if chosen is None:
            raise GuestPortalError("bad-channel", 400)
        if cfg.get("chat_mode") == "staff_only":
            raise GuestPortalError("staff-only", 403)
        body = str(text or "").strip()
        if not body:
            raise GuestPortalError("empty", 400)
        try:
            limit = int(cfg.get("max_msg_len") or 500)
        except (TypeError, ValueError):
            limit = 500
        limit = max(1, min(limit, 2000))
        if len(body) > limit:
            raise GuestPortalError(f"too-long:{limit}", 400)
        now = self._clock()
        message_id = str(uuid.uuid4())
        payload = {
            "server_id": str(server_id),
            "kind": "text",
            "body": body,
            "sender": GUEST_ACCOUNT_NAME,
            "sender_nid": str(getattr(self.account, "nid", "") or ""),
            "sender_snpid": "",
            "chan": chosen["id"],
            "ts": now,
            "id": message_id,
            "guest": True,
        }
        pkt = srv_proto.make_server_packet("msg", payload)
        local = self._local_room(server_id)
        if local is not None:
            srv_proto.ensure_field_channels(local.setdefault("config", cfg))
            if not any(
                isinstance(entry, dict) and entry.get("id") == message_id
                for entry in (local.get("history") or [])
            ):
                srv_proto.append_history(local, payload)
            await self.node.relay_server(str(server_id), pkt)
            peer_id = str(getattr(self.node, "peer_id", "") or "")
        else:
            peer_id = self._host_peer(server_id, row)
            if not peer_id:
                raise GuestPortalError("offline", 409)
            try:
                sent = await self.node.send_to_peer(peer_id, pkt)
            except Exception as exc:
                logger.debug("guest portal: send failed", exc_info=True)
                sent = False
            if not sent:
                raise GuestPortalError("offline", 409)
        try:
            await self.db.add_server_message(
                message_id,
                str(server_id),
                GUEST_ACCOUNT_NAME,
                body,
                "text",
                meta={
                    "chan": chosen["id"],
                    "nid": str(getattr(self.account, "nid", "") or ""),
                    "sender": GUEST_ACCOUNT_NAME,
                    "snpid": "",
                    "guest": True,
                },
                ts=now,
            )
        except Exception:
            logger.debug("guest portal: message persist failed", exc_info=True)
        if self._on_packet is not None:
            try:
                self._on_packet(peer_id, pkt)
            except Exception:
                logger.debug("guest portal: UI callback failed", exc_info=True)
        return {
            "ok": True,
            "message": {
                "id": message_id,
                "ts": now,
                "sender": GUEST_ACCOUNT_NAME,
                "kind": "text",
                "body": body,
                "channel": chosen["id"],
            },
        }

    async def _room_row(self, server_id: str) -> Dict[str, Any]:
        sid = str(server_id or "")
        rows = await self.db.list_servers()
        for row in rows:
            if isinstance(row, dict) and str(row.get("id") or "") == sid:
                return row
        raise GuestPortalError("no-room", 404)

    def _local_room(self, server_id: str) -> Optional[Dict[str, Any]]:
        hosted = getattr(self.node, "hosted_servers", None)
        if not isinstance(hosted, dict):
            return None
        room = hosted.get(str(server_id))
        return room if isinstance(room, dict) else None

    def _host_peer(self, server_id: str, row: Dict[str, Any]) -> str:
        hosts = getattr(self.node, "server_hosts", None)
        if isinstance(hosts, dict):
            peer_id = str(hosts.get(str(server_id)) or "")
            if peer_id:
                return peer_id
        return str(row.get("host_peer") or "")

    def _room_online(self, server_id: str, row: Dict[str, Any]) -> bool:
        if self._local_room(server_id) is not None:
            return True
        peer_id = self._host_peer(server_id, row)
        peers = getattr(self.node, "peers", None)
        return bool(peer_id and isinstance(peers, dict) and peer_id in peers)

    # ── plumbing ────────────────────────────────────────────────────────────
    def _state(self) -> Dict[str, Any]:
        active = self._server is not None
        port = 0
        if active:
            try:
                port = int(self._server.server_address[1])  # type: ignore[union-attr]
            except Exception:
                port = 0
        token = self._token if active else ""
        url = f"http://{self._lan_ip}:{port}/g/{token}/" if active and token else ""
        return {
            "active": active,
            "url": url,
            "lan_ip": self._lan_ip,
            "port": port,
            "issued": self._issued,
            "expires": self._expires,
            "regenerate_at": self._issued + PORTAL_TTL_SECONDS if self._issued else 0.0,
            "ttl": PORTAL_TTL_SECONDS,
            "max_devices": PORTAL_MAX_DEVICES,
            "devices": [
                {
                    "device_id": str(device.get("device_id") or ""),
                    "name": str(device.get("name") or ""),
                    "platform": str(device.get("platform") or ""),
                    "joined": float(device.get("joined") or 0.0),
                }
                for device in self._devices
            ],
            "error": self._last_error,
        }

    def _emit(self, state: Dict[str, Any]) -> None:
        if self._on_event is None:
            return
        try:
            self._on_event(state)
        except Exception:
            logger.debug("guest portal: state callback failed", exc_info=True)

    def run_async(self, coro) -> Any:
        """Run one coroutine on the network loop from an HTTP worker thread."""
        loop = self._loop
        if loop is None or loop.is_closed():
            raise GuestPortalError("offline", 503)
        future = asyncio.run_coroutine_threadsafe(coro, loop)
        try:
            return future.result(timeout=15.0)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise GuestPortalError("timeout", 504) from exc


# ── HTTP layer ───────────────────────────────────────────────────────────────


class _PortalServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32
    manager: GuestPortalManager


class _PortalHandler(BaseHTTPRequestHandler):
    server_version = "FiNetGuest/1.0"
    sys_version = ""

    @property
    def manager(self) -> GuestPortalManager:
        return self.server.manager  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("guest portal: " + fmt, *args)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._dispatch("POST")

    # ── request routing ─────────────────────────────────────────────────────
    def _dispatch(self, method: str) -> None:
        if not is_lan_address(self.client_address[0]):
            self._json(403, {"ok": False, "error": "lan-only"})
            return
        raw_path = str(self.path or "")
        path, _, query = raw_path.partition("?")
        parts = [part for part in path.split("/") if part]
        if len(parts) < 2 or parts[0] != "g":
            self._json(404, {"ok": False, "error": "not-found"})
            return
        token = parts[1]
        if not hmac.compare_digest(str(self.manager._token or ""), token):
            self._json(404, {"ok": False, "error": "not-found"})
            return
        try:
            if method == "GET" and len(parts) == 2:
                requested = (parse_qs(query).get("lang") or [""])[0]
                lang = requested if requested.upper() in ("RU", "EN") else self.manager.lang
                self._html_page(lang)
                return
            if len(parts) < 4 or parts[2] != "api":
                self._json(404, {"ok": False, "error": "not-found"})
                return
            endpoint = parts[3]
            if method == "POST" and endpoint == "join":
                self._join()
            elif method == "GET" and endpoint == "rooms":
                self._rooms()
            elif method == "GET" and endpoint == "room" and len(parts) >= 5:
                self._room(parts[4])
            elif method == "POST" and endpoint == "send":
                self._send()
            else:
                self._json(404, {"ok": False, "error": "not-found"})
        except GuestPortalError as exc:
            self._json(exc.status, {"ok": False, "error": exc.code})
        except Exception:
            logger.exception("guest portal: request failed")
            self._json(500, {"ok": False, "error": "internal"})

    # ── endpoints ───────────────────────────────────────────────────────────
    def _join(self) -> None:
        body = self._read_json()
        result = self.manager.join_device(
            body.get("name", ""),
            str(self.headers.get("User-Agent") or ""),
            str(body.get("device_id") or ""),
            str(body.get("device_secret") or ""),
        )
        self._json(200, result)

    def _rooms(self) -> None:
        session = self._session()
        result = self.manager.run_async(self.manager.list_rooms(session))
        self._json(200, result)

    def _room(self, server_id: str) -> None:
        session = self._session()
        result = self.manager.run_async(
            self.manager.room_state(session, server_id)
        )
        self._json(200, result)

    def _send(self) -> None:
        session = self._session()
        body = self._read_json()
        result = self.manager.run_async(
            self.manager.send_message(
                session,
                str(body.get("room") or ""),
                str(body.get("channel") or ""),
                body.get("text", ""),
            )
        )
        self._json(200, result)

    def _session(self) -> str:
        header = str(self.headers.get("Authorization") or "")
        if not header.lower().startswith("bearer "):
            raise GuestPortalError("unauthorized", 401)
        return header.split(" ", 1)[1].strip()

    # ── responses ───────────────────────────────────────────────────────────
    def _read_json(self) -> Dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            raise GuestPortalError("bad-body", 400)
        if length <= 0 or length > MAX_BODY_BYTES:
            raise GuestPortalError("bad-body", 413 if length > MAX_BODY_BYTES else 400)
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise GuestPortalError("bad-body", 400) from exc
        if not isinstance(data, dict):
            raise GuestPortalError("bad-body", 400)
        return data

    def _json(self, status: int, payload: Dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _CSP)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _html_page(self, lang: str) -> None:
        if not self.manager._token_active():
            raw = _expired_page(lang)
            status = 410
        else:
            raw = _portal_page(lang)
            status = 200
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", _CSP)
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass


# ── pages ────────────────────────────────────────────────────────────────────

_STRINGS: Dict[str, Dict[str, str]] = {
    "RU": {
        "title": "Fi.Net · Гостевая версия",
        "subtitle": "Серверы и Fields этого компьютера — только в локальной сети",
        "guest": "Гость",
        "join_title": "Подключиться к комнатам",
        "join_hint": "Введите имя устройства. Оно появится у владельца как «имя_Guested».",
        "name_label": "Имя устройства",
        "name_placeholder": "Например, Телефон",
        "join": "Войти как guest_zero",
        "joining": "Подключаемся…",
        "rooms": "Комнаты",
        "servers": "Серверы",
        "fields": "Fields",
        "no_rooms": "Пока нет доступных комнат.",
        "channels": "Каналы",
        "message_placeholder": "Сообщение…",
        "send": "Отправить",
        "sending": "Отправляем…",
        "empty_chat": "В этом канале пока нет сообщений.",
        "expired": "Ссылка истекла. Попросите владельца показать новый QR.",
        "invalid": "Ссылка недействительна.",
        "session_expired": "Сессия завершилась. Откройте QR заново.",
        "full": "К этой ссылке уже подключено 8 устройств.",
        "device_taken": "Это устройство уже подключено под другим именем. Откройте QR заново.",
        "offline": "Комната сейчас не в сети — сообщение не отправлено.",
        "send_failed": "Не удалось отправить сообщение.",
        "joined_as": "Вы вошли как guest_zero",
        "online": "в сети",
        "offline_room": "не в сети",
        "readonly": "Комната не в сети: можно читать историю.",
        "expires": "Ссылка действует",
        "language": "EN",
    },
    "EN": {
        "title": "Fi.Net · Guest Portal",
        "subtitle": "This computer's Servers and Fields — LAN only",
        "guest": "Guest",
        "join_title": "Join the rooms",
        "join_hint": "Choose a device name. The owner will see it as “name_Guested”.",
        "name_label": "Device name",
        "name_placeholder": "For example, Phone",
        "join": "Enter as guest_zero",
        "joining": "Connecting…",
        "rooms": "Rooms",
        "servers": "Servers",
        "fields": "Fields",
        "no_rooms": "No rooms are available yet.",
        "channels": "Channels",
        "message_placeholder": "Message…",
        "send": "Send",
        "sending": "Sending…",
        "empty_chat": "This channel has no messages yet.",
        "expired": "This link has expired. Ask the owner for a new QR.",
        "invalid": "This link is not valid.",
        "session_expired": "The session has ended. Open the QR again.",
        "full": "This link already has 8 devices.",
        "device_taken": "This device is already connected under another name. Open the QR again.",
        "offline": "The room is offline — the message was not sent.",
        "send_failed": "Could not send the message.",
        "joined_as": "You are guest_zero",
        "online": "online",
        "offline_room": "offline",
        "readonly": "The room is offline: history is read-only.",
        "expires": "Link valid",
        "language": "RU",
    },
}


def _portal_page(lang: str) -> bytes:
    strings = _STRINGS.get("EN" if str(lang).upper().startswith("EN") else "RU")
    if strings is None:
        strings = _STRINGS["RU"]
    data = json.dumps(strings, ensure_ascii=False).replace("</", "<\\/")
    page = _PAGE.replace("__STRINGS__", data)
    return page.encode("utf-8")


def _expired_page(lang: str) -> bytes:
    strings = _STRINGS["EN" if str(lang).upper().startswith("EN") else "RU"]
    title = strings["title"]
    text = strings["expired"]
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{title}</title><style>"
        "body{margin:0;min-height:100vh;display:grid;place-items:center;"
        "background:#111316;color:#e8e8ea;font:16px/1.5 system-ui,sans-serif}"
        "main{max-width:420px;padding:32px;text-align:center}"
        "h1{font-size:20px;font-weight:600;margin:0 0 12px}"
        "p{color:#9aa0a8;margin:0}</style></head><body><main>"
        f"<h1>{title}</h1><p>{text}</p></main></body></html>"
    ).encode("utf-8")


_PAGE = r"""<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Fi.Net · Guest</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:#0f1115;color:#e9eaed;font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
button,input{font:inherit}
.hidden{display:none!important}
header{display:flex;align-items:center;gap:12px;padding:14px 18px;border-bottom:1px solid #242832;background:#14171d;position:sticky;top:0;z-index:2}
header h1{font-size:15px;font-weight:650;margin:0;letter-spacing:.2px}
header .sub{color:#8d94a0;font-size:12px;margin-left:2px;flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.badge{font-size:11px;color:#9fe3b0;background:#173322;border:1px solid #26523a;border-radius:999px;padding:3px 9px;white-space:nowrap}
.pill{font-size:11px;color:#c9cdd4;background:#1b1f27;border:1px solid #2b303b;border-radius:999px;padding:3px 9px;white-space:nowrap}
main{display:grid;grid-template-columns:230px minmax(0,1fr);min-height:calc(100vh - 59px)}
aside{border-right:1px solid #242832;padding:14px;overflow:auto}
h2{font-size:11px;text-transform:uppercase;letter-spacing:.12em;color:#7f8794;margin:10px 4px 8px}
.room{width:100%;text-align:left;border:1px solid transparent;background:transparent;color:#d6d9df;border-radius:8px;padding:8px 10px;margin:2px 0;cursor:pointer}
.room:hover{background:#181c24}
.room.active{background:#1b2433;border-color:#2d3d55;color:#fff}
.room .meta{display:block;font-size:11px;color:#7f8794;margin-top:2px}
.chat{display:flex;flex-direction:column;min-height:0}
.chat-head{padding:12px 18px;border-bottom:1px solid #242832;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.chat-head strong{font-size:15px}
.chat-head .state{font-size:11px;color:#8d94a0}
.tabs{display:flex;gap:6px;flex-wrap:wrap}
.tab{border:1px solid #2b303b;background:#171b22;color:#cfd3da;border-radius:999px;padding:5px 10px;cursor:pointer;font-size:12px}
.tab.active{background:#233047;border-color:#38506f;color:#fff}
.tab:disabled{opacity:.45;cursor:not-allowed}
.messages{flex:1;overflow:auto;padding:18px;display:flex;flex-direction:column;gap:10px;min-height:240px}
.msg{max-width:min(720px,92%);background:#171b22;border:1px solid #242832;border-radius:10px;padding:9px 12px}
.msg .who{font-size:11px;color:#93a8c9;margin-bottom:3px}
.msg .time{font-size:10px;color:#6f7784;margin-left:6px}
.msg .body{white-space:pre-wrap;overflow-wrap:anywhere}
.msg .file{font-size:12px;color:#9aa0a8;margin-top:4px}
.empty{margin:auto;color:#767e8a;font-size:13px;text-align:center;padding:30px}
.composer{display:flex;gap:8px;padding:12px 18px;border-top:1px solid #242832;background:#12151b}
.composer input{flex:1;min-width:0;background:#0f1217;border:1px solid #2b303b;border-radius:9px;padding:10px 12px;color:#eceef1;outline:none}
.composer input:focus{border-color:#3b567c}
.composer button{background:#2f6fed;border:0;color:#fff;border-radius:9px;padding:0 18px;cursor:pointer}
.composer button:disabled{opacity:.5;cursor:default}
.note{margin:0 18px 12px;padding:9px 11px;border-radius:8px;font-size:12px;background:#241b12;border:1px solid #4c3a1e;color:#e7c98f}
.center{min-height:100vh;display:grid;place-items:center;padding:24px}
.card{width:min(430px,100%);background:#14171d;border:1px solid #262b35;border-radius:14px;padding:24px}
.card h1{font-size:20px;margin:0 0 6px}
.card p{color:#8d94a0;margin:0 0 18px;font-size:13px}
.card label{display:block;font-size:12px;color:#a8afb9;margin:0 0 6px}
.card input{width:100%;background:#0f1217;border:1px solid #2b303b;border-radius:9px;padding:11px 12px;color:#eceef1;outline:none;margin-bottom:14px}
.card button{width:100%;background:#2f6fed;border:0;color:#fff;border-radius:9px;padding:11px;cursor:pointer}
.card button:disabled{opacity:.55}
.card .err{color:#ff9c9c;font-size:12px;margin:12px 0 0;min-height:17px}
@media (max-width:720px){
  main{grid-template-columns:1fr}
  aside{border-right:0;border-bottom:1px solid #242832;max-height:34vh}
  .messages{padding:12px}
  .composer{padding:10px}
}
</style>
</head>
<body>
<div id="join-view" class="center">
  <form id="join-form" class="card" autocomplete="off">
    <h1 id="join-title"></h1>
    <p id="join-hint"></p>
    <label id="name-label" for="device-name"></label>
    <input id="device-name" maxlength="40" autocomplete="off">
    <button id="join-button" type="submit"></button>
    <div id="join-error" class="err" role="alert"></div>
  </form>
</div>
<div id="app-view" class="hidden">
  <header>
    <h1 id="app-title"></h1>
    <span class="sub" id="app-sub"></span>
    <span class="badge">guest_zero</span>
    <span class="pill" id="expiry"></span>
    <button class="pill" id="lang-toggle" type="button"></button>
  </header>
  <main>
    <aside>
      <h2 id="rooms-title"></h2>
      <div id="rooms"></div>
    </aside>
    <section class="chat">
      <div class="chat-head">
        <strong id="room-title"></strong>
        <span class="state" id="room-state"></span>
        <div class="tabs" id="channels"></div>
      </div>
      <div id="readonly" class="note hidden"></div>
      <div class="messages" id="messages"></div>
      <form class="composer" id="send-form">
        <input id="send-input" maxlength="2000" autocomplete="off">
        <button id="send-button" type="submit"></button>
      </form>
    </section>
  </main>
</div>
<script>
const L = __STRINGS__;
const TOKEN = location.pathname.split('/').filter(Boolean)[1] || '';
const KEY = 'finet_guest_' + TOKEN;
const $ = (id) => document.getElementById(id);
let session = localStorage.getItem(KEY + '_session') || '';
let deviceId = localStorage.getItem(KEY + '_device') || '';
let deviceSecret = localStorage.getItem(KEY + '_secret') || '';
let rooms = [];
let activeRoom = '';
let activeChannel = '';
let expires = 0;

document.documentElement.lang = L.language === 'EN' ? 'ru' : 'en';
function applyText() {
  document.title = L.title;
  $('join-title').textContent = L.join_title;
  $('join-hint').textContent = L.join_hint;
  $('name-label').textContent = L.name_label;
  $('device-name').placeholder = L.name_placeholder;
  $('join-button').textContent = L.join;
  $('app-title').textContent = L.title;
  $('app-sub').textContent = L.subtitle;
  $('rooms-title').textContent = L.rooms;
  $('send-button').textContent = L.send;
  $('send-input').placeholder = L.message_placeholder;
  $('lang-toggle').textContent = L.language;
}
applyText();

function showJoin(message = '') {
  $('join-view').classList.remove('hidden');
  $('app-view').classList.add('hidden');
  $('join-error').textContent = message;
  $('join-button').disabled = false;
  $('join-button').textContent = L.join;
}
function showApp() {
  $('join-view').classList.add('hidden');
  $('app-view').classList.remove('hidden');
}
function failText(error) {
  const key = String(error || '').split(':')[0];
  if (key === 'expired') return L.expired;
  if (key === 'full') return L.full;
  if (key === 'device-taken') return L.device_taken;
  if (key === 'offline') return L.offline;
  if (key === 'unauthorized') return L.session_expired;
  return L.send_failed;
}
async function api(path, options = {}) {
  const headers = Object.assign({'Content-Type': 'application/json'}, options.headers || {});
  if (session) headers.Authorization = 'Bearer ' + session;
  const response = await fetch('/g/' + TOKEN + '/api/' + path, Object.assign({}, options, {headers}));
  let data = {};
  try { data = await response.json(); } catch (e) { data = {}; }
  if (response.status === 401 || response.status === 410) {
    const error = data.error || 'unauthorized';
    localStorage.removeItem(KEY + '_session');
    session = '';
    showJoin(failText(error));
    throw new Error(error);
  }
  if (!response.ok || !data.ok) throw new Error(data.error || 'request-failed');
  return data;
}
async function join(event) {
  if (event) event.preventDefault();
  const button = $('join-button');
  button.disabled = true;
  button.textContent = L.joining;
  try {
    const data = await fetch('/g/' + TOKEN + '/api/join', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({
        name: $('device-name').value,
        device_id: deviceId,
        device_secret: deviceSecret
      })
    }).then(async (response) => {
      const payload = await response.json().catch(() => ({}));
      if (!response.ok || !payload.ok) throw new Error(payload.error || 'join-failed');
      return payload;
    });
    session = data.session;
    deviceId = data.device_id;
    deviceSecret = data.device_secret;
    expires = Number(data.expires || 0);
    localStorage.setItem(KEY + '_session', session);
    localStorage.setItem(KEY + '_device', deviceId);
    localStorage.setItem(KEY + '_secret', deviceSecret);
    showApp();
    await loadRooms();
  } catch (error) {
    const key = String(error.message || '').split(':')[0];
    if (key === 'expired' || key === 'full' || key === 'device-taken') {
      localStorage.removeItem(KEY + '_session');
      localStorage.removeItem(KEY + '_device');
      localStorage.removeItem(KEY + '_secret');
      deviceId = '';
      deviceSecret = '';
    }
    showJoin(failText(error.message));
  }
}
$('join-form').addEventListener('submit', join);

function prefillName() {
  if ($('device-name').value) return;
  const ua = navigator.userAgent || '';
  if (/iphone|ipad/i.test(ua)) $('device-name').value = 'iPhone';
  else if (/android/i.test(ua)) $('device-name').value = 'Android';
  else if (/windows/i.test(ua)) $('device-name').value = 'Windows';
  else if (/macintosh|mac os/i.test(ua)) $('device-name').value = 'Mac';
  else $('device-name').value = 'Browser';
}
prefillName();

function roomButton(room) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'room' + (room.id === activeRoom ? ' active' : '');
  const name = document.createElement('span');
  name.textContent = room.name || room.id;
  button.appendChild(name);
  const meta = document.createElement('span');
  meta.className = 'meta';
  meta.textContent = (room.kind === 'field' ? L.fields : L.servers) + ' · ' + (room.online ? L.online : L.offline_room);
  button.appendChild(meta);
  button.addEventListener('click', () => openRoom(room.id));
  return button;
}
function renderRooms() {
  const box = $('rooms');
  box.textContent = '';
  if (!rooms.length) {
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = L.no_rooms;
    box.appendChild(empty);
    return;
  }
  for (const kind of ['server', 'field']) {
    const group = rooms.filter((room) => room.kind === kind);
    if (!group.length) continue;
    const heading = document.createElement('h2');
    heading.textContent = kind === 'field' ? L.fields : L.servers;
    box.appendChild(heading);
    for (const room of group) box.appendChild(roomButton(room));
  }
}
async function loadRooms() {
  try {
    const data = await api('rooms');
    rooms = Array.isArray(data.rooms) ? data.rooms : [];
    if (data.expires) expires = Number(data.expires);
    if (!rooms.some((room) => room.id === activeRoom)) {
      activeRoom = rooms.length ? rooms[0].id : '';
      activeChannel = '';
    }
    renderRooms();
    if (activeRoom) await loadRoom(activeRoom, false);
  } catch (error) {
    if (String(error.message) !== 'unauthorized' && String(error.message) !== 'expired') {
      showApp();
    }
  }
}
async function openRoom(id) {
  if (id === activeRoom && activeChannel) return;
  activeRoom = id;
  activeChannel = '';
  renderRooms();
  await loadRoom(id, true);
}
async function loadRoom(id, scroll) {
  const data = await api('room/' + encodeURIComponent(id));
  const room = data.room || {};
  if (!activeChannel || !(room.channels || []).some((chan) => chan.id === activeChannel)) {
    activeChannel = room.channels && room.channels.length ? room.channels[0].id : '';
  }
  $('room-title').textContent = room.name || room.id;
  $('room-state').textContent = room.online ? L.online : L.offline_room;
  const chips = $('channels');
  chips.textContent = '';
  for (const chan of room.channels || []) {
    const tab = document.createElement('button');
    tab.type = 'button';
    tab.className = 'tab' + (chan.id === activeChannel ? ' active' : '');
    tab.textContent = '# ' + (chan.name || chan.id);
    tab.disabled = !room.online;
    tab.addEventListener('click', () => { activeChannel = chan.id; activeRoom = room.id; loadRoom(room.id, false); });
    chips.appendChild(tab);
  }
  const readOnly = $('readonly');
  readOnly.textContent = L.readonly;
  readOnly.classList.toggle('hidden', Boolean(room.online));
  $('send-input').disabled = !room.online;
  $('send-button').disabled = !room.online;
  renderMessages(data.messages || [], scroll);
  updateCountdown();
}
function renderMessages(messages, scroll) {
  const box = $('messages');
  box.textContent = '';
  if (!messages.length) {
    const empty = document.createElement('div');
    empty.className = 'empty';
    empty.textContent = L.empty_chat;
    box.appendChild(empty);
    return;
  }
  for (const message of messages) {
    if (activeChannel && message.channel && message.channel !== activeChannel) continue;
    const row = document.createElement('div');
    row.className = 'msg';
    const who = document.createElement('div');
    who.className = 'who';
    who.textContent = message.sender || 'guest_zero';
    if (message.ts) {
      const stamp = document.createElement('span');
      stamp.className = 'time';
      stamp.textContent = new Date(Number(message.ts) * 1000).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'});
      who.appendChild(stamp);
    }
    row.appendChild(who);
    const body = document.createElement('div');
    body.className = 'body';
    body.textContent = message.body || '';
    row.appendChild(body);
    if (message.attachment && message.attachment.name) {
      const file = document.createElement('div');
      file.className = 'file';
      file.textContent = '📎 ' + message.attachment.name;
      row.appendChild(file);
    }
    box.appendChild(row);
  }
  if (scroll) box.scrollTop = box.scrollHeight;
}
$('send-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  const input = $('send-input');
  const text = input.value.trim();
  if (!text || !activeRoom || !activeChannel) return;
  const button = $('send-button');
  button.disabled = true;
  button.textContent = L.sending;
  try {
    await api('send', {
      method: 'POST',
      body: JSON.stringify({room: activeRoom, channel: activeChannel, text})
    });
    input.value = '';
    await loadRoom(activeRoom, true);
  } catch (error) {
    const note = $('readonly');
    note.textContent = failText(error.message);
    note.classList.remove('hidden');
  } finally {
    button.disabled = false;
    button.textContent = L.send;
  }
});

function updateCountdown() {
  const node = $('expiry');
  if (!expires) { node.textContent = ''; return; }
  const left = Math.max(0, Math.floor(expires - Date.now() / 1000));
  if (left <= 0) { node.textContent = L.expired; return; }
  const minutes = String(Math.floor(left / 60)).padStart(2, '0');
  const seconds = String(left % 60).padStart(2, '0');
  node.textContent = L.expires + ' ' + minutes + ':' + seconds;
}
setInterval(updateCountdown, 1000);
setInterval(() => { if (session && activeRoom) loadRoom(activeRoom, false).catch(() => {}); }, 3000);
setInterval(() => { if (session) loadRooms().catch(() => {}); }, 8000);

function switchLang(target) {
  localStorage.setItem('finet_guest_lang', target);
  const url = new URL(location.href);
  url.searchParams.set('lang', target);
  location.replace(url.pathname + url.search);
}
$('lang-toggle').addEventListener('click', () => switchLang(L.language));
const currentLang = L.language === 'EN' ? 'RU' : 'EN';
const wantedLang = localStorage.getItem('finet_guest_lang');
if (wantedLang && wantedLang !== currentLang) switchLang(wantedLang);

if (session) {
  showApp();
  loadRooms().catch(() => showJoin(L.session_expired));
} else {
  showJoin('');
}
</script>
</body>
</html>
"""
