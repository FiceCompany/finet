"""Fi.Net's own icon set: hand-drawn inline SVG, rendered to Qt pixmaps.

The Modern-like shell deliberately does not borrow a stock icon font.  Every
glyph here is a small stroke drawing on a 24x24 grid with rounded caps, so the
whole navigation reads as one family — a mesh of nodes, an open square, a
broadcast wave — rather than a grab-bag of emoji or platform symbols.

Icons are colour-parameterised: the shell paints them in a neutral that reads
on the dark surfaces, and any view can ask for the same glyph in an accent.
"""
from __future__ import annotations

from PyQt6.QtCore import QByteArray, QRectF, Qt
from PyQt6.QtGui import QIcon, QImage, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer

#: Neutral that stays legible on every Modern-like surface step.
NEUTRAL = "#c9cede"
#: The Modern-like accent — the selected tab and active glyphs borrow it.
ACCENT = "#22d3ee"

_TEMPLATE = (
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' "
    "stroke='{c}' stroke-width='{w}' stroke-linecap='round' stroke-linejoin='round'>"
    "{body}</svg>"
)

#: name -> inner SVG.  Stroke-only unless a dot is meant to be solid.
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
    # A real gear: a toothed ring around a hub.  The previous glyph was a
    # circle with eight ticks, i.e. a sun, and it read as "brightness" rather
    # than "settings" in the tab bar.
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
    # Solid paper plane with a notch at the fold, the shape every messenger
    # converged on.  The old one was an open outline whose left edge ran
    # outside the round button.
    # Solid paper plane: nose, tail corner, the notch at the fold, wing tip.
    # The old glyph was an open outline whose corner ran outside the round
    # send button, which is why it looked skewed.
    # An up arrow in a circle: the shape every modern composer uses, and the
    # one the user asked for.  Drawn a little heavier than the tab glyphs so it
    # stays legible at 18 px on the cyan disc.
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

#: Tab translation key -> glyph, so the shell and the retranslate path agree.
TAB_ICON_BY_KEY = {
    "tab_t2t": "chat",
    "tab_bay": "bay",
    "tab_servers": "servers",
    "tab_fields": "fields",
    "tab_drop": "drop",
    "tab_local": "network",
    "tab_connections": "connections",
    "tab_network": "network",
    "tab_settings": "settings",
    "tab_profile_settings": "profile",
}


def pixmap(name: str, color: str = NEUTRAL, size: int = 20, stroke: float = 1.7) -> QPixmap:
    """Render one glyph to a transparent pixmap at ``size``."""
    body = ICONS.get(name) or ICONS["network"]
    svg = _TEMPLATE.format(c=color, w=stroke, body=body.format(c=color))
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    try:
        renderer.render(painter, QRectF(0, 0, size, size))
    finally:
        painter.end()
    return QPixmap.fromImage(image)


def icon(name: str, color: str = NEUTRAL, size: int = 20) -> QIcon:
    return QIcon(pixmap(name, color, size))