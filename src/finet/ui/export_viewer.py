"""Opening a saved Fi.Net chat export, including the sealed ``.fijson`` form.

The room admin panels write two files: a readable ``.json`` and a passphrase
protected ``.fijson``.  This module gives both of them the same viewer, so an
export can be read months later without re-joining the room or even having an
account.  The passphrase is only ever held in memory for the one decryption.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from finet.core import chat_export
from finet.ui.i18n import T

#: Both formats are offered everywhere the viewer asks for a file.
def _export_filter() -> str:
    return (
        f"{T('export_chats_fijson')} (*.fijson);;"
        f"{T('export_chats_json')} (*.json)"
    )


class FijsonViewerDialog(QDialog):
    """Read one export; ask for its passphrase when the file is sealed."""

    def __init__(self, parent=None, path: str = "", password: str = ""):
        super().__init__(parent)
        self.setWindowTitle(T("fijson_open_title"))
        self.resize(760, 560)
        self._path = ""
        self._payload: Dict[str, Any] = {}
        #: A passphrase supplied by the caller (tests, drag-and-drop): still
        #: verified by opening, and never written anywhere.
        self._password = password

        layout = QVBoxLayout(self)
        self.meta = QLabel("")
        self.meta.setWordWrap(True)
        self.meta.setStyleSheet("color:#8b8f98;")
        layout.addWidget(self.meta)

        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        layout.addWidget(self.view, 1)

        row = QHBoxLayout()
        self.btn_choose = QPushButton(T("fijson_open"))
        self.btn_choose.clicked.connect(self._choose)
        self.btn_save = QPushButton(T("fijson_save_json"))
        self.btn_save.clicked.connect(self._save_json)
        self.btn_save.setEnabled(False)
        self.btn_close = QPushButton(T("close"))
        self.btn_close.clicked.connect(self.reject)
        row.addWidget(self.btn_choose)
        row.addWidget(self.btn_save)
        row.addStretch(1)
        row.addWidget(self.btn_close)
        layout.addLayout(row)

        if path:
            self._open(path)

    # ── loading ─────────────────────────────────────────────────────────────
    def _choose(self) -> None:
        path, _selected = QFileDialog.getOpenFileName(
            self,
            T("fijson_open_title"),
            str(Path.home()),
            _export_filter(),
        )
        if path:
            self._open(path)

    def _ask_password(self) -> Optional[str]:
        password, ok = QInputDialog.getText(
            self,
            T("export_chats_password_title"),
            T("fijson_password"),
            QLineEdit.EchoMode.Password,
        )
        if not ok:
            return None
        return password

    def _open(self, path: str) -> None:
        target = Path(path)
        if not target.is_file():
            QMessageBox.warning(
                self,
                T("fijson_open_title"),
                T("fijson_open_failed", error=str(target)),
            )
            return
        sealed = target.suffix.lower() == ".fijson"
        password = self._password
        if sealed and not password:
            password = self._ask_password()
            if password is None:
                return
        while True:
            try:
                payload = chat_export.read_export(target, password if sealed else "")
            except ValueError as exc:
                if str(exc) == "bad-password" and sealed:
                    QMessageBox.warning(
                        self,
                        T("fijson_open_title"),
                        T("fijson_password_wrong"),
                    )
                    password = self._ask_password()
                    if password is None:
                        return
                    continue
                QMessageBox.warning(
                    self,
                    T("fijson_open_title"),
                    T("fijson_bad_format"),
                )
                return
            except OSError as exc:
                QMessageBox.warning(
                    self,
                    T("fijson_open_title"),
                    T("fijson_open_failed", error=str(exc)),
                )
                return
            self._password = password if sealed else ""
            break
        self._path = str(target)
        self._payload = payload
        self._show_payload()

    def _show_payload(self) -> None:
        payload = self._payload
        room = payload.get("room") if isinstance(payload.get("room"), dict) else {}
        rows = payload.get("messages") if isinstance(payload.get("messages"), list) else []
        kind = "field" if str(room.get("kind") or "") == "field" else "server"
        try:
            count = int(payload.get("message_count") or len(rows))
        except (TypeError, ValueError):
            count = len(rows)
        room_name = str(room.get("name") or "?")
        self.setWindowTitle(T("fijson_preview_title", room=room_name))
        self.meta.setText(
            T(
                "fijson_preview_meta",
                room=room_name,
                kind=T(f"fijson_kind_{kind}"),
                time=str(payload.get("exported_time") or ""),
                count=count,
            )
        )
        lines = [
            chat_export.format_message(item, T)
            for item in rows
            if isinstance(item, dict)
        ]
        self.view.setPlainText("\n".join(lines) or T("fijson_no_messages"))
        self.btn_save.setEnabled(True)

    # ── saving ──────────────────────────────────────────────────────────────
    def _save_json(self) -> None:
        if not self._payload:
            return
        suggested = str(Path(self._path).with_suffix(".json") if self._path else "export.json")
        path, _selected = QFileDialog.getSaveFileName(
            self,
            T("fijson_save_json"),
            suggested,
            f"{T('export_chats_json')} (*.json)",
        )
        if not path:
            return
        if Path(path).suffix.lower() != ".json":
            path += ".json"
        try:
            chat_export.write_json(path, self._payload)
        except OSError as exc:
            QMessageBox.warning(
                self,
                T("fijson_save_json"),
                T("fijson_open_failed", error=str(exc)),
            )
            return
        QMessageBox.information(
            self,
            T("fijson_save_json"),
            T("fijson_saved", path=path),
        )


def open_fijson_viewer(parent=None, path: str = "") -> Optional[FijsonViewerDialog]:
    """Ask for an export (when ``path`` is empty) and show it modally."""
    if not path:
        chosen, _selected = QFileDialog.getOpenFileName(
            parent,
            T("fijson_open_title"),
            str(Path.home()),
            _export_filter(),
        )
        if not chosen:
            return None
        path = chosen
    dialog = FijsonViewerDialog(parent, path=path)
    dialog.exec()
    return dialog
