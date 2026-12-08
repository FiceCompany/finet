"""The Fi.Drop engine: one encrypted handover, then the door closes.

A Drop runs entirely on the network thread because every step — dialling the
sender, streaming chunks, hashing a resumed file — is asyncio work.  The class
trades nothing with the GUI but plain dictionaries through four callbacks, so
the Qt layer never has to know how a transfer is made.

Two rules shape the implementation:

* **the receiver drives** — it dials the address from the code and asks for an
  offset, which is what makes a resume after a broken link a single request
  rather than a protocol of its own;
* **a drop is spent exactly once** — after the receiver's hash matches, the
  sender forgets the drop and deletes any temporary folder archive, so replaying
  the code cannot pull the payload a second time.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import shutil
import socket
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from finet.network import netif, webshare
from finet.network.protocols import drop as drop_proto
from finet.network.relay import PROTOCOL_RELAY, RelayPeer

logger = logging.getLogger("finet.drop")

#: A folder is zipped into a temporary archive, so a share has to be cleaned up
#: everywhere that a drop can end.
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_INVALID_NAME_CHARS = '<>:"|?*'

#: Unpacking is the one place a small archive can fill the disk.  A folder
#: drop is a normal ZIP, so its declared content is bounded by a generous
#: ratio to the archive itself (a text tree compresses maybe 10:1, never
#: 200:1) and by an absolute floor for the rare incompressible case.
_ZIP_MAX_ENTRIES = 50_000
_ZIP_MAX_RATIO = 200
_ZIP_MIN_BUDGET = 8 * 1024 ** 3
#: A reception with no progress for this long is a dead session, not a paused
#: download: the sender's offer expires in ten minutes, so six hours is well
#: past any recoverable state.
_STALE_RECEIVE = 6 * 3600

#: A drop can be shared and received by the same instance — someone testing the
#: feature alone, or moving a file between two folders on one machine.  Dialling
#: our own address is rejected by the handshake (a peer may not be ourselves), so
#: such a drop is handed over in process through these two loopback peer ids
#: instead of a socket.  They never appear on the wire.
_LOCAL_SENDER = "finet-drop:local-sender"
_LOCAL_RECEIVER = "finet-drop:local-receiver"


def _safe_name(name: str, fallback: str) -> str:
    """A file name that is safe on Windows, macOS and Linux alike."""
    base = str(name or "").replace("\\", "/").split("/")[-1].strip()
    base = "".join(ch for ch in base if ch not in _INVALID_NAME_CHARS and ord(ch) >= 32)
    base = base.strip(" .")
    if not base:
        base = fallback
    if base.split(".", 1)[0].upper() in _RESERVED_NAMES:
        base = "_" + base
    return base[: drop_proto.MAX_NAME_CHARS]


def _unique_path(directory: Path, name: str) -> Path:
    candidate = Path(directory) / name
    if not candidate.exists():
        return candidate
    stem, suffix = candidate.stem, candidate.suffix
    for counter in range(1, 1000):
        candidate = Path(directory) / f"{stem} ({counter}){suffix}"
        if not candidate.exists():
            return candidate
    return Path(directory) / f"{stem}-{int(time.time())}{suffix}"


def _hash_prefix(path: Path, length: int) -> Any:
    """A SHA-256 state over the first ``length`` bytes of a partial file."""
    digest = hashlib.sha256()
    remaining = max(0, int(length))
    with open(path, "rb") as handle:
        while remaining > 0:
            data = handle.read(min(1024 * 1024, remaining))
            if not data:
                break
            digest.update(data)
            remaining -= len(data)
    return digest


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _zip_folder(src: Path) -> Tuple[Path, Path]:
    """Archive a folder for transport; returns ``(zip_path, temp_dir)``."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="finet-drop-"))
    archive = shutil.make_archive(
        str(tmp_dir / src.name), "zip", root_dir=str(src.parent), base_dir=src.name
    )
    return Path(archive), tmp_dir


def _extract_zip(zip_path: Path, dest: Path, folder: str) -> Path:
    """Unpack into ``dest/folder`` without ever leaving ``dest`` or filling it.

    A folder drop is a normal ZIP, but the archive arrives from the network:
    a crafted central directory can claim terabytes, contain a million
    entries, or expand a few KiB into a disk-filling bomb.  Every entry is
    therefore checked against a budget derived from the archive size, the
    actual bytes written are counted too (a header can lie), and a failed
    unpack removes the half-written root instead of leaving debris.
    """
    root = _unique_path(dest, _safe_name(folder, "drop"))
    root.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path) as archive:
            infos = archive.infolist()
            if len(infos) > _ZIP_MAX_ENTRIES:
                raise ValueError("drop_too_big")
            try:
                packed = max(1, int(zip_path.stat().st_size))
            except OSError:
                packed = 1
            budget = max(_ZIP_MIN_BUDGET, packed * _ZIP_MAX_RATIO)
            entries = []
            declared = 0
            for info in infos:
                size = int(info.file_size or 0)
                if size < 0:
                    raise ValueError("drop_too_big")
                declared += size
                if declared > budget:
                    raise ValueError("drop_too_big")
                rel = info.filename.replace("\\", "/").lstrip("/")
                parts = [part for part in rel.split("/") if part not in ("", ".")]
                if not parts or ".." in parts or any(":" in part for part in parts):
                    continue
                entries.append((info, parts, size))
            try:
                if declared and declared > shutil.disk_usage(root).free:
                    raise ValueError("drop_too_big")
            except OSError:
                pass
            # Our archives carry the folder itself as the top entry, and the
            # destination root already has that name; stripping it avoids
            # ``dest/project/project/...``.  Comparing the *sanitised* top name
            # covers long names that were truncated when the root was made.
            tops = {parts[0] for _info, parts, _size in entries}
            raw_top = _safe_name(
                str(folder or "").replace("\\", "/").split("/")[-1], ""
            )
            strip = None
            if len(tops) == 1 and any(len(parts) >= 2 for _i, parts, _s in entries):
                top = next(iter(tops))
                if _safe_name(top, "") in (root.name, raw_top):
                    strip = top
            written_total = 0
            for info, parts, declared_size in entries:
                if strip is not None and parts[0] == strip:
                    parts = parts[1:]
                if not parts:
                    continue
                target = root.joinpath(*parts)
                try:
                    target.relative_to(root)
                except ValueError:
                    continue
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                written = 0
                with archive.open(info) as source, open(target, "wb") as sink:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        written_total += len(chunk)
                        if written > declared_size or written_total > budget:
                            raise ValueError("drop_too_big")
                        sink.write(chunk)
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return root


