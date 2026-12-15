"""Shared chat formatting, date separators, Drop linkification, and scroll-to-bottom button."""
from __future__ import annotations

import datetime
import html
import re
import time
from typing import Optional, Set

from PyQt6.QtCore import QEvent, QObject, QSize, Qt
from PyQt6.QtWidgets import QMenu, QTextBrowser, QToolButton, QWidget

from finet.ui.i18n import T
from finet.ui.icons import theme_icon

_URL_RE = re.compile(
    r"(?P<url>(?:https?://[^\s<>'\"`]+)|(?:finet://drop/[A-Za-z0-9_.\-:=+/?&%#]+))",
    re.IGNORECASE,
)


def clean_reply_dict(raw) -> Optional[dict]:
    """Sanitize an optional reply reference for safe quoting."""
    if not isinstance(raw, dict):
        return None
    rid = str(raw.get("id") or "").strip()[:64]
    if not rid:
        return None
    name = " ".join(str(raw.get("name") or "").split())[:48]
    text = " ".join(str(raw.get("text") or "").split())[:300]
    if not name and not text:
        return None
    return {"id": rid, "name": name, "text": text}


def quote_html(reply: Optional[dict]) -> str:
    """Render one subtle reply header line above a message."""
    if not isinstance(reply, dict) or not reply.get("id"):
        return ""
    return (
        f'<span style="color:#808080">&#8618; {html.escape(str(reply.get("name") or T("member_unknown")))}: '
        f'{html.escape(str(reply.get("text") or ""))}</span><br>'
    )


def anchor_id_at(browser: QTextBrowser, pos) -> str:
    """Return the message anchor id under a viewport click position, if any."""
    cursor = browser.cursorForPosition(pos)
    for probe in (cursor,):
        names = probe.charFormat().anchorNames()
        if names:
            return str(names[0])
    block = cursor.block()
    it = block.begin()
    while not it.atEnd():
        frag = it.fragment()
        if frag.isValid():
            names = frag.charFormat().anchorNames()
            if names:
                return str(names[0])
        it += 1
    return ""


def date_key_for_ts(ts: float) -> str:
    """Return local YYYY-MM-DD key for grouping messages by calendar day."""
    try:
        dt = datetime.datetime.fromtimestamp(float(ts or time.time()))
    except (OSError, ValueError, TypeError, OverflowError):
        dt = datetime.datetime.now()
    return dt.strftime("%Y-%m-%d")


def format_date_separator(ts: float, now: Optional[float] = None) -> str:
    """Return 'Сегодня'/'Today' if today, otherwise DD.MM.YYYY (never 'Yesterday')."""
    try:
        dt = datetime.datetime.fromtimestamp(float(ts or time.time())).date()
    except (OSError, ValueError, TypeError, OverflowError):
        dt = datetime.date.today()
    ref = (
        datetime.datetime.fromtimestamp(float(now)).date()
        if now is not None
        else datetime.date.today()
    )
    if dt == ref:
        return T("date_today")
    return dt.strftime("%d.%m.%Y")


def date_separator_html(label: str) -> str:
    """Render a subtle centered calendar date divider for QTextBrowser feeds."""
    safe = html.escape(str(label or ""))
    # Full-width table cell centers the pill without leaving AlignHCenter active on the next block.
    return (
        f"<table width='100%' border='0' cellspacing='0' cellpadding='4'>"
        f"<tr><td align='center'>"
        f"<span style='color:#8b8f98;font-size:11px;padding:2px 10px;"
        f"border-radius:8px;background:rgba(128,128,128,0.14);'>{safe}</span>"
        f"</td></tr></table>"
    )


def linkify_html(escaped_text: str) -> str:
    """Convert http(s):// and finet://drop/... substrings outside HTML tags/anchors."""
    raw = str(escaped_text or "")

    def _sub(match: re.Match) -> str:
        url = match.group("url")
        trimmed = url.rstrip(".,;:!?)")
        tail = url[len(trimmed) :]
        href = html.escape(html.unescape(trimmed), quote=True)
        return f"<a href='{href}'>{trimmed}</a>{tail}"

    parts = re.split(r"(<[^>]+>)", raw)
    in_anchor = False
    out = []
    for part in parts:
        if not part:
            continue
        if part.startswith("<") and part.endswith(">"):
            low = part.lower()
            if low.startswith("<a ") or low == "<a>":
                in_anchor = True
            elif low.startswith("</a"):
                in_anchor = False
            out.append(part)
        elif in_anchor:
            out.append(part)
        else:
            out.append(_URL_RE.sub(_sub, part))
    return "".join(out)


