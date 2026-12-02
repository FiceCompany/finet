"""Application icon: the shipped catalogue, custom pictures, and applying them.

The icon is a per-account setting (like the interface font), but it is applied
to the whole application: every window, the taskbar entry and the tray icon.
The ``.exe`` file icon is compile-time and cannot change at runtime.
"""
from __future__ import annotations

import hashlib
import logging
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Tuple

from PyQt6.QtCore import QRectF, QSize, Qt
from PyQt6.QtGui import (
    QIcon,
    QImage,
    QPainter,
    QPainterPath,
    QPixmap,
)
from PyQt6.QtWidgets import QApplication, QWidget

from finet.core.config import APP_ICONS_DIR, ICONS_DIR

logger = logging.getLogger(__name__)

DEFAULT_ICON_TOKEN = "logo-icon.ico"

#: (token, display name).  ``logo-icon.ico`` is a real multi-size ICO; the
#: other ``.ico`` files in the folder are mislabelled JPEGs, so their PNG twins
#: are used instead.
_BUILTIN_ORDER: Tuple[Tuple[str, str], ...] = (
    ("logo-icon.ico", "Fi.Net"),
    ("logo-icon-blueretro.png", "Blue Retro"),
    ("logo-icon-clean.png", "Clean"),
    ("logo-icon-retro.png", "Retro"),
    ("logo-icon-oldtv.png", "Old TV"),
    ("logo-icon-new var. .png", "New Variant"),
    ("logo-icon-newblack.png", "New Black"),
)

_MAX_SOURCE_BYTES = 10 * 1024 * 1024
_MAX_SIDE = 256


def _prettify(stem: str) -> str:
    return " ".join(part.capitalize() for part in stem.replace("_", "-").split("-") if part) or stem


def _digest(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def icon_catalogue() -> List[Tuple[str, str, Path]]:
    """Every selectable icon as ``(token, name, path)``, de-duplicated."""
    entries: List[Tuple[str, str, Path]] = []
    seen: set[str] = set()
    for token, label in _BUILTIN_ORDER:
        path = ICONS_DIR / token
        if not path.is_file():
            continue
        digest = _digest(path)
        if digest and digest in seen:
            continue
        if digest:
            seen.add(digest)
        entries.append((token, label, path))
    try:
        custom_files = sorted(APP_ICONS_DIR.glob("custom-*"), key=lambda p: p.name.lower())
    except OSError:
        custom_files = []
    for path in custom_files:
        if not path.is_file():
            continue
        digest = _digest(path)
        if not digest or digest in seen:
            continue
        seen.add(digest)
        entries.append((f"custom:{path.name}", _prettify(path.stem), path))
    return entries


def icon_path(token: str) -> Optional[Path]:
    """Filesystem path for a stored token, or ``None`` when it no longer exists."""
    token = str(token or "").strip()
    if not token:
        return None
    if token.startswith("custom:"):
        name = token.split(":", 1)[1]
        if Path(name).name != name:
            return None
        candidate = APP_ICONS_DIR / name
        return candidate if candidate.is_file() else None
    if Path(token).name != token:
        return None
    candidate = ICONS_DIR / token
    return candidate if candidate.is_file() else None


#: Corner radius as a fraction of the tile side.  Kept below the logo's own
#: tile radius so clipping never bites into an icon's artwork.
_CORNER_RATIO = 0.18
_ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)


