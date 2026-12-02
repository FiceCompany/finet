"""Offline store-and-forward: persistent outbox, statuses and receipts.

Covers four things the feature promises:

* a message is written to the queue *before* it is sent, survives a restart and
  is only retried until a peer accepts it;
* statuses move queued → sent → delivered → read and never backwards;
* delivery/read receipts travel inside the same E2EE envelope as the message,
  so a relay cannot invent one, and an unknown state is treated as the weaker
  claim;
* a redelivered message is acknowledged again but drawn and rung only once.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from test_services_all import make_account  # noqa: E402
from finet.network.protocols import t2t as t2t_proto  # noqa: E402
from finet.services.t2t_service import T2TService  # noqa: E402
from finet.storage.db import Database  # noqa: E402
from finet.ui.i18n import T  # noqa: E402
from finet.ui.t2t import T2TView  # noqa: E402
from finet.ui.t2t.outbox import OutboxDialog  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


async def _outbox_transitions(tmp: Path) -> None:
    print("\n-- store: the queue survives, statuses only move forward --")
    db = Database(tmp / "queue.db", secret=b"outbox-test-secret")
    await db.open()
    cid = "enet:peer"
    now = time.time()
    await db.outbox_enqueue(
        "m1", cid, "enet", "peer", "private words",
        meta={"reply_to": {"id": "q"}}, ts=now,
    )
    rows = await db.outbox_list()
    check("a queued row is stored", len(rows) == 1 and rows[0]["status"] == "queued")
    check("its body comes back readable", rows[0]["body"] == "private words")
    check("its quote survives", rows[0]["meta"].get("reply_to") == {"id": "q"})
    raw = (tmp / "queue.db").read_bytes()
    check("the body is sealed at rest", b"private words" not in raw)

    check("sent follows queued", await db.outbox_set_status("m1", "sent"))
    check("delivered follows sent", await db.outbox_set_status("m1", "delivered"))
    check("read follows delivered", await db.outbox_set_status("m1", "read"))
    check("a late 'queued' cannot undo 'read'", not await db.outbox_set_status("m1", "queued"))
    rows = await db.outbox_list()
    check("the row stays read", rows[0]["status"] == "read")

    await db.add_message("m1", cid, "out", "private words", meta={"reply_to": {"id": "q"}})
    stored = await db.get_messages(cid)
    check(
        "history mirrors the receipt state",
        (stored[0].get("meta") or {}).get("status") == "read",
        repr((stored[0].get("meta") or {})),
    )

    await db.outbox_enqueue("m2", cid, "enet", "peer", "offline words", ts=now)
    check("only a never-accepted row is retried", [r["id"] for r in await db.outbox_pending()] == ["m2"])
    await db.outbox_mark_attempt("m2", 3600)
    check("a failed attempt backs off", await db.outbox_pending() == [])
    await db.outbox_set_status("m2", "sent")
    check("a sent row is not retried forever", await db.outbox_pending() == [])

    await db.outbox_enqueue("old", cid, "enet", "peer", "stale", ts=now - 8 * 24 * 3600)
    given_up = await db.outbox_expire(7 * 24 * 3600)
    check("a week-old unacknowledged message is given up", given_up == 1)
    old = [r for r in await db.outbox_list() if r["id"] == "old"][0]
    check("it is marked failed", old["status"] == "failed")

    await db.close()
    again = Database(tmp / "queue.db", secret=b"outbox-test-secret")
    await again.open()
    rows = await again.outbox_list()
    check("the queue survives a restart", {r["id"] for r in rows} >= {"m1", "m2"})
    check(
        "bodies are readable after a restart",
        any(r["id"] == "m2" and r["body"] == "offline words" for r in rows),
    )
    await again.outbox_remove("m2")
    check("a dropped row is gone", all(r["id"] != "m2" for r in await again.outbox_list()))
    await again.close()


def _receipts(tmp: Path) -> None:
    print("\n-- service: encrypted delivery/read receipts --")
    acc_a, priv_a = make_account("ALICE")
    acc_b, priv_b = make_account("BOB")
    out_a: list = []
    out_b: list = []
    svc_a = T2TService(acc_a, out_a.append, None, private_material=priv_a, key_pins_path=tmp / "a.json")
    svc_b = T2TService(acc_b, out_b.append, None, private_material=priv_b, key_pins_path=tmp / "b.json")
    svc_a.remember_profile(acc_b.public_profile())
    svc_b.remember_profile(acc_a.public_profile())

    pkt = svc_a.send_text("enet", acc_b.nid, "hello")
    msg_id = pkt["payload"]["id"]
    command = out_a[-1]
    check("sending records the message in the persistent queue",
          (command.get("outbox") or {}).get("msg_id") == msg_id)
    check("the queue row names the chat",
          (command.get("outbox") or {}).get("contact_id") == f"enet:{acc_b.nid}")
    svc_a.send_text("enet", acc_b.nid, "an answer", reply_to={"id": "q", "name": "B", "text": "hi"})
    check("the queue row keeps the quote",
          ((out_a[-1].get("outbox") or {}).get("meta") or {}).get("reply_to", {}).get("id") == "q")

    handled = svc_b.handle_packet("peer", pkt)
    check("the message arrives", (handled or {}).get("kind") == "msg")

    receipt = svc_b.send_receipt("enet", acc_a.nid, msg_id, "delivered")
    check("a receipt is encrypted", bool(receipt) and "e2ee" in receipt["payload"])
    got = svc_a.handle_packet("peer", receipt)
    check(
        "the sender reads the receipt",
        (got or {}).get("kind") == "receipt"
        and got["payload"].get("id") == msg_id
        and got["payload"].get("state") == "delivered",
        repr(got),
    )

    read = svc_b.send_receipt("enet", acc_a.nid, msg_id, "read")
    got_read = svc_a.handle_packet("peer", read)
    check("read is reported too", (got_read or {}).get("payload", {}).get("state") == "read")

    clear = t2t_proto.make_receipt(msg_id, "read", acc_b.public_profile())
    clear["payload"]["transport"] = "enet"
    clear["payload"]["to_nid"] = acc_a.nid
    check("a cleartext receipt is dropped", svc_a.handle_packet("peer", clear) is None)

    odd = t2t_proto.make_receipt(msg_id, "read", acc_b.public_profile())
    odd["payload"]["state"] = "retracted"
    sealed = svc_b.protect_packet(odd, "enet", acc_a.nid)
    got_odd = svc_a.handle_packet("peer", sealed)
    check(
        "an unknown receipt state becomes the weaker claim",
        bool(got_odd) and got_odd["payload"].get("state") == "delivered",
    )


class WireNet:
    """The handful of NetworkThread members a chat view needs."""

    def __init__(self, nid: str) -> None:
        self.nid = nid
        self._loop = None
        self.node = None
        self.db = None
        self.ops: list[dict] = []

    def submit(self, op: dict) -> None:
        self.ops.append(op)


def _duplicate_delivery(tmp: Path) -> None:
    print("\n-- ui: a redelivered message is shown once --")
    acc_a, priv_a = make_account("ALICE")
    acc_b, priv_b = make_account("BOB")
    net = WireNet(acc_a.nid)
    svc_a = T2TService(acc_a, net.submit, None, private_material=priv_a, key_pins_path=tmp / "a.json")
    view = T2TView(acc_a, net, svc_a)
    svc_b = T2TService(acc_b, lambda _op: None, None, private_material=priv_b, key_pins_path=tmp / "b.json")
    svc_b.remember_profile(acc_a.public_profile())
    svc_a.remember_profile(acc_b.public_profile())

    pkt = svc_b.send_text("enet", acc_a.nid, "only once")
    view.on_packet("peer", pkt)
    # A retry is sealed again with a fresh nonce but the same message id: the
    # replay cache lets it through, and the view must not draw it twice.
    retry = svc_b.send_text("enet", acc_a.nid, "only once", msg_id=pkt["payload"]["id"])
    view.on_packet("peer", retry)
    drawn = view.chat.toPlainText()
    check("a duplicate delivery is drawn once", drawn.count("only once") == 1, drawn[-120:])
    receipts = [
        op for op in net.ops
        if op.get("op") == "send_nid" and (op.get("packet") or {}).get("action") == "receipt"
    ]
    check("both deliveries are acknowledged", len(receipts) >= 2, str(len(receipts)))
    check(
        "every acknowledgement names the same message",
        {str((op["packet"].get("payload") or {}).get("id") or "") for op in receipts}
        == {pkt["payload"]["id"]},
    )
    check(
        "the acknowledgement is encrypted",
        all("e2ee" in (op["packet"].get("payload") or {}) for op in receipts),
    )
    view.deleteLater()


def _queue_window() -> None:
    print("\n-- ui: the outbox window --")

    class View:
        def _contact_name(self, cid: str) -> str:
            return {"enet:bob": "BOB"}.get(cid, cid)

    dialog = OutboxDialog(View())
    now = time.time()
    dialog.set_rows(
        [
            {"id": "m1", "contact_id": "enet:bob", "target": "bob", "body": "one",
             "status": "queued", "created_ts": now},
            {"id": "m2", "contact_id": "enet:bob", "target": "bob", "body": "two",
             "status": "read", "created_ts": now},
        ]
    )
    check("every row is listed", dialog.table.rowCount() == 2)
    check("the status is translated", dialog.table.item(0, 3).text() == T("t2t_status_queued"))
    check("the recipient name is resolved", dialog.table.item(0, 1).text() == "BOB")
    emitted: list = []
    dialog.retry_requested.connect(lambda row: emitted.append(row["id"]))
    dialog.table.selectRow(0)
    dialog._retry_selected()
    check("retry asks for the selected row", emitted == ["m1"], str(emitted))
    emitted.clear()
    dialog._retry_all()
    check("retry all skips finished rows", emitted == ["m1"], str(emitted))
    dropped: list = []
    dialog.drop_requested.connect(dropped.append)
    dialog.table.selectRow(1)
    dialog._drop_selected()
    check("delete asks for the selected row", dropped == ["m2"], str(dropped))
    dialog.deleteLater()


async def main_async() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        await _outbox_transitions(Path(tmp))
    with tempfile.TemporaryDirectory() as tmp:
        _receipts(Path(tmp))


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    QMessageBox.warning = staticmethod(lambda *a, **k: None)
    QMessageBox.information = staticmethod(lambda *a, **k: None)
    asyncio.run(main_async())
    with tempfile.TemporaryDirectory() as tmp:
        _duplicate_delivery(Path(tmp))
    _queue_window()
    app.processEvents()
    print()
    failed = [label for label, passed in checks if not passed]
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    if failed:
        print("FAILED:")
        for label in failed:
            print(f"  - {label}")
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
