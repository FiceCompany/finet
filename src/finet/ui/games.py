"""Favourite-games widgets: the profile-card panel and the settings editor."""
from __future__ import annotations

import base64
from typing import Any, Dict, List

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QRect, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QIcon, QImage, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QComboBox,
    QCompleter,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from finet.core.games import (
    GAME_BANNER_HEIGHT,
    GAME_BANNER_MAX_B64,
    GAME_BANNER_WIDTH,
    MAX_FAVORITE_GAMES,
    catalog_names,
    clean_games,
)
from finet.core.gamefilter import validate_game_name
from finet.ui.i18n import T
from finet.ui.profile_media import IMAGE_FILTER, decode_pixmap

_ICON_SIZE = QSize(GAME_BANNER_WIDTH * 3 // 4, GAME_BANNER_HEIGHT * 3 // 4)


def game_banner_from_file(path: str) -> str:
    """Crop/scale an image to the mini-banner size and return it as base64 JPEG."""
    image = QImage(path)
    if image.isNull():
        raise ValueError(T("game_banner_bad"))
    scaled = image.scaled(
        GAME_BANNER_WIDTH,
        GAME_BANNER_HEIGHT,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    x = max(0, (scaled.width() - GAME_BANNER_WIDTH) // 2)
    y = max(0, (scaled.height() - GAME_BANNER_HEIGHT) // 2)
    cropped = scaled.copy(QRect(x, y, GAME_BANNER_WIDTH, GAME_BANNER_HEIGHT)).convertToFormat(
        QImage.Format.Format_RGB32
    )
    for quality in (80, 65, 50, 35):
        data = QByteArray()
        buffer = QBuffer(data)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        cropped.save(buffer, "JPEG", quality)
        encoded = base64.b64encode(bytes(data)).decode("ascii")
        if len(encoded) <= GAME_BANNER_MAX_B64:
            return encoded
    raise ValueError(T("game_banner_bad"))


def _game_icon(banner: str) -> QIcon:
    """The banner as an icon; entries without one get a blank of the same size
    so every name starts at the same x position."""
    pixmap = decode_pixmap(banner or "") if banner else QPixmap()
    canvas = QPixmap(_ICON_SIZE)
    canvas.fill(Qt.GlobalColor.transparent)
    if not pixmap.isNull():
        scaled = pixmap.scaled(
            _ICON_SIZE,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        painter = QPainter(canvas)
        painter.drawPixmap(
            (_ICON_SIZE.width() - scaled.width()) // 2,
            (_ICON_SIZE.height() - scaled.height()) // 2,
            scaled,
        )
        painter.end()
    return QIcon(canvas)


class GamesPanel(QWidget):
    """Read-only list of a user's favourite games (shown inside the profile card)."""

    ROW_HEIGHT = _ICON_SIZE.height() + 10
    MAX_HEIGHT = 260

    def __init__(self, games: List[Dict[str, Any]], parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 4)
        self.list = QListWidget()
        self.list.setIconSize(_ICON_SIZE)
        self.list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self.list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for game in games:
            item = QListWidgetItem(_game_icon(game.get("banner", "")), str(game.get("name", "")))
            item.setSizeHint(QSize(0, self.ROW_HEIGHT))
            self.list.addItem(item)
        layout.addWidget(self.list)
        self._rows = len(games)

    def target_height(self) -> int:
        return min(self.MAX_HEIGHT, self._rows * self.ROW_HEIGHT + 24)


class CustomGameDialog(QDialog):
    """Name (moderated) and optional mini banner for a game outside the catalogue."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(T("game_custom_title"))
        self.setMinimumWidth(420)
        self._banner = ""
        self._name = ""

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.name_edit = QLineEdit()
        self.name_edit.setMaxLength(48)
        self.name_edit.setPlaceholderText(T("game_custom_name"))
        form.addRow(T("game_custom_name"), self.name_edit)

        self.banner_preview = QLabel()
        self.banner_preview.setFixedSize(GAME_BANNER_WIDTH, GAME_BANNER_HEIGHT)
        self.banner_preview.setStyleSheet("border: 1px dashed #666;")
        self.btn_pick = QPushButton(T("game_custom_banner_pick"))
        self.btn_pick.clicked.connect(self._pick_banner)
        self.btn_clear = QPushButton(T("game_custom_banner_remove"))
        self.btn_clear.clicked.connect(self._clear_banner)
        side = QVBoxLayout()
        side.addWidget(self.btn_pick)
        side.addWidget(self.btn_clear)
        side.addStretch(1)
        banner_row = QHBoxLayout()
        banner_row.addWidget(self.banner_preview)
        banner_row.addLayout(side, 1)
        form.addRow(banner_row)
        layout.addLayout(form)

        hint = QLabel(T("game_custom_hint"))
        hint.setWordWrap(True)
        hint.setStyleSheet("color: palette(mid);")
        layout.addWidget(hint)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.btn_ok = QPushButton(T("game_add"))
        self.btn_ok.clicked.connect(self._accept)
        btn_cancel = QPushButton(T("cancel"))
        btn_cancel.clicked.connect(self.reject)
        buttons.addWidget(self.btn_ok)
        buttons.addWidget(btn_cancel)
        layout.addLayout(buttons)

    def _pick_banner(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, T("game_custom_banner_pick"), "", IMAGE_FILTER)
        if not path:
            return
        try:
            self._banner = game_banner_from_file(path)
        except Exception as exc:  # noqa: BLE001 - a bad file is a normal mistake
            QMessageBox.warning(self, T("msg_err"), str(exc))
            return
        self.banner_preview.setPixmap(decode_pixmap(self._banner))

    def _clear_banner(self) -> None:
        self._banner = ""
        self.banner_preview.clear()

    def _accept(self) -> None:
        name, error, custom = validate_game_name(self.name_edit.text())
        if error:
            QMessageBox.warning(self, T("msg_err"), T(f"game_err_{error}"))
            return
        self._name = name
        # A name that turned out to be a catalogue title never carries a banner.
        if not custom:
            self._banner = ""
        self.accept()

    def result_game(self) -> Dict[str, Any]:
        return {"name": self._name, "custom": True, "banner": self._banner}


class FavoriteGamesEditor(QWidget):
    """Pick up to 15 favourite games from the catalogue or add a custom one."""

    changed = pyqtSignal()

    def __init__(self, games: List[Dict[str, Any]], parent=None):
        super().__init__(parent)
        self._games: List[Dict[str, Any]] = clean_games(games)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.title = QLabel(f"<b>{T('favorite_games')}</b>")
        layout.addWidget(self.title)

        self.list = QListWidget()
        self.list.setIconSize(_ICON_SIZE)
        self.list.setFixedHeight(200)
        layout.addWidget(self.list)

        # Plain search box + list instead of an editable combo with a completer:
        # no popup windows, so nothing can crash while the user types.
        self.search = QLineEdit()
        self.search.setPlaceholderText(T("game_pick_placeholder"))
        self.search.textChanged.connect(self._filter_catalog)
        layout.addWidget(self.search)
        self.catalog = QListWidget()
        self.catalog.setFixedHeight(150)
        for name in catalog_names():
            self.catalog.addItem(name)
        self.catalog.itemDoubleClicked.connect(lambda _item: self._add_from_catalog())
        layout.addWidget(self.catalog)

        row = QHBoxLayout()
        self.btn_add = QPushButton(T("game_add"))
        self.btn_add.clicked.connect(self._add_from_catalog)
        self.btn_custom = QPushButton(T("game_add_custom"))
        self.btn_custom.clicked.connect(self._add_custom)
        self.btn_remove = QPushButton(T("game_remove"))
        self.btn_remove.clicked.connect(self._remove_selected)
        row.addWidget(self.btn_add)
        row.addWidget(self.btn_custom)
        row.addWidget(self.btn_remove)
        row.addStretch(1)
        layout.addLayout(row)

        self.counter = QLabel()
        self.hint = QLabel(T("favorite_games_hint"))
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color: palette(mid);")
        layout.addWidget(self.counter)
        layout.addWidget(self.hint)
        self._refresh()

    # -- state ---------------------------------------------------------------
    def games(self) -> List[Dict[str, Any]]:
        return [dict(game) for game in self._games]

    def state(self) -> tuple:
        """Hashable snapshot used by the unsaved-changes bar."""
        return tuple((g["name"], g["custom"], g["banner"]) for g in self._games)

    # -- actions -------------------------------------------------------------
    def _full(self) -> bool:
        if len(self._games) >= MAX_FAVORITE_GAMES:
            QMessageBox.information(self, T("favorite_games"), T("game_limit", max=MAX_FAVORITE_GAMES))
            return True
        return False

    def _append(self, game: Dict[str, Any]) -> None:
        key = game["name"].casefold()
        if any(existing["name"].casefold() == key for existing in self._games):
            QMessageBox.information(self, T("favorite_games"), T("game_duplicate"))
            return
        self._games.append(game)
        self._refresh()
        self.changed.emit()

    def _first_visible(self) -> QListWidgetItem | None:
        for i in range(self.catalog.count()):
            item = self.catalog.item(i)
            if not item.isHidden():
                return item
        return None

    def _filter_catalog(self, text: str) -> None:
        needle = (text or "").strip().casefold()
        for i in range(self.catalog.count()):
            item = self.catalog.item(i)
            item.setHidden(bool(needle) and needle not in item.text().casefold())
        # Typing must not leave the selection on a now-hidden row: the user sees
        # matches on screen and pressing Add used to answer "not in catalogue".
        current = self.catalog.currentItem()
        if current is None or current.isHidden():
            first = self._first_visible()
            if first is not None:
                self.catalog.setCurrentItem(first)

    def _add_from_catalog(self) -> None:
        item = self.catalog.currentItem()
        if item is None or item.isHidden():
            # A search with results but no selection still means "the first
            # match": the button is pressed right after typing, and asking the
            # user to click the row first is needless friction.
            item = self._first_visible() if self.search.text().strip() else None
        if item is None:
            QMessageBox.information(self, T("favorite_games"), T("game_not_in_catalog"))
            return
        if self._full():
            return
        name, error, custom = validate_game_name(item.text())
        if error or custom:
            return
        self._append({"name": name, "custom": False, "banner": ""})

    def _add_custom(self) -> None:
        if self._full():
            return
        dialog = CustomGameDialog(self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            game = dialog.result_game()
            self._append(game)

    def _remove_selected(self) -> None:
        row = self.list.currentRow()
        if 0 <= row < len(self._games):
            del self._games[row]
            self._refresh()
            self.changed.emit()

    def _refresh(self) -> None:
        self.list.clear()
        for game in self._games:
            item = QListWidgetItem(_game_icon(game.get("banner", "")), game["name"])
            item.setSizeHint(QSize(0, GamesPanel.ROW_HEIGHT))
            self.list.addItem(item)
        self.counter.setText(
            T("favorite_games_count", count=len(self._games), max=MAX_FAVORITE_GAMES)
        )

    def retranslate(self) -> None:
        self.title.setText(f"<b>{T('favorite_games')}</b>")
        self.btn_add.setText(T("game_add"))
        self.btn_custom.setText(T("game_add_custom"))
        self.btn_remove.setText(T("game_remove"))
        self.hint.setText(T("favorite_games_hint"))
        self.search.setPlaceholderText(T("game_pick_placeholder"))
        self._refresh()
