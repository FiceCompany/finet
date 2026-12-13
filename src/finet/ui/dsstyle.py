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

DS_COLUMN = "#1e1f22"
DS_SIDEBAR = "#2b2d31"
DS_ROW = "#313338"
DS_HOVER = "#35373c"
DS_SELECTED = "#404249"
DS_TEXT = "#dbdee1"
DS_MUTED = "#949ba4"
DS_FAINT = "#80848e"
DS_ACCENT = "#22d3ee"
DS_GREEN = "#23a55a"
DS_RED = "#f23f43"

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
    if themes.is_chinatown_theme():
        # A lacquer plaque: a square with a softly carved corner, warm ink on
        # smoked chestnut when the account has no picture.
        return QIcon(ds_avatar(
            data_b64, name, size, shape="plaque",
            fill="#2B1B1D", ink="#F5EBE1",
        ))
    # Dark10's asks for a square tile with a softened corner, not a circle.
    shape = "tile" if themes.is_dark10_theme() else "circle"
    return QIcon(ds_avatar(data_b64, name, size, shape=shape))


def ds_avatar(
    data_b64: str,
    name: str = "",
    size: int = 32,
    circle: bool = True,
    shape: str = "",
    fill: str = DS_ROW,
    ink: str = DS_TEXT,
) -> QPixmap:
    """A shaped avatar: the uploaded picture, or an initial-letter tile.

    ``shape`` wins over ``circle`` when set: ``"circle"``, ``"squircle"``,
    ``"plaque"`` (Chinatown's softly carved square) or ``"tile"`` (the 3-4 px
    square used by Dark10's).
    """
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
        pixmap.fill(QColor(fill))
        painter = QPainter(pixmap)
        try:
            painter.setPen(QColor(ink))
            font = QFont()
            font.setPixelSize(max(11, int(size * 0.42)))
            font.setBold(True)
            painter.setFont(font)
            letter = (str(name or "").strip()[:1] or "#").upper()
            painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, letter)
        finally:
            painter.end()
    if shape == "tile":
        return _shape(pixmap, 0.09)
    if shape == "plaque":
        return _shape(pixmap, 0.22)
    if shape == "squircle":
        return ds_squircle(pixmap)
    if shape == "circle":
        return ds_circle(pixmap)
    return ds_circle(pixmap) if circle else ds_squircle(pixmap)


# ── frosted variant for Modern-like ──────────────────────────────────────────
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

# Chinatown's sidebar: the same furniture as the Discord column but carved from
# smoked chestnut.  The selected row is a warm amber wash with a solid bead on
# its left edge; quiet rows use the sand-bronze ink, and the category headings
# borrow the sakura accent so the column has two lights rather than one.
CHINATOWN_LIST_QSS = """
QListWidget#dsList {
    background-color: #231618;
    border: 1px solid #4A332D;
    border-radius: 10px;
    outline: 0;
    padding: 4px;
}
QListWidget#dsList::item {
    background: transparent;
    border: none;
    border-left: 3px solid transparent;
    border-radius: 7px;
    color: #A68E80;
    padding: 6px 8px;
    margin: 1px 2px;
}
QListWidget#dsList::item:hover {
    background: #2B1B1D;
    color: #F5EBE1;
}
QListWidget#dsList::item:selected {
    background: rgba(232, 155, 60, 0.16);
    border-left: 3px solid #E89B3C;
    color: #FFF7EE;
}
QListWidget#dsList::item:selected:!active {
    background: rgba(242, 166, 179, 0.10);
    color: #E8D4C2;
}
QListWidget#dsList::item:disabled {
    background: transparent;
    border-left: 3px solid transparent;
    color: #6F5A4F;
}
QListWidget#dsList QScrollBar:vertical { background: transparent; width: 10px; border: none; }
QListWidget#dsList QScrollBar::handle:vertical {
    background: #5A3B31; border-radius: 5px; min-height: 24px; margin: 1px;
}
QListWidget#dsList QScrollBar::handle:vertical:hover { background: #A66B3E; }
QListWidget#dsList QScrollBar::add-line, QListWidget#dsList QScrollBar::sub-line { height: 0; }
QLabel#dsCategory {
    color: #D98F9B;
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

    if themes.is_dark10_theme():
        # Dark10's draws the graphite column in the application sheet itself
        # (``QListWidget#dsList``), so the widget keeps no sheet of its own and
        # the application rules show through.
        return ""
    if themes.is_chinatown_theme():
        return CHINATOWN_LIST_QSS
    return FROSTED_LIST_QSS if themes.is_modern_theme() else DS_LIST_QSS


def style_list(widget) -> None:
    """Style ``widget`` and remember it, so a theme switch can restyle it."""
    try:
        widget.setProperty("dsGlassList", True)
        widget.setStyleSheet(list_qss())
    except RuntimeError:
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
