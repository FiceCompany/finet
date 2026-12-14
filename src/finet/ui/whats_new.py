"""What's New in 1.4.0 dialog with inline RU / EN language switcher."""
from __future__ import annotations

from pathlib import Path
from typing import Tuple

from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
)

from finet.core.config import BUNDLE_DIR, PROJECT_ROOT
from finet.ui.i18n import T
from finet.ui.icons import theme_icon
from finet.version import VERSION as APP_VERSION

_FALLBACK_RU = """## Новое в Fi.Net 1.4.0

- **Темы оформления:** Dark10's и Chinatown со своими семействами векторных иконок и конструктором пользовательских тем.
- **Чаты Fi.t2t:** статус набора текста («печатает…»), удаление текстовых сообщений и отмена загрузки файла в полёте, **Избранное**, пересылка сообщений в Fi.t2t из комнат и BayEvery, блокировка контактов и очистка чата.
- **Удобство и навигация:** разделители по датам и «Сегодня», кнопка прокрутки вниз с темой иконок, предпросмотр вложений (`Ctrl+V` и Drag-and-Drop), быстрые ссылки `finet://drop/...`, автодополнение `@упоминаний` с `#snpid` в Fi.Servers / Fi.Fields.
- **Продуктивность и приватность:** режим «Не беспокоить», быстрая блокировка окна (`Ctrl+L`), буфер обмена Fi.Net (`Ctrl+Shift+V`), горячие клавиши переключения вкладок (`Ctrl+Alt+1..8`) и зашифрованный `.fibackup` в `Настройки → Восстановление`.
"""

_FALLBACK_EN = """## New in Fi.Net 1.4.0

- **Themes:** Dark10's and Chinatown with dedicated vector icon families plus a custom theme builder.
- **Fi.t2t Messaging:** live typing indicator, text message deletion & in-flight upload cancel, **Saved Messages**, message forwarding into Fi.t2t from rooms & BayEvery, per-chat clear and contact blocking.
- **Ergonomics & Navigation:** date / Today dividers, themed scroll-to-bottom button, unified attachment mini-preview (`Ctrl+V` & Drag-and-Drop), clickable `finet://drop/...` links, `@mention` autocomplete with `#snpid` in Fi.Servers / Fi.Fields.
- **Productivity & Privacy:** Do Not Disturb mode, quick window lock (`Ctrl+L`), Fi.Net clipboard history (`Ctrl+Shift+V`), tab hotkeys (`Ctrl+Alt+1..8`), and encrypted `.fibackup` in `Settings → Recovery`.
"""


def load_whats_new_sections() -> Tuple[str, str]:
    """Read RU and EN sections from ``NEW_IN_1.4.x.md``, with safe fallback."""
    candidates = [
        PROJECT_ROOT / "NEW_IN_1.4.x.md",
        BUNDLE_DIR / "NEW_IN_1.4.x.md",
        Path(__file__).resolve().parents[3] / "NEW_IN_1.4.x.md",
    ]
    raw = ""
    for path in candidates:
        try:
            if path.is_file():
                raw = path.read_text(encoding="utf-8")
                break
        except OSError:
            continue
    if not raw:
        return _FALLBACK_RU, _FALLBACK_EN
    marker_ru = "## Русский"
    marker_en = "## English"
    idx_ru = raw.find(marker_ru)
    idx_en = raw.find(marker_en)
    if idx_ru >= 0 and idx_en > idx_ru:
        ru_part = raw[idx_ru + len(marker_ru) : idx_en].strip(" \r\n-")
        en_part = raw[idx_en + len(marker_en) :].strip(" \r\n-")
        return (ru_part or _FALLBACK_RU), (en_part or _FALLBACK_EN)
    return raw, _FALLBACK_EN


class WhatsNewDialog(QDialog):
    """First-launch release notes window with inline RU/EN toggle."""

    def __init__(self, lang: str = "RU", theme: str = "", parent=None) -> None:
        super().__init__(parent)
        self._lang = "EN" if str(lang or "").upper().startswith("EN") else "RU"
        self._theme = theme
        self._ru_md, self._en_md = load_whats_new_sections()

        self.setWindowTitle(f"Fi.Net {APP_VERSION}")
        self.resize(680, 520)

        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        self.lbl_title = QLabel()
        self.lbl_title.setStyleSheet("font-size:16px;font-weight:700;")
        top.addWidget(self.lbl_title, 1)

        self.btn_ru = QPushButton("RU")
        self.btn_en = QPushButton("EN")
        self.btn_ru.setCheckable(True)
        self.btn_en.setCheckable(True)
        self.btn_ru.clicked.connect(lambda: self.set_lang("RU"))
        self.btn_en.clicked.connect(lambda: self.set_lang("EN"))
        top.addWidget(self.btn_ru)
        top.addWidget(self.btn_en)
        lay.addLayout(top)

        self.browser = QTextBrowser()
        self.browser.setOpenExternalLinks(True)
        lay.addWidget(self.browser, 1)

        bottom = QHBoxLayout()
        bottom.addStretch(1)
        self.btn_ok = QPushButton(T("btn_close"))
        self.btn_ok.setIcon(theme_icon("send", self._theme, size=15))
        self.btn_ok.clicked.connect(self.accept)
        bottom.addWidget(self.btn_ok)
        lay.addLayout(bottom)

        self.set_lang(self._lang)

    def current_lang(self) -> str:
        return self._lang

    def set_lang(self, lang: str) -> None:
        self._lang = "EN" if str(lang or "").upper().startswith("EN") else "RU"
        self.btn_ru.setChecked(self._lang == "RU")
        self.btn_en.setChecked(self._lang == "EN")
        labels = {
            "RU": (f"Что нового в Fi.Net {APP_VERSION}", "Понятно", self._ru_md),
            "EN": (f"What's New in Fi.Net {APP_VERSION}", "Got it", self._en_md),
        }
        heading, ok_text, md = labels[self._lang]
        self.lbl_title.setText(heading)
        self.btn_ok.setText(ok_text)
        self.browser.setMarkdown(md)
