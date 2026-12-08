"""Fields tab: discover, create and open public rooms.

A Field is deliberately *not* a Fi.Server: nobody owns it.  The directory is
laid out like a Discord server list — charcoal rows, squircle room tiles, a
live online pulse and a rotating-caretaker chip — with the creator shown for
credit only (never as an "owner") and a visible creation-cooldown meter
instead of a surprise refusal after the fact.  An optional password closes
the door without hiding the room itself.
"""
from __future__ import annotations

import base64
import logging
import time
from typing import Any, Dict, List, Optional

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QSize, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QIcon, QImage, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from finet.network.protocols import field as field_proto
from finet.services.field_service import FIELD_CREATE_COOLDOWN, FieldCooldownError, FieldService
from finet.services.server_service import DuplicateServerError
from finet.ui import dsstyle
from finet.ui.export_viewer import open_fijson_viewer
from finet.ui.i18n import T
from finet.ui.network_scope import network_badge

logger = logging.getLogger("finet.fields_ui")

AVATAR_PX = 48

#: The directory speaks the same Discord charcoal as the chat and room lists;
#: the creator keeps a green chip and the caretaker an amber one, so the owner
#: and the steward looking after the room are never mistaken for each other.
FIELD_TEAL = dsstyle.DS_ACCENT
FIELD_GREEN = dsstyle.DS_GREEN
FIELD_AMBER = "#f0b232"
FIELD_MUTED = dsstyle.DS_FAINT
FIELD_SURFACE = dsstyle.DS_ROW
FIELD_BORDER = dsstyle.DS_SIDEBAR
FIELD_SELECTED = dsstyle.DS_SELECTED

FIELD_QSS = f"""
QLabel#fieldsSection {{
    color: {dsstyle.DS_FAINT}; font-size: 11px; font-weight: 700;
    letter-spacing: 1px; padding: 8px 10px 2px 10px;
}}
QListWidget#fieldsList {{
    background: {dsstyle.DS_SIDEBAR}; border: none; border-radius: 8px;
    outline: none; padding: 4px;
}}
QListWidget#fieldsList::item {{
    background: {FIELD_SURFACE};
    border: none;
    border-left: 3px solid transparent;
    border-radius: 8px;
    margin: 2px;
}}
QListWidget#fieldsList::item:selected {{
    background: {FIELD_SELECTED};
    border-left: 3px solid {FIELD_TEAL};
}}
QListWidget#fieldsList::item:hover {{ background: {dsstyle.DS_HOVER}; }}
QLabel#fieldName {{ color: {dsstyle.DS_TEXT}; font-weight: 700; }}
QLabel#fieldSub {{ color: {FIELD_MUTED}; }}
QLabel#fieldOnline {{ color: {dsstyle.DS_TEXT}; font-weight: 600; }}
QLabel#fieldTotal {{ color: {FIELD_MUTED}; }}
QLabel#fieldChip {{
    color: {FIELD_TEAL}; background: {dsstyle.DS_SIDEBAR};
    border: 1px solid #164e63; border-radius: 8px;
    padding: 1px 7px; font-size: 11px;
}}
QLabel#fieldChipCaretaker {{
    color: {FIELD_AMBER}; background: #241f16;
    border: 1px solid #4a3d23; border-radius: 8px;
    padding: 1px 7px; font-size: 11px;
}}
QLabel#fieldChipCreator {{
    color: {FIELD_GREEN}; background: #16241a;
    border: 1px solid #234a2c; border-radius: 8px;
    padding: 1px 7px; font-size: 11px;
}}
QLabel#fieldChipLock {{
    color: {dsstyle.DS_TEXT}; background: {dsstyle.DS_SIDEBAR};
    border: 1px solid #404249; border-radius: 8px;
    padding: 1px 7px; font-size: 11px;
}}
QProgressBar#fieldsCooldown {{
    background: {FIELD_SURFACE}; border: 1px solid {FIELD_BORDER};
    border-radius: 6px; height: 10px; text-align: center; color: transparent;
}}
QProgressBar#fieldsCooldown::chunk {{
    background: {FIELD_TEAL};
    border-radius: 5px;
}}
QLabel#fieldsCooldownLabel {{ color: {FIELD_MUTED}; }}
"""


