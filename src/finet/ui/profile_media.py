"""Avatar and banner image processing for profile settings.

Pictures live in the account as base64 JPEG strings; the whole ``.fdbt`` file
is AES-encrypted, so no separate encryption layer is needed here.  Both
pictures are cropped to a fixed aspect ratio before encoding: the avatar is
always a true square, and the banner is always the 3:1 strip shown above it.
"""
from __future__ import annotations

import base64

from PyQt6.QtCore import QBuffer, QIODevice, QRect, Qt
from PyQt6.QtGui import QImage, QPainter, QPixmap

AVATAR_SIZE = 144
BANNER_WIDTH = 512
BANNER_HEIGHT = 171
JPEG_QUALITY = 82

IMAGE_FILTER = "Images (*.png *.jpg *.jpeg *.webp *.bmp)"


def load_image(path: str) -> QImage:
    image = QImage(path)
    if image.isNull():
        raise ValueError(path)
    return image


def crop_to_aspect(image: QImage, width: int, height: int) -> QImage:
    """Centre-crop to ``width:height``, then scale, without stretching."""
    if image.isNull() or width <= 0 or height <= 0:
        return QImage()
    source_w, source_h = image.width(), image.height()
    target_ratio = width / height
    source_ratio = source_w / source_h
    if source_ratio > target_ratio:
        crop_w = max(1, int(round(source_h * target_ratio)))
        rect = QRect((source_w - crop_w) // 2, 0, crop_w, source_h)
    else:
        crop_h = max(1, int(round(source_w / target_ratio)))
        rect = QRect(0, (source_h - crop_h) // 2, source_w, crop_h)
    return image.copy(rect).scaled(
        width,
        height,
        Qt.AspectRatioMode.IgnoreAspectRatio,
        Qt.TransformationMode.SmoothTransformation,
    )


def _encode_jpeg(image: QImage, width: int, height: int) -> str:
    if image.isNull():
        return ""
    cropped = crop_to_aspect(image, width, height)
    # JPEG has no alpha; paint onto white so transparent PNGs do not turn black.
    canvas = QImage(width, height, QImage.Format.Format_RGB32)
    canvas.fill(Qt.GlobalColor.white)
    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    painter.drawImage(0, 0, cropped)
    painter.end()
    buffer = QBuffer()
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not canvas.save(buffer, "JPEG", JPEG_QUALITY):
        return ""
    return base64.b64encode(bytes(buffer.data())).decode("ascii")


def encode_avatar(image: QImage) -> str:
    return _encode_jpeg(image, AVATAR_SIZE, AVATAR_SIZE)


def encode_banner(image: QImage) -> str:
    return _encode_jpeg(image, BANNER_WIDTH, BANNER_HEIGHT)


def avatar_from_file(path: str) -> str:
    return encode_avatar(load_image(path))


def banner_from_file(path: str) -> str:
    return encode_banner(load_image(path))


def decode_image(data: str) -> QImage:
    if not data:
        return QImage()
    try:
        raw = base64.b64decode(str(data), validate=False)
        image = QImage()
        if not image.loadFromData(raw):
            return QImage()
        return image
    except Exception:
        return QImage()


def decode_pixmap(data: str) -> QPixmap:
    image = decode_image(data)
    return QPixmap.fromImage(image) if not image.isNull() else QPixmap()
