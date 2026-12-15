"""Qt NetworkThread bridging asyncio FinetNode to the UI."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import traceback
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QThread, pyqtSignal

from finet.core import devices_mesh
from finet.core.account import Account
from finet.core.config import DEFAULT_TCP_PORT, MESH_TOPIC_BAYEVERY, PROTOCOL_SERVER, PROTOCOL_SYNC, PROTOCOL_T2T, env_port
from finet.network.drop_manager import DropManager
from finet.network.node import FinetNode
from finet.network.protocols.drop import PROTOCOL_DROP
from finet.storage.db import (
    Database,
    FULL_HISTORY_ROWS,
    HISTORY_PAGE_ROWS,
    OUTBOX_TTL,
    account_db_path,
)

logger = logging.getLogger("finet.network_thread")

STATUS_INTERVAL = 0.5

LAN_POLL_TICKS = 4


class NetworkThread(QThread):
    status_changed = pyqtSignal(str)
    peer_found = pyqtSignal(dict)
    peer_lost = pyqtSignal(str)
    packet_received = pyqtSignal(str, dict)
    bayevery_message = pyqtSignal(dict)
    error = pyqtSignal(str)
    ready = pyqtSignal()
    nid_lookup = pyqtSignal(str, object)
    connections_changed = pyqtSignal(dict)
    public_servers_changed = pyqtSignal(list)
    fields_changed = pyqtSignal(list)
    field_roles_changed = pyqtSignal(dict)
    network_status = pyqtSignal(dict)
    server_upload_progress = pyqtSignal(dict)
    t2t_file_progress = pyqtSignal(dict)
    screen_track_ready = pyqtSignal(str, str, object)
    servers_restored = pyqtSignal(list)
    chat_states_ready = pyqtSignal(list)
    chat_unread_changed = pyqtSignal(str, int)
    history_searched = pyqtSignal(str, list)
    history_loaded = pyqtSignal(str, list)
    contacts_loaded = pyqtSignal(list)
    contact_history = pyqtSignal(str, list)
    outbox_changed = pyqtSignal(list)
    outbox_retry = pyqtSignal(list)
    drop_shared = pyqtSignal(dict)
    drop_progress = pyqtSignal(dict)
    drop_done = pyqtSignal(dict)
    drop_error = pyqtSignal(dict)
    media_history_changed = pyqtSignal(list, list)
    drop_history_changed = pyqtSignal(list)
    t2t_pin_changed = pyqtSignal(str, object)
    t2t_reaction_changed = pyqtSignal(str, str)
    t2t_msg_deleted = pyqtSignal(str, str)
    t2t_msg_edited = pyqtSignal(str, str, str)
    t2t_chat_cleared = pyqtSignal(str)
    device_revoked_self = pyqtSignal(str)
    device_sync = pyqtSignal(dict)
    devices_updated = pyqtSignal(list)
    transfers_changed = pyqtSignal(list)

    def __init__(self, account: Account, parent=None, identity_secret: bytes | None = None):
        super().__init__(parent)
        self.account = account
        self.identity_secret = identity_secret
        self.port = env_port("FINET_PORT", DEFAULT_TCP_PORT)
        self.node: Optional[FinetNode] = None
        self.db = Database(
            path=account_db_path(account),
            secret=self.identity_secret,
            owner=account,
        )
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._queue: Optional[asyncio.Queue] = None
        self._transfer_tasks: set[asyncio.Task] = set()
        self._status_task: Optional[asyncio.Task] = None
        self._outbox_task: Optional[asyncio.Task] = None
        self._lan_emitted: set[str] = set()
        self.drop: Optional[DropManager] = None
        self._connections_sig: Optional[tuple] = None
        self._lanes: Dict[tuple, list] = {}
        self._stop_requested: bool = False

    def run(self) -> None:
        try:
            self._loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._loop)
            self._queue = asyncio.Queue()
            self._loop.run_until_complete(self._main())
        except Exception as e:
            self.error.emit(str(e))
            logger.error(traceback.format_exc())
        finally:
            loop, self._loop = self._loop, None
            self._queue = None
            if loop:
                loop.close()

    async def _main(self) -> None:
        if self._stop_requested:
            return
        await self.db.open()
        if self._stop_requested:
            await self.db.close()
            return
        try:
            await self.db.purge_self_contacts()
        except Exception:
            logger.debug("self-contact purge failed", exc_info=True)
        self.node = FinetNode(
            self.account, port=self.port, identity_secret=self.identity_secret
        )
        self.node.on_status = lambda s: self.status_changed.emit(s)
        self.node.on_self_revoked = lambda dev_id: self.device_revoked_self.emit(dev_id)
        self.node.on_devices_changed = lambda rows: self.devices_updated.emit(rows)
        self.node.on_own_device_connected = lambda _dev: self._spawn(
            self._push_sync_bundle, key=("sync",)
        )
        self.node.on_peer = self._on_node_peer
        self.node.on_peer_lost = lambda pid: self.peer_lost.emit(pid)
        self.node.on_packet = self._on_packet
        self.drop = DropManager(
            self.node,
            self.account,
            on_shared=self.drop_shared.emit,
            on_progress=self.drop_progress.emit,
            on_done=self._on_drop_done,
            on_error=self._on_drop_error,
        )
        self.drop.start()
        await self.node.start()
        if self._stop_requested:
            if self.drop:
                await self.drop.stop()
                self.drop = None
            await self.node.stop()
            await self.db.close()
            return
        from finet.network import fw

        def _firewall_ready(ok: bool) -> None:
            self.node.inbound_allowed = bool(ok)

        fw.ensure_inbound_async(_firewall_ready)
        try:
            for saved in list(getattr(self.account, "saved_networks", []) or []):
                net_id = (saved or {}).get("id")
                if net_id:
                    self.node.join_network(net_id, (saved or {}).get("name", ""))
            active = getattr(self.account, "active_network_id", "") or ""
            if active:
                self.node.set_active_network(active)
        except Exception:
            logger.debug("saved_networks rejoin failed", exc_info=True)
        try:
            saved_servers = await self.db.list_servers()
            for row in saved_servers:
                sid = str(row.get("id") or "")
                if not sid:
                    continue
                try:
                    row["messages"] = await self.db.get_server_messages(sid)
                except Exception:
                    logger.debug("room history restore failed for %s", sid, exc_info=True)
                    row["messages"] = []
        except Exception:
            logger.debug("saved servers restore failed", exc_info=True)
            saved_servers = []
        self.servers_restored.emit(saved_servers)
        try:
            self.chat_states_ready.emit(await self.db.list_chat_states())
        except Exception:
            logger.debug("chat state emit failed", exc_info=True)
        await self._emit_transfers()
        await self._outbox_snapshot()
        self._emit_connections()
        self._emit_status()
        self._status_task = asyncio.create_task(self._status_loop())
        self._outbox_task = asyncio.create_task(self._outbox_loop())
        self.ready.emit()
        queue = self._queue
        assert queue is not None
        while not self._stop_requested:
            cmd = await queue.get()
            if cmd is None:
                break
            try:
                await self._handle_cmd(cmd)
            except Exception as e:
                self.error.emit(str(e))
                logger.error(traceback.format_exc())
        if self._status_task:
            self._status_task.cancel()
        if self._outbox_task:
            self._outbox_task.cancel()
        for task in list(self._transfer_tasks):
            task.cancel()
        pending = list(self._transfer_tasks)
        if self._status_task:
            pending.append(self._status_task)
        if self._outbox_task:
            pending.append(self._outbox_task)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if self.drop:
            await self.drop.stop()
            self.drop = None
        await self.node.stop()
        await self.db.close()

    def _on_node_peer(self, peer: Dict) -> None:
        if peer.get("mode") == "locals" or peer.get("peer_key"):
            key = peer.get("peer_key") or f"{peer.get('linklocal')}|{peer.get('host')}:{peer.get('port')}"
            self._lan_emitted.add(key)
        self.peer_found.emit(peer)

    def _on_packet(self, peer_id: str, packet: Dict) -> None:
        if packet.get("action") == "bayevery":
            self.bayevery_message.emit(packet.get("payload") or {})
        if packet.get("protocol") == PROTOCOL_DROP:
            if self.drop is not None:
                self.drop.handle_packet(peer_id, packet)
            return
        if packet.get("protocol") == PROTOCOL_SYNC:
            self._post(lambda p=dict(packet): asyncio.create_task(self._apply_device_sync(p)))
            return
        self.packet_received.emit(peer_id, packet)

    async def _apply_device_sync(self, packet: Dict[str, Any]) -> None:
        action = str(packet.get("action") or "")
        payload = packet.get("payload") or {}
        if not isinstance(payload, dict):
            return
        try:
            if action == "mark_read":
                cid = str(payload.get("chat_id") or "")
                if cid:
                    await self.db.mark_read(cid)
                    self.chat_unread_changed.emit(cid, 0)
            elif action == "save_contact":
                contact = payload.get("contact")
                if isinstance(contact, dict) and contact.get("id"):
                    await self.db.upsert_contact(contact)
            elif action == "save_t2t_msg":
                await self.db.add_message(
                    str(payload.get("msg_id") or ""),
                    str(payload.get("contact_id") or ""),
                    str(payload.get("direction") or "out"),
                    str(payload.get("body") or ""),
                    str(payload.get("kind") or "text"),
                    payload.get("meta"),
                    payload.get("ts"),
                )
            elif action == "t2t_reaction":
                mid = str(payload.get("msg_id") or "")
                cid = str(payload.get("contact_id") or payload.get("chat_id") or "")
                if mid and await self.db.set_message_reaction(
                    mid,
                    str(payload.get("role") or "out"),
                    str(payload.get("emoji") or ""),
                    cid,
                ):
                    self.t2t_reaction_changed.emit(cid, mid)
            elif action == "delete_contact":
                cid = str(payload.get("contact_id") or "")
                if cid and await self.db.delete_contact(cid):
                    self.chat_unread_changed.emit(cid, 0)
            elif action == "clear_t2t_chat":
                cid = str(payload.get("contact_id") or "")
                if cid:
                    await self.db.clear_messages(cid)
                    self.t2t_chat_cleared.emit(cid)
            elif action == "delete_t2t_msg":
                mid = str(payload.get("msg_id") or "")
                cid = str(payload.get("contact_id") or "")
                direction = str(payload.get("direction") or "")
                if mid and await self.db.delete_message(mid, contact_id=cid, direction=direction):
                    await self.db.outbox_remove(mid)
                    if cid:
                        self.t2t_msg_deleted.emit(cid, mid)
            elif action == "edit_t2t_msg":
                mid = str(payload.get("msg_id") or "")
                cid = str(payload.get("contact_id") or "")
                direction = str(payload.get("direction") or "")
                new_text = str(payload.get("text") or "")
                if mid and new_text and await self.db.update_message_body(
                    mid, new_text, edited=True, contact_id=cid, direction=direction
                ):
                    if cid:
                        self.t2t_msg_edited.emit(cid, mid, new_text)
            elif action == "t2t_pin_set":
                cid = str(payload.get("contact_id") or "")
                if cid:
                    await self.db.t2t_pin_set(
                        cid,
                        str(payload.get("msg_id") or ""),
                        str(payload.get("text") or ""),
                        str(payload.get("sender_name") or ""),
                        payload.get("ts"),
                    )
                    self.t2t_pin_changed.emit(cid, await self.db.t2t_pin_get(cid))
            elif action == "t2t_pin_clear":
                cid = str(payload.get("contact_id") or "")
                if cid:
                    await self.db.t2t_pin_clear(cid)
                    self.t2t_pin_changed.emit(cid, None)
            elif action == "sync_devices":
                rows = payload.get("devices") or []
                if devices_mesh.merge_devices(self.account, rows):
                    self.devices_updated.emit(devices_mesh.devices(self.account))
                own_dev = str(getattr(self.account, "device_id", "") or "").strip()
                if own_dev:
                    mine = devices_mesh.find_device(self.account, own_dev)
                    if mine and mine.get("revoked"):
                        self.device_revoked_self.emit(own_dev)
                        if self.node:
                            await self.node.stop()
            elif action == "sync_transfer":
                tr = payload.get("transfer")
                if isinstance(tr, dict) and tr.get("id"):
                    if str(tr.get("state") or "") == "deleted":
                        await self.db.transfer_delete(str(tr["id"]))
                    else:
                        await self.db.transfer_upsert(tr)
                    await self._emit_transfers()
            elif action == "sync_bundle":
                devs = payload.get("devices")
                if isinstance(devs, list) and devices_mesh.merge_devices(self.account, devs):
                    self.devices_updated.emit(devices_mesh.devices(self.account))
                for c in payload.get("contacts") or []:
                    if isinstance(c, dict) and c.get("id"):
                        await self.db.upsert_contact(c)
                for m in payload.get("messages") or []:
                    if isinstance(m, dict) and m.get("id") and m.get("contact_id"):
                        await self.db.add_message(
                            str(m["id"]),
                            str(m["contact_id"]),
                            str(m.get("direction") or "out"),
                            str(m.get("body") or ""),
                            str(m.get("kind") or "text"),
                            m.get("meta"),
                            m.get("ts"),
                        )
                for p in payload.get("pins") or []:
                    if isinstance(p, dict) and p.get("contact_id") and p.get("msg_id"):
                        await self.db.t2t_pin_set(
                            str(p["contact_id"]),
                            str(p["msg_id"]),
                            str(p.get("text") or ""),
                            str(p.get("sender_name") or ""),
                            p.get("ts"),
                        )
                for tr in payload.get("transfers") or []:
                    if isinstance(tr, dict) and tr.get("id"):
                        await self.db.transfer_upsert(tr)
                await self._emit_transfers()
        except Exception:
            logger.debug("device sync apply failed for %s", action, exc_info=True)
            return
        self.device_sync.emit({"action": action, "payload": payload})

    def stop_network(self) -> None:
        self._stop_requested = True
        if self._loop and self._queue:
            self._post(self._queue.put_nowait, None)

    def submit(self, cmd: Dict[str, Any]) -> None:
        if self._loop and self._queue:
            self._post(self._queue.put_nowait, cmd)

    def _post(self, callback, *args) -> None:
        """Hand work to the asyncio thread, tolerating a loop that already closed.

        A GUI timer (the Fi.Servers refresh is one) can fire in the window
        between the shutdown of this thread's loop and the destruction of the
        window that owns it.  ``call_soon_threadsafe`` then raises
        ``RuntimeError: Event loop is closed`` *on the GUI thread*, inside a Qt
        slot, which PyQt turns into a process abort with no traceback.
        """
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(callback, *args)
        except RuntimeError:
            logger.debug("dropped network command: the event loop is closed")

    def _emit_connections(self) -> None:
        if not self.node:
            return
        try:
            snapshot = {
                "networks": self.node.list_networks(),
                "active": self.node.active_network_id or "",
            }
            self._connections_sig = self._connections_signature(snapshot)
            self.connections_changed.emit(snapshot)
        except Exception:
            logger.debug("connections snapshot failed", exc_info=True)

    @staticmethod
    def _connections_signature(snapshot: dict) -> tuple:
        """Cheap identity of a roster snapshot, so unchanged ticks stay silent."""
        return (
            snapshot.get("active") or "",
            tuple(
                (
                    net.get("id"),
                    net.get("name"),
                    net.get("owner_nid"),
                    tuple(
                        sorted(
                            (
                                member.get("nid"),
                                bool(member.get("online")),
                                bool(member.get("owner")),
                                bool(member.get("encrypted")),
                                member.get("peer_id") or "",
                                member.get("name") or "",
                            )
                            for member in net.get("members") or []
                        )
                    ),
                )
                for net in snapshot.get("networks") or []
            ),
        )

    def _emit_connections_if_changed(self) -> None:
        """Push the roster as members come online, not only after a command.

        The status loop already ticks twice a second; using it for the overlay
        roster is what turns the member list from a snapshot into a live view.
        """
        node = self.node
        if not node:
            return
        try:
            snapshot = {
                "networks": node.list_networks(),
                "active": node.active_network_id or "",
            }
            signature = self._connections_signature(snapshot)
            if signature == self._connections_sig:
                return
            self._connections_sig = signature
            self.connections_changed.emit(snapshot)
        except Exception:
            logger.debug("connections refresh failed", exc_info=True)

    def _emit_status(self) -> None:
        if not self.node:
            return
        try:
            self.network_status.emit(self.node.network_status())
        except Exception:
            logger.debug("network status snapshot failed", exc_info=True)

    async def _status_loop(self) -> None:
        """Push a status snapshot several times a second for the Settings panel.

        The DHT counters are the reason this is fast.  Discovery is bursty —
        a node can go from "searching" to "connected, N Fi.Net nodes visible"
        inside a second — and a two-second poll made the panel lag behind the
        network it was describing, which reads as "it isn't working" while it
        demonstrably is.  The snapshot is a handful of in-memory dict builds,
        so a sub-second cadence costs nothing measurable.
        """
        ticks = 0
        while True:
            await asyncio.sleep(STATUS_INTERVAL)
            self._emit_status()
            self._emit_connections_if_changed()
            ticks += 1
            if ticks % LAN_POLL_TICKS == 0:
                self._emit_lan_peers()
                self._emit_fields_if_changed()

    async def _outbox_loop(self) -> None:
        """Hand due messages back to the UI for another encrypted send.

        The outbox is only useful if it survives a restart *and* wakes up on
        its own afterwards: an app left open overnight must retry the message
        its recipient never acknowledged.
        """
        while True:
            await asyncio.sleep(10.0)
            try:
                failed = await self.db.outbox_expire(OUTBOX_TTL)
                rows = await self.db.outbox_pending()
                for row in rows:
                    attempts = int(row.get("attempts") or 0)
                    await self.db.outbox_mark_attempt(
                        str(row.get("id") or ""), min(3600.0, 30.0 * (2 ** min(attempts, 7)))
                    )
                if rows:
                    self.outbox_retry.emit(rows)
                if rows or failed:
                    await self._outbox_snapshot()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("outbox retry loop failed", exc_info=True)

    def _emit_lan_peers(self) -> None:
        """Re-announce LAN nodes the UI has not been told about yet.

        ``peer_found`` fires once per node from the discovery thread.  If the UI
        was not listening yet — or a handler raised — that node stayed invisible
        for the whole session, which reads as "Fi.Net does not see the LAN".
        """
        node = self.node
        if not node:
            return
        try:
            peers = node.list_lan_peers()
        except Exception:
            logger.debug("LAN peer poll failed", exc_info=True)
            return
        for peer in peers:
            key = peer.get("peer_key") or f"{peer.get('linklocal')}|{peer.get('host')}:{peer.get('port')}"
            if key in self._lan_emitted:
                continue
            self._lan_emitted.add(key)
            try:
                self.peer_found.emit(peer)
            except Exception:
                logger.debug("peer_found emit failed", exc_info=True)

    # ── non-blocking commands ────────────────────────────────────────────────
    def _spawn(self, factory, key: Optional[tuple] = None) -> None:
        async def run() -> None:
            lane = self._enter_lane(key) if key is not None else None
            try:
                if lane is None:
                    await factory()
                else:
                    async with lane:
                        await factory()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("network command failed: %s", exc, exc_info=True)
            finally:
                if key is not None:
                    self._leave_lane(key)

        task = asyncio.create_task(run())
        self._transfer_tasks.add(task)
        task.add_done_callback(self._transfer_tasks.discard)

    def _enter_lane(self, key: tuple) -> asyncio.Lock:
        entry = self._lanes.get(key)
        if entry is None:
            entry = self._lanes[key] = [asyncio.Lock(), 0]
        entry[1] += 1
        return entry[0]

    def _leave_lane(self, key: tuple) -> None:
        entry = self._lanes.get(key)
        if entry is None:
            return
        entry[1] -= 1
        if entry[1] <= 0:
            self._lanes.pop(key, None)

    async def _send_peer(self, peer_id: str, packet: Dict[str, Any]) -> None:
        node = self.node
        assert node
        if await node.send_to_peer(peer_id, packet):
            return
        if await self._await_peer(peer_id) and await node.send_to_peer(peer_id, packet):
            return
        logger.debug("send_peer: %s unreachable, dropped %s", peer_id, packet.get("action"))

    async def _await_peer(self, peer_id: str, timeout: float = 12.0) -> bool:
        node = self.node
        assert node
        deadline = time.monotonic() + timeout
        while peer_id not in node.peers:
            if not node._dialing or time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.1)
        return peer_id in node.peers

    async def _send_t2t(
        self, by: str, target: str, packet: Dict[str, Any], outbox: Optional[Dict[str, Any]] = None
    ) -> None:
        node = self.node
        assert node
        outbox_id = ""
        if outbox:
            outbox_id = str(outbox.get("msg_id") or "")
            try:
                await self.db.outbox_enqueue(
                    outbox_id,
                    str(outbox.get("contact_id") or ""),
                    str(outbox.get("mode") or "enet"),
                    str(outbox.get("target") or target),
                    str(outbox.get("body") or ""),
                    str(outbox.get("kind") or "text"),
                    outbox.get("meta") or {},
                    outbox.get("ts"),
                    "queued",
                )
            except Exception:
                logger.debug("outbox enqueue failed for %s", outbox_id, exc_info=True)
        if by == "nid":
            sent = await node.send_to_nid(target, packet)
        else:
            sent = await node.send_to_linklocal(target, packet)
        if not sent and packet.get("protocol") == PROTOCOL_T2T:
            await node.broadcast(packet)
            await node._broadcast_udp_known(packet)
        if not outbox_id:
            return
        try:
            if sent:
                await self.db.outbox_set_status(outbox_id, "sent")
            else:
                await self.db.outbox_mark_attempt(outbox_id, 20.0)
            await self._outbox_snapshot()
        except Exception:
            logger.debug("outbox update failed for %s", outbox_id, exc_info=True)

    async def _outbox_enqueue(self, cmd: Dict[str, Any]) -> None:
        await self.db.outbox_enqueue(
            str(cmd.get("msg_id") or ""),
            str(cmd.get("contact_id") or ""),
            str(cmd.get("mode") or "enet"),
            str(cmd.get("target") or ""),
            str(cmd.get("body") or ""),
            str(cmd.get("kind") or "text"),
            cmd.get("meta") or {},
            cmd.get("ts"),
            str(cmd.get("status") or "queued"),
            next_try_ts=float(cmd.get("next_try_ts") or 0.0),
        )
        await self._outbox_snapshot()

    async def _outbox_status(self, cmd: Dict[str, Any]) -> None:
        changed = await self.db.outbox_set_status(
            str(cmd.get("msg_id") or ""), str(cmd.get("status") or "")
        )
        if changed:
            await self._outbox_snapshot()

    async def _outbox_drop(self, cmd: Dict[str, Any]) -> None:
        await self.db.outbox_remove(str(cmd.get("msg_id") or ""))
        await self._outbox_snapshot()

    async def _outbox_snapshot(self) -> None:
        try:
            self.outbox_changed.emit(await self.db.outbox_list())
        except Exception:
            logger.debug("outbox snapshot failed", exc_info=True)

    async def _lookup_nid(self, nid: str) -> None:
        node = self.node
        assert node
        rec = node.find_peer_by_nid(nid)
        if rec is None:
            try:
                rec = await node.resolve_nid(nid)
            except Exception:
                logger.debug("worldwide lookup failed for %s", nid, exc_info=True)
                rec = None
        self.nid_lookup.emit(nid, rec)

    async def _emit_transfers(self) -> None:
        try:
            rows = await self.db.transfer_list()
            self.transfers_changed.emit(rows)
        except Exception:
            logger.debug("emit transfers failed", exc_info=True)

    async def _push_sync_bundle(self) -> None:
        if not self.node or not self.db:
            return
        try:
            contacts = await self.db.list_contacts()
            recent_msgs: List[Dict[str, Any]] = []
            pins: List[Dict[str, Any]] = []
            for c in contacts[:30]:
                cid = str(c.get("id") or "")
                if not cid:
                    continue
                recent_msgs.extend(await self.db.get_messages(cid, limit=25))
                pin = await self.db.t2t_pin_get(cid)
                if pin:
                    pins.append(pin)
            transfers = await self.db.transfer_list(states=["paused", "queued"])
            bundle = {
                "devices": devices_mesh.devices(self.account),
                "contacts": contacts[:80],
                "messages": recent_msgs[-150:],
                "pins": pins[:30],
                "transfers": transfers[:30],
            }
            await self.node.broadcast_own_devices(
                {"protocol": PROTOCOL_SYNC, "action": "sync_bundle", "payload": bundle}
            )
        except Exception:
            logger.debug("push sync bundle failed", exc_info=True)

    def _on_drop_done(self, ev: Dict[str, Any]) -> None:
        self.drop_done.emit(ev)
        if isinstance(ev, dict) and self._loop and self.db:
            self._spawn(lambda row=dict(ev): self._record_drop_event(row, "done"), key=("history",))
            did = str(ev.get("drop_id") or "")
            if did:
                self._spawn(lambda d=did: self._finish_transfer_row(d), key=("transfers",))

    async def _finish_transfer_row(self, tid: str) -> None:
        try:
            await self.db.transfer_delete(tid)
            await self._emit_transfers()
        except Exception:
            logger.debug("finish transfer row failed", exc_info=True)

    def _on_drop_error(self, ev: Dict[str, Any]) -> None:
        self.drop_error.emit(ev)
        if isinstance(ev, dict) and self._loop and self.db:
            self._spawn(lambda row=dict(ev): self._record_drop_event(row, "failed"), key=("history",))

    async def _record_drop_event(self, ev: Dict[str, Any], default_status: str) -> None:
        try:
            did = str(ev.get("drop_id") or ev.get("id") or f"drop-{int(time.time() * 1000)}")
            await self.db.drop_history_add(
                did,
                str(ev.get("direction") or "in"),
                str(ev.get("name") or ""),
                int(ev.get("size") or 0),
                str(ev.get("transport") or ""),
                str(ev.get("state") or default_status),
                str(ev.get("path") or ev.get("local_path") or ""),
                str(ev.get("peer") or ""),
                time.time(),
            )
            self.drop_history_changed.emit(await self.db.drop_history_list())
        except Exception:
            logger.debug("record drop history failed", exc_info=True)

    async def _emit_media_history(self) -> None:
        try:
            sent = await self.db.media_history_list("out")
            recv = await self.db.media_history_list("in")
            self.media_history_changed.emit(sent, recv)
        except Exception:
            logger.debug("emit media history failed", exc_info=True)

    async def _emit_drop_history(self) -> None:
        try:
            self.drop_history_changed.emit(await self.db.drop_history_list())
        except Exception:
            logger.debug("emit drop history failed", exc_info=True)
    async def _drop_share(self, cmd: Dict[str, Any]) -> None:
        if self.drop is None:
            return
        paths = cmd.get("paths")
        if isinstance(paths, list) and paths and hasattr(self.drop, "share_paths"):
            await self.drop.share_paths([str(p) for p in paths if str(p or "").strip()])
            return
        path = str(cmd.get("path") or "")
        if path:
            await self.drop.share_path(path)
        else:
            await self.drop.share_text(str(cmd.get("text") or ""), str(cmd.get("name") or ""))

    async def _drop_accept(self, cmd: Dict[str, Any]) -> None:
        if self.drop is None:
            return
        await self.drop.accept(str(cmd.get("code") or ""), str(cmd.get("dest") or ""))

    async def _drop_cancel(self, cmd: Dict[str, Any]) -> None:
        if self.drop is None:
            return
        await self.drop.cancel(str(cmd.get("drop_id") or ""), str(cmd.get("direction") or ""))

    async def _drop_allow_inbound(self, cmd: Dict[str, Any]) -> None:
        if self.drop is None:
            return
        await asyncio.to_thread(
            self.drop.allow_web_inbound, str(cmd.get("drop_id") or "")
        )

    async def _allow_inbound(self) -> None:
        """Open the node's TCP port in the firewall; the prompt blocks, so it
        runs off the event loop and the status is pushed afterwards."""
        node = self.node
        if node is None:
            return
        await asyncio.to_thread(node.allow_inbound)
        self._emit_status()

    async def _bayevery(self, cmd: Dict[str, Any]) -> None:
        node = self.node
        assert node
        if cmd.get("presence"):
            payload = dict(cmd.get("presence") or {})
            payload.setdefault("msg_id", f"presence-{self.account.nid}-{int(time.time() * 1000)}")
            payload.setdefault("kind", "presence")
            env = node.gossip.make_envelope(MESH_TOPIC_BAYEVERY, payload, node.peer_id)
            node.gossip.remember(env["msg_id"])
            node._cache_gossip(env)
            self.bayevery_message.emit(env)
            packet = {"action": "gossip", "protocol": "finet/gossip", "payload": env}
            await node.broadcast(packet)
            await node._broadcast_udp_known(packet)
        else:
            env = await node.publish_bayevery(
                cmd.get("text", ""), cmd.get("attachment"), reply_to=cmd.get("reply_to")
            )
            self.bayevery_message.emit(env)

    async def _refresh_discovery(self) -> None:
        """Force every discovery path now, then push fresh snapshots.

        The settings and Fi.Connections Refresh buttons both land here.  The
        node work runs off the command pump so a slow dial cannot hold up chat
        or voice commands.
        """
        node = self.node
        if not node:
            return
        await node.refresh_discovery()
        self._connections_sig = None
        self._emit_status()
        self._emit_connections()

    async def _refresh_public_servers(self) -> None:
        """Re-query the network for joinable servers, then publish the list.

        Spawned rather than awaited inline: the round waits on handshakes, and the
        command pump must stay free for chat and voice meanwhile.
        """
        node = self.node
        if not node:
            return
        try:
            servers = await node.refresh_public_servers()
        except Exception as exc:  # noqa: BLE001 - the button must not kill the loop
            logger.debug("forced public server refresh failed", exc_info=True)
            self.error.emit(f"public_server_refresh_failed: {exc}")
            return
        self.public_servers_changed.emit(servers)
        self._emit_fields_if_changed(force=True)

    # ── Fields ───────────────────────────────────────────────────────────────
    def _emit_fields_if_changed(self, force: bool = False) -> None:
        """Push the field list and caretaker roles when they actually move."""
        node = self.node
        if not node:
            return
        try:
            snapshot = node.field_snapshot()
            roles = node.field_roles()
        except Exception:
            logger.debug("field snapshot failed", exc_info=True)
            return
        signature = tuple(
            (
                rec.get("field_id"),
                rec.get("name"),
                rec.get("avatar"),
                rec.get("online"),
                rec.get("total"),
                rec.get("protected"),
                rec.get("joined"),
                rec.get("role"),
                (rec.get("caretaker") or {}).get("nid"),
                (rec.get("caretaker") or {}).get("caretaker_name"),
                tuple(rec.get("network") or ()),
            )
            for rec in snapshot
        )
        role_signature = tuple(
            (fid, info.get("role"), info.get("caretaker_nid"), info.get("caretaker_peer"),
             info.get("caretaker_name"), info.get("host"), info.get("port"), info.get("online"), info.get("total"))
            for fid, info in sorted(roles.items())
        )
        previous = getattr(self, "_fields_sig", None)
        if force or signature != previous:
            self._fields_sig = signature
            self.fields_changed.emit(snapshot)
        if force or role_signature != getattr(self, "_field_roles_sig", None):
            self._field_roles_sig = role_signature
            self.field_roles_changed.emit(roles)

    async def _refresh_fields_round(self) -> None:
        """Ask the mesh for fields, then publish what came back.

        Like the public-server refresh, this wakes the bootstrap probe and
        broadcasts one hello, because a field published seconds ago has to
        reach us through gossip before it can be dialled.
        """
        node = self.node
        if not node:
            return
        try:
            node._announce_fields()
            node._bootstrap_wake.set()
            await node.broadcast(node._hello())
        except Exception:
            logger.debug("field refresh round failed", exc_info=True)
        await asyncio.sleep(node.PUBLIC_SERVERS_REFRESH_WAIT)
        self._emit_fields_if_changed(force=True)

    async def _broadcast(self, packet: Dict[str, Any]) -> None:
        node = self.node
        assert node
        await node.broadcast(packet)
        if packet.get("protocol") in (PROTOCOL_SERVER, PROTOCOL_T2T, "finet/gossip"):
            await node._broadcast_udp_known(packet)

    async def _handle_cmd(self, cmd: Dict[str, Any]) -> None:
        assert self.node
        op = cmd.get("op")
        if op == "dial":
            host, port = cmd["host"], int(cmd["port"])
            self._spawn(lambda: self.node.dial(host, port))
        elif op == "send_nid":
            nid, packet = cmd["nid"], cmd["packet"]
            outbox = cmd.get("outbox") or None
            self._spawn(
                lambda: self._send_t2t("nid", nid, packet, outbox),
                key=("to", "nid", nid),
            )
        elif op == "send_linklocal":
            linklocal, packet = cmd["linklocal"], cmd["packet"]
            outbox = cmd.get("outbox") or None
            self._spawn(
                lambda: self._send_t2t("ll", linklocal, packet, outbox),
                key=("to", "ll", linklocal),
            )
        elif op == "outbox_enqueue":
            self._spawn(lambda: self._outbox_enqueue(cmd), key=("outbox",))
        elif op == "outbox_status":
            self._spawn(lambda: self._outbox_status(cmd), key=("outbox",))
        elif op == "outbox_list":
            self._spawn(self._outbox_snapshot, key=("outbox",))
        elif op == "outbox_drop":
            self._spawn(lambda: self._outbox_drop(cmd), key=("outbox",))
        elif op == "stream_t2t_file":
            task = asyncio.create_task(self._stream_t2t_file(cmd))
            self._transfer_tasks.add(task)
            task.add_done_callback(self._transfer_tasks.discard)
        elif op == "stream_server_file":
            task = asyncio.create_task(self._stream_server_file(cmd))
            self._transfer_tasks.add(task)
            task.add_done_callback(self._transfer_tasks.discard)
        elif op == "send_peer":
            peer_id, packet = cmd["peer_id"], cmd["packet"]
            self._spawn(lambda: self._send_peer(peer_id, packet), key=("to", "peer", peer_id))
        elif op == "bayevery":
            self._spawn(lambda: self._bayevery(cmd), key=("bay",))
        elif op == "profile_changed":
            self._spawn(self.node.announce_profile_changed, key=("profile_changed",))
        elif op == "host_server":
            self.node.register_hosted_server(cmd["server"])
        elif op == "broadcast":
            packet = cmd["packet"]
            self._spawn(lambda: self._broadcast(packet), key=("broadcast",))
        elif op == "relay_server":
            sid, packet, exclude = cmd["server_id"], cmd["packet"], set(cmd.get("exclude") or [])
            self._spawn(lambda: self.node.relay_server(sid, packet, exclude), key=("room", sid))
        elif op == "ingest_file_chunk":
            sid, payload = cmd["server_id"], cmd["payload"]
            self._spawn(lambda: self.node.ingest_file_chunk(sid, payload), key=("room", sid))
        elif op == "server_host":
            self.node.remember_server_host(cmd["server_id"], cmd["peer_id"])
        elif op == "server_room_key":
            self.node.remember_server_room_key(cmd["server_id"], cmd.get("room_key", ""))
        elif op == "screen_local_start":
            sid = cmd["server_id"]
            self._spawn(
                lambda: self.node.start_local_screen_share(
                    sid,
                    cmd.get("video_track"),
                    cmd.get("audio_tracks"),
                    cmd.get("audio_labels"),
                    int(cmd.get("fps", 0) or 0),
                    cmd.get("kind") or "screen",
                ),
                key=("room", sid),
            )
        elif op == "screen_local_stop":
            sid = cmd["server_id"]
            self._spawn(lambda: self.node.stop_local_screen_share(sid), key=("room", sid))
        elif op == "screen_set_blocked":
            sid = cmd["server_id"]
            blocked = list(cmd.get("blocked") or [])
            self._spawn(lambda: self.node.set_screen_blocked(sid, blocked), key=("room", sid))
        elif op == "screen_local_track":
            try:
                share = self.node._screen_relay.share_for(cmd["server_id"], cmd.get("owner_nid", ""))
                track = share.relay.subscribe_video() if share is not None else None
            except Exception:
                logger.debug("screen_local_track subscribe failed", exc_info=True)
                track = None
            self.screen_track_ready.emit(cmd["server_id"], cmd.get("owner_nid", ""), track)
        elif op == "set_bootstrap":
            self.node.set_bootstrap(cmd.get("peers") or [])
            self._emit_status()
        elif op == "set_transport_mode":
            peers = cmd.get("peers")
            if peers is not None:
                self.node.apply_bootstrap_peers(list(peers))
            self.node.set_transport_mode(cmd.get("mode", ""))
            self._emit_status()
        elif op == "set_dht_network":
            self.node.set_dht_network(cmd.get("network", ""), cmd.get("routers"))
            self._emit_status()
        elif op == "set_dht_servers":
            self.node.set_dht_servers(cmd.get("servers") or [])
            self._emit_status()
        elif op == "set_active_networks":
            multi = cmd.get("multi")
            self.node.set_active_networks(
                cmd.get("networks"), None if multi is None else bool(multi)
            )
            self._emit_status()
        elif op == "select_best_dht":
            self.node.select_best_dht()
        elif op == "set_own_server":
            self.node.set_own_server(cmd.get("address", ""))
            self._emit_status()
        elif op == "set_relay_enabled":
            self.node.set_relay_enabled(bool(cmd.get("enabled", True)))
            self._emit_status()
        elif op == "revoke_device":
            self.node.revoke_device(str(cmd.get("device_id") or ""))
            self._emit_status()
        elif op == "sync_now":
            self._spawn(self._push_sync_bundle, key=("sync",))
        elif op == "transfers_list":
            await self._emit_transfers()
        elif op == "transfer_delete":
            tid = str(cmd.get("id") or "")
            if tid:
                await self.db.transfer_delete(tid)
                await self._emit_transfers()
        elif op == "drop_pause":
            if self.drop is not None:
                res = await self.drop.pause_transfer(
                    str(cmd.get("drop_id") or ""), str(cmd.get("direction") or "")
                )
                if isinstance(res, dict) and res.get("id"):
                    await self.db.transfer_upsert(res)
                    await self._emit_transfers()
                    if self.node:
                        self._spawn(
                            lambda r=dict(res): self.node.broadcast_own_devices(
                                {"protocol": PROTOCOL_SYNC, "action": "sync_transfer", "payload": {"transfer": r}}
                            ),
                            key=("sync",),
                        )
        elif op == "drop_resume":
            if self.drop is not None:
                await self.drop.resume_transfer(cmd)
        elif op == "refresh_status":
            self._emit_status()
        elif op == "refresh_discovery":
            self._spawn(self._refresh_discovery, key=("refresh-discovery",))
        elif op == "create_network":
            self.node.create_network(cmd.get("name", ""))
            self._emit_connections()
        elif op == "join_network":
            self.node.join_network(cmd.get("net_id", ""), cmd.get("name", ""))
            self._emit_connections()
        elif op == "leave_network":
            self.node.leave_network(cmd.get("net_id", ""))
            self._emit_connections()
        elif op == "set_active_network":
            self.node.set_active_network(cmd.get("net_id"))
            self._emit_connections()
        elif op == "rename_network":
            self.node.rename_network(cmd.get("net_id", ""), cmd.get("name", ""))
            self._emit_connections()
        elif op == "transfer_network":
            ok = self.node.transfer_network(cmd.get("net_id", ""), cmd.get("target_nid", ""))
            if not ok:
                self.error.emit("Transfer failed: only the current owner can transfer this network")
            self._emit_connections()
        elif op == "refresh_networks":
            self._emit_connections()
        elif op == "refresh_public_servers":
            if cmd.get("force"):
                self._spawn(self._refresh_public_servers, key=("refresh-public-servers",))
            else:
                try:
                    self.public_servers_changed.emit(self.node.list_public_servers())
                except Exception:
                    logger.debug("public server list failed", exc_info=True)
        elif op == "field_join":
            ok = self.node.join_field(cmd.get("record") or {}, cmd.get("room_key") or "")
            if not ok:
                self.error.emit("field_join_failed")
            self._emit_fields_if_changed(force=True)
        elif op == "field_leave":
            self.node.leave_field(cmd.get("field_id") or "")
            self._emit_fields_if_changed(force=True)
        elif op == "refresh_fields":
            if cmd.get("force"):
                self._spawn(self._refresh_fields_round, key=("refresh-fields",))
            else:
                self._emit_fields_if_changed(force=True)
        elif op == "unhost_server":
            self.node.unhost_server(cmd.get("server_id") or "")
            self._emit_fields_if_changed(force=True)
        elif op == "lookup_nid":
            nid = cmd.get("nid", "")
            self._spawn(lambda: self._lookup_nid(nid))
        elif op == "drop_share":
            self._spawn(lambda: self._drop_share(cmd), key=("drop-offer",))
        elif op == "drop_accept":
            self._spawn(lambda: self._drop_accept(cmd))
        elif op == "drop_cancel":
            self._spawn(lambda: self._drop_cancel(cmd))
        elif op == "drop_allow_inbound":
            self._spawn(lambda: self._drop_allow_inbound(cmd))
        elif op == "allow_inbound":
            self._spawn(self._allow_inbound)
        elif op == "save_server_msg":
            await self.db.add_server_message(
                cmd["msg_id"],
                cmd["server_id"],
                cmd.get("sender", ""),
                cmd.get("body", ""),
                cmd.get("kind", "text"),
                cmd.get("meta"),
                cmd.get("ts"),
            )
        elif op == "save_server":
            await self.db.upsert_server(cmd["server"])
        elif op == "delete_server":
            await self.db.delete_server(cmd["server_id"])
        elif op == "save_chat_state":
            await self.db.set_chat_state(
                cmd["chat_id"],
                unread=cmd.get("unread"),
                draft=cmd.get("draft"),
                last_read_ts=cmd.get("last_read_ts"),
            )
        elif op == "mark_read":
            await self.db.mark_read(cmd["chat_id"])
            self.chat_unread_changed.emit(str(cmd["chat_id"]), 0)
            if not cmd.get("_from_sync") and self.node:
                self._spawn(
                    lambda cid=str(cmd["chat_id"]): self.node.broadcast_own_devices(
                        {"protocol": PROTOCOL_SYNC, "action": "mark_read", "payload": {"chat_id": cid}}
                    ),
                    key=("sync",),
                )
        elif op == "bump_unread":
            count = await self.db.bump_unread(cmd["chat_id"])
            self.chat_unread_changed.emit(str(cmd["chat_id"]), int(count))
        elif op == "save_contact":
            await self.db.upsert_contact(cmd["contact"])
            if not cmd.get("_from_sync") and self.node:
                c = dict(cmd["contact"])
                self._spawn(
                    lambda row=c: self.node.broadcast_own_devices(
                        {"protocol": PROTOCOL_SYNC, "action": "save_contact", "payload": {"contact": row}}
                    ),
                    key=("sync",),
                )
        elif op == "delete_contact":
            cid = str(cmd.get("contact_id") or "")
            if await self.db.delete_contact(cid):
                self.chat_unread_changed.emit(cid, 0)
                if not cmd.get("_from_sync") and self.node:
                    self._spawn(
                        lambda c=cid: self.node.broadcast_own_devices(
                            {"protocol": PROTOCOL_SYNC, "action": "delete_contact", "payload": {"contact_id": c}}
                        ),
                        key=("sync",),
                    )
        elif op == "save_t2t_msg":
            await self.db.add_message(
                cmd["msg_id"],
                cmd["contact_id"],
                cmd["direction"],
                cmd["body"],
                cmd.get("kind", "text"),
                cmd.get("meta"),
                cmd.get("ts"),
            )
            if not cmd.get("_from_sync") and self.node:
                msg_copy = {
                    "msg_id": cmd["msg_id"],
                    "contact_id": cmd["contact_id"],
                    "direction": cmd["direction"],
                    "body": cmd["body"],
                    "kind": cmd.get("kind", "text"),
                    "meta": cmd.get("meta"),
                    "ts": cmd.get("ts"),
                }
                self._spawn(
                    lambda m=msg_copy: self.node.broadcast_own_devices(
                        {"protocol": PROTOCOL_SYNC, "action": "save_t2t_msg", "payload": m}
                    ),
                    key=("sync",),
                )
        elif op == "load_contacts":
            self.contacts_loaded.emit(await self.db.list_contacts())
        elif op == "load_history":
            cid = str(cmd.get("chat_id") or "")
            if not cid:
                return
            rows = await self.db.get_messages(
                cid, limit=int(cmd.get("limit") or HISTORY_PAGE_ROWS)
            )
            self.contact_history.emit(cid, rows)
        elif op == "search_history":
            query = str(cmd.get("query") or "")
            rows = await self.db.search_messages(
                query,
                cmd.get("contact_id") or None,
                int(cmd.get("limit") or 100),
                date_from=cmd.get("date_from"),
                date_to=cmd.get("date_to"),
            )
            self.history_searched.emit(query, rows)
        elif op == "load_all_history":
            cid = str(cmd.get("chat_id") or "")
            if not cid:
                return
            rows = await self.db.get_messages(cid, limit=FULL_HISTORY_ROWS)
            self.history_loaded.emit(cid, rows)
        elif op == "media_history_add":
            await self.db.media_history_add(
                str(cmd.get("entry_id") or ""),
                str(cmd.get("direction") or "in"),
                str(cmd.get("name") or ""),
                int(cmd.get("size") or 0),
                str(cmd.get("peer") or ""),
                str(cmd.get("location") or ""),
                str(cmd.get("local_path") or ""),
                str(cmd.get("kind") or "file"),
                cmd.get("ts"),
            )
            await self._emit_media_history()
        elif op == "media_history_list":
            await self._emit_media_history()
        elif op == "media_history_clear":
            await self.db.media_history_clear()
            await self._emit_media_history()
        elif op == "drop_history_list":
            await self._emit_drop_history()
        elif op == "drop_history_clear":
            await self.db.drop_history_clear()
            await self._emit_drop_history()
        elif op in ("t2t_reaction_set", "t2t_reaction_apply"):
            cid = str(cmd.get("contact_id") or "")
            mid = str(cmd.get("msg_id") or "")
            role = "in" if str(cmd.get("role") or "") == "in" else "out"
            emoji = str(cmd.get("emoji") or "")[:16]
            if mid and await self.db.set_message_reaction(mid, role, emoji, cid):
                self.t2t_reaction_changed.emit(cid, mid)
                if op == "t2t_reaction_set" and not cmd.get("_from_sync") and self.node:
                    payload = {
                        "chat_id": cid,
                        "msg_id": mid,
                        "role": role,
                        "emoji": emoji,
                    }
                    self._spawn(
                        lambda row=payload: self.node.broadcast_own_devices(
                            {
                                "protocol": PROTOCOL_SYNC,
                                "action": "t2t_reaction",
                                "payload": row,
                            }
                        ),
                        key=("sync",),
                    )
        elif op == "t2t_pin_set":
            cid = str(cmd.get("contact_id") or "")
            if cid:
                await self.db.t2t_pin_set(
                    cid,
                    str(cmd.get("msg_id") or ""),
                    str(cmd.get("text") or ""),
                    str(cmd.get("sender_name") or ""),
                    cmd.get("ts"),
                )
                self.t2t_pin_changed.emit(cid, await self.db.t2t_pin_get(cid))
                if not cmd.get("_from_sync") and self.node:
                    pin_payload = {
                        "contact_id": cid,
                        "msg_id": str(cmd.get("msg_id") or ""),
                        "text": str(cmd.get("text") or ""),
                        "sender_name": str(cmd.get("sender_name") or ""),
                        "ts": cmd.get("ts"),
                    }
                    self._spawn(
                        lambda p=pin_payload: self.node.broadcast_own_devices(
                            {"protocol": PROTOCOL_SYNC, "action": "t2t_pin_set", "payload": p}
                        ),
                        key=("sync",),
                    )
        elif op == "t2t_pin_clear":
            cid = str(cmd.get("contact_id") or "")
            if cid:
                await self.db.t2t_pin_clear(cid)
                self.t2t_pin_changed.emit(cid, None)
                if not cmd.get("_from_sync") and self.node:
                    self._spawn(
                        lambda c=cid: self.node.broadcast_own_devices(
                            {"protocol": PROTOCOL_SYNC, "action": "t2t_pin_clear", "payload": {"contact_id": c}}
                        ),
                        key=("sync",),
                    )
        elif op == "t2t_pin_get":
            cid = str(cmd.get("contact_id") or "")
            if cid:
                self.t2t_pin_changed.emit(cid, await self.db.t2t_pin_get(cid))
        elif op == "delete_t2t_msg":
            mid = str(cmd.get("msg_id") or "")
            cid = str(cmd.get("contact_id") or "")
            direction = str(cmd.get("direction") or "")
            if mid:
                deleted = await self.db.delete_message(mid, contact_id=cid, direction=direction)
                await self.db.outbox_remove(mid)
                if deleted and cid:
                    self.t2t_msg_deleted.emit(cid, mid)
                if deleted and not cmd.get("_from_sync") and self.node:
                    p = {"msg_id": mid, "contact_id": cid, "direction": direction}
                    self._spawn(
                        lambda row=p: self.node.broadcast_own_devices(
                            {"protocol": PROTOCOL_SYNC, "action": "delete_t2t_msg", "payload": row}
                        ),
                        key=("sync",),
                    )
        elif op == "edit_t2t_msg":
            mid = str(cmd.get("msg_id") or "")
            cid = str(cmd.get("contact_id") or "")
            direction = str(cmd.get("direction") or "")
            new_text = str(cmd.get("text") or "")
            if mid and new_text:
                updated = await self.db.update_message_body(
                    mid, new_text, edited=True, contact_id=cid, direction=direction
                )
                if updated and cid:
                    self.t2t_msg_edited.emit(cid, mid, new_text)
                if updated and not cmd.get("_from_sync") and self.node:
                    p = {"msg_id": mid, "contact_id": cid, "direction": direction, "text": new_text}
                    self._spawn(
                        lambda row=p: self.node.broadcast_own_devices(
                            {"protocol": PROTOCOL_SYNC, "action": "edit_t2t_msg", "payload": row}
                        ),
                        key=("sync",),
                    )
        elif op == "switch_relay":
            self._spawn(self.node.switch_relay, key=("relay",))
        elif op == "clear_t2t_chat":
            cid = str(cmd.get("contact_id") or "")
            if cid:
                await self.db.clear_messages(cid)
                self.t2t_chat_cleared.emit(cid)
                if not cmd.get("_from_sync") and self.node:
                    self._spawn(
                        lambda c=cid: self.node.broadcast_own_devices(
                            {"protocol": PROTOCOL_SYNC, "action": "clear_t2t_chat", "payload": {"contact_id": c}}
                        ),
                        key=("sync",),
                    )

    @staticmethod
    def _hash_file_sync(path: str) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            while buf := stream.read(1024 * 1024):
                digest.update(buf)
        return digest.hexdigest()

    async def _persist_t2t_transfer(
        self,
        cmd: Dict[str, Any],
        offset: int,
        state: str,
        file_sha256: str = "",
    ) -> None:
        fid = str(cmd.get("file_id") or "")
        if not fid or not self.db:
            return
        outbox = cmd.get("outbox") if isinstance(cmd.get("outbox"), dict) else {}
        row = {
            "id": fid,
            "kind": "t2t",
            "direction": "out",
            "peer_nid": str(cmd.get("target") or ""),
            "contact_id": str(cmd.get("contact_id") or ""),
            "mode": str(cmd.get("mode") or "enet"),
            "name": str(cmd.get("name") or ""),
            "local_path": str(cmd.get("path") or ""),
            "part_path": "",
            "total_size": int(cmd.get("size") or 0),
            "offset": max(0, int(offset or 0)),
            "chunk_size": int(cmd.get("chunk_size", 512 * 1024)),
            "sha256": str(file_sha256 or ""),
            "state": str(state or "paused"),
            "meta": dict(outbox.get("meta") or {}),
            "updated_ts": time.time(),
        }
        await self.db.transfer_upsert(row)
        await self._emit_transfers()
        if (
            self.node
            and callable(getattr(self.node, "broadcast_own_devices", None))
            and state in ("paused", "queued")
        ):
            self._spawn(
                lambda r=row: self.node.broadcast_own_devices(
                    {"protocol": PROTOCOL_SYNC, "action": "sync_transfer", "payload": {"transfer": r}}
                ),
                key=("sync",),
            )

    async def _stream_t2t_file(self, cmd: Dict[str, Any]) -> None:
        """Read/send a transfer incrementally; never queue an entire file in RAM."""
        assert self.node
        path = cmd["path"]
        fid = str(cmd.get("file_id") or "")
        name = str(cmd.get("name") or "")
        total = int(cmd.get("size") or 0)
        contact_id = str(cmd.get("contact_id") or "")
        chunk_size = max(16 * 1024, int(cmd.get("chunk_size", 512 * 1024)))
        start_offset = max(0, int(cmd.get("start_offset") or 0))
        file_sha256 = str(cmd.get("file_sha256") or "")
        if not file_sha256:
            try:
                file_sha256 = await asyncio.to_thread(self._hash_file_sync, path)
            except Exception:
                file_sha256 = ""
        offset = start_offset
        chunks_sent = 0
        try:
            with open(path, "rb") as stream:
                if start_offset > 0:
                    stream.seek(start_offset)
                sent_any = start_offset > 0
                while chunk := stream.read(chunk_size):
                    is_cancelled = cmd.get("is_cancelled")
                    if callable(is_cancelled) and is_cancelled():
                        if fid and self.db:
                            await self.db.transfer_delete(fid)
                            await self._emit_transfers()
                        self.t2t_file_progress.emit({
                            "file_id": fid, "contact_id": contact_id, "name": name,
                            "got": offset, "total": total or offset, "state": "cancelled",
                        })
                        return
                    is_paused = cmd.get("is_paused")
                    if callable(is_paused) and is_paused():
                        await self._persist_t2t_transfer(cmd, offset, "paused", file_sha256)
                        self.t2t_file_progress.emit({
                            "file_id": fid, "contact_id": contact_id, "name": name,
                            "got": offset, "total": total or offset, "state": "paused",
                        })
                        return
                    t0 = time.monotonic()
                    sent_any = True
                    try:
                        packet = cmd["packet_factory"](offset, chunk, file_sha256 if chunks_sent == 0 else "")
                    except TypeError:
                        packet = cmd["packet_factory"](offset, chunk)
                    if cmd.get("mode") == "locals":
                        sent = await self.node.send_to_linklocal(cmd["target"], packet)
                    else:
                        sent = await self.node.send_to_nid(cmd["target"], packet)
                    if not sent:
                        outbox = cmd.get("outbox")
                        if isinstance(outbox, dict) and fid:
                            meta_q = dict(outbox.get("meta") or {})
                            meta_q["offset"] = offset
                            meta_q["sha256"] = file_sha256
                            await self.db.outbox_enqueue(
                                fid,
                                str(outbox.get("contact_id") or contact_id),
                                str(outbox.get("mode") or cmd.get("mode") or "enet"),
                                str(outbox.get("target") or cmd.get("target") or ""),
                                str(outbox.get("body") or name),
                                str(outbox.get("kind") or "file"),
                                meta_q,
                                outbox.get("ts"),
                                "queued",
                            )
                            await self.db.outbox_mark_attempt(fid, 15.0)
                            await self._outbox_snapshot()
                            await self._persist_t2t_transfer(cmd, offset, "queued", file_sha256)
                            self.t2t_file_progress.emit({
                                "file_id": fid, "contact_id": contact_id, "name": name,
                                "got": offset, "total": total, "state": "queued",
                            })
                            return
                        message = f"T2T file transfer {fid} failed: peer is offline"
                        logger.warning(message)
                        self.t2t_file_progress.emit({
                            "file_id": fid, "contact_id": contact_id, "name": name,
                            "got": offset, "total": total, "state": "failed", "error": "peer is offline",
                        })
                        self.error.emit(message)
                        return
                    offset += len(chunk)
                    chunks_sent += 1
                    if chunks_sent % 4 == 1:
                        await self._persist_t2t_transfer(cmd, offset, "sending", file_sha256)
                    self.t2t_file_progress.emit({
                        "file_id": fid, "contact_id": contact_id, "name": name,
                        "got": offset, "total": total or offset,
                        "state": "sending", "sha256": file_sha256,
                    })
                    limit_mbps = float(getattr(self.account, "upload_limit_mbps", 0.0) or 0.0)
                    limit_interval = (len(chunk) / (limit_mbps * 1024 * 1024)) if limit_mbps > 0 else 0.0
                    base_interval = 0.025 if chunks_sent > 16 else 0.0
                    min_interval = max(base_interval, limit_interval)
                    if min_interval > 0.0:
                        elapsed = time.monotonic() - t0
                        if elapsed < min_interval:
                            await asyncio.sleep(min_interval - elapsed)
                if not sent_any:
                    try:
                        packet = cmd["packet_factory"](0, b"", file_sha256)
                    except TypeError:
                        packet = cmd["packet_factory"](0, b"")
                    if cmd.get("mode") == "locals":
                        sent = await self.node.send_to_linklocal(cmd["target"], packet)
                    else:
                        sent = await self.node.send_to_nid(cmd["target"], packet)
                    if not sent:
                        outbox = cmd.get("outbox")
                        if isinstance(outbox, dict) and fid:
                            await self.db.outbox_enqueue(
                                fid,
                                str(outbox.get("contact_id") or contact_id),
                                str(outbox.get("mode") or cmd.get("mode") or "enet"),
                                str(outbox.get("target") or cmd.get("target") or ""),
                                str(outbox.get("body") or name),
                                str(outbox.get("kind") or "file"),
                                outbox.get("meta") or {},
                                outbox.get("ts"),
                                "queued",
                            )
                            await self.db.outbox_mark_attempt(fid, 15.0)
                            await self._outbox_snapshot()
                            await self._persist_t2t_transfer(cmd, 0, "queued", file_sha256)
                            self.t2t_file_progress.emit({
                                "file_id": fid, "contact_id": contact_id, "name": name,
                                "got": 0, "total": 0, "state": "queued",
                            })
                            return
                        message = f"T2T file transfer {fid} failed: peer is offline"
                        logger.warning(message)
                        self.t2t_file_progress.emit({
                            "file_id": fid, "contact_id": contact_id, "name": name,
                            "got": 0, "total": 0, "state": "failed", "error": "peer is offline",
                        })
                        self.error.emit(message)
                        return
                if fid:
                    await self.db.outbox_remove(fid)
                    await self._outbox_snapshot()
                    await self.db.transfer_delete(fid)
                    await self._emit_transfers()
                self.t2t_file_progress.emit({
                    "file_id": fid, "contact_id": contact_id, "name": name,
                    "got": offset, "total": total or offset, "state": "done", "sha256": file_sha256,
                })
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            message = f"T2T file transfer {fid} failed: {exc}"
            logger.warning(message)
            self.t2t_file_progress.emit({
                "file_id": fid, "contact_id": contact_id, "name": name,
                "got": offset, "total": total, "state": "failed", "error": str(exc),
            })
            self.error.emit(message)

    async def _stream_server_file(self, cmd: Dict[str, Any]) -> None:
        """Upload a chunked room file off the GUI thread.

        The service used to run the whole read/base64/submit loop inside the
        send button's slot, freezing the window for the duration.  The loop
        itself lives in ``stream_server_chunks`` (shared with the tests); this
        adapter only wires delivery to the node and progress to the signal.
        """
        assert self.node
        from finet.services.server_service import stream_server_chunks

        if cmd.get("is_host"):
            server_id = cmd.get("server_id")

            async def deliver(cpayload: Dict[str, Any], pkt: Dict[str, Any]) -> None:
                await self.node.ingest_file_chunk(server_id, cpayload)
        else:
            host_peer = str(cmd.get("host_peer") or "")

            async def deliver(cpayload: Dict[str, Any], pkt: Dict[str, Any]) -> None:
                if not await self.node.send_to_peer(host_peer, pkt):
                    raise ConnectionError("the room host is not reachable")

        try:
            await stream_server_chunks(cmd, deliver, self.server_upload_progress.emit)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("room file upload %s failed: %s", cmd.get("file_id"), exc, exc_info=True)
            self.error.emit(f"File upload failed: {exc}")
