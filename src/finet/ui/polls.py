"""Polls creation dialog and HTML renderer for Fi.Servers and Fi.Fields."""
from __future__ import annotations

import html
from typing import Any, Dict, List

from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from finet.ui.i18n import T

POLL_HREF = "finet-poll:"


class CreatePollDialog(QDialog):
    """Modal dialog for creating a 2..6 option poll (optionally anonymous)."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(T("poll_create_title"))
        self.setMinimumWidth(400)
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(8)

        root.addWidget(QLabel(T("poll_question_label"), self))
        self.edit_question = QLineEdit(self)
        self.edit_question.setPlaceholderText(T("poll_question_ph"))
        self.edit_question.setMaxLength(180)
        root.addWidget(self.edit_question)

        self.options_layout = QVBoxLayout()
        self.options_layout.setSpacing(6)
        root.addLayout(self.options_layout)
        self._option_edits: List[QLineEdit] = []
        for _ in range(2):
            self._add_option_field()

        self.btn_add = QPushButton(T("poll_add_option"), self)
        self.btn_add.clicked.connect(self._on_add_option)
        root.addWidget(self.btn_add)

        self.chk_anonymous = QCheckBox(T("poll_anonymous"), self)
        root.addWidget(self.chk_anonymous)

        row = QHBoxLayout()
        row.addStretch(1)
        self.btn_cancel = QPushButton(T("cancel"), self)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_create = QPushButton(T("poll_create_btn"), self)
        self.btn_create.setDefault(True)
        self.btn_create.clicked.connect(self._on_accept)
        row.addWidget(self.btn_cancel)
        row.addWidget(self.btn_create)
        root.addLayout(row)

    def _add_option_field(self) -> None:
        if len(self._option_edits) >= 6:
            return
        idx = len(self._option_edits) + 1
        ed = QLineEdit(self)
        ed.setPlaceholderText(T("poll_option_ph").format(n=idx))
        ed.setMaxLength(80)
        self._option_edits.append(ed)
        self.options_layout.addWidget(ed)

    def _on_add_option(self) -> None:
        self._add_option_field()
        if len(self._option_edits) >= 6:
            self.btn_add.setEnabled(False)

    def _on_accept(self) -> None:
        q = self.edit_question.text().strip()
        opts = [ed.text().strip() for ed in self._option_edits if ed.text().strip()]
        if not q:
            QMessageBox.warning(self, T("error_title"), T("poll_need_question"))
            return
        if len(opts) < 2:
            QMessageBox.warning(self, T("error_title"), T("poll_min_options"))
            return
        self.accept()

    def poll_data(self) -> Dict[str, Any]:
        return {
            "question": self.edit_question.text().strip(),
            "options": [ed.text().strip() for ed in self._option_edits if ed.text().strip()][:6],
            "anonymous": self.chk_anonymous.isChecked(),
        }


def render_poll_html(poll: Dict[str, Any], own_nid: str = "") -> str:
    """Render an interactive HTML poll card with ``finet-poll:<id>:<idx>`` links."""
    pid = html.escape(str(poll.get("poll_id") or ""))
    question = html.escape(str(poll.get("question") or ""))
    options = list(poll.get("options") or [])
    votes = poll.get("votes") or {}
    anonymous = bool(poll.get("anonymous"))
    total_votes = sum(len(list(v or [])) for v in votes.values()) if isinstance(votes, dict) else 0

    lines = [
        "<div style='margin:6px 0;padding:8px 10px;border:1px solid rgba(128,128,128,0.35);"
        "border-radius:8px;background:rgba(128,128,128,0.10);'>",
        f"<b>[{html.escape(T('poll_label'))}] {question}</b>"
        + (f" <small>({html.escape(T('poll_anonymous'))})</small>" if anonymous else "")
        + "<br>",
    ]
    for idx, opt_text in enumerate(options):
        voters = list((votes.get(str(idx)) if isinstance(votes, dict) else None) or [])
        count = len(voters)
        pct = int(round((count / total_votes) * 100)) if total_votes > 0 else 0
        bars = max(0, min(10, pct // 10))
        bar_str = ("#" * bars) + ("-" * (10 - bars))
        picked = own_nid and own_nid in voters
        badge = f" [{html.escape(T('poll_voted_badge'))}]" if picked else ""
        safe_opt = html.escape(str(opt_text))
        lines.append(
            f"<div style='margin:3px 0;'>"
            f"<a href='{POLL_HREF}{pid}:{idx}'>{safe_opt}</a> "
            f"<code>[{bar_str}]</code> {count} ({pct}%){badge}</div>"
        )
    lines.append(
        f"<small>{html.escape(T('poll_votes'))}: {total_votes}</small></div>"
    )
    return "".join(lines)
