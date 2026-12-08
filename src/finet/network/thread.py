"""Qt NetworkThread bridging asyncio FinetNode to the UI."""
from __future__ import annotations

import asyncio
import logging
import time
import traceback
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QThread, pyqtSignal

from finet.core.account import Account, account_downloads_dir
from finet.core.config import DEFAULT_TCP_PORT, MESH_TOPIC_BAYEVERY, PROTOCOL_LOCAL, PROTOCOL_SERVER, PROTOCOL_T2T, env_port
from finet.network.drop_manager import DropManager
from finet.network.local_manager import LocalTransferManager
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

#: How often the live network snapshot is pushed to the UI.  Fast enough that
#: the Fi.Net presence counters visibly move while discovery is happening,
#: slow enough that the Qt event queue stays quiet.
STATUS_INTERVAL = 0.5

#: Status ticks between LAN peer polls (~2 s).  The push path already reports
#: new nodes; this only backfills ones the UI missed.
LAN_POLL_TICKS = 4


class NetworkThread(QThread):
    status_changed = pyqtSignal(str)
    peer_found = pyqtSignal(dict)
    peer_lost = pyqtSignal(str)
    packet_received = pyqtSignal(str, dict)  # peer_id, packet
    bayevery_message = pyqtSignal(dict)
    error = pyqtSignal(str)
    ready = pyqtSignal()
    nid_lookup = pyqtSignal(str, object)  # nid, record or None
    connections_changed = pyqtSignal(dict)  # {"networks": [...], "active": str}
    public_servers_changed = pyqtSignal(list)  # same-bootstrap public servers
    #: The Fields this node can see: every signed record with live member
    #: counts, its elected caretaker and whether this node has joined it.
    fields_changed = pyqtSignal(list)
    #: Roles changed for a joined field ("caretaker" or "member"), with the
    #: endpoint of the machine currently hosting it.
    field_roles_changed = pyqtSignal(dict)
    #: Live view of how this node reaches the world (transport mode, DHT state,
    #: bootstrap addresses + user count, NAT mapping).  Emitted periodically so
    #: the Settings dialog can show connection state without polling.
    network_status = pyqtSignal(dict)
    #: Live upload progress for a chunked room file, emitted from this thread
    #: so the Qt signal hops onto the GUI thread instead of the old in-slot
    #: send loop that froze the window for the whole transfer.
    server_upload_progress = pyqtSignal(dict)
    t2t_file_progress = pyqtSignal(dict)
    #: A relayed video track for the host to display locally.  Carries the
    #: server id, the broadcaster's nid, and the track (or None).
    screen_track_ready = pyqtSignal(str, str, object)
    #: Rooms saved by a previous run, each with its config, its sealed room key
    #: already decrypted and its stored transcript under "messages".  Emitted
    #: once, right after the database is open — the reading happens here because
    #: this thread has no Qt event loop a callback could be posted back to.
    servers_restored = pyqtSignal(list)
    #: Per-chat state rows (unread count and draft) for every conversation,
    #: emitted once the database is open so the badges survive a restart.
    chat_states_ready = pyqtSignal(list)
    #: A single conversation's unread count changed ("chat id", count) — the
    #: badges follow the live mesh instead of only the start-up snapshot.
    chat_unread_changed = pyqtSignal(str, int)
    #: Results of a stored-history search: the query it answers, then the
    #: matching messages.  Bodies are sealed in the database, so answering means
    #: decrypting rows and this cannot run on the GUI thread.
    history_searched = pyqtSignal(str, list)
    #: Every stored message of one conversation ("chat id", rows oldest first),
    #: for the jump to a search hit that the first page does not contain.
    history_loaded = pyqtSignal(str, list)
    #: The saved contacts, for the chat list.  This thread runs asyncio and no
    #: Qt event loop, so a coroutine cannot hand work back to the GUI with
    #: ``QTimer.singleShot`` — that timer would be born in a thread with no loop
    #: to fire it in.  A signal is the only way across.
    contacts_loaded = pyqtSignal(list)
    #: One conversation's stored page ("chat id", rows), to fill the pane.
    contact_history = pyqtSignal(str, list)
    #: The persistent outbox changed: every row with its status, newest first.
    outbox_changed = pyqtSignal(list)
    #: Messages whose retry time has come ("rows").  The UI owns E2EE sealing,
    #: so the thread can say *what* to resend but not encrypt it itself.
    outbox_retry = pyqtSignal(list)
    #: A one-time Fi.Drop invitation was created: code, link, name and expiry.
    drop_shared = pyqtSignal(dict)
    #: Bytes moved for a drop ("direction" is "send" or "receive").
    drop_progress = pyqtSignal(dict)
    #: A drop finished; carries the file path (or the text for a text drop).
    drop_done = pyqtSignal(dict)
    #: A drop failed; "message" is an i18n key the view resolves.
    drop_error = pyqtSignal(dict)
    #: Current device was revoked remotely by the account owner.
    device_revoked_self = pyqtSignal(str)
    #: Live LAN peer list updated (for the Local direct-transfer tab).
    lan_peers_changed = pyqtSignal(list)
    #: Incoming Local LAN transfer offer awaiting Accept/Decline.
    local_offer = pyqtSignal(dict)
    #: Local LAN transfer byte/speed progress update.
    local_progress = pyqtSignal(dict)
    #: Local LAN transfer completed (send or receive).
    local_done = pyqtSignal(dict)
    #: Local LAN transfer failed ("message" / "code" key).
    local_error = pyqtSignal(dict)

    def __init__(self, account: Account, parent=None, identity_secret: bytes | None = None):
        super().__init__(parent)
        self.account = account
        self.identity_secret = identity_secret
        self.port = env_port("FINET_PORT", DEFAULT_TCP_PORT)
        self.node: Optional[FinetNode] = None
        # Each account gets its own database: the old shared ``finet.db`` was
        # how one account's contacts and transcripts appeared inside another
        # account's chats.  The identity secret doubles as the at-rest key for
        # stored room secrets; without it the database still opens, but sealed
        # values stay unreadable rather than being written in the clear.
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
        #: Fi.Drop runs on this thread's loop; the GUI only sees its signals.
        self.drop: Optional[DropManager] = None
        #: LAN direct transfer engine (`/finet/local/1.0.0`, up to 2.5 GiB).
        self.local_mgr: Optional[LocalTransferManager] = None
        self._lan_snapshot_sig: Optional[tuple] = None
        #: Last Fi.Connections snapshot signature, so the status loop only
        #: rebuilds the roster when something actually changed.
        self._connections_sig: Optional[tuple] = None
        #: Ordering lanes for commands that may wait on the network: key ->
        #: [lock, commands queued on it].  See ``_spawn``.
        self._lanes: Dict[tuple, list] = {}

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
            # Drop the references before closing: a GUI check like
            # ``if self.network._loop`` must see the shutdown, not a closed
            # loop it would hand a coroutine to.
            loop, self._loop = self._loop, None
            self._queue = None
            if loop:
                loop.close()

    async def _main(self) -> None:
        await self.db.open()
        # Older builds wrote the node's own announcement into the contact list;
        # drop any such row before it reaches the UI.
        try:
            await self.db.purge_self_contacts()
        except Exception:
            logger.debug("self-contact purge failed", exc_info=True)
        self.node = FinetNode(
            self.account, port=self.port, identity_secret=self.identity_secret
        )
        self.node.on_status = lambda s: self.status_changed.emit(s)
        self.node.on_self_revoked = lambda dev_id: self.device_revoked_self.emit(dev_id)
        self.node.on_peer = self._on_node_peer
        self.node.on_peer_lost = lambda pid: self.peer_lost.emit(pid)
        self.node.on_packet = self._on_packet
        self.drop = DropManager(
            self.node,
            self.account,
            on_shared=self.drop_shared.emit,
            on_progress=self.drop_progress.emit,
            on_done=self.drop_done.emit,
            on_error=self.drop_error.emit,
        )
        self.drop.start()
        self.local_mgr = LocalTransferManager(
            self.node,
            lambda: account_downloads_dir(self.account),
            on_offer=self.local_offer.emit,
            on_progress=self.local_progress.emit,
            on_done=self.local_done.emit,
            on_error=self.local_error.emit,
        )
        await self.node.start()
        # Windows Firewall silently drops unsolicited inbound traffic: without
        # these rules the node is unreachable (nobody sees this user), LAN
        # discovery is deaf (this user sees nobody) and Drop links die at the
        # phone.  One background pass opens every listener; the elevated call
        # may wait on a single UAC prompt, so it must never run on this loop.
        from finet.network import fw

        def _firewall_ready(ok: bool) -> None:
            # Runs on the firewall worker; a plain flag assignment is enough.
            self.node.inbound_allowed = bool(ok)

        fw.ensure_inbound_async(_firewall_ready)
        # Rejoin Fi.Connections networks persisted in the encrypted .fdbt account.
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
        # Rooms are restored before ``ready`` so the UI can rebuild its list in
        # the same pass that marks the network available.  Their transcripts come
        # with them: reading the database is this thread's job, and the GUI has
        # no event loop here that a callback could be posted to.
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
        # Unread badges and drafts are per-conversation state the user expects
        # to survive a restart, so it is delivered in the same start-up pass.
        try:
            self.chat_states_ready.emit(await self.db.list_chat_states())
        except Exception:
            logger.debug("chat state restore failed", exc_info=True)
        # The queue survives a restart, so the UI is handed the rows right away
        # instead of waiting for the first change or the first retry attempt.
        await self._outbox_snapshot()
        self._emit_connections()
        self._emit_status()
        self._status_task = asyncio.create_task(self._status_loop())
        self._outbox_task = asyncio.create_task(self._outbox_loop())
        self.ready.emit()
        # Command pump
        queue = self._queue
        assert queue is not None
        while True:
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
        if self.local_mgr:
            await self.local_mgr.stop()
            self.local_mgr = None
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
            # A drop is a private, sealed stream between two machines; the
            # rest of the app has no business seeing its chunks.
            if self.drop is not None:
                self.drop.handle_packet(peer_id, packet)
            return
        if packet.get("protocol") == PROTOCOL_LOCAL:
            if self.local_mgr is not None:
                self.local_mgr.handle_packet(peer_id, packet)
            return
        self.packet_received.emit(peer_id, packet)

    def stop_network(self) -> None:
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
                # Field listings and caretaker roles move on the same order as
                # the roster; verifying them every half second would be wasted
                # work, every two seconds is the pace the user perceives.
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
        lan_sig = tuple(
            sorted(
                (
                    str(p.get("peer_key") or ""),
                    str(p.get("name") or ""),
                    str(p.get("device_name") or ""),
                    str(p.get("host") or ""),
                    int(p.get("port") or 0),
                )
                for p in peers
            )
        )
        if lan_sig != getattr(self, "_lan_snapshot_sig", None):
            self._lan_snapshot_sig = lan_sig
            try:
                self.lan_peers_changed.emit(list(peers))
            except Exception:
                logger.debug("lan_peers_changed emit failed", exc_info=True)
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
    # The command pump used to await every command in turn, so a single message
    # to somebody offline — a DHT lookup plus a dial per advertised address —
    # held up every other command for up to a minute: chat in other rooms,
    # voice signalling, everything.  Anything that can wait on the network now
    # runs as its own task.  Commands that share a ``key`` (the same peer, the
    # same room) still run strictly in submission order, which is what keeps an
    # offer ahead of its ICE candidates and a join behind its dial.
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

        # Tasks start in creation order and take the lane lock first thing, and
        # asyncio.Lock hands itself over first-come first-served — so commands
        # on one key run in the order they were submitted.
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
        # A room join is submitted right behind the dials that open the link to
        # the host; give those a moment instead of dropping the join.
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
                # Stored before the first attempt, in the same lane as the send:
                # otherwise the send could finish before the row existed and the
                # "sent" transition would be lost.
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
            # Last resort: the mesh forwards t2t packets toward ``to_nid``.
            await node.broadcast(packet)
            await node._broadcast_udp_known(packet)
        if not outbox_id:
            return
        try:
            if sent:
                # A peer connection accepted it, but nobody has confirmed
                # receipt yet — "sent" is honest about exactly that.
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
            # Nobody has gossiped this nid: ask the DHT where the person
            # announces themselves (resolve_nid dials them on the way).
            try:
                rec = await node.resolve_nid(nid)
            except Exception:
                logger.debug("worldwide lookup failed for %s", nid, exc_info=True)
                rec = None
        self.nid_lookup.emit(nid, rec)

    # ── Fi.Drop ──────────────────────────────────────────────────────────────
    async def _drop_share(self, cmd: Dict[str, Any]) -> None:
        if self.drop is None:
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
        # ``netsh`` and the UAC prompt block for seconds, so they run off the
        # event loop that is also carrying the call's signalling.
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
            # Shown locally first: the fan-out below may take a while.
            self.bayevery_message.emit(env)
            packet = {"action": "gossip", "protocol": "finet/gossip", "payload": env}
            await node.broadcast(packet)
            await node._broadcast_udp_known(packet)
        else:
            env = await node.publish_bayevery(cmd.get("text", ""), cmd.get("attachment"))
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
            # The host broadcasts its own (large) attachments without an inbound
            # peer connection, so it passes them through locally instead.
            sid, payload = cmd["server_id"], cmd["payload"]
            self._spawn(lambda: self.node.ingest_file_chunk(sid, payload), key=("room", sid))
        elif op == "server_host":
            # Record who hosts a room we joined.  Relayed file chunks make us
            # write a file, so the sender has to be verifiable.
            self.node.remember_server_host(cmd["server_id"], cmd["peer_id"])
        elif op == "server_room_key":
            self.node.remember_server_room_key(cmd["server_id"], cmd.get("room_key", ""))
        elif op == "screen_local_start":
            # The host publishing its own screen: no WebRTC hop to itself, the
            # local tracks go straight into the relay.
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
            # The host watching somebody else's share: it already holds the
            # relayed track, so it can display it without a second connection.
            # It must be a *relay subscription*, not the source track itself:
            # MediaRelay already drives the source for the remote viewers, and a
            # second direct recv() would steal frames from them (and from the
            # host's own window).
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
            # Assign the addresses first: switching mode restarts the
            # rendezvous, and the bootstrap group key is a fingerprint of the
            # address list — applied afterwards it announced the old group.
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
        elif op == "refresh_lan_peers":
            self._lan_snapshot_sig = None
            self._emit_lan_peers()
        elif op == "local_send":
            if self.local_mgr is not None:
                mgr = self.local_mgr
                target = dict(cmd.get("target") or {})
                kind = str(cmd.get("kind") or "file")
                path = str(cmd.get("path") or "")
                text = str(cmd.get("text") or "")
                self._spawn(lambda: mgr.send_offer(target, kind=kind, path=path, text=text))
        elif op == "local_accept":
            if self.local_mgr is not None:
                mgr = self.local_mgr
                tid = str(cmd.get("transfer_id") or "")
                self._spawn(lambda: mgr.accept_offer(tid))
        elif op == "local_decline":
            if self.local_mgr is not None:
                mgr = self.local_mgr
                tid = str(cmd.get("transfer_id") or "")
                self._spawn(lambda: mgr.decline_offer(tid))
        elif op == "local_cancel":
            if self.local_mgr is not None:
                mgr = self.local_mgr
                tid = str(cmd.get("transfer_id") or "")
                self._spawn(lambda: mgr.cancel_transfer(tid))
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
        elif op == "bump_unread":
            count = await self.db.bump_unread(cmd["chat_id"])
            self.chat_unread_changed.emit(str(cmd["chat_id"]), int(count))
        elif op == "save_contact":
            await self.db.upsert_contact(cmd["contact"])
        elif op == "delete_contact":
            # The row, its thread and its unread counter all go together.
            if await self.db.delete_contact(str(cmd.get("contact_id") or "")):
                self.chat_unread_changed.emit(str(cmd.get("contact_id") or ""), 0)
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
                query, cmd.get("contact_id") or None, int(cmd.get("limit") or 100)
            )
            self.history_searched.emit(query, rows)
        elif op == "load_all_history":
            cid = str(cmd.get("chat_id") or "")
            if not cid:
                return
            rows = await self.db.get_messages(cid, limit=FULL_HISTORY_ROWS)
            self.history_loaded.emit(cid, rows)

    async def _stream_t2t_file(self, cmd: Dict[str, Any]) -> None:
        """Read/send a transfer incrementally; never queue an entire file in RAM."""
        assert self.node
        path = cmd["path"]
        fid = str(cmd.get("file_id") or "")
        name = str(cmd.get("name") or "")
        total = int(cmd.get("size") or 0)
        contact_id = str(cmd.get("contact_id") or "")
        chunk_size = max(16 * 1024, int(cmd.get("chunk_size", 512 * 1024)))
        offset = 0
        chunks_sent = 0
        try:
            with open(path, "rb") as stream:
                sent_any = False
                while chunk := stream.read(chunk_size):
                    t0 = time.monotonic()
                    sent_any = True
                    packet = cmd["packet_factory"](offset, chunk)
                    if cmd.get("mode") == "locals":
                        sent = await self.node.send_to_linklocal(cmd["target"], packet)
                    else:
                        sent = await self.node.send_to_nid(cmd["target"], packet)
                    if not sent:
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
                    self.t2t_file_progress.emit({
                        "file_id": fid, "contact_id": contact_id, "name": name,
                        "got": offset, "total": total or offset,
                        "state": "done" if total and offset >= total else "sending",
                    })
                    if chunks_sent > 16:
                        elapsed = time.monotonic() - t0
                        if elapsed < 0.025:
                            await asyncio.sleep(0.025 - elapsed)
                if not sent_any:
                    packet = cmd["packet_factory"](0, b"")
                    if cmd.get("mode") == "locals":
                        sent = await self.node.send_to_linklocal(cmd["target"], packet)
                    else:
                        sent = await self.node.send_to_nid(cmd["target"], packet)
                    if not sent:
                        message = f"T2T file transfer {fid} failed: peer is offline"
                        logger.warning(message)
                        self.t2t_file_progress.emit({
                            "file_id": fid, "contact_id": contact_id, "name": name,
                            "got": 0, "total": 0, "state": "failed", "error": "peer is offline",
                        })
                        self.error.emit(message)
                        return
                self.t2t_file_progress.emit({
                    "file_id": fid, "contact_id": contact_id, "name": name,
                    "got": offset, "total": total or offset, "state": "done",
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
                # No broadcast fallback: room content must only ever reach the
                # host, and a failed chunk aborts the upload visibly instead of
                # silently leaving a hole in the file.
                if not await self.node.send_to_peer(host_peer, pkt):
                    raise ConnectionError("the room host is not reachable")

        try:
            await stream_server_chunks(cmd, deliver, self.server_upload_progress.emit)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("room file upload %s failed: %s", cmd.get("file_id"), exc, exc_info=True)
            self.error.emit(f"File upload failed: {exc}")
