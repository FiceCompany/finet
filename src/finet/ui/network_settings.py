"""Network settings: pick how Fi.Net connects, then configure that method.

The panel is deliberately two-stage.  Stage one is a plain chooser — Fi.Net has
four mutually exclusive ways to find people, and which one is active changes
what the rest of the program does, so it should never be a value buried inside a
long form.  Stage two shows only the controls that belong to the chosen method,
plus a live state summary, and keeps a permanent "change connection type"
button so the choice never becomes a one-way door.
"""
from __future__ import annotations

import logging
import platform
import re
import socket
import time

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFontDatabase
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
    QFrame,
)

from finet.core.account import NETWORK_EXTRAS, update_mutable_profile
from finet.core.config import (
    DEFAULT_DHT_NETWORK,
    DEFAULT_DHT_ROUTERS,
    DEFAULT_TRANSPORT_MODE,
    DHT_NETWORK_CUSTOM,
    DHT_NETWORK_MAINLINE,
    lan_udp_port,
    TRANSPORT_AUTO,
    TRANSPORT_BOOTSTRAP,
    TRANSPORT_CONNECTIONS,
    TRANSPORT_DHT,
    TRANSPORT_SERVER,
    set_custom_ice_servers,
)
from finet.network.relay import ROLE_DIRECT, ROLE_RELAYED
from finet.ui.i18n import T
from finet.ui.network_map import NetworkMapDialog
from finet.ui.unsaved import UnsavedBar
from finet.version import PRODUCT

logger = logging.getLogger("finet.ui.network_settings")


def _local_ipv4_addresses() -> list[str]:
    ips: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = str(info[4][0] or "").strip()
            if addr and not addr.startswith("127.") and addr not in ips:
                ips.append(addr)
    except OSError:
        pass
    return ips


def build_network_diagnostics_report(snapshot: dict | None, account=None) -> str:
    """Format a plain-text connection diagnostics report from the live snapshot."""
    snap = dict(snapshot or {})
    dht = dict(snap.get("dht") or {})
    nat = dict(snap.get("nat") or {})
    relay = dict(snap.get("relay") or {})
    boot = dict(snap.get("bootstrap") or {})
    own = dict(snap.get("own_server") or {})
    yn = lambda val: T("net_diag_yes") if val else T("net_diag_no")

    mode = str(snap.get("mode") or getattr(account, "transport_mode", "") or "—")
    scopes = ", ".join(snap.get("scopes") or []) or "—"
    methods = ", ".join(snap.get("network_methods") or []) or "—"
    port = snap.get("port") or getattr(account, "port", 0) or "—"
    fw_text = T("net_diag_fw_ok") if snap.get("fw_ok", True) else T("net_diag_fw_blocked")
    local_ips = ", ".join(_local_ipv4_addresses()) or "—"
    public_ip = str(nat.get("external_ip") or snap.get("public_ip") or "—")
    ext_port = nat.get("external_port") or "—"
    nat_state = str(nat.get("state") or "—")
    nat_method = str(nat.get("method") or "—")

    lines = [
        f"=== {T('net_diag_title')} ===",
        f"{T('net_diag_section_general')}: {PRODUCT} | {platform.system()} {platform.release()} | {time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"  Mode: {mode} | Multi-network: {yn(snap.get('multi_network'))}",
        f"  Methods: {methods} | Scopes: {scopes}",
        "",
        f"{T('net_diag_section_ports')}:",
        f"  TCP listen: {port} | UDP LAN discovery: {lan_udp_port()}",
        f"  Windows Firewall: {fw_text}",
        f"  {T('net_diag_local_ips')}: {local_ips}",
        "",
        f"{T('net_diag_section_nat')}:",
        f"  State: {nat_state} ({nat_method}) | Public IP: {public_ip} | External port: {ext_port}",
        "",
        f"{T('net_diag_section_dht')}:",
        f"  Network: {dht.get('network', '—')} | State: {dht.get('state', '—')} | Seeds: {dht.get('seeds', 0)}",
        f"  Responding DHT nodes: {dht.get('responding_nodes', 0)} | Fi.Net peers/addrs: {snap.get('finet_nodes', 0)} / {snap.get('finet_addresses', dht.get('finet_peers', 0))}",
        f"  Packets sent/recv: {dht.get('packets_sent', 0)} / {dht.get('packets_received', 0)} | Lookups: {dht.get('lookups', 0)}",
    ]
    if dht.get("last_error"):
        lines.append(f"  Last DHT error: {dht.get('last_error')}")

    lines.extend([
        "",
        f"{T('net_diag_section_relay')}:",
        f"  Role: {relay.get('role', '—')} | Relay enabled: {yn(relay.get('enabled', True))}",
        f"  Connected relay nID: {relay.get('relay_nid') or '—'} | Relay active: {yn(relay.get('relay_connected'))}",
        f"  Clients: {relay.get('clients', 0)}/{relay.get('capacity', 0)} | Forwarded/Delivered/Failed: {relay.get('forwarded', 0)}/{relay.get('delivered', 0)}/{relay.get('failed', 0)}",
        "",
        f"{T('net_diag_section_peers')}:",
        f"  Live peers: {snap.get('peers', 0)} (in: {snap.get('peers_inbound', 0)}, out: {snap.get('peers_outbound', 0)})",
        f"  Encrypted TCP peers: {snap.get('peers_encrypted', 0)} | UDP encrypted sessions: {snap.get('udp_encrypted', 0)}",
    ])

    boot_addrs = boot.get("addresses") or []
    if boot_addrs or boot.get("enabled"):
        lines.append(
            f"  Bootstrap: enabled={yn(boot.get('enabled'))}, connected={boot.get('connected', 0)}/{len(boot_addrs)}, state={boot.get('state', '—')}"
        )
    if own.get("address") or own.get("state"):
        lines.append(
            f"  Own Server: state={own.get('state', '—')}, address={own.get('address') or '—'}, relay={yn(own.get('relay'))}"
        )
    dial_failures = list(snap.get("dial_failures") or [])
    if dial_failures:
        lines.extend(["", f"{T('net_diag_section_dials')}:"])
        for item in dial_failures[:8]:
            host = item.get("host", "?")
            port = item.get("port", "?")
            reason = item.get("reason") or "no answer"
            retry_in = int(item.get("retry_in") or 0)
            suffix = f" | {T('net_diag_retry_in', sec=retry_in)}" if retry_in > 0 else ""
            lines.append(f"  {host}:{port} — {reason}{suffix}")
    return "\n".join(lines)