def _default_route_host() -> str:
    """The IPv4 address the default route uses, or "".

    A UDP socket to a public address tells us which local address the OS would
    source from; nothing is sent, because ``connect`` on UDP only picks the
    route.  That address is the one another device on the same network can
    reach, which is exactly what the QR should contain.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        host = str(sock.getsockname()[0] or "")
    except OSError:
        return ""
    finally:
        sock.close()
    return host if host and not host.startswith("127.") else ""


class DropManager:
    #: A dial to one of the addresses in the code.  Short on purpose: several
    #: addresses are tried at once, and a wrong one fails to connect instead
    #: of holding the receive screen for eight seconds each.
    CONNECT_TIMEOUT = 5.0
    #: How long the receiver waits for the sender's metadata packet.
    META_TIMEOUT = 20.0
    #: How long it waits for the sender to confirm the hash.
    CONFIRM_TIMEOUT = 30.0
    #: Housekeeping cadence.
    EXPIRE_TICK = 15.0
    #: A generous ceiling on concurrent invitations, so a scripted client
    #: cannot fill the process with active drops.
    MAX_OFFERS = 16

    def __init__(
        self,
        node,
        account,
        on_shared: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_done: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_error: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        self.node = node
        self.account = account
        self._on_shared = on_shared
        self._on_progress = on_progress
        self._on_done = on_done
        self._on_error = on_error
        #: drop id -> outgoing offer (sender side).
        self.outgoing: Dict[str, Dict[str, Any]] = {}
        #: drop id -> active reception (receiver side).
        self.incoming: Dict[str, Dict[str, Any]] = {}
        self._tasks: set[asyncio.Task] = set()
        self._expiry_task: Optional[asyncio.Task] = None
        self._out_locks: Dict[str, asyncio.Lock] = {}
        self._web: Optional[webshare.WebShare] = None
        self._shared_info: Dict[str, Dict[str, Any]] = {}
        #: One background thread offers the firewall prompt for a whole run
        #: of the manager; a second share while it works reuses it.
        self._fw_lock = threading.Lock()
        self._fw_thread: Optional[threading.Thread] = None
        self._fw_starts = 0
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    # ── lifecycle ───────────────────────────────────────────────────────────
    def start(self) -> None:
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        if self._expiry_task is None:
            self._expiry_task = asyncio.create_task(self._expire_loop())

    def _auto_firewall(self) -> None:
        with self._fw_lock:
            if self._fw_thread is not None:
                return
            if self._web is not None and self._web.firewall_ok:
                return
            thread = threading.Thread(
                target=self._firewall_worker, name="finet-drop-firewall", daemon=True
            )
            self._fw_thread = thread
            self._fw_starts += 1
        thread.start()

    def _firewall_worker(self) -> None:
        try:
            web = self._web
            if web is None:
                return
            ok = False
            try:
                ok = bool(web.allow_inbound())
            except Exception:  # noqa: BLE001 - a declined prompt is not a crash
                logger.debug("drop: automatic firewall allow failed", exc_info=True)
            if not ok:
                return
            def _apply_fw() -> None:
                for info in list(self._shared_info.values()):
                    if info.get("url") and not info.get("fw_ok"):
                        info["fw_ok"] = True
                        emit = getattr(self, "_emit_shared", None)
                        if emit is not None:
                            emit(dict(info))

            loop = getattr(self, "_loop", None)
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(_apply_fw)
            else:
                _apply_fw()
        finally:
            # Leaving the finished thread in the latch meant the automatic
            # prompt ran once per process: every later share, and every retry
            # after a crashed worker, silently skipped it.
            with self._fw_lock:
                if self._fw_thread is threading.current_thread():
                    self._fw_thread = None

    async def stop(self) -> None:
        thread = None
        with self._fw_lock:
            thread, self._fw_thread = self._fw_thread, None
        if thread is not None:
            # The prompt belongs to this run of the share; leaving a dropped
            # thread would let an old UAC pop up after everything is closed.
            thread.join(timeout=1.0)
        if self._web is not None:
            # WebShare.stop waits for the HTTP server thread and a router
            # unmap; joining that on the event loop froze the whole mesh for
            # the duration of the shutdown.
            try:
                await asyncio.to_thread(self._web.stop)
            except Exception:  # noqa: BLE001 - closing is best-effort
                logger.debug("drop: web share shutdown failed", exc_info=True)
        for inc in list(self.incoming.values()):
            self._shutdown_incoming(inc)
        for out in list(self.outgoing.values()):
            self._cleanup_temp(out)
        self.outgoing.clear()
        self._out_locks.clear()
        if self._expiry_task:
            self._expiry_task.cancel()
            self._expiry_task = None
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        self._tasks.clear()

    def _track(self, task: asyncio.Task) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _spawn(self, coro) -> None:
        try:
            self._track(asyncio.create_task(coro))
        except RuntimeError:
            # No loop means the coroutine will never run; close it so Python
            # does not warn about an un-awaited coroutine and leak its frame.
            close = getattr(coro, "close", None)
            if close is not None:
                close()
            logger.debug("drop task could not start: the loop is closed")

    def _out_lock(self, drop_id: str) -> asyncio.Lock:
        lock = self._out_locks.get(drop_id)
        if lock is None:
            lock = self._out_locks[drop_id] = asyncio.Lock()
        return lock

    # ── callbacks to the GUI ────────────────────────────────────────────────
    def _emit(self, callback, payload: Dict[str, Any]) -> None:
        if callback is None:
            return
        try:
            callback(payload)
        except Exception:
            logger.debug("drop callback failed", exc_info=True)

    def _emit_shared(self, payload: Dict[str, Any]) -> None:
        self._emit(self._on_shared, payload)

    def _emit_progress(
        self,
        drop_id: str,
        direction: str,
        name: str,
        kind: str,
        transferred: int,
        total: int,
        state: str,
        message: str = "",
        transport: str = "",
        speed_bps: float = 0.0,
    ) -> None:
        self._emit(
            self._on_progress,
            {
                "drop_id": str(drop_id),
                "direction": direction,
                "name": name,
                "kind": kind,
                "transferred": int(transferred),
                "total": int(total),
                "state": state,
                "message": message,
                "transport": str(transport or ""),
                "speed_bps": float(speed_bps or 0.0),
            },
        )

    def _emit_done(self, payload: Dict[str, Any]) -> None:
        self._emit(self._on_done, payload)

    def _emit_error(self, drop_id: str, direction: str, code: str, name: str = "") -> None:
        self._emit(
            self._on_error,
            {
                "drop_id": str(drop_id),
                "direction": direction,
                "name": name,
                "code": code,
                "message": code,
            },
        )

    # ── sharing (sender) ────────────────────────────────────────────────────
    async def share_path(self, path: str) -> Optional[Dict[str, Any]]:
        raw = str(path or "").strip()
        src = Path(raw).expanduser() if raw else Path("")
        if not raw or not src.exists():
            self._emit_error("", "send", "drop_bad_path", src.name)
            return None
        kind = "d" if src.is_dir() else "f"
        tmp_dir: Optional[Path] = None
        folder = ""
        try:
            if kind == "d":
                self._emit_progress("", "send", src.name, kind, 0, 0, "preparing")
                archive, tmp_dir = await asyncio.to_thread(_zip_folder, src)
                file_path = archive
                folder = src.name
                name = src.name
            else:
                file_path = src
                name = src.name
        except Exception:
            logger.exception("drop: cannot prepare %s", raw)
            self._emit_error("", "send", "drop_prepare_failed", src.name)
            return None
        tmp_text = str(tmp_dir) if tmp_dir is not None else ""
        try:
            size = file_path.stat().st_size
        except Exception:
            size = 0
        if size <= 0:
            self._emit_error("", "send", "drop_empty", name)
            self._cleanup_temp({"tmp_dir": tmp_text})
            return None
        try:
            digest = await asyncio.to_thread(_sha256_file, file_path)
        except Exception:
            logger.exception("drop: cannot hash %s", file_path)
            self._emit_error("", "send", "drop_prepare_failed", name)
            self._cleanup_temp({"tmp_dir": tmp_text})
            return None
        return self._register(
            path=str(file_path),
            name=name,
            kind=kind,
            size=size,
            digest=digest,
            tmp_dir=tmp_text,
            folder=folder,
        )

    async def share_text(self, text: str, name: str = "") -> Optional[Dict[str, Any]]:
        data = str(text or "").encode("utf-8")
        if not str(text or "").strip():
            self._emit_error("", "send", "drop_empty")
            return None
        if len(data) > drop_proto.MAX_TEXT_BYTES:
            self._emit_error("", "send", "drop_text_too_big")
            return None
        title = _safe_name(
            name or f"text-{time.strftime('%Y%m%d-%H%M%S')}.txt", "text.txt"
        )
        if not title.lower().endswith(".txt"):
            title += ".txt"
        return self._register(
            path="",
            name=title,
            kind="x",
            size=len(data),
            digest=drop_proto.sha256_hex(data),
            tmp_dir="",
            folder="",
            text=str(text),
        )

    def _classify_transport(self, peer_id: str) -> str:
        if peer_id in (_LOCAL_SENDER, _LOCAL_RECEIVER):
            return "local"
        if str(peer_id or "").startswith("relay:"):
            return "relay"
        peers = getattr(self.node, "peers", None) or {}
        peer = peers.get(peer_id)
        if peer is None:
            for candidate in peers.values():
                if str(getattr(candidate, "peer_id", "")) == str(peer_id):
                    peer = candidate
                    break
        if peer is None:
            return "p2p"
        if isinstance(peer, RelayPeer) or getattr(peer, "mode", "") == "relay":
            return "relay"
        host = str(getattr(peer, "host", "") or "").strip()
        if not host:
            writer = getattr(peer, "writer", None)
            if writer is not None:
                try:
                    info = writer.get_extra_info("peername")
                    if isinstance(info, (tuple, list)) and info:
                        host = str(info[0] or "")
                except Exception:
                    host = ""
        if host and self._endpoint_rank([host, 0]) in (0, 1):
            return "lan"
        return "p2p"

    @staticmethod
    def _update_speed(state: Dict[str, Any], transferred: int) -> float:
        now = time.monotonic()
        last_ts = float(state.get("speed_last_ts") or now)
        last_bytes = int(state.get("speed_last_bytes") or 0)
        dt = now - last_ts
        if dt >= 0.25 and transferred >= last_bytes:
            inst = (transferred - last_bytes) / dt
            prev = float(state.get("speed_bps") or 0.0)
            speed = (0.4 * inst + 0.6 * prev) if prev > 0.0 else inst
            state["speed_bps"] = speed
            state["speed_last_ts"] = now
            state["speed_last_bytes"] = transferred
        elif "speed_last_ts" not in state:
            state["speed_last_ts"] = now
            state["speed_last_bytes"] = transferred
        return float(state.get("speed_bps") or 0.0)

    def _relay_hint(self) -> Tuple[str, List[List[Any]]]:
        """Our active relay nID and dialable TCP endpoints for WAN drop codes."""
        node = self.node
        relay_nid = str(getattr(node, "relay_nid", "") or "")
        raw_addrs: List[Tuple[str, int]] = []

        def add_pair(host: Any, port: Any) -> None:
            h = str(host or "").strip()
            try:
                p = int(port or 0)
            except (TypeError, ValueError):
                p = 0
            if h and 1 <= p <= 65535:
                pair = (h, p)
                if pair not in raw_addrs:
                    raw_addrs.append(pair)

        def add_addr_str(addr: Any) -> None:
            text = str(addr or "").strip()
            if not text:
                return
            parser = getattr(node, "_parse_tcp_addr", None)
            if callable(parser):
                try:
                    h, p = parser(text)
                    add_pair(h, p)
                    return
                except Exception:
                    pass
            cleaned = text.replace("tcp://", "").strip()
            if cleaned.startswith("[") and "]" in cleaned:
                h, _, tail = cleaned[1:].partition("]")
                add_pair(h, tail.lstrip(":"))
            elif ":" in cleaned:
                h, _, p = cleaned.rpartition(":")
                add_pair(h, p)

        relay_conn = getattr(node, "_relay_conn", None)
        if relay_conn is not None and getattr(relay_conn, "alive", True):
            port = getattr(relay_conn, "listen_port", 0) or getattr(relay_conn, "port", 0)
            host = getattr(relay_conn, "host", "")
            if (not host or not port) and getattr(relay_conn, "writer", None) is not None:
                try:
                    peername = relay_conn.writer.get_extra_info("peername")
                    if isinstance(peername, (tuple, list)) and len(peername) >= 2:
                        host = host or peername[0]
                        port = port or peername[1]
                except Exception:
                    pass
            add_pair(host, port)

        dht = getattr(node, "dht", None)
        if relay_nid and dht is not None and callable(getattr(dht, "get", None)):
            try:
                rec = dht.get(f"/finet/relay/{relay_nid}") or {}
                for addr in rec.get("addrs") or []:
                    add_addr_str(addr)
            except Exception:
                pass

        own_server = str(getattr(node, "own_server", "") or "").strip()
        if own_server:
            add_addr_str(own_server)

        # Put publicly routable relay addresses before private/loopback ones,
        # while still keeping loopback/LAN hints for local relay tests.
        ranked = sorted(
            raw_addrs,
            key=lambda pair: (0 if self._endpoint_rank(list(pair)) == 2 else 1, self._endpoint_rank(list(pair))),
        )
        return relay_nid, drop_proto.normalise_hosts([[h, p] for h, p in ranked])[:4]

    def _rebuild_offer_code(self, offer: Dict[str, Any]) -> str:
        return drop_proto.build_code(
            offer["drop_id"],
            offer["key"],
            offer.get("hosts") or [],
            offer["name"],
            offer["kind"],
            offer["size"],
            offer["expires"],
            nid=str(getattr(self.account, "nid", "") or ""),
            web=str(offer.get("web_token") or ""),
            web_port=int(offer.get("web_port") or 0),
            cert_fp=str(getattr(self._web, "cert_fp", "") or "") if self._web else "",
            digest=str(offer.get("hash") or ""),
            relay_nid=str(offer.get("relay_nid") or ""),
            relay_addrs=offer.get("relay_addrs") or [],
        )

    async def _ensure_sender_relay(self, drop_id: str) -> None:
        ensure = getattr(self.node, "ensure_relay", None)
        if not callable(ensure):
            return
        try:
            ok = await ensure()
        except Exception:
            return
        if not ok:
            return
        offer = self.outgoing.get(drop_id)
        info = self._shared_info.get(drop_id)
        if offer is None or offer.get("consumed") or info is None:
            return
        relay_nid, relay_addrs = self._relay_hint()
        if not relay_nid and not relay_addrs:
            return
        offer["relay_nid"] = relay_nid
        offer["relay_addrs"] = relay_addrs
        code = self._rebuild_offer_code(offer)
        info["code"] = code
        info["link"] = drop_proto.make_link(code)
        self._emit_shared(dict(info))

    def _register(
        self,
        *,
        path: str,
        name: str,
        kind: str,
        size: int,
        digest: str,
        tmp_dir: str,
        folder: str,
        text: str = "",
    ) -> Optional[Dict[str, Any]]:
        if len(self.outgoing) >= self.MAX_OFFERS:
            self._emit_error("", "send", "drop_too_many", name)
            self._cleanup_temp({"tmp_dir": tmp_dir})
            return None
        hosts = self._endpoints()
        if not hosts:
            self._emit_error("", "send", "drop_no_endpoints", name)
            self._cleanup_temp({"tmp_dir": tmp_dir})
            return None
        drop_id = drop_proto.generate_drop_id()
        key = drop_proto.generate_drop_key()
        expires = time.time() + drop_proto.DROP_TTL
        relay_nid, relay_addrs = self._relay_hint()
        offer = {
            "drop_id": drop_id,
            "key": key,
            "path": path,
            "name": name,
            "kind": kind,
            "size": int(size),
            "hash": digest,
            "expires": expires,
            "tmp_dir": tmp_dir,
            "folder": folder,
            "text": text,
            "hosts": hosts,
            "relay_nid": relay_nid,
            "relay_addrs": relay_addrs,
            "web_port": 0,
            "recipient": "",
            "stream_id": "",
            "stream_task": None,
            "consumed": False,
            "created": time.time(),
        }
        self.outgoing[drop_id] = offer
        url = ""
        try:
            if self._web is None:
                self._web = webshare.WebShare(self)
            url = self._web.publish(offer, self._web_host())
        except Exception:
            logger.debug("drop: web share unavailable", exc_info=True)
        offer["web_port"] = int(getattr(self._web, "web_port", 0) or 0) if self._web else 0
        # Built *after* the web publish so the code can carry the one-time web
        # token, the pinned TLS fingerprint, the payload hash and our active
        # relay hint: a receiver then verifies the channel and reaches us even
        # across symmetric NATs.
        code = self._rebuild_offer_code(offer)
        wan_url = ""
        if url and self._web is not None:
            wan_url = self._web.wan_url_for(str(offer.get("web_token") or ""))
            if not wan_url:
                stun = str(
                    (getattr(self.node, "stun_mapping", None) or {}).get("address") or ""
                )
                self._web.start_wan(
                    stun,
                    lambda base: self._wan_ready(drop_id, base),
                    lambda: self._wan_failed(drop_id),
                )
        info = {
            "drop_id": drop_id,
            "code": code,
            # Kept for callers that still read ``link``; the UI shows the bare
            # code because no operating system opens ``finet:`` URLs.
            "link": drop_proto.make_link(code),
            "url": url,
            "name": name,
            "kind": kind,
            "size": int(size),
            "expires": expires,
            "hosts": len(hosts),
            "wan_url": wan_url,
            # True once mapped, None while the router has not answered yet,
            # False when it refused or no gateway speaks UPnP/NAT-PMP.
            "wan_ok": True if wan_url else None,
            # Windows blocks inbound connections to an unauthorised port, which
            # is the difference between "opens on this PC" and "opens on the
            # phone".  The UI shows a button when this is False.
            "fw_ok": bool(getattr(self._web, "firewall_ok", False)) if url else False,
            # The advertised address answered our own request.  False means the
            # link points somewhere the share is not, and no firewall work will
            # fix that.
            "local_ok": bool(getattr(self._web, "address_ok", True)) if url else False,
            # The share's TLS certificate fingerprint, so the app can show what
            # the phone's warning page should say before anyone clicks through.
            "cert_fp": str(getattr(self._web, "cert_fp", "") or "") if url else "",
        }
        self._shared_info[drop_id] = info
        self._emit_shared(info)
        if url:
            # The advertised LAN address must answer, or the QR points at an
            # interface the share is not on.  Probe off the event loop: the
            # check has its own network timeout and used to stall every
            # transfer for up to 1.5 s inside ``publish``.
            self._spawn(self._probe_web_address(drop_id, url))
        if url and not info["fw_ok"]:
            # The one elevated prompt that makes the link open on *other*
            # devices — offered here, once, rather than hoped for behind a
            # button.  It runs in a thread: a netsh call with elevation takes
            # seconds to a minute, and the network thread must not wait.
            self._auto_firewall()
        is_reachable = getattr(self.node, "is_reachable", None)
        if not relay_nid and callable(is_reachable) and not is_reachable():
            self._spawn(self._ensure_sender_relay(drop_id))
        self._emit_progress(drop_id, "send", name, kind, 0, size, "ready")
        return info

    @staticmethod
    def _endpoint_rank(pair: List[Any]) -> int:
        """Loopback, then LAN, then public IPv4, then IPv6.

        A receiver on the same machine reaches 127.0.0.1 instantly, one on the
        same Wi-Fi needs the private address, and a public address only works
        when the router forwards the port.  The order matters because the code
        carries a bounded number of hosts — without it the loopback entry could
        be cut off by the limit and a local transfer would fail.
        """
        host = str(pair[0] or "")
        if host in ("127.0.0.1", "::1"):
            return 0
        if host.startswith("fe80:"):
            return 4
        if ":" in host:
            return 3
        parts = host.split(".")
        try:
            numbers = [int(part) for part in parts]
        except ValueError:
            return 3
        if len(numbers) != 4:
            return 3
        if (
            numbers[0] == 10
            or (numbers[0] == 192 and numbers[1] == 168)
            or (numbers[0] == 172 and 16 <= numbers[1] <= 31)
            or numbers[0] == 169 and numbers[1] == 254
        ):
            return 1
        return 2

    def _endpoints(self) -> List[List[Any]]:
        """TCP addresses a receiver may dial, closest network first.

        UDP mappings are deliberately excluded: the drop transport is TCP, so
        a ``udp://`` endpoint would only burn the whole connect timeout before
        the receiver reached the address that actually listens.
        """
        try:
            pairs = list(self.node._own_tcp_endpoints())
        except Exception:
            pairs = []
        if not pairs:
            # A node without the newer helper still advertises its IPs; keep
            # working, but never turn a UDP mapping into a TCP dial.
            try:
                pairs = [
                    pair for pair in self.node._own_endpoints()
                    if str(pair[0] or "").strip()
                ]
            except Exception:
                pairs = []
        ranked = sorted(
            (pair for pair in pairs if len(pair) >= 2),
            # Equal address ranks (several 192.168.* interfaces at once) are
            # broken by *reachability*: a phone on the real Wi-Fi card must not
            # be sent to a VMware host-only switch just because the virtual
            # adapter enumerated first.
            key=lambda pair: (self._endpoint_rank(pair), netif.rank_of(str(pair[0] or ""))),
        )
        # The forwarded public endpoint is the only entry a receiver on another
        # network can dial, so it must not be the one the host cap throws away:
        # it is placed right after the LAN block, before IPv6 and loopback.
        public = self._public_endpoint()
        if public is not None:
            ranked = [pair for pair in ranked if tuple(pair[:2]) != public]
            insert_at = sum(1 for pair in ranked if self._endpoint_rank(pair) <= 1)
            ranked.insert(insert_at, public)
        return drop_proto.normalise_hosts(
            [{"host": host, "port": port} for host, port in ranked]
        )

    def _public_endpoint(self) -> Optional[Tuple[str, int]]:
        """Our forwarded TCP address, when STUN or the router told us one.

        ``announced_port`` already accounts for a router that mapped the port to
        a different external number; STUN supplies the public address.  Without
        a STUN answer there is no host to put in the code and the LAN entries
        are all a code can honestly carry.
        """
        try:
            mapping = getattr(self.node, "stun_mapping", None) or {}
            host = str(mapping.get("address") or "").strip()
        except Exception:
            return None
        if not host:
            return None
        try:
            port = int(self.node.announced_port())
        except Exception:
            port = int(getattr(self.node, "port", 0) or 0)
        if not 1 <= port <= 65535:
            return None
        return (host, port)

    # ── web handover (phone browser) ────────────────────────────────────────
    def _web_hosts(self) -> List[str]:
        """Every IPv4 this machine owns, best QR candidate first.

        The advertised endpoint list carries one local address (the default
        route), and that route is often owned by a virtual adapter — Hyper-V,
        WSL, Docker, a VPN — whose address only this machine can reach.  So
        every interface is a candidate, and the adapter each address belongs
        to decides the order: a physical Ethernet/Wi-Fi card first (that is the
        address a phone on the same network needs), then a card without a
        gateway, then an address the OS cannot classify, then VPN tunnels, then
        VM/host-only switches, with loopback the last resort.  The default
        route is only a tie-breaker inside its own band: putting it first is
        how the QR ends up on a WSL or Hyper-V switch.
        """
        hosts: List[str] = []
        preferred = _default_route_host()
        if preferred:
            hosts.append(preferred)
        for pair in self._endpoints():
            host = str(pair[0] or "")
            if ":" not in host and host not in hosts:
                hosts.append(host)
        try:
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
                host = str(info[4][0])
                if host not in hosts:
                    hosts.append(host)
        except OSError:
            pass

        def key(host: str) -> Tuple[int, int, int]:
            rank = self._endpoint_rank([host, 0])
            band = {1: 0, 2: 1, 0: 2}.get(rank, 3)
            numbers = [int(part) for part in host.split(".") if part.isdigit()]
            if len(numbers) == 4 and numbers[0] == 192 and numbers[1] == 168:
                sub = 0
            elif len(numbers) == 4 and numbers[0] == 10:
                sub = 1
            elif len(numbers) == 4 and numbers[0] == 172 and 16 <= numbers[1] <= 31:
                sub = 2
            else:
                sub = 3
            # The default-route address only breaks ties inside its own band:
            # on a machine running WSL or Hyper-V the *default route itself*
            # belongs to a virtual switch (172.16/12), and putting that first
            # is how the QR ends up pointing at an address only this PC can
            # reach.  The adapter tier comes first for the same reason: a
            # VMware VMnet address must never outrank the real LAN card.
            return (
                netif.rank_of(host),
                band,
                sub,
                0 if host == preferred else 1,
                hosts.index(host),
            )

        return sorted(hosts, key=key)

    def _web_host(self) -> str:
        """The IPv4 address to put in the QR: LAN first, public as a fallback.

        Loopback only helps a browser on this same machine, so it is the last
        resort; IPv6 is skipped because phone cameras and routers handle the
        bracketed form inconsistently.
        """
        hosts = self._web_hosts()
        return hosts[0] if hosts else ""

    def _web_revoke(self, drop_id: str, state: str) -> None:
        self._shared_info.pop(str(drop_id or ""), None)
        if self._web is not None:
            try:
                self._web.revoke(drop_id, state)
            except Exception:
                logger.debug("drop: web revoke failed", exc_info=True)

    def allow_web_inbound(self, drop_id: str) -> bool:
        """Let other devices reach the share port (may raise one UAC prompt)."""
        web = self._web
        if web is None:
            return False
        try:
            ok = bool(web.allow_inbound())
        except Exception:  # noqa: BLE001 - a refused prompt is not an error
            logger.debug("drop: allowing inbound connections failed", exc_info=True)
            ok = False
        def _apply_fw() -> None:
            info = self._shared_info.get(drop_id)
            if info is not None and ok:
                info["fw_ok"] = True
                emit = getattr(self, "_emit_shared", None)
                if emit is not None:
                    emit(dict(info))

        if ok:
            loop = getattr(self, "_loop", None)
            if loop is not None and not loop.is_closed():
                loop.call_soon_threadsafe(_apply_fw)
            else:
                _apply_fw()
        return ok

    async def _probe_web_address(self, drop_id: str, url: str) -> None:
        web = self._web
        if web is None:
            return
        try:
            ok = await asyncio.to_thread(web.probe_own_url, url)
        except Exception:  # noqa: BLE001 - a failed check is just a False
            logger.debug("drop: own-URL probe failed", exc_info=True)
            ok = False
        info = self._shared_info.get(drop_id)
        if info is None or str(info.get("url") or "") != url:
            return
        if bool(info.get("local_ok")) == bool(ok):
            return
        info["local_ok"] = bool(ok)
        self._emit_shared(dict(info))

    def _wan_ready(self, drop_id: str, base: str) -> None:
        """The router forwarded the port: republish the share with a WAN link."""
        def apply() -> None:
            info = self._shared_info.get(drop_id)
            offer = self.outgoing.get(drop_id)
            token = str((offer or {}).get("web_token") or "")
            if not info or not token or not base:
                return
            info["wan_url"] = f"{base}/s/{token}"
            info["wan_ok"] = True
            try:
                parsed = urlsplit(base)
                if parsed.hostname and parsed.port and offer is not None and not offer.get("consumed"):
                    wan_pair = [str(parsed.hostname), int(parsed.port)]
                    hosts = list(offer.get("hosts") or [])
                    if wan_pair not in hosts:
                        hosts.append(wan_pair)
                    offer["hosts"] = hosts
                    offer["web_port"] = int(parsed.port)
                    code = self._rebuild_offer_code(offer)
                    info["code"] = code
                    info["link"] = drop_proto.make_link(code)
            except Exception:
                logger.debug("drop wan: code refresh failed", exc_info=True)
            self._emit_shared(dict(info))

        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(apply)
        else:
            apply()

    def _wan_failed(self, drop_id: str) -> None:
        """No router mapping: say so once, instead of leaving a silent gap."""
        def apply() -> None:
            info = self._shared_info.get(drop_id)
            if not info or drop_id not in self.outgoing:
                # The share was cancelled or spent while the router was
                # still silent: a late "LAN-only" note would contradict the
                # panel that already moved on.
                return
            if info.get("wan_url") or info.get("wan_ok") is False:
                return
            info["wan_ok"] = False
            self._emit_shared(dict(info))

        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(apply)
        else:
            apply()

    async def _web_delivered(self, drop_id: str) -> None:
        """Spend an offer whose bytes a browser has fully downloaded."""
        async with self._out_lock(drop_id):
            offer = self.outgoing.get(drop_id)
            if offer is None or offer.get("consumed"):
                return
            offer["consumed"] = True
            await self._stop_stream(offer)
            self.outgoing.pop(drop_id, None)
            self._out_locks.pop(drop_id, None)
            self._cleanup_temp(offer)
            self._web_revoke(drop_id, "used")
            self._emit_progress(
                drop_id, "send", offer["name"], offer["kind"], offer["size"], offer["size"], "done"
            )
            self._emit_done(
                {
                    "drop_id": drop_id,
                    "direction": "send",
                    "name": offer["name"],
                    "kind": offer["kind"],
                    "size": offer["size"],
                    "path": offer["path"],
                    "text": offer.get("text") or "",
                }
            )

    # ── receiver ────────────────────────────────────────────────────────────
    async def accept(self, code_text: str, dest_dir: str) -> Optional[Dict[str, Any]]:
        try:
            record = drop_proto.parse_code(code_text)
        except ValueError as exc:
            self._emit_error("", "receive", str(exc) or "drop_bad_code")
            return None
        drop_id = record["drop_id"]
        name = _safe_name(record["name"], "drop.bin")
        if drop_id in self.incoming:
            self._emit_error(drop_id, "receive", "drop_busy", name)
            return None
        if len(self.incoming) >= self.MAX_OFFERS:
            self._emit_error(drop_id, "receive", "drop_too_many", name)
            return None
        if drop_proto.expired(record):
            self._emit_error(drop_id, "receive", "drop_expired", name)
            return None
        destination = str(dest_dir or "").strip()
        if not destination:
            self._emit_error(drop_id, "receive", "drop_no_dest", name)
            return None
        dest = Path(destination).expanduser()
        try:
            dest.mkdir(parents=True, exist_ok=True)
        except Exception:
            logger.exception("drop: cannot use destination %s", destination)
            self._emit_error(drop_id, "receive", "drop_no_dest", name)
            return None

        kind = record["kind"]
        size = int(record["size"])
        part = dest / f"{name}.{drop_id}.part"
        sidecar = part.with_name(part.name + ".json")
        offset = 0
        digest_state = hashlib.sha256()
        resume_hash = ""
        if part.exists():
            try:
                stored = json.loads(sidecar.read_text(encoding="utf-8"))
                resume_hash = str(stored.get("hash") or "")
                stored_size = int(stored.get("size") or 0)
            except Exception:
                resume_hash, stored_size = "", 0
            if not resume_hash or stored_size != size:
                # A partial file we cannot vouch for is not a resume point.
                try:
                    part.unlink()
                except Exception:
                    pass
            else:
                try:
                    offset = drop_proto.aligned_offset(part.stat().st_size)
                    offset = min(offset, size)
                    with open(part, "r+b") as handle:
                        handle.truncate(offset)
                    if offset:
                        digest_state = await asyncio.to_thread(_hash_prefix, part, offset)
                except Exception:
                    offset = 0
                    digest_state = hashlib.sha256()
        try:
            handle = open(part, "r+b" if part.exists() else "w+b")
            handle.seek(offset)
        except Exception:
            logger.exception("drop: cannot open %s", part)
            self._emit_error(drop_id, "receive", "drop_no_dest", name)
            return None

        inc: Dict[str, Any] = {
            "drop_id": drop_id,
            "key": record["key"],
            "name": name,
            "kind": kind,
            "dest": dest,
            "part": part,
            "sidecar": sidecar,
            "size": size,
            "received": offset,
            "hasher": digest_state,
            "fh": handle,
            "queue": asyncio.Queue(),
            "worker": None,
            "meta": {},
            "meta_event": asyncio.Event(),
            "meta_ready": False,
            "expected_hash": "",
            "resume_hash": resume_hash,
            "stream_id": "",
            "done_event": asyncio.Event(),
            "done_ok": False,
            "done_reason": "",
            "peer_id": "",
            "closed": False,
            "started": time.time(),
            "last_activity": time.time(),
            "last_emit": 0.0,
            "transport": "",
            "speed_bps": 0.0,
            "speed_last_ts": time.monotonic(),
            "speed_last_bytes": offset,
            "relay_conn": None,
            "relay_nid": str(record.get("relay_nid") or ""),
        }
        self.incoming[drop_id] = inc
        inc["worker"] = asyncio.create_task(self._incoming_worker(inc))
        self._track(inc["worker"])
        self._emit_progress(drop_id, "receive", name, kind, offset, size, "connecting")

        sender_nid = str(record.get("sender_nid") or "")
        inc["sender_nid"] = sender_nid
        if drop_id in self.outgoing:
            # The sender is this very instance: hand the drop over in process
            # rather than dialling our own address, which the peer handshake
            # refuses.  The offer is still sealed, streamed and spent once.
            inc["peer_id"] = _LOCAL_SENDER
            inc["transport"] = "local"
        else:
            # Four ways to reach the sender, cheapest first:
            #   1. a link that already exists (direct, DHT-dialled or relayed);
            #   2. the addresses baked into the code (LAN and public dial);
            #   3. the sender's relay endpoint hinted inside the code;
            #   4. the mesh as the tracker: send_to_nid via DHT lookup/relays.
            live = self._live_peer_for(sender_nid)
            if live:
                inc["peer_id"] = live
                inc["transport"] = self._classify_transport(live)
            else:
                conn = await self._connect(record["hosts"])
                if inc.get("closed"):
                    return None
                if conn is not None:
                    inc["peer_id"] = conn.peer_id
                    inc["transport"] = self._classify_transport(conn.peer_id)
                elif sender_nid and record.get("relay_addrs"):
                    relay_conn = await self._connect(record["relay_addrs"])
                    if inc.get("closed"):
                        return None
                    if relay_conn is not None:
                        inc["relay_conn"] = relay_conn
                    inc["peer_id"] = ""
                    inc["transport"] = "relay"
                elif sender_nid:
                    inc["peer_id"] = ""
                    inc["transport"] = "relay"
                else:
                    self._shutdown_incoming(inc, keep_part=True)
                    self._emit_error(drop_id, "receive", "drop_unreachable", name)
                    return None
        if inc.get("closed"):
            return None
        if not await self._request(inc, offset):
            if inc.get("closed"):
                return None
            if await self._web_fallback(inc, record):
                return {
                    "drop_id": drop_id,
                    "name": inc["name"],
                    "kind": inc["kind"],
                    "size": inc["size"],
                    "dest": str(dest),
                    "offset": 0,
                }
            self._shutdown_incoming(inc, keep_part=True)
            self._emit_error(drop_id, "receive", "drop_unreachable", name)
            return None
        try:
            await asyncio.wait_for(inc["meta_event"].wait(), self.META_TIMEOUT)
        except asyncio.TimeoutError:
            # The request left but no meta came back: the sender may be behind
            # a NAT that swallows the reply.  The pinned web handover in the
            # code is the rescue path — verified twice before any byte counts.
            if await self._web_fallback(inc, record):
                return {
                    "drop_id": drop_id,
                    "name": inc["name"],
                    "kind": inc["kind"],
                    "size": inc["size"],
                    "dest": str(dest),
                    "offset": 0,
                }
            self._shutdown_incoming(inc, keep_part=True)
            self._emit_error(drop_id, "receive", "drop_timeout", name)
            return None
        if inc.get("failed"):
            return None
        if inc.get("closed"):
            self._emit_error(drop_id, "receive", "drop_corrupt", name)
            return None
        meta = inc["meta"]
        self._emit_progress(
            drop_id,
            "receive",
            inc["name"],
            meta.get("kind") or kind,
            offset,
            inc["size"],
            "receiving",
            transport=inc.get("transport", ""),
        )
        if inc["received"] >= inc["size"] and inc["size"] > 0:
            # A previous run already received every byte; only the confirmation
            # was lost with the link, so there is nothing left to download.
            await self._finish_file(inc)
        return {
            "drop_id": drop_id,
            "name": inc["name"],
            "kind": meta.get("kind") or kind,
            "size": inc["size"],
            "dest": str(dest),
            "offset": offset,
        }

    async def _web_fallback(self, inc: Dict[str, Any], record: Dict[str, Any]) -> bool:
        """Pinned-HTTPS download when the mesh transport cannot reach the sender.

        The mesh path (direct dial, nID routing, relay) is always preferred.
        This is the last fallback, and it is honest about its reach: it dials
        the very same addresses the mesh path tried, so it rescues a receiver
        whose *transport* failed (a code path that cannot dial, an older peer,
        a broken relay) but it cannot cross a NAT the sender's port is not
        reachable through — with no port mapping and no mesh path, no fallback
        can.  Two pins make the attempt safe: the TLS certificate fingerprint
        from the code rejects an active interceptor, and the payload SHA-256
        binds the bytes to this exact share.
        """
        token = str(record.get("web_token") or "")
        pin = str(record.get("cert_fp") or "")
        digest = str(record.get("digest") or "")
        web_port = int(record.get("web_port") or 0)
        if not token or not 1 <= web_port <= 65535 or len(pin) != 64 or len(digest) != 64:
            return False
        inc["web_streaming"] = True
        inc["transport"] = "web"
        inc["speed_bps"] = 0.0
        inc["speed_last_ts"] = time.monotonic()
        inc["speed_last_bytes"] = 0
        self._reset_part_sync(inc)
        for host, _node_port in drop_proto.normalise_hosts(record.get("hosts") or []):
            if not host or ":" in host:
                # IPv6 literals stay out of the URL; a loopback host is kept:
                # same-machine receivers take it instantly, other machines
                # refuse the connection just as instantly.
                continue
            self._emit_progress(
                inc["drop_id"],
                "receive",
                inc["name"],
                inc["kind"],
                0,
                inc["size"],
                "connecting",
                transport="web",
            )
            got = await asyncio.to_thread(
                self._web_download_sync, inc, host, web_port, token, pin, digest
            )
            if not got:
                self._reset_part_sync(inc)
                continue
            inc["received"] = got
            self._finalise_web(inc)
            return True
        return False

    def _web_download_sync(
        self, inc: Dict[str, Any], host: str, port: int, token: str, pin: str, digest: str
    ) -> int:
        """Stream the pinned download into the part file; 0 on any failure."""
        from finet.network import webshare

        hasher = hashlib.sha256()
        received = 0

        def on_chunk(chunk: bytes) -> None:
            nonlocal received
            inc["fh"].write(chunk)
            hasher.update(chunk)
            received += len(chunk)
            now = time.time()
            if now - float(inc.get("last_emit") or 0.0) > 0.5:
                inc["last_emit"] = now
                speed = self._update_speed(inc, received)
                self._emit_progress(
                    inc["drop_id"],
                    "receive",
                    inc["name"],
                    inc["kind"],
                    received,
                    inc["size"],
                    "receiving",
                    transport="web",
                    speed_bps=speed,
                )

        try:
            webshare.fetch_pinned(
                host, port, f"/s/{token}/payload", pin, on_chunk,
                max_bytes=int(inc["size"]),
            )
        except Exception:
            logger.debug("drop web fallback failed for %s:%s", host, port, exc_info=True)
            return 0
        if hasher.hexdigest() != digest or received != int(inc["size"]):
            logger.warning("drop web fallback payload mismatch from %s:%s", host, port)
            return 0
        try:
            inc["fh"].flush()
        except Exception:
            pass
        return received

    def _finalise_web(self, inc: Dict[str, Any]) -> None:
        """Finish a web-fetched drop: the download is its own confirmation.

        The mesh path ends with a ``drop_complete`` round-trip so the sender
        knows the receiver really has the bytes.  A web handover is spent by
        the download itself (the sender's ``delivered`` fires from the same
        server that streamed the last byte), and the hash pin already proved
        the content — there is no peer here to confirm to.
        """
        fh = inc.get("fh")
        if fh is not None:
            try:
                fh.flush()
                fh.close()
            except Exception:
                pass
            inc["fh"] = None
        text = ""
        if inc["kind"] == "x":
            try:
                text = inc["part"].read_text(encoding="utf-8")
            except Exception:
                logger.debug("drop web text decode failed", exc_info=True)
        self._finalise(inc, text=text)

    def _live_peer_for(self, nid: str) -> str:
        """A live connection whose peer carries ``nid``, relayed ones included.

        ``node.peers`` holds both real sockets and peers reached through a
        relay, so a drop between two hard-NAT networks rides the mesh that is
        already up instead of dying as "unreachable".
        """
        if not nid:
            return ""
        for peer in getattr(self.node, "peers", {}).values():
            if not getattr(peer, "alive", False):
                continue
            if (getattr(peer, "profile", None) or {}).get("nid") == nid:
                return str(peer.peer_id or "")
        return ""

    async def _connect(self, hosts: List[Any]):
        """Dial every advertised address at once and take the first live link.

        Trying them one by one made a same-machine transfer wait behind public,
        unreachable addresses before it reached loopback — and on a code whose
        host list was full, the working address could not even be reached.
        Concurrent dials keep the whole attempt inside one timeout.
        """
        candidates = drop_proto.normalise_hosts(hosts)
        if not candidates:
            return None

        async def attempt(host: str, port: int):
            try:
                conn = await asyncio.wait_for(
                    self.node.dial(host, port), self.CONNECT_TIMEOUT
                )
            except Exception:
                return None
            if conn is not None and getattr(conn, "alive", True):
                return conn
            return None

        tasks = [asyncio.create_task(attempt(host, port)) for host, port in candidates]
        winner = None
        try:
            pending = set(tasks)
            while pending and winner is None:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    if task.cancelled() or task.exception() is not None:
                        continue
                    conn = task.result()
                    if conn is None:
                        continue
                    if winner is None:
                        winner = conn
                    elif conn is not winner:
                        # Several addresses can answer; only one link is used,
                        # so the rest must be closed or they stay as peers.
                        # Different addresses of one sender often settle on the
                        # *same* adopted connection — closing that would kill
                        # the winner, so only discard a genuinely other link.
                        self._discard_connection(conn)
            return winner
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            leftovers = [task for task in tasks if not task.done()]
            if leftovers:
                await asyncio.gather(*leftovers, return_exceptions=True)
            for task in tasks:
                if task.done() and not task.cancelled() and task.exception() is None:
                    conn = task.result()
                    if conn is not None and conn is not winner:
                        self._discard_connection(conn)

    @staticmethod
    def _discard_connection(conn) -> None:
        close = getattr(conn, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                logger.debug("drop: could not close an extra connection", exc_info=True)

    async def _deliver(self, peer_id: str, packet: Dict[str, Any]) -> bool:
        """Send a drop packet, looping a self-drop back into this process.

        Both halves of a local drop live in this one manager, so a packet bound
        for the other half is delivered straight to ``handle_packet`` with the
        opposite loopback id as its source.  Anything else is a real peer and
        goes out through the node unchanged.
        """
        if peer_id == _LOCAL_SENDER:
            self.handle_packet(_LOCAL_RECEIVER, packet)
            return True
        if peer_id == _LOCAL_RECEIVER:
            self.handle_packet(_LOCAL_SENDER, packet)
            return True
        return await self.node.send_to_peer(peer_id, packet)

    async def _request(self, inc: Dict[str, Any], offset: int) -> bool:
        packet = drop_proto.control_packet(
            "drop_request",
            inc["drop_id"],
            inc["key"],
            "req",
            {
                "offset": int(offset),
                "nid": str(getattr(self.account, "nid", "") or ""),
                "name": str(getattr(self.account, "name", "") or ""),
            },
        )
        try:
            if inc.get("peer_id"):
                return await self._deliver(inc["peer_id"], packet)
            relay_conn = inc.get("relay_conn")
            if relay_conn is not None and getattr(relay_conn, "alive", False) and inc.get("sender_nid"):
                env = {
                    "action": "relay",
                    "protocol": PROTOCOL_RELAY,
                    "payload": {
                        "sub": "forward",
                        "to": inc["sender_nid"],
                        "from": str(getattr(self.account, "nid", "") or ""),
                        "hops": 1,
                        "packet": packet,
                    },
                }
                if await relay_conn.send(env):
                    return True
            # No direct/hinted relay path worked: travel the mesh by nID.
            return bool(await self.node.send_to_nid(inc["sender_nid"], packet))
        except Exception:
            logger.debug("drop request send failed", exc_info=True)
            return False

    async def _incoming_worker(self, inc: Dict[str, Any]) -> None:
        try:
            while not inc["closed"]:
                item = await inc["queue"].get()
                if item is None:
                    break
                action, _peer_id, payload = item
                try:
                    if action == "drop_meta":
                        await self._on_meta(inc, _peer_id, payload)
                    elif action == "drop_chunk":
                        await self._on_chunk(inc, _peer_id, payload)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("drop: receive step failed")
                    self._fail_incoming(inc, "drop_corrupt")
                if inc.get("failed"):
                    self._fail_incoming(inc, inc["failed"])
        finally:
            inc["worker"] = None

    async def _on_meta(
        self, inc: Dict[str, Any], peer_id: str, payload: Dict[str, Any]
    ) -> None:
        meta = drop_proto.open_control(
            inc["key"], inc["drop_id"], "meta", payload.get("blob", "")
        )
        if meta is None:
            # Before the sender is pinned, a body that does not open is just
            # somebody else's packet using the clear drop id; failing the
            # reception here was a remote abort.  Once pinned, the sender's
            # own metadata being unreadable is a real corruption.
            if inc.get("peer_id"):
                self._fail_incoming(inc, "drop_corrupt")
            return
        # A live link may be known locally under a different connection id
        # than the one the sender used (relay, re-dial).  The authenticated
        # body is the proof; pin the connection it actually arrived on.
        if peer_id not in (_LOCAL_SENDER, _LOCAL_RECEIVER) and inc.get("peer_id") != peer_id:
            inc["peer_id"] = peer_id
        inc["transport"] = self._classify_transport(inc.get("peer_id") or peer_id)
        try:
            size = int(meta.get("size") or 0)
        except (TypeError, ValueError):
            size = -1
        if size < 0 or size > drop_proto.MAX_DROP_BYTES:
            self._fail_incoming(inc, "drop_corrupt")
            return
        expected = str(meta.get("hash") or "")
        reset = False
        if inc["received"] > 0 and inc.get("resume_hash") and expected != inc["resume_hash"]:
            # Same drop id, different bytes: the old partial file is useless.
            reset = True
        if size != inc["size"]:
            reset = True
        if reset:
            await self._reset_part(inc)
            inc["size"] = size
        inc["meta"] = meta
        inc["expected_hash"] = expected
        inc["resume_hash"] = expected
        inc["stream_id"] = str(payload.get("s") or "")
        inc["meta_ready"] = True
        inc["last_activity"] = time.time()
        kind = str(meta.get("kind") or inc["kind"])
        if kind == "x":
            inc["kind"] = "x"
            inc["name"] = _safe_name(meta.get("name") or inc["name"], inc["name"])
        self._write_sidecar(inc)
        inc["meta_event"].set()
        if reset and inc["peer_id"]:
            # Ask again from zero: the sender restarts its stream and the new
            # metadata carries a fresh stream id, so stale chunks are ignored.
            if not await self._request(inc, 0):
                self._fail_incoming(inc, "drop_unreachable")
                return
        if kind == "x":
            await self._finish_text(inc, meta)
        elif inc["size"] == 0 and not inc.get("failed"):
            # An empty file produces no chunks, so nothing else would ever
            # trigger the final hash/confirmation; the transfer used to hang
            # at "receiving" forever.
            await self._finish_file(inc)

    async def _on_chunk(
        self, inc: Dict[str, Any], peer_id: str, payload: Dict[str, Any]
    ) -> None:
        if not inc["meta_ready"] or inc["closed"]:
            return
        if peer_id not in (_LOCAL_SENDER, _LOCAL_RECEIVER) and peer_id != inc.get("peer_id"):
            return
        if str(payload.get("s") or "") != inc["stream_id"]:
            return
        try:
            index = int(payload.get("index") or 0)
        except (TypeError, ValueError):
            return
        data = drop_proto.open_chunk(
            inc["key"], inc["drop_id"], index, payload.get("blob", "")
        )
        if data is None:
            self._fail_incoming(inc, "drop_corrupt")
            return
        expected = index * drop_proto.CHUNK_BYTES
        received = int(inc["received"])
        if expected + len(data) <= received:
            return  # a duplicate from a stream that is being replaced
        if expected != received:
            # A hole: ask for exactly the byte we stopped at and wait.
            if not await self._request(inc, received):
                self._fail_incoming(inc, "drop_unreachable")
            return
        if received + len(data) > inc["size"]:
            self._fail_incoming(inc, "drop_corrupt")
            return
        try:
            inc["fh"].seek(received)
            inc["fh"].write(data)
            inc["fh"].flush()
        except Exception:
            logger.exception("drop: write failed")
            self._fail_incoming(inc, "drop_io_failed")
            return
        inc["received"] = received + len(data)
        inc["hasher"].update(data)
        inc["last_activity"] = time.time()
        now = time.monotonic()
        if now - float(inc.get("last_emit") or 0.0) > 0.2 or inc["received"] >= inc["size"]:
            inc["last_emit"] = now
            speed = self._update_speed(inc, inc["received"])
            if not inc.get("transport"):
                inc["transport"] = self._classify_transport(inc.get("peer_id") or peer_id)
            self._emit_progress(
                inc["drop_id"],
                "receive",
                inc["name"],
                inc["kind"],
                inc["received"],
                inc["size"],
                "receiving",
                transport=inc.get("transport", ""),
                speed_bps=speed,
            )
        if inc["received"] >= inc["size"] and inc["size"] > 0:
            await self._finish_file(inc)

    async def _finish_file(self, inc: Dict[str, Any]) -> None:
        digest = inc["hasher"].hexdigest()
        if digest != inc["expected_hash"]:
            self._reset_part_sync(inc)
            self._fail_incoming(inc, "drop_hash_mismatch")
            return
        try:
            inc["fh"].flush()
        except Exception:
            pass
        if not await self._confirm(inc, digest):
            inc["failed"] = inc.get("done_reason") or "drop_not_confirmed"
            return
        self._finalise(inc)

    async def _finish_text(self, inc: Dict[str, Any], meta: Dict[str, Any]) -> None:
        text = str(meta.get("text") or "")
        digest = drop_proto.sha256_hex(text.encode("utf-8"))
        if digest != inc["expected_hash"]:
            self._fail_incoming(inc, "drop_hash_mismatch")
            return
        if not await self._confirm(inc, digest):
            inc["failed"] = inc.get("done_reason") or "drop_not_confirmed"
            return
        self._finalise(inc, text=text)

    async def _confirm(self, inc: Dict[str, Any], digest: str) -> bool:
        packet = drop_proto.control_packet(
            "drop_complete", inc["drop_id"], inc["key"], "complete", {"sha256": digest}
        )
        try:
            if not await self._deliver(inc["peer_id"], packet):
                return False
        except Exception:
            logger.debug("drop confirmation send failed", exc_info=True)
            return False
        try:
            await asyncio.wait_for(inc["done_event"].wait(), self.CONFIRM_TIMEOUT)
        except asyncio.TimeoutError:
            inc["done_reason"] = "drop_timeout"
            return False
        return bool(inc.get("done_ok"))

    def _finalise(self, inc: Dict[str, Any], text: str = "") -> None:
        dest: Path = inc["dest"]
        part: Path = inc["part"]
        try:
            inc["fh"].close()
        except Exception:
            pass
        final_path = part
        try:
            if inc["kind"] == "x":
                name = _safe_name(inc["name"], "text.txt")
                if not name.lower().endswith(".txt"):
                    name += ".txt"
                final_path = _unique_path(dest, name)
                final_path.write_text(text, encoding="utf-8")
                try:
                    part.unlink()
                except Exception:
                    pass
            elif inc["kind"] == "d":
                archive = _unique_path(dest, inc["name"] + ".zip")
                os.replace(part, archive)
                folder = str((inc.get("meta") or {}).get("folder") or inc["name"])
                try:
                    final_path = _extract_zip(archive, dest, folder)
                finally:
                    # The ZIP is only a transport envelope; never leave it
                    # behind, even when unpacking refused it.
                    try:
                        archive.unlink()
                    except Exception:
                        pass
            else:
                final_path = _unique_path(dest, inc["name"])
                os.replace(part, final_path)
        except Exception as exc:
            reason = str(exc) if str(exc).startswith("drop_") else "drop_io_failed"
            logger.exception("drop: cannot finalise %s", part)
            self._emit_error(inc["drop_id"], "receive", reason, inc["name"])
            # A part file that was already renamed into place cannot be
            # resumed; keeping its sidecar would only confuse the next accept.
            self._shutdown_incoming(inc, keep_part=Path(part).exists())
            return
        try:
            inc["sidecar"].unlink()
        except Exception:
            pass
        self._emit_progress(
            inc["drop_id"], "receive", inc["name"], inc["kind"], inc["size"], inc["size"], "done"
        )
        self._emit_done(
            {
                "drop_id": inc["drop_id"],
                "direction": "receive",
                "name": inc["name"],
                "kind": inc["kind"],
                "size": inc["size"],
                "path": str(final_path),
                "text": text,
            }
        )
        self._shutdown_incoming(inc)

    async def _reset_part(self, inc: Dict[str, Any]) -> None:
        self._reset_part_sync(inc)

    def _reset_part_sync(self, inc: Dict[str, Any]) -> None:
        try:
            inc["fh"].close()
        except Exception:
            pass
        try:
            with open(inc["part"], "w+b") as handle:
                handle.truncate(0)
            inc["fh"] = open(inc["part"], "r+b")
            inc["fh"].seek(0)
        except Exception:
            logger.debug("drop: cannot reset partial file", exc_info=True)
        inc["received"] = 0
        inc["hasher"] = hashlib.sha256()
        inc["resume_hash"] = ""

    def _write_sidecar(self, inc: Dict[str, Any]) -> None:
        try:
            inc["sidecar"].write_text(
                json.dumps({"hash": inc["expected_hash"], "size": inc["size"]}),
                encoding="utf-8",
            )
        except Exception:
            logger.debug("drop: sidecar write failed", exc_info=True)

    def _fail_incoming(self, inc: Dict[str, Any], code: str) -> None:
        """Report a receive failure once, then drop the reception."""
        if inc.get("closed"):
            return
        inc["failed"] = str(code or "drop_corrupt")
        inc["meta_event"].set()
        inc["done_event"].set()
        self._emit_error(inc["drop_id"], "receive", inc["failed"], inc["name"])
        self._shutdown_incoming(inc, keep_part=False)

    def _shutdown_incoming(self, inc: Dict[str, Any], keep_part: bool = False) -> None:
        if inc.get("closed"):
            self.incoming.pop(inc["drop_id"], None)
            return
        inc["closed"] = True
        self.incoming.pop(inc["drop_id"], None)
        try:
            inc["queue"].put_nowait(None)
        except Exception:
            pass
        try:
            inc["fh"].close()
        except Exception:
            pass
        if not keep_part:
            for path in (inc["part"], inc["sidecar"]):
                try:
                    Path(path).unlink()
                except Exception:
                    pass

    # ── packets ─────────────────────────────────────────────────────────────
    def _peer_nid(self, peer_id: str) -> str:
        """The Fi.Net identity behind a live connection, "" when unknown."""
        if peer_id in (_LOCAL_SENDER, _LOCAL_RECEIVER):
            return str(getattr(self.account, "nid", "") or "")
        peers = getattr(self.node, "peers", None) or {}
        try:
            peer = peers.get(peer_id)
            if peer is None:
                for candidate in peers.values():
                    if str(getattr(candidate, "peer_id", "")) == str(peer_id):
                        peer = candidate
                        break
        except Exception:
            return ""
        profile = getattr(peer, "profile", None) or {}
        return str(profile.get("nid") or "")

    def _sender_accepts(
        self, inc: Dict[str, Any], peer_id: str, provisional: bool = False
    ) -> bool:
        """Reject a packet that cannot have come from the sender of this drop.

        A drop id travels in the clear (a relay must route by it), so without
        this check anyone who saw the handshake could abort somebody else's
        reception with a forged chunk or refusal.  The first authenticated
        metadata pins the connection; before that, a known nID is the only
        claim we can verify, and an unknown one is accepted provisionally
        (the sealed body still has to open before it is believed).
        """
        if peer_id in (_LOCAL_SENDER, _LOCAL_RECEIVER):
            return True
        expected = str(inc.get("peer_id") or "")
        nid = str(inc.get("sender_nid") or "")
        if expected:
            if peer_id == expected:
                return True
            if not provisional:
                return False
            # The same peer can arrive under a different local connection id
            # (a relay or a re-dial).  Accept its data provisionally when it
            # cannot be identified yet and the pinned one does carry the nID;
            # _on_meta re-pins only after the key authenticates the body.
            return bool(
                nid
                and self._peer_nid(expected) == nid
                and not self._peer_nid(peer_id)
            )
        if not nid:
            return True
        actual = self._peer_nid(peer_id)
        return not actual or actual == nid

    def handle_packet(self, peer_id: str, packet: Dict[str, Any]) -> None:
        action = str(packet.get("action") or "")
        payload = packet.get("payload") or {}
        if not isinstance(payload, dict):
            return
        drop_id = str(payload.get("drop_id") or "")
        if not drop_proto.valid_drop_id(drop_id):
            return
        if action in ("drop_meta", "drop_chunk"):
            inc = self.incoming.get(drop_id)
            if (
                inc is not None
                and not inc["closed"]
                and not inc.get("web_streaming")
                and self._sender_accepts(inc, peer_id, provisional=True)
            ):
                # Do not pin the connection here: a forged packet must not be
                # able to claim the session.  ``_on_meta`` pins the peer only
                # after the sender's key authenticates its body.
                inc["queue"].put_nowait((action, peer_id, dict(payload)))
            return
        if action in ("drop_done", "drop_deny"):
            inc = self.incoming.get(drop_id)
            if inc is not None and self._sender_accepts(inc, peer_id):
                self._deliver_done(inc, action, dict(payload))
            return
        if action == "drop_request":
            self._spawn(self._on_request(peer_id, drop_id, dict(payload)))
        elif action == "drop_complete":
            self._spawn(self._on_complete(peer_id, drop_id, dict(payload)))
        elif action == "drop_cancel":
            self._spawn(self._on_remote_cancel(peer_id, drop_id, dict(payload)))

    def _deliver_done(
        self, inc: Dict[str, Any], action: str, payload: Dict[str, Any]
    ) -> None:
        purpose = "done" if action == "drop_done" else "deny"
        blob = payload.get("blob", "")
        if not blob:
            # A sender that no longer knows the drop cannot seal a refusal,
            # because it deleted the key with the offer.  The reason rides in
            # the clear for exactly that case.
            inc["done_ok"] = False
            inc["done_reason"] = str(payload.get("reason") or "drop_not_found")
            if not inc.get("meta_ready"):
                self._fail_incoming(inc, inc["done_reason"])
                return
            inc["done_event"].set()
            return
        body = drop_proto.open_control(inc["key"], inc["drop_id"], purpose, blob)
        if body is None:
            # The sender sealed its answer with the drop key.  A receiver that
            # cannot open it holds a different key than the sender, which is
            # exactly a bad code rather than damaged data.
            inc["done_ok"] = False
            inc["done_reason"] = "drop_bad_key"
        else:
            inc["done_ok"] = bool(body.get("ok"))
            inc["done_reason"] = str(body.get("reason") or "")
        if not inc.get("meta_ready"):
            # ``accept`` is waiting for metadata; a refusal is its answer, so
            # it must wake that wait instead of setting the later done event.
            self._fail_incoming(
                inc, inc["done_reason"] or ("drop_corrupt" if inc["done_ok"] else "drop_not_confirmed")
            )
            return
        inc["done_event"].set()

    async def _on_request(
        self, peer_id: str, drop_id: str, payload: Dict[str, Any]
    ) -> None:
        if drop_id not in self.outgoing:
            await self._deny(peer_id, drop_id, "", "drop_not_found")
            return
        async with self._out_lock(drop_id):
            offer = self.outgoing.get(drop_id)
            if offer is None:
                await self._deny(peer_id, drop_id, "", "drop_not_found")
                return
            if offer.get("consumed"):
                await self._deny(peer_id, drop_id, offer["key"], "drop_used")
                return
            if time.time() > float(offer.get("expires") or 0.0):
                await self._deny(peer_id, drop_id, offer["key"], "drop_expired")
                return
            if offer.get("web_streaming"):
                await self._deny(peer_id, drop_id, offer["key"], "drop_busy")
                return
            request = drop_proto.open_control(
                offer["key"], drop_id, "req", payload.get("blob", "")
            )
            if request is None:
                await self._deny(peer_id, drop_id, offer["key"], "drop_bad_key")
                return
            try:
                offset = drop_proto.aligned_offset(int(request.get("offset") or 0))
            except (TypeError, ValueError):
                offset = 0
            offset = min(offset, int(offer["size"]))
            if (
                offer.get("recipient")
                and offer["recipient"] != peer_id
                and self._streaming(offer)
            ):
                await self._deny(peer_id, drop_id, offer["key"], "drop_busy")
                return
            await self._stop_stream(offer)
            offer["recipient"] = peer_id
            offer["stream_id"] = secrets.token_hex(8)
            if not await self._send_meta(offer, peer_id):
                return
            if offer["kind"] == "x":
                self._emit_progress(
                    drop_id, "send", offer["name"], offer["kind"], offer["size"], offer["size"], "sent"
                )
                return
            task = asyncio.create_task(self._stream(offer, peer_id, offset))
            offer["stream_task"] = task
            self._track(task)

    async def _send_meta(self, offer: Dict[str, Any], peer_id: str) -> bool:
        packet = drop_proto.make_packet(
            "drop_meta",
            offer["drop_id"],
            {
                "enc": drop_proto.DROP_ENVELOPE,
                "s": offer["stream_id"],
                "blob": drop_proto.seal_control(
                    offer["key"],
                    offer["drop_id"],
                    "meta",
                    {
                        "kind": offer["kind"],
                        "name": offer["name"],
                        "size": offer["size"],
                        "hash": offer["hash"],
                        "chunk_bytes": drop_proto.CHUNK_BYTES,
                        "folder": offer.get("folder") or "",
                        "text": offer.get("text") or "",
                        "from": str(getattr(self.account, "name", "") or ""),
                    },
                ),
            },
        )
        try:
            if await self._deliver(peer_id, packet):
                return True
        except Exception:
            logger.debug("drop metadata send failed", exc_info=True)
        self._emit_progress(
            offer["drop_id"], "send", offer["name"], offer["kind"], 0, offer["size"], "paused"
        )
        return False

    async def _stream(self, offer: Dict[str, Any], peer_id: str, offset: int) -> None:
        drop_id = offer["drop_id"]
        index = offset // drop_proto.CHUNK_BYTES
        sent = offset
        last_emit = 0.0
        transport = self._classify_transport(peer_id)
        min_interval = 0.0 if transport == "local" else (1.0 / 25.0 if transport == "relay" else 1.0 / 40.0)
        speed_state: Dict[str, Any] = {
            "speed_bps": 0.0,
            "speed_last_ts": time.monotonic(),
            "speed_last_bytes": offset,
        }
        chunks_sent = 0
        try:
            with open(offer["path"], "rb") as handle:
                handle.seek(offset)
                while sent < offer["size"]:
                    t0 = time.monotonic()
                    data = handle.read(drop_proto.CHUNK_BYTES)
                    if not data:
                        break
                    packet = drop_proto.chunk_packet(
                        drop_id, offer["key"], offer["stream_id"], index, data
                    )
                    if not await self._deliver(peer_id, packet):
                        self._emit_progress(
                            drop_id,
                            "send",
                            offer["name"],
                            offer["kind"],
                            sent,
                            offer["size"],
                            "paused",
                            transport=transport,
                        )
                        return
                    sent += len(data)
                    index += 1
                    chunks_sent += 1
                    now = time.monotonic()
                    if now - last_emit > 0.2 or sent >= offer["size"]:
                        last_emit = now
                        speed = self._update_speed(speed_state, sent)
                        self._emit_progress(
                            drop_id,
                            "send",
                            offer["name"],
                            offer["kind"],
                            sent,
                            offer["size"],
                            "sending",
                            transport=transport,
                            speed_bps=speed,
                        )
                    # Pace sustained transfers after an initial 4 MiB burst so
                    # large drops never hit peer packet-rate caps (60 pkt/s).
                    if min_interval > 0.0 and chunks_sent > 16 and sent < offer["size"]:
                        elapsed = time.monotonic() - t0
                        if elapsed < min_interval:
                            await asyncio.sleep(min_interval - elapsed)
            self._emit_progress(
                drop_id,
                "send",
                offer["name"],
                offer["kind"],
                sent,
                offer["size"],
                "sent",
                transport=transport,
                speed_bps=float(speed_state.get("speed_bps") or 0.0),
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("drop: sending %s failed", drop_id)
            self._emit_error(drop_id, "send", "drop_io_failed", offer["name"])
        finally:
            if offer.get("stream_task") is asyncio.current_task():
                offer["stream_task"] = None

    def _streaming(self, offer: Dict[str, Any]) -> bool:
        task = offer.get("stream_task")
        return bool(task is not None and not task.done())

    async def _stop_stream(self, offer: Dict[str, Any]) -> None:
        task = offer.get("stream_task")
        offer["stream_task"] = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _on_complete(
        self, peer_id: str, drop_id: str, payload: Dict[str, Any]
    ) -> None:
        if drop_id not in self.outgoing:
            return
        async with self._out_lock(drop_id):
            offer = self.outgoing.get(drop_id)
            if offer is None:
                return
            body = drop_proto.open_control(
                offer["key"], drop_id, "complete", payload.get("blob", "")
            )
            if body is None:
                await self._send_control(peer_id, offer, "drop_deny", "deny", {"ok": False, "reason": "drop_corrupt"})
                self._emit_error(drop_id, "send", "drop_corrupt", offer["name"])
                return
            if str(body.get("sha256") or "") != offer["hash"]:
                await self._send_control(
                    peer_id, offer, "drop_deny", "deny", {"ok": False, "reason": "drop_hash_mismatch"}
                )
                self._emit_error(drop_id, "send", "drop_hash_mismatch", offer["name"])
                return
            await self._send_control(peer_id, offer, "drop_done", "done", {"ok": True})
            offer["consumed"] = True
            await self._stop_stream(offer)
            self.outgoing.pop(drop_id, None)
            self._out_locks.pop(drop_id, None)
            self._cleanup_temp(offer)
            self._web_revoke(drop_id, "used")
            self._emit_progress(
                drop_id, "send", offer["name"], offer["kind"], offer["size"], offer["size"], "done"
            )
            self._emit_done(
                {
                    "drop_id": drop_id,
                    "direction": "send",
                    "name": offer["name"],
                    "kind": offer["kind"],
                    "size": offer["size"],
                    "path": offer["path"],
                    "text": offer.get("text") or "",
                }
            )

    async def _send_control(
        self,
        peer_id: str,
        offer: Dict[str, Any],
        action: str,
        purpose: str,
        body: Dict[str, Any],
    ) -> None:
        packet = drop_proto.control_packet(
            action, offer["drop_id"], offer["key"], purpose, body
        )
        try:
            await self._deliver(peer_id, packet)
        except Exception:
            logger.debug("drop control send failed", exc_info=True)

    async def _deny(self, peer_id: str, drop_id: str, key: str, reason: str) -> None:
        if key:
            await self._send_control(
                peer_id,
                {"drop_id": drop_id, "key": key},
                "drop_deny",
                "deny",
                {"ok": False, "reason": reason},
            )
            return
        # No key means the offer is gone: the refusal is unsealed, and the only
        # thing it reveals is the state of a drop id that came out of the code.
        packet = drop_proto.make_packet(
            "drop_deny", drop_id, {"enc": drop_proto.DROP_ENVELOPE, "reason": str(reason)}
        )
        try:
            await self._deliver(peer_id, packet)
        except Exception:
            logger.debug("drop deny send failed", exc_info=True)

    async def _on_remote_cancel(
        self, peer_id: str, drop_id: str, payload: Dict[str, Any]
    ) -> None:
        """Stop a transfer only when the other side proves it holds the key.

        The packet used to be trusted by drop id alone.  That id is visible to
        every relay on the path, so a relay (or anyone who saw one packet)
        could cancel a perfectly healthy transfer by sending one line.
        """
        blob = str(payload.get("blob") or "")
        if not blob:
            return
        offer = self.outgoing.get(drop_id)
        if offer is not None:
            if drop_proto.open_control(
                offer["key"], drop_id, "cancel", blob
            ) is None:
                return
            self.outgoing.pop(drop_id, None)
            self._out_locks.pop(drop_id, None)
            await self._stop_stream(offer)
            self._cleanup_temp(offer)
            self._web_revoke(drop_id, "cancelled")
            self._emit_progress(
                drop_id, "send", offer["name"], offer["kind"], 0, offer["size"], "cancelled"
            )
            return
        inc = self.incoming.get(drop_id)
        if inc is None or not self._sender_accepts(inc, peer_id):
            return
        if drop_proto.open_control(
            inc["key"], drop_id, "cancel", blob
        ) is None:
            return
        name, kind, size = inc["name"], inc["kind"], inc["size"]
        self._shutdown_incoming(inc)
        self._emit_progress(drop_id, "receive", name, kind, 0, size, "cancelled")

    # ── public cancel ───────────────────────────────────────────────────────
    async def cancel(self, drop_id: str, direction: str = "") -> None:
        drop_id = str(drop_id or "")
        if not drop_id:
            return
        if direction in ("", "send"):
            offer = self.outgoing.pop(drop_id, None)
            self._out_locks.pop(drop_id, None)
            if offer is not None:
                recipient = str(offer.get("recipient") or "")
                await self._stop_stream(offer)
                if recipient:
                    await self._send_control(recipient, offer, "drop_cancel", "cancel", {"ok": False})
                self._cleanup_temp(offer)
                self._web_revoke(drop_id, "cancelled")
                self._emit_progress(
                    drop_id, "send", offer["name"], offer["kind"], 0, offer["size"], "cancelled"
                )
                return
        if direction in ("", "receive"):
            inc = self.incoming.get(drop_id)
            if inc is not None:
                name, kind, size, peer = inc["name"], inc["kind"], inc["size"], inc["peer_id"]
                self._shutdown_incoming(inc)
                if peer:
                    packet = drop_proto.control_packet(
                        "drop_cancel", drop_id, inc["key"], "cancel", {"ok": False}
                    )
                    try:
                        await self._deliver(peer, packet)
                    except Exception:
                        logger.debug("drop cancel send failed", exc_info=True)
                self._emit_progress(drop_id, "receive", name, kind, 0, size, "cancelled")

    def _cleanup_temp(self, offer: Dict[str, Any]) -> None:
        tmp_dir = str((offer or {}).get("tmp_dir") or "")
        if not tmp_dir:
            return
        try:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception:
            logger.debug("drop: temp cleanup failed", exc_info=True)

    async def _expire_loop(self) -> None:
        while True:
            await asyncio.sleep(self.EXPIRE_TICK)
            now = time.time()
            for drop_id, offer in list(self.outgoing.items()):
                if now <= float(offer.get("expires") or 0.0):
                    continue
                if self._streaming(offer) or offer.get("web_streaming"):
                    continue
                self.outgoing.pop(drop_id, None)
                self._out_locks.pop(drop_id, None)
                self._cleanup_temp(offer)
                self._web_revoke(drop_id, "expired")
                self._emit_progress(
                    drop_id, "send", offer["name"], offer["kind"], 0, offer["size"], "expired"
                )
            for drop_id, inc in list(self.incoming.items()):
                # A reception that made progress and then went silent is not
                # resumable: the sender's invitation dies after ten minutes.
                # It used to be kept forever (the part file leaked); expire
                # both the idle and the stalled case, keeping the UI honest.
                last = max(
                    float(inc.get("started") or 0.0),
                    float(inc.get("last_activity") or 0.0),
                )
                if now - last < _STALE_RECEIVE:
                    continue
                name, kind, size = inc["name"], inc["kind"], inc["size"]
                self._shutdown_incoming(inc)
                self._emit_progress(drop_id, "receive", name, kind, 0, size, "expired")
