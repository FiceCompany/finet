"""Shared colored nick label helpers."""
from __future__ import annotations

import html

from PyQt6.QtCore import QEasingCurve, QPropertyAnimation, QRect, Qt
from PyQt6.QtGui import QColor, QPainter, QPen, QPixmap
from PyQt6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from finet.core.account import (
    clean_description,
    clean_gender,
    clean_mood_color,
    clean_mood_label,
    clean_status,
)
from finet.core.games import clean_games
from finet.ui.games import GamesPanel
from finet.ui.i18n import T, gender_text
from finet.ui.profile_media import BANNER_HEIGHT, BANNER_WIDTH, decode_pixmap

PROFILE_HREF_PREFIX = "finet-profile:"


def _css_token(value: str, fallback: str) -> str:
    value = (value or fallback).strip()
    return value if all(ch.isalnum() or ch in " #_-.,()" for ch in value) else fallback


def display_color(value: str) -> str:
    """Return the nickname colour as an uppercase ``#RRGGBB`` token.

    Registration stores ``QColor.name()``, but profiles also arrive from other
    clients, so a bare hex value is normalised rather than shown as-is.
    """
    raw = str(value or "").strip()
    candidate = raw if raw.startswith("#") else f"#{raw}"
    if len(candidate) == 7 and all(ch in "0123456789abcdefABCDEF" for ch in candidate[1:]):
        return candidate.upper()
    return raw.upper()


def profile_href(nid: str) -> str:
    return f"{PROFILE_HREF_PREFIX}{html.escape(str(nid or ''), quote=True)}"


def role_dot_html(role: str) -> str:
    """Render a glowing colored role circle next to a Field member's nickname."""
    r = str(role or "").strip().lower()
    if r == "creator":
        return (
            f'<span style="color:#fbbf24; text-shadow:0 0 8px #fbbf24; font-size:13px;" '
            f'title="{html.escape(T("fields_role_creator"))}">●</span> '
        )
    if r == "moderator":
        return (
            f'<span style="color:#38bdf8; text-shadow:0 0 8px #38bdf8; font-size:13px;" '
            f'title="{html.escape(T("fields_role_moderator"))}">●</span> '
        )
    return ""


def nick_html(name: str, color: str, font: str, snpid: str = "", *, nid: str = "") -> str:
    safe_name = html.escape(name or "?")
    safe_snpid = html.escape(snpid or "")
    suffix = f" {safe_snpid}" if safe_snpid else ""
    safe_color = _css_token(color, "#fff")
    safe_font = _css_token(font, "Verdana")
    label = f"{safe_name}{suffix}"
    style = f"color:{safe_color}; font-family:{safe_font}; font-weight:bold;"
    if not nid:
        return f'<span style="{style}">{label}</span>'
    return f'<a href="{profile_href(nid)}" style="{style} text-decoration:none;">{label}</a>'