def extract_drop_code(url_str: str) -> Optional[str]:
    """Return the Fi.Drop code from a ``finet://drop/<code>`` URI, or None."""
    s = str(url_str or "").strip()
    if s.lower().startswith("finet://drop/"):
        return s[len("finet://drop/") :].strip("/")
    return None


_FMT_PATTERNS = [
    ("bold", re.compile(r"\*\*\*(.+?)\*\*\*")),
    ("italic", re.compile(r"///(.+?)///")),
    ("code", re.compile(r"`([^`\n]+?)`")),
    ("strike", re.compile(r"~~(.+?)~~")),
    ("spoiler", re.compile(r"\|\|(.+?)\|\|")),
]


def format_chat_markup(
    escaped_html: str,
    enabled: bool = True,
    revealed_spoilers: Optional[Set[str]] = None,
    msg_id: str = "",
) -> str:
    """Apply ``***bold***``, ``///italic///``, `` `code` ``, ``~~strike~~``, and clickable ``||spoiler||`` outside HTML tags."""
    raw = str(escaped_html or "")
    if not enabled or not raw:
        return raw
    revealed = revealed_spoilers or set()
    mid = re.sub(r"[^A-Za-z0-9_-]", "", str(msg_id or "m"))[:32] or "m"
    spoiler_counter = 0

    def _transform_segment(text: str) -> str:
        nonlocal spoiler_counter
        # Protect code spans first so markers inside backticks stay literal.
        code_slots: list[str] = []

        def _hold_code(match: re.Match) -> str:
            idx = len(code_slots)
            code_slots.append(
                f"<code style='background:rgba(128,128,128,0.18);padding:1px 4px;"
                f"border-radius:3px;font-family:Consolas,monospace;'>{match.group(1)}</code>"
            )
            return f"\x00CODE{idx}\x00"

        work = re.sub(r"`([^`\n]+?)`", _hold_code, text)

        def _spoiler_sub(match: re.Match) -> str:
            nonlocal spoiler_counter
            token = f"{mid}:{spoiler_counter}"
            spoiler_counter += 1
            inner = match.group(1)
            if token in revealed:
                return (
                    f"<span style='background:rgba(128,128,128,0.22);padding:1px 4px;"
                    f"border-radius:3px;'>{inner}</span>"
                )
            label = html.escape(T("spoiler_hidden_label"))
            return (
                f"<a href='finet-spoiler:{token}' style='background:#374151;color:#d1d5db;"
                f"text-decoration:none;padding:1px 6px;border-radius:4px;font-size:11px;'>"
                f"[{label}]</a>"
            )

        work = re.sub(r"\|\|(.+?)\|\|", _spoiler_sub, work)
        work = re.sub(r"\*\*\*(.+?)\*\*\*", r"<b>\1</b>", work)
        work = re.sub(r"///(.+?)///", r"<i>\1</i>", work)
        work = re.sub(r"~~(.+?)~~", r"<s>\1</s>", work)
        for idx, snippet in enumerate(code_slots):
            work = work.replace(f"\x00CODE{idx}\x00", snippet)
        return work

    parts = re.split(r"(<[^>]+>)", raw)
    in_anchor = False
    out = []
    for part in parts:
        if not part:
            continue
        if part.startswith("<") and part.endswith(">"):
            low = part.lower()
            if low.startswith("<a ") or low == "<a>":
                in_anchor = True
            elif low.startswith("</a"):
                in_anchor = False
            out.append(part)
        elif in_anchor:
            out.append(part)
        else:
            out.append(_transform_segment(part))
    return "".join(out)


def _has_selection(text_edit) -> bool:
    if hasattr(text_edit, "textCursor"):
        return bool(text_edit.textCursor().hasSelection())
    return bool(getattr(text_edit, "hasSelectedText", lambda: False)())


