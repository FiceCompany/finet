"""Media History dialog: separate Sent and Received tables with <1 GB download."""
from __future__ import annotations

import shutil
import time
from pathlib import Path
from typing import Dict, List

from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from finet.ui.file_viewer import FilePreviewDialog, can_preview_file
from finet.ui.i18n import T

MAX_DOWNLOAD_BYTES = 1024 * 1024 * 1024  # 1 GB


def _fmt_size(size: int) -> str:
    n = float(max(0, int(size or 0)))
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024.0 or unit == "GB":
            return f"{int(n)} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return "0 B"


class MediaHistoryDialog(QDialog):
    """Displays separate Sent and Received file history tables across T2T and rooms."""

    def __init__(self, network, parent=None) -> None:
        super().__init__(parent)
        self.network = network
        self._sent: List[Dict] = []
        self._recv: List[Dict] = []
        self.setWindowTitle(T("media_history_title"))
        self.resize(780, 480)

        root = QVBoxLayout(self)
        top = QHBoxLayout()
        self.lbl_info = QLabel(T("media_history_hint"))
        self.btn_refresh = QPushButton(T("conn_refresh"))
        self.btn_refresh.clicked.connect(self.request_refresh)
        self.btn_clear = QPushButton(T("media_history_clear"))
        self.btn_clear.clicked.connect(self._clear_all)
        top.addWidget(self.lbl_info, 1)
        top.addWidget(self.btn_refresh)
        top.addWidget(self.btn_clear)
        root.addLayout(top)

        self.tabs = QTabWidget()
        self.sent_table = self._make_table("media_history_col_peer_to")
        self.recv_table = self._make_table("media_history_col_peer_from")
        self.tabs.addTab(self.sent_table, T("media_history_sent_tab"))
        self.tabs.addTab(self.recv_table, T("media_history_recv_tab"))
        root.addWidget(self.tabs, 1)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        self.btn_close = QPushButton(T("close"))
        self.btn_close.clicked.connect(self.accept)
        bottom.addWidget(self.btn_close)
        root.addLayout(bottom)

        if hasattr(network, "media_history_changed"):
            try:
                network.media_history_changed.connect(self.set_rows)
            except Exception:
                pass
        self.request_refresh()

    def _make_table(self, peer_col_key: str) -> QTableWidget:
        tbl = QTableWidget(0, 7)
        tbl.setHorizontalHeaderLabels(
            [
                T("media_history_col_file"),
                T("media_history_col_size"),
                T(peer_col_key),
                T("media_history_col_where"),
                T("media_history_col_date"),
                T("media_history_col_action"),
                T("file_viewer_preview_btn"),
            ]
        )
        hdr = tbl.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        return tbl

    def request_refresh(self) -> None:
        if getattr(self.network, "_loop", None):
            self.network.submit({"op": "media_history_list"})

    def _clear_all(self) -> None:
        if getattr(self.network, "_loop", None):
            self.network.submit({"op": "media_history_clear"})
        self.set_rows([], [])

    def set_rows(self, sent: list, recv: list) -> None:
        self._sent = list(sent or [])
        self._recv = list(recv or [])
        self._fill_table(self.sent_table, self._sent)
        self._fill_table(self.recv_table, self._recv)

    def _fill_table(self, tbl: QTableWidget, rows: List[Dict]) -> None:
        tbl.setRowCount(0)
        for idx, row in enumerate(rows):
            tbl.insertRow(idx)
            name = str(row.get("name") or "")
            size = int(row.get("size") or 0)
            peer = str(row.get("peer") or "—")
            where = str(row.get("location") or "—")
            ts = float(row.get("ts") or 0.0)
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "—"
            tbl.setItem(idx, 0, QTableWidgetItem(name))
            tbl.setItem(idx, 1, QTableWidgetItem(_fmt_size(size)))
            tbl.setItem(idx, 2, QTableWidgetItem(peer))
            tbl.setItem(idx, 3, QTableWidgetItem(where))
            tbl.setItem(idx, 4, QTableWidgetItem(stamp))

            local_path = str(row.get("local_path") or "")
            p = Path(local_path) if local_path else None
            exists = bool(p is not None and p.is_file())
            can_dl = size < MAX_DOWNLOAD_BYTES and exists
            btn = QPushButton(T("media_history_download"))
            btn.setEnabled(can_dl)
            if size >= MAX_DOWNLOAD_BYTES:
                btn.setToolTip(T("media_history_over_1gb"))
            elif not exists:
                btn.setToolTip(T("file_missing"))
            btn.clicked.connect(
                lambda _=False, src=local_path, fn=name: self._download_file(src, fn)
            )
            tbl.setCellWidget(idx, 5, btn)
            if exists and p is not None and can_preview_file(p):
                btn_prev = QPushButton(T("file_viewer_preview_btn"))
                btn_prev.clicked.connect(lambda _=False, fp=p: FilePreviewDialog(fp, parent=self).exec())
                tbl.setCellWidget(idx, 6, btn_prev)
            else:
                tbl.setItem(idx, 6, QTableWidgetItem("—"))

    def _download_file(self, src_path: str, filename: str) -> None:
        src = Path(src_path)
        if not src.is_file():
            QMessageBox.warning(self, T("msg_err"), T("file_missing"))
            return
        if src.stat().st_size >= MAX_DOWNLOAD_BYTES:
            QMessageBox.warning(self, T("msg_err"), T("media_history_over_1gb"))
            return
        dest, _ = QFileDialog.getSaveFileName(self, T("media_history_download"), filename)
        if not dest:
            return
        try:
            shutil.copy2(src, dest)
        except OSError as exc:
            QMessageBox.critical(self, T("msg_err"), str(exc))

    def retranslate(self) -> None:
        self.setWindowTitle(T("media_history_title"))
        self.lbl_info.setText(T("media_history_hint"))
        self.btn_refresh.setText(T("conn_refresh"))
        self.btn_clear.setText(T("media_history_clear"))
        self.btn_close.setText(T("close"))
        self.tabs.setTabText(0, T("media_history_sent_tab"))
        self.tabs.setTabText(1, T("media_history_recv_tab"))