class BannerWidget(QWidget):
    """The strip above the avatar, drawn with a centred cover crop."""

    def __init__(self, height: int = 104, parent=None):
        super().__init__(parent)
        self.setFixedHeight(height)
        self.setMinimumWidth(240)
        self._pixmap = QPixmap()

    def set_banner(self, data: str) -> None:
        self._pixmap = decode_pixmap(data or "")
        self.update()

    def has_image(self) -> bool:
        return not self._pixmap.isNull()

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        rect = self.rect()
        if self._pixmap.isNull():
            painter.fillRect(rect, self.palette().alternateBase())
        else:
            scaled = self._pixmap.scaled(
                rect.size(),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            source = QRect(
                max(0, (scaled.width() - rect.width()) // 2),
                max(0, (scaled.height() - rect.height()) // 2),
                rect.width(),
                rect.height(),
            )
            painter.drawPixmap(rect, scaled, source)
        painter.setPen(QPen(QColor("#666"), 1))
        painter.drawRect(rect.adjusted(0, 0, -1, -1))


class AvatarWidget(QWidget):
    """A square avatar with the mood dot in its bottom-right corner.

    The dot is decorative: hovering the avatar shows ``Настрой пользователя:
    <label>``, which is what tells a colour-blind viewer what the colour means.
    """

    def __init__(self, size: int = 112, parent=None):
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size, size)
        self._pixmap = QPixmap()
        self._mood_color = ""
        self._mood_label = ""
        self._refresh_tooltip()

    def set_avatar(self, data: str) -> None:
        self._pixmap = decode_pixmap(data or "")
        self.update()

    def set_mood(self, color: str, label: str) -> None:
        self._mood_color = clean_mood_color(color)
        self._mood_label = clean_mood_label(label)
        self._refresh_tooltip()
        self.update()

    def has_image(self) -> bool:
        return not self._pixmap.isNull()

    def mood_color(self) -> str:
        return self._mood_color

    def mood_label(self) -> str:
        return self._mood_label

    def _refresh_tooltip(self) -> None:
        if self._mood_label:
            self.setToolTip(T("mood_tooltip", label=self._mood_label))
        elif self._mood_color:
            self.setToolTip(T("mood_tooltip_empty"))
        else:
            self.setToolTip("")

    def paintEvent(self, _event) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        rect = self.rect()
        if self._pixmap.isNull():
            painter.fillRect(rect, self.palette().alternateBase())
        else:
            scaled = self._pixmap.scaled(
                rect.size(),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation,
            )
            source = QRect(
                max(0, (scaled.width() - rect.width()) // 2),
                max(0, (scaled.height() - rect.height()) // 2),
                rect.width(),
                rect.height(),
            )
            painter.drawPixmap(rect, scaled, source)
        painter.setPen(QPen(QColor("#666"), 1))
        painter.drawRect(rect.adjusted(0, 0, -1, -1))
        if self._mood_color:
            diameter = max(12, self._size // 7)
            dot = QRect(
                self._size - diameter - 3,
                self._size - diameter - 3,
                diameter,
                diameter,
            )
            painter.setBrush(QColor(self._mood_color))
            painter.setPen(QPen(QColor("#fff"), 2))
            painter.drawEllipse(dot)


class ProfileDialog(QDialog):
    """The card behind a clicked nickname: status, description and nID.

    ``status`` and ``description`` are user-authored fields from Settings that
    used to be stored but never shown anywhere.  Values arriving from peers are
    clamped here as well as on save: another client may not enforce the limits.
    """

    def __init__(self, profile: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle(T("profile_title"))
        self.setMinimumWidth(560)
        profile = dict(profile or {})
        nid = str(profile.get("nid") or "")
        name = str(profile.get("name") or (nid[:8] if nid else "?"))
        color = display_color(str(profile.get("color") or ""))
        layout = QVBoxLayout(self)

        self.banner_widget = BannerWidget(BANNER_HEIGHT)
        self.banner_widget.setFixedWidth(BANNER_WIDTH)
        self.banner_widget.set_banner(str(profile.get("banner") or ""))
        self.banner_widget.setVisible(self.banner_widget.has_image())
        layout.addWidget(self.banner_widget)

        identity = QHBoxLayout()
        self.avatar_widget = AvatarWidget(104)
        self.avatar_widget.set_avatar(str(profile.get("avatar") or ""))
        self.avatar_widget.set_mood(
            str(profile.get("mood_color") or ""),
            str(profile.get("mood_label") or ""),
        )
        identity.addWidget(self.avatar_widget, 0, Qt.AlignmentFlag.AlignTop)
        header = QLabel(nick_html(name, color, str(profile.get("n_font") or "Verdana")))
        header.setTextFormat(Qt.TextFormat.RichText)
        header.setStyleSheet("font-size: 16px;")
        header.setWordWrap(True)
        identity.addWidget(header, 1, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(identity)

        form = QFormLayout()
        for key, value in (
            ("profile_nid", nid or "—"),
            ("profile_snpid", str(profile.get("snpid") or "") or "—"),
        ):
            label = QLabel(value)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            form.addRow(T(key), label)

        frole = str(profile.get("field_role") or "").strip().lower()
        if frole in ("creator", "moderator", "member"):
            role_key = {
                "creator": "fields_role_creator",
                "moderator": "fields_role_moderator",
                "member": "fields_role_member",
            }[frole]
            role_lbl = QLabel(T(role_key))
            form.addRow(T("field_role_label"), role_lbl)

        gender = clean_gender(profile.get("gender"))
        if gender != "none":
            form.addRow(T("gender"), QLabel(gender_text(gender)))

        status = clean_status(profile.get("status")) or T("profile_not_set")
        status_label = QLabel(status)
        status_label.setTextFormat(Qt.TextFormat.PlainText)
        status_label.setWordWrap(True)
        form.addRow(T("profile_status"), status_label)

        description = clean_description(profile.get("description")) or T("profile_not_set")
        desc_label = QLabel(description)
        desc_label.setTextFormat(Qt.TextFormat.PlainText)
        desc_label.setWordWrap(True)
        form.addRow(T("profile_description"), desc_label)

        color_row = QWidget()
        color_layout = QHBoxLayout(color_row)
        color_layout.setContentsMargins(0, 0, 0, 0)
        swatch = QLabel()
        swatch.setFixedSize(16, 16)
        if color.startswith("#"):
            swatch.setStyleSheet(f"background-color:{color}; border:1px solid #666;")
        color_layout.addWidget(swatch)
        hex_label = QLabel(color or "—")
        hex_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        color_layout.addWidget(hex_label, 1)
        form.addRow(T("profile_color"), color_row)
        layout.addLayout(form)

        games = clean_games(profile.get("favorite_games"))
        self.games_btn = QPushButton(T("favorite_games_btn", count=len(games)))
        self.games_btn.setCheckable(True)
        self.games_btn.setEnabled(bool(games))
        if not games:
            self.games_btn.setToolTip(T("favorite_games_none"))
        self.games_panel = GamesPanel(games)
        self.games_panel.setMaximumHeight(0)
        self.games_panel.setVisible(False)
        layout.addWidget(self.games_btn)
        layout.addWidget(self.games_panel)
        self._games_anim = QPropertyAnimation(self.games_panel, b"maximumHeight", self)
        self._games_anim.setDuration(180)
        self._games_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._games_anim.valueChanged.connect(lambda _v: self.adjustSize())

        def _toggle_games(opened: bool) -> None:
            self._games_anim.stop()
            try:
                self._games_anim.finished.disconnect()
            except TypeError:
                pass
            if opened:
                self.games_panel.setVisible(True)
            else:
                self._games_anim.finished.connect(
                    lambda: self.games_panel.setVisible(False)
                )
            self._games_anim.setStartValue(self.games_panel.maximumHeight())
            self._games_anim.setEndValue(self.games_panel.target_height() if opened else 0)
            self._games_anim.start()

        self.games_btn.toggled.connect(_toggle_games)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        btn_close = QPushButton(T("close"))
        btn_close.clicked.connect(self.accept)
        buttons.addWidget(btn_close)
        layout.addLayout(buttons)


def system_html(text: str) -> str:
    safe_text = html.escape(text or "")
    return (
        f'<div style="background:rgba(128,128,128,0.25); color:#808080; '
        f'padding:4px 8px; border-radius:4px; margin:2px 0;">{safe_text}</div>'
    )


class ProfileHeader(QLabel):
    def __init__(self, account, parent=None):
        super().__init__(parent)
        self.setTextFormat(Qt.TextFormat.RichText)
        self.refresh(account)

    def refresh(self, account) -> None:
        self.setText(
            nick_html(account.name, account.color, account.n_font, account.snpid)
            + f"<br/><small>nID: {account.nid[:16]}… | linklocal: {account.linklocal}</small>"
        )
