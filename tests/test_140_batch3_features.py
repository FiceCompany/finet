"""Verification suite for Fi.Net Kennet 1.4.0 Batch 3 features."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sys
import tempfile
import time
import wave
import zipfile
from pathlib import Path
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import _isolate  # noqa: E402,F401 - isolated workspace for data/logs

from PyQt6.QtCore import QPoint, Qt  # noqa: E402
from PyQt6.QtGui import QImage  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from finet.core import account as account_mod, devices_mesh  # noqa: E402
from finet.core.media_compress import compress_large_file, compress_photo  # noqa: E402
from finet.network.dht import key_owner  # noqa: E402
from finet.network.drop_manager import _extract_zip, _zip_paths  # noqa: E402
from finet.network.node import FinetNode  # noqa: E402
from finet.network.protocols import server as srv_proto, t2t as t2t_proto  # noqa: E402
from finet.network.webrtc.session import CallRecorder, VoiceSession, apply_noise_gate  # noqa: E402
from finet.services.bayevery_service import BayEveryService  # noqa: E402
from finet.services.board_service import BoardService  # noqa: E402
from finet.services.server_service import ServerService  # noqa: E402
from finet.services.t2t_service import T2TService  # noqa: E402
from finet.storage.db import Database  # noqa: E402
from finet.ui.attach_preview import AttachPreviewBar  # noqa: E402
from finet.ui.bayevery import BayEveryView  # noqa: E402
from finet.ui.file_viewer import FilePreviewDialog, can_preview_file  # noqa: E402
from finet.ui.global_search import GlobalSearchDialog, collect_global_results  # noqa: E402
from finet.ui.hub import MainHub  # noqa: E402
from finet.ui.i18n import T  # noqa: E402
from finet.ui.lock_screen import LockDialog  # noqa: E402
from finet.ui.network_map import NetworkMapDialog  # noqa: E402
from finet.ui.servers import AuditLogDialog, ServerWindow  # noqa: E402
from finet.ui.t2t import CallDialog, T2TView  # noqa: E402

checks: list[tuple[str, bool]] = []
_APP: QApplication | None = None


def check(label: str, cond: bool, detail: str = "") -> None:
    checks.append((label, bool(cond)))
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}" + (f"  ({detail})" if detail else ""))


def _app() -> QApplication:
    global _APP
    inst = QApplication.instance()
    if inst is not None:
        _APP = inst
        return inst
    _APP = QApplication([])
    return _APP


def test_security_lock_panic_and_settings_tabs() -> None:
    print("\n-- Auto-lock, Panic PIN, Hotkeys/Sound/Privacy tabs & Global Search --")
    _app()
    p_hash, p_salt = account_mod.hash_pin("9911")
    check("verify_pin accepts correct Panic PIN", account_mod.verify_pin("9911", p_hash, p_salt))
    check("verify_pin rejects wrong PIN", not account_mod.verify_pin("0000", p_hash, p_salt))

    acc = account_mod.register_account("secuser", "mainpw", "#22d3ee", "Verdana", "Consolas")
    check("verify_file_sha256 defaults to False", acc.verify_file_sha256 is False)
    check("mic_noise_gate defaults to 0", acc.mic_noise_gate == 0)
    check("global_search_hotkey defaults to Ctrl+K", acc.global_search_hotkey == "Ctrl+K")

    account_mod.update_mutable_profile(
        acc,
        "mainpw",
        auto_lock_minutes=15,
        panic_pin="7788",
        panic_action="hide_chats",
        verify_file_sha256=True,
        mic_noise_gate=42,
        global_search_hotkey="Ctrl+Space",
    )
    check("update_mutable_profile persists auto_lock_minutes", acc.auto_lock_minutes == 15)
    check("update_mutable_profile stores hashed panic PIN", bool(acc.panic_pin_hash) and acc.panic_pin_hash != "7788")
    check("update_mutable_profile persists SHA-256 & noise gate", acc.verify_file_sha256 and acc.mic_noise_gate == 42)

    dlg = LockDialog(acc, "mainpw")
    dlg.pw_edit.setText("7788")
    dlg._try_unlock()
    check("LockDialog sets panic_triggered on Panic PIN", dlg.panic_triggered is True and dlg._unlocked is True)

    hub = MainHub(acc, "mainpw")
    try:
        titles = [hub.settings.settings_tabs.tabText(i) for i in range(hub.settings.settings_tabs.count())]
        check(
            "SettingsTab exposes Hotkeys and Sound sub-tabs",
            T("settings_tab_hotkeys") in titles and T("settings_tab_sound") in titles,
            str(titles),
        )
        check(
            "All hotkeys live on Hotkeys tab & Noise Gate lives on Sound tab",
            all(
                hasattr(hub.settings, a)
                for a in (
                    "global_search_hotkey_edit",
                    "lock_hotkey_edit",
                    "clip_hotkey_edit",
                    "voice_note_key",
                    "mic_noise_gate_slider",
                    "auto_lock_spin",
                    "panic_pin_edit",
                    "chk_verify_sha256",
                )
            ),
        )
    finally:
        hub._force_quit = True
        hub.close()
        hub.deleteLater()


def test_global_search_and_t2t_json_export() -> None:
    print("\n-- Ctrl+K Global Search (messages & filenames) + T2T JSON Export --")
    _app()
    acc = account_mod.register_account("srchuser", "pw", "#38bdf8", "Verdana", "Consolas")
    tmp_dir = Path(tempfile.mkdtemp(prefix="finet-srch-"))
    db_path = tmp_dir / "srch.db"

    loop = asyncio.new_event_loop()

    async def _seed():
        db = Database(db_path, secret=b"s" * 32)
        await db.open()
        await db.upsert_contact({"id": "enet:alice", "mode": "enet", "display_name": "Alice", "nid": "NID_ALICE"})
        await db.add_message("m1", "enet:alice", "in", "Secret project blueprint", kind="text", ts=100.0)
        await db.add_message(
            "m2",
            "enet:alice",
            "out",
            "",
            kind="file",
            meta={"name": "quarterly_report.pdf", "size": 2048},
            ts=101.0,
        )
        await db.upsert_server({"id": "srv1", "name": "DevLounge", "is_host": True})
        await db.add_server_message("sm1", "srv1", "Bob", "Deployment check passed", kind="text", ts=102.0)
        await db.media_history_add("mh1", "in", "design_spec.zip", 1024, "Alice", "Fi.t2t", "", "file", 103.0)
        return db

    import threading

    def _runner():
        asyncio.set_event_loop(loop)
        loop.run_forever()

    th = threading.Thread(target=_runner, daemon=True)
    th.start()
    try:
        db = asyncio.run_coroutine_threadsafe(_seed(), loop).result(timeout=5)
        net = SimpleNamespace(_loop=loop, db=db, submit=lambda _x: None)
        hits_msg = collect_global_results("blueprint", category="all", network=net)
        hits_file = collect_global_results("quarterly_report", category="files", network=net)
        hits_srv = collect_global_results("Deployment", category="messages", network=net)
        check("Global search finds T2T message across chats", len(hits_msg) == 1 and "blueprint" in hits_msg[0]["snippet"])
        check("Global search finds attachment by filename", any("quarterly_report.pdf" in h["title"] for h in hits_file))
        check("Global search finds server message", len(hits_srv) == 1 and "DevLounge" in hits_srv[0]["source"])

        gdlg = GlobalSearchDialog(network=net)
        gdlg.query_edit.setText("design_spec")
        rows = gdlg.run_search()
        check("GlobalSearchDialog populates results list", gdlg.results_list.count() >= 1 and len(rows) >= 1)

        svc = T2TService(acc, net.submit, db)
        t2t = T2TView(acc, net, svc)
        t2t.current_contact_id = "enet:alice"
        t2t._contacts["enet"]["enet:alice"] = {"id": "enet:alice", "name": "Alice", "nid": "NID_ALICE"}
        json_out = tmp_dir / "chat_export.json"
        written = t2t.write_history_json("enet:alice", json_out)
        data = json.loads(written.read_text(encoding="utf-8")) if written else {}
        check(
            "T2T JSON export writes structured UTF-8 conversation",
            data.get("app") == "Fi.Net Kennet" and len(data.get("messages") or []) == 2,
            str(len(data.get("messages") or [])),
        )
        asyncio.run_coroutine_threadsafe(db.close(), loop).result(timeout=5)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        th.join(timeout=2)


def test_devices_sync_and_revocation() -> None:
    print("\n-- Device Pairing, Revocation Broadcast & Encrypted Relay Sync --")
    acc = account_mod.register_account("devuser", "pw", "#fff", "Verdana", "Consolas")
    account_mod.ensure_device_identity(acc, "pw")
    acc.device_name = "PrimaryPC"
    check(
        "DHT key_owner binds /finet/device-revoke/<nid>/<dev> to nid",
        key_owner(f"/finet/device-revoke/{acc.nid}/DEV2") == acc.nid,
    )
    node = FinetNode(acc, identity_secret=b"x" * 32)
    node._sign_private, node._sign_public = b"\x01" * 32, acc.sign_pub
    ok_rev = node.revoke_device("DEV_UNCACHED")
    check(
        "revoke_device marks even uncached device_id as revoked",
        ok_rev and (devices_mesh.find_device(acc, "DEV_UNCACHED") or {}).get("revoked") is True,
    )
    merged = devices_mesh.merge_devices(
        acc,
        [{"device_id": "DEV_UNCACHED", "name": "Rogue", "revoked": False}, {"device_id": "DEV_NEW", "name": "Laptop", "revoked": False}],
    )
    check(
        "merge_devices preserves monotonic revocations & adds new devices",
        merged
        and (devices_mesh.find_device(acc, "DEV_UNCACHED") or {}).get("revoked") is True
        and (devices_mesh.find_device(acc, "DEV_NEW") or {}).get("name") == "Laptop",
    )
    raw_sync = {"protocol": "/finet/sync/1.0.0", "action": "sync_devices", "payload": {"devices": acc.devices}}
    sealed = node._seal_sync_packet(raw_sync)
    opened = node._open_sync_packet(sealed)
    check(
        "identity_secret sync sealing round-trips for relay transport",
        isinstance(opened, dict) and opened.get("action") == "sync_devices" and "sealed" in (sealed.get("payload") or {}),
    )


def test_resumable_t2t_sha256_and_drop_multisend() -> None:
    print("\n-- Pause/Resume Transfers, SHA-256 Verification & Drop Multisend --")
    acc = account_mod.register_account("xferuser", "pw", "#fff", "Verdana", "Consolas")
    acc.verify_file_sha256 = True
    tmp = Path(tempfile.mkdtemp(prefix="finet-xfer-"))
    src = tmp / "sample_resume.bin"
    payload = os.urandom(300_000)
    src.write_bytes(payload)
    full_sha = hashlib.sha256(payload).hexdigest()

    acc.downloads_dir = str(tmp / "dl_a")
    bob = account_mod.register_account("xferbob", "pw", "#fff", "Verdana", "Consolas")
    bob.verify_file_sha256 = True
    bob.downloads_dir = str(tmp / "dl_b")
    bob_svc = T2TService(bob, lambda _x: None, None)
    sender_prof = {"nid": acc.nid, "linklocal": acc.linklocal, "name": acc.name}

    fid = "fid-resume-1"
    part1 = payload[:150_000]
    p1 = t2t_proto.make_file_chunk(fid, "sample_resume.bin", 0, base64.b64encode(part1).decode("ascii"), len(payload), False, sender_prof, file_sha256=full_sha)
    p1["payload"]["chunk_sha256"] = hashlib.sha256(part1).hexdigest()
    res1 = bob_svc._assemble_file(p1["payload"], "peer-a")
    check("Chunk 0 writes .part and .part.json sidecar", res1 and res1["kind"] == "file_progress" and bob_svc._incoming_files[fid]["sidecar_path"].is_file())

    # Simulate app restart: wipe in-memory _incoming_files and resume at offset 150_000
    bob_svc._incoming_files.clear()
    part2 = payload[150_000:]
    p2 = t2t_proto.make_file_chunk(fid, "sample_resume.bin", 150_000, base64.b64encode(part2).decode("ascii"), len(payload), False, sender_prof, file_sha256=full_sha)
    p2["payload"]["chunk_sha256"] = hashlib.sha256(part2).hexdigest()
    res2 = bob_svc._assemble_file(p2["payload"], "peer-a")
    check(
        "Resumed chunk after restart completes and verifies SHA-256",
        bool(res2 and res2["kind"] == "file_done" and res2.get("sha256") == full_sha and res2.get("sha256_verified")),
    )

    # Verify SHA-256 mismatch rejection when verify_file_sha256 is True
    fid_bad = "fid-bad-sha"
    p_bad = t2t_proto.make_file_chunk(fid_bad, "bad.bin", 0, base64.b64encode(b"hello").decode("ascii"), 5, False, sender_prof, file_sha256="0" * 64)
    p_bad["payload"]["chunk_sha256"] = hashlib.sha256(b"hello").hexdigest()
    res_bad = bob_svc._assemble_file(p_bad["payload"], "peer-a")
    check("Mismatched SHA-256 fails transfer when verify_file_sha256=True", bool(res_bad and res_bad.get("kind") == "file_error"))

    # DB transfers persistence
    async def _db_tr():
        db = Database(tmp / "tr.db", secret=b"t" * 32)
        await db.open()
        await db.transfer_upsert({"id": "tr1", "kind": "drop", "direction": "in", "name": "iso", "offset": 4096, "total_size": 8192, "state": "paused", "meta": {"code": "C1"}})
        rows = await db.transfer_list(states=["paused"])
        await db.close()
        return rows

    tr_rows = asyncio.run(_db_tr())
    check("Database transfers table stores paused transfer state", len(tr_rows) == 1 and tr_rows[0]["meta"]["code"] == "C1")

    # Drop multisend _zip_paths & _extract_zip
    f1 = tmp / "a.txt"
    f2 = tmp / "b.txt"
    f1.write_text("alpha", encoding="utf-8")
    f2.write_text("beta", encoding="utf-8")
    arc, td, folder = _zip_paths([f1, f2])
    out_dir = tmp / "extracted"
    out_dir.mkdir()
    extracted = _extract_zip(arc, out_dir, folder)
    check(
        "Drop _zip_paths packages multiple files & _extract_zip unpacks both",
        (extracted / "a.txt").read_text(encoding="utf-8") == "alpha"
        and (extracted / "b.txt").read_text(encoding="utf-8") == "beta",
    )


def test_file_viewer_and_compression() -> None:
    print("\n-- FilePreviewDialog (Text/Code & ZIP) + Attachment Compression --")
    _app()
    tmp = Path(tempfile.mkdtemp(prefix="finet-fv-"))
    py_file = tmp / "hello.py"
    py_file.write_text("def greet():\n    return 'hi'\n", encoding="utf-8")
    check("can_preview_file accepts .py", can_preview_file(py_file))
    fv = FilePreviewDialog(py_file)
    check("FilePreviewDialog loads source text", "def greet()" in fv.editor.toPlainText())

    zip_file = tmp / "pkg.zip"
    with zipfile.ZipFile(zip_file, "w") as zf:
        zf.writestr("readme.md", "# Package\n")
    zfv = FilePreviewDialog(zip_file)
    check("FilePreviewDialog lists ZIP archive entries", zfv.table.rowCount() == 1 and zfv.table.item(0, 0).text() == "readme.md")

    # Compression: repeating large file shrinks dramatically; PNG -> JPEG shrinks
    big_txt = tmp / "repeat.txt"
    big_txt.write_bytes(b"FINET_DATA_" * 20000)
    cmp_big = compress_large_file(big_txt)
    check("compress_large_file shrinks compressible payload", cmp_big != big_txt and cmp_big.stat().st_size < big_txt.stat().st_size)

    img = QImage(240, 240, QImage.Format.Format_RGB32)
    img.fill(Qt.GlobalColor.darkCyan)
    png_path = tmp / "big.png"
    img.save(str(png_path), "PNG")
    cmp_img = compress_photo(png_path)
    check("compress_photo returns a valid image file", cmp_img.is_file())
    bar = AttachPreviewBar()
    bar.add_paths([big_txt])
    bar.chk_compress.setChecked(True)
    taken = bar.take_all()
    check("AttachPreviewBar compress toggle compresses on take_all", len(taken) == 1 and taken[0].suffix == ".zip")


def test_noise_gate_call_record_rooms_and_network_map() -> None:
    print("\n-- Noise Gate, CallRecorder, Audit Log, Reply Everywhere & Network Map --")
    _app()
    import numpy as np

    quiet = np.full((960, 1), 30, dtype=np.int16)
    loud = np.full((960, 1), 6000, dtype=np.int16)
    gated_q, hold, opened_q = apply_noise_gate(quiet, gate_percent=50, hold_frames=0)
    gated_l, hold_l, opened_l = apply_noise_gate(loud, gate_percent=50, hold_frames=0)
    check("Noise Gate silences low-RMS noise frames", not opened_q and int(np.max(np.abs(gated_q))) == 0)
    check("Noise Gate passes speech frames", opened_l and int(np.max(np.abs(gated_l))) == 6000)

    tmp = Path(tempfile.mkdtemp(prefix="finet-av-"))
    wav_out = tmp / "call.wav"
    rec = CallRecorder(wav_out, sample_rate=48000)
    rec.write_local(loud, 48000, 1)
    rec.write_remote(loud, 48000, 1)
    rec.stop()
    with wave.open(str(wav_out), "rb") as wf:
        nframes = wf.getnframes()
        check("CallRecorder writes valid 48kHz WAV", wf.getframerate() == 48000 and nframes >= 960)

    sig_state = t2t_proto.make_call_signal("call_state", call_id="c1", muted=False, deafened=False, recording=True)
    check("call_state carries recording flag", sig_state["payload"].get("recording") is True)

    cdlg = CallDialog()
    cdlg.set_state("active", "Peer")
    cdlg.set_remote_flags(False, False, recording=True)
    check(
        "CallDialog shows remote recording banner",
        not cdlg.recording_label.isHidden() and not cdlg.btn_record.isHidden() and not cdlg.noise_gate_slider.isHidden(),
    )

    # Audit log, Slow Mode, Reply in ServerWindow & BayEveryView
    acc = account_mod.register_account("admuser", "pw", "#22d3ee", "Verdana", "Consolas")
    net = SimpleNamespace(_loop=None, submit=lambda _x: None, node=None)
    ssvc = ServerService(acc, net.submit)
    bsvc = BoardService(acc, net.submit, ssvc)
    srv = ssvc.create_server("AuditRoom")
    ssvc.apply_admin({"max_msg_len": 400, "antiflood_limit": 2}, server_id=srv["id"])
    cfg_log = srv["config"].get("audit_log") or []
    check("apply_admin records entries in room audit_log", len(cfg_log) >= 2)

    win_admin = ServerWindow(srv, acc, net, ssvc, bsvc)
    check("Admin sees Audit Log button", not win_admin.btn_audit_log.isHidden())
    adlg = AuditLogDialog(srv)
    check("AuditLogDialog displays recorded entries", adlg.table.rowCount() >= 2)

    win_admin._render_msg({"id": "srv-m1", "sender": "Alice", "sender_nid": "N1", "body": "Hello room"}, is_own=False)
    win_admin._start_reply("srv-m1")
    win_admin.input.setText("Reply back")
    win_admin._send()
    check(
        "ServerWindow right-click reply attaches reply_to and clears reply bar",
        not win_admin.reply_bar.isVisible() and "Hello room" in win_admin.chat.toPlainText(),
    )

    member_srv = dict(srv, is_host=False, _send_stamps=[], config=dict(srv["config"], moderators={}))
    member_acc = account_mod.register_account("memuser", "pw", "#fff", "Verdana", "Consolas")
    msvc = ServerService(member_acc, net.submit)
    msvc.active[member_srv["id"]] = member_srv
    win_member = ServerWindow(member_srv, member_acc, net, msvc, bsvc)
    check("Non-admin does NOT see Audit Log button", win_member.btn_audit_log.isHidden())
    check("check_slow_mode tracks client messages and enforces antiflood_limit", msvc.send_chat("1", server_id=member_srv["id"]) is not None and msvc.send_chat("2", server_id=member_srv["id"]) is not None and not msvc.check_slow_mode(member_srv["id"])[0])

    # BayEvery reply
    bay_svc = BayEveryService(acc, net.submit)
    bay = BayEveryView(acc, bay_svc)
    bay._render_feed_entry({"msg_id": "bay-1", "name": "Peer", "text": "Bay msg", "ts": time.time()})
    bay._start_reply("bay-1")
    bay.input.setText("Bay reply")
    bay._send()
    check("BayEveryView reply attaches quote and renders cleanly", not bay.reply_bar.isVisible() and "Bay reply" in bay.chat.toPlainText())

    # Network Map
    node = FinetNode(acc, identity_secret=b"m" * 32)
    snap = node.network_status()
    check("FinetNode.network_status exports topology dict", isinstance(snap.get("topology"), dict) and "peers" in snap["topology"])
    nmap = NetworkMapDialog({
        "topology": {
            "self": {"name": "Me", "nid": acc.nid},
            "relay": {"connected": True, "nid": "REL123456", "role": "relayed"},
            "peers": [{"name": "Bob", "nid": "NIDB", "route": "direct", "encrypted": True, "addr": "1.2.3.4:50863"}],
            "lan": [],
        }
    })
    check("NetworkMapDialog renders peer row cleanly", nmap.table.rowCount() == 1 and nmap.table.item(0, 0).text() == "Bob")


def main() -> int:
    test_security_lock_panic_and_settings_tabs()
    test_global_search_and_t2t_json_export()
    test_devices_sync_and_revocation()
    test_resumable_t2t_sha256_and_drop_multisend()
    test_file_viewer_and_compression()
    test_noise_gate_call_record_rooms_and_network_map()
    passed = sum(1 for _l, ok in checks if ok)
    total = len(checks)
    print(f"\n{passed}/{total} checks passed")
    print("RESULT:", "PASS" if passed == total else "FAIL")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
