"""Video attachments: first-frame posters and the built-in player.

A video sent to a server chat is rendered as a thumbnail with a play badge,
exactly like a photo but with a button on top.  Clicking it opens
:class:`VideoPlayerDialog`, which is a real player — seeking, playback speed,
volume and fullscreen — built on Qt Multimedia.

Qt 6.5+ ships the FFmpeg multimedia backend, so ``mp4``/``mov``/``avi``/
``mkv``/``webm`` all decode without shipping any extra codecs.
"""
from __future__ import annotations

import io
import logging
import uuid
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import QPointF, Qt, QTimer, QUrl
from PyQt6.QtGui import QColor, QImage, QKeySequence, QPainter, QPolygonF, QShortcut
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from finet.core.config import TEMP_DIR
from finet.storage.files import safe_token
from finet.ui.i18n import T

try:
    from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer
    from PyQt6.QtMultimediaWidgets import QVideoWidget

    MULTIMEDIA_AVAILABLE = True
except ImportError:  # pragma: no cover - only on a trimmed Qt build
    QAudioOutput = None  # type: ignore
    QMediaPlayer = None  # type: ignore
    QVideoWidget = None  # type: ignore
    MULTIMEDIA_AVAILABLE = False

try:
    import numpy as np

    _NUMPY_AVAILABLE = True
except ImportError:  # pragma: no cover
    np = None  # type: ignore
    _NUMPY_AVAILABLE = False

logger = logging.getLogger("finet.media")

VIDEO_SUFFIXES = (".mp4", ".mov", ".avi", ".mkv", ".webm")

VIDEO_DIALOG_FILTER = "Video (*.mp4 *.mov *.avi *.mkv *.webm);;All files (*)"

AUDIO_SUFFIXES = (".mp3", ".wav", ".ogg", ".flac", ".m4a", ".aac", ".opus")

AUDIO_DIALOG_FILTER = "Audio (*.mp3 *.wav *.ogg *.flac *.m4a *.aac *.opus);;All files (*)"

_POSTER_WIDTH = 480

_MIN_POSTER_WIDTH = 240


def is_video_name(name: str) -> bool:
    """True when ``name`` looks like a supported video container."""
    return Path(str(name or "")).suffix.lower() in VIDEO_SUFFIXES


def is_audio_name(name: str) -> bool:
    """True when ``name`` looks like a supported audio file."""
    return Path(str(name or "")).suffix.lower() in AUDIO_SUFFIXES


def probe_audio_duration(path: Path | str) -> float:
    """Return audio duration in seconds (0.0 when unavailable)."""
    p = Path(path)
    if not p.is_file():
        return 0.0
    if p.suffix.lower() == ".wav":
        try:
            import wave

            with wave.open(str(p), "rb") as wf:
                rate = wf.getframerate() or 1
                return max(0.0, float(wf.getnframes()) / float(rate))
        except Exception:
            pass
    try:
        import av

        with av.open(str(p)) as container:
            if container.duration:
                return max(0.0, float(container.duration) / float(av.time_base))
    except Exception:
        pass
    return 0.0


