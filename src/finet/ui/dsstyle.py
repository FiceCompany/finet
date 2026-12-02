"""Discord-flavoured sidebar language for the chat, room and Field lists.

Discord's sidebar reads instantly: a charcoal column, quiet grey rows that
light up under the pointer, a lighter selected row with a thin pill on its
left edge, round avatars for people and squircle tiles for rooms, uppercase
micro-headers grouping the rows.  This module holds that vocabulary once —
palette, row stylesheet and avatar shaping — so the t2t contact lists, the
Fi.Servers room lists and the Fields directory all speak it instead of each
inventing its own.

The accent stays Fi.Net's cyan rather than Discord's blurple: the layout is
borrowed, the brand is not.
"""
from __future__ import annotations

import base64

from PyQt6.QtCore import QRectF, QSize, Qt
from PyQt6.QtGui import QColor, QFont, QImage, QPainter, QPainterPath, QPixmap, QIcon
from PyQt6.QtWidgets import QLabel, QListWidget

#: Discord's charcoal stack, deepest column first.
DS_COLUMN = "#1e1f22"
DS_SIDEBAR = "#2b2d31"
DS_ROW = "#313338"
DS_HOVER = "#35373c"
DS_SELECTED = "#404249"
DS_TEXT = "#dbdee1"
DS_MUTED = "#949ba4"
DS_FAINT = "#80848e"
#: Fi.Net's signal, used for the selected pill and unread badges.
DS_ACCENT = "#22d3ee"
DS_GREEN = "#23a55a"
DS_RED = "#f23f43"

#: Scoped to ``QListWidget#dsList`` so it never leaks into other lists.
DS_LIST_QSS = f"""
QListWidget#dsList {{
    background: {DS_SIDEBAR};
    border: none;
    border-radius: 8px;
    outline: 0;
    padding: 4px;
}}
QListWidget#dsList::item {{
    background: transparent;
    border: none;
    border-left: 3px solid transparent;
    border-radius: 6px;
    color: {DS_MUTED};
    padding: 6px 8px;
    margin: 1px 2px;
}}
QListWidget#dsList::item:hover {{
    background: {DS_HOVER};
    color: {DS_TEXT};
}}
QListWidget#dsList::item:selected {{
    background: {DS_SELECTED};
    border-left: 3px solid {DS_ACCENT};
    color: #ffffff;
}}
QListWidget#dsList::item:selected:!active {{
    background: {DS_ROW};
    color: {DS_TEXT};
}}
QListWidget#dsList::item:disabled {{
    background: transparent;
    border-left: 3px solid transparent;
    color: {DS_FAINT};
}}
QLabel#dsCategory {{
    color: {DS_FAINT};
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 1px;
    padding: 8px 10px 2px 10px;
    background: transparent;
}}
"""


def apply_ds_list(widget: QListWidget, icon_px: int = 32) -> None:
    """Turn a plain list widget into a Discord-style sidebar column."""
    widget.setObjectName("dsList")
    widget.setIconSize(QSize(icon_px, icon_px))
    widget.setSpacing(1)
    widget.setUniformItemSizes(True)


def ds_category(text: str) -> QLabel:
    label = QLabel(text)
    label.setObjectName("dsCategory")
    return label


def _shape(pixmap: QPixmap, radius_frac: float) -> QPixmap:
    side = min(pixmap.width(), pixmap.height())
    if side <= 0:
        return pixmap
    canvas = QPixmap(pixmap.size())
    canvas.fill(Qt.GlobalColor.transparent)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, pixmap.width(), pixmap.height()),
                        side * radius_frac, side * radius_frac)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, pixmap)
    painter.end()
    return canvas


def ds_circle(pixmap: QPixmap) -> QPixmap:
    return _shape(pixmap, 0.5)


def ds_squircle(pixmap: QPixmap) -> QPixmap:
    return _shape(pixmap, 0.3)


def member_icon(data_b64: str, name: str = "", size: int = 24) -> QIcon:
    """The avatar icon for a list row, or none where the theme has no tiles.

    Imported lazily: ``themes`` builds on this module, and a module-level
    import would close the circle.
    """
    from finet.ui import themes

    if not themes.avatars_enabled():
        return QIcon()
    return QIcon(ds_avatar(data_b64, name, size))