class NetworkDiagnosticsDialog(QDialog):
    """Modal/floating diagnostic summary with one-click copy."""

    def __init__(self, snapshot: dict | None = None, account=None, on_refresh=None, parent=None):
        super().__init__(parent)
        self._account = account
        self._on_refresh = on_refresh
        self._snapshot: dict = dict(snapshot or {})
        self.setWindowTitle(T("net_diag_title"))
        self.resize(560, 440)

        layout = QVBoxLayout(self)
        self.report_view = QPlainTextEdit()
        self.report_view.setReadOnly(True)
        self.report_view.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        layout.addWidget(self.report_view, 1)

        footer = QHBoxLayout()
        self.copied_label = QLabel("")
        self.copied_label.setStyleSheet("color: #4ade80;")
        self._copy_clear_timer = QTimer(self)
        self._copy_clear_timer.setSingleShot(True)
        self._copy_clear_timer.setInterval(2500)
        self._copy_clear_timer.timeout.connect(self.copied_label.clear)
        self.btn_refresh = QPushButton(T("refresh"))
        self.btn_refresh.clicked.connect(self._handle_refresh)
        self.btn_copy = QPushButton(T("net_diag_copy"))
        self.btn_copy.clicked.connect(self._copy_report)
        self.btn_close = QPushButton(T("close"))
        self.btn_close.clicked.connect(self.accept)
        footer.addWidget(self.copied_label, 1)
        footer.addWidget(self.btn_refresh)
        footer.addWidget(self.btn_copy)
        footer.addWidget(self.btn_close)
        layout.addLayout(footer)
        self.set_snapshot(self._snapshot)

    def set_snapshot(self, snapshot: dict | None) -> None:
        self._snapshot = dict(snapshot or {})
        self.report_view.setPlainText(
            build_network_diagnostics_report(self._snapshot, self._account)
        )

    def _handle_refresh(self) -> None:
        if callable(self._on_refresh):
            self._on_refresh()
        self.set_snapshot(self._snapshot)

    def _copy_report(self) -> None:
        app = QApplication.instance()
        if app is not None:
            app.clipboard().setText(self.report_view.toPlainText())
        self.copied_label.setText(T("net_diag_copied"))
        self._copy_clear_timer.start()

    def retranslate(self) -> None:
        self.setWindowTitle(T("net_diag_title"))
        self.btn_refresh.setText(T("refresh"))
        self.btn_copy.setText(T("net_diag_copy"))
        self.btn_close.setText(T("close"))
        self.set_snapshot(self._snapshot)