def format_time(milliseconds: int) -> str:
    """Format a media position as ``m:ss`` (or ``h:mm:ss``)."""
    total = max(0, int(milliseconds)) // 1000
    hours, remainder = divmod(total, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def probe_video(data: bytes = b"", *, path=None) -> dict:
    """Read duration/size from a video in memory or, cheaper, on disk.

    Opening by ``path`` reads the container headers only, so a multi-gigabyte
    file can be checked against the room's length limit without loading it.
    Returns ``{"duration": seconds, "width": px, "height": px}``; an empty dict
    means the file could not be parsed (a corrupt upload, or PyAV missing).
    """
    if not data and not path:
        return {}
    try:
        import av

        source = str(path) if path else io.BytesIO(data)
        with av.open(source) as container:
            duration = float(container.duration) / float(av.time_base) if container.duration else 0.0
            width = height = 0
            for stream in container.streams.video:
                width = int(stream.codec_context.width or 0)
                height = int(stream.codec_context.height or 0)
                break
            return {"duration": max(0.0, duration), "width": width, "height": height}
    except Exception as exc:  # noqa: BLE001 - probing must never raise
        logger.debug("video probe failed: %s", exc)
        return {}


def _qimage_from_rgb(array) -> Optional[QImage]:
    """Build a deep-copied QImage from an ``(h, w, 3)`` uint8 array."""
    try:
        height, width = int(array.shape[0]), int(array.shape[1])
        if height <= 0 or width <= 0:
            return None
        raw = np.ascontiguousarray(array).tobytes()
        image = QImage(raw, width, height, 3 * width, QImage.Format.Format_RGB888)
        return image.copy()
    except Exception as exc:  # noqa: BLE001
        logger.debug("frame conversion failed: %s", exc)
        return None


def _scaled(image: QImage, max_width: int) -> QImage:
    """Clamp a poster into a sensible width band.

    Wide frames are shrunk so a 4K video does not produce a 4K thumbnail; very
    small frames are enlarged, because a 64 px poster with a play badge on top
    is unreadable.
    """
    width = image.width()
    if width > max_width:
        return image.scaledToWidth(max_width, Qt.TransformationMode.SmoothTransformation)
    if width < _MIN_POSTER_WIDTH:
        return image.scaledToWidth(_MIN_POSTER_WIDTH, Qt.TransformationMode.SmoothTransformation)
    return image


def _draw_play_badge(image: QImage) -> None:
    """Stamp a translucent play button onto the middle of a thumbnail."""
    try:
        painter = QPainter(image)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        width, height = image.width(), image.height()
        centre_x, centre_y = width / 2.0, height / 2.0
        radius = max(14.0, min(64.0, min(width, height) * 0.17))

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 145))
        painter.drawEllipse(QPointF(centre_x, centre_y), radius, radius)
        painter.setPen(QColor(255, 255, 255, 210))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(QPointF(centre_x, centre_y), radius, radius)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 235))
        triangle = QPolygonF(
            [
                QPointF(centre_x - radius * 0.34, centre_y - radius * 0.52),
                QPointF(centre_x - radius * 0.34, centre_y + radius * 0.52),
                QPointF(centre_x + radius * 0.58, centre_y),
            ]
        )
        painter.drawPolygon(triangle)
        painter.end()
    except Exception as exc:  # noqa: BLE001
        logger.debug("play badge failed: %s", exc)


def poster_display_width(path: Path, cap: int = 420) -> int:
    """Width to use for a poster in chat HTML, capped at ``cap``."""
    try:
        image = QImage(str(path))
        if image.isNull():
            return cap
        return max(160, min(cap, image.width()))
    except Exception:  # noqa: BLE001
        return cap


def video_poster(token: str, data: bytes = b"", *, path=None) -> Optional[Path]:
    """Extract the first frame of a video and cache it as a JPEG thumbnail.

    The play badge is baked into the image because ``QTextBrowser`` renders
    plain HTML and cannot overlay widgets on top of an image.  ``av`` can open
    a path as happily as a buffer, so a file already on disk is decoded in
    place — reading a multi-gigabyte video into memory to make a thumbnail is
    not an option.
    """
    source: Optional[Path] = None
    if path:
        try:
            candidate = Path(str(path))
            if candidate.is_file():
                source = candidate
        except Exception:  # noqa: BLE001
            source = None
    if source is None and not data:
        return None
    if not _NUMPY_AVAILABLE:
        return None
    safe = safe_token(token, fallback="video")
    poster = TEMP_DIR / f"chat_video_{safe}.jpg"
    if poster.exists():
        return poster
    try:
        import av

        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        with av.open(str(source) if source is not None else io.BytesIO(data)) as container:
            frame = next(container.decode(video=0), None)
            if frame is None:
                return None
            array = frame.to_ndarray(format="rgb24")
    except Exception as exc:  # noqa: BLE001 - a missing poster must not break chat
        logger.debug("video poster extraction failed: %s", exc)
        return None

    image = _qimage_from_rgb(array)
    if image is None:
        return None
    image = _scaled(image, _POSTER_WIDTH)
    _draw_play_badge(image)
    try:
        if image.save(str(poster), "JPEG", 88):
            return poster
    except Exception as exc:  # noqa: BLE001
        logger.debug("video poster save failed: %s", exc)
    return None


