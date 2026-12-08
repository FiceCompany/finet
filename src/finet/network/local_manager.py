"""LAN direct transfer engine (`/finet/local/1.0.0`, up to 2.5 GiB)."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import secrets
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from finet.core.config import LOCAL_CHUNK_BYTES, LOCAL_MAX_BYTES
from finet.network.protocols import local_transfer as proto

logger = logging.getLogger("finet.local_manager")


def _unique_dest_path(directory: Path, filename: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    clean = proto.safe_local_name(filename)
    candidate = directory / clean
    if not candidate.exists():
        return candidate
    stem = candidate.stem
    suffix = candidate.suffix
    for idx in range(1, 10000):
        nxt = directory / f"{stem} ({idx}){suffix}"
        if not nxt.exists():
            return nxt
    return directory / f"{stem}_{secrets.token_hex(4)}{suffix}"


class LocalTransferManager:
    """Manages offer/accept/chunked transfers over existing or freshly dialled TCP LAN links."""

    def __init__(
        self,
        node,
        downloads_dir_fn: Callable[[], Path],
        *,
        on_offer: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_done: Optional[Callable[[Dict[str, Any]], None]] = None,
        on_error: Optional[Callable[[Dict[str, Any]], None]] = None,
    ):
        self.node = node
        self.downloads_dir_fn = downloads_dir_fn
        self.on_offer = on_offer
        self.on_progress = on_progress
        self.on_done = on_done
        self.on_error = on_error
        self._outgoing: Dict[str, Dict[str, Any]] = {}
        self._incoming: Dict[str, Dict[str, Any]] = {}
        self._tasks: set[asyncio.Task] = set()

    def _emit_offer(self, info: Dict[str, Any]) -> None:
        if self.on_offer:
            try:
                self.on_offer(info)
            except Exception:
                logger.debug("on_offer failed", exc_info=True)

    def _emit_progress(self, info: Dict[str, Any]) -> None:
        if self.on_progress:
            try:
                self.on_progress(info)
            except Exception:
                logger.debug("on_progress failed", exc_info=True)

    def _emit_done(self, info: Dict[str, Any]) -> None:
        if self.on_done:
            try:
                self.on_done(info)
            except Exception:
                logger.debug("on_done failed", exc_info=True)

    def _emit_error(self, direction: str, code: str, transfer_id: str = "") -> None:
        if self.on_error:
            try:
                self.on_error(
                    {"transfer_id": transfer_id, "direction": direction, "code": code, "message": code}
                )
            except Exception:
                logger.debug("on_error failed", exc_info=True)

    async def _send_to_peer(self, host: str, port: int, packet: Dict[str, Any], peer_id: str = "") -> bool:
        if self.node is None:
            return False
        if peer_id:
            conn = self.node.peers.get(peer_id)
            if conn is not None and getattr(conn, "alive", True):
                return await conn.send(packet)
        if host and port:
            conn = await self.node.dial(host, int(port))
            if conn is not None and getattr(conn, "alive", True):
                return await conn.send(packet)
        return False

    async def send_offer(
        self,
        target: Dict[str, Any],
        *,
        kind: str = "file",
        path: str = "",
        text: str = "",
    ) -> Optional[str]:
        """Initiate a LAN transfer request to ``target`` (host, port, name)."""
        kind = kind if kind in proto.KINDS else "file"
        host = str(target.get("host") or "").strip()
        try:
            port = int(target.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if not host or not 1 <= port <= 65535:
            self._emit_error("send", "local_no_target")
            return None

        tid = secrets.token_hex(8)
        name = "text.txt"
        size = 0
        file_path: Optional[Path] = None
        if kind == "text":
            body = str(text or "")
            if not body.strip():
                self._emit_error("send", "local_need_text")
                return None
            raw = body.encode("utf-8")
            if len(raw) > proto.LOCAL_MAX_TEXT_BYTES:
                self._emit_error("send", "local_too_large")
                return None
            size = len(raw)
        else:
            p = Path(path)
            if not p.is_file():
                self._emit_error("send", "local_file_missing")
                return None
            size = p.stat().st_size
            if size > LOCAL_MAX_BYTES:
                self._emit_error("send", "local_too_large")
                return None
            file_path = p
            name = proto.safe_local_name(p.name)

        acc = getattr(self.node, "account", None)
        pkt = proto.make_offer(
            tid,
            kind,
            name,
            size,
            text=text if kind == "text" else "",
            sender_name=str(getattr(acc, "name", "") or ""),
            sender_nid=str(getattr(acc, "nid", "") or ""),
            device_name=str(getattr(acc, "device_name", "") or ""),
        )
        conn = await self.node.dial(host, port)
        if conn is None or not getattr(conn, "alive", True):
            self._emit_error("send", "local_connect_failed", tid)
            return None

        self._outgoing[tid] = {
            "transfer_id": tid,
            "kind": kind,
            "name": name,
            "size": size,
            "text": text if kind == "text" else "",
            "path": str(file_path) if file_path else "",
            "host": host,
            "port": port,
            "peer_id": conn.peer_id,
            "target_name": str(target.get("name") or host),
            "state": "waiting",
            "started": time.monotonic(),
        }
        ok = await conn.send(pkt)
        if not ok:
            self._outgoing.pop(tid, None)
            self._emit_error("send", "local_connect_failed", tid)
            return None

        self._emit_progress(
            {
                "transfer_id": tid,
                "direction": "send",
                "state": "waiting",
                "kind": kind,
                "name": name,
                "transferred": 0,
                "total": size,
                "speed_bps": 0.0,
                "target": str(target.get("name") or host),
            }
        )
        return tid

    async def accept_offer(self, transfer_id: str) -> bool:
        tid = str(transfer_id or "")
        entry = self._incoming.get(tid)
        if not entry or entry.get("state") != "offered":
            return False
        if entry["kind"] == "text":
            entry["state"] = "done"
            await self._send_to_peer(
                entry["host"], entry["port"], proto.make_accept(tid), entry["peer_id"]
            )
            await self._send_to_peer(
                entry["host"], entry["port"], proto.make_done(tid), entry["peer_id"]
            )
            self._incoming.pop(tid, None)
            self._emit_done(
                {
                    "transfer_id": tid,
                    "direction": "receive",
                    "kind": "text",
                    "name": entry["name"],
                    "text": entry["text"],
                    "path": "",
                    "sender": entry["sender_name"],
                }
            )
            return True

        dest_dir = self.downloads_dir_fn()
        dest_path = _unique_dest_path(dest_dir, entry["name"])
        part_path = dest_path.with_name(f".{dest_path.name}.{tid}.part")
        entry["dest_path"] = dest_path
        entry["part_path"] = part_path
        entry["state"] = "receiving"
        entry["received"] = 0
        entry["hasher"] = hashlib.sha256()
        entry["started"] = time.monotonic()
        try:
            part_path.parent.mkdir(parents=True, exist_ok=True)
            part_path.write_bytes(b"")
        except OSError:
            self._incoming.pop(tid, None)
            self._emit_error("receive", "local_write_failed", tid)
            return False

        ok = await self._send_to_peer(
            entry["host"], entry["port"], proto.make_accept(tid), entry["peer_id"]
        )
        if ok:
            self._emit_progress(
                {
                    "transfer_id": tid,
                    "direction": "receive",
                    "state": "receiving",
                    "kind": entry["kind"],
                    "name": entry["name"],
                    "transferred": 0,
                    "total": entry["size"],
                    "speed_bps": 0.0,
                }
            )
        return ok

    async def decline_offer(self, transfer_id: str) -> bool:
        tid = str(transfer_id or "")
        entry = self._incoming.pop(tid, None)
        if not entry:
            return False
        await self._send_to_peer(
            entry["host"], entry["port"], proto.make_decline(tid), entry["peer_id"]
        )
        self._emit_progress(
            {
                "transfer_id": tid,
                "direction": "receive",
                "state": "declined",
                "kind": entry["kind"],
                "name": entry["name"],
                "transferred": 0,
                "total": entry["size"],
                "speed_bps": 0.0,
            }
        )
        return True

    async def cancel_transfer(self, transfer_id: str) -> None:
        tid = str(transfer_id or "")
        out = self._outgoing.pop(tid, None)
        if out:
            task = out.get("task")
            if task and not task.done():
                task.cancel()
            await self._send_to_peer(
                out["host"], out["port"], proto.make_cancel(tid), out["peer_id"]
            )
            self._emit_progress(
                {
                    "transfer_id": tid,
                    "direction": "send",
                    "state": "cancelled",
                    "kind": out["kind"],
                    "name": out["name"],
                    "transferred": 0,
                    "total": out["size"],
                    "speed_bps": 0.0,
                }
            )
        inc = self._incoming.pop(tid, None)
        if inc:
            part = inc.get("part_path")
            if isinstance(part, Path):
                part.unlink(missing_ok=True)
            await self._send_to_peer(
                inc["host"], inc["port"], proto.make_cancel(tid), inc["peer_id"]
            )
            self._emit_progress(
                {
                    "transfer_id": tid,
                    "direction": "receive",
                    "state": "cancelled",
                    "kind": inc["kind"],
                    "name": inc["name"],
                    "transferred": 0,
                    "total": inc["size"],
                    "speed_bps": 0.0,
                }
            )

    def handle_packet(self, peer_id: str, pkt: Dict[str, Any]) -> None:
        action = str(pkt.get("action") or "")
        payload = pkt.get("payload") or {}
        tid = str(payload.get("transfer_id") or "")
        if not proto.valid_transfer_id(tid):
            return

        if action == "offer":
            self._handle_offer(peer_id, payload)
        elif action == "accept":
            entry = self._outgoing.get(tid)
            if not entry or entry.get("state") != "waiting":
                return
            if entry["kind"] == "text":
                entry["state"] = "sent"
                self._emit_progress(
                    {
                        "transfer_id": tid,
                        "direction": "send",
                        "state": "sent",
                        "kind": "text",
                        "name": entry["name"],
                        "transferred": entry["size"],
                        "total": entry["size"],
                        "speed_bps": 0.0,
                    }
                )
            else:
                entry["state"] = "sending"
                task = asyncio.create_task(self._stream_outgoing(tid))
                entry["task"] = task
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        elif action == "decline":
            entry = self._outgoing.pop(tid, None)
            if entry:
                self._emit_progress(
                    {
                        "transfer_id": tid,
                        "direction": "send",
                        "state": "declined",
                        "kind": entry["kind"],
                        "name": entry["name"],
                        "transferred": 0,
                        "total": entry["size"],
                        "speed_bps": 0.0,
                    }
                )
        elif action == "chunk":
            self._handle_chunk(tid, payload)
        elif action == "eof":
            self._handle_eof(tid, payload)
        elif action == "done":
            entry = self._outgoing.pop(tid, None)
            if entry:
                self._emit_done(
                    {
                        "transfer_id": tid,
                        "direction": "send",
                        "kind": entry["kind"],
                        "name": entry["name"],
                        "path": entry["path"],
                        "text": entry["text"],
                        "total": entry["size"],
                    }
                )
        elif action == "cancel":
            out = self._outgoing.pop(tid, None)
            if out:
                task = out.get("task")
                if task and not task.done():
                    task.cancel()
                self._emit_progress(
                    {
                        "transfer_id": tid,
                        "direction": "send",
                        "state": "cancelled",
                        "kind": out["kind"],
                        "name": out["name"],
                        "transferred": 0,
                        "total": out["size"],
                        "speed_bps": 0.0,
                    }
                )
            inc = self._incoming.pop(tid, None)
            if inc:
                part = inc.get("part_path")
                if isinstance(part, Path):
                    part.unlink(missing_ok=True)
                self._emit_progress(
                    {
                        "transfer_id": tid,
                        "direction": "receive",
                        "state": "cancelled",
                        "kind": inc["kind"],
                        "name": inc["name"],
                        "transferred": 0,
                        "total": inc["size"],
                        "speed_bps": 0.0,
                    }
                )

    def _handle_offer(self, peer_id: str, payload: Dict[str, Any]) -> None:
        tid = str(payload.get("transfer_id") or "")
        kind = str(payload.get("kind") or "file")
        if kind not in proto.KINDS:
            return
        try:
            size = int(payload.get("size") or 0)
        except (TypeError, ValueError):
            return
        if size < 0 or size > LOCAL_MAX_BYTES:
            return
        name = proto.safe_local_name(payload.get("name"), "text.txt" if kind == "text" else "file.bin")
        conn = self.node.peers.get(peer_id) if self.node else None
        addr = (conn.writer.get_extra_info("peername") if conn and conn.writer else None) or ("", 0)
        entry = {
            "transfer_id": tid,
            "kind": kind,
            "name": name,
            "size": size,
            "text": str(payload.get("text") or "")[:proto.LOCAL_MAX_TEXT_BYTES],
            "sender_name": str(payload.get("sender_name") or peer_id),
            "sender_nid": str(payload.get("sender_nid") or ""),
            "device_name": str(payload.get("device_name") or ""),
            "peer_id": peer_id,
            "host": str(addr[0] or ""),
            "port": int(getattr(conn, "listen_port", 0) or 0),
            "state": "offered",
        }
        self._incoming[tid] = entry
        self._emit_offer(dict(entry))

    async def _stream_outgoing(self, tid: str) -> None:
        entry = self._outgoing.get(tid)
        if not entry:
            return
        path = Path(entry["path"])
        total = int(entry["size"] or 0)
        if not path.is_file():
            self._outgoing.pop(tid, None)
            self._emit_error("send", "local_file_missing", tid)
            return
        hasher = hashlib.sha256()
        sent = 0
        idx = 0
        started = time.monotonic()
        try:
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(LOCAL_CHUNK_BYTES)
                    if not chunk:
                        break
                    if tid not in self._outgoing:
                        return
                    hasher.update(chunk)
                    b64 = base64.b64encode(chunk).decode("ascii")
                    ok = await self._send_to_peer(
                        entry["host"],
                        entry["port"],
                        proto.make_chunk(tid, idx, sent, b64),
                        entry["peer_id"],
                    )
                    if not ok:
                        self._outgoing.pop(tid, None)
                        self._emit_error("send", "local_connect_failed", tid)
                        return
                    sent += len(chunk)
                    idx += 1
                    elapsed = max(0.05, time.monotonic() - started)
                    self._emit_progress(
                        {
                            "transfer_id": tid,
                            "direction": "send",
                            "state": "sending",
                            "kind": entry["kind"],
                            "name": entry["name"],
                            "transferred": sent,
                            "total": total,
                            "speed_bps": sent / elapsed,
                        }
                    )
                    if idx % 16 == 0:
                        await asyncio.sleep(0.01)
            digest = hasher.hexdigest()
            await self._send_to_peer(
                entry["host"], entry["port"], proto.make_eof(tid, digest), entry["peer_id"]
            )
            self._emit_progress(
                {
                    "transfer_id": tid,
                    "direction": "send",
                    "state": "sent",
                    "kind": entry["kind"],
                    "name": entry["name"],
                    "transferred": sent,
                    "total": total,
                    "speed_bps": sent / max(0.05, time.monotonic() - started),
                }
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.debug("local outgoing stream failed", exc_info=True)
            self._outgoing.pop(tid, None)
            self._emit_error("send", "local_connect_failed", tid)

    def _handle_chunk(self, tid: str, payload: Dict[str, Any]) -> None:
        entry = self._incoming.get(tid)
        if not entry or entry.get("state") != "receiving":
            return
        part = entry.get("part_path")
        if not isinstance(part, Path):
            return
        try:
            raw = base64.b64decode(str(payload.get("data_b64") or ""), validate=True)
        except Exception:
            return
        new_total = int(entry.get("received") or 0) + len(raw)
        if new_total > int(entry.get("size") or 0) or new_total > LOCAL_MAX_BYTES:
            part.unlink(missing_ok=True)
            self._incoming.pop(tid, None)
            self._emit_error("receive", "local_too_large", tid)
            return
        try:
            with part.open("ab") as fh:
                fh.write(raw)
            entry["hasher"].update(raw)
        except OSError:
            part.unlink(missing_ok=True)
            self._incoming.pop(tid, None)
            self._emit_error("receive", "local_write_failed", tid)
            return
        entry["received"] = new_total
        elapsed = max(0.05, time.monotonic() - float(entry.get("started") or time.monotonic()))
        self._emit_progress(
            {
                "transfer_id": tid,
                "direction": "receive",
                "state": "receiving",
                "kind": entry["kind"],
                "name": entry["name"],
                "transferred": new_total,
                "total": int(entry.get("size") or 0),
                "speed_bps": new_total / elapsed,
            }
        )

    def _handle_eof(self, tid: str, payload: Dict[str, Any]) -> None:
        entry = self._incoming.pop(tid, None)
        if not entry or entry.get("state") != "receiving":
            return
        part = entry.get("part_path")
        dest = entry.get("dest_path")
        if not isinstance(part, Path) or not isinstance(dest, Path):
            return
        expected_sha = str(payload.get("sha256") or "")
        actual_sha = entry["hasher"].hexdigest()
        if expected_sha and expected_sha != actual_sha:
            part.unlink(missing_ok=True)
            self._emit_error("receive", "local_corrupt", tid)
            return
        try:
            part.replace(dest)
        except OSError:
            part.unlink(missing_ok=True)
            self._emit_error("receive", "local_write_failed", tid)
            return
        asyncio.create_task(
            self._send_to_peer(
                entry["host"], entry["port"], proto.make_done(tid), entry["peer_id"]
            )
        )
        self._emit_done(
            {
                "transfer_id": tid,
                "direction": "receive",
                "kind": entry["kind"],
                "name": dest.name,
                "path": str(dest),
                "text": "",
                "total": int(entry.get("received") or 0),
                "sender": entry["sender_name"],
            }
        )

    async def stop(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        self._tasks.clear()
        for entry in list(self._incoming.values()):
            part = entry.get("part_path")
            if isinstance(part, Path):
                part.unlink(missing_ok=True)
        self._incoming.clear()
        self._outgoing.clear()