class NetworkSettingsTab(QWidget):
    """The independent "Network" tab."""

    switch_relay_requested = pyqtSignal()

    def __init__(
        self,
        account,
        password: str,
        parent=None,
        on_transport_changed=None,
        on_bootstrap_changed=None,
        on_dht_changed=None,
        on_relay_changed=None,
        on_open_connections=None,
        on_refresh=None,
        on_auto_detect=None,
        on_active_networks_changed=None,
        on_dht_servers_changed=None,
        on_allow_inbound=None,
    ):
        super().__init__(parent)
        self.account = account
        self.password = password
        self.on_transport_changed = on_transport_changed
        self.on_bootstrap_changed = on_bootstrap_changed
        self.on_dht_changed = on_dht_changed
        self.on_relay_changed = on_relay_changed
        self.on_open_connections = on_open_connections
        self.on_refresh = on_refresh
        self.on_auto_detect = on_auto_detect
        self.on_active_networks_changed = on_active_networks_changed
        self.on_dht_servers_changed = on_dht_servers_changed
        self.on_allow_inbound = on_allow_inbound
        self._last_snapshot: dict = {}
        self._fw_pending_until = 0.0
        self._diag_dialog: NetworkDiagnosticsDialog | None = None
        self._map_dialog: NetworkMapDialog | None = None

        mode = str(getattr(account, "transport_mode", "") or DEFAULT_TRANSPORT_MODE).lower()
        self._mode = mode if mode in (
            TRANSPORT_AUTO, TRANSPORT_DHT, TRANSPORT_BOOTSTRAP,
            TRANSPORT_CONNECTIONS, TRANSPORT_SERVER,
        ) else DEFAULT_TRANSPORT_MODE

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)

        header = QHBoxLayout()
        self.title = QLabel(T("net_current_title"))
        self.title.setStyleSheet("font-weight: bold;")
        header.addWidget(self.title)
        header.addStretch(1)
        self.refresh_button = QPushButton(T("refresh"))
        self.refresh_button.setToolTip(T("refresh_hint"))
        self.refresh_button.clicked.connect(self._on_refresh)
        header.addWidget(self.refresh_button)
        self.diag_button = QPushButton(T("net_diag_btn"))
        self.diag_button.setToolTip(T("net_diag_hint"))
        self.diag_button.clicked.connect(self._open_diagnostics)
        header.addWidget(self.diag_button)
        self.map_button = QPushButton(T("network_map_btn"))
        self.map_button.clicked.connect(self._open_network_map)
        header.addWidget(self.map_button)
        self.switch_button = QPushButton(T("net_switch"))
        self.switch_button.clicked.connect(self.show_chooser)
        header.addWidget(self.switch_button)
        root.addLayout(header)

        self.stack = QStackedWidget()
        self.chooser = self._build_chooser()
        self.panel = self._build_panel()
        self.stack.addWidget(self.chooser)
        self.stack.addWidget(self.panel)
        root.addWidget(self.stack, 1)

        done = bool(getattr(account, "network_setup_done", False))
        if done:
            self.stack.setCurrentWidget(self.panel)
            self.switch_button.setVisible(True)
        else:
            self.stack.setCurrentWidget(self.chooser)
            self.switch_button.setVisible(False)
        self._apply_mode_visibility()

    # ── stage one: choose a method ───────────────────────────────────────────
    def _build_chooser(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        self.choose_title = QLabel(T("net_choose_title"))
        self.choose_title.setStyleSheet("font-size: 16px; font-weight: bold;")
        lay.addWidget(self.choose_title)
        self.choose_hint = QLabel(T("net_choose_hint"))
        self.choose_hint.setWordWrap(True)
        self.choose_hint.setStyleSheet("color: palette(mid);")
        lay.addWidget(self.choose_hint)

        self.choose_buttons: dict[str, QPushButton] = {}
        for mode, title_key, desc_key in (
            (TRANSPORT_AUTO, "net_choose_auto", "net_choose_auto_desc"),
            (TRANSPORT_DHT, "net_choose_dht", "net_choose_dht_desc"),
            (TRANSPORT_BOOTSTRAP, "net_choose_bootstrap", "net_choose_bootstrap_desc"),
            (TRANSPORT_CONNECTIONS, "net_choose_connections", "net_choose_connections_desc"),
            (TRANSPORT_SERVER, "net_choose_server", "net_choose_server_desc"),
        ):
            button = QPushButton(f"{T(title_key)}\n{T(desc_key)}")
            button.setMinimumHeight(64)
            button.setStyleSheet("text-align: left; padding: 8px 12px;")
            button.clicked.connect(lambda _checked=False, m=mode: self._choose(m))
            self.choose_buttons[mode] = button
            lay.addWidget(button)
        lay.addStretch(1)
        return page

    def show_chooser(self) -> None:
        """Go back to the method picker without changing anything."""
        self.stack.setCurrentWidget(self.chooser)
        self.switch_button.setVisible(False)

    def choose_mode(self, mode: str) -> None:
        """Apply a transport method from outside the chooser.

        Used when leaving Fi.Connections has to move discovery back to the
        default method; the chooser's own buttons call the same code path.
        """
        if mode in (
            TRANSPORT_AUTO, TRANSPORT_DHT, TRANSPORT_BOOTSTRAP,
            TRANSPORT_CONNECTIONS, TRANSPORT_SERVER,
        ):
            self._choose(mode)

    def _choose(self, mode: str) -> None:
        """Apply the picked method and open its settings page."""
        self._mode = mode
        peers = self._bootstrap_list()
        extras = self._extras()
        multi = self._supports_extras(mode) and bool(extras)
        updates = dict(
            transport_mode=mode,
            network_setup_done=True,
            bootstrap_enabled=mode == TRANSPORT_BOOTSTRAP,
            bootstrap_peers=peers,
            active_networks=extras,
            multi_network=multi,
        )
        if mode == TRANSPORT_CONNECTIONS or TRANSPORT_CONNECTIONS in extras:
            updates["connections_tab"] = True
        if mode == TRANSPORT_SERVER:
            updates["own_server"] = self.own_server.text().strip()
        self._persist_network(**updates)
        self._apply_mode_visibility()
        self.stack.setCurrentWidget(self.panel)
        self.switch_button.setVisible(True)
        if self.on_transport_changed:
            self.on_transport_changed(mode, peers, self.own_server.text().strip())
        if self.on_active_networks_changed:
            self.on_active_networks_changed(extras, multi)

    # ── stage two: live state + the chosen method's controls ────────────────
    def _build_panel(self) -> QWidget:
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        lay = QVBoxLayout(content)
        scroll.setWidget(content)
        outer.addWidget(scroll)

        # ── live summary ────────────────────────────────────────────────────
        self.state_box = QGroupBox(T("net_state_group"))
        summary_form = QFormLayout(self.state_box)
        self.dht_state_label = QLabel("—")
        self.dht_state_label.setWordWrap(True)
        self.dht_state_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.dht_state_caption = QLabel(T("conn_dht_state"))
        summary_form.addRow(self.dht_state_caption, self.dht_state_label)

        self.peers_label = QLabel("—")
        self.peers_caption = QLabel(T("conn_peers"))
        summary_form.addRow(self.peers_caption, self.peers_label)

        self.role_label = QLabel("—")
        self.role_label.setWordWrap(True)
        self.role_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.role_caption = QLabel(T("conn_role"))
        summary_form.addRow(self.role_caption, self.role_label)
        lay.addWidget(self.state_box)

        # ── active networks: add and remove in one click ─────────────────────
        self.quick_box = QGroupBox(T("net_active_networks"))
        quick_lay = QVBoxLayout(self.quick_box)
        self.quick_hint = QLabel(T("net_quick_hint"))
        self.quick_hint.setWordWrap(True)
        self.quick_hint.setStyleSheet("color: palette(mid);")
        quick_lay.addWidget(self.quick_hint)
        self.quick_rows: dict[str, dict] = {}
        for token in (TRANSPORT_DHT, *NETWORK_EXTRAS):
            row = QWidget()
            row_lay = QHBoxLayout(row)
            row_lay.setContentsMargins(0, 0, 0, 0)
            name = QLabel()
            name.setStyleSheet("font-weight: bold;")
            state = QLabel()
            state.setStyleSheet("color: palette(mid);")
            remove = QPushButton(T("net_network_remove"))
            remove.clicked.connect(
                lambda _checked=False, t=token: self._remove_network(t)
            )
            row_lay.addWidget(name)
            row_lay.addWidget(state, 1)
            row_lay.addWidget(remove)
            quick_lay.addWidget(row)
            self.quick_rows[token] = {
                "row": row, "name": name, "state": state, "remove": remove,
            }
        self.quick_all_added = QLabel(T("net_network_all_added"))
        self.quick_all_added.setStyleSheet("color: palette(mid);")
        quick_lay.addWidget(self.quick_all_added)
        add_row = QHBoxLayout()
        self.quick_add_combo = QComboBox()
        self.btn_network_add = QPushButton(T("net_network_add"))
        self.btn_network_add.clicked.connect(self._on_network_add)
        add_row.addWidget(self.quick_add_combo, 1)
        add_row.addWidget(self.btn_network_add)
        quick_lay.addLayout(add_row)
        lay.addWidget(self.quick_box)

        # ── automatic DHT selection ─────────────────────────────────────────
        self.auto_box = QGroupBox(T("net_auto_group"))
        auto_form = QFormLayout(self.auto_box)
        self.auto_best_label = QLabel("—")
        self.auto_best_label.setWordWrap(True)
        self.auto_best_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.auto_best_caption = QLabel(T("net_auto_best"))
        auto_form.addRow(self.auto_best_caption, self.auto_best_label)
        self.btn_auto_detect = QPushButton(T("net_auto_detect"))
        self.btn_auto_detect.clicked.connect(self._on_auto_detect)
        auto_form.addRow("", self.btn_auto_detect)
        self.auto_hint = QLabel(T("net_auto_hint"))
        self.auto_hint.setWordWrap(True)
        self.auto_hint.setStyleSheet("color: palette(mid);")
        auto_form.addRow("", self.auto_hint)
        lay.addWidget(self.auto_box)

        # ── extra DHT servers (additive in every DHT mode) ──────────────────
        self.dht_servers_box = QGroupBox(T("net_dht_servers_group"))
        servers_lay = QVBoxLayout(self.dht_servers_box)
        self.dht_servers_list = QListWidget()
        self.dht_servers_list.setMaximumHeight(80)
        for server in (getattr(self.account, "dht_servers", []) or []):
            self.dht_servers_list.addItem(str(server))
        servers_lay.addWidget(self.dht_servers_list)
        add_row = QHBoxLayout()
        self.dht_server_input = QLineEdit()
        self.dht_server_input.setPlaceholderText(T("net_dht_servers_placeholder"))
        self.dht_server_input.returnPressed.connect(self._add_dht_server)
        self.btn_dht_server_add = QPushButton(T("net_dht_servers_add"))
        self.btn_dht_server_add.clicked.connect(self._add_dht_server)
        self.btn_dht_server_remove = QPushButton(T("net_dht_servers_remove"))
        self.btn_dht_server_remove.clicked.connect(self._remove_dht_server)
        add_row.addWidget(self.dht_server_input, 1)
        add_row.addWidget(self.btn_dht_server_add)
        add_row.addWidget(self.btn_dht_server_remove)
        servers_lay.addLayout(add_row)
        self.dht_servers_hint = QLabel(T("net_dht_servers_hint"))
        self.dht_servers_hint.setWordWrap(True)
        self.dht_servers_hint.setStyleSheet("color: palette(mid);")
        servers_lay.addWidget(self.dht_servers_hint)
        lay.addWidget(self.dht_servers_box)

        # ── DHT / Fi.Connections share the DHT settings ─────────────────────
        self.dht_box = QGroupBox(T("net_dht_group"))
        dht_form = QFormLayout(self.dht_box)
        self.dht_network = QComboBox()
        self.dht_network.addItem(T("conn_dht_mainline"), DHT_NETWORK_MAINLINE)
        self.dht_network.addItem(T("conn_dht_custom"), DHT_NETWORK_CUSTOM)
        saved_network = str(getattr(self.account, "dht_network", "") or DEFAULT_DHT_NETWORK)
        self.dht_network.setCurrentIndex(max(0, self.dht_network.findData(saved_network)))
        self.dht_network.currentIndexChanged.connect(self._on_dht_network_changed)
        self.dht_network_caption = QLabel(T("conn_dht_network"))
        dht_form.addRow(self.dht_network_caption, self.dht_network)

        self.dht_net_state_label = QLabel("—")
        self.dht_net_state_label.setWordWrap(True)
        self.dht_net_state_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        dht_form.addRow("", self.dht_net_state_label)

        self.dht_routers = QTextEdit()
        self.dht_routers.setPlaceholderText("\n".join(DEFAULT_DHT_ROUTERS))
        self.dht_routers.setMaximumHeight(70)
        configured_routers = list(getattr(self.account, "dht_routers", []) or [])
        if configured_routers:
            self.dht_routers.setPlainText("\n".join(configured_routers))
        self.dht_routers.focusOutEvent = self._wrap_focus_out(
            self.dht_routers.focusOutEvent, self._on_dht_routers_changed
        )
        self.dht_routers_caption = QLabel(T("conn_dht_routers"))
        dht_form.addRow(self.dht_routers_caption, self.dht_routers)

        self.dht_notice = QLabel(T("conn_dht_notice"))
        self.dht_notice.setWordWrap(True)
        self.dht_notice.setTextFormat(Qt.TextFormat.PlainText)
        self.dht_notice.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.dht_notice.setStyleSheet("color: palette(mid);")
        dht_form.addRow("", self.dht_notice)

        self.nat_label = QLabel("—")
        self.nat_label.setWordWrap(True)
        self.nat_caption = QLabel(T("conn_nat_state"))
        dht_form.addRow(self.nat_caption, self.nat_label)
        lay.addWidget(self.dht_box)

        # ── bootstrap ───────────────────────────────────────────────────────
        self.bootstrap_box = QGroupBox(T("net_bootstrap_group"))
        boot_form = QFormLayout(self.bootstrap_box)
        self.bootstrap_status_label = QLabel("—")
        self.bootstrap_status_label.setWordWrap(True)
        self.bootstrap_status_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.bootstrap_status_caption = QLabel(T("conn_bootstrap_state"))
        boot_form.addRow(self.bootstrap_status_caption, self.bootstrap_status_label)

        self.bootstrap = QTextEdit("\n".join(getattr(self.account, "bootstrap_peers", []) or []))
        self.bootstrap.setPlaceholderText(T("bootstrap_placeholder"))
        self.bootstrap.setMaximumHeight(90)
        self.bootstrap.focusOutEvent = self._wrap_focus_out(
            self.bootstrap.focusOutEvent, self._on_bootstrap_changed
        )
        self.bootstrap_caption = QLabel(T("conn_bootstrap"))
        boot_form.addRow(self.bootstrap_caption, self.bootstrap)
        self.bootstrap_hint = QLabel(T("net_bootstrap_hint"))
        self.bootstrap_hint.setWordWrap(True)
        self.bootstrap_hint.setStyleSheet("color: palette(mid);")
        boot_form.addRow("", self.bootstrap_hint)
        lay.addWidget(self.bootstrap_box)

        # ── incoming connections ────────────────────────────────────────────
        self.fw_box = QGroupBox(T("net_fw_group"))
        fw_lay = QVBoxLayout(self.fw_box)
        self.fw_label = QLabel(T("net_fw_blocked"))
        self.fw_label.setWordWrap(True)
        fw_lay.addWidget(self.fw_label)
        self.btn_fw_allow = QPushButton(T("net_fw_allow"))
        self.btn_fw_allow.clicked.connect(self._on_allow_inbound)
        fw_lay.addWidget(self.btn_fw_allow)
        self.fw_box.setVisible(False)
        lay.addWidget(self.fw_box)

        # ── Fi.Connections ──────────────────────────────────────────────────
        self.connections_box = QGroupBox(T("tab_connections"))
        conn_lay = QVBoxLayout(self.connections_box)
        self.connections_hint = QLabel(T("net_connections_hint"))
        self.connections_hint.setWordWrap(True)
        conn_lay.addWidget(self.connections_hint)
        self.btn_open_connections = QPushButton(T("net_open_connections"))
        self.btn_open_connections.clicked.connect(self._open_connections)
        conn_lay.addWidget(self.btn_open_connections)
        lay.addWidget(self.connections_box)

        # ── your server ─────────────────────────────────────────────────────
        self.server_box = QGroupBox(T("net_server_group"))
        server_form = QFormLayout(self.server_box)
        self.own_server = QLineEdit(str(getattr(self.account, "own_server", "") or ""))
        self.own_server.setPlaceholderText(T("net_server_placeholder"))
        self.own_server_caption = QLabel(T("net_server_address"))
        server_form.addRow(self.own_server_caption, self.own_server)
        self.turn_servers = QLineEdit(
            ", ".join(str(x) for x in (getattr(self.account, "turn_servers", []) or []) if x)
        )
        self.turn_servers.setPlaceholderText(T("net_turn_placeholder"))
        self.turn_servers_caption = QLabel(T("net_turn_servers"))
        server_form.addRow(self.turn_servers_caption, self.turn_servers)
        self.btn_server_apply = QPushButton(T("net_server_apply"))
        self.btn_server_apply.clicked.connect(self._on_server_apply)
        server_form.addRow("", self.btn_server_apply)
        self.unsaved = UnsavedBar(self._on_server_apply, show_button=False)
        self.unsaved.watch(self.own_server, self.turn_servers)
        server_form.addRow(self.unsaved)
        self.own_server_state_label = QLabel("—")
        self.own_server_state_label.setWordWrap(True)
        self.own_server_state_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.own_server_state_caption = QLabel(T("net_server_state"))
        server_form.addRow(self.own_server_state_caption, self.own_server_state_label)
        self.server_hint = QLabel(T("net_server_hint"))
        self.server_hint.setWordWrap(True)
        self.server_hint.setStyleSheet("color: palette(mid);")
        server_form.addRow("", self.server_hint)
        lay.addWidget(self.server_box)

        # ── relaying, shared by every method where it makes sense ───────────
        self.relay_box = QGroupBox(T("conn_relay_group"))
        relay_lay = QVBoxLayout(self.relay_box)
        self.relay_enabled = QCheckBox(T("conn_relay_serve"))
        self.relay_enabled.setChecked(bool(getattr(self.account, "relay_enabled", True)))
        self.relay_enabled.toggled.connect(self._on_relay_toggled)
        relay_lay.addWidget(self.relay_enabled)

        relay_row = QHBoxLayout()
        self.lbl_relay_status_title = QLabel(T("relay_status_label"))
        self.lbl_relay_nid = QLabel(T("relay_none"))
        self.btn_switch_relay = QPushButton(T("relay_switch_btn"))
        self.btn_switch_relay.clicked.connect(self._on_switch_relay)
        relay_row.addWidget(self.lbl_relay_status_title)
        relay_row.addWidget(self.lbl_relay_nid, 1)
        relay_row.addWidget(self.btn_switch_relay)
        relay_lay.addLayout(relay_row)

        self.role_help = QLabel(T("conn_role_help"))
        self.role_help.setWordWrap(True)
        self.role_help.setStyleSheet("color: palette(mid);")
        relay_lay.addWidget(self.role_help)
        lay.addWidget(self.relay_box)

        limit_row = QHBoxLayout()
        self.lbl_upload_limit = QLabel(T("upload_limit_label"))
        self.spin_upload_limit = QDoubleSpinBox()
        self.spin_upload_limit.setRange(0.0, 500.0)
        self.spin_upload_limit.setDecimals(1)
        self.spin_upload_limit.setSingleStep(0.5)
        self.spin_upload_limit.setValue(float(getattr(self.account, "upload_limit_mbps", 0.0) or 0.0))
        self.spin_upload_limit.valueChanged.connect(self._on_upload_limit_changed)
        limit_row.addWidget(self.lbl_upload_limit)
        limit_row.addWidget(self.spin_upload_limit)
        limit_row.addStretch(1)
        lay.addLayout(limit_row)

        self.applies_note = QLabel(T("conn_applies_now"))
        self.applies_note.setStyleSheet("color: palette(mid);")
        lay.addWidget(self.applies_note)
        lay.addStretch(1)
        return page

    def _apply_mode_visibility(self) -> None:
        """Show only the blocks that belong to the chosen method.

        Mainline and automatic detection additionally expose the quick setup,
        so Fi.Connections, a bootstrap group or the user's own server can be
        added on top; every other method hides blocks that do not describe it.
        """
        mode = self._mode
        extras = self._extras()
        dht_family = mode in (TRANSPORT_AUTO, TRANSPORT_DHT)
        self.dht_box.setVisible(mode in (TRANSPORT_AUTO, TRANSPORT_DHT, TRANSPORT_CONNECTIONS))
        self.auto_box.setVisible(mode == TRANSPORT_AUTO)
        self.dht_servers_box.setVisible(dht_family)
        self.quick_box.setVisible(dht_family)
        self.bootstrap_box.setVisible(
            mode == TRANSPORT_BOOTSTRAP or (dht_family and TRANSPORT_BOOTSTRAP in extras)
        )
        self.connections_box.setVisible(
            mode == TRANSPORT_CONNECTIONS or (dht_family and TRANSPORT_CONNECTIONS in extras)
        )
        self.server_box.setVisible(
            mode == TRANSPORT_SERVER or (dht_family and TRANSPORT_SERVER in extras)
        )
        self.relay_box.setVisible(mode != TRANSPORT_SERVER)
        custom = (
            mode in (TRANSPORT_AUTO, TRANSPORT_DHT, TRANSPORT_CONNECTIONS)
            and self.dht_network.currentData() == DHT_NETWORK_CUSTOM
        )
        self.dht_routers.setEnabled(custom)
        self.dht_routers_caption.setEnabled(custom)
        self._render_quick()
        if self.auto_best_label.text() in ("", "—"):
            self._render_auto({"auto": mode == TRANSPORT_AUTO})
        self._mode_title()

    def _mode_title(self) -> None:
        key = {
            TRANSPORT_AUTO: "conn_mode_auto",
            TRANSPORT_DHT: "conn_mode_dht",
            TRANSPORT_BOOTSTRAP: "conn_mode_bootstrap",
            TRANSPORT_CONNECTIONS: "conn_mode_connections",
            TRANSPORT_SERVER: "conn_mode_server",
        }.get(self._mode, "conn_mode_dht")
        title = T("net_current", mode=T(key))
        if self._multi_active():
            title += " · " + T("net_multi_suffix")
        self.title.setText(title)

    # ── active networks quick setup ──────────────────────────────────────────
    @staticmethod
    def _supports_extras(mode: str) -> bool:
        return mode in (TRANSPORT_AUTO, TRANSPORT_DHT)

    def _extras(self) -> list[str]:
        """Extra networks the user has added on top of the method."""
        active = getattr(self.account, "active_networks", None)
        if active is not None:
            wanted = set(active)
            return [token for token in NETWORK_EXTRAS if token in wanted]
        if not bool(getattr(self.account, "multi_network", False)):
            return []
        extras = [TRANSPORT_CONNECTIONS]
        if self._bootstrap_list():
            extras.insert(0, TRANSPORT_BOOTSTRAP)
        if str(getattr(self.account, "own_server", "") or "").strip():
            extras.append(TRANSPORT_SERVER)
        return extras

    def _multi_active(self) -> bool:
        return self._supports_extras(self._mode) and bool(self._extras())

    def _network_configured(self, token: str) -> bool:
        if token == TRANSPORT_BOOTSTRAP:
            return bool(self._bootstrap_list())
        if token == TRANSPORT_SERVER:
            return bool(str(getattr(self.account, "own_server", "") or "").strip())
        return True

    def _render_quick(self) -> None:
        """Draw the active rows and the list of networks still to add."""
        if not hasattr(self, "quick_rows"):
            return
        show = self._supports_extras(self._mode)
        self.quick_box.setVisible(show)
        if not show:
            return
        extras = self._extras()
        for token, widgets in self.quick_rows.items():
            active = token == TRANSPORT_DHT or token in extras
            widgets["row"].setVisible(active)
            if not active:
                continue
            widgets["name"].setText(T(f"conn_mode_{token}"))
            if token == TRANSPORT_DHT:
                widgets["state"].setText(T("net_quick_base"))
                widgets["remove"].setVisible(False)
            else:
                widgets["remove"].setVisible(True)
                widgets["remove"].setText(T("net_network_remove"))
                widgets["state"].setText(
                    "" if self._network_configured(token) else T("net_network_unconfigured")
                )
        available = [token for token in NETWORK_EXTRAS if token not in extras]
        self.quick_add_combo.clear()
        for token in available:
            self.quick_add_combo.addItem(T(f"conn_mode_{token}"), token)
        self.quick_add_combo.setVisible(bool(available))
        self.btn_network_add.setVisible(bool(available))
        self.quick_all_added.setVisible(not available)

    def _apply_extras(self, extras: list[str]) -> None:
        extras = [token for token in NETWORK_EXTRAS if token in set(extras)]
        multi = self._supports_extras(self._mode) and bool(extras)
        updates = dict(active_networks=extras, multi_network=multi)
        if TRANSPORT_CONNECTIONS in extras:
            updates["connections_tab"] = True
        self._persist_network(**updates)
        self._apply_mode_visibility()
        if self.on_active_networks_changed:
            self.on_active_networks_changed(extras, multi)

    def _remove_network(self, token: str) -> None:
        if token == TRANSPORT_DHT:
            return
        self._apply_extras([t for t in self._extras() if t != token])

    def _on_network_add(self) -> None:
        token = self.quick_add_combo.currentData()
        if not token:
            return
        self._apply_extras([*self._extras(), token])

    # ── persistence ──────────────────────────────────────────────────────────
    def _persist_network(self, **kwargs) -> None:
        try:
            update_mutable_profile(self.account, self.password, **kwargs)
        except Exception as exc:  # noqa: BLE001 - the field still applies live
            logger.warning("could not persist network settings: %s", exc)

    @staticmethod
    def _wrap_focus_out(original, callback):
        """Call ``callback`` when a widget loses focus, keeping the original."""
        def handler(event):
            try:
                callback()
            finally:
                original(event)
        return handler

    def _on_dht_network_changed(self) -> None:
        self._apply_mode_visibility()
        network = self.dht_network.currentData() or DHT_NETWORK_MAINLINE
        routers = self._dht_router_list()
        self._persist_network(dht_network=network, dht_routers=routers)
        if self.on_dht_changed:
            self.on_dht_changed(network, routers)

    def _on_dht_routers_changed(self) -> None:
        if self.dht_network.currentData() != DHT_NETWORK_CUSTOM:
            return
        routers = self._dht_router_list()
        self._persist_network(dht_routers=routers)
        if self.on_dht_changed:
            self.on_dht_changed(DHT_NETWORK_CUSTOM, routers)

    def _on_bootstrap_changed(self) -> None:
        peers = self._bootstrap_list()
        self._persist_network(bootstrap_peers=peers)
        self._render_quick()
        if self.on_bootstrap_changed:
            self.on_bootstrap_changed(peers)

    def _on_auto_detect(self) -> None:
        """Ask the node to measure the DHT routers again."""
        self.auto_best_label.setText("◐ " + T("net_auto_searching"))
        if self.on_auto_detect:
            self.on_auto_detect()
        else:
            self._on_refresh()

    def _dht_server_values(self) -> list[str]:
        return [self.dht_servers_list.item(i).text().strip()
                for i in range(self.dht_servers_list.count())
                if self.dht_servers_list.item(i).text().strip()]

    def _on_dht_servers_changed(self) -> None:
        servers = self._dht_server_values()
        self._persist_network(dht_servers=servers)
        if self.on_dht_servers_changed:
            self.on_dht_servers_changed(servers)

    def _add_dht_server(self) -> None:
        text = self.dht_server_input.text().strip()
        if not text or any(ch.isspace() for ch in text):
            return
        if ":" in text:
            try:
                port = int(text.rsplit(":", 1)[1])
            except ValueError:
                return
            if not 1 <= port <= 65535:
                return
        if text in self._dht_server_values():
            self.dht_server_input.clear()
            return
        self.dht_servers_list.addItem(text)
        self.dht_server_input.clear()
        self._on_dht_servers_changed()

    def _remove_dht_server(self) -> None:
        row = self.dht_servers_list.currentRow()
        if row < 0:
            return
        self.dht_servers_list.takeItem(row)
        self._on_dht_servers_changed()

    def _on_relay_toggled(self, checked: bool) -> None:
        self._persist_network(relay_enabled=bool(checked))
        if self.on_relay_changed:
            self.on_relay_changed(bool(checked))

    def _on_switch_relay(self) -> None:
        self.lbl_relay_nid.setText(T("relay_switched_notice"))
        self.switch_relay_requested.emit()

    def _on_upload_limit_changed(self, value: float) -> None:
        lim = round(max(0.0, float(value or 0.0)), 2)
        self.account.upload_limit_mbps = lim
        self._persist_network(upload_limit_mbps=lim)

    def _on_server_apply(self) -> bool:
        """Apply the typed address.  Returns False when it is not valid.

        The boolean is what lets ``UnsavedBar.confirm_close`` know that the
        close-time Save actually happened instead of pretending it did.
        """
        address = self.own_server.text().strip()
        if address:
            from finet.network.node import FinetNode

            try:
                FinetNode.parse_server_address(address)
            except ValueError as exc:
                self.own_server_state_label.setText(
                    T("net_server_invalid", reason=str(exc))
                )
                return False
        turns = [
            s.strip()
            for s in self.turn_servers.text().replace("\n", ",").split(",")
            if s.strip()
        ]
        self._persist_network(own_server=address, turn_servers=turns)
        set_custom_ice_servers(turns, address)
        self.unsaved.set_saved()
        self.own_server_state_label.setText(T("net_server_saved"))
        self._render_quick()
        if (
            self._mode == TRANSPORT_SERVER
            or TRANSPORT_SERVER in self._extras()
        ) and self.on_transport_changed:
            self.on_transport_changed(
                self._mode, self._bootstrap_list(), address
            )
        return True

    def _open_connections(self) -> None:
        if self.on_open_connections:
            self.on_open_connections()

    def _on_allow_inbound(self) -> None:
        """Open the node's port: one UAC prompt, then the status refreshes."""
        self.btn_fw_allow.setEnabled(False)
        self.fw_label.setText(T("net_fw_asking"))
        if callable(self.on_allow_inbound):
            self._fw_pending_until = time.monotonic() + 90.0
            self.on_allow_inbound()
        else:
            self._fw_pending_until = 0.0
            self.btn_fw_allow.setEnabled(True)

    def _on_refresh(self) -> None:
        """Force a discovery sweep instead of waiting for the DHT timer."""
        if self.on_refresh:
            self.on_refresh()

    def _open_diagnostics(self) -> None:
        if self._diag_dialog is None:
            dlg = NetworkDiagnosticsDialog(
                self._last_snapshot,
                account=self.account,
                on_refresh=self._on_refresh,
                parent=self,
            )
            dlg.finished.connect(self._on_diag_closed)
            self._diag_dialog = dlg
        else:
            self._diag_dialog.set_snapshot(self._last_snapshot)
        self._diag_dialog.show()
        self._diag_dialog.raise_()
        self._diag_dialog.activateWindow()

    def _open_network_map(self) -> None:
        if self._map_dialog is None:
            dlg = NetworkMapDialog(self._last_snapshot, parent=self)
            dlg.finished.connect(self._on_map_closed)
            self._map_dialog = dlg
        else:
            self._map_dialog.apply_snapshot(self._last_snapshot)
        self._map_dialog.show()
        self._map_dialog.raise_()
        self._map_dialog.activateWindow()

    def _on_map_closed(self) -> None:
        self._map_dialog = None

    def _on_diag_closed(self, *_args) -> None:
        dlg = self._diag_dialog
        self._diag_dialog = None
        if dlg is not None:
            dlg.deleteLater()

    def _dht_router_list(self) -> list[str]:
        return [ln.strip() for ln in self.dht_routers.toPlainText().splitlines() if ln.strip()]

    def _bootstrap_list(self) -> list[str]:
        return [ln.strip() for ln in self.bootstrap.toPlainText().splitlines() if ln.strip()]

    # ── status rendering ─────────────────────────────────────────────────────
    @staticmethod
    def _state_word(state: str) -> str:
        if not state:
            return "—"
        # Wire tokens may use hyphens ("no-routers"); i18n keys are underscores.
        slug = re.sub(r"[^0-9a-zA-Z]+", "_", state).strip("_").lower()
        return T(f"state_{slug}")

    @staticmethod
    def _dht_tooltip(dht: dict) -> str:
        last = float(dht.get("last_packet") or 0.0)
        if last <= 0:
            age_text = T("conn_dht_age_never")
        else:
            seconds = int(max(0.0, time.time() - last))
            age_text = (
                T("conn_dht_age_seconds", seconds=seconds)
                if seconds < 60
                else T("conn_dht_age_minutes", minutes=seconds // 60)
            )
        return T(
            "conn_dht_tooltip",
            found=dht.get("peers_found", 0),
            age=age_text,
            pings=dht.get("presence_pings", 0),
            error=str(dht.get("last_error") or ""),
        )

    def apply_status(self, snapshot: dict) -> None:
        """Render a live snapshot produced by the network thread."""
        if not isinstance(snapshot, dict):
            return
        self._last_snapshot = snapshot
        if self._map_dialog is not None:
            self._map_dialog.apply_snapshot(snapshot)
        dht = snapshot.get("dht") or {}
        state = str(dht.get("state") or "off")
        mark = "●" if state == "connected" else ("◐" if state in ("connecting", "searching") else "○")
        detail = T(
            "conn_dht_detail",
            seeds=dht.get("seeds", 0),
            nodes=int(snapshot.get("finet_nodes") or 0),
            dht_nodes=dht.get("responding_nodes", 0),
            finet=int(snapshot.get("finet_addresses") or dht.get("finet_peers") or 0),
            recent=dht.get("finet_peers_recent", 0),
            sent=dht.get("packets_sent", 0),
            received=dht.get("packets_received", 0),
            lookups=dht.get("lookups", 0),
        )
        channel = str(dht.get("channel") or "")
        if channel:
            detail += " " + T(
                "conn_channel_detail",
                channel=channel,
                enc=int(snapshot.get("peers_encrypted") or 0),
                peers=int(snapshot.get("peers") or 0),
            )
        blocked = not bool(snapshot.get("fw_ok", True))
        self.fw_box.setVisible(blocked)
        if blocked:
            waiting = self._fw_pending_until > time.monotonic()
            self.btn_fw_allow.setEnabled(not waiting)
            self.btn_fw_allow.setText(T("net_fw_allow"))
            self.fw_label.setText(
                T("net_fw_asking") if waiting else T("net_fw_blocked")
            )
        else:
            self._fw_pending_until = 0.0

        self.dht_state_label.setText(f"{mark} {self._state_word(state)} — {detail}")
        self.dht_state_label.setToolTip(self._dht_tooltip(dht))
        self._render_auto(dht)

        net_name = str(dht.get("network") or DHT_NETWORK_MAINLINE)
        net_key = (
            "conn_dht_custom"
            if net_name == DHT_NETWORK_CUSTOM and dht.get("routers")
            else "conn_dht_mainline"
        )
        net_text = (
            f"{mark} {T(net_key)} — "
            + T("conn_dht_net_detail", seeds=dht.get("seeds", 0),
                nodes=dht.get("responding_nodes", 0))
        )
        if net_name == DHT_NETWORK_CUSTOM and not (dht.get("routers") or []):
            net_text += " · " + T("conn_dht_custom_empty")
        self.dht_net_state_label.setText(net_text)

        boot = snapshot.get("bootstrap") or {}
        addresses = boot.get("addresses") or []
        if not addresses:
            self.bootstrap_status_label.setText(f"○ {T('conn_bootstrap_none')}")
            self.bootstrap_status_label.setToolTip("")
        else:
            enabled = bool(boot.get("enabled"))
            connected = int(boot.get("connected") or 0)
            users = int(boot.get("users") or 0)
            if enabled:
                mark = "●" if connected else "○"
                text = (
                    f"{mark} {self._state_word(str(boot.get('state') or 'idle'))} "
                    f"({T('conn_bootstrap_detail', connected=connected, total=len(addresses))})"
                )
                if not connected:
                    failure = next(
                        (a for a in addresses
                         if a.get("state") == "failed" and a.get("error")),
                        None,
                    )
                    if failure:
                        text += f" · {T('conn_bootstrap_reason', reason=failure['error'])}"
            else:
                text = f"○ {T('conn_bootstrap_inactive')}"
            text += f" · {T('conn_bootstrap_users', n=users)}"
            self.bootstrap_status_label.setText(text)
            self.bootstrap_status_label.setToolTip(
                "\n".join(
                    f"{self._state_word(str(a.get('state') or 'idle'))} · {a.get('address', '')}"
                    + (f" · {a['error']}" if a.get("error") else "")
                    + (f" · {a['name']}" if a.get("name") else "")
                    for a in addresses
                )
            )

        nat = snapshot.get("nat") or {}
        nat_state = str(nat.get("state") or "pending")
        if nat_state == "mapped":
            self.nat_label.setText(
                "● " + T(
                    "conn_nat_detail",
                    ip=nat.get("external_ip") or "?",
                    port=nat.get("external_port") or snapshot.get("port", 0),
                    internal=snapshot.get("port", 0),
                ) + f" [{nat.get('method', '')}]"
            )
        elif nat_state == "unavailable":
            self.nat_label.setText("○ " + T("conn_nat_unavailable"))
        else:
            self.nat_label.setText(f"○ {self._state_word(nat_state)}")

        self._render_role(snapshot.get("relay") or {})
        self.peers_label.setText(str(snapshot.get("peers", 0)))
        self._render_own_server(snapshot.get("own_server") or {})
        if self._diag_dialog is not None:
            self._diag_dialog.set_snapshot(snapshot)

    def _render_auto(self, dht: dict) -> None:
        """Show the automatic router choice and every measured router."""
        probes = dict(dht.get("auto_probes") or {})
        best = str(dht.get("auto_best") or "")
        enabled = bool(dht.get("auto"))
        if not enabled:
            self.auto_best_label.setText("○ " + T("net_auto_off"))
            self.auto_best_label.setToolTip("")
            return
        if best:
            rtt = probes.get(best)
            value = T(
                "net_auto_best_value",
                server=best,
                ms=int(round(float(rtt))) if rtt is not None else "?",
            )
            self.auto_best_label.setText("● " + value)
        else:
            self.auto_best_label.setText("◐ " + T("net_auto_searching"))
        if probes:
            lines = [
                f"{label} — {int(round(float(rtt)))} ms"
                for label, rtt in sorted(probes.items(), key=lambda item: item[1])
            ]
            self.auto_best_label.setToolTip("\n".join(lines))
        else:
            self.auto_best_label.setToolTip(T("net_auto_none"))

    def _render_own_server(self, status: dict) -> None:
        if not isinstance(status, dict):
            status = {}
        state = str(status.get("state") or "")
        address = str(status.get("address") or self.own_server.text().strip())
        info = status.get("info") or {}
        error = str(status.get("error") or "")
        if state == "connected":
            text = "● " + T("net_server_state_connected", address=address or "?")
        elif state == "connected-no-relay":
            text = "◐ " + T("net_server_state_no_relay", address=address or "?")
        elif state == "connecting":
            text = "◐ " + T("net_server_state_connecting", address=address or "?")
        elif state == "failed":
            text = "○ " + T("net_server_state_failed", address=address or "?", reason=error)
        elif state == "invalid":
            text = "○ " + T("net_server_state_invalid", reason=error)
        elif state == "unconfigured":
            text = "○ " + T("net_server_state_unconfigured")
        else:
            text = "○ " + T("net_server_state_idle")
        if info.get("name"):
            text += " · " + T("net_server_name", name=info.get("name"))
        if status.get("relay"):
            text += " · " + T("net_server_relay_ok")
        self.own_server_state_label.setText(text)

    def _render_role(self, relay: dict) -> None:
        if not isinstance(relay, dict):
            relay = {}
        role = str(relay.get("role") or "")
        enabled = bool(relay.get("enabled", True))
        clients = int(relay.get("clients") or 0)
        capacity = int(relay.get("capacity") or 0)
        forwarded = int(relay.get("forwarded") or 0)
        self.relay_enabled.blockSignals(True)
        self.relay_enabled.setChecked(enabled)
        self.relay_enabled.blockSignals(False)

        relay_nid_str = str(relay.get("relay_nid") or "")
        if relay_nid_str:
            self.lbl_relay_nid.setText(relay_nid_str[:16])
        else:
            self.lbl_relay_nid.setText(T("relay_none"))
        if role == ROLE_DIRECT:
            confirmed = bool(relay.get("confirmed"))
            key = "conn_role_direct_confirmed" if confirmed else "conn_role_direct"
            mark = "●"
            detail = T(
                "conn_role_detail",
                clients=clients, capacity=capacity, forwarded=forwarded,
            )
            text = f"{mark} {T(key)} — {detail}"
            if not enabled:
                text += f" · {T('conn_role_disabled')}"
        elif role == ROLE_RELAYED:
            relay_nid = str(relay.get("relay_nid") or "")
            peers = int(relay.get("relayed_peers") or 0)
            connected = bool(relay.get("relay_connected"))
            if relay_nid:
                mark = "●" if connected else "◐"
                short = relay_nid[:12]
                detail = T("conn_role_relayed_detail", relay=short, peers=peers)
            else:
                mark = "◐"
                detail = T("conn_role_waiting")
            text = f"{mark} {T('conn_role_relayed')} — {detail}"
        else:
            text = f"◐ {T('conn_role_unknown')}"
        self.role_label.setText(text)
        self.role_label.setToolTip(
            T(
                "conn_role_detail",
                clients=clients, capacity=capacity, forwarded=forwarded,
            )
            + f"\nforwarded={forwarded} delivered={int(relay.get('delivered') or 0)}"
            + f" refused={int(relay.get('refused') or 0)} failed={int(relay.get('failed') or 0)}"
        )

    # ── i18n ─────────────────────────────────────────────────────────────────
    def retranslate(self) -> None:
        self.title.setText(T("net_current_title"))
        self.refresh_button.setText(T("refresh"))
        self.refresh_button.setToolTip(T("refresh_hint"))
        self.diag_button.setText(T("net_diag_btn"))
        self.diag_button.setToolTip(T("net_diag_hint"))
        self.map_button.setText(T("network_map_btn"))
        self.switch_button.setText(T("net_switch"))
        if self._diag_dialog is not None:
            self._diag_dialog.retranslate()
        self.choose_title.setText(T("net_choose_title"))
        self.choose_hint.setText(T("net_choose_hint"))
        for mode, key in (
            (TRANSPORT_AUTO, "net_choose_auto"),
            (TRANSPORT_DHT, "net_choose_dht"),
            (TRANSPORT_BOOTSTRAP, "net_choose_bootstrap"),
            (TRANSPORT_CONNECTIONS, "net_choose_connections"),
            (TRANSPORT_SERVER, "net_choose_server"),
        ):
            desc_key = f"{key}_desc"
            if mode in self.choose_buttons:
                self.choose_buttons[mode].setText(f"{T(key)}\n{T(desc_key)}")
        self.dht_state_caption.setText(T("conn_dht_state"))
        self.peers_caption.setText(T("conn_peers"))
        self.role_caption.setText(T("conn_role"))
        self.state_box.setTitle(T("net_state_group"))
        self.quick_box.setTitle(T("net_active_networks"))
        self.quick_hint.setText(T("net_quick_hint"))
        self.btn_network_add.setText(T("net_network_add"))
        self.quick_all_added.setText(T("net_network_all_added"))
        self.auto_box.setTitle(T("net_auto_group"))
        self.auto_best_caption.setText(T("net_auto_best"))
        self.btn_auto_detect.setText(T("net_auto_detect"))
        self.auto_hint.setText(T("net_auto_hint"))
        self.dht_servers_box.setTitle(T("net_dht_servers_group"))
        self.dht_server_input.setPlaceholderText(T("net_dht_servers_placeholder"))
        self.btn_dht_server_add.setText(T("net_dht_servers_add"))
        self.btn_dht_server_remove.setText(T("net_dht_servers_remove"))
        self.dht_servers_hint.setText(T("net_dht_servers_hint"))
        self.dht_box.setTitle(T("net_dht_group"))
        self.bootstrap_box.setTitle(T("net_bootstrap_group"))
        self.dht_network_caption.setText(T("conn_dht_network"))
        self.dht_routers_caption.setText(T("conn_dht_routers"))
        self.dht_notice.setText(T("conn_dht_notice"))
        self.bootstrap_status_caption.setText(T("conn_bootstrap_state"))
        self.bootstrap_caption.setText(T("conn_bootstrap"))
        self.bootstrap_hint.setText(T("net_bootstrap_hint"))
        self.nat_caption.setText(T("conn_nat_state"))
        self.relay_box.setTitle(T("conn_relay_group"))
        self.relay_enabled.setText(T("conn_relay_serve"))
        self.lbl_relay_status_title.setText(T("relay_status_label"))
        self.btn_switch_relay.setText(T("relay_switch_btn"))
        self.lbl_upload_limit.setText(T("upload_limit_label"))
        self.role_help.setText(T("conn_role_help"))
        for index, key in enumerate(("conn_dht_mainline", "conn_dht_custom")):
            text = T(key)
            if self.dht_network.itemText(index) != text:
                self.dht_network.setItemText(index, text)
        self.connections_hint.setText(T("net_connections_hint"))
        self.connections_box.setTitle(T("tab_connections"))
        self.server_box.setTitle(T("net_server_group"))
        self.btn_open_connections.setText(T("net_open_connections"))
        self.own_server.setPlaceholderText(T("net_server_placeholder"))
        self.bootstrap.setPlaceholderText(T("bootstrap_placeholder"))
        self.applies_note.setText(T("conn_applies_now"))
        self.own_server_caption.setText(T("net_server_address"))
        self.turn_servers_caption.setText(T("net_turn_servers"))
        self.turn_servers.setPlaceholderText(T("net_turn_placeholder"))
        self.btn_server_apply.setText(T("net_server_apply"))
        self.unsaved.retranslate()
        self.own_server_state_caption.setText(T("net_server_state"))
        self.server_hint.setText(T("net_server_hint"))
        if self._last_snapshot:
            self._render_auto(self._last_snapshot.get("dht") or {})
        self._render_quick()
        self._mode_title()
