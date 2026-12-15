"""Optional attachment compression helpers for photos, videos, and large files."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Tuple

from finet.core.config import TEMP_DIR

_PHOTO_MAX_SIDE = 1600
_PHOTO_QUALITY = 82
_LARGE_COMPRESS_THRESHOLD = 4 * 1024 * 1024


def _staging_path(stem: str, suffix: str) -> Path:
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    safe_stem = "".join(ch for ch in str(stem or "compressed") if ch.isalnum() or ch in ("-", "_"))[:48] or "compressed"
    fd, tmp = tempfile.mkstemp(prefix=f"cmp-{safe_stem}-", suffix=suffix, dir=str(TEMP_DIR))
    try:
        import os
        os.close(fd)
    except OSError:
        pass
    return Path(tmp)


def compress_photo(src: Path, max_side: int = _PHOTO_MAX_SIDE, quality: int = _PHOTO_QUALITY) -> Path:
    """Downscale and re-encode an image cleanly if that reduces byte size."""
    src = Path(src)
    if not src.is_file():
        return src
    try:
        orig_size = src.stat().st_size
    except OSError:
        return src
    try:
        from PIL import Image, ImageOps
    except Exception:
        try:
            from PyQt6.QtCore import Qt
            from PyQt6.QtGui import QImage

            img = QImage(str(src))
            if img.isNull():
                return src
            if max(img.width(), img.height()) > max_side:
                img = img.scaled(
                    max_side,
                    max_side,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            out = _staging_path(src.stem, ".jpg")
            if img.save(str(out), "JPEG", quality) and out.stat().st_size < orig_size:
                return out
            out.unlink(missing_ok=True)
        except Exception:
            pass
        return src

    out = _staging_path(src.stem, ".jpg")
    try:
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            if max(im.size) > max_side:
                im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            im.save(out, format="JPEG", quality=quality, optimize=True)
        if out.is_file() and 0 < out.stat().st_size < orig_size:
            return out
        out.unlink(missing_ok=True)
    except Exception:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
    return src


def compress_video(src: Path) -> Tuple[Path, str]:
    """Transcode a video with ``ffmpeg`` if present and smaller; else fall back cleanly."""
    src = Path(src)
    if not src.is_file():
        return src, "missing"
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return src, "no-ffmpeg"
    try:
        orig_size = src.stat().st_size
    except OSError:
        return src, "stat-error"
    out = _staging_path(src.stem, ".mp4")
    try:
        res = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-i",
                str(src),
                "-vf",
                "scale='min(1280,iw)':-2",
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-crf",
                "28",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                "-movflags",
                "+faststart",
                str(out),
            ],
            capture_output=True,
            timeout=180,
            check=False,
        )
        if res.returncode == 0 and out.is_file() and 0 < out.stat().st_size < orig_size:
            return out, "compressed"
    except Exception:
        pass
    try:
        out.unlink(missing_ok=True)
    except OSError:
        pass
    return src, "kept-original"


def compress_large_file(src: Path) -> Path:
    """Stream-compress a file into a ZIP archive in 1 MB chunks, kept only if smaller."""
    src = Path(src)
    if not src.is_file():
        return src
    try:
        orig_size = src.stat().st_size
    except OSError:
        return src
    if orig_size <= 0 or src.suffix.lower() in (".zip", ".7z", ".rar", ".gz", ".xz", ".bz2", ".zst"):
        return src
    out = _staging_path(src.name, ".zip")
    try:
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
            with src.open("rb") as reader, zf.open(src.name, "w") as writer:
                while chunk := reader.read(1024 * 1024):
                    writer.write(chunk)
        if out.is_file() and 0 < out.stat().st_size < orig_size:
            return out
        out.unlink(missing_ok=True)
    except Exception:
        try:
            out.unlink(missing_ok=True)
        except OSError:
            pass
    return src


def compress_attachment(src: Path, *, is_photo: bool = False, is_video: bool = False) -> Tuple[Path, bool]:
    """Compress an attachment according to its media kind; returns ``(path, changed)``."""
    src = Path(src)
    if is_photo:
        out = compress_photo(src)
        return out, out != src
    if is_video:
        out, reason = compress_video(src)
        if out != src:
            return out, True
        if src.stat().st_size >= _LARGE_COMPRESS_THRESHOLD and reason != "compressed":
            zipped = compress_large_file(src)
            return zipped, zipped != src
        return src, False
    out = compress_large_file(src)
    return out, out != src