def ds_avatar(data_b64: str, name: str = "", size: int = 32, circle: bool = True) -> QPixmap:
    """A shaped avatar: the uploaded picture, or an initial-letter tile."""
    raw = b""
    try:
        raw = base64.b64decode(str(data_b64 or ""), validate=True)
    except Exception:
        raw = b""
    image = QImage.fromData(raw) if raw else QImage()
    if not image.isNull():
        image = image.scaled(
            size, size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
        x = max(0, (image.width() - size) // 2)
        y = max(0, (image.height() - size) // 2)
        pixmap = QPixmap.fromImage(image.copy(x, y, size, size))
    else:
        pixmap = QPixmap(size, size)
        pixmap.fill(QColor(DS_ROW))
        painter = QPainter(pixmap)
        try:
            painter.setPen(QColor(DS_TEXT))
            font = QFont()
            font.setPixelSize(max(11, int(size * 0.42)))
            font.setBold(True)
            painter.setFont(font)
            letter = (str(name or "").strip()[:1] or "#").upper()
            painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, letter)
        finally:
            painter.end()
    return ds_circle(pixmap) if circle else ds_squircle(pixmap)


# ── frosted variant for Modern-like ──────────────────────────────────────────
#: The same layout, painted as translucent glass.  It exists because the light
#: behind the shell can only be seen through a surface that lets it through, and
#: a 40-pixel-wide margin is not enough to read as glass: the contact list and
#: the transcript *are* the window.  The classic themes keep the opaque sheet —
#: they were chosen for their colours, and washing them out is not an upgrade.
FROSTED_LIST_QSS = """
QListWidget#dsList {
    background: rgba(255, 255, 255, 0.025);
    border: 1px solid rgba(255, 255, 255, 0.055);
    border-top: 1px solid rgba(255, 255, 255, 0.090);
    border-radius: 12px;
    outline: 0;
    padding: 4px;
}
QListWidget#dsList::item {
    background: transparent;
    border: none;
    border-left: 3px solid transparent;
    border-radius: 8px;
    color: #949ba4;
    padding: 6px 8px;
    margin: 1px 2px;
}
QListWidget#dsList::item:hover {
    background: rgba(255, 255, 255, 0.045);
    color: #dbdee1;
}
QListWidget#dsList::item:selected {
    background: rgba(34, 211, 238, 0.13);
    border-left: 3px solid #22d3ee;
    color: #ffffff;
}
QListWidget#dsList::item:selected:!active {
    background: rgba(255, 255, 255, 0.055);
    color: #c4c7cc;
}
QListWidget#dsList::item:disabled {
    background: transparent;
    border-left: 3px solid transparent;
    color: #80848e;
}
QLabel#dsCategory {
    color: #80848e;
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 1px;
    padding: 8px 10px 2px 10px;
    background: transparent;
}
"""


def list_qss() -> str:
    """The list sheet for the theme that is on screen right now."""
    from finet.ui import themes

    return FROSTED_LIST_QSS if themes.is_modern_theme() else DS_LIST_QSS


def style_list(widget) -> None:
    """Style ``widget`` and remember it, so a theme switch can restyle it."""
    try:
        widget.setProperty("dsGlassList", True)
        widget.setStyleSheet(list_qss())
    except RuntimeError:  # the widget is already gone
        pass


def refresh(app=None) -> None:
    """Re-apply the list sheet to every list already on screen.

    Called from ``themes.apply_theme``: without it, switching to Modern-like
    left every list wearing the opaque sheet it was built with, which is why the
    glass never appeared until the window was reopened.
    """
    from PyQt6.QtWidgets import QApplication

    application = app or QApplication.instance()
    if application is None or application.closingDown():
        return
    sheet = list_qss()
    for widget in application.allWidgets():
        try:
            if widget.property("dsGlassList"):
                widget.setStyleSheet(sheet)
        except RuntimeError:
            continue
