"""Sound files: defaults, duration checks and user-added copies.

Kept free of Qt so the settings dialog can validate a file before any player is
involved, and so the limits are testable without an audio device.
"""
from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path
from typing import Iterable

logger = logging.getLogger(__name__)

#: Formats offered in the pickers and accepted from the file dialog.
AUDIO_SUFFIXES = frozenset({".ogg", ".wav", ".mp3", ".flac", ".m4a", ".opus"})

DEFAULT_NOTIFY_SOUND = "reg-notif-sound.ogg"
DEFAULT_CALL_SOUND = "reg-call-sound.ogg"
#: Fixed, non-configurable tone played while an outgoing call rings.
RINGBACK_SOUND = "ringback.wav"

NOTIFY_LIMIT_SECONDS = 2.0
CALL_LIMIT_SECONDS = 13.0


def audio_duration_seconds(path: Path | str) -> float:
    """Length of an audio file in seconds, or ``0.0`` when it cannot be read."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == ".wav":
        try:
            import wave

            with wave.open(str(path), "rb") as handle:
                rate = handle.getframerate() or 0
                if rate:
                    return handle.getnframes() / float(rate)
        except Exception:
            pass
    try:
        import av

        with av.open(str(path)) as container:
            if container.duration:
                return container.duration / 1_000_000
            for stream in container.streams.audio:
                if stream.duration and stream.time_base:
                    return float(stream.duration * stream.time_base)
    except Exception as exc:  # noqa: BLE001 - a bad file is a normal answer
        logger.debug("Could not read the duration of %s: %s", path, exc)
    return 0.0


def validate_sound(path: Path | str, limit: float) -> tuple[bool, str]:
    """Whether ``path`` is a usable sound for a slot with ``limit`` seconds."""
    path = Path(path)
    if not path.is_file():
        return False, "unreadable"
    if path.suffix.lower() not in AUDIO_SUFFIXES:
        return False, "unsupported"
    duration = audio_duration_seconds(path)
    if duration <= 0:
        return False, "unknown-duration"
    if duration > limit:
        return False, "too-long"
    return True, ""


def sounds_in(folder: Path) -> list[str]:
    """Selectable sound names in ``folder``, newest defaults included."""
    names: set[str] = set()
    try:
        for item in folder.iterdir():
            if item.is_file() and item.suffix.lower() in AUDIO_SUFFIXES:
                names.add(item.name)
    except OSError:
        pass
    for default in (DEFAULT_NOTIFY_SOUND, DEFAULT_CALL_SOUND):
        names.add(default)
    return sorted(names, key=str.lower)


def _slug(stem: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-._")
    return cleaned[:48] or "sound"


def import_custom_sound(source: Path | str, kind: str, folder: Path) -> str:
    """Copy a user-picked file into ``folder`` and return its new name.

    The stored value is always a bare filename: the picker writes into the
    account file, and an absolute path would break as soon as the program is
    moved.
    """
    source = Path(source)
    folder.mkdir(parents=True, exist_ok=True)
    base = f"custom-{_slug(kind)}-{_slug(source.stem)}{source.suffix.lower()}"
    target = folder / base
    counter = 2
    while target.exists():
        target = folder / f"{Path(base).stem}-{counter}{source.suffix.lower()}"
        counter += 1
    shutil.copy2(source, target)
    return target.name


def existing_names(folder: Path, wanted: Iterable[str]) -> list[str]:
    """Only the names that exist on disk, preserving order."""
    return [name for name in wanted if (folder / name).is_file()]
