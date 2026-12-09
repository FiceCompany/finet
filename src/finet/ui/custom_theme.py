"""Custom UI theme builder dialog (available after sign-in)."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Callable, Optional

from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from finet.core.account import update_mutable_profile
from finet.ui.i18n import T
from finet.ui.themes import (
    apply_theme,
    build_custom_theme_qss,
    clean_custom_theme,
)

logger = logging.getLogger("finet.ui.custom_theme")


class CustomThemeDialog(QDialog):
    """Visual palette builder for creating and persisting a user theme."""

    def __init__(
        self,
        account,
        password: str,
        on_applied: Optional[Callable[[], None]] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.account = account
        self.password = password
        self.on_applied = on_applied
        self._spec = clean_custom_theme(getattr(account, "custom_theme", None))

        self.setWindowTitle(T("custom_theme_title"))
        self.resize(440, 380)

        root = QVBoxLayout(self)
        form = QFormLayout()
        self._color_buttons: dict[str, tuple[QPushButton, QLabel]] = {}
        for key, label_key in (
            ("bg", "custom_theme_bg"),
            ("surface", "custom_theme_surface"),
            ("text", "custom_theme_text"),
            ("accent", "custom_theme_accent"),
        ):
            btn = QPushButton(T("custom_theme_pick"))
            code = QLabel(self._spec[key])
            btn.clicked.connect(lambda _=False, k=key: self._pick_color(k))
            row = QHBoxLayout()
            row.addWidget(btn)
            row.addWidget(code, 1)
            form.addRow(QLabel(T(label_key)), row)
            self._color_buttons[key] = (btn, code)

        self.spin_radius = QSpinBox()
        self.spin_radius.setRange(0, 16)
        self.spin_radius.setValue(int(self._spec["radius"]))
        self.spin_radius.valueChanged.connect(self._on_spec_changed)
        form.addRow(QLabel(T("custom_theme_radius")), self.spin_radius)

        self.chk_dark = QCheckBox(T("custom_theme_dark"))
        self.chk_dark.setChecked(bool(self._spec["dark"]))
        self.chk_dark.toggled.connect(self._on_spec_changed)
        form.addRow("", self.chk_dark)
        root.addLayout(form)

        self.preview_box = QFrame()
        prev_lay = QVBoxLayout(self.preview_box)
        self.preview_title = QLabel(T("custom_theme_preview"))
        self.preview_btn = QPushButton(T("custom_theme_apply"))
        self.preview_btn.setEnabled(False)
        prev_lay.addWidget(self.preview_title)
        prev_lay.addWidget(self.preview_btn)
        root.addWidget(self.preview_box)

        io_row = QHBoxLayout()
        self.btn_export = QPushButton(T("custom_theme_export"))
        self.btn_import = QPushButton(T("custom_theme_import"))
        self.btn_reset = QPushButton(T("custom_theme_reset"))
        self.btn_export.clicked.connect(self._export_json)
        self.btn_import.clicked.connect(self._import_json)
        self.btn_reset.clicked.connect(self._reset_theme)
        io_row.addWidget(self.btn_export)
        io_row.addWidget(self.btn_import)
        io_row.addWidget(self.btn_reset)
        root.addLayout(io_row)

        actions = QHBoxLayout()
        actions.addStretch(1)
        self.btn_cancel = QPushButton(T("cancel"))
        self.btn_apply = QPushButton(T("custom_theme_apply"))
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_apply.clicked.connect(self._apply_and_save)
        actions.addWidget(self.btn_cancel)
        actions.addWidget(self.btn_apply)
        root.addLayout(actions)

        self._refresh_swatches()

    def current_spec(self) -> dict:
        return clean_custom_theme(
            {
                **self._spec,
                "radius": self.spin_radius.value(),
                "dark": self.chk_dark.isChecked(),
            }
        )

    def _refresh_swatches(self) -> None:
        spec = self.current_spec()
        for key, (btn, code) in self._color_buttons.items():
            val = spec[key]
            code.setText(val)
            btn.setStyleSheet(f"background-color: {val}; border: 1px solid #888;")
        self.preview_box.setStyleSheet(build_custom_theme_qss(spec))

    def _on_spec_changed(self) -> None:
        self._spec = self.current_spec()
        self._refresh_swatches()

    def _pick_color(self, key: str) -> None:
        chosen = QColorDialog.getColor(QColor(self._spec[key]), self, T("custom_theme_title"))
        if chosen.isValid():
            self._spec[key] = chosen.name().lower()
            self._refresh_swatches()

    def _export_json(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, T("custom_theme_export"), "finet-theme.json", "JSON (*.json)"
        )
        if not path:
            return
        try:
            Path(path).write_text(
                json.dumps(self.current_spec(), indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError as exc:
            QMessageBox.warning(self, T("msg_err"), str(exc))

    def _import_json(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, T("custom_theme_import"), "", "JSON (*.json)"
        )
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except Exception as exc:
            QMessageBox.warning(self, T("msg_err"), str(exc))
            return
        spec = clean_custom_theme(data)
        self._spec = spec
        self.spin_radius.setValue(int(spec["radius"]))
        self.chk_dark.setChecked(bool(spec["dark"]))
        self._refresh_swatches()

    def _apply_and_save(self) -> None:
        spec = self.current_spec()
        try:
            update_mutable_profile(self.account, self.password, custom_theme=spec)
        except Exception as exc:
            QMessageBox.critical(self, T("msg_err"), str(exc))
            return
        app = QApplication.instance()
        if app is not None:
            apply_theme(
                app,
                self.account.theme,
                getattr(self.account, "interface_font", ""),
                custom_theme=spec,
            )
        if self.on_applied:
            self.on_applied()
        self.accept()

    def _reset_theme(self) -> None:
        try:
            update_mutable_profile(self.account, self.password, custom_theme=None)
        except Exception as exc:
            QMessageBox.critical(self, T("msg_err"), str(exc))
            return
        app = QApplication.instance()
        if app is not None:
            apply_theme(
                app,
                self.account.theme,
                getattr(self.account, "interface_font", ""),
                custom_theme=None,
            )
        if self.on_applied:
            self.on_applied()
        self.accept()
