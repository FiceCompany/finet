"""Inline animated GIFs inside a ``QTextBrowser``.

Qt's rich-text engine paints ``<img>`` tags once and never asks again, so an
animated GIF sent to a chat would freeze on its first frame.  The documented
escape hatch is ``QTextObjectInterface``: a custom text object is inserted into
the document and drawn by our own code, which lets us paint whatever the
``QMovie`` currently has on screen and repaint on every frame change.

The whole module is best-effort.  If the handler cannot be registered the chat
simply falls back to the static first-frame image produced by
:mod:`finet.ui.attachments`, so nothing here can break message rendering.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, Optional

from PyQt6.QtCore import QObject, QSize, QSizeF, Qt
from PyQt6.QtGui import (
    QMovie,
    QPixmap,
    QTextCharFormat,
    QTextCursor,
    QTextFormat,
    QTextObjectInterface,
)

logger = logging.getLogger("finet.ui.animated")

#: Custom object/property ids.  They only have to be unique inside one document
#: and must not collide with Qt's own object types (which stop at UserObject).
GIF_OBJECT_TYPE = QTextFormat.ObjectTypes.UserObject.value + 1
GIF_ID_PROPERTY = QTextFormat.Property.UserProperty.value + 1

#: Widest a GIF is allowed to be drawn, in pixels.
MAX_WIDTH = 320

#: How many GIFs animate at once in a single chat.  Beyond this, the oldest
#: animated GIF is evicted down to a still frame so a busy room cannot melt
#: the GUI thread — new GIFs must still animate rather than freeze forever.
MAX_ANIMATED = 12

#: How many evicted still frames to keep drawable.  Their movies are gone, but
#: the document objects remain, and drawing nothing would leave blank holes
#: where the GIFs were.
MAX_STILLS = 64


class GifObjectHandler(QObject, QTextObjectInterface):
    """Draws animated GIFs inside a ``QTextBrowser`` and repaints per frame."""

    def __init__(self, view, parent=None):
        super().__init__(parent)
        self.view = view
        self._movies: Dict[str, QMovie] = {}
        self._sizes: Dict[str, QSize] = {}
        #: Insertion-ordered id -> last frame, for GIFs evicted from animation.
        self._stills: Dict[str, "QPixmap"] = {}
        self._registered = False

    # -- setup -------------------------------------------------------------
    def register(self) -> bool:
        """Attach this handler to the view's document layout."""
        if self._registered:
            return True
        try:
            layout = self.view.document().documentLayout()
            layout.registerHandler(GIF_OBJECT_TYPE, self)
            self._registered = True
            return True
        except Exception as exc:  # noqa: BLE001 - fall back to static images
            logger.debug("animated GIF handler unavailable: %s", exc)
            return False

    @property
    def available(self) -> bool:
        return self._registered

    # -- movies ------------------------------------------------------------
    def _on_frame(self, _frame: int) -> None:
        try:
            self.view.viewport().update()
        except RuntimeError:
            pass  # the view was destroyed

    def add(self, gif_id: str, path: Path) -> Optional[QSize]:
        """Register a GIF for drawing; returns its scaled size, or ``None``."""
        if gif_id in self._movies:
            return self._sizes.get(gif_id)
        if gif_id in self._stills:
            return self._sizes.get(gif_id)
        try:
            movie = QMovie(str(path))
            if not movie.isValid():
                return None
            movie.jumpToFrame(0)
            frame = movie.currentPixmap()
            size = frame.size()
            if size.isEmpty():
                size = QSize(200, 150)
            scaled = size.scaled(
                QSize(MAX_WIDTH, MAX_WIDTH * 4), Qt.AspectRatioMode.KeepAspectRatio
            )
            if len(self._movies) >= MAX_ANIMATED:
                # The busiest GIFs are usually the newest ones a user just
                # posted: retire the oldest, down to its last frame, rather
                # than refusing the new one forever.
                self._evict_oldest()
            # Scale inside the decoder: currentPixmap() then already comes back
            # at the target size, so drawObject does not have to smooth-scale a
            # full-resolution frame on every one of the ~20 repaints a second.
            movie.setScaledSize(scaled)
            movie.frameChanged.connect(self._on_frame)
            movie.start()
            self._movies[gif_id] = movie
            self._sizes[gif_id] = scaled
            return scaled
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not animate GIF %s: %s", path, exc)
            return None

    def _evict_oldest(self) -> None:
        gif_id = next(iter(self._movies))
        movie = self._movies.pop(gif_id)
        try:
            still = movie.currentPixmap()
        except Exception:
            still = None
        try:
            movie.stop()
        except Exception:
            pass
        if still is not None and not still.isNull():
            self._stills[gif_id] = still
            while len(self._stills) > MAX_STILLS:
                # An oldest still loses its drawable object entirely; a blank
                # slot in old scrollback is the accepted cost of the cap.
                self._stills.pop(next(iter(self._stills)))

    def forget(self, gif_id: str) -> None:
        movie = self._movies.pop(gif_id, None)
        self._sizes.pop(gif_id, None)
        self._stills.pop(gif_id, None)
        if movie is not None:
            try:
                movie.stop()
            except Exception:
                pass

    def clear(self) -> None:
        for gif_id in list(self._movies):
            self.forget(gif_id)
        self._stills.clear()

    # -- QTextObjectInterface ---------------------------------------------
    def intrinsicSize(self, doc, posInDocument, format):  # noqa: N802 - Qt API
        size = self._sizes.get(str(format.property(GIF_ID_PROPERTY)))
        if size is None:
            return QSizeF(0, 0)
        return QSizeF(size)

    def drawObject(self, painter, rect, doc, posInDocument, format):  # noqa: N802 - Qt API
        gif_id = str(format.property(GIF_ID_PROPERTY))
        movie = self._movies.get(gif_id)
        if movie is not None:
            pixmap = movie.currentPixmap()
        else:
            pixmap = self._stills.get(gif_id)
        if pixmap is None or pixmap.isNull():
            return
        # The movie already decodes at the target size (see add), so the frame
        # normally matches the rect exactly and is drawn as-is.  A still or a
        # rect that drifted is rescaled with the fast transform — smooth
        # scaling here ran on every frame and stalled the GUI thread.
        target = rect.size().toSize()
        if pixmap.size() != target:
            pixmap = pixmap.scaled(
                target,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
        painter.drawPixmap(rect.topLeft(), pixmap)

    # -- insertion ---------------------------------------------------------
    def insert(self, gif_id: str) -> bool:
        """Append the animated object at the end of the document."""
        if not self._registered:
            return False
        try:
            fmt = QTextCharFormat()
            fmt.setObjectType(GIF_OBJECT_TYPE)
            fmt.setProperty(GIF_ID_PROPERTY, gif_id)
            cursor = self.view.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.insertText("\ufffc", fmt)
            self.view.setTextCursor(cursor)
            self.view.ensureCursorVisible()
            return True
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not insert animated GIF object: %s", exc)
            return False
