"""Fi.Net's own icon set: hand-drawn inline SVG, rendered to Qt pixmaps.

The Modern-like shell deliberately does not borrow a stock icon font.  Every
glyph here is a small stroke drawing on a 24x24 grid with rounded caps, so the
whole navigation reads as one family — a mesh of nodes, an open square, a
broadcast wave — rather than a grab-bag of emoji or platform symbols.

Dark10's asks for the heavier qTox look instead: solid white silhouettes with
no outline at all.  ``SOLID_ICONS`` is that second family, drawn on the same
grid so both sets line up in a tab bar, but filled rather than stroked.

Icons are colour-parameterised: the shell paints them in a neutral that reads
on the dark surfaces, and any view can ask for the same glyph in an accent.
"""
from __future__ import annotations

from PyQt6.QtCore import QByteArray, QRectF, Qt
from PyQt6.QtGui import QIcon, QImage, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer

NEUTRAL = "#c9cede"
ACCENT = "#22d3ee"

_TEMPLATE = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' "
    "stroke='{c}' stroke-width='{w}' stroke-linecap='round' stroke-linejoin='round'>"
    "{body}</svg>"
)

ICONS = {
    "chat": (
        "<path d='M4 6a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H9l-5 4z'/>"
        "<path d='M8.5 9.5h7M8.5 12.5h4'/>"
    ),
    "bay": (
        "<circle cx='12' cy='12' r='1.6' fill='{c}' stroke='none'/>"
        "<path d='M8.6 8.6a4.8 4.8 0 0 0 0 6.8M15.4 8.6a4.8 4.8 0 0 1 0 6.8'/>"
        "<path d='M6 6a8.5 8.5 0 0 0 0 12M18 6a8.5 8.5 0 0 1 0 12'/>"
    ),
    "servers": (
        "<rect x='4' y='4' width='16' height='7' rx='2'/>"
        "<rect x='4' y='13' width='16' height='7' rx='2'/>"
        "<path d='M7.5 7.5h.01M7.5 16.5h.01'/>"
    ),
    "fields": (
        "<rect x='4' y='4' width='16' height='16' rx='3'/>"
        "<circle cx='9' cy='12' r='1.1' fill='{c}' stroke='none'/>"
        "<circle cx='12' cy='12' r='1.1' fill='{c}' stroke='none'/>"
        "<circle cx='15' cy='12' r='1.1' fill='{c}' stroke='none'/>"
    ),
    "drop": (
        "<path d='M12 4v9M8.5 9.5 12 13l3.5-3.5'/>"
        "<path d='M4 14v3a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-3'/>"
    ),
    "connections": (
        "<path d='M9.5 14.5l5-5'/>"
        "<path d='M11 6.5 12.5 5a3.8 3.8 0 0 1 5.4 5.4L16.5 12'/>"
        "<path d='M13 17.5 11.5 19a3.8 3.8 0 0 1-5.4-5.4L7.5 12'/>"
    ),
    "network": (
        "<circle cx='5.5' cy='6' r='2'/>"
        "<circle cx='18.5' cy='6' r='2'/>"
        "<circle cx='12' cy='18' r='2'/>"
        "<path d='M7.5 6h9M6.5 7.8l4 8.4M17.5 7.8l-4 8.4'/>"
    ),
    "settings": (
        "<path d='M19.1 14.6a1.7 1.7 0 0 0 .34 1.87l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06"
        "a1.7 1.7 0 0 0-1.87-.34 1.7 1.7 0 0 0-1.03 1.56V21a2 2 0 1 1-4 0v-.1"
        "a1.7 1.7 0 0 0-1.1-1.55 1.7 1.7 0 0 0-1.87.34l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06"
        "a1.7 1.7 0 0 0 .34-1.87 1.7 1.7 0 0 0-1.56-1.03H3a2 2 0 1 1 0-4h.1"
        "a1.7 1.7 0 0 0 1.55-1.1 1.7 1.7 0 0 0-.34-1.87l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06"
        "a1.7 1.7 0 0 0 1.87.34H9a1.7 1.7 0 0 0 1.03-1.56V3a2 2 0 1 1 4 0v.1"
        "a1.7 1.7 0 0 0 1.03 1.56 1.7 1.7 0 0 0 1.87-.34l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06"
        "a1.7 1.7 0 0 0-.34 1.87V9a1.7 1.7 0 0 0 1.56 1.03H21a2 2 0 1 1 0 4h-.1"
        "a1.7 1.7 0 0 0-1.56 1.03z'/>"
        "<circle cx='12' cy='12' r='2.9'/>"
    ),
    "profile": (
        "<circle cx='12' cy='8' r='3.4'/>"
        "<path d='M5 20a7 7 0 0 1 14 0'/>"
    ),
    "send": (
        "<path d='M12 19.2V5.4' stroke-width='2.1'/>"
        "<path d='M5.9 11.3 12 5.2l6.1 6.1' stroke-width='2.1'/>"
    ),
    "search": "<circle cx='10.5' cy='10.5' r='5.5'/><path d='M14.5 14.5 20 20'/>",
    "refresh": "<path d='M19 12a7 7 0 1 1-2.05-4.95'/><path d='M19 4v4h-4'/>",
    "plus": "<path d='M12 5v14M5 12h14'/>",
    "hash": "<path d='M9 4 7 20M17 4l-2 16M4 9h17M3 15h17'/>",
    "voice": (
        "<path d='M4 10v4h3l4 4V6l-4 4z'/>"
        "<path d='M14.5 9.5a3.5 3.5 0 0 1 0 5M17 7a7 7 0 0 1 0 10'/>"
    ),
    # ── composer actions ────────────────────────────────────────────────────
    "paperclip": (
        "<path d='M20 11.5 12 19.5a4.6 4.6 0 0 1-6.5-6.5l7.5-7.5a3.1 3.1 0 0 1 4.4 4.4"
        "l-7.6 7.6a1.6 1.6 0 0 1-2.3-2.3l6.9-6.9'/>"
    ),
    "image": (
        "<rect x='3.5' y='5' width='17' height='14' rx='2.5'/>"
        "<circle cx='9' cy='10' r='1.4'/>"
        "<path d='M4.5 17.5 10 12l4 4 2.5-2.5 3 3'/>"
    ),
    "video": (
        "<rect x='3.5' y='6.5' width='12' height='11' rx='2.5'/>"
        "<path d='M15.5 11l4.5-2.5v7L15.5 13z'/>"
    ),
    "gif": (
        "<rect x='2.8' y='5.4' width='18.4' height='13.2' rx='3.2' stroke-width='1.4'/>"
        "<path d='M8.9 10.1A2.7 2.7 0 1 0 8.9 14.3V12.5H7.7' stroke-width='2'/>"
        "<path d='M11.7 9.8v4.5' stroke-width='2'/>"
        "<path d='M14.5 14.3V9.8h3.3M14.5 12.2h2.6' stroke-width='2'/>"
    ),
    "smile": (
        "<circle cx='12' cy='12' r='8'/>"
        "<path d='M8.8 14a4 4 0 0 0 6.4 0'/>"
        "<path d='M9.3 9.8h.01M14.7 9.8h.01'/>"
    ),
    "phone": (
        "<path d='M7.5 4.5 10 8l-1.7 2.2a8.5 8.5 0 0 0 5.5 5.5L16 14l3.5 2.5-1.4 2.4a2 2 0 0 1-2 .9"
        "A14.5 14.5 0 0 1 4.2 7.9a2 2 0 0 1 .9-2z'/>"
    ),
    "phone_off": (
        "<path d='M10.5 6.8 10 8l-1.7 2.2a8.5 8.5 0 0 0 5.5 5.5L16 14l3.5 2.5-1.4 2.4a2 2 0 0 1-2 .9"
        "A14.5 14.5 0 0 1 4.2 7.9a2 2 0 0 1 .9-2l2-1.1'/>"
        "<path d='M3.5 3.5l17 17'/>"
    ),
    "mic": (
        "<rect x='9' y='3.5' width='6' height='10.5' rx='3'/>"
        "<path d='M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3M8.5 21h7'/>"
    ),
    "mic_off": (
        "<path d='M9.5 9.5v1.5a2.5 2.5 0 0 0 4.3 1.7M15 11V6.5a3 3 0 0 0-5.4-1.8'/>"
        "<path d='M5.5 11.5a6.5 6.5 0 0 0 10.6 5M18.5 11.5a6.5 6.5 0 0 1-.6 2.7M12 18v3M8.5 21h7'/>"
        "<path d='M3.5 3.5l17 17'/>"
    ),
    "headset_off": (
        "<path d='M4 13v3a2 2 0 0 0 2 2h1.5v-5.5H4zm12.5 0v5.5H18a2 2 0 0 0 2-2v-3h-3.5z'/>"
        "<path d='M4 13a8 8 0 0 1 13.7-5.6M19.8 11.5c.1.5.2 1 .2 1.5'/>"
        "<path d='M3.5 3.5l17 17'/>"
    ),
    "screen": (
        "<rect x='3' y='4.5' width='18' height='12' rx='2'/>"
        "<path d='M8.5 20h7M12 16.5V20'/>"
    ),
    "bell": (
        "<path d='M18 8a6 6 0 0 0-12 0c0 7-3 8.5-3 8.5h18s-3-1.5-3-8.5'/>"
        "<path d='M13.7 20a2 2 0 0 1-3.4 0'/>"
    ),
    "activity": "<path d='M3 12h4l2.5-6 4 12 2.5-6h5'/>",
}

