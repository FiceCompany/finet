"""Custom emoji packs: import, select and draw a user's own emoji set.

A pack is a plain ZIP of images named after the Unicode code points of the
emoji they replace (``1f600.png``, ``1f44d-1f3fb.png``, ``2764-fe0f.png``).
That convention is what every existing emoji pack on the internet uses, so
users can bring the set they already have rather than a Fi.Net-only format.

Two rules keep an imported archive from becoming an attack surface:

* an entry never decides where it is written — the file name is reduced to a
  suffix and the destination is a generated flat name inside the pack folder;
* a pack may not unpack to more than :data:`MAX_ARCHIVE_BYTES` or contain files
  above :data:`MAX_FILE_BYTES`, so a small ZIP cannot fill the disk.

Rendering keeps the stored message text untouched.  Only the HTML shown in a
``QTextBrowser`` is rewritten: the pack image is drawn when a matching emoji is
present, and the original character remains the fallback (and the clipboard
text) everywhere else.
"""
from __future__ import annotations

import html
import json
import re
import shutil
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PyQt6.QtCore import QPoint, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import (
    QFrame,
    QGridLayout,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from finet.storage.db import account_storage_dir
from finet.ui import themes

PACKS_DIRNAME = "emoji_packs"
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_FILES = 4000
IMAGE_SUFFIXES = frozenset({".png", ".gif", ".webp", ".jpg", ".jpeg", ".bmp", ".svg"})

DEFAULT_EMOJIS = (
    "😀", "😂", "😍", "🥳", "😎", "🤔", "😢", "😡",
    "👍", "👎", "❤️", "🔥", "🎉", "🙏", "👏", "💯",
)

_HEX_SEQUENCE = re.compile(r"^[0-9a-f]+(?:[-_][0-9a-f]+)*$", re.IGNORECASE)
_SAFE_ID = re.compile(r"^[0-9a-f]{6,32}$")

# A pack manifest is tiny, but it is read for every rendered line; one cached
# object per manifest version keeps a long chat from touching the disk at all.
_CACHE: Dict[str, Tuple[int, "EmojiPack"]] = {}


def _safe_pack_id(value: object) -> str:
    text = str(value or "").strip().lower()
    return text if _SAFE_ID.fullmatch(text) else ""


def pack_root(account: Any) -> Path:
    return account_storage_dir(account) / PACKS_DIRNAME


def _clean_name(value: object) -> str:
    text = "".join(
        ch for ch in str(value or "").replace("\x00", " ").strip()
        if ch.isprintable()
    )
    return text[:80] or "Emoji"


def emoji_for_name(stem: str) -> str:
    """The emoji a pack file name denotes, or ``""`` when it is not one.

    ``1f44d-1f3fb`` and ``1f44d_1f3fb`` are the same sequence; ``emoji-`` is a
    common prefix in distributed packs.  A file literally named ``👍.png`` is
    accepted too, because that is what a hand-made pack tends to look like.
    """
    raw = str(stem or "").strip()
    if not raw:
        return ""
    lowered = raw.lower()
    if lowered.startswith(("emoji_", "emoji-")):
        lowered = lowered[6:]
    if _HEX_SEQUENCE.fullmatch(lowered):
        parts = re.split(r"[-_]", lowered)
        chars: List[str] = []
        try:
            for part in parts:
                code = int(part, 16)
                if code <= 0 or code > 0x10FFFF:
                    return ""
                chars.append(chr(code))
        except ValueError:
            return ""
        text = "".join(chars)
        return text if text and all(ch.isprintable() for ch in text) else ""
    if not raw.isascii() and len(raw) <= 16:
        return raw
    return ""


class EmojiPack:
    """An installed pack whose images are drawn instead of emoji characters."""

    def __init__(self, pack_id: str, name: str, files: Dict[str, Path]) -> None:
        self.pack_id = pack_id
        self.name = name
        self.files = {
            str(emoji): Path(path)
            for emoji, path in files.items()
            if str(emoji) and Path(path).is_file()
        }
        keys = sorted(self.files, key=len, reverse=True)
        self._pattern = (
            re.compile("(" + "|".join(re.escape(key) for key in keys) + ")")
            if keys
            else None
        )

    def entries(self) -> List[Tuple[str, Path]]:
        return [(emoji, self.files[emoji]) for emoji in sorted(self.files)]

    def counts(self) -> int:
        return len(self.files)

    def render_escaped(self, safe_text: str) -> str:
        """Replace emoji in already-escaped text with pack images."""
        if self._pattern is None:
            return safe_text

        def swap(match: re.Match) -> str:
            emoji = match.group(1)
            path = self.files.get(emoji)
            if path is None:
                return emoji
            from PyQt6.QtCore import QUrl

            url = QUrl.fromLocalFile(str(path)).toString()
            return (
                f'<img src="{html.escape(url, quote=True)}" width="20" height="20" '
                f'alt="{html.escape(emoji, quote=True)}">'
            )

        return self._pattern.sub(swap, safe_text)


def _manifest_path(folder: Path) -> Path:
    return folder / "pack.json"


def _read_manifest(folder: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(_manifest_path(folder).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    files = data.get("files")
    if not isinstance(files, dict) or not files:
        return None
    return data


def list_packs(account: Any) -> List[Dict[str, Any]]:
    root = pack_root(account)
    try:
        folders = [p for p in root.iterdir() if p.is_dir() and _safe_pack_id(p.name)]
    except OSError:
        return []
    out: List[Dict[str, Any]] = []
    for folder in folders:
        data = _read_manifest(folder)
        if data is None:
            continue
        files = data.get("files") if isinstance(data.get("files"), dict) else {}
        out.append(
            {
                "id": folder.name,
                "name": _clean_name(data.get("name") or folder.name),
                "count": len(files),
            }
        )
    return sorted(out, key=lambda row: str(row.get("name") or "").casefold())


def load_active(account: Any) -> Optional[EmojiPack]:
    """The pack selected by ``account.emoji_pack``, or ``None`` for text emoji."""
    pack_id = _safe_pack_id(getattr(account, "emoji_pack", ""))
    if not pack_id:
        return None
    folder = pack_root(account) / pack_id
    manifest = _manifest_path(folder)
    try:
        stamp = manifest.stat().st_mtime_ns
    except OSError:
        return None
    key = str(manifest)
    cached = _CACHE.get(key)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    data = _read_manifest(folder)
    if data is None:
        _CACHE.pop(key, None)
        return None
    files: Dict[str, Path] = {}
    for emoji, name in (data.get("files") or {}).items():
        if not str(emoji) or not str(name):
            continue
        candidate = folder / Path(str(name)).name
        if candidate.is_file():
            files[str(emoji)] = candidate
    pack = EmojiPack(pack_id, _clean_name(data.get("name") or pack_id), files)
    if not pack.files:
        _CACHE.pop(key, None)
        return None
    _CACHE[key] = (stamp, pack)
    if len(_CACHE) > 8:
        for stale in sorted(_CACHE, key=lambda item: _CACHE[item][0])[:-8]:
            _CACHE.pop(stale, None)
    return pack


def render_for(account: Any, text: object) -> str:
    """HTML-safe text with the active pack's images substituted."""
    safe = html.escape(str(text or ""))
    pack = load_active(account)
    return pack.render_escaped(safe) if pack is not None else safe


def import_pack(account: Any, archive: str | Path) -> Dict[str, Any]:
    """Install a ZIP as a new pack and return ``{"id", "name", "count"}``."""
    source = Path(str(archive or ""))
    if not source.is_file():
        raise ValueError("emoji pack archive not found")
    root = pack_root(account)
    root.mkdir(parents=True, exist_ok=True)
    pack_id = uuid.uuid4().hex[:12]
    staging = root / f".import-{pack_id}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    files: Dict[str, str] = {}
    display = ""
    total = 0
    try:
        with zipfile.ZipFile(source) as archive_zip:
            infos = [info for info in archive_zip.infolist() if not info.is_dir()]
            if len(infos) > MAX_FILES:
                raise ValueError("emoji pack contains too many files")
            for info in infos:
                if Path(info.filename).name.lower() == "pack.json":
                    try:
                        meta = json.loads(archive_zip.read(info).decode("utf-8"))
                    except (KeyError, ValueError, UnicodeDecodeError):
                        meta = {}
                    if isinstance(meta, dict) and meta.get("name"):
                        display = _clean_name(meta.get("name"))
                    continue
                name = Path(info.filename).name
                suffix = Path(name).suffix.lower()
                if suffix not in IMAGE_SUFFIXES:
                    continue
                emoji = emoji_for_name(Path(name).stem)
                if not emoji or emoji in files:
                    continue
                size = int(info.file_size or 0)
                if size <= 0 or size > MAX_FILE_BYTES:
                    continue
                total += size
                if total > MAX_ARCHIVE_BYTES:
                    raise ValueError("emoji pack is too large")
                destination = staging / f"{len(files):05d}{suffix}"
                with archive_zip.open(info) as reader, destination.open("wb") as writer:
                    shutil.copyfileobj(reader, writer, 1024 * 1024)
                files[emoji] = destination.name
        if not files:
            raise ValueError("the archive has no emoji images")
        meta = {
            "name": display or _clean_name(source.stem),
            "files": files,
            "created_ts": time.time(),
        }
        _manifest_path(staging).write_text(
            json.dumps(meta, ensure_ascii=False), encoding="utf-8"
        )
        final = root / pack_id
        staging.rename(final)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return {"id": pack_id, "name": meta["name"], "count": len(files)}


def delete_pack(account: Any, pack_id: str) -> bool:
    safe = _safe_pack_id(pack_id)
    if not safe:
        return False
    folder = pack_root(account) / safe
    try:
        shutil.rmtree(folder)
    except OSError:
        return False
    key = str(_manifest_path(folder))
    _CACHE.pop(key, None)
    return True


class EmojiPicker(QFrame):
    """A small popup grid; a text emoji is the fallback when no pack is active."""

    picked = pyqtSignal(str)

    def __init__(self, pack: Optional[EmojiPack] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent, Qt.WindowType.Popup)
        self.setObjectName("emojiPicker")
        if themes.is_chinatown_theme():
            sheet = (
                "QFrame#emojiPicker { background: #231618; border: 1px solid #4A332D;"
                " border-radius: 10px; }"
                "QToolButton { border: none; border-radius: 6px; background: transparent; }"
                "QToolButton:hover { background: rgba(232, 155, 60, 0.16); }"
            )
        elif themes.is_dark10_theme():
            sheet = (
                "QFrame#emojiPicker { background: #232220; border: 1px solid #3A3937;"
                " border-radius: 4px; }"
                "QToolButton { border: none; border-radius: 3px; background: transparent; }"
                "QToolButton:hover { background: #32312F; }"
            )
        elif themes.is_dark_theme():
            sheet = (
                "QFrame#emojiPicker { background: #1b1e24; border: 1px solid #3a3f4a;"
                " border-radius: 8px; }"
                "QToolButton { border: none; border-radius: 5px; background: transparent; }"
                "QToolButton:hover { background: rgba(255,255,255,0.10); }"
            )
        else:
            # Paper-canvas themes: a light popup with a hairline and flat hover.
            sheet = (
                "QFrame#emojiPicker { background: #FFFFFF; border: 1px solid #CCCCCC;"
                " border-radius: 4px; }"
                "QToolButton { border: none; border-radius: 3px; background: transparent; }"
                "QToolButton:hover { background: #F5F5F5; }"
            )
        self.setStyleSheet(sheet)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        grid_host = QWidget()
        grid = QGridLayout(grid_host)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(2)
        entries: List[Tuple[str, Optional[Path]]] = (
            pack.entries() if pack is not None else [(emoji, None) for emoji in DEFAULT_EMOJIS]
        )
        columns = 8
        for index, (emoji, path) in enumerate(entries):
            button = QToolButton(self)
            button.setAutoRaise(True)
            button.setFixedSize(34, 34)
            button.setToolTip(emoji)
            if path is not None:
                button.setIcon(QIcon(str(path)))
                button.setIconSize(QSize(24, 24))
            else:
                button.setText(emoji)
                button.setStyleSheet("font-size: 20px;")
            button.clicked.connect(lambda _checked=False, e=emoji: self._choose(e))
            grid.addWidget(button, index // columns, index % columns)
        scroll.setWidget(grid_host)
        outer.addWidget(scroll)
        self._scroll = scroll

    def _choose(self, emoji: str) -> None:
        self.picked.emit(str(emoji))
        self.close()

    def show_above(self, anchor: QWidget) -> None:
        rows = max(1, (self._scroll.widget().layout().count() + 7) // 8)  # type: ignore[union-attr]
        width = 8 * 36 + 16
        height = min(320, rows * 36 + 16)
        self.resize(width, height)
        position = anchor.mapToGlobal(QPoint(0, 0))
        self.move(position.x(), position.y() - self.height() - 6)
        self.show()
        self.raise_()
        self.setFocus()


def install_picker(composer: Any, account: Any, line_edit: Any) -> None:
    """Wire a composer's ``emoji`` action to a picker that inserts into its line."""
    button = composer.action("emoji")
    if button is None:
        return

    def show_picker() -> None:
        picker = EmojiPicker(load_active(account), composer.window())
        picker.picked.connect(lambda emoji: (line_edit.insert(emoji), line_edit.setFocus()))
        composer._emoji_picker = picker  # type: ignore[attr-defined]
        picker.show_above(button)

    button.clicked.connect(show_picker)
