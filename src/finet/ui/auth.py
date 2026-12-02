"""Authentication UI — Sakura-style register / login via .fdbt."""
from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor, QIcon
from PyQt6.QtWidgets import (
    QColorDialog,
    QComboBox,
    QFileDialog,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from finet.core import account_license
from finet.core.account import GENDERS, login_account, register_account
from finet.core.account_license import LicenseError
from finet.core.config import AVAILABLE_FONTS, ICONS_DIR, USERS_DIR
from finet.ui.i18n import T, gender_text, set_lang
from finet.ui.themes import (
    ACCENT_NICK_DEFAULT,
    DEFAULT_THEME,
    THEME_NAMES,
    apply_theme,
    normalize_theme,
)


class AuthUI(QWidget):
    authenticated = pyqtSignal(object, str)  # Account, password

    def __init__(self):
        super().__init__()
        self.setObjectName("FiShell")
        self.setWindowTitle(T("auth_window_title"))
        self.setFixedSize(380, 720)
        icon = ICONS_DIR / "logo-icon.ico"
        if icon.exists():
            self.setWindowIcon(QIcon(str(icon)))
        self.selected_file: Path | None = None
        self.chosen_color = ACCENT_NICK_DEFAULT
        self._password_for_session = ""

        layout = QVBoxLayout(self)
        title = QLabel("Fi.Net")
        title.setStyleSheet("font-size: 22px; font-weight: bold;")
        subtitle = QLabel(T("auth_subtitle"))
        subtitle.setStyleSheet("color: #888; font-size: 11px;")
        layout.addWidget(title)
        layout.addWidget(subtitle)

        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)

        # Login
        login_tab = QWidget()
        l_layout = QVBoxLayout(login_tab)
        self.btn_select = QPushButton(T("login_btn"))
        self.btn_select.clicked.connect(self.select_fdbt)
        self.log_pw = QLineEdit()
        self.log_pw.setEchoMode(QLineEdit.EchoMode.Password)
        self.log_pw.setPlaceholderText(T("pw"))
        self.btn_log = QPushButton(T("log"))
        self.btn_log.clicked.connect(self.do_login)
        self.log_pw_label = QLabel(T("pw"))
        l_layout.addWidget(self.btn_select)
        l_layout.addWidget(self.log_pw_label)
        l_layout.addWidget(self.log_pw)
        l_layout.addWidget(self.btn_log)

        # Account license: the copy/paste channel that moves an account to a
        # new device (or refreshes this one) without a server.
        self.license_title = QLabel(T("license_title"))
        self.license_title.setStyleSheet("font-weight: bold; margin-top: 6px;")
        self.license_note = QLabel(T("license_note"))
        self.license_note.setWordWrap(True)
        self.license_note.setStyleSheet("color: #888; font-size: 10px;")
        self.license_edit = QPlainTextEdit()
        self.license_edit.setFixedHeight(54)
        self.license_edit.setPlaceholderText(T("license_placeholder"))
        license_buttons = QWidget()
        license_row = QVBoxLayout(license_buttons)
        license_row.setContentsMargins(0, 0, 0, 0)
        self.btn_license_paste = QPushButton(T("license_paste"))
        self.btn_license_paste.clicked.connect(self.paste_license)
        self.btn_license_copy = QPushButton(T("license_copy"))
        self.btn_license_copy.clicked.connect(self.copy_license)
        self.btn_license_login = QPushButton(T("license_login"))
        self.btn_license_login.clicked.connect(self.do_license_login)
        license_row.addWidget(self.btn_license_paste)
        license_row.addWidget(self.btn_license_login)
        l_layout.addWidget(self.license_title)
        l_layout.addWidget(self.btn_license_copy)
        l_layout.addWidget(self.license_note)
        l_layout.addWidget(self.license_edit)
        l_layout.addWidget(license_buttons)
        l_layout.addStretch()

        # Register
        reg_tab = QWidget()
        r_layout = QVBoxLayout(reg_tab)
        self.lang_cb = QComboBox()
        self.lang_cb.addItems(["RU", "EN"])
        self.lang_cb.currentTextChanged.connect(self._on_lang)
        self.theme_cb = QComboBox()
        self.theme_cb.addItems(list(THEME_NAMES))
        self.theme_cb.setCurrentText(DEFAULT_THEME)
        self.reg_user = QLineEdit()
        self.reg_user.setPlaceholderText(T("user"))
        self.reg_pw = QLineEdit()
        self.reg_pw.setEchoMode(QLineEdit.EchoMode.Password)
        self.reg_n_font = QComboBox()
        self.reg_n_font.addItems(AVAILABLE_FONTS)
        self.reg_n_font.setCurrentText("Verdana")
        # Pronouns are part of the identity: they are chosen once here and the
        # account file refuses to change the field afterwards.
        self.reg_gender = QComboBox()
        for value in GENDERS:
            self.reg_gender.addItem(gender_text(value), value)
        self.btn_color = QPushButton(T("color"))
        self.btn_color.clicked.connect(self.pick_color)
        self.btn_color.setStyleSheet(
            f"color: white; background-color: {self.chosen_color}; font-weight: bold;"
        )
        # The HEX code is part of the account identity: show it at registration
        # so the exact nickname colour can be copied and reused elsewhere.
        self.color_hex = QLabel(f"HEX: {self.chosen_color.upper()}")
        self.color_hex.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.btn_reg = QPushButton(T("reg"))
        self.btn_reg.clicked.connect(self.do_register)

        self._registration_labels = []
        for key, w in [
            ("lang", self.lang_cb),
            ("theme", self.theme_cb),
            ("user", self.reg_user),
            ("pw", self.reg_pw),
            ("n_font", self.reg_n_font),
            ("gender", self.reg_gender),
        ]:
            label = QLabel(T(key))
            self._registration_labels.append((key, label))
            r_layout.addWidget(label)
            r_layout.addWidget(w)
        r_layout.addWidget(self.btn_color)
        r_layout.addWidget(self.color_hex)
        self.registration_note = QLabel()
        self.registration_note.setWordWrap(True)
        self.registration_note.setStyleSheet("color:#888; font-size:10px;")
        r_layout.addWidget(self.registration_note)
        r_layout.addWidget(self.btn_reg)

        self.subtitle = subtitle
        self.tabs.addTab(login_tab, T("log"))
        self.tabs.addTab(reg_tab, T("reg"))
        layout.addWidget(self.tabs)
        self._on_lang(self.lang_cb.currentText())

    def _on_lang(self, lang: str) -> None:
        set_lang(lang)
        self.tabs.setTabText(0, T("log"))
        self.tabs.setTabText(1, T("reg"))
        self.btn_reg.setText(T("reg"))
        self.btn_log.setText(T("log"))
        self.btn_color.setText(T("color"))
        self.btn_select.setText(T("login_btn"))
        self.log_pw_label.setText(T("pw"))
        self.log_pw.setPlaceholderText(T("pw"))
        self.license_title.setText(T("license_title"))
        self.license_note.setText(T("license_note"))
        self.license_edit.setPlaceholderText(T("license_placeholder"))
        self.btn_license_paste.setText(T("license_paste"))
        self.btn_license_copy.setText(T("license_copy"))
        self.btn_license_login.setText(T("license_login"))
        self.reg_user.setPlaceholderText(T("user"))
        for i, value in enumerate(GENDERS):
            self.reg_gender.setItemText(i, gender_text(value))
        for key, label in self._registration_labels:
            label.setText(T(key))
        self.registration_note.setText(T("reg_note"))
        self.subtitle.setText(T("auth_subtitle"))
        self.setWindowTitle(T("auth_window_title"))

    def pick_color(self) -> None:
        c = QColorDialog.getColor(QColor(self.chosen_color), self)
        if c.isValid():
            self.chosen_color = c.name()
            self.btn_color.setStyleSheet(
                f"background-color: {self.chosen_color}; color: white; font-weight: bold;"
            )
            self.color_hex.setText(f"HEX: {self.chosen_color.upper()}")

    def select_fdbt(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, T("login_btn"), str(USERS_DIR), "FiNet DB (*.fdbt)"
        )
        if path:
            self.selected_file = Path(path)
            self.btn_select.setText(self.selected_file.name)

    def _show_license_error(self, exc: LicenseError) -> None:
        key = {
            "license-invalid": "license_invalid",
            "license-wrong-password": "license_wrong_pw",
            "license-name-taken": "license_name_taken",
            "login-request-required": "login_request_required",
            "login-request-mismatch": "login_request_mismatch",
        }.get(getattr(exc, "code", ""), "license_invalid")
        QMessageBox.warning(self, T("msg_err"), T(key))

    def paste_license(self) -> None:
        from PyQt6.QtWidgets import QApplication

        text = QApplication.clipboard().text().strip()
        if text:
            self.license_edit.setPlainText(text)

    def copy_license(self) -> None:
        from PyQt6.QtWidgets import QApplication

        try:
            request = account_license.pending_login_request(create=True)
            code = account_license.login_request_code(request)
        except LicenseError as exc:
            self._show_license_error(exc)
            return
        except Exception as exc:
            QMessageBox.critical(self, T("msg_err"), str(exc))
            return
        QApplication.clipboard().setText(code)
        QMessageBox.information(self, T("license_copy"), T("license_copied"))

    def do_license_login(self) -> None:
        from PyQt6.QtWidgets import QApplication

        code = self.license_edit.toPlainText().strip()
        try:
            request = account_license.pending_login_request()
            answer = account_license.parse_login_answer(code)
            if answer["id"] != request["id"]:
                raise LicenseError("login-request-mismatch")
            password, accepted = QInputDialog.getText(
                self, T("license_password_title"), T("license_password_prompt"),
                QLineEdit.EchoMode.Password,
            )
            if not accepted:
                return
            account, _path, _updated = account_license.install_login_answer(
                code, password, request["id"]
            )
            account_license.finish_login_request()
        except LicenseError as exc:
            self._show_license_error(exc)
            return
        except Exception as exc:
            QMessageBox.critical(self, T("msg_err"), str(exc))
            return
        set_lang(account.lang)
        apply_theme(QApplication.instance(), normalize_theme(account.theme))
        self._password_for_session = password
        self.license_edit.clear()
        self.authenticated.emit(account, password)

    def do_login(self) -> None:
        if not self.selected_file or not self.log_pw.text():
            return
        try:
            account = login_account(self.selected_file, self.log_pw.text())
            set_lang(account.lang)
            from PyQt6.QtWidgets import QApplication

            apply_theme(QApplication.instance(), normalize_theme(account.theme))
            self._password_for_session = self.log_pw.text()
            self.authenticated.emit(account, self._password_for_session)
        except PermissionError:
            QMessageBox.warning(self, T("msg_err"), T("wrong_pw"))
        except Exception as e:
            QMessageBox.critical(self, T("msg_err"), str(e))

    def do_register(self) -> None:
        user = self.reg_user.text().strip()
        pw = self.reg_pw.text()
        if not user or not pw:
            QMessageBox.warning(self, T("msg_err"), T("auth_need_credentials"))
            return
        try:
            set_lang(self.lang_cb.currentText())
            account = register_account(
                name=user,
                password=pw,
                color=self.chosen_color,
                n_font=self.reg_n_font.currentText(),
                theme=self.theme_cb.currentText(),
                lang=self.lang_cb.currentText(),
                gender=str(self.reg_gender.currentData() or "none"),
            )
            from PyQt6.QtWidgets import QApplication

            apply_theme(QApplication.instance(), normalize_theme(account.theme))
            self._password_for_session = pw
            self.authenticated.emit(account, pw)
        except FileExistsError:
            QMessageBox.warning(self, T("msg_err"), T("user_exists"))
        except Exception as e:
            QMessageBox.critical(self, T("msg_err"), str(e))