TAB_ICON_BY_KEY = {
    "tab_t2t": "chat",
    "tab_bay": "bay",
    "tab_servers": "servers",
    "tab_fields": "fields",
    "tab_drop": "drop",
    "tab_connections": "connections",
    "tab_network": "network",
    "tab_settings": "settings",
    "tab_profile_settings": "profile",
}

#: Dark10's navigation glyphs.  Each one is a filled silhouette in the spirit
#: of qTox's white sidebar icons: a contact bust, a group, file-transfer
#: arrows, a gear, and so on.  The cut-outs (server slots, document lines,
#: a profile card) are real holes in the shape, not a second ink colour.
_SOLID_TEMPLATE = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='{c}' "
    "stroke='none'>{body}</svg>"
)

SOLID_ICONS = {
    "contact": (
        "<circle cx='12' cy='7.1' r='4.3'/>"
        "<path d='M12 11.2c-5.3 0-9.1 3.8-9.1 8.3 0 .7.6 1.2 1.2 1.2h15.8"
        "c.7 0 1.2-.5 1.2-1.2 0-4.5-3.8-8.3-9.1-8.3z'/>"
    ),
    "group": (
        "<circle cx='4.9' cy='10.1' r='2.5'/>"
        "<circle cx='19.1' cy='10.1' r='2.5'/>"
        "<path d='M4.9 12.4c-2.9 0-4.9 2.3-4.9 5.2 0 .6.5 1.1 1.1 1.1h5.7"
        "c-.3-.7-.4-1.5-.4-2.3 0-1.5.5-2.8 1.3-3.9-.9-.1-1.8-.1-2.8-.1z'/>"
        "<path d='M19.1 12.4c2.9 0 4.9 2.3 4.9 5.2 0 .6-.5 1.1-1.1 1.1h-5.7"
        "c.3-.7.4-1.5.4-2.3 0-1.5-.5-2.8-1.3-3.9.9-.1 1.8-.1 2.8-.1z'/>"
        "<circle cx='12' cy='8.9' r='3.7'/>"
        "<path d='M12 12.4c-4.6 0-7.8 3.3-7.8 7.1 0 .7.5 1.2 1.2 1.2h13.2"
        "c.7 0 1.2-.5 1.2-1.2 0-3.8-3.2-7.1-7.8-7.1z'/>"
    ),
    "servers": (
        "<path fill-rule='evenodd' d='M5.2 3.2h13.6a2.6 2.6 0 0 1 2.6 2.6v2.4"
        "a2.6 2.6 0 0 1-2.6 2.6H5.2a2.6 2.6 0 0 1-2.6-2.6V5.8a2.6 2.6 0 0 1 "
        "2.6-2.6zm1.7 2.2a1.15 1.15 0 1 0 0 2.3 1.15 1.15 0 0 0 0-2.3z'/>"
        "<path fill-rule='evenodd' d='M5.2 13.2h13.6a2.6 2.6 0 0 1 2.6 2.6v2.4"
        "a2.6 2.6 0 0 1-2.6 2.6H5.2a2.6 2.6 0 0 1-2.6-2.6v-2.4a2.6 2.6 0 0 1 "
        "2.6-2.6zm1.7 2.2a1.15 1.15 0 1 0 0 2.3 1.15 1.15 0 0 0 0-2.3z'/>"
    ),
    "fields": (
        "<rect x='9' y='1.4' width='6' height='3.6' rx='1.6'/>"
        "<path fill-rule='evenodd' d='M6.3 3.1h11.4A2.3 2.3 0 0 1 20 5.4v14.2"
        "a2.3 2.3 0 0 1-2.3 2.3H6.3A2.3 2.3 0 0 1 4 19.6V5.4a2.3 2.3 0 0 1 "
        "2.3-2.3zm1.5 5.1v1.9h8.4V8.2zm0 4v1.9h8.4v-1.9zm0 4v1.9h5.7v-1.9z'/>"
    ),
    "transfer": (
        "<path d='M8.2 2.9 12.5 7.8h-2.3v8.1H6.1V7.8H3.9z'/>"
        "<path d='M15.8 21.1 11.5 16.2h2.3V8.1h4.1v8.1h2.2z'/>"
    ),
    "plug": (
        "<rect x='7.8' y='2' width='2.8' height='5.6' rx='1.2'/>"
        "<rect x='13.4' y='2' width='2.8' height='5.6' rx='1.2'/>"
        "<path d='M7.2 7.4h9.6a2.4 2.4 0 0 1 2.4 2.4v1.3a5.2 5.2 0 0 1-3.8 5V21"
        "h-6.8v-4.9a5.2 5.2 0 0 1-3.8-5V9.8a2.4 2.4 0 0 1 2.4-2.4z'/>"
    ),
    "wifi": (
        "<path d='M1 9l2 2c4.97-4.97 13.03-4.97 18 0l2-2C16.93 2.93 7.08 2.93 "
        "1 9zm8 8l3 3 3-3a4.237 4.237 0 0 0-6 0zm-4-4l2 2a7.074 7.074 0 0 1 "
        "10 0l2-2C15.14 9.14 8.87 9.14 5 13z'/>"
    ),
    "settings": (
        "<path fill-rule='evenodd' stroke='{c}' stroke-width='1.1' "
        "stroke-linejoin='round' d='"
        "M18.63 10.47L22.99 10.46A11.1 11.1 0 0 1 22.99 13.54L18.63 13.53"
        "A6.8 6.8 0 0 1 17.77 15.60L20.86 18.68A11.1 11.1 0 0 1 18.68 20.86"
        "L15.60 17.77A6.8 6.8 0 0 1 13.53 18.63L13.54 22.99"
        "A11.1 11.1 0 0 1 10.46 22.99L10.47 18.63A6.8 6.8 0 0 1 8.40 17.77"
        "L5.32 20.86A11.1 11.1 0 0 1 3.14 18.68L6.23 15.60"
        "A6.8 6.8 0 0 1 5.37 13.53L1.01 13.54A11.1 11.1 0 0 1 1.01 10.46"
        "L5.37 10.47A6.8 6.8 0 0 1 6.23 8.40L3.14 5.32"
        "A11.1 11.1 0 0 1 5.32 3.14L8.40 6.23A6.8 6.8 0 0 1 10.47 5.37"
        "L10.46 1.01A11.1 11.1 0 0 1 13.54 1.01L13.53 5.37"
        "A6.8 6.8 0 0 1 15.60 6.23L18.68 3.14A11.1 11.1 0 0 1 20.86 5.32"
        "L17.77 8.40A6.8 6.8 0 0 1 18.63 10.47Z"
        "M14.80 12A2.8 2.8 0 1 0 9.20 12A2.8 2.8 0 1 0 14.80 12Z'/>"
    ),
    "profile": (
        "<path fill-rule='evenodd' d='M5 3h14a2.5 2.5 0 0 1 2.5 2.5v13A2.5 2.5 "
        "0 0 1 19 21H5a2.5 2.5 0 0 1-2.5-2.5v-13A2.5 2.5 0 0 1 5 3zm7 3.3"
        "a2.9 2.9 0 1 0 0 5.8 2.9 2.9 0 0 0 0-5.8zm0 7c-3.1 0-5.3 1.6-5.3 "
        "3.6 0 .5.4.9.9.9h8.8c.5 0 .9-.4.9-.9 0-2-2.2-3.6-5.3-3.6z'/>"
    ),
    # Attachment actions get their own solid silhouettes so the Dark10's
    # composer reads as one family with the sidebar, not a borrowed glyph set.
    "paperclip": (
        "<path fill='none' stroke='{c}' stroke-width='2.5' stroke-linecap='round' "
        "stroke-linejoin='round' d='M19.6 11.4l-7.8 7.8a4.7 4.7 0 0 1-6.6-6.7"
        "l8.4-8.4a3.1 3.1 0 1 1 4.4 4.4l-8.3 8.3a1.6 1.6 0 0 1-2.3-2.3"
        "l7.4-7.4'/>"
    ),
    "image": (
        "<path fill-rule='evenodd' d='M5.5 3.5h13A2.5 2.5 0 0 1 21 6v12"
        "a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 18V6a2.5 2.5 0 0 1 "
        "2.5-2.5zm3.6 3.7a1.8 1.8 0 1 0 0 3.6 1.8 1.8 0 0 0 0-3.6z"
        "M4.2 17.3l4.4-4.4 3.4 3.4 2.9-2.9 4.9 4.9v.2c0 .5-.4.9-.9.9H5.1"
        "a.9.9 0 0 1-.9-.9z'/>"
    ),
    "video": (
        "<rect x='2.6' y='6.1' width='13.3' height='11.8' rx='2.6'/>"
        "<path d='M16.7 10.7l4.7-2.7v8l-4.7-2.7z'/>"
    ),
    "gif": (
        "<path fill-rule='evenodd' d='M5.4 4.2h13.2A2.4 2.4 0 0 1 21 6.6v10.8"
        "a2.4 2.4 0 0 1-2.4 2.4H5.4A2.4 2.4 0 0 1 3 17.4V6.6a2.4 2.4 0 0 1 "
        "2.4-2.4zm5.5 4.5v6.6l5.5-3.3z'/>"
    ),
    "smile": (
        "<path fill-rule='evenodd' d='M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18z"
        "M8.6 8.6a1.15 1.15 0 1 0 0 2.3 1.15 1.15 0 0 0 0-2.3z"
        "M15.4 8.6a1.15 1.15 0 1 0 0 2.3 1.15 1.15 0 0 0 0-2.3z"
        "M7.7 13.9c.4 2.1 2.1 3.6 4.3 3.6s3.9-1.5 4.3-3.6c-1.2.9-2.7 1.4"
        "-4.3 1.4s-3.1-.5-4.3-1.4z'/>"
    ),
    "mic": (
        "<rect x='8.4' y='2.3' width='7.2' height='11.3' rx='3.6'/>"
        "<path fill='none' stroke='{c}' stroke-width='2.2' stroke-linecap='round' "
        "d='M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3M8.5 21h7'/>"
    ),
    "phone": (
        "<path stroke='{c}' stroke-width='.9' stroke-linejoin='round' d='"
        "M7.5 4.5 10 8l-1.7 2.2a8.5 8.5 0 0 0 5.5 5.5L16 14l3.5 2.5"
        "-1.4 2.4a2 2 0 0 1-2 .9A14.5 14.5 0 0 1 4.2 7.9a2 2 0 0 1 .9-2z'/>"
    ),
}

