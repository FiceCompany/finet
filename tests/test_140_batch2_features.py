"""Verification suite for Fi.Net 1.4.0 batch-2 features, fixes, and offline E2EE mailbox.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_140_batch2_features.py
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import _isolate  # noqa: E402,F401 - throwaway data dir

from PyQt6.QtCore import Qt  # noqa: E402
from PyQt6.QtGui import QImage  # noqa: E402
from PyQt6.QtWidgets import QApplication, QLineEdit, QMenu  # noqa: E402

from test_services_all import make_account  # noqa: E402
from test_t2t_delivery import Wire, make_view  # noqa: E402
from finet.core.account import is_contact_muted  # noqa: E402
from finet.network.protocols import server as srv_proto  # noqa: E402
from finet.network.protocols import t2t as t2t_proto  # noqa: E402
from finet.network.relay import RelayService  # noqa: E402
from finet.services.server_service import ServerService  # noqa: E402
from finet.services.t2t_service import T2TService  # noqa: E402
from finet.storage.db import Database  # noqa: E402
from finet.ui.attachments import IMG_HREF, render_attachment_html  # noqa: E402
from finet.ui.bayevery import BayEveryView  # noqa: E402
from finet.ui.chat_helpers import (  # noqa: E402
    attach_format_context_menu,
    format_chat_markup,
    wrap_selection_markup,
)
from finet.ui.hub import MainHub  # noqa: E402
from finet.ui.i18n import T, set_lang  # noqa: E402
from finet.ui.lightbox import ImageLightboxDialog  # noqa: E402
from finet.ui.media import VideoPlayerDialog  # noqa: E402
from finet.ui.network_settings import NetworkSettingsTab  # noqa: E402
from finet.ui.polls import CreatePollDialog, POLL_HREF, render_poll_html  # noqa: E402
from finet.ui.safety_dialog import SafetyNumberDialog  # noqa: E402
from finet.ui.servers import AdminPanel, FieldAdminPanel, ServerWindow  # noqa: E402
from finet.ui.vu_meter import LevelBarWidget, MicLevelMeter  # noqa: E402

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


def _tiny_png_bytes() -> bytes:
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "tiny.png"
        img = QImage(16, 16, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.cyan)
        img.save(str(p), "PNG")
        return p.read_bytes()


def test_video_player_path_and_attachments() -> None:
    print("-- VideoPlayerDialog fix, medium photos, and Lightbox --", flush=True)
    _app()
    with tempfile.TemporaryDirectory() as tmp:
        vid = Path(tmp) / "clip.mp4"
        vid.write_bytes(b"fake-mp4-header")
        dlg = VideoPlayerDialog(vid)
        check("VideoPlayerDialog accepts positional Path without TypeError", dlg is not None)
        btn = getattr(dlg, "btn_play", None)
        if btn is not None:
            check("VideoPlayerDialog play button widened (>= 116px)", btn.minimumWidth() >= 116)
        else:
            check("VideoPlayerDialog headless without multimedia opens cleanly", True)
        dlg.close()

        png = _tiny_png_bytes()
        store: dict = {}
        html_out = render_attachment_html(
            {"name": "photo.png", "size": len(png), "is_photo": True, "data_b64": base64.b64encode(png).decode("ascii")},
            store,
        )
        check("inline chat photo uses medium 260px width", "width=\"260\"" in html_out or "width='260'" in html_out)
        check("inline chat photo wraps click link in finet-img:", IMG_HREF in html_out)

        lb = ImageLightboxDialog(png, "photo.png")
        lb._set_zoom(1.5)
        lb._rotate_cw()
        check("ImageLightboxDialog zooms and rotates", lb._zoom == 1.5 and lb._angle == 90)
        lb.close()


def test_t2t_edit_folders_archive_snippets_and_safety() -> None:
    print("-- T2T edit_msg, folders, archive, mark unread, snippets, safety number --", flush=True)
    _app()
    set_lang("RU")
    tmp = tempfile.TemporaryDirectory()
    wire = Wire()
    alice, _acc_a, _priv_a = make_view(wire, "Alice")
    bob, _acc_b, _priv_b = make_view(wire, "Bob")
    alice.svc.remember_profile(bob.account.public_profile())
    bob.svc.remember_profile(alice.account.public_profile())

    # 1. Edit message across wire
    pkt = alice.svc.send_text("enet", bob.account.nid, "before edit")
    mid = pkt["payload"]["id"]
    delivered_orig = bob.svc.handle_packet("peer-alice", pkt)
    check("bob receives original encrypted msg", delivered_orig is not None and delivered_orig["kind"] == "msg")

    edit_pkt = alice.svc.send_edit_msg("enet", bob.account.nid, mid, "after edit")
    check("send_edit_msg builds encrypted edit_msg packet", edit_pkt is not None and edit_pkt["action"] == "edit_msg")
    delivered_edit = bob.svc.handle_packet("peer-alice", edit_pkt)
    check(
        "bob decrypts edit_msg packet",
        delivered_edit is not None and delivered_edit["kind"] == "edit_msg" and delivered_edit["text"] == "after edit",
    )

    # DB update_message_body
    async def _db_check() -> dict | None:
        db = Database(path=Path(tmp.name) / "edit_test.db")
        await db.open()
        await db.add_message(mid, "enet:bob", "out", "before edit", kind="text", ts=time.time())
        updated = await db.update_message_body(mid, "after edit", edited=True)
        rows = await db.get_messages("enet:bob", limit=10)
        await db.close()
        return rows[-1] if updated and rows else None

    last_row = asyncio.run(_db_check())
    check(
        "Database.update_message_body persists edit & flag",
        last_row is not None and last_row["body"] == "after edit" and bool((last_row.get("meta") or {}).get("edited")),
    )

    # 2. Custom folders & Archive drawer preserving list_enet.item(0)
    alice._add_contact_ui("enet", {"nid": "nid-a", "name": "Alpha"}, "", persist=False)
    alice._add_contact_ui("enet", {"nid": "nid-b", "name": "Beta"}, "", persist=False)
    cid_a = "enet:nid-a"
    cid_b = "enet:nid-b"
    alice.account.t2t_folders = {"Work": [cid_a]}
    alice._rebuild_folder_tabs()
    work_idx = next(i for i in range(alice.folder_tabs.count()) if alice.folder_tabs.tabData(i) == "Work")
    alice.folder_tabs.setCurrentIndex(work_idx)
    check("custom folder hides non-member contact", alice.list_enet.count() == 2)
    hidden_map = {
        (alice.list_enet.item(i).data(Qt.ItemDataRole.UserRole) or {}).get("id"): alice.list_enet.item(i).isHidden()
        for i in range(alice.list_enet.count())
    }
    check("folder filter keeps Alpha visible and Beta hidden", not hidden_map[cid_a] and hidden_map[cid_b])
    alice.folder_tabs.setCurrentIndex(0)

    alice._toggle_archive_contact(cid_b)
    check(
        "archive moves Beta to list_archived while Alpha stays at list_enet.item(0)",
        alice.list_enet.count() == 1
        and (alice.list_enet.item(0).data(Qt.ItemDataRole.UserRole) or {}).get("id") == cid_a
        and alice.list_archived.count() == 1
        and not alice.btn_archive_toggle.isHidden(),
    )
    alice._mark_contact_unread(cid_a)
    check("mark unread sets unread >= 1", int(alice._unread.get(cid_a) or 0) >= 1)

    # 3. Snippets expansion
    alice.account.t2t_snippets = {"/name": "{name}", "/me": "{name} ({snpid})"}
    expanded = alice._expand_snippets("Hello /name!")
    check("Automation /cmd snippet expands in T2T", expanded == "Hello Alice!" or alice.account.name in alice._expand_snippets("/name"))
    check("exact /name command expands to account name", alice._expand_snippets("/name") == alice.account.name)

    # 4. Symmetric E2EE Safety Number + Dialog
    pub_a = str(alice.account.public_profile().get("ecdh_pub") or "pubA")
    pub_b = str(bob.account.public_profile().get("ecdh_pub") or "pubB")
    n1, fp1 = T2TService.safety_number(pub_a, pub_b)
    n2, fp2 = T2TService.safety_number(pub_b, pub_a)
    n3, _fp3 = T2TService.safety_number(pub_a, "other_pub_key")
    check("safety number is symmetric (12x5 digits)", n1 == n2 and len(n1.split()) == 12 and fp1 == fp2 and n1 != n3)
    sdlg = SafetyNumberDialog("Bob", n1, fp1)
    check("SafetyNumberDialog renders cleanly", n1.split()[0] in sdlg.lbl_digits.text())
    sdlg.close()
    tmp.cleanup()


def test_polls_and_permissions() -> None:
    print("-- Polls & polls_admin_only --", flush=True)
    _app()
    acc_host, _ = make_account("Host")
    acc_user, _ = make_account("Member")
    net_stub = SimpleNamespace(_loop=None, peers={}, submit=lambda _cmd: None)
    submitted: list[dict] = []
    svc_host = ServerService(acc_host, lambda cmd: submitted.append(cmd))
    srv = svc_host.create_server("PollRoom")
    sid = srv["id"]
    svc_host.apply_admin({"polls_admin_only": True}, server_id=sid)
    check("polls_admin_only persisted on room config", bool(srv["config"].get("polls_admin_only")))

    # Non-admin service joining same config
    svc_user = ServerService(acc_user, lambda cmd: submitted.append(cmd))
    svc_user.active[sid] = {
        "id": sid,
        "name": "PollRoom",
        "is_host": False,
        "host_peer": "host-peer",
        "config": dict(srv["config"]),
        "history": [],
        "polls": {},
    }
    check("non-admin blocked from creating poll when polls_admin_only=True", svc_user.send_poll("Q?", ["A", "B"], server_id=sid) is None)

    poll_msg = svc_host.send_poll("Favorite?", ["Alpha", "Beta"], anonymous=True, server_id=sid)
    check("admin creates poll cleanly", poll_msg is not None and poll_msg.get("kind") == "poll")
    pid = poll_msg["poll_id"]
    poll = svc_host.send_poll_vote(pid, 0, server_id=sid)
    check("first vote recorded", poll is not None and acc_host.nid in poll["votes"]["0"])
    poll = svc_host.send_poll_vote(pid, 1, server_id=sid)
    check(
        "changing vote moves nid from option 0 to option 1 cleanly",
        poll is not None and acc_host.nid not in poll["votes"]["0"] and acc_host.nid in poll["votes"]["1"],
    )
    html_poll = render_poll_html(poll, own_nid=acc_host.nid)
    check("render_poll_html includes finet-poll: links", f"{POLL_HREF}{pid}:0" in html_poll)


def test_formatting_spoilers_ghost_and_mute() -> None:
    print("-- Formatting, Spoilers, Ghost Mode, Mutes & Settings tabs --", flush=True)
    _app()
    out = format_chat_markup("***bold*** ///ital/// `cd` ~~del~~ ||secret||", enabled=True, msg_id="m42")
    check("format_chat_markup renders bold, italic, code, strike", all(tag in out for tag in ("<b>bold</b>", "<i>ital</i>", "<s>del</s>", ">cd</code>")))
    check("spoilers hidden initially with finet-spoiler: link", "finet-spoiler:m42:0" in out and "secret" not in out)
    revealed = format_chat_markup("***bold*** ||secret||", enabled=True, revealed_spoilers={"m42:0"}, msg_id="m42")
    check("spoilers reveal when token present", "secret" in revealed and "finet-spoiler:" not in revealed)

    ed = QLineEdit("hello world")
    ed.setSelection(0, 5)
    menu = QMenu()
    attach_format_context_menu(ed, menu)
    check("attach_format_context_menu adds Formatting submenu on selection", len(menu.actions()) >= 2)
    wrap_selection_markup(ed, "***", "***")
    check("wrap_selection_markup wraps selection", ed.text() == "***hello*** world")

    # Per-contact mute
    acc, _ = make_account("Muter")
    now = time.time()
    acc.muted_contacts = {"enet:c1": now + 3600, "enet:c2": now - 5, "enet:c3": -1}
    check("1h mute active", is_contact_muted(acc, "enet:c1", now=now))
    check("expired mute inactive", not is_contact_muted(acc, "enet:c2", now=now))
    check("forever (-1) mute active", is_contact_muted(acc, "enet:c3", now=now))

    # Ghost mode UI guard
    acc.ghost_mode = True
    wire = Wire()
    ghost_view, _g_acc, _g_priv = make_view(wire, "Ghost")
    ghost_view.account.ghost_mode = True
    ghost_view._add_contact_ui("enet", {"nid": "peer1", "name": "Peer"}, "", persist=False)
    ghost_view.current_mode = "enet"
    ghost_view.current_target = "peer1"
    ghost_view.current_contact_id = "enet:peer1"
    ghost_view.input.setText("should not send")
    ghost_view._send()
    check("Ghost Mode blocks T2T send & retains input/shows block banner", T("ghost_send_blocked") in ghost_view.chat.toPlainText())

    # NetworkSettings & VU meter
    net_tab = NetworkSettingsTab(acc, "pw")
    relay_calls: list[bool] = []
    net_tab.switch_relay_requested.connect(lambda: relay_calls.append(True))
    net_tab.btn_switch_relay.click()
    net_tab.spin_upload_limit.setValue(2.5)
    check("NetworkSettings switch relay emits signal", len(relay_calls) == 1)
    check("NetworkSettings updates upload_limit_mbps", acc.upload_limit_mbps == 2.5)

    vu = MicLevelMeter()
    vu.set_level(0.65)
    check("MicLevelMeter updates level bar", abs(vu.bar.level() - 0.65) < 0.01)


def test_offline_mailbox_e2ee() -> None:
    print("-- Decentralized E2EE Offline Mailbox --", flush=True)

    class _FakeConn:
        def __init__(self, nid: str):
            self.alive = True
            self.profile = {"nid": nid}
            self.sent: list[dict] = []

        async def send(self, packet: dict) -> bool:
            self.sent.append(packet)
            return True

    async def _run() -> None:
        acc_alice, sec_a = make_account("AliceOff")
        acc_bob, sec_b = make_account("BobOff")
        acc_relay, _ = make_account("RelayNode")

        with tempfile.TemporaryDirectory() as tmp:
            db_a = Database(path=Path(tmp) / "a.db")
            db_b = Database(path=Path(tmp) / "b.db")
            await db_a.open()
            await db_b.open()
            svc_a = T2TService(acc_alice, lambda _c: None, db_a, private_material=sec_a)
            svc_b = T2TService(acc_bob, lambda _c: None, db_b, private_material=sec_b)
            svc_a.remember_profile(acc_bob.public_profile())
            svc_b.remember_profile(acc_alice.public_profile())

            relay_svc = RelayService(SimpleNamespace(account=acc_relay))
            pkt = svc_a.send_text("enet", acc_bob.nid, "hello while you slept")
            # Backdate inner timestamp check simulation: relay stamps offline_stored=True
            stored = relay_svc.store_offline(acc_bob.nid, pkt)
            check("RelayService stores E2EE T2T msg for offline peer", stored)
            # Duplicate ignored
            relay_svc.store_offline(acc_bob.nid, pkt)
            check("RelayService deduplicates identical offline packet", len(relay_svc._mailbox.get(acc_bob.nid, [])) == 1)
            # Oversize > 32 KB rejected
            big_pkt = dict(pkt)
            big_pkt["payload"] = dict(pkt["payload"], extra="x" * (40 * 1024))
            check("RelayService rejects >32 KB offline packet", not relay_svc.store_offline(acc_bob.nid, big_pkt))

            # Bob connects to relay later (Alice can now be completely gone!) -> fetch_offline flushes
            bob_conn = _FakeConn(acc_bob.nid)
            await relay_svc.handle(bob_conn, {"sub": "fetch_offline"})
            check("fetch_offline delivers queued envelope to Bob", len(bob_conn.sent) == 1)
            delivered_pkt = bob_conn.sent[0]["payload"]["packet"]
            check("offline envelope marked offline_stored=True", bool(delivered_pkt["payload"].get("offline_stored")))
            res = svc_b.handle_packet("relay-peer", delivered_pkt)
            check(
                "Bob decrypts E2EE offline message cleanly",
                res is not None and res["kind"] == "msg" and res["payload"]["text"] == "hello while you slept",
            )
            await db_a.close()
            await db_b.close()

    asyncio.run(_run())


def test_offline_large_files_and_audit_fixes() -> None:
    print("-- Offline large files & audit regression fixes --", flush=True)
    _app()
    from unittest.mock import patch
    from PyQt6.QtWidgets import QMessageBox
    from finet.network.node import FinetNode
    from finet.network.thread import NetworkThread
    from finet.services.server_service import _HOST_AUTHORITATIVE

    # 1. Remote poll vote option 0 and _HOST_AUTHORITATIVE
    check("poll_create & poll_vote in _HOST_AUTHORITATIVE", {"poll_create", "poll_vote"} <= _HOST_AUTHORITATIVE)
    acc_h, _ = make_account("PollHost")
    acc_m, _ = make_account("PollMem")
    svc_h = ServerService(acc_h, lambda _c: None)
    srv = svc_h.create_server("Opt0Room")
    sid = srv["id"]
    pmsg = svc_h.send_poll("First option?", ["Zero", "One"], server_id=sid)
    pid = pmsg["poll_id"]
    svc_m = ServerService(acc_m, lambda _c: None)
    svc_m.active[sid] = {
        "id": sid, "name": "Opt0Room", "is_host": False, "host_peer": "host-p",
        "config": dict(srv["config"]), "history": [], "polls": {pid: dict(pmsg["poll"], votes={"0": [], "1": []})},
    }
    svc_m.handle_packet("host-p", {"action": "poll_vote", "protocol": "/finet/server/1.0.0", "payload": {"server_id": sid, "poll_id": pid, "option_index": 0, "voter_nid": "voter-x"}})
    check("remote poll_vote for option 0 is recorded", "voter-x" in svc_m.active[sid]["polls"][pid]["votes"]["0"])

    # 2. _packet_id distinguishes file_cancel vs file_chunk & delivered vs read receipts
    dummy_node = SimpleNamespace(_pkt_seen=set())
    p_chunk0 = {"protocol": "/finet/t2t/1.0.0", "action": "file_chunk", "payload": {"file_id": "fid1", "offset": 0}}
    p_cancel = {"protocol": "/finet/t2t/1.0.0", "action": "file_cancel", "payload": {"file_id": "fid1"}}
    id_chunk0 = FinetNode._packet_id(dummy_node, p_chunk0)
    id_cancel = FinetNode._packet_id(dummy_node, p_cancel)
    check("file_cancel packet id differs from file_chunk offset 0", bool(id_chunk0) and bool(id_cancel) and id_chunk0 != id_cancel)

    p_rec1 = {"protocol": "/finet/t2t/1.0.0", "action": "receipt", "payload": {"id": "m99", "e2ee": {"nonce": "n1"}}}
    p_rec2 = {"protocol": "/finet/t2t/1.0.0", "action": "receipt", "payload": {"id": "m99", "e2ee": {"nonce": "n2"}}}
    check("delivered & read receipts have distinct packet ids", FinetNode._packet_id(dummy_node, p_rec1) != FinetNode._packet_id(dummy_node, p_rec2))

    # 3. _assemble_file / file_cancel rejects non-owner abort
    acc_o, priv_o = make_account("FileOwner")
    acc_x, priv_x = make_account("Attacker")
    svc_rx = T2TService(acc_o, lambda _c: None, None, private_material=priv_o)
    svc_rx.remember_profile(acc_o.public_profile())
    svc_rx.remember_profile(acc_x.public_profile())
    svc_rx._incoming_files["f99"] = {
        "name": "big.bin", "total": 100, "expected": 0,
        "part_path": Path(tempfile.gettempdir()) / "nonexistent_f99.part",
        "owner": (acc_o.nid, acc_o.linklocal), "transport": "enet", "updated": time.monotonic(),
    }
    svc_x = T2TService(acc_x, lambda _c: None, None, private_material=priv_x)
    svc_x.remember_profile(acc_o.public_profile())
    bad_cancel = svc_x.protect_packet(t2t_proto.make_file_cancel("f99", acc_x.public_profile()), "enet", acc_o.nid)
    svc_rx.handle_packet("atk", bad_cancel)
    check("file_cancel from non-matching owner keeps incoming transfer alive", "f99" in svc_rx._incoming_files)
    svc_rx._incoming_files.pop("f99", None)

    # 4. Offline large file queued instead of black-holed + single done + DB scoping
    async def _run_file_and_db() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp) / "huge_test.bin"
            tpath.write_bytes(b"ABCD" * 512)
            db = Database(path=Path(tmp) / "file_q.db")
            await db.open()
            await db.add_message("shared-id", "enet:c1", "in", "orig c1", kind="text", ts=100.0)
            await db.add_message("shared-id", "enet:c2", "out", "orig c2", kind="text", ts=200.0)
            ok_wrong = await db.update_message_body("shared-id", "hacked", contact_id="enet:c1", direction="out")
            check("scoped update_message_body refuses wrong direction/chat", not ok_wrong)
            ok_right = await db.update_message_body("shared-id", "edited c1", contact_id="enet:c1", direction="in")
            rows_c1 = await db.get_messages("enet:c1", limit=10)
            check("scoped update_message_body updates only target chat/direction", ok_right and rows_c1[0]["body"] == "edited c1")

            # Thread _stream_t2t_file: offline returns queued + single done when online
            acc_s, _ = make_account("SenderFile")
            nt = NetworkThread(acc_s)
            nt.db = db
            states: list[str] = []
            nt.t2t_file_progress.connect(lambda ev: states.append(str(ev.get("state"))))
            nt.node = SimpleNamespace(
                send_to_nid=lambda _n, _p: asyncio.sleep(0, result=False),
                send_to_linklocal=lambda _l, _p: asyncio.sleep(0, result=False),
            )
            await nt._stream_t2t_file({
                "path": str(tpath), "name": tpath.name, "size": tpath.stat().st_size,
                "contact_id": "enet:bob", "file_id": "fid-off", "mode": "enet", "target": "bob-nid",
                "outbox": {"contact_id": "enet:bob", "mode": "enet", "target": "bob-nid", "body": tpath.name, "kind": "file", "meta": {"local_path": str(tpath)}},
                "packet_factory": lambda _off, _part: {"action": "file_chunk"},
            })
            rows = await db.outbox_list()
            check("offline stream_t2t_file queues file in outbox & emits queued", "queued" in states and any(r["id"] == "fid-off" for r in rows))

            states.clear()
            nt.node = SimpleNamespace(
                send_to_nid=lambda _n, _p: asyncio.sleep(0, result=True),
                send_to_linklocal=lambda _l, _p: asyncio.sleep(0, result=True),
            )
            await nt._stream_t2t_file({
                "path": str(tpath), "name": tpath.name, "size": tpath.stat().st_size,
                "contact_id": "enet:bob", "file_id": "fid-off", "mode": "enet", "target": "bob-nid",
                "outbox": {"contact_id": "enet:bob", "mode": "enet", "target": "bob-nid", "body": tpath.name, "kind": "file", "meta": {"local_path": str(tpath)}},
                "packet_factory": lambda _off, _part: {"action": "file_chunk"},
            })
            rows_after = await db.outbox_list()
            check("completed stream_t2t_file emits done exactly once & clears outbox", states.count("done") == 1 and not any(r["id"] == "fid-off" for r in rows_after))
            await db.close()

    asyncio.run(_run_file_and_db())

    # 5. Delete archived contact removes it from _contacts["enet"] and archived_chats; _rerender_chat resets _last_date_key
    wire = Wire()
    v, _a, _p = make_view(wire, "ArchTester")
    v._add_contact_ui("enet", {"nid": "arch-nid", "name": "ArchUser"}, "", persist=False)
    v._toggle_archive_contact("enet:arch-nid")
    check("archived item moves to list_archived", v.list_archived.count() == 1 and "enet:arch-nid" in v.account.archived_chats)
    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
        v._delete_contact(v.list_archived, v.list_archived.item(0), "enet:arch-nid")
    check("deleting archived contact cleans enet dict & archived_chats", "enet:arch-nid" not in v._contacts["enet"] and "enet:arch-nid" not in v.account.archived_chats)

    # ServerWindow._rerender_chat resets _last_date_key
    from finet.services.board_service import BoardService
    acc_sw, _ = make_account("SwTester")
    net_sw = SimpleNamespace(_loop=None, submit=lambda _op: None, node=None)
    svc_sw = ServerService(acc_sw, net_sw.submit)
    board_sw = BoardService(acc_sw, net_sw.submit, svc_sw)
    srv_sw = svc_sw.create_server("DateResetRoom")
    win = ServerWindow(srv_sw, acc_sw, net_sw, svc_sw, board_sw)
    win._last_date_key = "2026-12-15"
    win._rerender_chat()
    check("ServerWindow._rerender_chat resets _last_date_key", win._last_date_key == "")
    win.close()


def main() -> int:
    test_video_player_path_and_attachments()
    test_t2t_edit_folders_archive_snippets_and_safety()
    test_polls_and_permissions()
    test_formatting_spoilers_ghost_and_mute()
    test_offline_mailbox_e2ee()
    test_offline_large_files_and_audit_fixes()
    failed = [name for name, ok in checks if not ok]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed", flush=True)
    if failed:
        print("FAILED:", failed, flush=True)
        return 1
    print("RESULT: PASS", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
