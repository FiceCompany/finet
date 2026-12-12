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
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from finet.core.account import update_mutable_profile
from finet.ui.i18n import T
from finet.ui.themes import (
    DEFAULT_THEME,
    apply_theme,
    build_custom_theme_qss,
    clean_custom_theme,
    clean_custom_theme_library,
    clean_custom_theme_name,
    find_custom_theme,
    is_builtin_theme_name,
    remove_custom_theme,
    upsert_custom_theme,
)

logger = logging.getLogger("finet.ui.custom_theme")


class CustomThemeDialog(QDialog):
    """Visual palette builder for creating and persisting named user themes."""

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
        self._library = clean_custom_theme_library(
            getattr(account, "custom_themes", [])
        )
        active = find_custom_theme(self._library, getattr(account, "theme", ""))
        if active is not None:
            self._spec = clean_custom_theme(active)
            initial_name = active["name"]
            self._editing_name = active["name"]
        else:
            self._spec = clean_custom_theme(getattr(account, "custom_theme", None))
            theme_name = str(getattr(account, "theme", "") or "")
            initial_name = (
                clean_custom_theme_name(theme_name)
                if theme_name and not is_builtin_theme_name(theme_name)
                else ""
            )
            self._editing_name = initial_name
            if not initial_name:
                initial_name = T("custom_theme_default_name")

        self.setWindowTitle(T("custom_theme_title"))
        self.resize(520, 470)

        root = QVBoxLayout(self)
        form = QFormLayout()

        self.name_edit = QLineEdit(initial_name)
        self.name_edit.setMaxLength(40)
        self.name_edit.setPlaceholderText(T("custom_theme_name_placeholder"))
        form.addRow(QLabel(T("custom_theme_name")), self.name_edit)

        self.saved_combo = QComboBox()
        self.saved_combo.setPlaceholderText(T("custom_theme_library_empty"))
        self.btn_new = QPushButton(T("custom_theme_new"))
        self.btn_load = QPushButton(T("custom_theme_load"))
        self.btn_delete = QPushButton(T("custom_theme_delete"))
        self.btn_new.clicked.connect(self._new_theme)
        self.btn_load.clicked.connect(self._load_selected)
        self.btn_delete.clicked.connect(self._delete_selected)
        self.saved_combo.currentTextChanged.connect(self._sync_library_buttons)
        saved_row = QHBoxLayout()
        saved_row.addWidget(self.saved_combo, 1)
        saved_row.addWidget(self.btn_new)
        saved_row.addWidget(self.btn_load)
        saved_row.addWidget(self.btn_delete)
        form.addRow(QLabel(T("custom_theme_library")), saved_row)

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

        self._refresh_library_combo(select=initial_name)
        self._refresh_swatches()

    def current_spec(self) -> dict:
        return clean_custom_theme(
            {
                **self._spec,
                "radius": self.spin_radius.value(),
                "dark": self.chk_dark.isChecked(),
            }
        )

    def _refresh_library_combo(self, select: str = "") -> None:
        self.saved_combo.blockSignals(True)
        self.saved_combo.clear()
        for entry in self._library:
            self.saved_combo.addItem(entry["name"])
        if select:
            index = self.saved_combo.findText(select)
            if index >= 0:
                self.saved_combo.setCurrentIndex(index)
        self.saved_combo.blockSignals(False)
        self._sync_library_buttons()

    def _sync_library_buttons(self) -> None:
        has_theme = bool(self._library) and bool(self.saved_combo.currentText())
        self.btn_load.setEnabled(has_theme)
        self.btn_delete.setEnabled(has_theme)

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

    def _new_theme(self) -> None:
        """Start a fresh palette instead of renaming the selected one."""
        self._editing_name = ""
        base = T("custom_theme_default_name")
        name = base
        index = 2
        while (
            find_custom_theme(self._library, name) is not None
            or is_builtin_theme_name(name)
        ):
            name = f"{base} {index}"
            index += 1
        self._spec = clean_custom_theme(None)
        self.name_edit.setText(name)
        self.spin_radius.setValue(int(self._spec["radius"]))
        self.chk_dark.setChecked(bool(self._spec["dark"]))
        self.saved_combo.setCurrentIndex(-1)
        self.name_edit.setFocus()
        self.name_edit.selectAll()
        self._refresh_swatches()

    def _load_selected(self) -> None:
        entry = find_custom_theme(self._library, self.saved_combo.currentText())
        if entry is None:
            return
        self._editing_name = entry["name"]
        self.name_edit.setText(entry["name"])
        self._spec = clean_custom_theme(entry)
        self.spin_radius.setValue(int(entry["radius"]))
        self.chk_dark.setChecked(bool(entry["dark"]))
        self._refresh_swatches()

    def _delete_selected(self) -> None:
        name = self.saved_combo.currentText().strip()
        if not name:
            return
        answer = QMessageBox.question(
            self,
            T("custom_theme_delete"),
            T("custom_theme_delete_confirm", name=name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._library = remove_custom_theme(self._library, name)
        if self._editing_name.casefold() == name.casefold():
            self._editing_name = ""
        active = str(getattr(self.account, "theme", "") or "")
        active_removed = active.casefold() == name.casefold()
        payload = {"custom_themes": self._library}
        if active_removed:
            payload.update(theme=DEFAULT_THEME, custom_theme=None)
        try:
            update_mutable_profile(self.account, self.password, **payload)
        except Exception as exc:
            QMessageBox.critical(self, T("msg_err"), str(exc))
            return
        self._refresh_library_combo()
        if active_removed:
            app = QApplication.instance()
            if app is not None:
                apply_theme(
                    app,
                    DEFAULT_THEME,
                    getattr(self.account, "interface_font", ""),
                    custom_theme=None,
                    compacted=bool(getattr(self.account, "compacted_mode", False)),
                )
            if self.on_applied:
                self.on_applied()
            self.accept()
        elif self.on_applied:
            self.on_applied()

    def _export_json(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, T("custom_theme_export"), "finet-theme.json", "JSON (*.json)"
        )
        if not path:
            return
        name = clean_custom_theme_name(
            self.name_edit.text(), T("custom_theme_default_name")
        )
        try:
            Path(path).write_text(
                json.dumps(
                    {"name": name, **self.current_spec()},
                    indent=2,
                    ensure_ascii=False,
                ),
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
        if isinstance(data, dict) and data.get("name"):
            imported_name = clean_custom_theme_name(data.get("name"))
            if imported_name:
                self.name_edit.setText(imported_name)
                self._editing_name = ""
        self._spec = spec
        self.spin_radius.setValue(int(spec["radius"]))
        self.chk_dark.setChecked(bool(spec["dark"]))
        self._refresh_swatches()

    def _apply_and_save(self) -> None:
        name = clean_custom_theme_name(
            self.name_edit.text(), T("custom_theme_default_name")
        )
        if is_builtin_theme_name(name):
            QMessageBox.warning(
                self, T("custom_theme_title"), T("custom_theme_name_taken")
            )
            return
        same_theme = self._editing_name.casefold() == name.casefold()
        existing = find_custom_theme(self._library, name)
        if existing is not None and not same_theme:
            QMessageBox.warning(
                self, T("custom_theme_title"), T("custom_theme_name_duplicate")
            )
            return
        self.name_edit.setText(name)
        spec = self.current_spec()
        if self._editing_name and not same_theme:
            self._library = remove_custom_theme(self._library, self._editing_name)
        self._library = upsert_custom_theme(self._library, name, spec)
        self._editing_name = name
        try:
            update_mutable_profile(
                self.account,
                self.password,
                theme=name,
                custom_theme=spec,
                custom_themes=self._library,
            )
        except Exception as exc:
            QMessageBox.critical(self, T("msg_err"), str(exc))
            return
        app = QApplication.instance()
        if app is not None:
            apply_theme(
                app,
                name,
                getattr(self.account, "interface_font", ""),
                custom_theme=spec,
                compacted=bool(getattr(self.account, "compacted_mode", False)),
            )
        if self.on_applied:
            self.on_applied()
        self.accept()

    def _reset_theme(self) -> None:
        try:
            update_mutable_profile(
                self.account,
                self.password,
                theme=DEFAULT_THEME,
                custom_theme=None,
            )
        except Exception as exc:
            QMessageBox.critical(self, T("msg_err"), str(exc))
            return
        app = QApplication.instance()
        if app is not None:
            apply_theme(
                app,
                DEFAULT_THEME,
                getattr(self.account, "interface_font", ""),
                custom_theme=None,
                compacted=bool(getattr(self.account, "compacted_mode", False)),
            )
        if self.on_applied:
            self.on_applied()
        self.accept()
