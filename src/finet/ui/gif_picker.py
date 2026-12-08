"""The GIF picker: search, one-click send, and a favourites tab.

Layout is a plain scroll area full of tiles rather than a ``QListWidget``,
because every tile carries its own star button and a list view cannot host
per-item widgets without fighting the item delegate.
"""
from __future__ import annotations

import logging
import threading
from typing import Dict, List, Optional

from pathlib import Path
from PyQt6 import sip
from PyQt6.QtCore import QObject, QRunnable, Qt, QThreadPool, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QImage, QPixmap
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from finet.services.gif_service import (
    GIPHY_SIGNUP_URL,
    GIF_KEYED_PROVIDERS,
    PROVIDER_SIGNUP_URLS,
    GifFrame,
    GifResult,
    GifService,
    apply_account_key,
    configured_keyed_provider,
    describe_error,
    search_placeholder,
    set_api_key,
)
from finet.ui.i18n import T

logger = logging.getLogger("finet.gifs")

#: Tile geometry.
_TILE_WIDTH = 176
_TILE_HEIGHT = 150
_COLUMNS = 4
_PAGE_SIZE = 24

#: One service instance is enough — it caches queries, previews and favourites.
SERVICE = GifService()


def format_size(count: int) -> str:
    """Short human-readable byte size for a tile tooltip."""
    size = float(max(0, int(count or 0)))
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def frame_to_pixmap(frame: GifFrame) -> QPixmap:
    """Build a QPixmap from a decoded RGB24 frame.

    ``QImage`` does not take ownership of the buffer it is handed, so the copy
    is mandatory — without it the pixels are freed while Qt still points at
    them and the tile renders as garbage.
    """
    image = QImage(
        frame.data,
        int(frame.width),
        int(frame.height),
        3 * int(frame.width),
        QImage.Format.Format_RGB888,
    ).copy()
    return QPixmap.fromImage(image)


class _ThumbSignals(QObject):
    done = pyqtSignal(str, object)  # cache key, GifFrame | None


class _ThumbTask(QRunnable):
    """Background preview build; delivers a decoded frame to the GUI thread."""

    def __init__(self, result: GifResult, signals: _ThumbSignals):
        super().__init__()
        self.result = result
        self.signals = signals

    def run(self) -> None:  # noqa: D102 - QRunnable entry point
        key = self.result.preview or self.result.url
        try:
            frame = SERVICE.frame_for(self.result)
        except Exception as exc:  # noqa: BLE001 - a missing preview is not fatal
            logger.debug("thumbnail %s failed: %s", key, exc)
            frame = None
        try:
            if not sip.isdeleted(self.signals):
                self.signals.done.emit(key, frame)
        except RuntimeError:
            pass


class GifFetcher(QObject):
    """Fetches a full GIF off the GUI thread and reports back via signals."""

    finished = pyqtSignal(object, bytes)
    failed = pyqtSignal(object, str)

    def fetch(self, result: GifResult, max_bytes: int) -> None:
        def work() -> None:
            # A favourite keeps its own copy, so sending one is instant and
            # still works after the catalogue has dropped the GIF.
            local = str(getattr(result, "local_path", "") or "")
            if local:
                try:
                    data = Path(local).read_bytes()
                    if data:
                        try:
                            if not sip.isdeleted(self):
                                self.finished.emit(result, data)
                        except RuntimeError:
                            pass
                        return
                except OSError:
                    pass
            try:
                data = SERVICE.download(result.url, max_bytes=max_bytes)
            except Exception as exc:  # noqa: BLE001
                try:
                    if not sip.isdeleted(self):
                        self.failed.emit(result, describe_error(exc))
                except RuntimeError:
                    pass
                return
            try:
                if not sip.isdeleted(self):
                    self.finished.emit(result, data)
            except RuntimeError:
                pass

        threading.Thread(target=work, daemon=True, name="finet-gif-fetch").start()


class ClickableLabel(QLabel):
    """A label that reports clicks (used as the GIF hit area)."""

    clicked = pyqtSignal()

    def mouseReleaseEvent(self, a0) -> None:  # noqa: D102
        if a0 is not None and a0.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(a0)


