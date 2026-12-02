"""Fi.Connections UI — manage local/virtual p2p overlay networks (Hamachi analog).

Reuses the existing mesh: worldwide discovery via the Mainline rendezvous under a
per-network infohash, membership/meta records gossiped through the DHTStore, and
routing scoped to the active network inside ``FinetNode.send_to_nid``. Saved
networks persist in the encrypted ``.fdbt`` account so access survives restarts.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from finet.core.account import update_mutable_profile
from finet.ui.i18n import T
from finet.ui.info import ImportantInfoDialog

logger = logging.getLogger("finet.ui.connections")


class ConnectionsView(QWidget):
    """Fi.Connections tab: create/join overlay networks, see members, route traffic."""

    #: The user opted out entirely: the hub hides the tab and, when this is the
    #: active transport, moves discovery back to the default method.
    opt_out_requested = pyqtSignal()

    def __init__(self, account, password: str, network, parent=None, on_open_chat=None):
        super().__init__(parent)
        self.account = account
        self.password = password
        self.network = network
        self.on_open_chat = on_open_chat
        self._networks: List[Dict[str, Any]] = []
        self._active_id: str = getattr(account, "active_network_id", "") or ""
        self._selected_id: Optional[str] = None
        self._selected_member_nid: Optional[str] = None
        self._rebuilding = False
        self._rebuilding_members = False
        self._last_persist: Optional[tuple] = None
        #: Set while leaving; a roster snapshot built before the leaves were
        #: processed must not resurrect the memberships on disk.
        self._left_connections = False

        root = QVBoxLayout(self)

        head = QHBoxLayout()
        self.status_label = QLabel(T("disconnected"))
        head.addWidget(self.status_label, 1)
        self.btn_refresh = QPushButton(T("refresh"))
        self.btn_refresh.setToolTip(T("refresh_hint"))
        self.btn_refresh.clicked.connect(self._on_refresh)
        head.addWidget(self.btn_refresh)
        self.btn_info = QPushButton(T("important_info"))
        self.btn_info.clicked.connect(self.show_important_info)
        head.addWidget(self.btn_info)
        root.addLayout(head)

        actions = QHBoxLayout()
        self.btn_create = QPushButton(T("create_network"))
        self.btn_create.clicked.connect(self._on_create)
        self.btn_join = QPushButton(T("join_network"))
        self.btn_join.clicked.connect(self._on_join)
        actions.addWidget(self.btn_create)
        actions.addWidget(self.btn_join)
        actions.addStretch(1)
        self.btn_opt_out = QPushButton(T("connections_opt_out"))
        self.btn_opt_out.setToolTip(T("connections_opt_out_hint"))
        self.btn_opt_out.clicked.connect(self._on_opt_out)
        actions.addWidget(self.btn_opt_out)
        root.addLayout(actions)

        body = QHBoxLayout()

        self.net_box = QGroupBox(T("saved_networks"))
        net_lay = QVBoxLayout(self.net_box)
        self.net_list = QListWidget()
        self.net_list.currentItemChanged.connect(self._on_select)
        net_lay.addWidget(self.net_list, 1)

        self.detail_label = QLabel("")
        self.detail_label.setWordWrap(True)
        self.detail_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        net_lay.addWidget(self.detail_label)

        self.id_field = QLineEdit()
        self.id_field.setReadOnly(True)
        self.id_field.setPlaceholderText(T("network_id"))
        net_lay.addWidget(self.id_field)

        net_btns = QHBoxLayout()
        self.btn_active = QPushButton(T("make_active"))
        self.btn_active.clicked.connect(self._on_make_active)
        self.btn_reconnect = QPushButton(T("reconnect"))
        self.btn_reconnect.clicked.connect(self._on_reconnect)
        self.btn_change_key = QPushButton(T("change_key"))
        self.btn_change_key.clicked.connect(self._on_change_key)
        self.btn_rename = QPushButton(T("rename"))
        self.btn_rename.clicked.connect(self._on_rename)
        self.btn_transfer = QPushButton(T("transfer"))
        self.btn_transfer.clicked.connect(self._on_transfer)
        self.btn_copy = QPushButton(T("copy_id"))
        self.btn_copy.clicked.connect(self._on_copy_id)
        self.btn_delete = QPushButton(T("leave_network"))
        self.btn_delete.clicked.connect(self._on_leave)
        for b in (self.btn_active, self.btn_reconnect, self.btn_change_key,
                  self.btn_rename, self.btn_transfer, self.btn_copy, self.btn_delete):
            net_btns.addWidget(b)
        net_lay.addLayout(net_btns)
        body.addWidget(self.net_box, 3)

        self.mem_box = QGroupBox(T("members"))
        mem_lay = QVBoxLayout(self.mem_box)
        self.member_list = QListWidget()
        self.member_list.currentItemChanged.connect(self._on_member_select)
        mem_lay.addWidget(self.member_list, 1)

        self.member_detail = QLabel(T("member_select_hint"))
        self.member_detail.setWordWrap(True)
        self.member_detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        mem_lay.addWidget(self.member_detail)

        member_btns = QHBoxLayout()
        self.btn_member_msg = QPushButton(T("member_message"))
        self.btn_member_msg.clicked.connect(self._on_message_member)
        self.btn_member_copy = QPushButton(T("copy_nid"))
        self.btn_member_copy.clicked.connect(self._on_copy_member_nid)
        member_btns.addWidget(self.btn_member_msg)
        member_btns.addWidget(self.btn_member_copy)
        member_btns.addStretch(1)
        mem_lay.addLayout(member_btns)
        body.addWidget(self.mem_box, 2)

        root.addLayout(body, 1)

        try:
            self.network.connections_changed.connect(self._on_snapshot)
        except Exception:
            pass

        self._set_actions_enabled(False)
        self._set_member_actions(False, False)

    # ── Important Info ───────────────────────────────────────────────────────
    def show_important_info(self) -> None:
        ImportantInfoDialog(self).exec()

    # ── create / join ────────────────────────────────────────────────────────
    def _on_create(self) -> None:
        self._left_connections = False
        name, ok = QInputDialog.getText(self, T("create_network"), T("enter_network_name"), text=T("network_default_name"))
        if not ok:
            return
        self.network.submit({"op": "create_network", "name": name.strip() or T("network_default_name")})

    def _on_join(self) -> None:
        self._left_connections = False
        net_id, ok = QInputDialog.getText(self, T("join_network"), T("enter_network_id"))
        net_id = (net_id or "").strip()
        if not ok or not net_id:
            return
        self.network.submit({"op": "join_network", "net_id": net_id})

    def _on_opt_out(self) -> None:
        """Leave every overlay and stop being part of Fi.Connections.

        Hiding the tab alone left the memberships alive in the background, and
        switching to another discovery method kept the tab on screen — this is
        the explicit way out.
        """
        confirm = QMessageBox.question(
            self,
            T("connections_opt_out"),
            T("connections_opt_out_confirm"),
        )
        if confirm != QMessageBox.StandardButton.Yes:
            return
        self._left_connections = True
        for net in list(self._networks):
            net_id = str(net.get("id") or "")
            if net_id:
                try:
                    self.network.submit({"op": "leave_network", "net_id": net_id})
                except Exception:
                    logger.debug("leave_network submit failed for %s", net_id, exc_info=True)
        self._networks = []
        self._active_id = ""
        self._selected_id = None
        # Force the next snapshot through the persistence check even though the
        # signature (empty, empty) may match what was last written.
        self._last_persist = None
        try:
            update_mutable_profile(
                self.account,
                self.password,
                saved_networks=[],
                active_network_id="",
            )
        except Exception:
            logger.debug("clearing saved Fi.Connections networks failed", exc_info=True)
        self.net_list.clear()
        self._update_status()
        self._on_select()
        self.opt_out_requested.emit()

    # ── snapshot handling ────────────────────────────────────────────────────
    def _on_snapshot(self, snapshot: dict) -> None:
        networks = list((snapshot or {}).get("networks") or [])
        if self._left_connections:
            if networks:
                # Built before the node processed our leaves.  Showing (and
                # persisting) it would undo the opt-out for one tick.
                return
            self._left_connections = False
        self._networks = networks
        self._active_id = (snapshot or {}).get("active") or ""
        self._rebuild_list()
        self._update_status()
        self._persist()

    def _rebuild_list(self) -> None:
        self._rebuilding = True
        prev = self._selected_id
        self.net_list.clear()
        for net in self._networks:
            net_id = net.get("id", "")
            name = net.get("name", net_id[:16])
            star = "★ " if net_id == self._active_id else ""
            owner = " 👑" if net.get("owner_nid") == self.account.nid else ""
            item = QListWidgetItem(f"{star}{name}{owner}  [{net_id}]")
            item.setData(Qt.ItemDataRole.UserRole, net_id)
            self.net_list.addItem(item)
            if net_id == prev:
                self.net_list.setCurrentItem(item)
        self._rebuilding = False
        if prev is None and self.net_list.count():
            self.net_list.setCurrentRow(0)
        self._on_select()

    def _selected_network(self) -> Optional[Dict[str, Any]]:
        for net in self._networks:
            if net.get("id") == self._selected_id:
                return net
        return None

    def _on_select(self, *_args) -> None:
        if self._rebuilding:
            return
        item = self.net_list.currentItem()
        self._selected_id = item.data(Qt.ItemDataRole.UserRole) if item else None
        net = self._selected_network()
        has = net is not None
        self._set_actions_enabled(has)
        if not net:
            self.detail_label.setText("")
            self.id_field.clear()
            self._selected_member_nid = None
            self._refresh_members([])
            return
        net_id = net.get("id", "")
        members = net.get("members") or []
        online = sum(1 for m in members if m.get("online"))
        owner_nid = net.get("owner_nid", "")
        owner_txt = T("owner_label") + ": " + (owner_nid[:12] + "…" if owner_nid else "—")
        active_txt = (" · " + T("active_network")) if net_id == self._active_id else ""
        self.detail_label.setText(
            f"{net.get('name', net_id)}{active_txt}\n{owner_txt}\n{online}/{len(members)} {T('member_online')}"
        )
        self.id_field.setText(net_id)
        self.btn_transfer.setEnabled(owner_nid == self.account.nid)
        self._refresh_members(members)

    @staticmethod
    def _member_text(m: Dict[str, Any]) -> str:
        dot = "●" if m.get("online") else "○"
        crown = " 👑" if m.get("owner") else ""
        self_mark = (" · " + T("member_self")) if m.get("self") else ""
        lock = " 🔒" if m.get("encrypted") else ""
        name = m.get("name") or (m.get("nid") or "")[:8]
        return f"{dot} {name}{crown}{self_mark}{lock}"

    def _refresh_members(self, members: List[Dict[str, Any]]) -> None:
        previous = self._selected_member_nid
        selected_item = None
        self._rebuilding_members = True
        try:
            # ``clear()`` tears the rows down; it ran on every language switch
            # and on every roster update, and destroying rows while Qt was
            # repolishing the tab is where the native crash appeared.  When the
            # same people are on screen, only their text changes, so the rows
            # are patched in place.
            same_roster = self.member_list.count() == len(members) and all(
                (self.member_list.item(i).data(Qt.ItemDataRole.UserRole) or {}).get("nid")
                == m.get("nid")
                for i, m in enumerate(members)
            )
            if same_roster:
                for i, m in enumerate(members):
                    item = self.member_list.item(i)
                    item.setText(self._member_text(m))
                    item.setData(Qt.ItemDataRole.UserRole, dict(m))
                    if previous and m.get("nid") == previous:
                        selected_item = item
            else:
                self.member_list.clear()
                for m in members:
                    item = QListWidgetItem(self._member_text(m))
                    item.setData(Qt.ItemDataRole.UserRole, dict(m))
                    self.member_list.addItem(item)
                    if previous and m.get("nid") == previous:
                        selected_item = item
            if selected_item is not None:
                self.member_list.setCurrentItem(selected_item)
            elif self.member_list.count():
                self.member_list.setCurrentRow(0)
        finally:
            self._rebuilding_members = False
        self._on_member_select()

    def _current_member(self) -> Optional[Dict[str, Any]]:
        item = self.member_list.currentItem()
        return dict(item.data(Qt.ItemDataRole.UserRole) or {}) if item else None

    def _on_member_select(self, *_args) -> None:
        if self._rebuilding_members:
            return
        member = self._current_member()
        self._selected_member_nid = (member or {}).get("nid")
        if not member:
            self.member_detail.setText(T("member_select_hint"))
            self._set_member_actions(False, False)
            return
        nid = member.get("nid", "")
        name = member.get("name") or nid[:8]
        state = T("member_online") if member.get("online") else T("member_offline")
        owner = (" · " + T("owner_label")) if member.get("owner") else ""
        secure = (" · " + T("member_encrypted")) if member.get("encrypted") else ""
        self.member_detail.setText(f"{name}{owner}\n{state}{secure}\n{nid}")
        self._set_member_actions(
            can_copy=bool(nid),
            can_message=bool(nid) and not member.get("self") and bool(member.get("online")),
        )

    def _set_member_actions(self, can_copy: bool, can_message: bool) -> None:
        self.btn_member_copy.setEnabled(can_copy)
        self.btn_member_msg.setEnabled(can_message)

    def _on_message_member(self) -> None:
        member = self._current_member()
        nid = (member or {}).get("nid", "")
        if nid and self.on_open_chat:
            self.on_open_chat(nid)

    def _on_copy_member_nid(self) -> None:
        member = self._current_member()
        nid = (member or {}).get("nid", "")
        if nid:
            QApplication.clipboard().setText(nid)

    def _update_status(self) -> None:
        if not self._networks:
            self.status_label.setText(T("no_networks"))
            return
        if self._active_id:
            net = next((n for n in self._networks if n.get("id") == self._active_id), None)
            members = (net or {}).get("members") or []
            online = sum(1 for m in members if m.get("online"))
            if online > 1:
                self.status_label.setText(T("connected"))
            else:
                self.status_label.setText(T("status_searching"))
        else:
            self.status_label.setText(T("disconnected"))

    def _set_actions_enabled(self, enabled: bool) -> None:
        for b in (self.btn_active, self.btn_reconnect, self.btn_change_key,
                  self.btn_rename, self.btn_transfer, self.btn_copy, self.btn_delete):
            b.setEnabled(enabled)

    # ── per-network actions ──────────────────────────────────────────────────
    def _on_refresh(self) -> None:
        """Force a discovery sweep and a fresh roster right now."""
        self.status_label.setText(T("refreshing"))
        self.network.submit({"op": "refresh_discovery"})

    def _on_make_active(self) -> None:
        if self._selected_id:
            self.network.submit({"op": "set_active_network", "net_id": self._selected_id})

    def _on_reconnect(self) -> None:
        if self._selected_id:
            self.network.submit({"op": "join_network", "net_id": self._selected_id})

    def _on_change_key(self) -> None:
        """Re-point the selected entry at a different network key.

        The id used to be one-way: the join dialog threw the typed value away
        and the field was read-only, so one typo meant deleting and recreating
        the network.  Joining under the new key activates it; the old entry can
        be removed with Leave.
        """
        net = self._selected_network()
        if not net:
            return
        old_id = net.get("id", "")
        new_id, ok = QInputDialog.getText(
            self, T("change_key"), T("enter_network_id"), text=old_id
        )
        new_id = (new_id or "").strip()
        if not ok or not new_id or new_id == old_id:
            return
        self.network.submit({"op": "join_network", "net_id": new_id, "name": net.get("name", "")})
        self.network.submit({"op": "set_active_network", "net_id": new_id})

    def _on_rename(self) -> None:
        net = self._selected_network()
        if not net:
            return
        name, ok = QInputDialog.getText(self, T("rename"), T("enter_network_name"), text=net.get("name", ""))
        if ok and name.strip():
            self.network.submit({"op": "rename_network", "net_id": net.get("id", ""), "name": name.strip()})

    def _on_transfer(self) -> None:
        net = self._selected_network()
        if not net:
            return
        target, ok = QInputDialog.getText(self, T("transfer"), T("transfer_to"))
        target = (target or "").strip()
        if ok and target:
            self.network.submit({"op": "transfer_network", "net_id": net.get("id", ""), "target_nid": target})

    def _on_copy_id(self) -> None:
        if self._selected_id:
            QApplication.clipboard().setText(self._selected_id)

    def _on_leave(self) -> None:
        net = self._selected_network()
        if not net:
            return
        confirm = QMessageBox.question(self, T("leave_network"), net.get("name", net.get("id", "")))
        if confirm != QMessageBox.StandardButton.Yes:
            return
        self.network.submit({"op": "leave_network", "net_id": net.get("id", "")})

    # ── persistence (encrypted .fdbt) ────────────────────────────────────────
    def _persist(self) -> None:
        saved = [{"id": n.get("id", ""), "name": n.get("name", "")} for n in self._networks if n.get("id")]
        signature = (tuple((s["id"], s["name"]) for s in saved), self._active_id)
        if signature == self._last_persist:
            return
        self._last_persist = signature
        try:
            update_mutable_profile(
                self.account,
                self.password,
                saved_networks=saved,
                active_network_id=self._active_id,
            )
        except Exception:
            pass

    # ── i18n ─────────────────────────────────────────────────────────────────
    def retranslate(self) -> None:
        self.btn_refresh.setText(T("refresh"))
        self.btn_refresh.setToolTip(T("refresh_hint"))
        self.btn_info.setText(T("important_info"))
        self.btn_create.setText(T("create_network"))
        self.btn_join.setText(T("join_network"))
        self.btn_opt_out.setText(T("connections_opt_out"))
        self.btn_opt_out.setToolTip(T("connections_opt_out_hint"))
        self.btn_active.setText(T("make_active"))
        self.btn_reconnect.setText(T("reconnect"))
        self.btn_change_key.setText(T("change_key"))
        self.btn_rename.setText(T("rename"))
        self.btn_transfer.setText(T("transfer"))
        self.btn_copy.setText(T("copy_id"))
        self.btn_delete.setText(T("leave_network"))
        self.btn_member_msg.setText(T("member_message"))
        self.btn_member_copy.setText(T("copy_nid"))
        self.id_field.setPlaceholderText(T("network_id"))
        self.net_box.setTitle(T("saved_networks"))
        self.mem_box.setTitle(T("members"))
        self.member_detail.setText(T("member_select_hint"))
        self._update_status()
        # Redraws the detail lines and asks for the roster again: the rows carry
        # a translated "this is you" suffix, but ``_refresh_members`` patches
        # their text in place when the people did not change.
        self._on_select()
