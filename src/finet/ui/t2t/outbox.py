"""Delivery queue window: every message still on its way, with its status."""
from __future__ import annotations

import time

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from finet.ui.i18n import T

STATUS_KEYS = {
    "queued": "t2t_status_queued",
    "sent": "t2t_status_sent",
    "delivered": "t2t_status_delivered",
    "read": "t2t_status_read",
    "failed": "t2t_status_failed",
}

STATUS_COLORS = {
    "queued": "#ffab00",
    "sent": "#9aa0a6",
    "delivered": "#5fd38d",
    "read": "#4aa8ff",
    "failed": "#d93025",
}

#: Rows that are worth another attempt.  "read" is finished; "delivered" only
#: waits for the peer to open the chat, and deleting the row would hide that.
RETRYABLE = frozenset({"queued", "sent", "failed"})


class OutboxDialog(QDialog):
    """A non-modal table of outgoing messages and how far each one got.

    It only paints what the network thread reports; sending again and dropping
    a row are requests back to the view, because sealing a message belongs to
    the t2t service, not to this window.
    """

    retry_requested = pyqtSignal(object)
    drop_requested = pyqtSignal(str)

    def __init__(self, view, parent=None):
        super().__init__(parent)
        self.view = view
        self._rows: list[dict] = []
        self.setModal(False)
        self.setMinimumSize(680, 380)

        lay = QVBoxLayout(self)
        self.hint = QLabel(T("t2t_outbox_hint"))
        self.hint.setWordWrap(True)
        lay.addWidget(self.hint)

        self.table = QTableWidget(0, 4)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setColumnWidth(0, 130)
        self.table.setColumnWidth(1, 170)
        self.table.setColumnWidth(2, 300)
        self.table.setColumnWidth(3, 110)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self.table.itemDoubleClicked.connect(lambda item: self._retry_row(item.row()))
        lay.addWidget(self.table, 1)

        btns = QHBoxLayout()
        self.btn_retry = QPushButton(T("t2t_outbox_retry"))
        self.btn_retry_all = QPushButton(T("t2t_outbox_retry_all"))
        self.btn_drop = QPushButton(T("t2t_outbox_drop"))
        self.btn_close = QPushButton(T("t2t_outbox_close"))
        for button in (self.btn_retry, self.btn_retry_all, self.btn_drop, self.btn_close):
            button.setAutoDefault(False)
            btns.addWidget(button)
        btns.addStretch(1)
        lay.addLayout(btns)
        self.btn_retry.clicked.connect(self._retry_selected)
        self.btn_retry_all.clicked.connect(self._retry_all)
        self.btn_drop.clicked.connect(self._drop_selected)
        self.btn_close.clicked.connect(self.close)
        self.table.itemSelectionChanged.connect(self._update_buttons)

        self.retranslate()

    def retranslate(self) -> None:
        self.setWindowTitle(T("t2t_outbox_title"))
        self.hint.setText(T("t2t_outbox_hint"))
        self.table.setHorizontalHeaderLabels(
            [
                T("t2t_outbox_col_time"),
                T("t2t_outbox_col_to"),
                T("t2t_outbox_col_text"),
                T("t2t_outbox_col_status"),
            ]
        )
        self.btn_retry.setText(T("t2t_outbox_retry"))
        self.btn_retry_all.setText(T("t2t_outbox_retry_all"))
        self.btn_drop.setText(T("t2t_outbox_drop"))
        self.btn_close.setText(T("t2t_outbox_close"))

    def set_rows(self, rows: list) -> None:
        self._rows = [dict(row) for row in (rows or [])]
        self.table.setRowCount(len(self._rows))
        for i, row in enumerate(self._rows):
            status = str(row.get("status") or "")
            created = float(row.get("created_ts") or 0)
            stamp = time.strftime("%H:%M %d.%m", time.localtime(created)) if created else ""
            who = self.view._contact_name(str(row.get("contact_id") or ""))
            who = who or str(row.get("target") or "")
            body = " ".join(str(row.get("body") or "").split())
            if len(body) > 120:
                body = body[:117] + "…"
            values = (stamp, who, body, T(STATUS_KEYS.get(status, "t2t_status_sent")))
            for col, text in enumerate(values):
                item = self.table.item(i, col)
                if item is None:
                    item = QTableWidgetItem()
                    item.setFlags(
                        Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled
                    )
                    self.table.setItem(i, col, item)
                item.setText(text)
            status_item = self.table.item(i, 3)
            status_item.setForeground(QColor(STATUS_COLORS.get(status, "#ffffff")))
        self._update_buttons()

    def _update_buttons(self) -> None:
        has_rows = bool(self._rows)
        has_retry = any(str(r.get("status") or "") in RETRYABLE for r in self._rows)
        self.btn_retry_all.setEnabled(has_retry)
        idx = self._selected_index()
        can_retry = idx is not None and str(self._rows[idx].get("status") or "") in RETRYABLE
        self.btn_retry.setEnabled(can_retry)
        self.btn_drop.setEnabled(has_rows and idx is not None)

    def _selected_index(self) -> int | None:
        items = self.table.selectedItems()
        if not items:
            return None
        index = items[0].row()
        return index if 0 <= index < len(self._rows) else None

    def _retry_row(self, index: int) -> None:
        if not (0 <= index < len(self._rows)):
            return
        row = self._rows[index]
        if str(row.get("status") or "") not in RETRYABLE:
            return
        self.retry_requested.emit(dict(row))

    def _retry_selected(self) -> None:
        index = self._selected_index()
        if index is not None:
            self._retry_row(index)

    def _retry_all(self) -> None:
        ordered = sorted(
            (r for r in self._rows if str(r.get("status") or "") in RETRYABLE),
            key=lambda r: float(r.get("created_ts") or 0),
        )
        for row in ordered:
            self.retry_requested.emit(dict(row))

    def _drop_selected(self) -> None:
        index = self._selected_index()
        if index is None:
            return
        msg_id = str(self._rows[index].get("id") or "")
        if msg_id:
            self.drop_requested.emit(msg_id)
