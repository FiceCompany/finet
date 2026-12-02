"""Account devices and approval of sign-in requests."""
from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QApplication, QDialog, QDialogButtonBox, QGroupBox, QHBoxLayout,
    QLabel, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
    QPushButton, QSizePolicy, QVBoxLayout,
)

from finet.core import account_license, devices_mesh
from finet.core.account import update_mutable_profile
from finet.ui.i18n import T


def _platform_text(token: str) -> str:
    key = f"acct_devices_platform_{token}"
    text = T(key)
    return text if text != key else (token or T("acct_devices_platform_unknown"))


class DevicePairingDialog(QDialog):
    def __init__(self, account, password: str, parent=None):
        super().__init__(parent)
        self.account = account
        self.password = password
        self.setWindowTitle(T("acct_devices_pair_title"))
        self.resize(560, 540)
        layout = QVBoxLayout(self)
        hint = QLabel(T("acct_license_note"))
        hint.setWordWrap(True)
        hint.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        layout.addWidget(hint)
        self.request_input = QPlainTextEdit()
        self.request_input.setPlaceholderText(T("acct_login_request_placeholder"))
        self.request_input.textChanged.connect(self._clear_answer)
        layout.addWidget(self.request_input)
        self.btn_paste = QPushButton(T("license_paste"))
        self.btn_paste.clicked.connect(self._paste_request)
        layout.addWidget(self.btn_paste)
        self.btn_answer = QPushButton(T("acct_login_answer"))
        self.btn_answer.clicked.connect(self._make_answer)
        layout.addWidget(self.btn_answer)
        self.answer_result = QPlainTextEdit()
        self.answer_result.setReadOnly(True)
        self.answer_result.setPlaceholderText(T("acct_login_answer_placeholder"))
        layout.addWidget(self.answer_result)
        self.btn_copy = QPushButton(T("acct_login_copy"))
        self.btn_copy.setEnabled(False)
        self.btn_copy.clicked.connect(self._copy_answer)
        layout.addWidget(self.btn_copy)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _paste_request(self) -> None:
        self.request_input.setPlainText(QApplication.clipboard().text().strip())

    def _clear_answer(self) -> None:
        self.answer_result.clear()
        self.btn_copy.setEnabled(False)

    def _make_answer(self) -> None:
        self._clear_answer()
        try:
            code = account_license.answer_login_request(
                self.request_input.toPlainText(), self.account, self.password
            )
        except account_license.LicenseError:
            QMessageBox.warning(self, T("msg_err"), T("license_invalid"))
            return
        except Exception as exc:
            QMessageBox.critical(self, T("msg_err"), str(exc))
            return
        self.answer_result.setPlainText(code)
        self.btn_copy.setEnabled(True)

    def _copy_answer(self) -> None:
        code = self.answer_result.toPlainText()
        if code:
            QApplication.clipboard().setText(code)
            QMessageBox.information(self, T("acct_login_copy"), T("acct_login_copied"))


class AccountDevicesBox(QGroupBox):
    def __init__(self, account, password: str, parent=None):
        super().__init__(T("acct_devices_group"), parent)
        self.account = account
        self.password = password
        layout = QVBoxLayout(self)
        self.current_label = QLabel()
        self.current_label.setWordWrap(True)
        layout.addWidget(self.current_label)
        self.list = QListWidget()
        self.list.setMinimumHeight(96)
        layout.addWidget(self.list)
        row = QHBoxLayout()
        self.btn_pair = QPushButton(T("acct_devices_pair"))
        self.btn_pair.clicked.connect(self._open_pairing)
        self.btn_revoke = QPushButton(T("acct_devices_revoke"))
        self.btn_revoke.clicked.connect(self._revoke)
        row.addWidget(self.btn_pair)
        row.addWidget(self.btn_revoke)
        row.addStretch(1)
        layout.addLayout(row)
        self.license_note = QLabel(T("acct_license_note"))
        self.license_note.setWordWrap(True)
        layout.addWidget(self.license_note)
        self._refresh()

    def retranslate(self) -> None:
        self.setTitle(T("acct_devices_group"))
        self.btn_pair.setText(T("acct_devices_pair"))
        self.btn_revoke.setText(T("acct_devices_revoke"))
        self.license_note.setText(T("acct_license_note"))
        self._refresh()

    def _refresh(self) -> None:
        name = str(getattr(self.account, "device_name", "") or "") or "—"
        platform = _platform_text(str(getattr(self.account, "device_platform", "") or ""))
        self.current_label.setText(T("acct_devices_current", name=name, platform=platform))
        self.list.clear()
        current_id = str(getattr(self.account, "device_id", "") or "")
        row = QListWidgetItem(T("acct_devices_row", name=name, platform=platform,
                               status=T("acct_devices_this")))
        row.setData(Qt.ItemDataRole.UserRole, current_id)
        row.setFlags(row.flags() & ~Qt.ItemFlag.ItemIsSelectable)
        self.list.addItem(row)
        for device in devices_mesh.devices(self.account):
            if not isinstance(device, dict):
                continue
            device_id = str(device.get("device_id") or "")
            if not device_id or device_id == current_id:
                continue
            status = T("acct_devices_revoked_status") if device.get("revoked") else T("acct_devices_active")
            item = QListWidgetItem(T(
                "acct_devices_row", name=str(device.get("name") or "—"),
                platform=_platform_text(str(device.get("platform") or "")), status=status,
            ))
            item.setData(Qt.ItemDataRole.UserRole, device_id)
            self.list.addItem(item)

    def _open_pairing(self) -> None:
        DevicePairingDialog(self.account, self.password, self).exec()
        self._refresh()

    def _revoke(self) -> None:
        item = self.list.currentItem()
        if item is None:
            return
        device_id = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not device_id or devices_mesh.device_is_current(self.account, device_id):
            QMessageBox.warning(self, T("msg_err"), T("acct_devices_revoke_self"))
            return
        answer = QMessageBox.question(
            self, T("acct_devices_revoke"), T("acct_devices_revoke_confirm")
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            if devices_mesh.revoke_device(self.account, device_id):
                update_mutable_profile(self.account, self.password, devices=self.account.devices)
        except Exception as exc:
            QMessageBox.critical(self, T("msg_err"), str(exc))
        self._refresh()
