"""Global quick-search dialog across T2T, Servers, Fields, BayEvery, and file history."""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QButtonGroup,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from finet.ui.i18n import T
from finet.ui.icons import theme_icon


def _run_db(network, coro, timeout: float = 4.0):
    loop = getattr(network, "_loop", None)
    if loop is None:
        return None
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result(timeout=timeout)


def collect_global_results(
    query: str,
    *,
    category: str = "all",
    network=None,
    t2t_view=None,
    bay_view=None,
    servers_view=None,
    limit: int = 80,
) -> List[Dict[str, Any]]:
    """Collect matching items across contacts, rooms, T2T/Server/BayEvery messages, and files."""
    needle = str(query or "").strip()
    if not needle:
        return []
    q = needle.casefold()
    cat = category if category in ("all", "messages", "files", "contacts", "rooms") else "all"
    results: List[Dict[str, Any]] = []

    db = getattr(network, "db", None) if network is not None else None
    contacts_map: Dict[str, Dict[str, Any]] = {}
    if t2t_view is not None:
        contacts_map.update(getattr(t2t_view, "contacts_by_id", {}) or {})
        raw_contacts = getattr(t2t_view, "_contacts", None)
        if isinstance(raw_contacts, dict):
            for row in (raw_contacts.get("enet") or {}).values():
                if isinstance(row, dict) and row.get("id"):
                    contacts_map.setdefault(str(row["id"]), row)
    if db is not None:
        try:
            for row in (_run_db(network, db.list_contacts()) or []):
                contacts_map.setdefault(str(row.get("id") or ""), row)
        except Exception:
            pass

    if cat in ("all", "contacts"):
        for cid, row in contacts_map.items():
            name = str(row.get("display_name") or row.get("name") or cid)
            nid = str(row.get("nid") or "")
            if q in name.casefold() or q in nid.casefold():
                results.append(
                    {
                        "category": "contacts",
                        "source": "Fi.t2t",
                        "title": name,
                        "snippet": nid or cid,
                        "ts": float(row.get("last_message_ts") or 0.0),
                        "target": {"type": "t2t_contact", "contact_id": cid},
                    }
                )

    rooms_map: Dict[str, Dict[str, Any]] = {}
    if servers_view is not None and getattr(servers_view, "svc", None) is not None:
        rooms_map = dict(getattr(servers_view.svc, "servers", {}) or {})
    if db is not None:
        try:
            for srow in (_run_db(network, db.list_servers()) or []):
                sid_k = str(srow.get("id") or "")
                if sid_k:
                    rooms_map.setdefault(sid_k, srow)
        except Exception:
            pass
    if cat in ("all", "rooms"):
        for sid, srv in rooms_map.items():
            rname = str(srv.get("name") or sid)
            kind_lbl = "Fields" if bool(srv.get("field")) else "Fi.Servers"
            if q in rname.casefold() or q in sid.casefold():
                results.append(
                    {
                        "category": "rooms",
                        "source": kind_lbl,
                        "title": rname,
                        "snippet": sid,
                        "ts": float(srv.get("last_ts") or 0.0),
                        "target": {"type": "room", "server_id": sid},
                    }
                )

    if db is not None and cat in ("all", "messages", "files"):
        try:
            t2t_rows = _run_db(network, db.search_messages(needle, contact_id=None, limit=limit)) or []
        except Exception:
            t2t_rows = []
        for msg in t2t_rows:
            kind = str(msg.get("kind") or "text")
            is_file = kind in ("file", "photo", "video", "audio", "voice")
            if cat == "messages" and is_file:
                continue
            if cat == "files" and not is_file:
                continue
            cid = str(msg.get("contact_id") or "")
            cinfo = contacts_map.get(cid, {})
            cname = str(cinfo.get("display_name") or cinfo.get("name") or cid)
            meta = msg.get("meta") if isinstance(msg.get("meta"), dict) else {}
            fname = str(meta.get("name") or "")
            body = str(msg.get("body") or fname or "")
            results.append(
                {
                    "category": "files" if is_file else "messages",
                    "source": f"Fi.t2t · {cname}",
                    "title": fname or body[:90],
                    "snippet": body[:140],
                    "ts": float(msg.get("ts") or 0.0),
                    "target": {
                        "type": "t2t_msg",
                        "contact_id": cid,
                        "msg_id": str(msg.get("id") or ""),
                        "local_path": str(meta.get("local_path") or ""),
                    },
                }
            )

        try:
            srv_rows = _run_db(network, db.search_server_messages(needle, server_id=None, limit=limit)) or []
        except Exception:
            srv_rows = []
        for msg in srv_rows:
            kind = str(msg.get("kind") or "text")
            is_file = kind in ("file", "photo", "video", "audio", "voice")
            if cat == "messages" and is_file:
                continue
            if cat == "files" and not is_file:
                continue
            sid = str(msg.get("server_id") or "")
            srv = rooms_map.get(sid, {})
            rname = str(srv.get("name") or sid)
            room_src = "Fields" if bool(srv.get("field")) else "Fi.Servers"
            meta = msg.get("meta") if isinstance(msg.get("meta"), dict) else {}
            fname = str(meta.get("name") or "")
            sender = str(msg.get("sender") or "")
            body = str(msg.get("body") or fname or "")
            results.append(
                {
                    "category": "files" if is_file else "messages",
                    "source": f"{room_src} · {rname}",
                    "title": f"{sender}: {fname or body[:80]}",
                    "snippet": body[:140],
                    "ts": float(msg.get("ts") or 0.0),
                    "target": {
                        "type": "room",
                        "server_id": sid,
                        "local_path": str(meta.get("local_path") or ""),
                    },
                }
            )

        if cat in ("all", "files"):
            try:
                m_rows = _run_db(network, db.media_history_list(limit=300)) or []
            except Exception:
                m_rows = []
            for row in m_rows:
                name = str(row.get("name") or "")
                peer = str(row.get("peer") or "")
                if q in name.casefold() or q in peer.casefold():
                    results.append(
                        {
                            "category": "files",
                            "source": "Media History",
                            "title": name,
                            "snippet": peer,
                            "ts": float(row.get("ts") or 0.0),
                            "target": {
                                "type": "file",
                                "local_path": str(row.get("local_path") or ""),
                            },
                        }
                    )
            try:
                d_rows = _run_db(network, db.drop_history_list(limit=300)) or []
            except Exception:
                d_rows = []
            for row in d_rows:
                name = str(row.get("name") or "")
                peer = str(row.get("peer") or "")
                if q in name.casefold() or q in peer.casefold():
                    results.append(
                        {
                            "category": "files",
                            "source": "Fi.Drop",
                            "title": name,
                            "snippet": peer,
                            "ts": float(row.get("ts") or 0.0),
                            "target": {
                                "type": "file",
                                "local_path": str(row.get("local_path") or ""),
                            },
                        }
                    )

    if bay_view is not None and cat in ("all", "messages", "files"):
        for entry in list(getattr(bay_view, "_feed_entries", []) or []):
            kind = str(entry.get("kind") or "text")
            is_file = kind in ("file", "photo", "video", "audio")
            if cat == "messages" and is_file:
                continue
            if cat == "files" and not is_file:
                continue
            text = str(entry.get("text") or entry.get("body") or "")
            name = str(entry.get("file_name") or entry.get("name") or "")
            sender = str(entry.get("sender") or "")
            if q in text.casefold() or q in name.casefold() or q in sender.casefold():
                results.append(
                    {
                        "category": "files" if is_file else "messages",
                        "source": "Fi.BayEvery",
                        "title": f"{sender}: {name or text[:80]}",
                        "snippet": text[:140] or name,
                        "ts": float(entry.get("ts") or 0.0),
                        "target": {"type": "bayevery", "local_path": str(entry.get("local_path") or "")},
                    }
                )

    results.sort(key=lambda r: float(r.get("ts") or 0.0), reverse=True)
    return results[:limit]