DARK10_TAB_ICON_BY_KEY = {
    "tab_t2t": "contact",
    "tab_bay": "group",
    "tab_servers": "servers",
    "tab_fields": "fields",
    "tab_drop": "transfer",
    "tab_connections": "plug",
    "tab_network": "wifi",
    "tab_settings": "settings",
    "tab_profile_settings": "profile",
}


def _render(svg: str, size: int) -> QPixmap:
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        renderer.render(painter, QRectF(0, 0, size, size))
    finally:
        painter.end()
    return QPixmap.fromImage(image)


def pixmap(name: str, color: str = NEUTRAL, size: int = 20, stroke: float = 1.7) -> QPixmap:
    """Render one stroke glyph to a transparent pixmap at ``size``."""
    body = ICONS.get(name) or ICONS["network"]
    svg = _TEMPLATE.format(c=color, w=stroke, body=body.format(c=color))
    return _render(svg, size)


def icon(name: str, color: str = NEUTRAL, size: int = 20) -> QIcon:
    return QIcon(pixmap(name, color, size))


def solid_pixmap(name: str, color: str = NEUTRAL, size: int = 20) -> QPixmap:
    """Render one filled qTox-style silhouette at ``size``."""
    body = SOLID_ICONS.get(name) or SOLID_ICONS["contact"]
    return _render(_SOLID_TEMPLATE.format(c=color, body=body.format(c=color)), size)


def solid_icon(name: str, color: str = NEUTRAL, size: int = 20) -> QIcon:
    return QIcon(solid_pixmap(name, color, size))
