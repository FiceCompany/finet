"""Simple, real-time Network Map widget and dialog driven by FinetNode topology snapshots."""
from __future__ import annotations

import math
from typing import Any, Dict, List

from PyQt6.QtCore import QPointF, Qt
from PyQt6.QtGui import QColor, QFont, QPainter, QPen
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from finet.ui.i18n import T

_ROUTE_COLORS = {
    "direct": "#22c55e",
    "lan": "#38bdf8",
    "relay": "#f59e0b",
}


class NetworkMapCanvas(QWidget):
    """Lightweight QPainter topology graph: self node at center, relay & peers around it."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._topology: Dict[str, Any] = {}
        self.setMinimumSize(520, 290)

    def set_topology(self, topo: Dict[str, Any]) -> None:
        self._topology = dict(topo or {})
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        p.fillRect(self.rect(), QColor("#0f1419"))
        cx, cy = w * 0.5, h * 0.5

        topo = self._topology or {}
        me = topo.get("self") or {}
        relay = topo.get("relay") or {}
        peers: List[Dict[str, Any]] = list(topo.get("peers") or [])
        lan_list: List[Dict[str, Any]] = list(topo.get("lan") or [])

        nodes: List[Dict[str, Any]] = []
        if relay.get("connected") or relay.get("nid"):
            r_nid = str(relay.get("nid") or "")
            nodes.append(
                {
                    "label": f"Relay {r_nid[:8]}" if r_nid else "Relay",
                    "sub": str(relay.get("role") or ""),
                    "color": "#f59e0b" if relay.get("connected") else "#64748b",
                    "dashed": not bool(relay.get("connected")),
                }
            )
        seen_nids = set()
        for peer in peers:
            nid = str(peer.get("nid") or "")
            if nid:
                seen_nids.add(nid)
            route = str(peer.get("route") or "direct")
            nodes.append(
                {
                    "label": str(peer.get("name") or nid[:8] or "Peer")[:18],
                    "sub": route.upper(),
                    "color": _ROUTE_COLORS.get(route, "#22c55e"),
                    "dashed": route == "relay",
                }
            )
        for lp in lan_list:
            nid = str(lp.get("nid") or "")
            if nid and nid in seen_nids:
                continue
            nodes.append(
                {
                    "label": str(lp.get("name") or nid[:8] or "LAN")[:18],
                    "sub": "LAN",
                    "color": _ROUTE_COLORS["lan"],
                    "dashed": False,
                }
            )

        radius_x = max(90.0, w * 0.36)
        radius_y = max(75.0, h * 0.34)
        count = len(nodes)
        font = QFont("Segoe UI", 9)
        p.setFont(font)

        for idx, item in enumerate(nodes):
            angle = (-math.pi / 2.0) + (2.0 * math.pi * idx / max(1, count))
            nx = cx + math.cos(angle) * radius_x
            ny = cy + math.sin(angle) * radius_y
            col = QColor(str(item["color"]))
            pen = QPen(col, 2.0)
            if item.get("dashed"):
                pen.setStyle(Qt.PenStyle.DashLine)
            p.setPen(pen)
            p.drawLine(QPointF(cx, cy), QPointF(nx, ny))

            p.setBrush(QColor("#1a222c"))
            p.setPen(QPen(col, 2.2))
            p.drawEllipse(QPointF(nx, ny), 16.0, 16.0)

            p.setPen(QColor("#e5e7eb"))
            p.drawText(int(nx - 65), int(ny + 20), 130, 18, Qt.AlignmentFlag.AlignCenter, str(item["label"]))
            if item.get("sub"):
                p.setPen(col)
                p.drawText(int(nx - 40), int(ny - 6), 80, 14, Qt.AlignmentFlag.AlignCenter, str(item["sub"]))

        me_col = QColor("#22d3ee")
        p.setBrush(QColor("#132a36"))
        p.setPen(QPen(me_col, 2.8))
        p.drawEllipse(QPointF(cx, cy), 24.0, 24.0)
        p.setPen(QColor("#ffffff"))
        me_name = str(me.get("name") or "You")[:14]
        p.drawText(int(cx - 70), int(cy + 28), 140, 18, Qt.AlignmentFlag.AlignCenter, me_name)
        p.setPen(me_col)
        p.drawText(int(cx - 22), int(cy - 8), 44, 16, Qt.AlignmentFlag.AlignCenter, "YOU")


class NetworkMapDialog(QDialog):
    """Live Network Map showing this node, relay, connected peers, and LAN nodes."""

    def __init__(self, snapshot: Dict[str, Any] | None = None, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(T("network_map_title"))
        self.resize(680, 560)
        lay = QVBoxLayout(self)

        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        lay.addWidget(self.summary_label)

        self.canvas = NetworkMapCanvas(self)
        lay.addWidget(self.canvas, 1)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels([
            T("network_map_col_peer"),
            T("network_map_col_route"),
            T("network_map_col_encrypted"),
            T("network_map_col_address"),
        ])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.table.setMaximumHeight(170)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        lay.addWidget(self.table)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        box.rejected.connect(self.reject)
        bottom.addWidget(box)
        lay.addLayout(bottom)

        if snapshot:
            self.apply_snapshot(snapshot)

    def apply_snapshot(self, snapshot: Dict[str, Any]) -> None:
        topo = dict((snapshot or {}).get("topology") or {})
        self.canvas.set_topology(topo)
        me = topo.get("self") or {}
        peers = list(topo.get("peers") or [])
        lan = list(topo.get("lan") or [])
        direct_n = sum(1 for p in peers if p.get("route") == "direct")
        relay_n = sum(1 for p in peers if p.get("route") == "relay")
        lan_n = sum(1 for p in peers if p.get("route") == "lan") + len(
            [x for x in lan if x.get("nid") and x.get("nid") not in {p.get("nid") for p in peers}]
        )
        self.summary_label.setText(
            T(
                "network_map_summary",
                me=str(me.get("name") or me.get("nid") or "—"),
                direct=direct_n,
                relay=relay_n,
                lan=lan_n,
            )
        )
        self.table.setRowCount(0)
        for idx, p in enumerate(peers):
            self.table.insertRow(idx)
            route = str(p.get("route") or "direct")
            rlabel = T(f"network_map_route_{route}") if route in ("direct", "relay", "lan") else route
            self.table.setItem(idx, 0, QTableWidgetItem(str(p.get("name") or p.get("nid") or "")))
            self.table.setItem(idx, 1, QTableWidgetItem(rlabel))
            self.table.setItem(idx, 2, QTableWidgetItem("E2EE" if p.get("encrypted") else "—"))
            self.table.setItem(idx, 3, QTableWidgetItem(str(p.get("addr") or "—")))