class GlobalSearchDialog(QDialog):
    """Cross-chat Ctrl+K search dialog for messages, filenames, contacts, and rooms."""

    def __init__(
        self,
        *,
        theme: str = "",
        network=None,
        t2t_view=None,
        bay_view=None,
        servers_view=None,
        on_activate: Optional[Callable[[Dict[str, Any]], None]] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._network = network
        self._t2t_view = t2t_view
        self._bay_view = bay_view
        self._servers_view = servers_view
        self._on_activate = on_activate
        self._category = "all"
        self.setWindowTitle(T("global_search_title"))
        self.resize(620, 480)

        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        self.query_edit = QLineEdit()
        self.query_edit.setPlaceholderText(T("global_search_ph"))
        self.query_edit.textChanged.connect(self._schedule_search)
        self.query_edit.returnPressed.connect(self._activate_current)
        top.addWidget(self.query_edit, 1)
        self.btn_search = QPushButton(T("global_search_btn"))
        self.btn_search.setIcon(theme_icon("search", theme, size=15))
        self.btn_search.clicked.connect(self.run_search)
        top.addWidget(self.btn_search)
        lay.addLayout(top)

        tabs_row = QHBoxLayout()
        self._filter_group = QButtonGroup(self)
        self._filter_group.setExclusive(True)
        for idx, (cat, key) in enumerate(
            [
                ("all", "global_search_all"),
                ("messages", "global_search_messages"),
                ("files", "global_search_files"),
                ("contacts", "global_search_contacts"),
                ("rooms", "global_search_rooms"),
            ]
        ):
            btn = QPushButton(T(key))
            btn.setCheckable(True)
            btn.setChecked(idx == 0)
            btn.clicked.connect(lambda _c=False, c=cat: self._set_category(c))
            self._filter_group.addButton(btn)
            tabs_row.addWidget(btn)
        tabs_row.addStretch(1)
        lay.addLayout(tabs_row)

        self.hint_lbl = QLabel(T("global_search_hint"))
        self.hint_lbl.setWordWrap(True)
        self.hint_lbl.setStyleSheet("color: palette(mid);")
        lay.addWidget(self.hint_lbl)

        self.results_list = QListWidget()
        self.results_list.itemDoubleClicked.connect(lambda _item: self._activate_current())
        lay.addWidget(self.results_list, 1)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(180)
        self._debounce.timeout.connect(self.run_search)
        self.query_edit.setFocus()

    def _set_category(self, cat: str) -> None:
        self._category = cat
        self.run_search()

    def _schedule_search(self) -> None:
        self._debounce.start()

    def run_search(self) -> List[Dict[str, Any]]:
        self._debounce.stop()
        q = self.query_edit.text().strip()
        self.results_list.clear()
        if not q:
            self.hint_lbl.setText(T("global_search_hint"))
            self.hint_lbl.setVisible(True)
            return []
        rows = collect_global_results(
            q,
            category=self._category,
            network=self._network,
            t2t_view=self._t2t_view,
            bay_view=self._bay_view,
            servers_view=self._servers_view,
        )
        if not rows:
            self.hint_lbl.setText(T("global_search_empty"))
            self.hint_lbl.setVisible(True)
            return []
        self.hint_lbl.setVisible(False)
        for r in rows:
            ts = float(r.get("ts") or 0.0)
            stamp = datetime.fromtimestamp(ts).strftime("%d.%m %H:%M") if ts > 0 else ""
            header = f"[{r.get('source', '')}] {r.get('title', '')}"
            if stamp:
                header += f" ({stamp})"
            snip = str(r.get("snippet") or "").strip()
            text = header if not snip or snip == r.get("title") else f"{header}\n{snip}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, r)
            self.results_list.addItem(item)
        if self.results_list.count() > 0:
            self.results_list.setCurrentRow(0)
        return rows

    def _activate_current(self) -> None:
        item = self.results_list.currentItem()
        if item is None:
            self.run_search()
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(data, dict) and self._on_activate is not None:
            self._on_activate(data)
            self.accept()
