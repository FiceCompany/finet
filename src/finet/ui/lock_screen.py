"""Window lock dialog triggered by Ctrl+L or the lock action."""
from __future__ import annotations

import hmac

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from finet.core.account import verify_pin
from finet.core.crypto import verify_password, verify_password_v3
from finet.ui.i18n import T
from finet.ui.icons import theme_icon


def verify_account_password(account, expected_password: str, candidate: str) -> bool:
    """Verify ``candidate`` against the running session password or stored hash."""
    if expected_password and hmac.compare_digest(str(candidate or ""), str(expected_password)):
        return True
    if account is None:
        return False
    pw_hash = str(getattr(account, "password_hash", "") or "")
    pw_salt = str(getattr(account, "password_salt", "") or "")
    if not pw_hash or not pw_salt:
        return False
    if int(getattr(account, "kdf_version", 0) or 0) >= 3:
        return verify_password_v3(
            candidate, pw_hash, pw_salt, getattr(account, "kdf_params", "")
        )
    return verify_password(candidate, pw_hash, pw_salt)


class LockDialog(QDialog):
    """Blocks UI interaction until the account password is entered; network stays alive."""

    def __init__(self, account, password: str, theme: str = "", parent=None) -> None:
        super().__init__(parent)
        self._account = account
        self._password = password
        self._unlocked = False
        self.panic_triggered = False
        self.setWindowTitle(T("lock_title"))
        self.setModal(True)
        self.setWindowFlag(Qt.WindowType.WindowCloseButtonHint, False)
        self.resize(380, 210)

        lay = QVBoxLayout(self)
        lay.setSpacing(10)

        hdr = QHBoxLayout()
        icon_lbl = QLabel()
        icon_lbl.setPixmap(theme_icon("lock", theme, size=28).pixmap(28, 28))
        hdr.addWidget(icon_lbl)
        title = QLabel(f"<b>{T('lock_heading')}</b><br><small>{getattr(account, 'name', '')}</small>")
        hdr.addWidget(title, 1)
        lay.addLayout(hdr)

        self.pw_edit = QLineEdit()
        self.pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pw_edit.setPlaceholderText(T("lock_pw_placeholder"))
        self.pw_edit.returnPressed.connect(self._try_unlock)
        lay.addWidget(self.pw_edit)

        self.lbl_err = QLabel("")
        self.lbl_err.setStyleSheet("color:#ef4444;")
        self.lbl_err.setVisible(False)
        lay.addWidget(self.lbl_err)

        btns = QHBoxLayout()
        btns.addStretch(1)
        self.btn_unlock = QPushButton(T("lock_unlock_btn"))
        self.btn_unlock.setIcon(theme_icon("lock", theme, size=15))
        self.btn_unlock.clicked.connect(self._try_unlock)
        btns.addWidget(self.btn_unlock)
        lay.addLayout(btns)
        self.pw_edit.setFocus()

    def _try_unlock(self) -> None:
        candidate = self.pw_edit.text()
        if verify_account_password(self._account, self._password, candidate):
            self._unlocked = True
            self.panic_triggered = False
            self.accept()
            return
        panic_hash = str(getattr(self._account, "panic_pin_hash", "") or "")
        panic_salt = str(getattr(self._account, "panic_pin_salt", "") or "")
        if panic_hash and panic_salt and verify_pin(candidate, panic_hash, panic_salt):
            self.panic_triggered = True
            self._unlocked = True
            self.accept()
            return
        self.lbl_err.setText(T("lock_wrong_pw"))
        self.lbl_err.setVisible(True)
        self.pw_edit.clear()
        self.pw_edit.setFocus()

    def reject(self) -> None:
        if self._unlocked:
            super().reject()
