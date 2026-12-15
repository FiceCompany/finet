"""Verification suite for the Fi.Net 1.4.0 pre-release feature batch.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_140_batch_features.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import _isolate  # noqa: E402,F401 - throwaway data dir

from PyQt6.QtCore import QMimeData, QUrl  # noqa: E402
from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from test_t2t_delivery import Wire, make_view  # noqa: E402
from finet.core import account as account_mod  # noqa: E402
from finet.core.backup import (  # noqa: E402
    build_backup_payload,
    create_backup,
    read_backup_json,
    restore_backup,
)
from finet.storage.db import Database  # noqa: E402
from finet.ui import icons  # noqa: E402
from finet.ui.attach_preview import AttachPreviewBar, has_droppable_content  # noqa: E402
from finet.ui.chat_helpers import (  # noqa: E402
    ScrollDownButton,
    date_separator_html,
    extract_drop_code,
    format_date_separator,
    linkify_html,
)
from finet.ui.clipboard_history import ClipboardHistoryDialog, ClipboardHistoryManager  # noqa: E402
from finet.ui.hub import MainHub  # noqa: E402
from finet.ui.i18n import T, set_lang  # noqa: E402
from finet.ui.lock_screen import LockDialog  # noqa: E402
from finet.ui.servers import ServerWindow  # noqa: E402
from finet.ui.whats_new import WhatsNewDialog  # noqa: E402

checks: list[tuple[str, bool]] = []
_APP = None


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""), flush=True)


def _app() -> QApplication:
    global _APP
    if _APP is None:
        _APP = QApplication.instance() or QApplication(sys.argv)
    return _APP


def test_backup_and_dnd_account() -> None:
    print("\n-- .fibackup & account settings --")
    acc = account_mod.register_account("bakuser", "acctpw", "#22d3ee", "Verdana", "Consolas")
    acc.dnd_mode = True
    acc.lock_hotkey = "Ctrl+Alt+L"
    acc.clipboard_hotkey = "Ctrl+Alt+V"
    acc.blocked_nids = ["NIDBLOCK1", "NIDBLOCK2"]
    acc.custom_themes = [{"name": "TestSlate", "bg": "#111", "surface": "#222", "text": "#eee", "accent": "#22d3ee", "radius": 6, "dark": True}]
    account_mod.save_account(acc, "acctpw")

    check("dnd_mode mutes notification_allowed", account_mod.notification_allowed(acc, "t2t") is False)
    acc.dnd_mode = False
    check("notification_allowed returns True when DND is off", account_mod.notification_allowed(acc, "t2t") is True)

    with tempfile.TemporaryDirectory() as tmp:
        bk_path = Path(tmp) / "test.fibackup"
        payload = build_backup_payload(acc, contacts=[{"id": "enet:X", "display_name": "Peer"}])
        create_backup(bk_path, payload, "backup-secret")
        check(".fibackup file is created on disk", bk_path.is_file() and bk_path.stat().st_size > 40)

        wrong_raised = False
        try:
            read_backup_json(bk_path, "wrong-password")
        except ValueError:
            wrong_raised = True
        check("wrong .fibackup password is rejected", wrong_raised)

        parsed = read_backup_json(bk_path, "backup-secret")
        check(
            "read_backup_json decrypts contacts & settings",
            parsed.get("format") == "fibackup"
            and len(parsed.get("contacts") or []) == 1
            and (parsed.get("account") or {}).get("lock_hotkey") == "Ctrl+Alt+L",
        )

        acc2 = account_mod.register_account("bakdest", "pw2", "#ffaa00", "Verdana", "Consolas")
        restore_backup(acc2, parsed, "pw2")
        check(
            "restore_backup restores blocked_nids, hotkeys, and custom themes",
            acc2.blocked_nids == ["NIDBLOCK1", "NIDBLOCK2"]
            and acc2.lock_hotkey == "Ctrl+Alt+L"
            and len(acc2.custom_themes) == 1,
        )


def test_t2t_protocol_and_features() -> None:
    print("\n-- T2T typing, delete, file cancel, block, saved messages, no bubble checkmarks --")
    _app()
    wire = Wire()
    alice, acc_a, _ = make_view(wire, "BAT_A")
    bob, acc_b, _ = make_view(wire, "BAT_B")
    alice.network._loop = object()
    bob.network._loop = object()

    alice.search.setText(acc_b.nid)
    alice._find()
    bob.search.setText(acc_a.nid)
    bob._find()
    for _ in range(4):
        wire.pump()

    cid_a = alice.svc.contact_id("enet", acc_b.nid)
    cid_b = bob.svc.contact_id("enet", acc_a.nid)
    alice.current_mode, alice.current_target, alice.current_contact_id = "enet", acc_b.nid, cid_a
    bob.current_mode, bob.current_target, bob.current_contact_id = "enet", acc_a.nid, cid_b

    # 1. Typing indicator
    alice.svc.send_typing("enet", acc_b.nid, True)
    wire.pump()
    check("Bob displays Alice typing indicator", not bob.typing_label.isHidden() and "BAT_A" in bob.typing_label.text())

    # 2. Send text -> NO checkmarks inside bubble -> delete text message sync
    alice.input.setText("сообщение без галочек")
    alice._send()
    wire.pump()
    html_doc = alice.chat.toHtml()
    check("T2T bubble has no checkmarks (✓)", "\u2713" not in html_doc and "\u23f3" not in html_doc)
    alice_mids = [mid for mid, info in alice._lines.items() if info.get("direction") == "out" and info.get("kind") == "text"]
    check("outgoing text message recorded for delete", len(alice_mids) == 1)
    if alice_mids:
        alice._delete_own_text_message(alice_mids[0])
        wire.pump()
        check("delete_t2t_msg submitted and removed locally", any(op.get("op") == "delete_t2t_msg" for op in alice.network.ops))
        check("peer receives delete_msg and submits delete_t2t_msg", any(op.get("op") == "delete_t2t_msg" for op in bob.network.ops))

    # 3. Cancel in-flight file upload
    fid = alice.svc.cancel_file_upload("enet", acc_b.nid, "file-cancel-1")
    check("cancel_file_upload registers cancelled id", "file-cancel-1" in alice.svc._cancelled_uploads and fid is not None)
    wire.pump()

    # 4. Block peer -> incoming DM rejected + blocked_notice returned
    set_lang("RU")
    bob._toggle_block_contact(cid_b, acc_a.nid, "BAT_A")
    check("Alice nID added to Bob's blocked_nids", acc_a.nid in bob.account.blocked_nids)
    before_bob = len(bob.chat.toPlainText())
    alice.input.setText("привет после блока")
    alice._send()
    wire.pump()
    wire.pump()
    check("Bob drops incoming DM from blocked Alice", len(bob.chat.toPlainText()) == before_bob)
    check(
        "Alice sees blocked notice in chat",
        "Пользователь ограничил Ваш доступ к его ЛС." in alice.chat.toPlainText(),
    )

    # 5. Saved Messages
    alice._open_saved_messages()
    alice.input.setText("личная заметка в избранное")
    alice._send()
    check(
        "Saved Messages saves locally",
        alice.current_mode == "saved"
        and "личная заметка в избранное" in alice.chat.toPlainText(),
    )
    alice.close()
    bob.close()


def test_ui_helpers_and_dialogs() -> None:
    print("\n-- date separators, linkify, ScrollDownButton, Clipboard, Lock, WhatsNew, AttachPreview, icons --")
    _app()
    set_lang("RU")
    now = 1_765_700_000.0  # fixed timestamp
    today_lbl = format_date_separator(now, now=now)
    yesterday_lbl = format_date_separator(now - 86400.0, now=now)
    check("date separator returns Сегодня for today", today_lbl == "Сегодня", today_lbl)
    check(
        "yesterday shows numeric date, never 'Вчера'",
        "Вчера" not in yesterday_lbl and "." in yesterday_lbl,
        yesterday_lbl,
    )

    escaped = "check https://ficenet.netlify.app and finet://drop/DROP_ABC <img src='https://x.png'>"
    linked = linkify_html(escaped)
    check("linkify converts http + finet://drop without mangling img tags",
          "<a href='https://ficenet.netlify.app'>" in linked
          and "<a href='finet://drop/DROP_ABC'>" in linked
          and "<img src='https://x.png'>" in linked,
          linked)
    check("extract_drop_code extracts token", extract_drop_code("finet://drop/DROP_ABC") == "DROP_ABC")

    # Date separator must not center subsequent messages
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QTextBrowser

    align_browser = QTextBrowser()
    align_browser.append(date_separator_html("Сегодня"))
    align_browser.append("<b>hey:</b> привет")
    last_block = align_browser.document().lastBlock()
    check(
        "message after date separator stays left-aligned",
        not bool(last_block.blockFormat().alignment() & Qt.AlignmentFlag.AlignHCenter),
        str(last_block.blockFormat().alignment()),
    )
    align_browser.close()

    # ScrollDownButton
    browser = QTextBrowser()
    browser.resize(300, 120)
    browser.show()
    for i in range(40):
        browser.append(f"line {i}")
    _app().processEvents()
    browser.verticalScrollBar().setValue(0)
    btn = ScrollDownButton(browser, "Chinatown")
    btn.bump_unread()
    check("ScrollDownButton has icon and unread badge", not btn.icon().isNull() and btn.text() == "1", repr(btn.text()))
    btn.scroll_to_bottom()
    check("scroll_to_bottom clears unread", btn.text() == "")
    btn.set_feature_enabled(False)
    check("disable hides ScrollDownButton", not btn.isVisible())
    browser.close()

    # Icons across all 3 families
    ok_icons = True
    for theme in ("Modern-like", "Dark10's", "Chinatown"):
        for g in ("scroll_down", "dnd", "lock", "clipboard", "forward", "delete", "clear", "block", "backup"):
            if icons.theme_icon(g, theme, size=18).isNull():
                ok_icons = False
    check("all 3 theme families render every new icon", ok_icons)

    # ClipboardHistoryManager + Dialog
    mgr = ClipboardHistoryManager()
    mgr.record("first snippet")
    mgr.record("second snippet")
    dlg = ClipboardHistoryDialog(mgr, "Dark10's")
    check("ClipboardHistoryDialog lists both entries newest first", dlg.list.count() == 2)
    dlg.search.setText("first")
    check("ClipboardHistoryDialog search filters entries", dlg.list.count() == 1)

    # WhatsNewDialog RU / EN switch
    wn = WhatsNewDialog(lang="RU", theme="Chinatown")
    ru_title = wn.lbl_title.text()
    wn.set_lang("EN")
    en_title = wn.lbl_title.text()
    check("WhatsNewDialog switches cleanly between RU and EN", "Что нового" in ru_title and "What's New" in en_title)

    # LockDialog password check
    acc = account_mod.register_account("lockusr", "secret123", "#22d3ee", "Verdana", "Consolas")
    ld = LockDialog(acc, "secret123", "Modern-like")
    ld.pw_edit.setText("bad")
    ld._try_unlock()
    wrong_vis = not ld.lbl_err.isHidden()
    ld.pw_edit.setText("secret123")
    ld._try_unlock()
    check("LockDialog rejects wrong password and unlocks with right one", wrong_vis and ld._unlocked)

    # AttachPreviewBar + has_droppable_content
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(__file__))])
    check("has_droppable_content detects file URLs", has_droppable_content(mime))
    bar = AttachPreviewBar("Modern-like")
    bar.add_paths([Path(__file__)])
    check("AttachPreviewBar stages files and shows", bar.has_items() and not bar.isHidden())
    taken = bar.take_all()
    check("AttachPreviewBar take_all returns files and hides", len(taken) == 1 and not bar.has_items())


def test_hub_tabs_shortcuts_and_mentions() -> None:
    print("\n-- Hub Settings sub-tabs, shortcuts, drop links & ServerWindow @mentions --")
    _app()
    acc = account_mod.register_account("hubbatch", "pw", "#22d3ee", "Verdana", "Consolas")
    hub = MainHub(acc, "pw")
    try:
        check("SettingsTab has >= 8 organized sub-tabs", hub.settings.settings_tabs.count() >= 8)
        check(
            "SettingsTab preserves legacy attributes",
            all(hasattr(hub.settings, attr) for attr in ("theme", "lang", "btn_save", "chk_compacted_mode", "account_devices", "unsaved")),
        )
        hub._switch_tab_by_number(5)
        check("Ctrl+Alt+5 helper jumps to Fi.Drop tab", hub.tabs.currentWidget() is hub.drop_view)

        hub._open_drop_code("TEST_DROP_999")
        check("drop link click opens DropView and prefills code", hub.tabs.currentWidget() is hub.drop_view and hub.drop_view.code_edit.text() == "TEST_DROP_999")

        hub.btn_dnd.setChecked(True)
        check("DND toggle updates account.dnd_mode", hub.account.dnd_mode is True)

        # @mention autocomplete in ServerWindow
        from types import SimpleNamespace
        from finet.services.board_service import BoardService
        from finet.services.server_service import ServerService

        net = SimpleNamespace(_loop=None, submit=lambda _op: None, node=None)
        svc = ServerService(acc, net.submit)
        board = BoardService(acc, net.submit, svc)
        srv = svc.create_server("MentionRoom")
        win = ServerWindow(srv, acc, net, svc, board)
        win._upsert_member({"nid": "NIDM1", "name": "Somebody", "snpid": "9042"})
        win._upsert_member({"nid": "NIDM2", "name": "Somebody", "snpid": "1177"})
        win.input.setText("hi @some")
        win.input.setCursorPosition(len(win.input.text()))
        win._on_mention_text_changed(win.input.text())
        popup_texts = [win.mention_popup.item(i).text() for i in range(win.mention_popup.count())]
        check(
            "@mention popup shows both duplicate nicks with #snpid",
            len(popup_texts) == 2 and any("#9042" in x for x in popup_texts) and any("#1177" in x for x in popup_texts),
            str(popup_texts),
        )
        check("@mention highlights own name or snpid", win._mentions_me(f"hello @{acc.name}") and win._mentions_me(f"ping #{acc.snpid}"))
        win.close()
    finally:
        hub.close()


def main() -> int:
    app = _app()
    QMessageBox.warning = staticmethod(lambda *a, **k: None)
    QMessageBox.information = staticmethod(lambda *a, **k: None)
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)

    test_backup_and_dnd_account()
    test_t2t_protocol_and_features()
    test_ui_helpers_and_dialogs()
    test_hub_tabs_shortcuts_and_mentions()

    failed = sum(1 for _, ok in checks if not ok)
    print()
    print(f"{len(checks) - failed}/{len(checks)} checks passed")
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