def _remaining_text(seconds: float) -> str:
    """A short "3 h 12 min" caption for the cooldown message."""
    minutes = max(1, int(seconds // 60) + (1 if seconds % 60 else 0))
    hours, minutes = divmod(minutes, 60)
    if hours:
        return T("fields_remaining_hm", hours=hours, minutes=minutes)
    return T("fields_remaining_m", minutes=minutes)


#: Uploaded avatars are centre-cropped to a small square.  128 px is enough
#: for the list and the room header, and keeps the signed record tiny.
STORE_PX = 128


def _center_square(image: QImage, size: int) -> QImage:
    scaled = image.scaled(
        size,
        size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    x = max(0, (scaled.width() - size) // 2)
    y = max(0, (scaled.height() - size) // 2)
    return scaled.copy(x, y, size, size)


def field_pixmap(data_b64: str, name: str = "", size: int = AVATAR_PX) -> QPixmap:
    """A square avatar, with an initial-letter tile when there is no picture."""
    raw = b""
    try:
        raw = base64.b64decode(str(data_b64 or ""), validate=True)
    except Exception:
        raw = b""
    image = QImage.fromData(raw) if raw else QImage()
    if not image.isNull():
        return QPixmap.fromImage(_center_square(image, size))
    pixmap = QPixmap(size, size)
    # Flat, quiet tile: the list is a directory, not a gallery.
    shade = QColor(dsstyle.DS_ROW)
    pixmap.fill(shade)
    painter = QPainter(pixmap)
    try:
        painter.setPen(QColor(dsstyle.DS_TEXT))
        font = QFont()
        font.setPixelSize(max(14, int(size * 0.42)))
        font.setBold(True)
        painter.setFont(font)
        letter = (str(name or "").strip()[:1] or "F").upper()
        painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, letter)
    finally:
        painter.end()
    return pixmap


def _encode_square(path: str, size: int = STORE_PX) -> str:
    """Read a picture and return a bounded base64 square, or ""."""
    image = QImage(path)
    if image.isNull():
        return ""
    square = _center_square(image, size)
    # The QByteArray must outlive its QBuffer: passing a temporary leaves Qt
    # writing through a pointer Python already freed, which crashes the whole
    # process the moment a field avatar is picked.
    store = QByteArray()
    buffer = QBuffer(store)
    buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    if not square.save(buffer, "JPEG", 86):
        return ""
    encoded = base64.b64encode(bytes(store)).decode("ascii")
    if len(encoded) > field_proto.MAX_AVATAR_CHARS:
        # Re-encode harder rather than reject a perfectly good picture.
        store = QByteArray()
        buffer = QBuffer(store)
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not square.save(buffer, "JPEG", 55):
            return ""
        encoded = base64.b64encode(bytes(store)).decode("ascii")
    return encoded if len(encoded) <= field_proto.MAX_AVATAR_CHARS else ""


class FieldsView(QWidget):
    def __init__(self, account, network, field_service: FieldService, servers_view, parent=None):
        super().__init__(parent)
        self.account = account
        self.network = network
        self.svc = field_service
        self.servers_view = servers_view
        self._avatar_b64 = ""
        self._rows: List[Dict[str, Any]] = []
        self._roles: Dict[str, Dict[str, Any]] = {}
        #: Joined fields are also listed from local state, so a room stays in
        #: the tab while the network is still converging.
        try:
            network.fields_changed.connect(self.on_fields)
            network.field_roles_changed.connect(self.on_roles)
            network.servers_restored.connect(self._on_restored)
        except Exception:
            logger.debug("field signals are unavailable on this network object")

        root = QVBoxLayout(self)
        root.setSpacing(8)
        self.setStyleSheet(FIELD_QSS)

        create_row = QHBoxLayout()
        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText(T("fields_name_placeholder"))
        self.btn_avatar = QPushButton(T("fields_pick_avatar"))
        self.btn_avatar.setIconSize(QSize(24, 24))
        self.btn_avatar.clicked.connect(self._pick_avatar)
        self.password_edit = QLineEdit()
        self.password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.password_edit.setPlaceholderText(T("fields_password_placeholder"))
        self.btn_create = QPushButton(T("fields_create"))
        self.btn_create.clicked.connect(self._create)
        create_row.addWidget(self.name_edit, 2)
        create_row.addWidget(self.btn_avatar)
        create_row.addWidget(self.password_edit, 2)
        create_row.addWidget(self.btn_create)
        root.addLayout(create_row)

        cooldown_row = QHBoxLayout()
        self.cooldown_bar = QProgressBar()
        self.cooldown_bar.setObjectName("fieldsCooldown")
        self.cooldown_bar.setRange(0, 1000)
        self.cooldown_bar.setTextVisible(False)
        self.cooldown_bar.setFixedHeight(10)
        self.cooldown_label = QLabel("")
        self.cooldown_label.setObjectName("fieldsCooldownLabel")
        cooldown_row.addWidget(self.cooldown_bar, 1)
        cooldown_row.addWidget(self.cooldown_label)
        root.addLayout(cooldown_row)
        #: Local monotonic deadline the meter ticks toward, so the countdown
        #: never re-queries the network clock once a second.  ``None`` means no
        #: active cooldown; ``_cd_unknown`` means time could not be established.
        self._cd_deadline: Optional[float] = None
        self._cd_unknown = False
        self._cd_timer = QTimer(self)
        self._cd_timer.setInterval(1000)
        self._cd_timer.timeout.connect(self._tick_cooldown)
        self._query_cooldown()

        #: Who hosts a Field changes as people come and go, so the role chips
        #: and counters are re-read every two seconds like the rest of Fi.Net.
        self._render_sig: Optional[tuple] = None
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self._poll_roles)
        self._poll_timer.start()

        tools = QHBoxLayout()
        self.btn_refresh = QPushButton(T("fields_refresh"))
        self.btn_refresh.clicked.connect(self._refresh)
        self.btn_join = QPushButton(T("fields_join"))
        self.btn_join.clicked.connect(self._join_selected)
        self.btn_open = QPushButton(T("fields_open"))
        self.btn_open.clicked.connect(self._open_selected)
        self.btn_leave = QPushButton(T("fields_leave"))
        self.btn_leave.clicked.connect(self._leave_selected)
        self.btn_open_export = QPushButton(T("fijson_open"))
        self.btn_open_export.clicked.connect(lambda: open_fijson_viewer(self))
        self.status = QLabel("")
        self.status.setStyleSheet(f"color:{FIELD_MUTED};")
        tools.addWidget(self.btn_refresh)
        tools.addWidget(self.btn_join)
        tools.addWidget(self.btn_open)
        tools.addWidget(self.btn_leave)
        tools.addWidget(self.btn_open_export)
        tools.addWidget(self.status, 1)
        root.addLayout(tools)

        self.lbl_fields = QLabel(T("fields_title"))
        self.lbl_fields.setObjectName("fieldsSection")
        root.addWidget(self.lbl_fields)
        self.list = QListWidget()
        self.list.setObjectName("fieldsList")
        self.list.setSpacing(2)
        self.list.itemDoubleClicked.connect(self._activate_selected)
        self.list.currentItemChanged.connect(lambda *_a: self._update_buttons())
        root.addWidget(self.list, 1)
        self._update_buttons()
        # The network thread pushes listings on its own; this only fills the
        # tab if that thread is not up yet (restored rooms before `ready`).
        QTimer.singleShot(0, lambda: self.svc.refresh(force=False))

    # ── data ────────────────────────────────────────────────────────────────
    def on_fields(self, rows: list) -> None:
        self._rows = list(rows or [])
        self._rebuild()

    def on_roles(self, roles: dict) -> None:
        self._roles = dict(roles or {})
        self._rebuild()

    def _on_restored(self, _rows: list) -> None:
        QTimer.singleShot(0, lambda: self.svc.refresh(force=False))

    def _role_for(self, creator: Dict[str, Any], hosting: Any) -> str:
        if str(creator.get("nid") or "") == str(self.account.nid):
            return "creator"
        return "caretaker" if hosting else "member"

    def _poll_roles(self) -> None:
        self.svc.refresh(force=False)

    def _merged_rows(self) -> List[Dict[str, Any]]:
        rows = [dict(r) for r in self._rows]
        known = {str(r.get("field_id") or "") for r in rows}
        # A joined field that the DHT has not gossiped back yet still belongs
        # in the list: the user is in it, and hiding it looks like data loss.
        for field_id, server in (self.svc.servers.active or {}).items():
            if not server.get("field") or field_id in known:
                continue
            meta = server.get("field") or {}
            creator = meta.get("creator") or {}
            role = self._role_for(creator, server.get("is_host"))
            rows.append(
                {
                    "field_id": field_id,
                    "name": server.get("name") or field_id,
                    "avatar": meta.get("avatar") or "",
                    "creator": {"nid": creator.get("nid") or "", "name": creator.get("name") or ""},
                    "protected": bool(meta.get("protected")),
                    "network": list(meta.get("network") or []),
                    "online": 0,
                    "total": 0,
                    "joined": True,
                    "role": role,
                    "offline": True,
                    "caretaker": {"caretaker_name": str(meta.get("caretaker_name") or "")},
                }
            )
        # Overlay the latest live election/role verdict so caretaker changes
        # show up as soon as `field_roles_changed` arrives.
        for row in rows:
            fid = str(row.get("field_id") or "")
            r_info = self._roles.get(fid)
            if not isinstance(r_info, dict):
                continue
            if r_info.get("role"):
                row["role"] = str(r_info["role"])
            ct = dict(row.get("caretaker") or {})
            for src_key, dst_key in (
                ("caretaker_nid", "nid"),
                ("caretaker_peer", "peer_id"),
                ("host", "host"),
                ("port", "port"),
                ("caretaker_name", "caretaker_name"),
            ):
                if r_info.get(src_key):
                    ct[dst_key] = r_info[src_key]
            row["caretaker"] = ct
            if r_info.get("online") is not None:
                row["online"] = int(r_info.get("online") or 0)
            if r_info.get("total") is not None:
                row["total"] = int(r_info.get("total") or 0)
        rows.sort(key=lambda r: (not r.get("joined"), str(r.get("name") or "").casefold()))
        return rows

    def _rebuild(self, force: bool = False) -> None:
        rows = self._merged_rows()
        sig = tuple(
            (str(r.get("field_id") or ""), str(r.get("name") or ""), str(r.get("role") or ""),
             int(r.get("online") or 0), int(r.get("total") or 0), bool(r.get("joined")),
             bool(r.get("protected")), str((r.get("creator") or {}).get("name") or ""),
             str((r.get("caretaker") or {}).get("caretaker_name") or (r.get("caretaker") or {}).get("nid") or ""),
             str(r.get("avatar") or ""))
            for r in rows
        )
        if not force and sig == self._render_sig:
            return
        self._render_sig = sig
        current = self._selected_id()
        self.list.clear()
        for rec in rows:
            item = QListWidgetItem()
            item.setData(Qt.ItemDataRole.UserRole, rec)
            item.setSizeHint(QSize(0, AVATAR_PX + 24))
            self.list.addItem(item)
            self.list.setItemWidget(item, self._row_widget(rec))
            if str(rec.get("field_id") or "") == current:
                self.list.setCurrentItem(item)
        count = self.list.count()
        self.status.setText(T("fields_found", count=count) if count else T("fields_empty"))
        self._update_buttons()

    def _row_widget(self, rec: Dict[str, Any]) -> QWidget:
        box = QWidget()
        row = QHBoxLayout(box)
        row.setContentsMargins(10, 8, 12, 8)
        row.setSpacing(12)

        role = str(rec.get("role") or "")
        if rec.get("joined"):
            role = self._role_for(rec.get("creator") or {}, role in ("caretaker", "creator"))
        online = int(rec.get("online") or 0)
        if role == "creator":
            stripe_color = FIELD_GREEN
        elif role == "caretaker":
            stripe_color = FIELD_AMBER
        elif online > 0:
            stripe_color = FIELD_GREEN
        elif rec.get("joined"):
            stripe_color = FIELD_TEAL
        else:
            stripe_color = dsstyle.DS_HOVER
        stripe = QFrame()
        stripe.setFixedWidth(4)
        stripe.setStyleSheet(f"background:{stripe_color}; border-radius:2px;")
        row.addWidget(stripe)

        avatar = QLabel()
        avatar.setPixmap(dsstyle.ds_squircle(field_pixmap(rec.get("avatar", ""), rec.get("name", ""))))
        avatar.setFixedSize(AVATAR_PX, AVATAR_PX)
        row.addWidget(avatar)

        text = QVBoxLayout()
        text.setSpacing(3)
        name_row = QHBoxLayout()
        name_row.setSpacing(6)
        name = QLabel(str(rec.get("name") or rec.get("field_id") or ""))
        name.setObjectName("fieldName")
        name_row.addWidget(name)
        if role == "creator":
            name_row.addWidget(self._chip(T("fields_creator_you"), "fieldChipCreator"))
        elif role == "caretaker":
            name_row.addWidget(self._chip(T("fields_caretaker_you"), "fieldChipCaretaker"))
        elif role == "member":
            ct = rec.get("caretaker") or {}
            cname = str(ct.get("caretaker_name") or ct.get("name") or "")
            label = T("fields_caretaker_named", name=cname) if cname else T("fields_role_member")
            name_row.addWidget(self._chip(label, "fieldChip"))
        if rec.get("protected"):
            name_row.addWidget(self._chip(T("fields_locked"), "fieldChipLock"))
        name_row.addStretch(1)
        text.addLayout(name_row)

        creator = str((rec.get("creator") or {}).get("name") or "—")
        subtitle = T("fields_creator", name=creator)
        net = network_badge(self.account, rec.get("network"))
        if net:
            subtitle += f"   ·   {net}"
        sub = QLabel(subtitle)
        sub.setObjectName("fieldSub")
        text.addWidget(sub)
        row.addLayout(text, 1)

        counts = QVBoxLayout()
        counts.setSpacing(1)
        dot = FIELD_GREEN if online > 0 else dsstyle.DS_FAINT
        online_label = QLabel(
            f"<span style='color:{dot};'>●</span>&nbsp;{T('fields_online', online=online)}"
        )
        online_label.setObjectName("fieldOnline")
        online_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        counts.addWidget(online_label)
        total_label = QLabel(T("fields_total", total=int(rec.get("total") or 0)))
        total_label.setObjectName("fieldTotal")
        total_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        counts.addWidget(total_label)
        row.addLayout(counts)
        return box

    @staticmethod
    def _chip(text: str, object_name: str) -> QLabel:
        chip = QLabel(text)
        chip.setObjectName(object_name)
        return chip

    # ── creation cooldown meter ─────────────────────────────────────────────
    def _refresh(self) -> None:
        self.svc.refresh(force=True)
        self._query_cooldown()

    def _query_cooldown(self) -> None:
        """Ask the service once for the remaining cooldown, then tick locally.

        Guarded because the tab is also built with a stub service in tests and
        before the identity is unlocked; a missing method simply leaves the
        meter in its neutral "ready" state.
        """
        probe = getattr(self.svc, "cooldown_remaining", None)
        remaining = probe() if callable(probe) else 0.0
        if remaining is None:
            self._cd_unknown = True
            self._cd_deadline = None
            self._cd_timer.stop()
            self.cooldown_bar.setValue(0)
            self.cooldown_label.setText(T("fields_cooldown_unknown"))
            self.btn_create.setEnabled(True)
            return
        self._cd_unknown = False
        if remaining <= 0:
            self._cd_deadline = None
            self._cd_timer.stop()
            self._render_cooldown(0.0)
            return
        self._cd_deadline = time.monotonic() + float(remaining)
        self._render_cooldown(float(remaining))
        if not self._cd_timer.isActive():
            self._cd_timer.start()

    def _tick_cooldown(self) -> None:
        if self._cd_deadline is None:
            self._cd_timer.stop()
            return
        remaining = self._cd_deadline - time.monotonic()
        if remaining <= 0:
            self._cd_deadline = None
            self._cd_timer.stop()
            self._render_cooldown(0.0)
            return
        self._render_cooldown(remaining)

    def _render_cooldown(self, remaining: float) -> None:
        if remaining <= 0:
            self.cooldown_bar.setValue(0)
            self.cooldown_label.setText(T("fields_cooldown_ready"))
            self.btn_create.setEnabled(True)
            return
        fraction = max(0.0, min(1.0, remaining / float(FIELD_CREATE_COOLDOWN)))
        self.cooldown_bar.setValue(int(round(fraction * 1000)))
        self.cooldown_label.setText(T("fields_cooldown_left", time=_remaining_text(remaining)))
        self.btn_create.setEnabled(False)

    def _selected_id(self) -> str:
        item = self.list.currentItem()
        if not item:
            return ""
        rec = item.data(Qt.ItemDataRole.UserRole) or {}
        return str(rec.get("field_id") or "")

    def _selected_record(self) -> Dict[str, Any]:
        item = self.list.currentItem()
        if not item:
            return {}
        return item.data(Qt.ItemDataRole.UserRole) or {}

    def _update_buttons(self) -> None:
        rec = self._selected_record()
        joined = bool(rec.get("joined"))
        self.btn_join.setEnabled(bool(rec) and not joined)
        self.btn_open.setEnabled(joined)
        self.btn_leave.setEnabled(joined)

    # ── actions ─────────────────────────────────────────────────────────────
    def _pick_avatar(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self, T("fields_pick_avatar"), "", "Images (*.png *.jpg *.jpeg *.webp *.bmp)"
        )
        if not path:
            return
        encoded = _encode_square(path)
        if not encoded:
            QMessageBox.warning(self, T("msg_err"), T("fields_avatar_invalid"))
            return
        self._avatar_b64 = encoded
        self.btn_avatar.setIcon(QIcon(field_pixmap(encoded, "F", 24)))

    def _create(self) -> None:
        if not self.svc.can_create:
            QMessageBox.warning(self, T("msg_err"), T("fields_sign_unavailable"))
            return
        try:
            server = self.svc.create_field(
                self.name_edit.text().strip(),
                self._avatar_b64,
                self.password_edit.text(),
            )
        except FieldCooldownError as exc:
            QMessageBox.warning(
                self, T("msg_err"), T("fields_cooldown", time=_remaining_text(exc.remaining))
            )
            self._query_cooldown()
            return
        except ValueError as exc:
            key = {
                "empty-name": "fields_name_required",
                "field-signing-unavailable": "fields_sign_unavailable",
            }.get(str(exc), "fields_create_failed")
            QMessageBox.warning(self, T("msg_err"), T(key))
            return
        except Exception as exc:  # noqa: BLE001 - a raising slot aborts PyQt6
            logger.exception("field creation failed")
            QMessageBox.warning(self, T("msg_err"), str(exc))
            return
        self.name_edit.clear()
        self.password_edit.clear()
        self._avatar_b64 = ""
        self.btn_avatar.setIcon(QIcon())
        self.servers_view.open_room(server["id"])
        self.svc.refresh(force=False)
        self._query_cooldown()

    def _join_selected(self) -> None:
        rec = self._selected_record()
        if not rec:
            return
        password = ""
        if rec.get("protected"):
            password, ok = QInputDialog.getText(
                self,
                T("fields_password_title"),
                T("fields_password_prompt", name=rec.get("name") or ""),
                QLineEdit.EchoMode.Password,
            )
            if not ok:
                return
        # The listing carries live endpoints so the first join can dial the
        # caretaker right away instead of waiting for another gossip round.
        try:
            server = self.svc.join_field(rec, password)
        except DuplicateServerError:
            QMessageBox.information(self, T("msg_err"), T("server_already_joined"))
            self.servers_view.open_room(str(rec.get("field_id") or ""))
            return
        except ValueError as exc:
            if str(exc) == "already-joined":
                QMessageBox.information(self, T("msg_err"), T("server_already_joined"))
                self.servers_view.open_room(str(rec.get("field_id") or ""))
                return
            key = {"field-bad-password": "fields_bad_password"}.get(str(exc), "fields_join_failed")
            QMessageBox.warning(self, T("msg_err"), T(key))
            return
        except Exception as exc:
            logger.exception("field join failed")
            QMessageBox.warning(self, T("msg_err"), str(exc))
            return
        self.servers_view.open_room(server["id"])
        self.svc.refresh(force=False)

    def _open_selected(self) -> None:
        field_id = self._selected_id()
        if not field_id:
            return
        self.servers_view.open_room(field_id)

    def _activate_selected(self, *_args) -> None:
        rec = self._selected_record()
        if rec.get("joined"):
            self._open_selected()
        else:
            self._join_selected()

    def _leave_selected(self) -> None:
        field_id = self._selected_id()
        if not field_id:
            return
        answer = QMessageBox.question(
            self,
            T("fields_leave"),
            T("fields_leave_confirm", name=self._selected_record().get("name") or field_id),
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        windows = getattr(self.servers_view, "_windows", None)
        window = windows.pop(field_id, None) if isinstance(windows, dict) else None
        if window is not None:
            try:
                window.close()
                window.deleteLater()
            except Exception:
                logger.debug("closing a field window failed", exc_info=True)
        self.svc.leave_field(field_id)
        self._rows = [r for r in self._rows if str(r.get("field_id") or "") != field_id]
        self._rebuild()

    def retranslate(self) -> None:
        self.name_edit.setPlaceholderText(T("fields_name_placeholder"))
        self.btn_avatar.setText(T("fields_pick_avatar"))
        self.password_edit.setPlaceholderText(T("fields_password_placeholder"))
        self.btn_create.setText(T("fields_create"))
        self.btn_refresh.setText(T("fields_refresh"))
        self.btn_join.setText(T("fields_join"))
        self.btn_open.setText(T("fields_open"))
        self.btn_leave.setText(T("fields_leave"))
        self.btn_open_export.setText(T("fijson_open"))
        self.lbl_fields.setText(T("fields_title"))
        if self._cd_unknown:
            self.cooldown_label.setText(T("fields_cooldown_unknown"))
        elif self._cd_deadline is not None:
            self._render_cooldown(max(0.0, self._cd_deadline - time.monotonic()))
        else:
            self.cooldown_label.setText(T("fields_cooldown_ready"))
        self._rebuild(force=True)