class VideoPlayerDialog(QDialog):
    """A real video player: play/pause, seek, speed, volume, fullscreen."""

    SPEEDS = (0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0)

    def __init__(self, data: bytes = b"", name: str = "video", parent=None, *, path=None):
        """``path`` plays a file in place; ``data`` is copied to temp first.

        The distinction matters once attachments can be arbitrarily large: a
        video we are sending ourselves is already on disk, and holding a
        multi-gigabyte file in memory (then copying it) just to play it back is
        both pointless and fatal.
        """
        super().__init__(parent)
        if isinstance(data, (Path, str)) and path is None:
            path = Path(data)
            data = b""
            if name == "video" and path.name:
                name = path.name
        elif isinstance(data, memoryview):
            data = bytes(data)
        self._temp_path: Optional[Path] = None
        self._dragging = False
        self._fullscreen = False
        self._playing = False
        self._status_key = ""
        self._status_args: dict = {}

        self.setWindowTitle(f"Fi.Net — {name}")
        self.resize(880, 620)

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        if not MULTIMEDIA_AVAILABLE:
            self._unavailable_label = QLabel(T("video_playback_unavailable"))
            root.addWidget(self._unavailable_label)
            return

        self.video = QVideoWidget()
        self.video.setMinimumHeight(360)
        self.video.setStyleSheet("background:#000;")
        root.addWidget(self.video, 1)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        root.addWidget(self.status)

        controls = QHBoxLayout()
        self.btn_play = QPushButton(T("player_play"))
        self.btn_play.setMinimumWidth(116)
        self.btn_play.clicked.connect(self._toggle_play)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.sliderPressed.connect(self._begin_seek)
        self.slider.sliderReleased.connect(self._end_seek)
        self.slider.sliderMoved.connect(self._preview_seek)

        self.time_label = QLabel("0:00 / 0:00")
        self.time_label.setMinimumWidth(110)
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.speed = QComboBox()
        for rate in self.SPEEDS:
            self.speed.addItem(f"{rate:g}x", rate)
        self.speed.setCurrentIndex(self.SPEEDS.index(1.0))
        self.speed.currentIndexChanged.connect(self._apply_speed)
        self.speed.setToolTip(T("player_speed"))

        self.volume = QSlider(Qt.Orientation.Horizontal)
        self.volume.setRange(0, 100)
        self.volume.setValue(100)
        self.volume.setFixedWidth(110)
        self.volume.valueChanged.connect(self._apply_volume)

        self.btn_full = QPushButton(T("player_fullscreen"))
        self.btn_full.clicked.connect(self._toggle_fullscreen)

        self.speed_caption = QLabel(T("player_speed_caption"))
        self.volume_caption = QLabel(T("player_volume_caption"))

        controls.addWidget(self.btn_play)
        controls.addWidget(self.slider, 1)
        controls.addWidget(self.time_label)
        controls.addWidget(self.speed_caption)
        controls.addWidget(self.speed)
        controls.addWidget(self.volume_caption)
        controls.addWidget(self.volume)
        controls.addWidget(self.btn_full)
        root.addLayout(controls)

        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(self.video)
        self.player.positionChanged.connect(self._on_position)
        self.player.durationChanged.connect(self._on_duration)
        self.player.playbackStateChanged.connect(self._on_state)
        self.player.mediaStatusChanged.connect(self._on_media_status)
        self.player.errorOccurred.connect(self._on_error)

        self.audio.setVolume(1.0)

        QShortcut(QKeySequence(Qt.Key.Key_Space), self, activated=self._toggle_play)
        QShortcut(QKeySequence(Qt.Key.Key_Left), self, activated=lambda: self._nudge(-5000))
        QShortcut(QKeySequence(Qt.Key.Key_Right), self, activated=lambda: self._nudge(5000))
        QShortcut(QKeySequence(Qt.Key.Key_F), self, activated=self._toggle_fullscreen)
        QShortcut(QKeySequence(Qt.Key.Key_Escape), self, activated=self._exit_fullscreen)
        self.video.mouseDoubleClickEvent = self._on_video_double_click  # type: ignore[method-assign]

        self._load(data, name, path)

    # -- loading -----------------------------------------------------------
    def _load(self, data: bytes, name: str, path=None) -> None:
        source: Optional[Path] = None
        if path:
            try:
                candidate = Path(str(path))
                if candidate.is_file():
                    source = candidate
            except Exception:  # noqa: BLE001 - fall back to the bytes below
                source = None
        if source is None:
            try:
                TEMP_DIR.mkdir(parents=True, exist_ok=True)
                suffix = Path(str(name or "")).suffix or ".mp4"
                self._temp_path = TEMP_DIR / f"video_{uuid.uuid4().hex}{suffix}"
                self._temp_path.write_bytes(data)
            except Exception as exc:  # noqa: BLE001
                self._set_status("player_prepare_failed", error=exc)
                return
            source = self._temp_path
        self.player.setSource(QUrl.fromLocalFile(str(source)))
        self.player.play()

    # -- controls ----------------------------------------------------------
    def _toggle_play(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def _begin_seek(self) -> None:
        self._dragging = True

    def _preview_seek(self, value: int) -> None:
        self.time_label.setText(f"{format_time(value)} / {format_time(self.player.duration())}")

    def _end_seek(self) -> None:
        self._dragging = False
        self.player.setPosition(self.slider.value())

    def _nudge(self, delta_ms: int) -> None:
        self.player.setPosition(max(0, self.player.position() + delta_ms))

    def _apply_speed(self, _index: int) -> None:
        rate = self.speed.currentData()
        try:
            self.player.setPlaybackRate(float(rate))
        except Exception as exc:  # noqa: BLE001
            logger.debug("playback rate failed: %s", exc)

    def _apply_volume(self, value: int) -> None:
        self.audio.setVolume(max(0.0, min(1.0, value / 100.0)))

    def _toggle_fullscreen(self) -> None:
        if self._fullscreen:
            self._exit_fullscreen()
        else:
            self._fullscreen = True
            self.showFullScreen()

    def _exit_fullscreen(self) -> None:
        if self._fullscreen:
            self._fullscreen = False
            self.showNormal()

    def _on_video_double_click(self, event) -> None:
        self._toggle_fullscreen()

    # -- player signals ----------------------------------------------------
    def _on_position(self, position: int) -> None:
        if not self._dragging:
            self.slider.setValue(position)
        self.time_label.setText(f"{format_time(position)} / {format_time(self.player.duration())}")

    def _on_duration(self, duration: int) -> None:
        self.slider.setRange(0, max(0, duration))

    def _on_state(self, state) -> None:
        self._playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.btn_play.setText(T("player_pause") if self._playing else T("player_play"))

    def _on_media_status(self, status) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._playing = False
            self.btn_play.setText(T("player_play"))
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._set_status("video_decode_failed")

    def _on_error(self, error, message: str = "") -> None:
        if error == QMediaPlayer.Error.NoError:
            return
        self._set_status("player_error", error=message or error)

    def _set_status(self, key: str, **kwargs) -> None:
        """Show a translatable status line, remembering how to rebuild it.

        The warning survives a language switch only if we keep the key rather
        than the already-formatted sentence.
        """
        self._status_key = str(key)
        self._status_args = kwargs
        self.status.setText(T(key, **kwargs))

    # -- language ----------------------------------------------------------
    def retranslate(self) -> None:
        """Redraw the captions after a language switch.

        A player is a live window: rebuilding it would stop playback and delete
        the temporary copy, so every label is edited in place instead.
        """
        if not MULTIMEDIA_AVAILABLE:
            self._unavailable_label.setText(T("video_playback_unavailable"))
            return
        self.btn_play.setText(T("player_pause") if self._playing else T("player_play"))
        self.btn_full.setText(T("player_fullscreen"))
        self.speed_caption.setText(T("player_speed_caption"))
        self.volume_caption.setText(T("player_volume_caption"))
        self.speed.setToolTip(T("player_speed"))
        if self._status_key:
            self.status.setText(T(self._status_key, **self._status_args))

    # -- teardown ----------------------------------------------------------
    def closeEvent(self, a0) -> None:
        try:
            self.player.stop()
            self.player.setSource(QUrl())
        except Exception:
            pass
        path, self._temp_path = self._temp_path, None
        if path is not None:
            QTimer.singleShot(0, lambda: _unlink_quietly(path))
        super().closeEvent(a0)


def _unlink_quietly(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


class VoiceNoteRecorder:
    """Record a 16 kHz mono WAV voice note while a button or hotkey is held."""

    def __init__(self, sample_rate: int = 16000, device=None) -> None:
        self.sample_rate = int(sample_rate)
        self.device = device
        self._frames: list[bytes] = []
        self._stream = None
        self._started_at = 0.0

    def start(self) -> None:
        import sounddevice as sd

        self._frames.clear()
        self._started_at = 0.0
        import time as _time

        def cb(indata, _frames, _time_info, _status) -> None:
            self._frames.append(bytes(indata))

        self._stream = sd.RawInputStream(
            samplerate=self.sample_rate,
            channels=1,
            dtype="int16",
            device=self.device,
            callback=cb,
        )
        self._stream.start()
        self._started_at = _time.monotonic()

    def stop(self) -> tuple[Optional[Path], float]:
        import time as _time
        import wave

        stream, self._stream = self._stream, None
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass
        dur = max(0.0, _time.monotonic() - self._started_at) if self._started_at else 0.0
        raw = b"".join(self._frames)
        self._frames.clear()
        if not raw or dur < 0.25:
            return None, 0.0
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        out = TEMP_DIR / f"voice-{uuid.uuid4().hex[:10]}.wav"
        with wave.open(str(out), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(self.sample_rate)
            wf.writeframes(raw)
        real_dur = max(dur, float(len(raw)) / float(self.sample_rate * 2))
        return out, real_dur


class AudioMiniPlayer(QWidget):
    """Compact inline audio bar with title, seek slider, duration, and speed toggle."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setVisible(False)
        self._playing = False
        self._duration_ms = 0
        self._speeds = (1.0, 1.5, 2.0)
        self._speed_idx = 0
        self._title_text = ""

        lay = QHBoxLayout(self)
        lay.setContentsMargins(8, 5, 8, 5)
        lay.setSpacing(8)

        self.btn_play = QPushButton(T("player_play"))
        self.btn_play.clicked.connect(self.toggle_play)
        self.lbl_title = QLabel("")
        self.lbl_title.setMaximumWidth(220)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.lbl_time = QLabel("0:00 / 0:00")
        self.btn_speed = QPushButton("1x")
        self.btn_speed.clicked.connect(self._cycle_speed)
        self.btn_close = QPushButton("✕")
        self.btn_close.setFixedWidth(26)
        self.btn_close.clicked.connect(self.stop_and_hide)

        lay.addWidget(self.btn_play)
        lay.addWidget(self.lbl_title)
        lay.addWidget(self.slider, 1)
        lay.addWidget(self.lbl_time)
        lay.addWidget(self.btn_speed)
        lay.addWidget(self.btn_close)

        if MULTIMEDIA_AVAILABLE:
            self.audio_out = QAudioOutput(self)
            self.audio_out.setVolume(0.9)
            self.player = QMediaPlayer(self)
            self.player.setAudioOutput(self.audio_out)
            self.player.positionChanged.connect(self._on_pos)
            self.player.durationChanged.connect(self._on_dur)
            self.player.playbackStateChanged.connect(self._on_state)
            self.slider.sliderMoved.connect(self.player.setPosition)
        else:
            self.audio_out = None
            self.player = None

    def play_file(self, path: Path | str, title: str = "", duration_sec: float = 0.0) -> None:
        p = Path(path)
        self._title_text = str(title or p.name or "")
        self.lbl_title.setText(self._title_text)
        if duration_sec and duration_sec > 0:
            self._duration_ms = int(duration_sec * 1000)
            self.lbl_time.setText(f"0:00 / {format_time(self._duration_ms)}")
        self.setVisible(True)
        if self.player is not None and p.is_file():
            self.player.stop()
            self.player.setSource(QUrl.fromLocalFile(str(p.resolve())))
            self.player.setPlaybackRate(self._speeds[self._speed_idx])
            self.player.play()

    def toggle_play(self) -> None:
        if self.player is None:
            return
        if self._playing:
            self.player.pause()
        else:
            self.player.play()

    def _cycle_speed(self) -> None:
        self._speed_idx = (self._speed_idx + 1) % len(self._speeds)
        spd = self._speeds[self._speed_idx]
        self.btn_speed.setText(f"{spd:g}x")
        if self.player is not None:
            self.player.setPlaybackRate(spd)

    def _on_pos(self, pos: int) -> None:
        if not self.slider.isSliderDown():
            self.slider.setValue(int(pos))
        self.lbl_time.setText(f"{format_time(pos)} / {format_time(self._duration_ms)}")

    def _on_dur(self, dur: int) -> None:
        self._duration_ms = max(0, int(dur))
        self.slider.setRange(0, self._duration_ms)
        pos = self.player.position() if self.player else 0
        self.lbl_time.setText(f"{format_time(pos)} / {format_time(self._duration_ms)}")

    def _on_state(self, state) -> None:
        self._playing = state == QMediaPlayer.PlaybackState.PlayingState
        self.btn_play.setText(T("player_pause") if self._playing else T("player_play"))

    def stop_and_hide(self) -> None:
        if self.player is not None:
            self.player.stop()
            self.player.setSource(QUrl())
        self.setVisible(False)

    def retranslate(self) -> None:
        self.btn_play.setText(T("player_pause") if self._playing else T("player_play"))
