"""Collaborative whiteboard — ported/enhanced from Fi.Net 1.4."""
from __future__ import annotations

import base64
import mimetypes
import math
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from PyQt6.QtCore import QByteArray, QPoint, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QImage, QPainter, QPen, QPolygonF, QFont
from PyQt6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from finet.ui.i18n import T, tool_text

TOOLS = [
    "pencil",
    "eraser",
    "rect",
    "cube",
    "circle",
    "oval",
    "polygon",
    "arrow",
    "fill",
    "text",
    "sticker",
    "image",
]


class CanvasWidget(QWidget):
    op_created = pyqtSignal(dict)
    hover_moved = pyqtSignal(float, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(800, 500)
        self.setMouseTracking(True)
        self.ops: List[Dict[str, Any]] = []
        self.remote_cursors: Dict[str, Dict] = {}
        self.tool = "pencil"
        self.color = QColor("#00FF41")
        self.opacity = 1.0
        self.brush = 3.0
        self.fill = False
        self.polygon_sides = 5
        self._drawing = False
        self._points: List[Tuple[float, float]] = []
        self._start: Optional[QPointF] = None
        self._image_path: Optional[str] = None

    def set_tool(self, tool: str) -> None:
        self.tool = tool

    def apply_remote_op(self, op: Dict[str, Any]) -> None:
        # avoid duplicates
        oid = op.get("op_id")
        if oid and any(o.get("op_id") == oid for o in self.ops):
            return
        self.ops.append(op)
        author = op.get("author_nid") or op.get("author_name")
        if author and "hover" not in (op.get("tool") or ""):
            pass
        self.update()

    def set_remote_cursor(self, author: str, x: float, y: float, color: str, name: str, snpid: str = "") -> None:
        if not author or not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            return
        # Cursor packets are transient presence, not drawing operations.  Do
        # not let a peer's old location/name stay on a freshly opened board.
        self.remote_cursors[author] = {
            "x": x, "y": y, "color": color, "name": name, "snpid": snpid,
            "expires_at": time.monotonic() + 3.0,
        }
        self.update()
        QTimer.singleShot(3100, self.update)

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#111111"))
        for op in self.ops:
            try:
                self._paint_op(p, op)
            except Exception:
                continue
        # remote cursors
        now = time.monotonic()
        for author, c in list(self.remote_cursors.items()):
            if c.get("expires_at", 0) <= now:
                self.remote_cursors.pop(author, None)
                continue
            col = QColor(c.get("color", "#fff"))
            if not col.isValid():
                col = QColor("#ffffff")
            p.setPen(QPen(col, 2))
            p.drawEllipse(QPointF(c["x"], c["y"]), 5, 5)
            p.setFont(QFont("Arial", 9))
            name = str(c.get("name") or T("member_unknown"))
            snpid = c.get("snpid", "")
            display_text = f"{name} {snpid}" if snpid else name
            # The marker may use the peer's colour, but text must remain
            # readable on the dark board regardless of that colour.
            p.setPen(QPen(QColor("#ffffff"), 2))
            p.drawText(QPointF(c["x"] + 8, c["y"] - 4), display_text)
        # preview
        if self._drawing and self._points:
            preview = {
                "tool": self.tool,
                "coords": self._points,
                "color": self.color.name(),
                "opacity": self.opacity,
                "brush_size": self.brush,
                "fill": self.fill,
                "sides": self.polygon_sides,
            }
            self._paint_op(p, preview)

    def _paint_op(self, p: QPainter, op: Dict) -> None:
        tool = op.get("tool", "pencil")
        coords = op.get("coords") or []
        col = QColor(op.get("color", "#fff"))
        col.setAlphaF(float(op.get("opacity", 1.0)))
        width = float(op.get("brush_size", 3))
        pen = QPen(col, width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        fill = op.get("fill", False)
        if fill and tool in ("rect", "circle", "oval", "polygon", "cube"):
            p.setBrush(col)
        else:
            p.setBrush(Qt.BrushStyle.NoBrush)

        if tool in ("pencil", "eraser") and len(coords) >= 2:
            if tool == "eraser":
                p.setPen(QPen(QColor("#111111"), width * 2))
            for i in range(1, len(coords)):
                a, b = coords[i - 1], coords[i]
                p.drawLine(QPointF(a[0], a[1]), QPointF(b[0], b[1]))
        elif tool == "rect" and len(coords) >= 2:
            x0, y0 = coords[0]
            x1, y1 = coords[-1]
            p.drawRect(QRectF(QPointF(x0, y0), QPointF(x1, y1)).normalized())
        elif tool == "circle" and len(coords) >= 2:
            x0, y0 = coords[0]
            x1, y1 = coords[-1]
            r = math.hypot(x1 - x0, y1 - y0)
            p.drawEllipse(QPointF(x0, y0), r, r)
        elif tool == "oval" and len(coords) >= 2:
            x0, y0 = coords[0]
            x1, y1 = coords[-1]
            p.drawEllipse(QRectF(QPointF(x0, y0), QPointF(x1, y1)).normalized())
        elif tool == "polygon" and len(coords) >= 2:
            x0, y0 = coords[0]
            x1, y1 = coords[-1]
            r = math.hypot(x1 - x0, y1 - y0)
            sides = int(op.get("sides", 5))
            poly = QPolygonF()
            for i in range(sides):
                ang = 2 * math.pi * i / sides - math.pi / 2
                poly.append(QPointF(x0 + r * math.cos(ang), y0 + r * math.sin(ang)))
            p.drawPolygon(poly)
        elif tool == "cube" and len(coords) >= 2:
            x0, y0 = coords[0]
            x1, y1 = coords[-1]
            rect = QRectF(QPointF(x0, y0), QPointF(x1, y1)).normalized()
            p.drawRect(rect)
            off = min(rect.width(), rect.height()) * 0.2
            # back face offset
            p.drawRect(rect.translated(off, -off))
            p.drawLine(rect.topLeft(), rect.topLeft() + QPointF(off, -off))
            p.drawLine(rect.topRight(), rect.topRight() + QPointF(off, -off))
            p.drawLine(rect.bottomLeft(), rect.bottomLeft() + QPointF(off, -off))
            p.drawLine(rect.bottomRight(), rect.bottomRight() + QPointF(off, -off))
        elif tool == "arrow" and len(coords) >= 2:
            x0, y0 = coords[0]
            x1, y1 = coords[-1]
            p.drawLine(QPointF(x0, y0), QPointF(x1, y1))
            ang = math.atan2(y1 - y0, x1 - x0)
            ah = 12
            p.drawLine(
                QPointF(x1, y1),
                QPointF(x1 - ah * math.cos(ang - 0.4), y1 - ah * math.sin(ang - 0.4)),
            )
            p.drawLine(
                QPointF(x1, y1),
                QPointF(x1 - ah * math.cos(ang + 0.4), y1 - ah * math.sin(ang + 0.4)),
            )
        elif tool in ("text", "sticker") and coords:
            x, y = coords[0]
            text = op.get("text", "")
            p.setFont(QFont("Arial", int(max(10, width * 3))))
            if tool == "sticker":
                p.fillRect(QRectF(x, y - 20, max(40, len(text) * 8), 28), QColor("#ffff88"))
                p.setPen(QPen(QColor("#333")))
            p.drawText(QPointF(x, y), text)
        elif tool == "image" and coords:
            image_ref = op.get("image_b64") or op.get("image_path")
            img = QImage()
            if image_ref and str(image_ref).startswith("data:"):
                try:
                    data = str(image_ref).split(",", 1)[1]
                    img.loadFromData(QByteArray(base64.b64decode(data)))
                except Exception:
                    img = QImage()
            elif image_ref and PathExists(str(image_ref)):
                img = QImage(str(image_ref))
            if not img.isNull():
                x, y = coords[0]
                p.drawImage(QPointF(x, y), img.scaledToWidth(200))

    def mousePressEvent(self, e) -> None:
        if e.button() != Qt.MouseButton.LeftButton:
            return
        pos = e.position()
        self._drawing = True
        self._start = pos
        self._points = [(pos.x(), pos.y())]
        if self.tool in ("text", "sticker"):
            text, ok = QInputDialog.getText(self, tool_text(self.tool), T("board_text_label"))
            if ok and text:
                op = self._make_op(self._points, text=text)
                self.ops.append(op)
                self.op_created.emit(op)
            self._drawing = False
            self.update()
        elif self.tool == "image":
            path, _ = QFileDialog.getOpenFileName(self, T("dlg_open_image"), "", "Images (*.png *.jpg *.jpeg *.bmp)")
            if path:
                try:
                    data = Path(path).read_bytes()
                except OSError as exc:
                    QMessageBox.warning(self, T("msg_err"), str(exc))
                    data = b""
                if data:
                    mime = mimetypes.guess_type(path)[0] or "image/png"
                    data_url = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
                    op = self._make_op(self._points, image_b64=data_url, image_name=Path(path).name)
                    self.ops.append(op)
                    self.op_created.emit(op)
            self._drawing = False
            self.update()

    def mouseMoveEvent(self, e) -> None:
        pos = e.position()
        self.hover_moved.emit(pos.x(), pos.y())
        if not self._drawing:
            return
        if self.tool in ("pencil", "eraser"):
            self._points.append((pos.x(), pos.y()))
        else:
            self._points = [self._points[0], (pos.x(), pos.y())]
        self.update()

    def mouseReleaseEvent(self, e) -> None:
        if not self._drawing:
            return
        self._drawing = False
        if self.tool in ("text", "sticker", "image"):
            return
        if len(self._points) >= 2 or self.tool in ("pencil", "eraser"):
            op = self._make_op(self._points)
            self.ops.append(op)
            self.op_created.emit(op)
        self._points = []
        self.update()

    def _make_op(self, coords, **extra) -> Dict[str, Any]:
        import uuid
        import time

        op = {
            "op_id": str(uuid.uuid4()),
            "tool": self.tool,
            "coords": coords,
            "color": self.color.name(),
            "opacity": self.opacity,
            "brush_size": self.brush,
            "fill": self.fill,
            "sides": self.polygon_sides,
            "ts": time.time(),
        }
        op.update(extra)
        return op


def PathExists(path: str) -> bool:
    from pathlib import Path

    try:
        return Path(path).exists()
    except Exception:
        return False


def _normalized_ops(ops: list[dict]) -> list[dict]:
    seen = set()
    result = []
    for op in sorted((op for op in ops if isinstance(op, dict)), key=lambda item: item.get("ts", 0)):
        op_id = op.get("op_id")
        if op_id and op_id in seen:
            continue
        if op_id:
            seen.add(op_id)
        # Older snapshots accidentally persisted cursor presence.  It must
        # never be rendered as board content for a new viewer.
        if op.get("tool") == "cursor":
            continue
        if op.get("tool") and isinstance(op.get("coords") or [], list):
            result.append(op)
    return result


class BoardWindow(QMainWindow):
    def __init__(self, board: Dict, board_service, server_id: str, account, parent=None):
        super().__init__(parent)
        self.board = board
        self.svc = board_service
        self.server_id = server_id
        self.account = account
        self.setWindowTitle(board.get("title") or T("board_default_title"))
        self.resize(1000, 650)

        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        toolbar = QHBoxLayout()

        self.tool_cb = QComboBox()
        for token in TOOLS:
            self.tool_cb.addItem(tool_text(token), token)
        self.tool_cb.currentIndexChanged.connect(self._tool_index)
        self.btn_color = QPushButton(T("board_color"))
        self.btn_color.clicked.connect(self._pick_color)
        self.btn_export = QPushButton(T("board_export_btn"))
        self.btn_export.clicked.connect(self._export)
        self.btn_import = QPushButton(T("board_import_btn"))
        self.btn_import.clicked.connect(self._import)
        self.fill_cb = QCheckBox(T("board_fill"))
        self.fill_cb.toggled.connect(lambda v: setattr(self.canvas, "fill", v) if hasattr(self, "canvas") else None)
        self.brush = QDoubleSpinBox()
        self.brush.setRange(1, 40)
        self.brush.setValue(3)
        self.brush.valueChanged.connect(lambda v: setattr(self.canvas, "brush", v))
        self.opacity = QSlider(Qt.Orientation.Horizontal)
        self.opacity.setRange(10, 100)
        self.opacity.setValue(100)
        self.opacity.valueChanged.connect(lambda v: setattr(self.canvas, "opacity", v / 100.0))
        self.sides = QSpinBox()
        self.sides.setRange(3, 50)
        self.sides.setValue(5)
        self.sides.valueChanged.connect(lambda v: setattr(self.canvas, "polygon_sides", v))

        self.lbl_tool = QLabel(T("board_tool"))
        self.lbl_brush = QLabel(T("board_brush"))
        self.lbl_opacity = QLabel(T("board_opacity"))
        self.lbl_sides = QLabel(T("board_sides"))

        for w in (
            self.lbl_tool,
            self.tool_cb,
            self.btn_color,
            self.btn_export,
            self.btn_import,
            self.fill_cb,
            self.lbl_brush,
            self.brush,
            self.lbl_opacity,
            self.opacity,
            self.lbl_sides,
            self.sides,
        ):
            toolbar.addWidget(w)
        toolbar.addStretch()

        self.canvas = CanvasWidget()
        self.canvas.color = QColor(account.color)
        board["ops"] = _normalized_ops(list(board.get("ops") or []))
        self.canvas.ops = list(board["ops"])
        self.canvas.op_created.connect(self._on_local_op)
        self.canvas.hover_moved.connect(self._on_hover)
        self.fill_cb.toggled.connect(lambda v: setattr(self.canvas, "fill", v))

        layout.addLayout(toolbar)
        layout.addWidget(self.canvas, 1)

    def _tool(self, t: str) -> None:
        self.canvas.set_tool(t)

    def _tool_index(self, index: int) -> None:
        self._tool(str(self.tool_cb.itemData(index) or ""))

    def retranslate(self) -> None:
        """Re-apply every caption after a language switch.

        The tool entries keep their wire token in the item data, so only the
        visible text has to be rewritten.
        """
        for i, token in enumerate(TOOLS):
            self.tool_cb.setItemText(i, tool_text(token))
        self.btn_color.setText(T("board_color"))
        self.btn_export.setText(T("board_export_btn"))
        self.btn_import.setText(T("board_import_btn"))
        self.fill_cb.setText(T("board_fill"))
        self.lbl_tool.setText(T("board_tool"))
        self.lbl_brush.setText(T("board_brush"))
        self.lbl_opacity.setText(T("board_opacity"))
        self.lbl_sides.setText(T("board_sides"))
        self.setWindowTitle(self.board.get("title") or T("board_default_title"))

    def _pick_color(self) -> None:
        c = QColorDialog.getColor(self.canvas.color, self)
        if c.isValid():
            self.canvas.color = c
            self.btn_color.setStyleSheet(f"background:{c.name()}")

    def _on_local_op(self, op: dict) -> None:
        op["author_nid"] = self.account.nid
        op["author_name"] = self.account.name
        op["author_color"] = self.account.color
        self.svc.push_op(
            self.server_id,
            self.board["id"],
            op["tool"],
            op["coords"],
            color=op["color"],
            opacity=op["opacity"],
            brush_size=op["brush_size"],
            extra={k: v for k, v in op.items() if k not in ("tool", "coords", "color", "opacity", "brush_size")},
        )

    def _on_hover(self, x: float, y: float) -> None:
        self.svc.push_op(
            self.server_id,
            self.board["id"],
            "cursor",
            [[x, y]],
            color=self.account.color,
            opacity=0.5,
            brush_size=1.0,
            extra={"author_nid": self.account.nid, "author_snpid": self.account.snpid, "author_name": self.account.name, "author_color": self.account.color},
        )

    def _export(self) -> None:
        from finet.storage.board_io import export_fmbl

        path, _ = QFileDialog.getSaveFileName(self, T("dlg_export_board"), f"{self.board['id']}.fmbl", "Fi.Net Board (*.fmbl)")
        if not path:
            return
        self.board["ops"] = self.canvas.ops
        try:
            export_fmbl(Path(path), self.board)
        except OSError as exc:
            QMessageBox.warning(self, T("msg_err"), str(exc))

    def _import(self) -> None:
        from finet.storage.board_io import import_fmbl

        path, _ = QFileDialog.getOpenFileName(self, T("dlg_import_board"), "", "Fi.Net Board (*.fmbl)")
        if not path:
            return
        try:
            data = import_fmbl(Path(path))
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, T("msg_err"), str(exc))
            return
        ops = _normalized_ops(list(data.get("ops") or []))
        self.board["ops"] = ops
        if data.get("title"):
            self.board["title"] = data["title"]
        if data.get("creator_name"):
            self.board["creator_name"] = data["creator_name"]
        self.canvas.ops = list(ops)
        self.canvas.update()
        self.setWindowTitle(self.board.get("title") or T("board_default_title"))

    def apply_op(self, op: dict) -> None:
        if op.get("tool") == "cursor":
            coords = op.get("coords")
            if (
                not isinstance(coords, list)
                or not coords
                or not isinstance(coords[0], (list, tuple))
                or len(coords[0]) < 2
            ):
                return
            try:
                cx, cy = float(coords[0][0]), float(coords[0][1])
            except (TypeError, ValueError):
                return
            self.canvas.set_remote_cursor(
                op.get("author_nid", ""),
                cx,
                cy,
                op.get("author_color", "#fff"),
                op.get("author_name", ""),
                op.get("author_snpid", ""),
            )
            return
        # Apply all operations regardless of author
        self.canvas.apply_remote_op(op)


class BoardsHubDialog(QDialog):
    def __init__(self, server_id: str, boards: Dict, board_service, account, parent=None):
        super().__init__(parent)
        self.server_id = server_id
        self.boards = boards
        self.svc = board_service
        self.account = account
        self.is_admin = False  # Will be set from server context
        self.server_config = {}  # Will store server config
        self.setWindowTitle(T("boards"))
        self.resize(400, 300)
        layout = QVBoxLayout(self)
        self.list = QListWidget()
        for b in boards.values():
            self._add_board_item(b)
        self.btn_new = QPushButton(T("new_board"))
        self.btn_open = QPushButton(T("board_open"))
        # Enter must never accidentally create/open a board: these are not the
        # dialog's default button and do not auto-trigger on Return.
        for _btn in (self.btn_new, self.btn_open):
            _btn.setAutoDefault(False)
            _btn.setDefault(False)
            _btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_new.clicked.connect(self._new)
        self.btn_open.clicked.connect(self._open)
        layout.addWidget(self.list)
        layout.addWidget(self.btn_new)
        layout.addWidget(self.btn_open)
        self._windows: List[BoardWindow] = []
        
        # Check if user is admin - need to get server config
        self._check_admin_rights()

    def _check_admin_rights(self) -> None:
        self._update_board_creation()

    def set_admin(self, is_admin: bool) -> None:
        self.is_admin = is_admin
        self._update_board_creation()

    def set_server_config(self, config: Dict) -> None:
        self.server_config = config
        self._update_board_creation()

    def retranslate(self) -> None:
        """Redraw the hub and every open board in the newly chosen language."""
        self.setWindowTitle(T("boards"))
        self.btn_new.setText(T("new_board"))
        self.btn_open.setText(T("board_open"))
        # The tooltip depends on rights and on the server config, so let the
        # single place that owns that logic rebuild it.
        self._update_board_creation()
        for win in self._windows:
            win.retranslate()

    def _is_staff(self) -> bool:
        """Host or moderator. Moderators are keyed by Fi.snpID in the config."""
        if self.is_admin:
            return True
        moderators = self.server_config.get("moderators") or {}
        snpid = getattr(self.account, "snpid", "") or ""
        return bool(snpid) and snpid in moderators

    def _update_board_creation(self) -> None:
        boards_enabled = self.server_config.get("boards_enabled", True)
        boards_admin_only = self.server_config.get("boards_admin_only", False)

        can_create = boards_enabled and (not boards_admin_only or self._is_staff())
        self.btn_new.setEnabled(can_create)

        if not boards_enabled:
            self.btn_new.setToolTip(T("boards_disabled"))
        elif boards_admin_only and not self._is_staff():
            self.btn_new.setToolTip(T("boards_admin_only"))
        else:
            self.btn_new.setToolTip("")

    def _new(self) -> None:
        boards_enabled = self.server_config.get("boards_enabled", True)
        if not boards_enabled:
            QMessageBox.warning(self, T("access_denied"), T("boards_disabled"))
            return

        boards_admin_only = self.server_config.get("boards_admin_only", False)
        if boards_admin_only and not self._is_staff():
            QMessageBox.warning(self, T("access_denied"), T("boards_admin_only_create"))
            return

        title, ok = QInputDialog.getText(self, T("board_prompt_title"), T("board_prompt_label"))
        if not ok or not title:
            return
        try:
            board = self.svc.create_board(self.server_id, title)
            self.boards[board["id"]] = board
            self._add_board_item(board)
            self._open_board(board)
        except PermissionError as e:
            QMessageBox.warning(self, T("access_denied"), str(e))

    def _open(self) -> None:
        row = self.list.currentRow()
        if row < 0:
            return
        item = self.list.item(row)
        board_id = item.data(Qt.ItemDataRole.UserRole) if item else ""
        board = self.boards.get(board_id) or (list(self.boards.values())[row] if row < len(self.boards) else None)
        if board:
            self._open_board(board)

    def _add_board_item(self, board: dict) -> None:
        board_id = board.get("id", "")
        if not board_id:
            return
        title = board.get("title", board_id)
        for i in range(self.list.count()):
            item = self.list.item(i)
            if item.data(Qt.ItemDataRole.UserRole) == board_id:
                item.setText(title)
                return
        item = QListWidgetItem(title)
        item.setData(Qt.ItemDataRole.UserRole, board_id)
        self.list.addItem(item)

    def _open_board(self, board: dict) -> None:
        bid = str(board.get("id") or "")
        existing = self.find_window(bid) if bid else None
        if existing is not None:
            existing.show()
            existing.raise_()
            existing.activateWindow()
            return
        win = BoardWindow(board, self.svc, self.server_id, self.account)
        win.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        win.destroyed.connect(lambda *_args, w=win: self._windows.remove(w) if w in self._windows else None)
        self._windows.append(win)
        win.show()

    def find_window(self, board_id: str) -> Optional[BoardWindow]:
        for w in self._windows:
            if w.board.get("id") == board_id:
                return w
        return None