def wrap_selection_markup(text_edit, left: str, right: str) -> None:
    """Wrap the currently selected text in ``text_edit`` with ``left`` and ``right``."""
    if hasattr(text_edit, "textCursor"):
        cursor = text_edit.textCursor()
        if not cursor.hasSelection():
            return
        selected = cursor.selectedText().replace("\u2029", "\n")
        cursor.insertText(f"{left}{selected}{right}")
        text_edit.setTextCursor(cursor)
        return
    if not getattr(text_edit, "hasSelectedText", lambda: False)():
        return
    start = text_edit.selectionStart()
    selected = text_edit.selectedText()
    full = text_edit.text()
    if start < 0:
        return
    wrapped = f"{left}{selected}{right}"
    text_edit.setText(full[:start] + wrapped + full[start + len(selected) :])
    text_edit.setSelection(start, len(wrapped))


def attach_format_context_menu(text_edit, menu: QMenu) -> None:
    """Append a Formatting submenu to ``menu`` when ``text_edit`` has selected text."""
    if not _has_selection(text_edit):
        return
    sub = QMenu(T("fmt_menu"), menu)
    for key, l_tok, r_tok in (
        ("fmt_bold", "***", "***"),
        ("fmt_italic", "///", "///"),
        ("fmt_code", "`", "`"),
        ("fmt_strike", "~~", "~~"),
        ("fmt_spoiler", "||", "||"),
    ):
        act = sub.addAction(T(key))
        act.triggered.connect(lambda _c=False, a=l_tok, b=r_tok: wrap_selection_markup(text_edit, a, b))
    menu.addSeparator()
    menu.addMenu(sub)


class ScrollDownButton(QToolButton):
    """Floating circular scroll-to-bottom button anchored inside a QTextBrowser."""

    def __init__(self, browser: QTextBrowser, theme: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent or browser)
        self._browser = browser
        self._theme = theme
        self._enabled = True
        self._unread = 0
        self.setFixedSize(36, 36)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip(T("scroll_down_tip"))
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._apply_icon()
        self.clicked.connect(self.scroll_to_bottom)
        self._browser.verticalScrollBar().valueChanged.connect(lambda _v: self.sync_visibility())
        self._browser.verticalScrollBar().rangeChanged.connect(lambda _a, _b: self.sync_visibility())
        self._browser.installEventFilter(self)
        self._reposition()
        self.sync_visibility()

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self._apply_icon()

    def _apply_icon(self) -> None:
        self.setIcon(theme_icon("scroll_down", self._theme, size=18))
        self.setIconSize(QSize(18, 18))
        if self._unread > 0:
            self.setText(str(min(99, self._unread)))
            self.setFixedSize(52, 36)
        else:
            self.setText("")
            self.setFixedSize(36, 36)
        self.setStyleSheet(
            "QToolButton{border-radius:18px;border:1px solid rgba(255,255,255,0.22);"
            "background:rgba(24,28,36,0.88);color:#f8fafc;font-weight:700;padding:4px;}"
            "QToolButton:hover{background:rgba(34,211,238,0.28);}"
        )
        self._reposition()

    def set_feature_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        self.sync_visibility()

    def bump_unread(self) -> None:
        if not self.is_at_bottom():
            self._unread += 1
            self._apply_icon()
            self.sync_visibility()

    def clear_unread(self) -> None:
        if self._unread:
            self._unread = 0
            self._apply_icon()

    def is_at_bottom(self) -> bool:
        sb = self._browser.verticalScrollBar()
        return sb.value() >= max(0, sb.maximum() - 24)

    def scroll_to_bottom(self) -> None:
        sb = self._browser.verticalScrollBar()
        sb.setValue(sb.maximum())
        self.clear_unread()
        self.sync_visibility()

    def _reposition(self) -> None:
        bw = self._browser.viewport().width() if self._browser.viewport() else self._browser.width()
        bh = self._browser.viewport().height() if self._browser.viewport() else self._browser.height()
        self.move(max(4, bw - self.width() - 14), max(4, bh - self.height() - 14))
        self.raise_()

    def sync_visibility(self) -> None:
        if not self._enabled:
            self.setVisible(False)
            return
        at_bottom = self.is_at_bottom()
        if at_bottom:
            self._unread = 0
            self.setText("")
            self.setFixedSize(36, 36)
        self._reposition()
        self.setVisible(not at_bottom)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if obj is self._browser and event.type() == QEvent.Type.Resize:
            self._reposition()
        return super().eventFilter(obj, event)
