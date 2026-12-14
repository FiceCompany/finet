"""Legal disclaimer and the About screen, in both UI languages."""
from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from finet.core.config import ICONS_DIR
from finet.ui.i18n import T, current_lang
from finet.version import PRODUCT, version_string  # noqa: F401 - re-exported

IMPORTANT_INFO_TEXT_RU = (
    "Fice Company и Автор Fi.Net (Fice Company) никак не обязаны отвечать "
    "за Ваши сообщения, видео, гифки, звонки, гч, доски и т. д. "
    "У Fi.Net нет серверов. Мы не несем ответственность за Ваши поступки, "
    "потери. Мы осуждаем все нелегальные действия людьми внутри Fi.Net. "
    "Будьте бдительны и уважайте других людей. Спасибо за понимание."
)

IMPORTANT_INFO_TEXT_EN = (
    "Fice Company and the author of Fi.Net (Fice Company) are in no way "
    "obliged to answer for your messages, videos, GIFs, calls, voice chats, "
    "boards, etc. Fi.Net has no servers. We are not responsible for your "
    "actions or losses. We condemn any illegal actions committed by people "
    "inside Fi.Net. Stay vigilant and respect other people. Thank you for "
    "your understanding."
)

ABOUT_TEXT_RU = (
    "Мы — Fice Company. Создаём продукты для Вас. Мы за удобство людей. "
    "У нас есть сайт: https://ficenet.netlify.app/, "
    "Телеграм Канал — t.me/ficenet и Телеграм Фан-Чат — t.me/fifans. "
    "Также по любым вопросам и предложениям Вы можете написать нам на почту "
    "fice.sup@gmail.com. Желаем Вам хорошего дня! — Fice Company."
)

VERSION_LINE = version_string()

__all__ = [
    "ABOUT_TEXT_EN",
    "ABOUT_TEXT_RU",
    "IMPORTANT_INFO_TEXT_EN",
    "IMPORTANT_INFO_TEXT_RU",
    "PRODUCT",
    "VERSION_LINE",
    "AboutDialog",
    "ImportantInfoDialog",
    "about_html",
    "important_info_text",
]

ABOUT_TEXT_EN = (
    "We are Fice Company. We build products for you. We stand for people's "
    "convenience. Our website: https://ficenet.netlify.app/, "
    "Telegram Channel — t.me/ficenet and Telegram Fan Chat — t.me/fifans. "
    "For any questions or suggestions you can also email us at "
    "fice.sup@gmail.com. Have a nice day! — Fice Company."
)


def important_info_text() -> str:
    """The disclaimer in the active UI language."""
    return IMPORTANT_INFO_TEXT_EN if current_lang() == "EN" else IMPORTANT_INFO_TEXT_RU


def about_html() -> str:
    """About text with clickable links in the active UI language."""
    if current_lang() == "EN":
        return (
            "We are <b>Fice Company</b>. We build products for you. We stand for "
            "people's convenience. Our website: "
            '<a href="https://ficenet.netlify.app/">ficenet.netlify.app</a>, '
            'Telegram Channel — <a href="https://t.me/ficenet">t.me/ficenet</a> '
            'and Telegram Fan Chat — <a href="https://t.me/fifans">t.me/fifans</a>. '
            "For any questions or suggestions you can also email us at "
            '<a href="mailto:fice.sup@gmail.com">fice.sup@gmail.com</a>. '
            "Have a nice day! — Fice Company."
        )
    return (
        "Мы — <b>Fice Company</b>. Создаём продукты для Вас. Мы за удобство людей. "
        "У нас есть сайт: "
        '<a href="https://ficenet.netlify.app/">ficenet.netlify.app</a>, '
        'Телеграм Канал — <a href="https://t.me/ficenet">t.me/ficenet</a> '
        'и Телеграм Фан-Чат — <a href="https://t.me/fifans">t.me/fifans</a>. '
        "Также по любым вопросам и предложениям Вы можете написать нам на почту "
        '<a href="mailto:fice.sup@gmail.com">fice.sup@gmail.com</a>. '
        "Желаем Вам хорошего дня! — Fice Company."
    )


class ImportantInfoDialog(QDialog):
    """Modal legal disclaimer shown from Settings and Fi.Connections."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(T("important_info"))
        self.setModal(True)
        self.setMinimumWidth(480)
        lay = QVBoxLayout(self)
        text = QLabel(important_info_text())
        text.setWordWrap(True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(text)
        row = QHBoxLayout()
        row.addStretch(1)
        btn = QPushButton(T("understood"))
        btn.setDefault(True)
        btn.setAutoDefault(True)
        btn.clicked.connect(self.accept)
        row.addWidget(btn)
        lay.addLayout(row)


class AboutDialog(QDialog):
    """The About us screen: who made Fi.Net and how to reach us."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(T("about_us"))
        self.setModal(True)
        self.setMinimumWidth(520)
        lay = QVBoxLayout(self)
        header = QHBoxLayout()
        header.setSpacing(12)
        logo_path = ICONS_DIR / "Fice Logo.png"
        if logo_path.is_file():
            logo = QLabel()
            pixmap = QPixmap(str(logo_path))
            if not pixmap.isNull():
                logo.setPixmap(pixmap.scaledToHeight(
                    56, Qt.TransformationMode.SmoothTransformation
                ))
            header.addWidget(logo)
        titles = QVBoxLayout()
        titles.setSpacing(2)
        title = QLabel("Fi.Net")
        title.setStyleSheet("font-size: 20px; font-weight: bold;")
        titles.addWidget(title)
        company = QLabel(f"Fice Company · {version_string()}")
        company.setStyleSheet("color:#8b93a1;")
        titles.addWidget(company)
        header.addLayout(titles)
        header.addStretch(1)
        lay.addLayout(header)
        self.text_label = QLabel(about_html())
        self.text_label.setWordWrap(True)
        self.text_label.setOpenExternalLinks(True)
        self.text_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextBrowserInteraction
        )
        lay.addWidget(self.text_label)
        row = QHBoxLayout()
        self.btn_whats_new = QPushButton(T("whats_new_btn"))
        self.btn_whats_new.clicked.connect(self._open_whats_new)
        row.addWidget(self.btn_whats_new)
        row.addStretch(1)
        btn = QPushButton(T("close"))
        btn.setDefault(True)
        btn.setAutoDefault(True)
        btn.clicked.connect(self.accept)
        row.addWidget(btn)
        lay.addLayout(row)

    def _open_whats_new(self) -> None:
        from finet.ui.whats_new import WhatsNewDialog

        WhatsNewDialog(lang=current_lang(), parent=self).exec()
