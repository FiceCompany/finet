"""Live microphone level VU-meter widget for Settings and voice dialogs."""
from __future__ import annotations

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from finet.ui.i18n import T


class LevelBarWidget(QWidget):
    """Painted segmented horizontal level meter (0.0 .. 1.0)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._level = 0.0
        self.setMinimumSize(180, 14)
        self.setMaximumHeight(16)

    def level(self) -> float:
        return self._level

    def set_level(self, value: float) -> None:
        clamped = max(0.0, min(1.0, float(value)))
        if abs(clamped - self._level) > 0.005:
            self._level = clamped
            self.update()
        else:
            self._level = clamped

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        try:
            w = self.width()
            h = self.height()
            painter.fillRect(0, 0, w, h, QColor(32, 36, 44, 180))
            segments = 20
            gap = 2
            seg_w = max(2.0, (w - (segments - 1) * gap) / segments)
            active = int(round(self._level * segments))
            for i in range(segments):
                x = int(i * (seg_w + gap))
                if i < active:
                    if i < int(segments * 0.6):
                        col = QColor("#22c55e")
                    elif i < int(segments * 0.85):
                        col = QColor("#f59e0b")
                    else:
                        col = QColor("#ef4444")
                else:
                    col = QColor(80, 86, 98, 120)
                painter.fillRect(x, 1, max(1, int(seg_w)), max(2, h - 2), col)
        finally:
            painter.end()


class MicLevelMeter(QWidget):
    """Compact VU-meter row with live mic test toggle."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._stream = None
        self._latest_rms = 0.0
        self._testing = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.lbl_title = QLabel(T("mic_level_label"), self)
        self.bar = LevelBarWidget(self)
        self.btn_test = QPushButton(T("mic_test_start"), self)
        self.btn_test.setCheckable(True)
        self.btn_test.toggled.connect(self._toggle_test)
        row.addWidget(self.lbl_title)
        row.addWidget(self.bar, 1)
        row.addWidget(self.btn_test)
        layout.addLayout(row)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(50)
        self._poll_timer.timeout.connect(self._refresh_meter)

    def set_level(self, value: float) -> None:
        self._latest_rms = max(0.0, min(1.0, float(value)))
        self.bar.set_level(self._latest_rms)

    def _refresh_meter(self) -> None:
        self.bar.set_level(self._latest_rms)
        self._latest_rms *= 0.82

    def _toggle_test(self, checked: bool) -> None:
        if checked:
            self.start_test()
        else:
            self.stop_test()

    def start_test(self) -> None:
        if self._testing:
            return
        self._testing = True
        self.btn_test.setText(T("mic_test_stop"))
        self._poll_timer.start()
        try:
            import numpy as np  # type: ignore
            import sounddevice as sd  # type: ignore

            def _cb(indata, _frames, _time_info, _status):
                try:
                    rms = float(np.sqrt(np.mean(np.square(indata))))
                    self._latest_rms = max(self._latest_rms, min(1.0, rms * 6.0))
                except Exception:
                    pass

            self._stream = sd.InputStream(channels=1, samplerate=16000, blocksize=512, callback=_cb)
            self._stream.start()
        except Exception:
            # Headless / no mic environment: stay responsive safely without error.
            self._stream = None

    def stop_test(self) -> None:
        self._testing = False
        self._poll_timer.stop()
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        self.btn_test.setChecked(False)
        self.btn_test.setText(T("mic_test_start"))
        self.set_level(0.0)

    def closeEvent(self, event) -> None:
        self.stop_test()
        super().closeEvent(event)