class GifTile(QFrame):
    """One GIF: preview on top, star + title underneath."""

    send_requested = pyqtSignal(object)
    favorite_toggled = pyqtSignal(object)

    def __init__(self, result: GifResult, favorite: bool, parent=None):
        super().__init__(parent)
        self.result = result
        self._favorite = bool(favorite)
        self._preview_failed = False
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setFixedWidth(_TILE_WIDTH)
        tip = result.title
        if result.credit():
            tip += f"\n{result.credit()}"
        if result.filesize:
            tip += f"\n{format_size(result.filesize)}"
        self.setToolTip(tip)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(2)

        self.image = ClickableLabel(T("gif_loading"))
        self.image.setFixedSize(_TILE_WIDTH - 12, _TILE_HEIGHT)
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setStyleSheet("background: rgba(128,128,128,0.15);")
        self.image.setCursor(Qt.CursorShape.PointingHandCursor)
        self.image.clicked.connect(lambda: self.send_requested.emit(self.result))
        layout.addWidget(self.image)

        row = QHBoxLayout()
        row.setSpacing(2)
        self.star = QPushButton("★" if favorite else "☆")
        self.star.setFixedWidth(26)
        self.star.setToolTip(T("gif_unfavorite") if favorite else T("gif_favorite"))
        self.star.clicked.connect(lambda: self.favorite_toggled.emit(self.result))
        self.title = QLabel()
        self.title.setFixedWidth(_TILE_WIDTH - 44)
        metrics = self.title.fontMetrics()
        self.title.setText(metrics.elidedText(result.title or T("gif_tile_default"), Qt.TextElideMode.ElideRight, _TILE_WIDTH - 48))
        row.addWidget(self.star)
        row.addWidget(self.title, 1)
        layout.addLayout(row)

    def set_preview(self, frame: object) -> None:
        if not isinstance(frame, GifFrame):
            self._preview_failed = True
            self.image.setText(T("gif_no_preview"))
            return
        try:
            pixmap = frame_to_pixmap(frame)
        except Exception:
            self._preview_failed = True
            self.image.setText(T("gif_no_preview"))
            return
        scaled = pixmap.scaled(
            self.image.size(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        self.image.setPixmap(scaled)

    def set_favorite(self, favorite: bool) -> None:
        self._favorite = bool(favorite)
        self.star.setText("★" if favorite else "☆")
        self.star.setToolTip(T("gif_unfavorite") if favorite else T("gif_favorite"))

    def retranslate(self) -> None:
        """Redraw this tile's captions in the current language.

        A frame that already arrived is left alone — only the text under it (and
        the placeholder that stands in for a missing picture) follows the switch.
        """
        if self.image.pixmap() is None or self.image.pixmap().isNull():
            self.image.setText(T("gif_no_preview") if self._preview_failed else T("gif_loading"))
        self.star.setToolTip(T("gif_unfavorite") if self._favorite else T("gif_favorite"))
        metrics = self.title.fontMetrics()
        self.title.setText(
            metrics.elidedText(
                self.result.title or T("gif_tile_default"),
                Qt.TextElideMode.ElideRight,
                _TILE_WIDTH - 48,
            )
        )


class GifPickerDialog(QDialog):
    """Search GIFs, send one with a click, star the good ones."""

    gif_chosen = pyqtSignal(object)
    #: Emitted from the search worker thread; delivered queued on the GUI thread.
    #: (generation, results, fatal error, non-fatal warning).  The warning exists
    #: because a refused API key degrades to the keyless catalogue instead of
    #: failing — GIFs keep working, but the user has to be told their key is
    #: being ignored, or the setting looks like it does nothing.  The generation
    #: lets a slow older search be dropped instead of overwriting a newer one.
    results_ready = pyqtSignal(int, list, str, str)
    #: Emitted when the user pastes a key inside the picker, so the owner
    #: (which holds the account) can persist it.  The live session is updated
    #: regardless; this is only for durability across restarts.
    key_submitted = pyqtSignal(str)

    def __init__(self, owner: str, parent=None, account=None, on_key=None):
        super().__init__(parent)
        self.owner = str(owner or "")
        self.account = account
        self.on_key = on_key
        self._pool = QThreadPool.globalInstance()
        self._thumb_signals = _ThumbSignals()
        self._thumb_signals.done.connect(self._on_thumbnail)
        self._tiles: Dict[str, List[GifTile]] = {}
        self._search_gen = 0
        self.results_ready.connect(self._apply_results)

        self.setWindowTitle(T("gif_title"))
        self.resize(760, 560)

        root = QVBoxLayout(self)

        search_row = QHBoxLayout()
        self.query = QLineEdit()
        # Giphy requires the field to read "Search GIPHY" and KLIPY "Search
        # KLIPY"; the helper returns the localised default for every other
        # catalogue.
        self.query.setPlaceholderText(search_placeholder(T("gif_search_ph")))
        self.query.returnPressed.connect(self._search)
        self.btn_search = QPushButton(T("gif_search"))
        self.btn_search.clicked.connect(self._search)
        search_row.addWidget(self.query, 1)
        search_row.addWidget(self.btn_search)
        root.addLayout(search_row)

        self.status = QLabel(T("gif_hint"))
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        # When no keyed catalogue is configured the keyless chain is an archive
        # and looks broken to anyone who has used Discord.  Say so, and make the
        # fix a single click + paste away, right here in the picker.
        self._build_key_prompt(root)

        self.tabs = QTabWidget()
        self.search_view = self._make_scroll()
        self.favorites_view = self._make_scroll()
        self.tabs.addTab(self.search_view["area"], T("gif_tab_search"))
        self.tabs.addTab(self.favorites_view["area"], self._favorites_label(0))
        self.tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.tabs, 1)

        self.refresh_favorites()

    # -- no-key prompt -----------------------------------------------------
    def _build_key_prompt(self, root: QVBoxLayout) -> None:
        """Show the "add a free API key" row when no keyed catalogue exists.

        Without it the picker silently falls back to an archive and looks
        broken.  With it, the user is one click (open the vendor's dashboard)
        and one paste away from Discord-style GIFs, and the search re-runs the
        moment they apply.
        """
        if configured_keyed_provider():
            return
        self.status.setText(T("gif_picker_nokey"))
        box = QFrame()
        box.setFrameShape(QFrame.Shape.StyledPanel)
        row = QHBoxLayout(box)
        row.setContentsMargins(6, 6, 6, 6)
        # Which vendor the key belongs to.  A key pasted without a label used
        # to be filed under KLIPY unconditionally, so a Giphy key went to
        # Klipy's API, was rejected, and the picker quietly stayed on the
        # archive — the "GIFs don't work even with a key" report.
        self.key_provider = QComboBox()
        for provider in GIF_KEYED_PROVIDERS:
            self.key_provider.addItem(provider.upper(), provider)
        self.key_provider.setCurrentIndex(0)
        provider_changed = self._on_key_provider_changed
        self.key_provider.currentIndexChanged.connect(provider_changed)
        key = QLineEdit()
        key.setPlaceholderText(T("gif_key_placeholder"))
        key.setEchoMode(QLineEdit.EchoMode.Password)
        apply = QPushButton(T("gif_search"))
        apply.clicked.connect(lambda: self._apply_pasted_key(key.text().strip()))
        get = QPushButton(T("gif_get_key"))
        self._key_get_button = get
        get.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(self._key_signup_url())))
        self._key_input = key
        self._key_apply = apply
        self._key_caption = QLabel(T("gif_key_label"))
        row.addWidget(self._key_caption)
        row.addWidget(self.key_provider)
        row.addWidget(key, 1)
        row.addWidget(apply)
        row.addWidget(get)
        root.addWidget(box)
        self._key_prompt_box = box

    def _key_signup_url(self) -> str:
        provider = str(self.key_provider.currentData() or "giphy")
        return PROVIDER_SIGNUP_URLS.get(provider, GIPHY_SIGNUP_URL)

    def _on_key_provider_changed(self, *_args) -> None:
        """Point the "get key" button at the selected vendor's dashboard."""
        get = getattr(self, "_key_get_button", None)
        if get is not None:
            get.setText(T("gif_get_key_provider", provider=str(self.key_provider.currentData() or "").upper()))
        # Remember the provider in live state so apply_account_key does not
        # re-attribute the key to the legacy default.
        if self.account is not None:
            try:
                self.account.gif_provider = str(self.key_provider.currentData() or "")
            except Exception:
                pass

    def _apply_pasted_key(self, key: str) -> None:
        if not key:
            return
        provider = str(getattr(self, "key_provider", None).currentData() or "") if hasattr(self, "key_provider") else ""
        if self.account is not None:
            # Label the key with its vendor before persisting; an unlabelled
            # key is treated as a legacy KLIPY key, which breaks Giphy keys.
            if provider:
                try:
                    self.account.gif_provider = provider
                except Exception:
                    pass
            self.account.gif_api_key = key
            try:
                apply_account_key(self.account)
            except Exception:
                pass
        else:
            set_api_key(provider or "klipy", key)
        if callable(self.on_key):
            try:
                self.on_key(key)
            except Exception:
                pass
        self.key_submitted.emit(key)
        box = getattr(self, "_key_prompt_box", None)
        if box is not None:
            box.setParent(None)
            box.deleteLater()
            self._key_prompt_box = None
            self._key_caption = None
            self._key_input = None
            self._key_apply = None
            self._key_get_button = None
        # Now that a keyed catalogue answers, re-run so the user sees real GIFs.
        self._search()

    # -- scaffolding -------------------------------------------------------
    @staticmethod
    def _make_scroll() -> dict:
        area = QScrollArea()
        area.setWidgetResizable(True)
        holder = QWidget()
        grid = QGridLayout(holder)
        grid.setSpacing(6)
        grid.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        area.setWidget(holder)
        return {"area": area, "holder": holder, "grid": grid}

    def _favorites_label(self, count: int) -> str:
        return f"{T('gif_tab_favorites')} ({count})"

    def _clear(self, view: dict) -> None:
        grid = view["grid"]
        while grid.count():
            item = grid.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _prune_view_tiles(self, view: dict) -> None:
        """Drop this view's entries from the thumbnail index.

        ``_clear`` destroys the widgets but ``self._tiles`` kept pointing at
        them, so a repeated search or favourites refresh grew the index without
        bound and ``_on_thumbnail`` iterated ever more dead tiles.
        """
        for key in view.get("_tile_keys", []):
            entries = self._tiles.get(key)
            if not entries:
                continue
            # Only drop the tiles this view owned; the same GIF can be shown in
            # both the search and the favourites grid at once.
            view_tiles = view.get("_tiles_owned", [])
            self._tiles[key] = [t for t in entries if t not in view_tiles]
            if not self._tiles[key]:
                self._tiles.pop(key, None)
        view["_tile_keys"] = []
        view["_tiles_owned"] = []

    def _populate(self, view: dict, results: List[GifResult]) -> None:
        self._prune_view_tiles(view)
        self._clear(view)
        keys: List[str] = []
        owned: List[GifTile] = []
        for index, result in enumerate(results):
            tile = GifTile(result, SERVICE.is_favorite(self.owner, result.id))
            tile.send_requested.connect(self._send)
            tile.favorite_toggled.connect(self._toggle_favorite)
            view["grid"].addWidget(tile, index // _COLUMNS, index % _COLUMNS)
            key = result.preview or result.url
            self._tiles.setdefault(key, []).append(tile)
            keys.append(key)
            owned.append(tile)
            self._pool.start(_ThumbTask(result, self._thumb_signals))
        view["_tile_keys"] = keys
        view["_tiles_owned"] = owned

    def _on_thumbnail(self, key: str, frame: object) -> None:
        for tile in self._tiles.get(key, []):
            try:
                tile.set_preview(frame)
            except RuntimeError:
                pass  # the tile was deleted while the image was in flight

    # -- behaviour ---------------------------------------------------------
    def _on_tab_changed(self, index: int) -> None:
        if index == 1:
            self.refresh_favorites()

    def retranslate(self) -> None:
        """Redraw the picker in the newly chosen language.

        The status line is skipped on purpose: it describes the search that is
        running, and inventing a caption for it here would contradict whatever
        the worker reports next.
        """
        self.setWindowTitle(T("gif_title"))
        self.query.setPlaceholderText(search_placeholder(T("gif_search_ph")))
        self.btn_search.setText(T("gif_search"))
        self.tabs.setTabText(0, T("gif_tab_search"))
        self.tabs.setTabText(1, self._favorites_label(len(SERVICE.favorites(self.owner))))
        caption = getattr(self, "_key_caption", None)
        if caption is not None:
            caption.setText(T("gif_key_label"))
            self._key_input.setPlaceholderText(T("gif_key_placeholder"))
            self._key_apply.setText(T("gif_search"))
            # The "get a key" caption names the vendor, so let its own handler
            # redo it rather than duplicating that lookup here.
            self._on_key_provider_changed()
        for tiles in self._tiles.values():
            for tile in tiles:
                tile.retranslate()

    def refresh_favorites(self) -> None:
        favorites = SERVICE.favorites(self.owner)
        self.tabs.setTabText(1, self._favorites_label(len(favorites)))
        self._populate(self.favorites_view, favorites)
        if not favorites:
            self.status.setText(T("gif_no_favorites"))

    def _search(self) -> None:
        query = self.query.text().strip()
        if not query:
            return
        self.status.setText(T("gif_searching"))
        self.btn_search.setEnabled(False)
        self._prune_view_tiles(self.search_view)
        self._clear(self.search_view)
        # A generation token: the search runs on a worker thread, so an older,
        # slower query can land after a newer one and would otherwise overwrite
        # the fresh results with stale GIFs.
        self._search_gen += 1
        gen = self._search_gen

        # The service call blocks on the network, so run it off the GUI thread
        # and hand the outcome back through a queued signal.
        def work() -> None:
            try:
                # ``discover`` over-fetches and drops entries whose file is
                # gone, so the grid only ever shows GIFs that actually load.
                results = SERVICE.discover(query, want=_PAGE_SIZE)
            except Exception as exc:  # noqa: BLE001
                try:
                    if not sip.isdeleted(self):
                        self.results_ready.emit(gen, [], describe_error(exc), "")
                except RuntimeError:
                    pass
                return
            # Read on the worker thread, right after the call that set it.
            warning = str(getattr(SERVICE, "last_warning", "") or "")
            try:
                if not sip.isdeleted(self):
                    self.results_ready.emit(gen, results, "", warning)
            except RuntimeError:
                pass

        threading.Thread(target=work, daemon=True, name="finet-gif-search").start()

    def closeEvent(self, a0) -> None:
        try:
            self._thumb_signals.done.disconnect(self._on_thumbnail)
        except Exception:
            pass
        super().closeEvent(a0)

    def _apply_results(self, gen: int, results: List[GifResult], error: str, warning: str = "") -> None:
        if gen != self._search_gen:
            return  # a newer search is in flight; drop this stale one
        self.btn_search.setEnabled(True)
        if error:
            self.status.setText(error)
            return
        if not results:
            self.status.setText(T("gif_no_results"))
            return
        text = T("gif_results", n=len(results))
        if warning:
            # Shown alongside the results, not instead of them: the picker
            # works, and the user still needs to know the key was ignored.
            text = f"{text}\n⚠ {warning}"
        self.status.setText(text)
        self._populate(self.search_view, results)

    def _toggle_favorite(self, result: GifResult) -> None:
        now_favorite = SERVICE.toggle(self.owner, result)
        for tile in list(self._tiles.get(result.preview or result.url, [])):
            try:
                tile.set_favorite(now_favorite)
            except RuntimeError:
                continue
        self.tabs.setTabText(1, self._favorites_label(len(SERVICE.favorites(self.owner))))
        if not now_favorite and self.tabs.currentIndex() == 1:
            self.refresh_favorites()

    def _send(self, result: GifResult) -> None:
        self.gif_chosen.emit(result)