def _rounded_tile(image: QImage) -> QImage:
    """``image`` centre-cropped to a 256 px tile with rounded transparent corners."""
    side = _MAX_SIDE
    canvas = QImage(side, side, QImage.Format.Format_ARGB32_Premultiplied)
    canvas.fill(Qt.GlobalColor.transparent)
    if image.width() != side or image.height() != side:
        image = image.scaled(
            side,
            side,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
    left = max(0, (image.width() - side) // 2)
    top = max(0, (image.height() - side) // 2)
    image = image.copy(left, top, side, side)
    radius = side * _CORNER_RATIO
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, side, side), radius, radius)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.setClipPath(path)
    painter.drawImage(0, 0, image)
    painter.end()
    return canvas


def _rounded_pixmap(pixmap: QPixmap) -> QPixmap:
    side = min(pixmap.width(), pixmap.height())
    if side <= 0:
        return pixmap
    canvas = QPixmap(pixmap.size())
    canvas.fill(Qt.GlobalColor.transparent)
    path = QPainterPath()
    radius = side * _CORNER_RATIO
    path.addRoundedRect(
        QRectF(0, 0, pixmap.width(), pixmap.height()), radius, radius
    )
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, pixmap)
    painter.end()
    return canvas


@lru_cache(maxsize=64)
def _rounded_icon(path: str, mtime_ns: int) -> QIcon:
    source = QIcon(path)
    icon = QIcon()
    for size in _ICON_SIZES:
        pixmap = source.pixmap(QSize(size, size))
        if not pixmap.isNull():
            icon.addPixmap(_rounded_pixmap(pixmap))
    if icon.isNull():
        fallback = QPixmap(path)
        if not fallback.isNull():
            icon.addPixmap(_rounded_pixmap(fallback))
    return icon


def _load_path(path: Path, round_corners: bool) -> QIcon:
    if round_corners:
        try:
            mtime = path.stat().st_mtime_ns
        except OSError:
            mtime = 0
        icon = _rounded_icon(str(path), mtime)
        if not icon.isNull():
            return icon
    icon = QIcon(str(path))
    if not icon.isNull():
        return icon
    pixmap = QPixmap(str(path))
    return QIcon(pixmap) if not pixmap.isNull() else QIcon()


def load_icon(token: str = "") -> QIcon:
    """Load a token as a QIcon; empty or broken values fall back to the logo."""
    for candidate in (token, DEFAULT_ICON_TOKEN):
        path = icon_path(candidate)
        if path is None:
            continue
        icon = _load_path(path, round_corners=candidate != DEFAULT_ICON_TOKEN)
        if not icon.isNull():
            return icon
    return QIcon()


def apply_app_icon(app: QApplication, account) -> QIcon:
    """Set the account's icon on the application and on open top-level windows."""
    token = str(getattr(account, "app_icon", "") or "")
    icon = load_icon(token)
    if icon.isNull():
        logger.info("No application icon could be loaded for %r", token)
        return icon
    try:
        app.setWindowIcon(icon)
        skip = {
            Qt.WindowType.Popup,
            Qt.WindowType.ToolTip,
            Qt.WindowType.Menu,
            Qt.WindowType.SplashScreen,
        }
        for widget in app.topLevelWidgets():
            if not isinstance(widget, QWidget) or not widget.isWindow():
                continue
            if widget.windowType() in skip:
                continue
            widget.setWindowIcon(icon)
    except Exception as exc:  # noqa: BLE001 - an icon is never worth a crash
        logger.debug("Could not apply the application icon: %s", exc)
    return icon


def import_custom_icon(source: Path | str) -> str:
    """Copy a user-picked picture into ``APP_ICONS_DIR`` as a 256 px PNG."""
    source = Path(source)
    try:
        if source.stat().st_size > _MAX_SOURCE_BYTES:
            raise ValueError("icon file is too large")
    except OSError as exc:
        raise ValueError("icon file is unreadable") from exc
    image = QImage(str(source))
    if image.isNull():
        raise ValueError("the file is not a readable image")
    if image.width() > _MAX_SIDE or image.height() > _MAX_SIDE:
        image = image.scaled(
            _MAX_SIDE,
            _MAX_SIDE,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
    APP_ICONS_DIR.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()[:8]
    name = f"custom-{digest}.png"
    target = APP_ICONS_DIR / name
    tile = _rounded_tile(image)
    if not target.exists() and not tile.save(str(target), "PNG"):
        raise ValueError("the image could not be converted to PNG")
    return f"custom:{name}"
